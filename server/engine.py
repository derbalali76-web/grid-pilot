# -*- coding: utf-8 -*-
"""
engine.py — محرك استراتيجية السكالبينغ الشبكي الديناميكي (Spot / LIMIT_MAKER فقط)

المكونات:
  - LiveExchange / PaperExchange : طبقة الاتصال بـ Binance (حقيقي / محاكاة حية)
  - Trade                         : صفقة واحدة (طبقة في الشبكة)
  - Engine                        : الشبكة، التتبع الصاعد، الدمج الذكي، صندوق التخفيض،
                                    الاستثمار التراكمي، درع الرسوم، حفظ الحالة
"""
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, asdict, fields
from decimal import Decimal, ROUND_DOWN, ROUND_UP, getcontext

getcontext().prec = 28
log = logging.getLogger("engine")

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")

# حالات الصفقة
BUY_PENDING = "BUY_PENDING"    # طبقة بلا أمر شراء حالياً (سيُعاد وضعه)
BUY_OPEN = "BUY_OPEN"          # أمر شراء مفتوح
SELL_PENDING = "SELL_PENDING"  # تملك العملة وتنتظر وضع أمر البيع
SELL_OPEN = "SELL_OPEN"        # أمر بيع مفتوح

# حالات التحكم
RUNNING, PAUSED, STOPPED = "RUNNING", "PAUSED", "STOPPED"

try:
    from binance.client import Client
    from binance.exceptions import BinanceAPIException
except ImportError:  # يسمح باختبار المنطق دون المكتبة
    Client = None

    class BinanceAPIException(Exception):
        code = 0
        message = ""


# ----------------------------------------------------------------------
# أدوات الأرقام العشرية
# ----------------------------------------------------------------------
def D(x):
    if isinstance(x, Decimal):
        return x
    if x is None:
        return ZERO
    return Decimal(str(x))


def floor_step(v, step):
    return (v / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_step(v, step):
    return (v / step).to_integral_value(rounding=ROUND_UP) * step


def fmt(v, step):
    places = max(0, -step.normalize().as_tuple().exponent)
    return f"{v:.{places}f}"


class OrderRejected(Exception):
    def __init__(self, msg, would_take=False):
        super().__init__(msg)
        self.would_take = would_take


@dataclass
class Filters:
    tick: Decimal
    step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    base: str
    quote: str


def parse_filters(info):
    if not info:
        raise RuntimeError("الزوج غير موجود على Binance")
    tick = step = min_qty = None
    min_notional = ZERO
    for f in info["filters"]:
        t = f["filterType"]
        if t == "PRICE_FILTER":
            tick = D(f["tickSize"])
        elif t == "LOT_SIZE":
            step, min_qty = D(f["stepSize"]), D(f["minQty"])
        elif t in ("NOTIONAL", "MIN_NOTIONAL"):
            min_notional = D(f.get("minNotional", "0"))
    if "LIMIT_MAKER" not in info.get("orderTypes", []):
        raise RuntimeError("هذا الزوج لا يدعم أوامر LIMIT_MAKER")
    return Filters(tick, step, min_qty, min_notional, info["baseAsset"], info["quoteAsset"])


# ----------------------------------------------------------------------
# طبقة الاتصال الحقيقية
# ----------------------------------------------------------------------
class LiveExchange:
    paper = False

    def __init__(self, symbol, api_key, api_secret, testnet=False):
        if Client is None:
            raise RuntimeError("ثبّت المكتبة: pip install python-binance")
        self.symbol = symbol
        self.testnet = testnet
        self.client = Client(api_key, api_secret, testnet=testnet)
        try:  # مزامنة الساعة لتجنب الخطأ -1021
            offset = self.client.get_server_time()["serverTime"] - int(time.time() * 1000)
            if hasattr(self.client, "timestamp_offset"):
                self.client.timestamp_offset = offset
        except Exception:
            pass

    def symbol_info(self):
        return self.client.get_symbol_info(self.symbol)

    def book(self):
        t = self.client.get_orderbook_ticker(symbol=self.symbol)
        return D(t["bidPrice"]), D(t["askPrice"])

    def place(self, side, price, qty, client_id):
        try:
            r = self.client.create_order(symbol=self.symbol, side=side, type="LIMIT_MAKER",
                                         price=price, quantity=qty, newClientOrderId=client_id,
                                         newOrderRespType="RESULT")
        except BinanceAPIException as e:
            msg = str(getattr(e, "message", e))
            raise OrderRejected(msg, would_take="immediately match" in msg.lower())
        # ردّ ACK لا يحوي status: الأمر وُضع فعلاً، فلا نرمي خطأ (كان يسبب أوامر مكررة غير مسجلة)
        return {"orderId": int(r["orderId"]), "status": r.get("status", "NEW")}

    def cancel(self, order_id):
        """يعيد (الحالة، الكمية المنفذة)."""
        try:
            r = self.client.cancel_order(symbol=self.symbol, orderId=order_id)
            return r.get("status", "CANCELED"), D(r.get("executedQty", "0"))
        except BinanceAPIException as e:
            if getattr(e, "code", 0) == -2011:  # الأمر لم يعد مفتوحاً
                o = self.get_order(order_id)
                return o["status"], o["executedQty"]
            raise

    def open_order_ids(self):
        return {int(o["orderId"]) for o in self.client.get_open_orders(symbol=self.symbol)}

    def open_orders_raw(self):
        return self.client.get_open_orders(symbol=self.symbol)

    def get_order(self, order_id):
        o = self.client.get_order(symbol=self.symbol, orderId=order_id)
        return {"status": o["status"], "executedQty": D(o["executedQty"]),
                "price": D(o["price"]), "side": o["side"]}

    def forget(self, order_id):
        pass

    def maker_fee(self):
        if self.testnet:
            return ZERO
        r = self.client.get_trade_fee(symbol=self.symbol)
        if isinstance(r, list) and r:
            return D(r[0]["makerCommission"])
        return None

    def daily_closes(self, n):
        k = self.client.get_klines(symbol=self.symbol, interval="1d", limit=n + 1)
        return [D(x[4]) for x in k[:-1]]  # الشمعة الأخيرة لم تكتمل

    def hourly_candles(self, n):
        k = self.client.get_klines(symbol=self.symbol, interval="1h", limit=n + 1)
        return [(D(x[2]), D(x[3]), D(x[4])) for x in k[:-1]]  # (high, low, close)

    def balances(self, f):
        b = self.client.get_asset_balance(asset=f.base) or {}
        q = self.client.get_asset_balance(asset=f.quote) or {}
        return (D(b.get("free")) + D(b.get("locked")), D(q.get("free")) + D(q.get("locked")))

    def free_quote(self, f):
        q = self.client.get_asset_balance(asset=f.quote) or {}
        return D(q.get("free") or "0")


# ----------------------------------------------------------------------
# طبقة المحاكاة الحية: أسعار Binance الحقيقية + دفتر أوامر افتراضي
# ----------------------------------------------------------------------
class PaperExchange:
    paper = True

    def __init__(self, symbol, paper_state, public_client=None, fee_client=None, simulated_fee=None):
        self.symbol = symbol
        self.ps = paper_state
        self.client = public_client
        self.fee_client = fee_client
        self.simulated_fee = simulated_fee
        self.last_book = None
        self.ps.setdefault("next_id", 1)
        self.ps.setdefault("orders", {})
        self.ps.setdefault("quote", "0")
        self.ps.setdefault("quote_locked", "0")
        self.ps.setdefault("base", "0")
        self.ps.setdefault("base_locked", "0")

    def _g(self, k):
        return D(self.ps[k])

    def _s(self, k, v):
        self.ps[k] = str(v)

    def symbol_info(self):
        return self.client.get_symbol_info(self.symbol)

    def book(self):
        t = self.client.get_orderbook_ticker(symbol=self.symbol)
        self.last_book = (D(t["bidPrice"]), D(t["askPrice"]))
        return self.last_book

    def simulate(self, bid, ask):
        """تنفيذ محافظ: الشراء يُنفَّذ عندما ينزل أفضل عرض شراء تحت سعرنا، والبيع عندما يصعد أفضل عرض بيع فوقه."""
        for o in self.ps["orders"].values():
            if o["status"] != "NEW":
                continue
            p, q = D(o["price"]), D(o["qty"])
            if o["side"] == "BUY" and bid < p:
                o["status"], o["executedQty"] = "FILLED", str(q)
                self._s("quote_locked", self._g("quote_locked") - p * q)
                self._s("base", self._g("base") + q)
            elif o["side"] == "SELL" and ask > p:
                o["status"], o["executedQty"] = "FILLED", str(q)
                self._s("base_locked", self._g("base_locked") - q)
                self._s("quote", self._g("quote") + p * q)

    def place(self, side, price, qty, client_id):
        p, q = D(price), D(qty)
        bid, ask = self.last_book or self.book()
        if side == "BUY" and p >= ask:
            raise OrderRejected("Order would immediately match and take.", True)
        if side == "SELL" and p <= bid:
            raise OrderRejected("Order would immediately match and take.", True)
        if side == "BUY":
            if self._g("quote") < p * q:
                raise OrderRejected("Account has insufficient balance (paper).")
            self._s("quote", self._g("quote") - p * q)
            self._s("quote_locked", self._g("quote_locked") + p * q)
        else:
            if self._g("base") < q:
                raise OrderRejected("Account has insufficient balance (paper).")
            self._s("base", self._g("base") - q)
            self._s("base_locked", self._g("base_locked") + q)
        oid = int(self.ps["next_id"])
        self.ps["next_id"] = oid + 1
        self.ps["orders"][str(oid)] = {"side": side, "price": str(p), "qty": str(q),
                                      "status": "NEW", "executedQty": "0", "cid": client_id}
        return {"orderId": oid, "status": "NEW"}

    def cancel(self, order_id):
        o = self.ps["orders"].get(str(order_id))
        if not o:
            return "CANCELED", ZERO
        if o["status"] == "NEW":
            p, q = D(o["price"]), D(o["qty"])
            if o["side"] == "BUY":
                self._s("quote_locked", self._g("quote_locked") - p * q)
                self._s("quote", self._g("quote") + p * q)
            else:
                self._s("base_locked", self._g("base_locked") - q)
                self._s("base", self._g("base") + q)
            o["status"] = "CANCELED"
        return o["status"], D(o["executedQty"])

    def open_order_ids(self):
        return {int(k) for k, o in self.ps["orders"].items() if o["status"] == "NEW"}

    def open_orders_raw(self):
        return []

    def get_order(self, order_id):
        o = self.ps["orders"].get(str(order_id))
        if not o:
            return {"status": "CANCELED", "executedQty": ZERO, "price": ZERO, "side": "BUY"}
        return {"status": o["status"], "executedQty": D(o["executedQty"]),
                "price": D(o["price"]), "side": o["side"]}

    def forget(self, order_id):
        o = self.ps["orders"].get(str(order_id))
        if o and o["status"] != "NEW":
            del self.ps["orders"][str(order_id)]

    def maker_fee(self):
        if self.simulated_fee is not None:
            return D(self.simulated_fee)
        if self.fee_client is not None:
            try:
                r = self.fee_client.get_trade_fee(symbol=self.symbol)
                if r:
                    return D(r[0]["makerCommission"])
            except Exception as e:
                log.warning("Fee check failed in dry-run: %s", e)
        return None  # غير معروفة (لا توجد مفاتيح API)

    def daily_closes(self, n):
        k = self.client.get_klines(symbol=self.symbol, interval="1d", limit=n + 1)
        return [D(x[4]) for x in k[:-1]]

    def hourly_candles(self, n):
        k = self.client.get_klines(symbol=self.symbol, interval="1h", limit=n + 1)
        return [(D(x[2]), D(x[3]), D(x[4])) for x in k[:-1]]

    def balances(self, f):
        return (self._g("base") + self._g("base_locked"),
                self._g("quote") + self._g("quote_locked"))

    def free_quote(self, f):
        return self._g("quote")


# ----------------------------------------------------------------------
# الحماية بالعقود الدائمة (بيع على المكشوف خارج نطاق الشبكة)
# ----------------------------------------------------------------------
class PaperHedge:
    """عقد بيع افتراضي: للمحاكاة والاختبار التاريخي. الرسوم Taker، والتمويل غير محتسب."""

    def __init__(self, state, fee=D("0.0005")):
        self.st = state
        self.fee = fee
        self.st.setdefault("qty", "0")
        self.st.setdefault("entry", "0")
        self.st.setdefault("realized", "0")
        self.st.setdefault("fees", "0")
        self.st.setdefault("opens", 0)

    @property
    def qty(self):
        return D(self.st["qty"])

    def _fee(self, notional):
        f = notional * self.fee
        self.st["fees"] = str(D(self.st["fees"]) + f)
        self.st["realized"] = str(D(self.st["realized"]) - f)

    def set_short(self, target, price):
        """يضبط حجم البيع على المكشوف إلى target بسعر price."""
        q, entry = self.qty, D(self.st["entry"])
        if target == q:
            return
        if target > q:  # زيادة البيع
            add = target - q
            entry = (entry * q + price * add) / target if target > 0 else ZERO
            self._fee(add * price)
            if q == 0:
                self.st["opens"] += 1
        else:  # تقليص/إغلاق
            red = q - target
            pnl = (entry - price) * red
            self.st["realized"] = str(D(self.st["realized"]) + pnl)
            self._fee(red * price)
            if target == 0:
                entry = ZERO
        self.st["qty"], self.st["entry"] = str(target), str(entry)

    def protect(self, release_price):
        self.st["stop_price"] = str(release_price)

    def cancel_protect(self):
        self.st.pop("stop_price", None)

    def sync(self):
        return None  # المحاكاة لا تتغير خارج البوت

    def margin_ok(self, notional):
        return True, None, None

    def unrealized(self, price):
        return (D(self.st["entry"]) - price) * self.qty

    def total_pnl(self, price):
        return D(self.st["realized"]) + self.unrealized(price)


# ----------------------------------------------------------------------
# الصفقة
# ----------------------------------------------------------------------
DEC_FIELDS = ("buy_price", "order_value", "qty", "cost", "sell_price", "offset")


@dataclass
class Trade:
    id: int
    kind: str                     # GRID أو BOTTOM
    status: str
    buy_price: Decimal
    order_value: Decimal
    qty: Decimal = ZERO           # الكمية المملوكة (بعد الشراء)
    cost: Decimal = ZERO          # التكلفة الفعلية بالدولار للكمية المتبقية
    sell_price: Decimal = ZERO
    order_id: int = None
    client_id: str = ""
    stuck: bool = False
    offset: Decimal = ZERO        # ما خُصم من التكلفة عبر صندوق التخفيض
    winding: bool = False         # طبقة قاع في طور الإغلاق (لا يُعاد شراؤها)
    fragment: bool = False        # جزء منفذ جزئياً (يُغلق بعد البيع)
    stopping: bool = False        # خروج بوقف الخسارة (يُباع بسعر السوق كـ Maker)
    retry_at: float = 0.0         # لا إعادة محاولة قبل هذا الوقت (بعد رفض لنقص الرصيد)
    funded: bool = False          # طبقة مموّلة من صندوق الأرباح (يعود مالها للصندوق إن أُلغيت قبل الشراء)
    bridge: bool = False          # طبقة "جسر" من الاحتياط تسد الفجوة بين نهاية الشبكة وفتح الاحتياط
    recall: bool = False          # طبقة صندوق طُلب استرجاعها: تكمل بيعها ثم يعود مالها للصندوق
    sup2: bool = False            # طبقة "دعم ثانٍ" تحت الاحتياط (من الأرباح، تتسع وتضيق كالشبكة الأساسية)
    top_boost: bool = False       # طبقة عليا مكبّرة من مال الطبقات السفلية (TOP_SHIFT)
    opened_at: float = 0.0

    def to_dict(self):
        d = asdict(self)
        for k in DEC_FIELDS:
            d[k] = str(d[k])
        return d

    @classmethod
    def from_dict(cls, d):
        names = {f.name for f in fields(cls)}
        d = {k: v for k, v in d.items() if k in names}
        for k in DEC_FIELDS:
            if k in d:
                d[k] = D(d[k])
        return cls(**d)


# ----------------------------------------------------------------------
# المحرك
# ----------------------------------------------------------------------
class Engine:
    def __init__(self, symbol, dry_run, settings, notify, exchange=None, state_dir="."):
        self.symbol = symbol
        self.dry_run = dry_run
        self.s = settings
        self.notify = notify  # notify(level, title, body, push=True)
        self.control = STOPPED
        self.state_file = os.path.join(state_dir, f"state_{symbol}_{'dry' if dry_run else 'live'}.json")
        self._load_state()
        self.ex = exchange or self._build_exchange()
        self.f = None
        self.bid = self.ask = ZERO
        self.last_fee_check = 0.0
        self.fee_unknown_warned = False
        self.last_error = ""
        self.last_balance = (ZERO, ZERO)
        self.last_balance_at = 0.0

    # ---------------- الحالة ----------------
    def _load_state(self):
        st = {}
        if os.path.exists(self.state_file):
            with open(self.state_file, "r", encoding="utf-8") as fh:
                st = json.load(fh)
        self.initialized = st.get("initialized", False)
        self.next_trade_id = st.get("next_trade_id", 1)
        self.order_seq = st.get("order_seq", 1)
        self.trades = [Trade.from_dict(t) for t in st.get("trades", [])]
        self.realized = D(st.get("realized", "0"))
        self.cycles = st.get("cycles", 0)
        self.grid_cycles = st.get("grid_cycles", 0)
        self.bottom_cycles = st.get("bottom_cycles", 0)
        self.bottom_profit_total = D(st.get("bottom_profit_total", "0"))
        self.offset_pool = D(st.get("offset_pool", "0"))
        self.offset_used_total = D(st.get("offset_used_total", "0"))
        self.compound_pending = D(st.get("compound_pending", "0"))
        # صندوق الأرباح: كل ربح يدخله وأنت تقرر مصيره (يُرحَّل إليه رصيد الصندوقين القديمين أول مرة)
        if "fund" in st:
            self.fund = D(st.get("fund", "0"))
        else:
            self.fund = self.offset_pool + (self.compound_pending if str(getattr(self.s, "COMPOUND_MODE", "")).upper() == "LAYERS" else ZERO)
            self.offset_pool = ZERO
            self.compound_pending = ZERO
        self.fund_withdrawn = D(st.get("fund_withdrawn", "0"))
        if not st.get("fund_rebased"):
            # مرة واحدة: كل الأرباح المحققة السابقة (غير المستثمرة وغير المسحوبة) تدخل الصندوق
            self.fund = max(self.fund, D(st.get("realized", "0")) - D(st.get("capital_bonus", "0")) - self.fund_withdrawn)
        self.capital_bonus = D(st.get("capital_bonus", "0"))
        self.extra_layers = st.get("extra_layers", 0)
        self.reserve_in_use = D(st.get("reserve_in_use", "0"))
        self.fee_frozen = st.get("fee_frozen", False)
        self.maker_fee = D(st["maker_fee"]) if st.get("maker_fee") is not None else None
        self.start_equity = D(st["start_equity"]) if st.get("start_equity") else None
        self.started_at = st.get("started_at", time.time())
        self.history = st.get("history", [])
        self.paper = st.get("paper", {})
        self.stuck_alerted = set(st.get("stuck_alerted", []))
        # الحمايات
        self.trend_bearish = st.get("trend_bearish", False)
        self.trend_ma = D(st["trend_ma"]) if st.get("trend_ma") else None
        self.crash_until = st.get("crash_until", 0.0)
        self.buys_blocked = st.get("buys_blocked", False)
        self.stop_exits = st.get("stop_exits", 0)
        self.stop_loss_total = D(st.get("stop_loss_total", "0"))
        self.hedge_state = st.get("hedge", {})
        self.hedge_on = st.get("hedge_on", False)
        self.hedge_trigger = D(st["hedge_trigger"]) if st.get("hedge_trigger") else None
        self.hedge = None
        self.hedge_opened_at = st.get("hedge_opened_at", 0.0)
        self.recentering = st.get("recentering", False)
        self.recenters = st.get("recenters", 0)
        self.pending_respace = False
        self.rotating = st.get("rotating", False)
        self.boost_mult = D(st.get("boost_mult", "1"))
        self.regime_dir, self.regime_er = "up", ZERO
        self.day_key = st.get("day_key", "")
        self.stable_blocked = st.get("stable_blocked", False)
        self.stable_checked_at, self.stable_price = 0.0, None
        self.daily_log = st.get("daily_log", [])
        self.day_start_realized = D(st.get("day_start_realized", "0"))
        self.day_start_cycles = st.get("day_start_cycles", 0)
        self.boost_info = st.get("boost_info", {})
        self.boost_checked_at = 0.0
        self.boost_window = deque()
        self.caution = {"fast": 0, "layers": 0, "min": 0, "checks": 0}   # إحصاء الحذر اليومي
        self.boost_paused_until = min(st.get("boost_paused_until", 0.0),
                                      time.time() + float(getattr(self.s, "RANGE_BOOST_PAUSE_SEC", 1800)))
        self.hunt_cycles = st.get("hunt_cycles", 0)
        self.hedge_extra_qty = D(st.get("hedge_extra_qty", "0"))
        self.dyn_step = D(st["dyn_step"]) if st.get("dyn_step") else None
        self.dyn_sell_step = D(st["dyn_sell_step"]) if st.get("dyn_sell_step") else None
        self.regime = st.get("regime", {})
        self.regime_checked_at = 0.0
        self.trend_checked_at = 0.0
        self.price_window = deque()
        self.sg = st.get("sell_grid", {})  # جانب العملات (بيع ثم شراء)
        self.ub = None             # الحزام العلوي (محاكاة على الأسعار الحية)
        self.ub_state = st.get("upbelt", {})
        self.ub_logged = 0.0

    def save_state(self):
        st = self.state_dict()
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        os.replace(tmp, self.state_file)  # كتابة ذرّية: لا يتلف الملف عند انقطاع الكهرباء

    def state_dict(self):
        return {
            "symbol": self.symbol, "initialized": self.initialized,
            "next_trade_id": self.next_trade_id, "order_seq": self.order_seq,
            "trades": [t.to_dict() for t in self.trades],
            "realized": str(self.realized), "cycles": self.cycles,
            "grid_cycles": self.grid_cycles, "bottom_cycles": self.bottom_cycles,
            "bottom_profit_total": str(self.bottom_profit_total),
            "offset_pool": str(self.offset_pool), "offset_used_total": str(self.offset_used_total),
            "compound_pending": str(self.compound_pending), "capital_bonus": str(self.capital_bonus),
            "fund": str(self.fund), "fund_withdrawn": str(self.fund_withdrawn), "fund_rebased": True,
            "extra_layers": self.extra_layers, "reserve_in_use": str(self.reserve_in_use),
            "fee_frozen": self.fee_frozen,
            "maker_fee": None if self.maker_fee is None else str(self.maker_fee),
            "start_equity": None if self.start_equity is None else str(self.start_equity),
            "started_at": self.started_at, "history": self.history[-500:],
            "paper": self.paper, "stuck_alerted": list(self.stuck_alerted),
            "trend_bearish": self.trend_bearish,
            "trend_ma": None if self.trend_ma is None else str(self.trend_ma),
            "crash_until": self.crash_until, "buys_blocked": self.buys_blocked,
            "stop_exits": self.stop_exits, "stop_loss_total": str(self.stop_loss_total),
            "hedge": self.hedge_state, "hedge_on": self.hedge_on,
            "hedge_opened_at": self.hedge_opened_at, "recentering": self.recentering, "recenters": self.recenters,
            "hunt_cycles": self.hunt_cycles, "rotating": self.rotating, "boost_mult": str(self.boost_mult), "boost_info": self.boost_info, "day_key": self.day_key, "day_start_realized": str(self.day_start_realized),
            "day_start_cycles": self.day_start_cycles, "boost_paused_until": self.boost_paused_until, "hedge_extra_qty": str(self.hedge_extra_qty),
            "dyn_step": None if self.dyn_step is None else str(self.dyn_step),
            "dyn_sell_step": None if self.dyn_sell_step is None else str(self.dyn_sell_step), "regime": self.regime,
            "hedge_trigger": None if self.hedge_trigger is None else str(self.hedge_trigger),
            "sell_grid": self.sg,
            "upbelt": self.ub_state,
            "stable_blocked": self.stable_blocked, "daily_log": self.daily_log[-400:],
            "saved_at": time.time(),
        }

    def _build_exchange(self):
        s = self.s
        if self.dry_run:
            if not self.paper:
                self.paper.update({"quote": str(D(s.ACTIVE_CAPITAL) + D(s.RESERVE_CAPITAL)), "base": "0"})
            public = Client(None, None)
            fee_client = Client(s.API_KEY, s.API_SECRET) if (s.API_KEY and s.API_SECRET) else None
            return PaperExchange(self.symbol, self.paper, public, fee_client, s.DRY_RUN_SIMULATED_MAKER_FEE)
        if not (s.API_KEY and s.API_SECRET):
            raise RuntimeError("التداول الحقيقي يتطلب BINANCE_API_KEY و BINANCE_API_SECRET على الخادم")
        return LiveExchange(self.symbol, s.API_KEY, s.API_SECRET, s.USE_TESTNET)

    # ---------------- مساعدات ----------------
    def step_pct(self, kind):
        if kind == "HUNT":
            if self.rotating and not self.hedge_on:
                return D(getattr(self.s, "ROTATE_STEP_PERCENT", 0.7) or 0.7) / HUNDRED
            return D(getattr(self.s, "HUNT_STEP_PERCENT", 0.7)) / HUNDRED
        if kind == "GRID" and self.dyn_step is not None and (getattr(self.s, "ADAPTIVE_STEP", False)
                                                              or str(getattr(self.s, "STEP_MODE", "MANUAL")).upper() == "AUTO"):
            return self.dyn_step
        if kind == "BOTTOM" and getattr(self.s, "BOTTOM_ADAPTIVE", False):
            # الاحتياط المتكيّف: 1% في الهبوط الهادئ ويتسع مع قوة الاتجاه حتى BOTTOM_STEP_MAX
            tr = getattr(self, "trend_strength", ZERO) or ZERO
            b = D(str(self.s.BOTTOM_STEP_PERCENT)) / HUNDRED
            mx = D(str(getattr(self.s, "BOTTOM_STEP_MAX", 3.0))) / HUNDRED
            return min(mx, b * (ONE + D(str(getattr(self.s, "BOTTOM_TREND_K", 2))) * tr))
        return D(self.s.GRID_STEP_PERCENT if kind == "GRID" else self.s.BOTTOM_STEP_PERCENT) / HUNDRED

    def sell_pct(self, kind):
        """هدف البيع: يتبع التذبذب فقط (½σ) لالتقاط الارتدادات الصغيرة حتى في الهبوط؛ الشراء يتسع مع الاتجاه."""
        if (kind == "GRID" and self.dyn_sell_step is not None and getattr(self.s, "SELL_FOLLOWS_NOISE", True)
                and str(getattr(self.s, "STEP_MODE", "MANUAL")).upper() == "AUTO"):
            return self.dyn_sell_step
        if kind == "BOTTOM" and getattr(self.s, "BOTTOM_ADAPTIVE", False):
            # البيع: يضيق في الهدوء (يدور أسرع) ويتسع مع الاتجاه حتى الفارق الأساسي
            tr = getattr(self, "trend_strength", ZERO) or ZERO
            lo = D(str(getattr(self.s, "BOTTOM_SELL_MIN", 0.5))) / HUNDRED
            if getattr(self.s, "BOTTOM_SELL_UPTREND", False):
                # البيع يقيس قوة الارتداد: صغير في العرضي/الهبوط، ويتسع كلما قوي الصعود
                up = tr if getattr(self, "regime_dir", "") == "up" else ZERO
                hi = D(str(getattr(self.s, "BOTTOM_SELL_MAX", 2.0))) / HUNDRED
                return lo + (hi - lo) * up
            if getattr(self.s, "BOTTOM_SELL_FIXED", False):
                return lo                                   # بيع دائماً بفارق صغير لالتقاط التذبذبات
            b = D(str(self.s.BOTTOM_STEP_PERCENT)) / HUNDRED
            return min(b, lo + (b - lo) * tr)
        return self.step_pct(kind)

    def grid_fill(self):
        """نسبة طبقات الشبكة الممتلئة (عملات تنتظر البيع) من مجموع طبقات الشبكة."""
        slots = [t for t in self.trades if t.kind == "GRID" and not t.fragment]
        if not slots:
            return ZERO
        return D(sum(1 for t in slots if t.qty > 0)) / D(len(slots))

    def grid_exhausted(self):
        """كل طبقات الشبكة الأساسية ممتلئة (عملات) — لا شراء متبقٍ فيها."""
        slots = [t for t in self.trades if t.kind == "GRID" and not t.fragment]
        return bool(slots) and all(t.qty > 0 for t in slots)

    def fill_mult(self):
        """مسافة الشراء تتضاعف كلما امتلأت الشبكة أكثر: حفظ الذخيرة في الهبوط البطيء دون المساس بالعرضي."""
        if not getattr(self.s, "FILL_SPACING", False):
            return ONE
        f = self.grid_fill()
        start = D(str(getattr(self.s, "FILL_START", 0.25)))
        dbl = D(str(getattr(self.s, "FILL_DOUBLE", 0.25)))
        if f <= start or dbl <= 0:
            return ONE
        m = D(2) ** ((f - start) / dbl)
        return min(m, D(str(getattr(self.s, "FILL_MAX_MULT", 10))))

    def fill_gap(self, step):
        """المسافة الأساسية × مضاعف الامتلاء، بسقف: التوسيع لا يتجاوز FILL_GAP_MAX ولا يُضرب فوق مسافة الاتجاه الواسعة."""
        m = self.fill_mult()
        if m <= ONE:
            return step
        cap = D(str(getattr(self.s, "FILL_GAP_MAX", 1.2))) / HUNDRED
        return max(step, min(step * m, cap))

    def layer_gap(self, depth):
        """المسافة إلى الطبقة رقم depth تحت السابقة: كثيفة قرب السعر ومتباعدة كلما نزلنا."""
        g = D(getattr(self.s, "GRID_TIER_GROWTH", 1) or 1)
        return self.fill_gap(self.step_pct("GRID") * (g ** max(0, depth - 1)))

    def track_settle(self):
        now = time.time()
        w = getattr(self, "settle_window", None)
        if w is None:
            w = self.settle_window = deque()
        mid = (self.bid + self.ask) / 2
        if not w or now - w[-1][0] >= 20:
            w.append((now, mid))
        horizon = float(getattr(self.s, "SETTLE_MINUTES", 30)) * 60
        while w and w[0][0] < now - horizon - 60:
            w.popleft()

    def settled(self):
        """هل السعر مستقر (نطاق ضيق) منذ SETTLE_MINUTES دون تنفيذ أي شراء، ولا هبوط سريع؟"""
        if not getattr(self.s, "SETTLE_ENABLED", False):
            return False
        now = time.time()
        horizon = float(getattr(self.s, "SETTLE_MINUTES", 30)) * 60
        w = getattr(self, "settle_window", None)
        if not w or now - w[0][0] < horizon or now < getattr(self, "fast_until", 0):
            return False
        if now - getattr(self, "last_buy_fill", 0) < horizon:
            return False
        ps = [p for t, p in w if t >= now - horizon]
        hi_p, lo_p = max(ps), min(ps)
        self._settle_range = (hi_p - lo_p) / lo_p
        return self._settle_range <= D(str(getattr(self.s, "SETTLE_RANGE_PERCENT", 0.8))) / HUNDRED

    def long_down(self):
        """هل السعر تحت متوسط آخر LONG_HOURS ساعة (اتجاه هابط طويل)؟ يُحدَّث كل ساعة."""
        now = time.time()
        if now - getattr(self, "_long_at", 0) >= 3600:
            self._long_at = now
            try:
                k = self.ex.hourly_candles(int(getattr(self.s, "LONG_HOURS", 168)))
                if len(k) >= 24:
                    avg = sum((c for _, _, c in k), ZERO) / D(len(k))
                    self._long_down = k[-1][2] < avg
            except Exception as e:
                log.warning("Long trend data error: %s", e)
        return getattr(self, "_long_down", False)

    def update_regime(self):
        """يقيس حالة السوق كل ساعة: ATR (قوة التذبذب) + Efficiency Ratio (عرضي أم اتجاه)."""
        auto = str(getattr(self.s, "STEP_MODE", "MANUAL")).upper() == "AUTO"
        if not getattr(self.s, "ADAPTIVE_STEP", False) and not auto:
            self.dyn_step = None
            return
        now = time.time()
        if self.dyn_step is not None and now - self.regime_checked_at < (900 if auto else 3600):
            return
        self.regime_checked_at = now
        n = int(self.s.ATR_HOURS)
        try:
            k = self.ex.hourly_candles(n)
        except Exception as e:
            log.warning("Regime data error: %s", e)
            return
        if len(k) < max(3, n // 2):
            return
        atr = sum(((h - l) / c for h, l, c in k), ZERO) / D(len(k))
        closes = [c for _, _, c in k]
        path = sum((abs(closes[i] - closes[i - 1]) for i in range(1, len(closes))), ZERO)
        er = abs(closes[-1] - closes[0]) / path if path > 0 else ZERO
        lo, hi = D(self.s.STEP_MIN_PERCENT) / HUNDRED, D(self.s.STEP_MAX_PERCENT) / HUNDRED
        trend_down = er >= D(self.s.ER_TREND_THRESHOLD) and closes[-1] < closes[0]
        if auto:
            # المسافة = نصف التذبذب الساعي × (1 + 3 × قوة الاتجاه)، والاتجاه القصير (3 ساعات) يكتشف البداية بسرعة
            sc = closes[-4:]
            sp = sum((abs(sc[i] - sc[i - 1]) for i in range(1, len(sc))), ZERO)
            er_s = abs(sc[-1] - sc[0]) / sp if sp > 0 else ZERO
            if getattr(self.s, "TREND_Z", False):
                # الاتجاه القصير يُقبل فقط إذا كانت الحركة أكبر من الضجيج المتوقع:
                # z = |الحركة خلال 3 ساعات| ÷ (التذبذب الساعي × √3) — حركة عادية ≈ 1، اتجاه حقيقي ≥ 2
                z = abs(sc[-1] - sc[0]) / sc[0] / (atr * D(3).sqrt()) if atr > 0 else ZERO
                zmin, zmax = D(str(getattr(self.s, "TREND_Z_MIN", 1.2))), D(str(getattr(self.s, "TREND_Z_FULL", 2.5)))
                er_s = er_s * min(ONE, max(ZERO, (z - zmin) / (zmax - zmin)))
            er_eff = max(er, er_s)
            if getattr(self.s, "DRIFT_DETECT", False):
                # الهبوط البطيء: نزول متراكم على ساعات أكبر من الضجيج المتوقع لتلك المدة (لا تراه نافذة 3 ساعات)
                hrs = int(getattr(self.s, "DRIFT_HOURS", 8))
                if len(closes) > hrs and atr > 0:
                    c0 = closes[-hrs - 1]
                    if closes[-1] < c0:
                        zd = (c0 - closes[-1]) / c0 / (atr * D(hrs).sqrt())
                        dmin, dmax = D(str(getattr(self.s, "DRIFT_Z_MIN", 1.0))), D(str(getattr(self.s, "DRIFT_Z_FULL", 2.0)))
                        er_d = min(ONE, max(ZERO, (zd - dmin) / (dmax - dmin)))
                        if er_d > er_eff:
                            er_eff = er_d
                            sc = closes[-hrs - 1:]   # اتجاه النافذة الأطول هو المعتمد
                            er_s = er_d
            tick_floor = D(3) * self.f.tick / closes[-1] if self.f else ZERO
            frac = D(str(getattr(self.s, "STEP_SIGMA_FRACTION", 0.5)))
            base = max(lo, tick_floor, atr * frac)
            th = D(str(getattr(self.s, "RANGE_ER_THRESHOLD", 0.3) or 0.3))
            trend = max(ZERO, (er_eff - th) / (ONE - th))   # 0 في العرضي (لا تباعد)، 1 في الاتجاه الصافي
            if time.time() < getattr(self, "fast_until", 0):
                trend = max(trend, D(str(getattr(self.s, "FAST_TREND", 0.6))))   # بعد هبوط سريع: لا نضيّق قبل التهدئة
            # هدوء شديد: تذبذب صغير وبلا اتجاه → أصغر فارق ممكن (أياً كان اليوم)
            self.calm = bool(getattr(self.s, "CALM_ENABLED", False)
                             and er_eff < D(str(getattr(self.s, "CALM_ER", 0.15)))
                             and atr < D(str(getattr(self.s, "CALM_ATR_PERCENT", 0.5))) / HUNDRED)
            if self.calm:
                base = max(tick_floor, D(str(getattr(self.s, "CALM_STEP_PERCENT", 0.08))) / HUNDRED)
            if trend > 0 and self.settled():
                # استقرار بعد هبوط: السعر يتذبذب في نطاق ضيق منذ 30 دقيقة دون لمس أي أمر شراء → نعامله كعرضي
                log.info("Settled after move: range %.2f%% in %d min — buys move closer", float(self._settle_range * 100), int(getattr(self.s, "SETTLE_MINUTES", 30)))
                trend = ZERO
                self.pending_respace = True
            step = min(hi, base * (ONE + D(3) * trend))      # الشراء: يتسع فقط حين يبدأ اتجاه حقيقي
            self.dyn_sell_step = min(hi, base)              # البيع: يتبع التذبذب فقط
            self.trend_strength = trend
            self.caution["checks"] += 1
            if trend > 0 or time.time() < getattr(self, "fast_until", 0):
                self.caution["min"] += 15          # الفحص كل 15 دقيقة تقريباً
            if getattr(self.s, "SMART_LAYERS", False):
                # الطبقات الذكية: قليلة وكبيرة في الهدوء، كثيرة وصغيرة كلما قوي الاتجاه أو التذبذب
                daily = atr * D("4.9")                       # الحركة اليومية المتوقعة
                vol = min(ONE, max(ZERO, (daily - D("0.02")) / D("0.08")))   # 2% → 0 ، 10% → 1
                f = max(trend, vol)
                # يرتفع فوراً (حماية) وينخفض ببطء (نصف عمر ~2 ساعة) لتفادي الإلغاءات المتكررة
                f = max(f, getattr(self, "smart_f", f) * D(str(getattr(self.s, "LAYERS_DECAY", 0.85))))
                self.smart_f = f
                lo_n, hi_n = int(getattr(self.s, "LAYERS_MIN", 8)), int(getattr(self.s, "LAYERS_MAX", 30))
                n = int((D(lo_n) + D(hi_n - lo_n) * f).to_integral_value())
                free_min = int(getattr(self.s, "LAYERS_FREE_MIN", 0) or 0)
                if free_min > 0:
                    # الطبقات العالقة لا تُحسب على حساب الشبكة: يبقى دائماً free_min طبقة حرة قرب السعر
                    filled = sum(1 for t in self.slots("GRID") if t.status == SELL_OPEN)
                    n = min(hi_n + free_min, max(n, filled + free_min))
                if getattr(self.s, "LONG_GUARD", False) and self.long_down():
                    # هبوط طويل المدى (السعر تحت متوسط أسبوع): لا تقليص للطبقات حتى في الهدوء
                    n = max(n, int(getattr(self.s, "LONG_GUARD_LAYERS", 20)))
                cur = getattr(self, "smart_n", None)
                if cur is None or abs(n - cur) >= int(getattr(self.s, "LAYER_HYST", 3)):
                    if cur is not None:
                        log.info("Smart layers %s → %s (daily %.1f%%, trend %.2f)", cur, n, float(daily * 100), float(trend))
                    prev_n = self.n_layers()
                    self.smart_n = n
                    if self.initialized and n != prev_n:
                        self.apply_layer_change(n > prev_n)
            self.regime_dir = "down" if closes[-1] < closes[0] else "up"
            if getattr(self.s, "GRID_DIR_AWARE", False):
                # اتجاه النافذة الأقوى (القصيرة إن كانت هي من كشف الاتجاه)
                up = (sc[-1] > sc[0]) if er_s > er else (closes[-1] > closes[0])
                self.regime_dir = "up" if up else "down"
                if up and trend >= D(str(getattr(self.s, "G2_MIN_TREND", 0))):   # صعود حقيقي: الشراء قريب، والبيع يتسع مع قوة الصعود
                    step = base
                    smax = D(str(getattr(self.s, "GRID_SELL_MAX", 1.0))) / HUNDRED
                    self.dyn_sell_step = min(hi, base + (smax - base) * trend)
            self.regime_er = er_eff
        else:
            step = min(hi, max(lo, atr * D(self.s.ATR_MULT)))
            if trend_down:
                step = hi  # هبوط باتجاه واضح → أقصى تباعد
        prev = self.dyn_step
        self.dyn_step = step
        if ((getattr(self.s, "RESPACE_ON_REGIME", False) or auto) and prev is not None and self.initialized
                and abs(step - prev) / prev >= D(self.s.RESPACE_CHANGE_RATIO)):
            self.respace_buys()
        self.regime = {"atr_pct": float(atr * 100), "er": float(getattr(self, "regime_er", er)), "step_pct": float(step * 100),
                       "state": "trend_down" if trend_down else ("calm" if step <= lo else "active")}
        if prev is not None and abs(step - prev) / prev > D("0.5"):
            log.info("Adaptive step %.3f%% → %.3f%% (ATR %.2f%%, ER %.2f)", prev * 100, step * 100, atr * 100, er)
        self.reprice_sells()

    # ---------------- تكبير الطبقات القريبة في السوق العرضي ----------------
    def boost_budget(self):
        pct = D(getattr(self.s, "RANGE_BOOST_RESERVE_PERCENT", 50) or 0) / HUNDRED
        if getattr(self, "calm", False):
            pct = D(str(getattr(self.s, "CALM_RESERVE_PERCENT", 100))) / HUNDRED
        base = self.order_value("GRID")
        held = sum((max(ZERO, t.cost - base) for t in self.trades if t.kind == "GRID" and t.qty > 0), ZERO)
        return max(ZERO, (D(self.s.RESERVE_CAPITAL) - self.reserve_in_use) * pct - held)

    def reprice_sells(self):
        """بيع متحرك: في الصعود يرتفع أمر البيع مع السعر (يبقى فوقه بأدنى ربح) ليصطاد أكبر جزء من الموجة؛
        عند انتهاء الصعود (عرضي/ارتداد) يعود الهدف إلى أدنى ربح حسب حالة السوق، فيبيع مع أول ارتفاع."""
        if not getattr(self.s, "GRID_SELL_TRAIL", False) or not self.can_sell():
            return
        f = self.f
        mid = (self.bid + self.ask) / 2
        base = self.dyn_sell_step or D(str(self.s.STEP_MIN_PERCENT)) / HUNDRED
        up = getattr(self, "regime_dir", "") == "up" and (getattr(self, "trend_strength", ZERO) or ZERO) > 0
        moved = 0
        # في العرضي لا نحرك إلا الأوامر البعيدة عن السعر (بعد صعود سابق)، لا الأوامر العادية القريبة
        for t in [x for x in self.trades if x.kind == "GRID" and x.status == SELL_OPEN and not x.stuck and x.qty > 0]:
            # الهدف حول السعر الحالي (لا تحت سعر الشراء + أدنى ربح): في الصعود بفارق أوسع يتبع قوة الاتجاه،
            # وفي العرضي بأدنى ربح فوق ما يدور عليه السعر — أمر Maker دائماً (بلا رسوم Taker)
            floor_t = ceil_step(t.buy_price * (ONE + base), f.tick)
            target = max(floor_t, ceil_step(mid * (ONE + self.sell_pct("GRID")), f.tick), ceil_step(self.ask, f.tick))
            if abs(target - t.sell_price) <= max(f.tick * 2, t.sell_price * base / 2):
                continue
            if not up and target > t.sell_price:      # في العرضي: لا نطارد السعر صعوداً، نُنزل فقط الأهداف البعيدة
                continue
            if self._cancel(t) == "FILLED" or t.qty <= 0 or t not in self.trades:
                continue
            t.sell_price = target
            self.place_sell(t)
            moved += 1
        if moved:
            log.info("Trailing sells: moved %d (%s)", moved, "up-trend" if up else "back to min")

    def apply_layer_change(self, more):
        self.caution["layers"] += 1
        """تغيير عدد الطبقات دون تجاوز الرصيد: عند الزيادة نصغّر الأوامر أولاً ثم نضيف، وعند النقص نحذف أولاً ثم نكبّر."""
        if self.control != RUNNING or not self.can_buy():
            self.pending_respace = True
            return
        self.force_resize = True
        if more:
            self.respace_buys()
            self.sync_layer_count()
        else:
            self.sync_layer_count()
            self.respace_buys()

    def fast_react(self, now):
        """رد فعل فوري على هبوط سريع: توسيع مسافات الشراء غير المنفذة + طبقات أكثر وأصغر، لمدة ساعة على الأقل."""
        ft = D(str(getattr(self.s, "FAST_TREND", 0.6)))
        self.caution["fast"] += 1
        self.fast_until = now + float(getattr(self.s, "FAST_COOLDOWN_SEC", 3600))
        lo = D(str(self.s.STEP_MIN_PERCENT)) / HUNDRED
        hi = D(str(self.s.STEP_MAX_PERCENT)) / HUNDRED
        base = self.dyn_sell_step or lo
        if self.dyn_step is not None:
            self.dyn_step = min(hi, max(self.dyn_step, base * (ONE + D(3) * ft)))
        self.trend_strength = max(getattr(self, "trend_strength", ZERO) or ZERO, ft)
        if getattr(self.s, "SMART_LAYERS", False) and getattr(self, "smart_n", None):
            self.smart_f = max(getattr(self, "smart_f", ZERO), ft)
            lo_n, hi_n = int(getattr(self.s, "LAYERS_MIN", 8)), int(getattr(self.s, "LAYERS_MAX", 30))
            prev_n = self.n_layers()
            self.smart_n = max(self.smart_n, int((D(lo_n) + D(hi_n - lo_n) * self.smart_f).to_integral_value()))
            if self.initialized and self.smart_n != prev_n:
                self.apply_layer_change(True)
                return
        self.pending_respace = True
        log.info("Fast react: step %s, layers %s", self.dyn_step, self.n_layers())

    def update_boost(self):
        """كلما كان السوق عرضياً أكثر (Efficiency Ratio منخفض) تكبر صفقات الطبقات القريبة من السعر،
        بحد أقصى ما يسمح به جزء الاحتياط المخصص. عند بداية اتجاه يعود الحجم طبيعياً قبل التنفيذ."""
        if not getattr(self.s, "RANGE_BOOST_ENABLED", False):
            if self.boost_mult != ONE:
                self.boost_mult = ONE
                self.boost_info = {}
                self._resize_near_buys()
            return
        now = time.time()
        # حارس فوري: هبوط سريع → إلغاء التكبير حالاً (دون انتظار الفحص الدوري)
        mid = (self.bid + self.ask) / 2
        w = self.boost_window
        if not w or now - w[-1][0] >= 20:
            w.append((now, mid))
        while w and w[0][0] < now - 900:
            w.popleft()
        drop = D(getattr(self.s, "RANGE_BOOST_CRASH_PERCENT", 0.5) or 0.5) / HUNDRED
        fdrop = D(str(getattr(self.s, "FAST_DROP_PERCENT", 0.8))) / HUNDRED
        if (getattr(self.s, "FAST_REACT", False) and now >= getattr(self, "fast_until", 0)
                and w and mid <= max(p for _, p in w) * (ONE - fdrop)):
            self.fast_react(now)
        if self.boost_mult > ONE and w and mid <= max(p for _, p in w) * (ONE - drop):
            self.boost_mult = ONE
            self.boost_info = {**self.boost_info, "mult": 1.0, "paused": True}
            pause = float(getattr(self.s, "RANGE_BOOST_PAUSE_SEC", 1800))
            self.boost_paused_until = now + pause
            self.boost_pause = {"start": now, "top": float(max(p for _, p in w)), "low": float(mid), "low_at": now}
            self._resize_near_buys()
            self.notify("warning", "أُوقف تكبير الصفقات", f"هبوط سريع إلى {mid:.2f}. يعود التكبير حين يستقر السعر.", True)
            return
        if now < self.boost_paused_until:
            bp = getattr(self, "boost_pause", None)
            if bp:
                if float(mid) < bp["low"]:
                    bp["low"], bp["low_at"] = float(mid), now
                calm_for = now - bp["low_at"]
                rebound = (float(mid) - bp["low"]) / max(1e-9, bp["top"] - bp["low"])
                # يعود التكبير مبكراً إذا استقر السعر: 10 دقائق بلا قاع جديد، أو استعاد نصف الهبوط (وبعد 5 دقائق على الأقل)
                if now - bp["start"] >= 300 and (calm_for >= 600 or rebound >= 0.5):
                    log.info("Boost resumed early: %d min without new low, rebound %.0f%%", int(calm_for // 60), rebound * 100)
                    self.boost_paused_until, self.boost_pause, self.boost_checked_at = 0.0, None, 0
                else:
                    return
            else:
                return
        if now - self.boost_checked_at < 900:
            return
        self.boost_checked_at = now
        n = int(getattr(self.s, "RANGE_HOURS", 12) or 12)
        try:
            k = self.ex.hourly_candles(n)
        except Exception as e:
            log.warning("Range boost data error: %s", e)
            return
        if len(k) < max(3, n // 2):
            return
        closes = [c for _, _, c in k]
        path = sum((abs(closes[i] - closes[i - 1]) for i in range(1, len(closes))), ZERO)
        er = abs(closes[-1] - closes[0]) / path if path > 0 else ONE
        th = D(getattr(self.s, "RANGE_ER_THRESHOLD", 0.3) or 0.3)
        mx = max(ONE, D(getattr(self.s, "RANGE_BOOST_MAX", 5) or 1))
        if getattr(self, "calm", False):
            mx = max(mx, D(str(getattr(self.s, "CALM_BOOST_MAX", 20))))  # هدوء شديد: أقصى ما يسمح به الاحتياط
        layers = max(1, int(getattr(self.s, "RANGE_BOOST_LAYERS", 5) or 5))
        strength = min(ONE, max(ZERO, (th - er) / th))  # 0 = اتجاه، 1 = عرضي تماماً
        m = ONE + (mx - ONE) * strength
        base = self.order_value("GRID")
        cap = ONE + self.boost_budget() / (D(layers) * base) if base > 0 else ONE
        m = min(m, cap)
        er = max(er, self.regime_er or ZERO)  # نفس مقياس حالة السوق (يشمل الاتجاه القصير)
        if er < th:
            m = min(ONE + (mx - ONE) * (th - er) / th, cap)  # عرضي: تكبير كامل حسب قوة العرضية
        elif self.regime_dir == "up":
            m = min(ONE + (mx - ONE) / D(2) * max(ZERO, ONE - (er - th) / (ONE - th)), cap)
            m = ONE + (m - ONE) / D(2)  # بداية صعود: نصف القوة (الشراء يحدث في تراجعات صغيرة تُباع بسرعة)
        else:
            m = ONE  # بداية هبوط: المال يعود للاحتياط فوراً
        if self.buys_blocked:
            m = ONE
        m = m.quantize(D("0.01"))
        prev, self.boost_mult = self.boost_mult, m
        self.boost_info = {"er": float(er), "mult": float(m), "cap": float(cap)}
        if prev == ZERO or abs(m - prev) / max(prev, ONE) >= D("0.15"):
            if m != prev:
                log.info("Range boost x%.2f → x%.2f (ER %.2f)", prev, m, er)
            self._resize_near_buys()

    def _near_rank(self, t):
        cands = sorted((x for x in self.trades if x.kind == "GRID" and not x.stuck
                        and x.status in (BUY_OPEN, BUY_PENDING)), key=lambda x: x.buy_price, reverse=True)
        for i, x in enumerate(cands):
            if x is t:
                return i
        return 10 ** 6

    def _resize_near_buys(self):
        layers = max(1, int(getattr(self.s, "RANGE_BOOST_LAYERS", 5) or 5))
        near = sorted((x for x in self.trades if x.kind == "GRID" and not x.stuck and x.status == BUY_OPEN),
                      key=lambda x: x.buy_price, reverse=True)[:layers + 2]
        for t in near:
            if t in self.trades and t.status == BUY_OPEN and self._cancel(t) != "FILLED" and t in self.trades:
                self.place_buy(t)

    def grid_buy_value(self, t):
        base = self.order_value("GRID")
        shift = D(str(getattr(self.s, "TOP_SHIFT", 0) or 0))
        if shift > 0:
            # تكبير أعلى N طبقات من مال أسفل N طبقات؛ لا تكبير جديد ما دامت N طبقات مكبّرة عالقة (لا تكبير ثانٍ بعد النزول)
            n = int(getattr(self.s, "TOP_SHIFT_LAYERS", 10) or 10)
            rank = self._near_rank(t)
            free = sum(1 for x in self.trades if x.kind == "GRID" and not x.stuck and x.status in (BUY_OPEN, BUY_PENDING))
            held = sum(1 for x in self.slots("GRID") if x.status == SELL_OPEN and getattr(x, "top_boost", False))
            if rank < n and held < n:
                t.top_boost = True
                v = base * (ONE + shift)
                if getattr(self.s, "TOP_SHIFT_PLUS_BOOST", False) and self.boost_mult > ONE \
                        and rank < max(1, int(getattr(self.s, "RANGE_BOOST_LAYERS", 5) or 5)):
                    m = self.boost_mult           # تكبير العرضي من الاحتياط فوق تكبير الشبكات السفلية
                    if getattr(self.s, "BOOST_FILL_FADE", False):
                        f, a, b = self.grid_fill(), D(str(getattr(self.s, "FADE_FROM", 0.25))), D(str(getattr(self.s, "FADE_TO", 0.6)))
                        fade = min(ONE, max(ZERO, (b - f) / (b - a))) if b > a else ONE
                        m = ONE + (m - ONE) * fade
                    v = v * m
                return v
            t.top_boost = False
            if rank >= max(n, free - n):
                return base * (ONE - shift)
            return base
        if self.boost_mult > ONE and self._near_rank(t) < max(1, int(getattr(self.s, "RANGE_BOOST_LAYERS", 5) or 5)):
            m = self.boost_mult
            if getattr(self.s, "BOOST_FILL_FADE", False):
                # كلما امتلأت الشبكة يخفّ التكبير: لا نعلّق مال الاحتياط في أعلى هبوط بطيء
                f, a, b = self.grid_fill(), D(str(getattr(self.s, "FADE_FROM", 0.25))), D(str(getattr(self.s, "FADE_TO", 0.6)))
                fade = min(ONE, max(ZERO, (b - f) / (b - a))) if b > a else ONE
                m = ONE + (m - ONE) * fade
            return base * m
        return base

    def n_layers(self):
        """عدد طبقات الشبكة: ثابت من الإعدادات، أو ذكي يتبع المسافة التي يجب تغطيتها."""
        if getattr(self.s, "SMART_LAYERS", False) and getattr(self, "smart_n", None):
            return int(self.smart_n)
        return int(self.s.GRID_LAYERS)

    def order_value(self, kind="GRID"):
        if kind == "GRID":
            return (D(self.s.ACTIVE_CAPITAL) + self.capital_bonus) / D(max(1, self.n_layers()))
        return self.bottom_order_value()

    def bottom_order_value(self):
        alloc = D(self.s.RESERVE_CAPITAL) * D(self.s.BOTTOM_RESERVE_PERCENT) / HUNDRED
        return alloc / D(max(1, int(self.s.BOTTOM_LAYERS)))

    def new_trade(self, kind, buy_price, order_value, **kw):
        t = Trade(id=self.next_trade_id, kind=kind, status=BUY_PENDING, buy_price=buy_price,
                  order_value=order_value, opened_at=time.time(), **kw)
        self.next_trade_id += 1
        self.trades.append(t)
        return t

    def slots(self, kind, include_stuck=True):
        return [t for t in self.trades if t.kind == kind and not t.fragment and not t.winding
                and (include_stuck or not t.stuck)]

    def any_stuck(self):
        return any(t.stuck for t in self.trades)

    def can_buy(self):
        return self.control == RUNNING and not self.fee_frozen and not self.buys_blocked

    def coin_ratio(self):
        """نسبة عملات البوت من رأس ماله فقط (لا يحسب العملات اليدوية في نفس المحفظة)."""
        mid = (self.bid + self.ask) / 2
        held = [t for t in self.trades if t.qty > 0]
        coins = sum((t.qty for t in held), ZERO) * mid
        budget = (D(self.s.ACTIVE_CAPITAL) + D(self.s.RESERVE_CAPITAL) + self.realized - getattr(self, "fund_withdrawn", ZERO))
        cash = max(ZERO, budget - sum((t.cost for t in held), ZERO))
        eq = coins + cash
        return (coins / eq) if eq > 0 else ZERO

    def open_order_count(self):
        return (sum(1 for t in self.trades if t.order_id is not None)
                + sum(1 for sl in self.sg.get("slots", []) if sl.get("oid") is not None))

    def can_buy_trade(self, t):
        """التدوير يعيد شراء ما باعه (لا يزيد التعرض)، والباقي يخضع للحمايات وسقف التعرض."""
        if self.stable_blocked:
            return False
        if t.kind == "HUNT":
            return self.control == RUNNING and not self.fee_frozen and (self.hedge_on or self.rotating)
        if not self.can_buy():
            return False
        cap = D(getattr(self.s, "MAX_COIN_PERCENT", 75) or 100) / HUNDRED
        if cap < ONE and (not getattr(self.s, "CAP_GRID_ONLY", False) or t.kind == "GRID") and self.coin_ratio() >= cap:
            return False  # سقف التعرض: لا تتحول كل الأموال إلى عملة
        if self.open_order_count() >= int(getattr(self.s, "MAX_OPEN_ORDERS", 150) or 150):
            return False  # حد أوامر المنصة: الأولوية لأوامر البيع
        if (t.kind == "BOTTOM" or t.funded) and self.crash_hold():
            return False  # حارس الانهيار: الاحتياط وطبقات الصندوق تنتظر حتى يهدأ السوق
        return True

    def crash_hold(self):
        return bool(getattr(self.s, "CRASH_HOLD_RESERVE", False)) and time.time() < getattr(self, "fast_until", 0)

    def can_sell(self):
        return self.control in (RUNNING, PAUSED)

    def next_cid(self, tag, t):
        self.order_seq += 1
        return f"{self.s.ORDER_TAG}{tag}{t.id}x{self.order_seq}"[:36]

    def net_qty(self, qty):
        """إذا كانت عمولة Maker موجبة تُخصم من العملة المشتراة."""
        fee = self.maker_fee or ZERO
        return floor_step(qty * (ONE - fee), self.f.step) if fee > 0 else qty

    # ---------------- وضع الأوامر ----------------
    def set_error(self, msg):
        self.last_error, self.last_error_at = msg, time.time()
        if getattr(self, "_last_logged", "") != msg or time.time() - getattr(self, "_last_log_at", 0) > 60:
            log.warning(msg)
            self._last_logged, self._last_log_at = msg, time.time()

    def place_buy(self, t):
        t.status = BUY_PENDING
        now = time.time()
        if t.retry_at > now or now < getattr(self, "buy_backoff_until", 0):
            return False          # تهدئة بعد رفض لنقص الرصيد: لا نُغرق Binance بالمحاولات
        if not self.can_buy_trade(t):
            return False
        if t.kind == "GRID" and not t.fragment and (self.boost_mult > ONE or t.order_value > self.order_value("GRID")
                                                   or getattr(self.s, "TOP_SHIFT", 0)):
            t.order_value = self.grid_buy_value(t)
        f = self.f
        if not getattr(self.ex, "paper", False):
            # كل المال مستعمل (عملات أو أوامر مفتوحة): ننتظر بهدوء بدل إرسال أمر يُرفض ويظهر كخطأ
            try:
                free = self.ex.free_quote(f)
            except Exception:
                free = None
            if free is not None and free < f.min_notional * D("1.05"):
                t.retry_at = now + 60
                return False
        price = floor_step(t.buy_price, f.tick)
        shrunk = False
        for _ in range(int(self.s.MAX_REPRICE_ATTEMPTS)):
            if price <= 0:
                return False
            qty = floor_step(t.order_value / price, f.step)
            if qty < f.min_qty:
                qty = f.min_qty
            if qty * price < f.min_notional:
                qty = ceil_step(f.min_notional / price, f.step)
            cid = self.next_cid("BB" if t.kind == "BOTTOM" else "GB", t)
            try:
                r = self.ex.place("BUY", fmt(price, f.tick), fmt(qty, f.step), cid)
            except OrderRejected as e:
                if e.would_take:  # إعادة تسعير بـ Tick واحد نحو الأسفل
                    self.bid, self.ask = self.ex.book()
                    price = min(price - f.tick, floor_step(self.bid, f.tick))
                    continue
                if "insufficient" in str(e).lower() and not shrunk:
                    # الرصيد الحر أقل من حجم الأمر (غالباً بسبب التكبير): نضعه بالمتاح بدل ترك الطبقة فارغة
                    try:
                        free = self.ex.free_quote(f) * D("0.995")
                    except Exception:
                        free = ZERO
                    if free >= f.min_notional * D("1.05") and free < qty * price:
                        shrunk = True
                        t.order_value = free
                        log.info("BUY #%s: shrunk to free balance %.2f $", t.id, free)
                        continue
                self.set_error(f"BUY #{t.id}: {e}")
                if "insufficient" in str(e).lower():
                    t.retry_at = time.time() + 60          # هذه الصفقة: بعد دقيقة
                    self.buy_backoff_until = time.time() + 15  # كل الشراء: تهدئة قصيرة
                else:
                    t.retry_at = time.time() + 60          # أي رفض آخر (فلتر سعر…): لا نكرر كل ثوانٍ
                return False
            t.order_id, t.client_id, t.buy_price, t.status = r["orderId"], cid, price, BUY_OPEN
            return True
        return False

    def place_sell(self, t):
        t.status = SELL_PENDING
        if not self.can_sell():
            return False
        f = self.f
        qty = floor_step(t.qty, f.step)
        price = ceil_step(t.sell_price, f.tick)
        if qty < f.min_qty or qty * price < f.min_notional:
            log.warning("Trade #%s qty %s below exchange minimum — dropped as dust", t.id, qty)
            self.trades.remove(t)
            return False
        tag = "ST" if t.stuck else ("BS" if t.kind == "BOTTOM" else "GS")
        for _ in range(int(self.s.MAX_REPRICE_ATTEMPTS)):
            cid = self.next_cid(tag, t)
            try:
                r = self.ex.place("SELL", fmt(price, f.tick), fmt(qty, f.step), cid)
            except OrderRejected as e:
                if e.would_take:  # إعادة تسعير بـ Tick واحد نحو الأعلى
                    self.bid, self.ask = self.ex.book()
                    price = max(price + f.tick, ceil_step(self.ask, f.tick))
                    continue
                self.set_error(f"SELL #{t.id}: {e}")
                log.warning(self.last_error)
                return False
            t.order_id, t.client_id, t.sell_price, t.status = r["orderId"], cid, price, SELL_OPEN
            return True
        return False

    def _cancel(self, t):
        """يلغي أمر الصفقة. يعيد 'FILLED' إذا نُفّذ قبل الإلغاء (وتمت معالجته)."""
        oid = t.order_id
        if oid is None:
            return "NONE"
        status, exec_qty = self.ex.cancel(oid)
        if status == "FILLED":
            o = self.ex.get_order(oid)
            self.ex.forget(oid)
            self.on_filled(t, o)
            return "FILLED"
        self.ex.forget(oid)
        was_buy = t.status == BUY_OPEN
        t.order_id, t.client_id = None, ""
        t.status = BUY_PENDING if was_buy else SELL_PENDING
        if exec_qty > 0:
            if was_buy:  # تنفيذ جزئي لأمر شراء → صفقة مستقلة تُباع ثم تُغلق
                fr = self.new_trade(t.kind, t.buy_price, exec_qty * t.buy_price, fragment=True)
                fr.qty, fr.cost = self.net_qty(exec_qty), exec_qty * t.buy_price
                fr.sell_price = ceil_step(t.buy_price * (ONE + self.sell_pct(t.kind)), self.f.tick)
                self.place_sell(fr)
            else:
                self.close_cycle(t, exec_qty, t.sell_price)
        return "CANCELED"

    # ---------------- التنفيذ والدورات ----------------
    def sync_orders(self):
        tracked = [t for t in self.trades if t.order_id is not None and t.status in (BUY_OPEN, SELL_OPEN)]
        if not tracked:
            return
        raw = None if getattr(self.ex, "paper", False) else self.ex.open_orders_raw()
        if raw is None:
            open_ids = self.ex.open_order_ids()
        else:
            open_ids = {int(o["orderId"]) for o in raw}
            # تنفيذ جزئي لأوامر ما زالت مفتوحة: يُحتسب في عرض المحفظة فقط، والدورة تُسجَّل عند اكتمال الأمر
            self.partial_exec = {int(o["orderId"]): D(str(o["executedQty"])) for o in raw if D(str(o["executedQty"])) > 0}
        for t in tracked:
            if t not in self.trades or t.order_id in open_ids:
                continue
            oid = t.order_id
            o = self.ex.get_order(oid)
            st = o["status"]
            if st == "FILLED":
                self.ex.forget(oid)
                self.on_filled(t, o)
            elif st in ("CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"):
                self.ex.forget(oid)
                log.warning("Order %s for trade #%s was %s externally", oid, t.id, st)
                was_buy = t.status == BUY_OPEN
                if was_buy and o["executedQty"] > 0:
                    self.on_filled(t, {**o, "status": "FILLED"})
                    continue
                t.order_id = None
                t.status = BUY_PENDING if was_buy else SELL_PENDING
                if not was_buy and o["executedQty"] > 0:
                    self.close_cycle(t, o["executedQty"], t.sell_price)

    def on_filled(self, t, o):
        price, qty = D(o["price"]), D(o["executedQty"])
        t.order_id, t.client_id = None, ""
        if t.status == BUY_OPEN:
            t.buy_price, t.cost = price, price * qty
            t.qty = self.net_qty(qty)
            t.sell_price = ceil_step(price * (ONE + self.sell_pct(t.kind)), self.f.tick)
            t.status = SELL_PENDING
            log.info("BUY  filled #%s %s @ %s → sell @ %s", t.id, qty, price, t.sell_price)
            self.last_buy_fill = time.time()
            self.place_sell(t)
        elif t.status == SELL_OPEN:
            t.status = SELL_PENDING
            self.close_cycle(t, qty, price)

    def close_cycle(self, t, sold_qty, sell_price):
        if t.qty <= 0:
            return
        frac = min(ONE, sold_qty / t.qty)
        cost_part, offset_part = t.cost * frac, t.offset * frac
        fee_cost = sold_qty * sell_price * (self.maker_fee or ZERO)
        profit = sold_qty * sell_price - fee_cost - cost_part + offset_part
        t.qty -= sold_qty
        t.cost -= cost_part
        t.offset -= offset_part
        self.cycles += 1
        if t.kind == "BOTTOM" and not t.stopping:
            self.bottom_cycles += 1
            self.bottom_profit_total += profit
            self.realized += profit
            self.fund += profit         # كل الأرباح تدخل صندوق الأرباح
            label = "BOTTOM"
        else:
            self.grid_cycles += 1
            self.realized += profit
            if not t.stopping:
                self.fund += profit
            label = "STOP" if t.stopping else ("STUCK" if t.stuck else "GRID")
            if t.stopping and profit < 0:
                self.stop_loss_total += -profit
        log.info("SELL filled #%s [%s] %s @ %s  profit=%.4f", t.id, label, sold_qty, sell_price, profit)
        if self.s.NOTIFY_EACH_CYCLE:
            self.notify("info", f"دورة ربح {label}", f"#{t.id} ربح {profit:.3f}$ عند {sell_price}", True)
        if t.stuck and t.qty < self.f.step:
            self.notify("success", "تم بيع صفقة عالقة",
                        f"الصفقة #{t.id} بيعت عند {sell_price} (صافي {profit:.2f}$)", True)

        if t.qty >= self.f.step:  # تنفيذ جزئي — تبقى الكمية المتبقية
            return
        # اكتملت الدورة
        was_stuck = t.stuck or t.stopping
        if t.stopping:
            self.stop_exits += 1
            self.notify("warning", "وقف خسارة منفّذ",
                        f"الصفقة #{t.id} أُغلقت عند {sell_price} (الخسارة الإجمالية للوقف {self.stop_loss_total:.2f}$)", True)
        t.stopping = False
        self.stuck_alerted.discard(t.id)
        if t.kind == "BOTTOM" and t.bridge and not t.fragment:
            if self.grid_exhausted():   # ما زالت الشبكة ممتلئة: الجسر يتكرر عند نفس المستوى
                t.qty = t.cost = t.offset = t.sell_price = ZERO
                t.stuck = False
                self.place_buy(t)
            else:
                self.trades.remove(t)
            return
        if t.kind == "BOTTOM" and t.funded and not t.fragment:
            if t.recall:
                self.fund += t.order_value   # استرجاع: أصل المبلغ يعود للصندوق (الربح أُضيف أعلاه)
                self.trades.remove(t)
                return
            # مصيدة ثابتة: تعود لأمر شراء عند نفس السعر وتتكرر
            t.qty = t.cost = t.offset = t.sell_price = ZERO
            t.stuck = False
            self.place_buy(t)
            return
        if t.fragment or (t.kind == "BOTTOM" and (t.winding or not self.any_stuck())):
            self.trades.remove(t)
            return
        if t.kind == "HUNT":
            self.hunt_cycles += 1
            sold_qty_total = sold_qty
            t.qty = t.cost = t.offset = ZERO
            t.stuck = False
            if self.hedge_on or self.rotating:  # نعيد شراء نفس الكمية أرخص بفارق الصيد
                t.buy_price = floor_step(sell_price * (ONE - self.step_pct("HUNT")), self.f.tick)
                t.order_value = sold_qty_total * t.buy_price
                t.sell_price = ZERO
                self.place_buy(t)
            else:
                t.kind = "GRID"
                t.sell_price = ZERO
                t.order_value = self.order_value("GRID")
                t.buy_price = self.free_level("GRID", self.bid)
                self.place_buy(t)
            return
        t.qty = t.cost = t.offset = t.sell_price = ZERO
        t.stuck = False
        if not (t.kind == "BOTTOM" and getattr(self.s, "BOTTOM_TIER2", False)):
            t.order_value = self.order_value(t.kind)
        if was_stuck:  # الطبقة القديمة بعيدة — تعود تحت السعر الحالي
            t.buy_price = self.free_level(t.kind, self.bid)
        self.place_buy(t)

    def free_level(self, kind, ref):
        """أعلى مستوى شاغر تحت السعر المرجعي بخطوة واحدة على الأقل."""
        step = self.step_pct(kind)
        if kind == "GRID":
            step = self.fill_gap(step)
        taken = [x.buy_price for x in self.trades if x.kind == kind and x.status in (BUY_OPEN, BUY_PENDING)]
        level = floor_step(ref * (ONE - step), self.f.tick)
        for _ in range(500):
            if all(abs(level - p) > level * step / 2 for p in taken):
                return level
            level = floor_step(level * (ONE - step), self.f.tick)
        return level

    def respace_buys(self):
        """إعادة توزيع أوامر الشراء غير المنفذة بالفارق الحالي: تتباعد في العنف وتتقارب في الهدوء."""
        if not self.can_buy():
            return
        slots = sorted([t for t in self.trades if t.kind == "GRID" and not t.fragment and not t.winding
                        and t.status in (BUY_OPEN, BUY_PENDING)], key=lambda x: x.buy_price, reverse=True)
        if not slots:
            return
        filled = sum(1 for t in self.trades if t.kind == "GRID" and t.qty > 0 and not t.fragment)
        level, moved = self.bid, 0
        for i, t in enumerate(slots, start=filled + 1):
            gap = self.layer_gap(i - filled)
            level = level * (ONE - gap)
            new_price = floor_step(level, self.f.tick)
            # لا نحرك الأمر إلا إذا ابتعد عن مكانه الصحيح بأكثر من نصف فجوته (تقليل الإلغاءات)
            resize = getattr(self, "force_resize", False) and abs(t.order_value - self.order_value("GRID")) > t.order_value * D("0.1")
            if not resize and abs(new_price - t.buy_price) <= max(self.f.tick * 2, new_price * gap / 2):
                continue
            if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                continue
            if t in self.trades:
                t.buy_price, t.order_value = new_price, self.order_value("GRID")
                self.place_buy(t)
                moved += 1
        self.force_resize = False
        if moved:
            log.info("Respaced %d buy orders at step %.3f%% (lowest %s)", moved, self.step_pct("GRID") * 100, level)

    # ---------------- بناء الشبكة ----------------
    def init_grid(self):
        bid = self.bid
        self.update_regime()
        ov = self.order_value("GRID")
        level = bid
        for i in range(1, self.n_layers() + 1):
            level = level * (ONE - self.layer_gap(i))
            price = floor_step(level, self.f.tick)
            t = self.new_trade("GRID", price, ov)
            self.place_buy(t)
            time.sleep(0.05)
        self.initialized = True
        self.started_at = time.time()
        log.info("Grid initialized: %s layers, order value %.2f", self.n_layers(), ov)
        self.notify("success", "تم إطلاق الشبكة",
                    f"{self.symbol}: {self.n_layers()} طبقة × {ov:.2f}$ "
                    f"({'محاكاة' if self.dry_run else 'حقيقي'})", True)

    def sync_layer_count(self):
        """يطابق عدد الطبقات مع الإعدادات بعد تعديل GRID_LAYERS أو ACTIVE_CAPITAL."""
        if not self.initialized or self.control != RUNNING:
            return
        target = self.n_layers() + int(self.extra_layers)
        slots = self.slots("GRID")
        step = self.step_pct("GRID")
        while len(slots) < target:
            lowest = min((t.buy_price for t in slots if not t.stuck), default=self.bid)
            gap = self.layer_gap(len(slots) + 1)
            t = self.new_trade("GRID", floor_step(lowest * (ONE - gap), self.f.tick), self.order_value())
            self.place_buy(t)
            slots.append(t)
        while len(slots) > target:
            cands = [t for t in slots if t.status in (BUY_OPEN, BUY_PENDING)]
            if not cands:
                break
            low = min(cands, key=lambda x: x.buy_price)
            if low.status == BUY_OPEN and self._cancel(low) == "FILLED":
                slots = self.slots("GRID")
                continue
            self.trades.remove(low)
            slots.remove(low)

    # ---------------- الحمايات ----------------
    def update_guards(self, mid):
        """فلتر الاتجاه + قاطع الانهيار: يجمّدان الشراء الجديد ويلغيان أوامر الشراء المفتوحة."""
        now = time.time()
        s = self.s
        # 1) فلتر الاتجاه: السعر تحت متوسط N يوماً → لا شراء
        if getattr(s, "TREND_FILTER", False):
            n = int(s.TREND_MA_DAYS)
            if self.trend_ma is None or now - self.trend_checked_at >= 3600:
                self.trend_checked_at = now
                try:
                    closes = self.ex.daily_closes(n)
                    if len(closes) >= n:
                        self.trend_ma = sum(closes[-n:], ZERO) / D(n)
                except Exception as e:
                    log.warning("Trend data error: %s", e)
            if self.trend_ma:
                band = D(s.TREND_BAND_PERCENT) / HUNDRED
                if not self.trend_bearish and mid < self.trend_ma * (ONE - band):
                    self.trend_bearish = True
                    self.notify("warning", "فلتر الاتجاه: إيقاف الشراء",
                                f"السعر {mid:.2f} تحت متوسط {n} يوماً ({self.trend_ma:.2f}). الكاش محفوظ حتى يتحسن الاتجاه.", True)
                elif self.trend_bearish and mid > self.trend_ma * (ONE + band):
                    self.trend_bearish = False
                    self.notify("success", "فلتر الاتجاه: استئناف الشراء",
                                f"السعر {mid:.2f} فوق متوسط {n} يوماً ({self.trend_ma:.2f}).", True)
        else:
            self.trend_bearish = False
        # 2) قاطع الانهيار: هبوط حاد خلال دقائق → إيقاف مؤقت
        if getattr(s, "CRASH_GUARD", False):
            w = self.price_window
            if not w or now - w[-1][0] >= 30:
                w.append((now, mid))
            horizon = now - float(s.CRASH_WINDOW_MIN) * 60
            while w and w[0][0] < horizon:
                w.popleft()
            top = max(p for _, p in w)
            if now >= self.crash_until and mid <= top * (ONE - D(s.CRASH_DROP_PERCENT) / HUNDRED):
                self.crash_until = now + float(s.CRASH_PAUSE_MIN) * 60
                w.clear()
                self.notify("danger", "قاطع الانهيار",
                            f"هبوط {(ONE - mid / top) * 100:.1f}% خلال {s.CRASH_WINDOW_MIN} دقيقة. الشراء متوقف {s.CRASH_PAUSE_MIN} دقيقة.", True)
        blocked = self.trend_bearish or now < self.crash_until or self.hedge_on
        if blocked and not self.buys_blocked:
            self.buys_blocked = True
            for t in list(self.trades):
                if t.status == BUY_OPEN and t in self.trades:
                    self._cancel(t)
        elif not blocked and self.buys_blocked:
            self.buys_blocked = False

    def _get_hedge(self):
        if self.hedge is None:
            self.hedge = PaperHedge(self.hedge_state)  # لا اتصال بـ Futures أبداً
        return self.hedge

    def manage_hedge(self, mid):
        """العقود أُلغيت نهائياً (Spot فقط). يبقى هذا فقط لإغلاق أي عقد قديم في المحاكاة إن وُجد."""
        if self.hedge_on:
            if self.ex.paper:
                try:
                    self._get_hedge().set_short(ZERO, mid)
                except Exception as e:
                    log.warning("Legacy hedge close failed: %s", e)
            self.hedge_on = False
            self.stop_hunt()
            self.notify("info", "أُلغيت العقود", "البوت يعمل بـSpot فقط.", False)
        return

    def start_hunt(self, mid, fraction=None):
        """شبكة صيد الهبوط: جزء من العملات يُتداول (بيع في الارتداد، شراء أرخص) — أثناء الحماية أو في تدوير العالق."""
        if fraction is None and not getattr(self.s, "HUNT_ENABLED", False):
            return
        if any(t.kind == "HUNT" for t in self.trades):
            return
        holdings = sorted([t for t in self.trades if t.qty > 0 and t.kind in ("GRID", "BOTTOM") and not t.stopping],
                          key=lambda x: x.buy_price,
                          reverse=(fraction is not None and getattr(self.s, "ROTATE_PICK", "cheap") == "expensive"))
        total = sum((t.qty for t in holdings), ZERO)
        frac = D(fraction if fraction is not None else self.s.HUNT_FRACTION)
        budget, used, n = total * frac / HUNDRED, ZERO, 0
        for t in holdings:
            if used + t.qty > budget:
                continue
            if t.status == SELL_OPEN and self._cancel(t) == "FILLED":
                continue
            if t not in self.trades or t.qty <= 0:
                continue
            t.kind, t.stuck, t.fragment = "HUNT", False, False
            t.sell_price = ceil_step(mid * (ONE + self.step_pct("HUNT")), self.f.tick)
            self.place_sell(t)
            used += t.qty
            n += 1
        if n:
            log.info("Hunt grid started: %d lots, %s coins (%.0f%% of holdings)", n, used, used / total * 100 if total else 0)

    def manage_rotation(self, mid):
        """تدوير العالق (Spot): حين يتوقف الشراء لأن الشبكة والاحتياط عالقان، يُتداول جزء من العملات العالقة
        حول السعر الحالي (بيع عند الارتداد ثم شراء أرخص) حتى لا يتوقف البوت عن جني الأرباح."""
        on = bool(getattr(self.s, "ROTATE_ENABLED", False))
        if self.hedge_on:
            return
        cond = self.any_stuck() or (getattr(self.s, "ROTATE_ON_EXHAUST", False) and self.grid_exhausted())
        if self.rotating and (not on or not cond):
            self.stop_hunt()
            self.rotating = False
            self.notify("success", "انتهى تدوير العالق", "عادت الشبكة لوضعها العادي.", False)
            return
        if not on or self.rotating or self.control != RUNNING or not cond:
            return
        open_buys = [t for t in self.trades if t.kind in ("GRID", "BOTTOM") and t.status == BUY_OPEN]
        if open_buys:
            return  # ما زالت هناك أوامر شراء تعمل
        self.rotating = True
        self.start_hunt(mid, fraction=D(getattr(self.s, "ROTATE_FRACTION", 30) or 30))
        if not any(t.kind == "HUNT" for t in self.trades):
            self.rotating = False
            return
        self.notify("info", "بدأ تدوير العالق",
                    f"الشراء متوقف والصفقات عالقة: يُتداول {self.s.ROTATE_FRACTION}% من العملات حول {mid:.2f} بفارق {self.s.ROTATE_STEP_PERCENT}%.", True)

    def manual_recenter(self):
        """إعادة تمركز يدوية (من الهاتف): بيع كل العملات المحتجزة وإغلاق العقد بنفس الوتيرة، ثم شبكة جديدة حول السعر."""
        if self.control != RUNNING:
            raise ValueError("شغّل البوت أولاً")
        holding = [t for t in self.trades if t.qty > 0]
        if not holding:
            raise ValueError("لا توجد عملات محتجزة — الشبكة متمركزة أصلاً")
        for t in list(self.trades):  # صفقات الصيد التي تنتظر إعادة الشراء تعود طبقات عادية
            if t.kind == "HUNT" and t.qty <= 0:
                if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                    continue
                t.kind = "GRID"
        for t in self.trades:
            if t.qty > 0:
                if t.kind == "HUNT":
                    t.kind = "GRID"
                t.stopping = True
        if self.hedge_on:
            self.recentering = True
        mid = (self.bid + self.ask) / 2
        qty = sum((t.qty for t in holding), ZERO)
        self.notify("warning", "إعادة تمركز يدوية",
                    f"بيع {qty} وإغلاق العقد تدريجياً ثم شبكة جديدة حول {mid:.2f}.", True)
        return f"بدأت إعادة التمركز: بيع {len(holding)} صفقة ثم شبكة جديدة حول {mid:.2f}"

    def hunt_trail(self):
        """أوامر بيع الصيد تلاحق السعر نزولاً: كل ارتداد بنسبة الفارق من المستوى الحالي يُصطاد."""
        if not (self.hedge_on or self.rotating) or not self.can_sell():
            return
        step = self.step_pct("HUNT")
        target = ceil_step(self.bid * (ONE + step), self.f.tick)
        for t in list(self.trades):
            if t.kind == "HUNT" and t.status == SELL_OPEN and t.sell_price > target * (ONE + step):
                if self._cancel(t) == "FILLED" or t not in self.trades:
                    continue
                t.sell_price = target
                self.place_sell(t)

    def stop_hunt(self):
        for t in list(self.trades):
            if t.kind != "HUNT" or t not in self.trades:
                continue
            if t.qty > 0:  # نملك العملة: تعود صفقة شبكة عادية بهدف بيع عادي
                if t.status == SELL_OPEN and self._cancel(t) == "FILLED":
                    continue
                t.kind = "GRID"
                t.sell_price = ceil_step(t.buy_price * (ONE + self.sell_pct("GRID")), self.f.tick)
                self.place_sell(t)
            else:  # بِعنا ولم نعد الشراء: تصبح طبقة شراء عادية
                if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                    continue
                t.kind = "GRID"
                t.order_value = self.order_value("GRID")

    def hedge_pnl(self, mid):
        return self._get_hedge().total_pnl(mid) if (self.hedge or self.hedge_state) else ZERO

    def check_stop_loss(self, mid):
        """وقف الخسارة للصفقات العالقة: إذا تجاوزت الخسارة النسبة المحددة تُباع عند أفضل سعر Maker."""
        pct = D(getattr(self.s, "STUCK_STOP_LOSS_PERCENT", 0) or 0)
        if not self.can_sell():
            return
        ask_px = ceil_step(self.ask, self.f.tick)
        for t in list(self.trades):
            if t not in self.trades or t.qty <= 0 or t.status not in (SELL_OPEN, SELL_PENDING):
                continue
            if t.stopping:  # ملاحقة السعر نزولاً حتى يُباع
                if t.sell_price > ask_px * (ONE + D("0.001")):
                    if t.status == SELL_OPEN and self._cancel(t) == "FILLED":
                        continue
                    if t in self.trades:
                        t.sell_price = ask_px
                        self.place_sell(t)
                continue
            if not t.stuck or pct <= 0:
                continue
            eff = t.cost - t.offset
            if eff <= 0:
                continue
            loss = (eff - t.qty * mid) / eff * HUNDRED
            if loss >= pct:
                t.stopping = True
                log.warning("Stop-loss #%s: loss %.1f%%", t.id, loss)
                if t.status == SELL_OPEN and self._cancel(t) == "FILLED":
                    continue
                if t in self.trades:
                    t.sell_price = ask_px
                    self.place_sell(t)

    # ---------------- التتبع الصاعد ----------------
    def trail(self, kind):
        step = self.step_pct(kind)
        if kind == "GRID" and D(getattr(self.s, "GRID_TIER_GROWTH", 1) or 1) > ONE:
            # الشبكة المتدرجة: نلاحق السعر بإعادة رسم السلّم من القمة الجديدة حتى يبقى شكله (كثيف قرباً، متباعد بعيداً)
            slots = self.slots("GRID", include_stuck=False)
            if not slots:
                return
            top = max(t.buy_price for t in slots)
            if self.bid >= top * (ONE + step) ** 2:
                self.respace_buys()
            return
        for _ in range(10):
            slots = self.slots(kind, include_stuck=False)
            if not slots:
                return
            top = max(t.buy_price for t in slots)
            new_level = floor_step(top * (ONE + step), self.f.tick)
            if new_level <= top:
                new_level = top + self.f.tick
            if self.bid < new_level * (ONE + step):
                return
            cands = [t for t in slots if t.status in (BUY_OPEN, BUY_PENDING) and not t.funded and not t.bridge]
            if not cands:
                return
            low = min(cands, key=lambda x: x.buy_price)
            if low.buy_price >= new_level:
                return
            if low.status == BUY_OPEN and self._cancel(low) == "FILLED":
                continue
            low.buy_price = new_level
            if not (kind == "BOTTOM" and getattr(self.s, "BOTTOM_TIER2", False)):
                low.order_value = self.order_value(kind)
            self.place_buy(low)
            log.info("Trail-up [%s] #%s → %s", kind, low.id, new_level)

    # ---------------- الدمج الذكي ----------------
    def classify_stuck(self, mid):
        thr = mid * (ONE + D(self.s.STUCK_DISTANCE_PERCENT) / HUNDRED)
        for t in list(self.trades):
            if t.kind != "GRID" or t.stuck or t.status not in (SELL_OPEN, SELL_PENDING):
                continue
            if t.sell_price >= thr:
                t.stuck = True
                dist = (t.sell_price / mid - ONE) * HUNDRED
                log.warning("Trade #%s classified STUCK (target %s, %.2f%% above price)", t.id, t.sell_price, dist)
                if t.id not in self.stuck_alerted:
                    self.stuck_alerted.add(t.id)
                    self.notify("warning", "صفقة عالقة",
                                f"#{t.id} هدفها {t.sell_price} أعلى من السعر بـ {dist:.1f}%", True)
                if t.status == SELL_OPEN and self.can_sell():  # إعادة وسم الأمر بـ ST
                    if self._cancel(t) != "FILLED" and t in self.trades:
                        self.place_sell(t)

    def manage_bridge(self, stuck):
        """جسر الاحتياط: حين تنفد الشبكة قبل أن يُفتح الاحتياط، نفتح جزءاً منه بطبقات متباعدة تحت الشبكة."""
        if not getattr(self.s, "BRIDGE_ENABLED", False):
            return
        br = [t for t in self.trades if t.bridge]
        if not self.grid_exhausted():
            for t in br:   # عادت الشبكة للعمل: نلغي الجسر غير المنفذ (ما اشترى يكمل بيعه)
                if t.qty <= 0 and t.status in (BUY_OPEN, BUY_PENDING):
                    if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                        continue
                    if t in self.trades:
                        self.trades.remove(t)
            return
        if br or stuck or self.control != RUNNING or self.crash_hold():
            return
        lows = [t.buy_price for t in self.trades if t.kind == "GRID" and t.qty > 0]
        if not lows:
            return
        alloc = D(self.s.RESERVE_CAPITAL) * D(str(getattr(self.s, "BRIDGE_PERCENT", 30))) / HUNDRED
        if not getattr(self.ex, "paper", False):
            try:
                alloc = min(alloc, self.ex.free_quote(self.f) * D("0.98"))
            except Exception:
                pass
        n = int(getattr(self.s, "BRIDGE_LAYERS", 5))
        if alloc <= 0 or n <= 0:
            return
        ov, step, level = alloc / D(n), self.step_pct("BOTTOM"), min(lows)
        for i in range(n):
            level = level * (ONE - step)
            t = self.new_trade("BOTTOM", floor_step(level, self.f.tick), ov)
            t.bridge = True
            self.place_buy(t)
        log.info("Bridge opened: %d layers x %.2f$ below %s", n, ov, min(lows))

    def manage_bottom(self):
        stuck = self.any_stuck()
        self.manage_bridge(stuck)
        live = self.slots("BOTTOM")
        if stuck and self.control == RUNNING:
            if not [t for t in live if not t.funded and not t.bridge] and not self.fee_frozen and int(self.s.BOTTOM_LAYERS) > 0 and not self.crash_hold():
                alloc = min(D(self.s.RESERVE_CAPITAL) * D(self.s.BOTTOM_RESERVE_PERCENT) / HUNDRED,
                            D(self.s.RESERVE_CAPITAL) - self.reserve_in_use
                            - sum((t.order_value for t in self.trades if t.bridge), ZERO))
                if not getattr(self.ex, "paper", False):
                    try:   # لا نفتح طبقات بأكثر من الرصيد الحر الفعلي (جزء من الاحتياط قد يكون صرفه التكبير)
                        alloc = min(alloc, self.ex.free_quote(self.f) * D("0.98"))
                    except Exception:
                        pass
                if alloc > 0:
                    n = int(self.s.BOTTOM_LAYERS)
                    step = self.step_pct("BOTTOM")
                    t2 = getattr(self.s, "BOTTOM_TIER2", False)
                    p2 = D(str(getattr(self.s, "BOTTOM_TIER2_PERCENT", 50))) / HUNDRED if t2 else ZERO
                    ov = alloc * (ONE - p2) / D(n)
                    level = self.bid
                    for i in range(1, n + 1):
                        level = level * (ONE - step)
                        t = self.new_trade("BOTTOM", floor_step(level, self.f.tick), ov)
                        self.place_buy(t)
                    if t2:
                        # الاحتياط الثاني: طبقات أعمق بمسافة أوسع تنتظر الانهيار العميق
                        n2 = int(getattr(self.s, "BOTTOM_TIER2_LAYERS", n))
                        ov2, step2 = alloc * p2 / D(max(1, n2)), step * D(str(getattr(self.s, "BOTTOM_TIER2_STEP_MULT", 1.5)))
                        for i in range(1, n2 + 1):
                            level = level * (ONE - step2)
                            t = self.new_trade("BOTTOM", floor_step(level, self.f.tick), ov2)
                            self.place_buy(t)
                    self.reserve_in_use += alloc
                    self.notify("info", "فتح شبكة القاع",
                                f"{n} طبقات × {ov:.2f}$ من الاحتياطي بفارق {self.s.BOTTOM_STEP_PERCENT}%", True)
            else:
                self.trail("BOTTOM")
        elif not stuck:
            for b in live:
                if b.funded or b.bridge:
                    continue   # طبقة صندوق أو جسر: لها قواعدها الخاصة
                if b.status in (BUY_OPEN, BUY_PENDING):
                    if b.status == BUY_OPEN and self._cancel(b) == "FILLED":
                        b.winding = True
                        continue
                    if b in self.trades and b.status == BUY_PENDING:
                        if b.funded:
                            self.fund += b.order_value
                        self.trades.remove(b)
                else:
                    b.winding = True
            if not any(t.kind == "BOTTOM" and not t.funded for t in self.trades):
                self.reserve_in_use = ZERO

    def manage_pool(self):
        """قاعدة صندوق التخفيض التلقائية: STUCK (تخفيض العالق) أو PROFIT (رصيد) أو LAYERS (صفقات جديدة) أو MANUAL."""
        policy = str(getattr(self.s, "POOL_POLICY", "STUCK")).upper()
        if policy == "STUCK":
            self.apply_offset()
        elif policy in ("PROFIT", "LAYERS") and self.offset_pool >= D(self.s.OFFSET_MIN_APPLY):
            self.pool_action(policy, auto=True)

    def pool_action(self, action, auto=False):
        amt = self.offset_pool
        if amt <= 0:
            raise ValueError("الصندوق فارغ")
        if action == "STUCK":
            if not self.any_stuck():
                raise ValueError("لا توجد صفقات عالقة")
            self.apply_offset(force=True)
            return f"خُصم {amt - self.offset_pool:.2f}$ من تكلفة الصفقات العالقة"
        if action == "PROFIT":
            self.realized += amt
            self.offset_pool = ZERO
            return f"أُضيف {amt:.2f}$ إلى الرصيد"
        if action == "LAYERS":
            ov = self.order_value("GRID")
            if amt < ov:
                if auto:
                    return ""
                raise ValueError(f"المبلغ أقل من قيمة صفقة ({ov:.2f}$)")
            n = 0
            while self.offset_pool >= ov:
                lowest = min((t.buy_price for t in self.trades if t.kind in ("GRID", "BOTTOM") and t.buy_price > 0), default=self.bid)
                t = self.new_trade("GRID", floor_step(lowest * (ONE - self.step_pct("BOTTOM")), self.f.tick), ov)
                self.place_buy(t)
                self.offset_pool -= ov
                self.extra_layers += 1
                n += 1
            return f"فُتحت {n} صفقة جديدة تحت الاحتياط"
        raise ValueError("إجراء غير معروف")

    def apply_offset(self, force=False):
        if not force and str(getattr(self.s, "POOL_POLICY", "STUCK")).upper() not in ("STUCK",):
            return
        if self.offset_pool < D(self.s.OFFSET_MIN_APPLY) or not self.can_sell():
            return
        m = D(self.s.STUCK_EXIT_PROFIT_PERCENT) / HUNDRED
        floor_px = ceil_step(self.ask, self.f.tick)
        stuck = sorted([t for t in self.trades if t.stuck and t.qty > 0 and t.status in (SELL_OPEN, SELL_PENDING)],
                       key=lambda x: x.buy_price, reverse=True)  # الأغلى أولاً
        for t in stuck:
            if self.offset_pool < D(self.s.OFFSET_MIN_APPLY):
                break
            room = t.cost - floor_px * t.qty / (ONE + m) - t.offset
            if room <= 0:
                continue
            use = min(self.offset_pool, room)
            t.offset += use
            self.offset_pool -= use
            self.offset_used_total += use
            new_sell = max(ceil_step((t.cost - t.offset) * (ONE + m) / t.qty, self.f.tick), floor_px)
            log.info("Offset %.4f applied to stuck #%s: sell %s → %s", use, t.id, t.sell_price, new_sell)
            if new_sell < t.sell_price:
                if t.status == SELL_OPEN and self._cancel(t) == "FILLED":
                    continue
                if t in self.trades:
                    t.sell_price = new_sell
                    self.place_sell(t)

    # ---------------- صندوق الأرباح (قرار يدوي) ----------------
    def fund_snapshot(self):
        self.fund_guard()
        try:
            ga, ra = self.fund_state()
            mid = (self.bid + self.ask) / 2
            eq = D(self.s.ACTIVE_CAPITAL) + D(self.s.RESERVE_CAPITAL) + self.realized - self.fund_withdrawn
            return {"amount": float(self.fund), "withdrawn": float(self.fund_withdrawn), "grid_active": ga,
                    "reserve_active": ra, "coin_ratio": float(self.coin_ratio() * 100), "equity": float(eq),
                    "funded_n": sum(1 for t in self.trades if t.funded and not t.recall),
                    "funded_amt": float(sum((t.order_value for t in self.trades if t.funded and not t.recall), ZERO))}
        except Exception:
            return {"amount": float(self.fund)}

    def fund_guard(self):
        """الصندوق لا يتجاوز أبداً الأرباح الحقيقية غير المستعملة (حماية من أي ازدواج في الحساب)."""
        out = sum((t.order_value for t in self.trades if t.funded and not t.fragment), ZERO)
        cap = self.realized - self.capital_bonus - self.fund_withdrawn - out
        if self.fund > cap + D("0.01"):
            log.warning("Fund guard: %.2f → %.2f (exceeded real unused profits)", self.fund, max(ZERO, cap))
            self.fund = max(ZERO, cap)

    def fund_state(self):
        g = [t for t in self.trades if t.kind == "GRID" and not t.fragment]
        b = [t for t in self.trades if t.kind == "BOTTOM" and not t.winding]
        grid_active = any(t.qty <= 0 for t in g) or not g
        reserve_active = (not b) or any(t.qty <= 0 for t in b)
        return grid_active, reserve_active

    def _add_layers(self, kind, value, total, step, below):
        """يضيف طبقات شراء ممولة من الصندوق تحت أدنى سعر معطى. يعيد عدد الطبقات والمبلغ المستعمل."""
        n, used, px = 0, ZERO, below
        while total - used >= value and n < 30:
            px = floor_step(px * (ONE - step), self.f.tick)
            t = self.new_trade(kind, px, value, funded=True)
            self.place_buy(t)
            used += value
            n += 1
        return n, used

    def fund_action(self, action, percent=100):
        if action == "RECALL":
            back, waiting = ZERO, 0
            for t in [x for x in self.trades if x.funded and not x.recall]:
                if t.qty <= 0 and t.status in (BUY_OPEN, BUY_PENDING):
                    frags = len([x for x in self.trades if x.fragment])
                    if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                        t.recall = True
                        waiting += 1
                        continue
                    if t in self.trades:
                        part = ZERO   # تنفيذ جزئي قبل الإلغاء: ذلك الجزء صار عملات ولا يُعاد كنقد
                        if len([x for x in self.trades if x.fragment]) > frags:
                            part = max((x.cost for x in self.trades if x.fragment), default=ZERO)
                        refund = max(ZERO, t.order_value - part)
                        self.fund += refund
                        back += refund
                        self.trades.remove(t)
                else:
                    t.recall = True
                    waiting += 1
            if not back and not waiting:
                raise ValueError("لا توجد طبقات من الصندوق")
            msg = f"عاد {back:.2f}$ للصندوق"
            if waiting:
                msg += f" • {waiting} طبقة اشترت وستعود بعد بيعها بربح"
            return msg
        pct = max(ZERO, min(HUNDRED, D(str(percent))))
        amt = (self.fund * pct / HUNDRED).quantize(D("0.01"), rounding=ROUND_DOWN)
        if amt <= 0:
            raise ValueError("الصندوق فارغ")
        grid_active, reserve_active = self.fund_state()
        if action in ("LAYERS", "RESERVE", "RESERVE2") and self.crash_hold():
            raise ValueError("السوق في هبوط سريع الآن — انتظر حتى يهدأ (30 دقيقة تقريباً)")
        lowest = lambda kinds: min((t.buy_price for t in self.trades if t.kind in kinds and t.buy_price > 0), default=self.bid)
        if action == "WITHDRAW":
            self.fund -= amt
            self.fund_withdrawn += amt
            return f"خرج {amt:.2f}$ من حساب البوت — يمكنك سحبه من Binance"
        if action == "SIZE":
            if not grid_active:
                raise ValueError("الشبكة الأساسية نفدت")
            self.capital_bonus += amt
            self.fund -= amt
            self.pending_respace = True
            return f"أُضيف {amt:.2f}$ لرأس مال الشبكة — الصفقة الآن {self.order_value('GRID'):.2f}$"
        if action == "STUCK":
            if not self.any_stuck():
                raise ValueError("لا توجد صفقات عالقة")
            self.fund -= amt
            self.offset_pool += amt
            self.apply_offset(force=True)
            used = amt - self.offset_pool
            self.fund += self.offset_pool
            self.offset_pool = ZERO
            return f"خُصم {used:.2f}$ من تكلفة الصفقات العالقة"
        if action == "LAYERS":
            if not grid_active:
                raise ValueError("الشبكة الأساسية نفدت")
            ov = self.order_value("GRID")
            if amt < ov:
                raise ValueError(f"المبلغ أقل من قيمة صفقة ({ov:.2f}$)")
            n, used = self._add_layers("GRID", ov, amt, self.layer_gap(len(self.slots("GRID")) + 1), lowest(("GRID",)))
            self.extra_layers += n
            self.fund -= used
            return f"أُضيفت {n} طبقات جديدة للشبكة ({used:.2f}$)"
        if action in ("RESERVE", "RESERVE2"):
            if action == "RESERVE" and (grid_active or not reserve_active):
                raise ValueError("دعم الاحتياط متاح حين تنفد الشبكة ويعمل الاحتياط")
            if action == "RESERVE2" and (grid_active or reserve_active):
                raise ValueError("احتياط 2 يُفتح حين تنفد الشبكة والاحتياط")
            if action == "RESERVE":
                # يغطي الفجوة بين أدنى طبقة في الشبكة وسعر فتح الاحتياط، بأكبر عدد من الطبقات الصغيرة
                minv = D(str(getattr(self.s, "FUND_LAYER_MIN", 25)))
                grid = [t for t in self.trades if t.kind == "GRID" and not t.fragment]
                sells = [t.sell_price for t in grid if t.qty > 0 and t.sell_price > 0]
                if grid and sells:
                    low = min(t.buy_price for t in grid)
                    start = max(sells) / (ONE + D(self.s.STUCK_DISTANCE_PERCENT) / HUNDRED)
                    if low * D("0.997") > start:
                        n = int(min(D(15), max(ONE, (amt / minv).to_integral_value(rounding="ROUND_FLOOR"))))
                        gap = low - start
                        n = max(1, min(n, int(gap / (low * D("0.0015")))))
                        ov = amt / D(n)
                        for i in range(1, n + 1):
                            px = floor_step(low - gap * D(i) / D(n), self.f.tick)
                            self.place_buy(self.new_trade("BOTTOM", px, ov, funded=True))
                        self.fund -= ov * D(n)
                        return (f"دعم الاحتياط: {n} طبقات × {ov:.2f}$ تغطي الفجوة من "
                                f"{float(low - gap / D(n)):.2f} إلى {float(start):.2f}")
            ov = self.bottom_order_value()
            minv = D(str(getattr(self.s, "FUND_LAYER_MIN", 25)))
            if amt < ov:   # مبلغ صغير: يُقسَّم على طبقات صغيرة بدل طبقة واحدة
                k = max(1, min(10, int(amt / minv)))
                ov = amt / D(k)
            step = self.step_pct("BOTTOM") * (D("1.5") if action == "RESERVE2" else ONE)
            n, used = self._add_layers("BOTTOM", ov, amt, step, lowest(("GRID", "BOTTOM")))
            self.fund -= used
            name = "احتياط 2" if action == "RESERVE2" else "الاحتياط"
            return f"{name}: فُتحت {n} طبقات × {ov:.2f}$ بفارق {float(step * 100):.1f}%"
        raise ValueError("إجراء غير معروف")

    # ---------------- سدّ الفجوة والدعم الثاني (من الأرباح) ----------------
    SUP2_MIN = D("25")      # أقل قيمة لطبقة الدعم الثاني
    SUP2_FIRST = 10         # أول فتح: حتى 10 طبقات
    SUP2_MAX = 25           # الحد الأقصى للطبقات

    def support_phase(self):
        """MAIN: الشبكة الأساسية تعمل • GAP: نفدت والاحتياط لم يبدأ • WAIT: الاحتياط يعمل • SUP2: نفد الاثنان."""
        main = [t for t in self.trades if t.kind == "GRID" and not t.fragment]
        if not main or any(t.qty <= 0 for t in main):
            return "MAIN"
        res = [t for t in self.trades if t.kind == "BOTTOM" and not t.funded and not t.winding and not t.fragment]
        if not res or not any(t.qty > 0 for t in res):
            return "GAP"
        if any(t.qty <= 0 for t in res):
            return "WAIT"
        return "SUP2"

    def sup2_layers(self):
        return [t for t in self.trades if t.sup2 and not t.recall and not t.fragment]

    def _sup2_gap(self, k, fill):
        base = self.step_pct("GRID") * (D(getattr(self.s, "GRID_TIER_GROWTH", 1) or 1) ** max(0, k - 1))
        start = D(str(getattr(self.s, "FILL_START", 0.15)))
        dbl = D(str(getattr(self.s, "FILL_DOUBLE", 0.20)))
        if fill <= start or dbl <= 0:
            return base
        m = min(D(2) ** ((fill - start) / dbl), D(str(getattr(self.s, "FILL_MAX_MULT", 10))))
        return max(base, min(base * m, D(str(getattr(self.s, "FILL_GAP_MAX", 1.2))) / HUNDRED))

    def _sup2_anchor(self):
        res = [t.buy_price for t in self.trades if t.kind == "BOTTOM" and not t.funded and t.buy_price > 0]
        return min([self.bid] + res)

    def sup2_add(self, amount):
        """يفتح/يوسّع الدعم الثاني تحت الاحتياط بالمبلغ المتاح: طبقات ≥25$، أول فتح حتى 10، ثم حتى 25."""
        amount = min(D(amount), self.fund)
        layers = self.sup2_layers()
        room = self.SUP2_MAX - len(layers)
        n = int(amount / self.SUP2_MIN)
        n = min(n, room, self.SUP2_FIRST if not layers else room)
        if n <= 0:
            return ZERO
        ov = (amount / D(n)).quantize(D("0.01"), rounding=ROUND_DOWN)
        anchor = min([self._sup2_anchor()] + [t.buy_price for t in layers])
        total = len(layers) + n
        fill = D(sum(1 for t in layers if t.qty > 0)) / D(total)
        px = anchor
        for i in range(n):
            px = floor_step(px * (ONE - self._sup2_gap(len(layers) + i + 1, fill)), self.f.tick)
            self.place_buy(self.new_trade("BOTTOM", px, ov, funded=True, sup2=True))
        used = ov * D(n)
        self.fund -= used
        self.notify("info", "الدعم الثاني", f"{n} طبقات × {ov:.2f}$ تحت الاحتياط (المجموع {total})", True)
        return used

    def sup2_respace(self):
        """أوامر الدعم الثاني غير المنفذة تتسع وتضيق مع السوق وامتلاء الدعم، كالشبكة الأساسية."""
        layers = sorted(self.sup2_layers(), key=lambda t: t.buy_price, reverse=True)
        if not layers or not self.can_buy():
            return
        filled = [t for t in layers if t.qty > 0]
        fill = D(len(filled)) / D(len(layers))
        level = min([self._sup2_anchor()] + [t.buy_price for t in filled])
        k = len(filled)
        for t in [x for x in layers if x.qty <= 0 and x.status in (BUY_OPEN, BUY_PENDING)]:
            k += 1
            gap = self._sup2_gap(k, fill)
            level = level * (ONE - gap)
            new_price = floor_step(level, self.f.tick)
            if abs(new_price - t.buy_price) <= max(self.f.tick * 2, new_price * gap / 2):
                continue
            if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                continue
            if t in self.trades:
                t.buy_price = new_price
                self.place_buy(t)

    def recall_support(self):
        """الشبكة الأساسية عادت للعمل: طبقات سد الفجوة والدعم الثاني تُسترجع (الشراء يُلغى، والممتلئ يبيع ثم يعود ماله)."""
        back = ZERO
        for t in [x for x in self.trades if x.funded and x.kind == "BOTTOM" and not x.recall]:
            if t.qty <= 0 and t.status in (BUY_OPEN, BUY_PENDING):
                frags = len([x for x in self.trades if x.fragment])
                if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                    t.recall = True
                    continue
                if t in self.trades:
                    part = ZERO
                    if len([x for x in self.trades if x.fragment]) > frags:
                        part = max((x.cost for x in self.trades if x.fragment), default=ZERO)
                    refund = max(ZERO, t.order_value - part)
                    self.fund += refund
                    back += refund
                    self.trades.remove(t)
            else:
                t.recall = True
        return back

    # ---------------- الاستثمار التراكمي ----------------
    def compound(self):
        if self.any_stuck() or self.control != RUNNING or self.compound_pending <= 0:
            return
        mode = str(self.s.COMPOUND_MODE).upper()
        if mode == "LAYERS":
            ov, step = self.order_value("GRID"), self.step_pct("GRID")
            while self.compound_pending >= ov:
                lowest = min((t.buy_price for t in self.slots("GRID", False)), default=self.bid)
                gap = self.layer_gap(len(self.slots("GRID")) + 1)
                t = self.new_trade("GRID", floor_step(lowest * (ONE - gap), self.f.tick), ov)
                self.place_buy(t)
                self.extra_layers += 1
                self.compound_pending -= ov
                self.notify("success", "استثمار تراكمي", f"أُضيفت طبقة حماية جديدة #{t.id} عند {t.buy_price}", True)
        elif mode == "SIZE" and self.compound_pending >= D(self.s.COMPOUND_SIZE_MIN):
            self.capital_bonus += self.compound_pending
            self.compound_pending = ZERO
            log.info("Compound SIZE: order value now %.4f", self.order_value())

    # ---------------- درع الرسوم ----------------
    def check_fee(self, force=False):
        if not force and time.time() - self.last_fee_check < float(self.s.FEE_CHECK_INTERVAL_SEC):
            return
        self.last_fee_check = time.time()
        try:
            fee = self.ex.maker_fee()
        except Exception as e:
            log.warning("Fee check error: %s", e)
            return
        if fee is None:
            if not self.fee_unknown_warned:
                self.fee_unknown_warned = True
                log.warning("Maker fee unknown (no API keys in dry-run) — assumed 0")
            return
        self.maker_fee = fee
        if fee > 0 and not self.fee_frozen:
            self.fee_frozen = True
            self.notify("danger", "⚠ درع الرسوم: تجميد الشراء",
                        f"عمولة Maker على {self.symbol} أصبحت {fee * 100:.4f}%. أوقفت أوامر الشراء الجديدة.", True)
            if self.s.CANCEL_BUYS_ON_FEE_CHANGE:
                for t in list(self.trades):
                    if t.status == BUY_OPEN:
                        self._cancel(t)
        elif fee == 0 and self.fee_frozen:
            self.fee_frozen = False
            self.notify("success", "درع الرسوم: رفع التجميد", "عادت عمولة Maker إلى 0%. استؤنف الشراء.", True)

    # ---------------- التحكم ----------------
    def startup(self):
        self.f = parse_filters(self.ex.symbol_info())
        self.bid, self.ask = self.ex.book()
        self.check_fee(force=True)
        if not self.ex.paper:
            known = {t.order_id for t in self.trades if t.order_id}
            mine = [o for o in self.ex.open_orders_raw()
                    if str(o.get("clientOrderId", "")).startswith(self.s.ORDER_TAG) and int(o["orderId"]) not in known]
            if mine:
                self.notify("warning", "أوامر غير معروفة",
                            f"{len(mine)} أمر بوسم البوت غير مسجّل في الحالة — لم يُلمس.", False)
        log.info("Engine ready: %s %s | trades=%d", self.symbol, "DRY" if self.dry_run else "LIVE", len(self.trades))

    def set_control(self, state):
        prev, self.control = self.control, state
        if state == STOPPED and prev != STOPPED:
            self.cancel_all()
        if (state == RUNNING and prev == STOPPED and self.initialized
                and not any(t.qty > 0 for t in self.trades) and not any(t.order_id for t in self.trades)):
            # تشغيل بعد إيقاف كامل ولا عملات مملوكة: شبكة جديدة نظيفة حول السعر الحالي (تبقى الأرباح والإحصاءات)
            self.trades = []
            self.initialized = False
            log.info("Fresh grid on start (no holdings)")
            return
        if state == RUNNING and prev != RUNNING and self.initialized:
            self.sync_layer_count()

    def cancel_all(self):
        n = 0
        for t in list(self.trades):
            if t.order_id is not None and t in self.trades:
                self._cancel(t)
                n += 1
        self.sg_cancel_all()
        log.info("Cancelled %d bot orders", n)
        return n

    def place_pending(self, limit=20):
        n = 0
        for t in list(self.trades):
            if n >= limit:
                break
            if t not in self.trades:
                continue
            if t.status == BUY_PENDING and self.can_buy_trade(t):
                if t.buy_price >= self.bid:  # طبقة قديمة فوق السعر → تُعاد تحته بدل الشراء بسعر السوق
                    t.buy_price = self.free_level(t.kind, self.bid)
                    t.order_value = self.order_value(t.kind)
                self.place_buy(t)
                n += 1
            elif t.status == SELL_PENDING and self.can_sell():
                self.place_sell(t)
                n += 1

    def step(self):
        self.bid, self.ask = self.ex.book()
        if self.ex.paper:
            self.ex.simulate(self.bid, self.ask)
        mid = (self.bid + self.ask) / 2
        if self.control == STOPPED:
            self._record_history(mid)
            return
        self.check_fee()
        self.roll_day()
        self.check_stable()
        self.sync_orders()
        self.update_regime()
        self.track_settle()
        self.update_boost()
        self.manage_hedge(mid)
        self.update_guards(mid)
        self.hunt_trail()
        if self.pending_respace and self.can_buy():
            self.pending_respace = False
            self.respace_buys()
        self.classify_stuck(mid)
        self.check_stop_loss(mid)
        if self.control == RUNNING:
            if not self.initialized:
                self.init_grid()
            self.manage_bottom()
            self.manage_rotation(mid)
            if not self.buys_blocked:
                self.trail("GRID")
        self.place_pending()
        self.manage_sell_grid(mid)
        self.manage_avg_exit()
        self.manage_upbelt()
        self._record_history(mid)

    # ======================================================================
    # جانب العملات: «بيع ثم شراء» بعملات مملوكة (Spot فقط) + موازنة من الأرباح
    # ======================================================================
    def sg_on(self):
        return bool(getattr(self.s, "SELL_GRID_ENABLED", False))

    def sg_step(self):
        v = D(getattr(self.s, "SELL_GRID_STEP_PERCENT", 0) or 0)
        return (v if v > 0 else D(self.s.GRID_STEP_PERCENT)) / HUNDRED

    def _sg_slots(self):
        return self.sg.setdefault("slots", [])

    def sg_init(self, mid):
        f, s = self.f, self.s
        cap = D(getattr(s, "SELL_GRID_CAPITAL", 0) or 0)
        if cap <= 0 or mid <= 0:
            return
        want = cap / mid
        if self.ex.paper:
            # المحاكاة: إيداع افتراضي لعملات بقيمة رأس مال هذا الجانب
            self.ex._s("base", self.ex._g("base") + want)
            if self.start_equity is not None:
                self.start_equity += cap
            coins = want
        else:
            base, _ = self._balances()
            held = sum((t.qty for t in self.trades if t.qty > 0), ZERO)
            free = max(ZERO, base - held)
            coins = min(want, free)
            if coins * mid < cap * D("0.98"):
                self.notify("warning", "عملات جانب البيع غير كافية",
                            f"المطلوب {want:.3f} {f.base} والمتاح خارج الشبكة {free:.3f}. سيعمل الجانب بما هو متاح.", True)
        n = int(getattr(s, "SELL_GRID_LAYERS", 0) or 0) or int(s.GRID_LAYERS)
        n = max(1, min(n, int(coins * mid / (f.min_notional * D("1.2"))) if f.min_notional > 0 else n))
        q = floor_step(coins / D(n), f.step)
        if q <= 0 or q < f.min_qty:
            self.notify("danger", "تعذّر بدء جانب العملات", "الكمية أصغر من الحد الأدنى للمنصة.", True)
            return
        step = self.sg_step()
        slots = self._sg_slots()
        for k in range(n):
            slots.append({"id": k + 1, "coin": str(q), "cash": "0", "sq": "0", "rb": False,
                          "px": str(ceil_step(mid * (ONE + step * D(k + 1)), f.tick)), "oid": None, "st": "S"})
        self.sg.update({"start_coins": str(q * n), "cycles": 0, "coin_gain": "0", "rebal_count": 0,
                        "rebal_spent": "0", "started_at": time.time()})
        self.notify("success", "بدأ جانب العملات",
                    f"{n} طبقة × {q} {f.base} (بيع ثم شراء بفارق {step * 100:.2f}%).", True)

    def _sg_apply(self, sl, side, price, qty):
        """تطبيق تنفيذ (كامل أو جزئي) على طبقة من جانب العملات."""
        fee = self.maker_fee or ZERO
        if side == "SELL":
            sl["coin"] = str(max(ZERO, D(sl["coin"]) - qty))
            sl["cash"] = str(D(sl["cash"]) + qty * price * (ONE - fee))
            sl["sq"] = str(D(sl["sq"]) + qty)
        else:
            got = qty * (ONE - fee)
            sl["coin"] = str(D(sl["coin"]) + got)
            sl["cash"] = str(max(ZERO, D(sl["cash"]) - qty * price))

    def _sg_done(self, sl, side, price):
        f, step = self.f, self.sg_step()
        sl["oid"] = None
        if side == "SELL":
            sl["st"], sl["px"] = "B", str(floor_step(price * (ONE - step), f.tick))
        else:
            gain = D(sl["coin"]) - D(sl["sq"]) if not sl.get("rb") else ZERO
            if sl.get("rb"):
                self.sg["rebal_count"] = self.sg.get("rebal_count", 0) + 1
            else:
                self.sg["cycles"] = self.sg.get("cycles", 0) + 1
                self.sg["coin_gain"] = str(D(self.sg.get("coin_gain", "0")) + gain)
            sl["coin"] = str(D(sl["coin"]) + ZERO)
            sl["sq"], sl["rb"] = "0", False
            sl["st"], sl["px"] = "S", str(ceil_step(price * (ONE + step), f.tick))

    def _sg_cancel(self, sl):
        oid = sl.get("oid")
        if oid is None:
            return "NONE"
        side = "SELL" if sl["st"] == "SO" else "BUY"
        status, exec_qty = self.ex.cancel(oid)
        o = self.ex.get_order(oid) if status == "FILLED" or exec_qty > 0 else None
        self.ex.forget(oid)
        sl["oid"] = None
        if status == "FILLED":
            self._sg_apply(sl, side, D(o["price"]), D(o["executedQty"]))
            self._sg_done(sl, side, D(o["price"]))
            return "FILLED"
        if exec_qty > 0:
            self._sg_apply(sl, side, D(o["price"]), exec_qty)
        sl["st"] = "S" if side == "SELL" else "B"
        return "CANCELED"

    def sg_sync(self):
        live = [sl for sl in self._sg_slots() if sl.get("oid") is not None]
        if not live:
            return
        open_ids = self.ex.open_order_ids()
        for sl in live:
            if sl["oid"] in open_ids:
                continue
            o = self.ex.get_order(sl["oid"])
            side = "SELL" if sl["st"] == "SO" else "BUY"
            self.ex.forget(sl["oid"])
            sl["oid"] = None
            if o["status"] == "FILLED":
                self._sg_apply(sl, side, D(o["price"]), D(o["executedQty"]))
                self._sg_done(sl, side, D(o["price"]))
            else:
                if D(o["executedQty"]) > 0:
                    self._sg_apply(sl, side, D(o["price"]), D(o["executedQty"]))
                sl["st"] = "S" if side == "SELL" else "B"

    def sg_place(self):
        f = self.f
        for sl in self._sg_slots():
            if sl.get("oid") is not None:
                continue
            if sl["st"] == "S" and self.control in (RUNNING, PAUSED):
                qty, price, side = floor_step(D(sl["coin"]), f.step), ceil_step(D(sl["px"]), f.tick), "SELL"
                if qty < f.min_qty or qty * price < f.min_notional:
                    continue
            elif sl["st"] == "B" and self.control == RUNNING:
                price = floor_step(D(sl["px"]), f.tick)
                qty, side = floor_step(D(sl["cash"]) / price, f.step) if price > 0 else ZERO, "BUY"
                if qty < f.min_qty or qty * price < f.min_notional:
                    continue
            else:
                continue
            for _ in range(int(self.s.MAX_REPRICE_ATTEMPTS)):
                self.order_seq += 1
                cid = f"{self.s.ORDER_TAG}X{side[0]}{sl['id']}x{self.order_seq}"[:36]
                try:
                    r = self.ex.place(side, fmt(price, f.tick), fmt(qty, f.step), cid)
                except OrderRejected as e:
                    if e.would_take:
                        self.bid, self.ask = self.ex.book()
                        if side == "SELL":
                            price = max(price + f.tick, ceil_step(self.ask, f.tick))
                        else:
                            price = min(price - f.tick, floor_step(self.bid, f.tick))
                            qty = floor_step(D(sl["cash"]) / price, f.step)
                        continue
                    self.last_error = f"COIN-SIDE {side} #{sl['id']}: {e}"
                    log.warning(self.last_error)
                    break
                sl["oid"], sl["px"], sl["st"] = r["orderId"], str(price), "SO" if side == "SELL" else "BO"
                break

    def sg_trail(self, mid):
        """أوامر البيع تلاحق السعر نزولاً: كل دورة بيع ثم شراء أرخص تزيد العملات مهما كان المستوى."""
        step = self.sg_step()
        holders = [sl for sl in self._sg_slots() if sl["st"] in ("S", "SO")]
        if not holders:
            return
        lowest = min(D(sl["px"]) for sl in holders)
        if self.ask > lowest * (ONE - step) ** 2:
            return
        for sl in holders:
            if sl["st"] == "SO" and self._sg_cancel(sl) == "FILLED":
                continue
        holders = [sl for sl in self._sg_slots() if sl["st"] == "S"]
        busy = [D(sl["px"]) for sl in self._sg_slots() if sl["st"] in ("B", "BO")]
        k, targets = 1, []
        while len(targets) < len(holders) and k < 1000:
            t = ceil_step(mid * (ONE + step * D(k)), self.f.tick)
            if all(abs(t - b) / b > step / 2 for b in busy):
                targets.append(t)
            k += 1
        for sl, t in zip(sorted(holders, key=lambda x: D(x["px"])), targets):
            sl["px"] = str(t)

    def sg_rebalance(self, mid):
        """موازنة: في الاتجاه الصاعد فقط، ومن الأرباح المحققة فقط، تُعاد طبقة باعت ولم تُعد الشراء إلى عملات."""
        s = self.s
        if not getattr(s, "REBALANCE_ENABLED", False) or self.control != RUNNING:
            return
        now = time.time()
        if now - self.sg.get("rebal_checked", 0) < 600:
            return
        self.sg["rebal_checked"] = now
        n = int(getattr(s, "TREND_MA_DAYS", 50) or 50)
        if now - self.sg.get("ma_at", 0) >= 3600:
            try:
                c = self.ex.daily_closes(n)
                self.sg["ma"] = str(sum(c[-n:], ZERO) / D(n)) if len(c) >= n else None
                self.sg["ma_at"] = now
            except Exception as e:
                log.warning("Rebalance MA error: %s", e)
        ma = D(self.sg["ma"]) if self.sg.get("ma") else None
        if ma is None or mid <= ma:
            return  # الهبوط: لا موازنة (لا نبيع ولا نشتري خارج الشبكة)
        start = D(self.sg.get("start_coins", "0"))
        if start <= 0:
            return
        slots = self._sg_slots()
        equiv = sum((D(sl["coin"]) + D(sl["cash"]) / mid for sl in slots), ZERO)
        drift = D(getattr(s, "REBALANCE_DRIFT_PERCENT", 15) or 15)
        if (start - equiv) / start * HUNDRED < drift:
            return
        step = self.sg_step()
        stuck = [sl for sl in slots if sl["st"] in ("B", "BO") and D(sl["px"]) < mid * (ONE - step * 3)]
        if not stuck:
            return
        sl = max(stuck, key=lambda x: D(x["px"]))  # الأقرب للسعر = أقل تكلفة تعويض
        if sl["st"] == "BO" and self._sg_cancel(sl) == "FILLED":
            return
        price = floor_step(self.bid, self.f.tick)
        need = D(sl["sq"]) * price - D(sl["cash"])
        budget = self.realized - D(self.sg.get("rebal_spent", "0"))
        if need > 0:
            if need > budget:
                return
            sl["cash"] = str(D(sl["cash"]) + need)
            self.sg["rebal_spent"] = str(D(self.sg.get("rebal_spent", "0")) + need)
        sl["px"], sl["rb"], sl["st"] = str(price), True, "B"
        self.notify("info", "موازنة العملات",
                    f"إعادة {sl['sq']} {self.f.base} عند {price} (تعويض {max(need, ZERO):.2f}$ من الأرباح).", False)

    def sg_cancel_all(self):
        for sl in self._sg_slots():
            if sl.get("oid") is not None:
                self._sg_cancel(sl)

    def manage_sell_grid(self, mid):
        slots = self._sg_slots()
        if not self.sg_on():
            if slots:
                self.sg_cancel_all()
                self.sg["slots"] = []
                self.notify("info", "أُوقف جانب العملات", "أُلغيت أوامره، وبقيت العملات والنقد في محفظتك.", True)
            return
        if self.control == STOPPED:
            return
        self.sg_sync()
        if not slots and self.control == RUNNING:
            self.sg_init(mid)
        self.sg_trail(mid)
        self.sg_rebalance(mid)
        self.sg_place()

    def check_stable(self):
        """العملة المستقرة (FDUSD مثلاً) يجب أن تبقى قرب الدولار؛ إن ابتعدت يتوقف الشراء ويصلك تنبيه."""
        quote = self.f.quote if self.f else ""
        if quote in ("USDT", "") or Client is None or not isinstance(getattr(self.ex, "client", None), Client):
            return
        now = time.time()
        if now - self.stable_checked_at < 300:
            return
        self.stable_checked_at = now
        try:
            t = self.ex.client.get_orderbook_ticker(symbol=f"{quote}USDT")
            px = (D(t["bidPrice"]) + D(t["askPrice"])) / 2
        except Exception as e:
            log.warning("Stablecoin check failed: %s", e)
            return
        self.stable_price = px
        dev = abs(px - ONE)
        if not self.stable_blocked and dev > D(getattr(self.s, "STABLE_DEVIATION_PERCENT", 0.5)) / HUNDRED:
            self.stable_blocked = True
            for t in list(self.trades):
                if t.status == BUY_OPEN and t in self.trades:
                    self._cancel(t)
            self.notify("danger", f"تنبيه {quote}", f"سعر {quote} = {px:.4f}$ (ابتعد عن الدولار). أُوقف الشراء، والبيع مستمر.", True)
        elif self.stable_blocked and dev < D("0.003"):
            self.stable_blocked = False
            self.notify("success", f"{quote} عاد طبيعياً", f"السعر {px:.4f}$. استُؤنف الشراء.", True)

    def market_snapshot(self):
        """حالة السوق والأنظمة التلقائية للعرض في التطبيق."""
        er = float(self.regime_er or 0)
        th = float(getattr(self.s, "RANGE_ER_THRESHOLD", 0.3) or 0.3)
        bottom_live = any(t.kind == "BOTTOM" for t in self.trades)
        if self.rotating:
            state = "rotate"
        elif bottom_live and self.any_stuck():
            state = "deep"
        elif self.any_stuck() and self.regime_dir == "up":
            state = "recover"
        elif er >= th:
            state = "down" if self.regime_dir == "down" else "up"
        else:
            state = "range"
        base = self.order_value("GRID")
        lent = float(max(ZERO, (self.boost_mult - ONE)) * base * D(max(1, int(getattr(self.s, "RANGE_BOOST_LAYERS", 5) or 5))))
        own = float(self.reserve_in_use)
        res = float(D(self.s.RESERVE_CAPITAL))
        mult, src, shifted = float(self.boost_mult), "reserve", 0.0
        shift = D(str(getattr(self.s, "TOP_SHIFT", 0) or 0))
        if shift > 0 and not getattr(self.s, "TOP_SHIFT_PLUS_BOOST", False):
            # التكبير الآن من الشبكات السفلية لا من الاحتياط
            n = int(getattr(self.s, "TOP_SHIFT_LAYERS", 10) or 10)
            held = sum(1 for x in self.slots("GRID") if x.status == SELL_OPEN and getattr(x, "top_boost", False))
            active = held < n
            mult, src, lent = (float(ONE + shift) if active else 1.0), "bottom", 0.0
            shifted = float(shift * base * D(n)) if active else 0.0
        return {"state": state, "er": er, "sigma": float(self.regime.get("atr_pct", 0) or 0),
                "step": float(self.step_pct("GRID") * 100), "sell": float(self.sell_pct("GRID") * 100), "mult": mult,
                "src": src, "shifted": shifted, "lent": lent, "own": own, "free": max(0.0, res - lent - own)}

    def roll_day(self):
        key = str(int(time.time() // 86400))  # يوم UTC
        if key != self.day_key:
            if self.day_key:
                profit = float(self.realized - self.day_start_realized)
                cycles = self.cycles - self.day_start_cycles
                self.daily_log.append([int(self.day_key), round(profit, 2), cycles])
                self.daily_log = self.daily_log[-400:]
                m = self.market_snapshot()
                names = {"range": "عرضي", "up": "صعود", "down": "هبوط", "deep": "هبوط عميق", "rotate": "تدوير", "recover": "تعافٍ"}
                c = self.caution
                tot_min = max(15, c["checks"] * 15)
                log.info("Caution yesterday: fast=%d layer_changes=%d cautious=%d/%d min", c["fast"], c["layers"], c["min"], tot_min)
                self.notify("success", "ملخص أمس",
                            f"ربح {profit:.2f}$ • {cycles} دورة • عالق {sum(1 for t in self.trades if t.stuck)} • السوق: {names.get(m['state'], '')}"
                            f" • حذر {c['min'] * 100 // tot_min}% من الوقت • رد سريع {c['fast']}×", True)
                self.caution = {"fast": 0, "layers": 0, "min": 0, "checks": 0}
                if self.ub:
                    ub = self.ub
                    d0 = self.ub_state.get("day0", {})
                    pnl = ub.pnl(float(self.bid))
                    self.notify("info", "الحزام العلوي (محاكاة) — أمس",
                                f"{ub.cycles - d0.get('cycles', 0)} دورة • النتيجة {pnl - d0.get('pnl', 0):+.2f}$ • "
                                f"إعادة اضطرارية {ub.forced - d0.get('forced', 0)}× • مستعار {ub.lent:.2f} {self.f.base} • "
                                f"الإجمالي منذ البدء {pnl:+.2f}$", True)
                    self.ub_state["day0"] = {"cycles": ub.cycles, "pnl": pnl, "forced": ub.forced}
                if (int(key) + 5) % 7 == 0 and len(self.daily_log) >= 2:  # بداية أسبوع (السبت)
                    week = self.daily_log[-7:]
                    tot = sum(x[1] for x in week)
                    best = max(week, key=lambda x: x[1])
                    self.notify("success", "ملخص الأسبوع",
                                f"ربح {tot:.2f}$ في {len(week)} أيام • متوسط {tot / len(week):.2f}$ يومياً • أفضل يوم {best[1]:.2f}$", True)
            self.day_key, self.day_start_realized, self.day_start_cycles = key, self.realized, self.cycles

    def manage_avg_exit(self):
        """البيع على المتوسط (اختياري): الصفقات العالقة البعيدة تُباع عند متوسط شرائها + فارق البيع،
        بدل هدف كل صفقة. الأهداف تُخفض فقط ولا تُرفع. مطفأ افتراضياً."""
        if not getattr(self.s, "AVG_EXIT", False):
            return
        now = time.time()
        if now - getattr(self, "_avg_exit_at", 0) < float(getattr(self.s, "AVG_EXIT_SEC", 600)):
            return
        self._avg_exit_at = now
        bid = self.bid
        far = D(str(getattr(self.s, "AVG_EXIT_FAR", 2.0))) / HUNDRED
        group = [t for t in self.slots("GRID") if t.status == SELL_OPEN and t.qty > 0 and t.sell_price > bid * (ONE + far)]
        if len(group) < int(getattr(self.s, "AVG_EXIT_MIN", 3)):
            return
        qty = sum(t.qty for t in group)
        avg = sum(t.buy_price * t.qty for t in group) / qty
        tgt = ceil_step(avg * (ONE + self.sell_pct("GRID")), self.f.tick)
        if tgt <= ceil_step(self.ask * (ONE + self.sell_pct("GRID")), self.f.tick):
            return
        for t in group:
            if t.sell_price > tgt + self.f.tick:
                if self._cancel(t) != "CANCELED":
                    continue
                t.sell_price = tgt
                self.place_sell(t)

    def manage_upbelt(self):
        """الحزام العلوي — وضع SHADOW فقط حالياً: نموذج حسابي على الأسعار الحية، لا يضع أي أمر."""
        mode = str(getattr(self.s, "UP_BELT_MODE", "OFF") or "OFF").upper()
        if mode == "OFF" or str(getattr(self.s, "BOT_ID", "main")) != "main":
            return
        if self.ub is None:
            from upbelt import UpBelt
            self.ub = UpBelt(getattr(self.s, "UP_BELT_PCT", 0.6), getattr(self.s, "UP_BELT_N", 5),
                             getattr(self.s, "UP_BELT_STEP", 0.2), getattr(self.s, "UP_BELT_FAR", 3.0))
            if self.ub_state:
                self.ub.load(self.ub_state)
            else:
                self.ub_state = {"started_at": time.time()}
        day0 = self.ub_state.get("day0")
        started = self.ub_state.get("started_at", time.time())
        try:
            self.ub.tick(self.bid, self.ask, self.trades)
        except Exception as e:  # المحاكاة لا يجب أن تعطل البوت أبداً
            log.warning("Up-belt shadow error: %s", e)
            return
        st = self.ub.to_dict()
        st["started_at"] = started
        if day0:
            st["day0"] = day0
        self.ub_state = st
        now = time.time()
        if now - self.ub_logged >= 3600:
            self.ub_logged = now
            log.info("Up-belt SHADOW: lent %.3f, cycles %d, forced %d, pnl %.2f$, sells %d, rebuys %d",
                     self.ub.lent, self.ub.cycles, self.ub.forced, self.ub.pnl(float(self.bid)),
                     len(self.ub.sells), len(self.ub.rebuys))

    def ub_snapshot(self, mid):
        ub = self.ub
        if not ub:
            return None
        p = float(mid)
        d0 = self.ub_state.get("day0", {})
        pnl = ub.pnl(p)
        return {"mode": str(getattr(self.s, "UP_BELT_MODE", "OFF")).upper(),
                "pct": float(ub.pct), "step": ub.s * 100, "far": ub.far * 100,
                "lent": round(ub.lent, 4), "cycles": ub.cycles, "forced": ub.forced, "pnl": round(pnl, 2),
                "day_cycles": ub.cycles - d0.get("cycles", 0), "day_pnl": round(pnl - d0.get("pnl", 0), 2),
                "started_at": int(self.ub_state.get("started_at", 0) or 0),
                "sells": [[round(px, 4), round(q, 4)] for px, q in sorted(ub.sells)][:10],
                "rebuys": [[round(px, 4), round(c / px, 4)] for px, c in sorted(ub.rebuys, reverse=True)][:10]}

    def sg_snapshot(self, mid):
        slots = self._sg_slots()
        coins = sum((D(sl["coin"]) for sl in slots), ZERO)
        cash = sum((D(sl["cash"]) for sl in slots), ZERO)
        start = D(self.sg.get("start_coins", "0"))
        return {"enabled": self.sg_on(), "layers": len(slots), "coins": float(coins), "cash": float(cash),
                "start_coins": float(start),
                "coin_equiv": float(coins + cash / mid) if mid else 0.0,
                "cycles": self.sg.get("cycles", 0), "coin_gain": float(D(self.sg.get("coin_gain", "0"))),
                "rebalance": bool(getattr(self.s, "REBALANCE_ENABLED", False)),
                "rebal_count": self.sg.get("rebal_count", 0), "rebal_spent": float(D(self.sg.get("rebal_spent", "0"))),
                "sells": sorted(float(sl["px"]) for sl in slots if sl["st"] in ("S", "SO"))[:40],
                "buys": sorted((float(sl["px"]) for sl in slots if sl["st"] in ("B", "BO")), reverse=True)[:40]}

    # ---------------- لوحة المتابعة ----------------
    def _balances(self):
        if time.time() - self.last_balance_at > 30 or self.ex.paper:
            try:
                self.last_balance = self.ex.balances(self.f)
                self.last_balance_at = time.time()
            except Exception as e:
                log.warning("Balance fetch failed: %s", e)
        return self.last_balance

    def _record_history(self, mid):
        now = time.time()
        if self.history and now - self.history[-1][0] < float(self.s.HISTORY_POINT_MINUTES) * 60:
            return
        base, quote = self._balances()
        self.history.append([int(now), float(self.realized + self.offset_pool), float(quote + base * mid)])
        self.history = self.history[-500:]

    def snapshot(self):
        mid = (self.bid + self.ask) / 2 if self.ask else ZERO
        base, quote = self._balances()
        base_val = base * mid
        equity = quote + base_val
        if self.start_equity is None and equity > 0:
            self.start_equity = equity
        positions = [t for t in self.trades if t.qty > 0]
        unrealized = sum((t.qty * mid - (t.cost - t.offset) for t in positions), ZERO)
        stuck = sorted([t for t in self.trades if t.stuck], key=lambda x: x.buy_price, reverse=True)

        def ladder(cond, attr):
            return sorted(float(getattr(t, attr)) for t in self.trades if cond(t))[:80]

        return {
            "symbol": self.symbol, "mode": "DRY" if self.dry_run else "LIVE", "control": self.control,
            "base_asset": self.f.base if self.f else "", "quote_asset": self.f.quote if self.f else "",
            "price": float(mid), "bid": float(self.bid), "ask": float(self.ask),
            "realized": float(self.realized), "cycles": self.cycles,
            "grid_cycles": self.grid_cycles, "bottom_cycles": self.bottom_cycles,
            "bottom_profit_total": float(self.bottom_profit_total),
            "offset_pool": float(self.offset_pool), "offset_used": float(self.offset_used_total),
            "compound_pending": float(self.compound_pending), "capital_bonus": float(self.capital_bonus),
            "extra_layers": self.extra_layers, "order_value": float(self.order_value()),
            "profit_per_cycle": float(self.order_value() * self.sell_pct("GRID")),
            "layers": len(self.slots("GRID")), "reserve_in_use": float(self.reserve_in_use),
            "open_buys": sum(1 for t in self.trades if t.status == BUY_OPEN),
            "open_sells": sum(1 for t in self.trades if t.status == SELL_OPEN),
            "pending": sum(1 for t in self.trades if t.status in (BUY_PENDING, SELL_PENDING)),
            "stuck_count": len(stuck),
            "unrealized": float(unrealized), "equity": float(equity),
            "start_equity": float(self.start_equity or 0),
            "base_balance": float(base), "quote_balance": float(quote),
            "bot_qty": float(sum((t.qty for t in positions), ZERO) - sum((v for k, v in getattr(self, "partial_exec", {}).items()
                                                                         if any(t.order_id == k and t.status == SELL_OPEN for t in positions)), ZERO)
                          + sum((v for k, v in getattr(self, "partial_exec", {}).items()
                                 if any(t.order_id == k and t.status == BUY_OPEN for t in self.trades)), ZERO)),
            "base_ratio": float(base_val / equity * HUNDRED) if equity > 0 else 0.0,
            "market": self.market_snapshot(),
            "today_profit": float(self.realized - self.day_start_realized), "today_cycles": self.cycles - self.day_start_cycles, "caution": dict(self.caution),
            "fund": self.fund_snapshot(),
            "daily": self.daily_log[-400:], "coin_ratio": float(self.coin_ratio() * 100) if self.f else 0.0,
            "stable": {"blocked": self.stable_blocked, "price": None if self.stable_price is None else float(self.stable_price)},
            "boost": {"enabled": bool(getattr(self.s, "RANGE_BOOST_ENABLED", False)), **self.boost_info,
                      "paused_until": float(self.boost_paused_until) if time.time() < self.boost_paused_until else 0,
                      "mult": float(self.boost_mult), "value": float(self.order_value() * self.boost_mult),
                      "profit": float(self.order_value() * self.boost_mult * self.sell_pct("GRID"))},
            "regime": {**self.regime, "adaptive": bool(getattr(self.s, "ADAPTIVE_STEP", False)),
                       "step_now": float(self.step_pct("GRID") * 100)},
            "hedge": {"enabled": False, "on": self.hedge_on,
                      "qty": float(self.hedge.qty) if self.hedge else 0.0,
                      "pnl": float(self.hedge_pnl(mid)) if self.hedge_state else 0.0,
                      "trigger": None if self.hedge_trigger is None else float(self.hedge_trigger),
                      "recentering": self.recentering, "recenters": self.recenters,
                      "hunt_cycles": self.hunt_cycles, "rotating": self.rotating,
                      "hunt_lots": sum(1 for t in self.trades if t.kind == "HUNT")},
            "guards": {"trend_on": bool(getattr(self.s, "TREND_FILTER", False)),
                       "trend_bearish": self.trend_bearish,
                       "trend_ma": None if self.trend_ma is None else float(self.trend_ma),
                       "crash_on": bool(getattr(self.s, "CRASH_GUARD", False)),
                       "crash_until": int(self.crash_until),
                       "buys_blocked": self.buys_blocked,
                       "stop_pct": float(getattr(self.s, "STUCK_STOP_LOSS_PERCENT", 0) or 0),
                       "stop_exits": self.stop_exits, "stop_loss_total": float(self.stop_loss_total)},
            "fee": {"maker": None if self.maker_fee is None else float(self.maker_fee),
                    "frozen": self.fee_frozen, "checked_at": int(self.last_fee_check)},
            "stuck": [{"id": t.id, "buy": float(t.buy_price), "sell": float(t.sell_price), "qty": float(t.qty),
                       "offset": float(t.offset),
                       "dist": float((t.sell_price / mid - ONE) * HUNDRED) if mid else 0} for t in stuck[:15]],
            "ladder": {
                "buys": ladder(lambda t: t.kind == "GRID" and t.status in (BUY_OPEN, BUY_PENDING), "buy_price"),
                "sells": ladder(lambda t: t.kind == "GRID" and not t.stuck and t.qty > 0, "sell_price"),
                "stuck": ladder(lambda t: t.stuck, "sell_price"),
                "bottom_buys": ladder(lambda t: t.kind == "BOTTOM" and t.status in (BUY_OPEN, BUY_PENDING), "buy_price"),
                "bottom_sells": ladder(lambda t: t.kind == "BOTTOM" and t.qty > 0, "sell_price"),
                # تفاصيل كل خط للمس في التطبيق: النوع، السعر، القيمة، وسعر الشراء للبيع
                "detail": [
                    {"k": ("SB" if t.kind == "BOTTOM" else "B") if t.qty <= 0 else ("X" if t.stuck else ("SS" if t.kind == "BOTTOM" else "S")),
                     "p": float(t.buy_price if t.qty <= 0 else t.sell_price), "b": float(t.buy_price),
                     "v": float(t.order_value if t.qty <= 0 else t.qty * t.sell_price), "q": float(t.qty),
                     "c": float(t.cost - t.offset), "id": t.id, "f": bool(t.funded)}
                    for t in self.trades if t.kind in ("GRID", "BOTTOM") and (t.qty > 0 or t.status in (BUY_OPEN, BUY_PENDING))][:120],
            },
            "sell_grid": self.sg_snapshot(mid) if (self.sg_on() or self._sg_slots()) else {"enabled": False},
            "upbelt": self.ub_snapshot(mid),
            "history": self.history[-200:],
            "started_at": int(self.started_at),
            "last_error": self.last_error if time.time() - getattr(self, "last_error_at", 0) < 600 else "",
        }

    def console_dashboard(self):
        s = self.snapshot()
        lines = [
            "=" * 64,
            f" {s['symbol']} | {s['mode']} | {s['control']} | {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f" Price      : {s['bid']} / {s['ask']}",
            f" Realized   : {s['realized']:.4f} $   Cycles: {s['cycles']} (grid {s['grid_cycles']}, bottom {s['bottom_cycles']})",
            f" Order value: {s['order_value']:.2f} $  (~{s['profit_per_cycle']:.4f} $/cycle)  Layers: {s['layers']} (+{s['extra_layers']})",
            f" Offset pool: {s['offset_pool']:.4f} $  used: {s['offset_used']:.4f} $  Reserve in use: {s['reserve_in_use']:.2f} $",
            f" Orders     : buys {s['open_buys']} | sells {s['open_sells']} | pending {s['pending']} | STUCK {s['stuck_count']}",
            f" Equity     : {s['equity']:.2f} $  Unrealized: {s['unrealized']:.2f} $  Coin share: {s['base_ratio']:.1f}%",
            f" Caution    : fast {s.get('caution', {}).get('fast', 0)} | layer changes {s.get('caution', {}).get('layers', 0)} | cautious {s.get('caution', {}).get('min', 0)}/{s.get('caution', {}).get('checks', 0) * 15} min",
            f" Fee guard  : maker={s['fee']['maker']}  {'FROZEN' if s['fee']['frozen'] else 'OK'}",
        ]
        for x in s["stuck"][:5]:
            lines.append(f"   STUCK #{x['id']}: buy {x['buy']} → sell {x['sell']} (+{x['dist']:.1f}%) offset {x['offset']:.3f}")
        lines.append("=" * 64)
        print("\n".join(lines), flush=True)
