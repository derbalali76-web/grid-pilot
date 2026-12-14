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
                                         price=price, quantity=qty, newClientOrderId=client_id)
        except BinanceAPIException as e:
            msg = str(getattr(e, "message", e))
            raise OrderRejected(msg, would_take="immediately match" in msg.lower())
        return {"orderId": int(r["orderId"]), "status": r["status"]}

    def cancel(self, order_id):
        """يعيد (الحالة، الكمية المنفذة)."""
        try:
            r = self.client.cancel_order(symbol=self.symbol, orderId=order_id)
            return r["status"], D(r["executedQty"])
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


class LiveHedge(PaperHedge):
    """عقد بيع حقيقي على Binance USDⓈ-M (وضع One-way، هامش معزول).
    تجريبي: يجب اختباره بمبلغ صغير قبل الاعتماد عليه."""

    def __init__(self, state, client, symbol, leverage):
        super().__init__(state)
        self.client, self.symbol, self.leverage = client, symbol, int(leverage)
        self.step, self.tick = D("0.01"), D("0.01")
        try:
            for sym in client.futures_exchange_info()["symbols"]:
                if sym["symbol"] == symbol:
                    for f in sym["filters"]:
                        if f["filterType"] == "LOT_SIZE":
                            self.step = D(f["stepSize"])
                        elif f["filterType"] == "PRICE_FILTER":
                            self.tick = D(f["tickSize"])
        except Exception as e:
            log.warning("Hedge filters error: %s", e)
        try:  # هامش معزول: لا يُمس إلا ضمان هذا العقد
            client.futures_change_margin_type(symbol=symbol, marginType="ISOLATED")
        except Exception as e:
            if "No need to change" not in str(e):
                log.warning("Hedge margin type: %s", e)
        try:
            client.futures_change_leverage(symbol=symbol, leverage=self.leverage)
        except Exception as e:
            log.warning("Hedge leverage set failed: %s", e)

    def set_short(self, target, price):
        target = floor_step(target, self.step)
        q = self.qty
        if target == q:
            return
        side = "SELL" if target > q else "BUY"
        amount = abs(target - q)
        kw = {"reduceOnly": "true"} if side == "BUY" else {}
        self.client.futures_create_order(symbol=self.symbol, side=side, type="MARKET",
                                         quantity=fmt(amount, self.step), **kw)
        super().set_short(target, price)

    def protect(self, release_price):
        """أمر أمان محفوظ عند Binance: يغلق العقد عند سعر الرفع حتى لو توقف البوت أو الخادم."""
        self.cancel_protect()
        stop = ceil_step(release_price, self.tick)
        r = self.client.futures_create_order(symbol=self.symbol, side="BUY", type="STOP_MARKET",
                                             stopPrice=fmt(stop, self.tick), closePosition="true",
                                             workingType="MARK_PRICE")
        self.st["stop_price"] = str(stop)
        self.st["stop_id"] = r.get("orderId")

    def cancel_protect(self):
        try:
            self.client.futures_cancel_all_open_orders(symbol=self.symbol)
        except Exception as e:
            log.warning("Cancel hedge stop: %s", e)
        self.st.pop("stop_id", None)
        self.st.pop("stop_price", None)

    def sync(self):
        """الكمية الفعلية المباعة على المكشوف في Binance (لاكتشاف تنفيذ أمر الأمان أثناء غياب البوت)."""
        pos = self.client.futures_position_information(symbol=self.symbol)
        amt = sum((D(p["positionAmt"]) for p in pos), ZERO)
        return -amt if amt < 0 else ZERO

    def margin_ok(self, notional):
        bal = self.client.futures_account_balance()
        usdt = next((D(b.get("availableBalance", b.get("balance", "0"))) for b in bal if b["asset"] == "USDT"), ZERO)
        need = notional / D(self.leverage) * D("1.1")
        return usdt >= need, usdt, need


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
        self.hunt_cycles = st.get("hunt_cycles", 0)
        self.hedge_extra_qty = D(st.get("hedge_extra_qty", "0"))
        self.dyn_step = D(st["dyn_step"]) if st.get("dyn_step") else None
        self.regime = st.get("regime", {})
        self.regime_checked_at = 0.0
        self.trend_checked_at = 0.0
        self.price_window = deque()
        self.sg = st.get("sell_grid", {})  # جانب العملات (بيع ثم شراء)

    def save_state(self):
        st = {
            "symbol": self.symbol, "initialized": self.initialized,
            "next_trade_id": self.next_trade_id, "order_seq": self.order_seq,
            "trades": [t.to_dict() for t in self.trades],
            "realized": str(self.realized), "cycles": self.cycles,
            "grid_cycles": self.grid_cycles, "bottom_cycles": self.bottom_cycles,
            "bottom_profit_total": str(self.bottom_profit_total),
            "offset_pool": str(self.offset_pool), "offset_used_total": str(self.offset_used_total),
            "compound_pending": str(self.compound_pending), "capital_bonus": str(self.capital_bonus),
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
            "hunt_cycles": self.hunt_cycles, "rotating": self.rotating, "hedge_extra_qty": str(self.hedge_extra_qty),
            "dyn_step": None if self.dyn_step is None else str(self.dyn_step), "regime": self.regime,
            "hedge_trigger": None if self.hedge_trigger is None else str(self.hedge_trigger),
            "sell_grid": self.sg,
            "saved_at": time.time(),
        }
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        os.replace(tmp, self.state_file)  # كتابة ذرّية: لا يتلف الملف عند انقطاع الكهرباء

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
        if kind == "GRID" and getattr(self.s, "ADAPTIVE_STEP", False) and self.dyn_step is not None:
            return self.dyn_step
        return D(self.s.GRID_STEP_PERCENT if kind == "GRID" else self.s.BOTTOM_STEP_PERCENT) / HUNDRED

    def layer_gap(self, depth):
        """المسافة إلى الطبقة رقم depth تحت السابقة: كثيفة قرب السعر ومتباعدة كلما نزلنا."""
        g = D(getattr(self.s, "GRID_TIER_GROWTH", 1) or 1)
        return self.step_pct("GRID") * (g ** max(0, depth - 1))

    def update_regime(self):
        """يقيس حالة السوق كل ساعة: ATR (قوة التذبذب) + Efficiency Ratio (عرضي أم اتجاه)."""
        if not getattr(self.s, "ADAPTIVE_STEP", False):
            self.dyn_step = None
            return
        now = time.time()
        if self.dyn_step is not None and now - self.regime_checked_at < 3600:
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
        step = min(hi, max(lo, atr * D(self.s.ATR_MULT)))
        trend_down = er >= D(self.s.ER_TREND_THRESHOLD) and closes[-1] < closes[0]
        if trend_down:
            step = hi  # هبوط باتجاه واضح → أقصى تباعد
        prev = self.dyn_step
        self.dyn_step = step
        if (getattr(self.s, "RESPACE_ON_REGIME", False) and prev is not None and self.initialized
                and abs(step - prev) / prev >= D(self.s.RESPACE_CHANGE_RATIO)):
            self.respace_buys()
        self.regime = {"atr_pct": float(atr * 100), "er": float(er), "step_pct": float(step * 100),
                       "state": "trend_down" if trend_down else ("calm" if step <= lo else "active")}
        if prev is not None and abs(step - prev) / prev > D("0.5"):
            log.info("Adaptive step %.3f%% → %.3f%% (ATR %.2f%%, ER %.2f)", prev * 100, step * 100, atr * 100, er)

    def order_value(self, kind="GRID"):
        if kind == "GRID":
            return (D(self.s.ACTIVE_CAPITAL) + self.capital_bonus) / D(max(1, int(self.s.GRID_LAYERS)))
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

    def can_buy_trade(self, t):
        """صفقات صيد الهبوط تشتري أثناء الحماية (المخاطرة مغطاة بالعقد)، الباقي يخضع للحمايات."""
        if t.kind == "HUNT":
            return self.control == RUNNING and not self.fee_frozen and (self.hedge_on or self.rotating)
        return self.can_buy()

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
    def place_buy(self, t):
        t.status = BUY_PENDING
        if not self.can_buy_trade(t):
            return False
        f = self.f
        price = floor_step(t.buy_price, f.tick)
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
                self.last_error = f"BUY #{t.id}: {e}"
                log.warning(self.last_error)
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
                self.last_error = f"SELL #{t.id}: {e}"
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
                fr.sell_price = ceil_step(t.buy_price * (ONE + self.step_pct(t.kind)), self.f.tick)
                self.place_sell(fr)
            else:
                self.close_cycle(t, exec_qty, t.sell_price)
        return "CANCELED"

    # ---------------- التنفيذ والدورات ----------------
    def sync_orders(self):
        tracked = [t for t in self.trades if t.order_id is not None and t.status in (BUY_OPEN, SELL_OPEN)]
        if not tracked:
            return
        open_ids = self.ex.open_order_ids()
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
            t.sell_price = ceil_step(price * (ONE + self.step_pct(t.kind)), self.f.tick)
            t.status = SELL_PENDING
            log.info("BUY  filled #%s %s @ %s → sell @ %s", t.id, qty, price, t.sell_price)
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
            self.offset_pool += profit  # أرباح القاع تذهب لصندوق التخفيض
            label = "BOTTOM"
        else:
            self.grid_cycles += 1
            self.realized += profit
            self.compound_pending += profit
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
        t.order_value = self.order_value(t.kind)
        if was_stuck:  # الطبقة القديمة بعيدة — تعود تحت السعر الحالي
            t.buy_price = self.free_level(t.kind, self.bid)
        self.place_buy(t)

    def free_level(self, kind, ref):
        """أعلى مستوى شاغر تحت السعر المرجعي بخطوة واحدة على الأقل."""
        step = self.step_pct(kind)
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
            if abs(new_price - t.buy_price) <= max(self.f.tick * 2, new_price * gap / 2):
                continue
            if t.status == BUY_OPEN and self._cancel(t) == "FILLED":
                continue
            if t in self.trades:
                t.buy_price, t.order_value = new_price, self.order_value("GRID")
                self.place_buy(t)
                moved += 1
        if moved:
            log.info("Respaced %d buy orders at step %.3f%% (lowest %s)", moved, self.step_pct("GRID") * 100, level)

    # ---------------- بناء الشبكة ----------------
    def init_grid(self):
        bid = self.bid
        self.update_regime()
        ov = self.order_value("GRID")
        level = bid
        for i in range(1, int(self.s.GRID_LAYERS) + 1):
            level = level * (ONE - self.layer_gap(i))
            price = floor_step(level, self.f.tick)
            t = self.new_trade("GRID", price, ov)
            self.place_buy(t)
            time.sleep(0.05)
        self.initialized = True
        self.started_at = time.time()
        log.info("Grid initialized: %s layers, order value %.2f", self.s.GRID_LAYERS, ov)
        self.notify("success", "تم إطلاق الشبكة",
                    f"{self.symbol}: {self.s.GRID_LAYERS} طبقة × {ov:.2f}$ "
                    f"({'محاكاة' if self.dry_run else 'حقيقي'})", True)

    def sync_layer_count(self):
        """يطابق عدد الطبقات مع الإعدادات بعد تعديل GRID_LAYERS أو ACTIVE_CAPITAL."""
        if not self.initialized or self.control != RUNNING:
            return
        target = int(self.s.GRID_LAYERS) + int(self.extra_layers)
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
            if self.ex.paper:
                self.hedge = PaperHedge(self.hedge_state)
            else:
                self.hedge = LiveHedge(self.hedge_state, self.ex.client, self.s.HEDGE_SYMBOL,
                                       self.s.HEDGE_LEVERAGE)
        return self.hedge

    def manage_hedge(self, mid):
        """الحماية خارج النطاق: إذا كسر السعر أدنى طبقة بنسبة HEDGE_TRIGGER_PERCENT يُفتح بيع
        على المكشوف بحجم كل العملة المملوكة، ويُغلق عند العودة فوق خط التفعيل بنسبة HEDGE_RELEASE_PERCENT."""
        if not getattr(self.s, "HEDGE_ENABLED", False) and not self.hedge_on:
            return
        h = self._get_hedge()
        inventory = sum((t.qty for t in self.trades if t.qty > 0), ZERO)
        if not self.hedge_on:
            if not getattr(self.s, "HEDGE_ENABLED", False) or inventory <= 0:
                return
            max_loss_pct = D(getattr(self.s, "HEDGE_MAX_LOSS_PERCENT", 0) or 0)
            if max_loss_pct > 0:
                # التفعيل بحد خسارة: الخسارة غير المحققة في العملات المملوكة ≥ نسبة من رأس المال
                capital = D(self.s.ACTIVE_CAPITAL) + D(self.s.RESERVE_CAPITAL)
                loss = sum(((t.cost - t.offset) - t.qty * mid for t in self.trades if t.qty > 0), ZERO)
                fire = loss >= capital * max_loss_pct / HUNDRED
                trigger = mid
            else:
                slots = [t.buy_price for t in self.trades if t.kind == "GRID" and not t.fragment]
                if not slots:
                    return
                trigger = min(slots) * (ONE - D(self.s.HEDGE_TRIGGER_PERCENT) / HUNDRED)
                fire = mid < trigger
            if fire:
                extra = D(getattr(self.s, "HEDGE_EXTRA_PERCENT", 0) or 0) / HUNDRED
                target = inventory * (ONE + extra)  # حماية زائدة: الجزء الإضافي يربح من استمرار الهبوط
                lev = D(int(self.s.HEDGE_LEVERAGE))
                need = target * mid / lev * D("1.1")
                have = D(getattr(self.s, "HEDGE_MARGIN_USDT", 0) or 0) or None  # المبلغ المخصص في الإعدادات
                try:
                    ok, bal, _ = h.margin_ok(inventory * mid)
                    if bal is not None:  # الحقيقي: لا نتجاوز الرصيد الفعلي ولا المبلغ المحدد
                        have = bal if have is None else min(have, bal)
                except Exception as e:
                    log.warning("Margin check failed: %s", e)
                if have is not None and have < need:
                    # حماية جزئية بقدر الضمان المتاح بدل الفشل الكامل
                    target = min(target, have / D("1.1") * lev / mid)
                    self.notify("danger", "مبلغ Futures لا يكفي لحماية كاملة",
                                f"المتاح {have:.0f} USDT والمطلوب حوالي {need:.0f} USDT. "
                                f"فتحت حماية بنسبة {target / inventory * 100:.0f}% من العملات.", True)
                if target <= 0:
                    return
                try:
                    h.set_short(target, mid)
                except Exception as e:
                    self.last_error = f"HEDGE open: {e}"
                    log.error(self.last_error)
                    return
                self.hedge_on, self.hedge_trigger = True, trigger
                self.hedge_extra_qty = max(ZERO, target - inventory)
                self.hedge_opened_at = time.time()
                self.start_hunt(mid)
                release = trigger * (ONE + D(self.s.HEDGE_RELEASE_PERCENT) / HUNDRED)
                try:
                    h.protect(release)
                except Exception as e:
                    self.last_error = f"HEDGE stop: {e}"
                    self.notify("danger", "تعذّر وضع أمر الأمان على Binance",
                                f"العقد مفتوح لكن دون أمر إغلاق تلقائي عند {release:.2f}. البوت سيغلقه بنفسه ما دام يعمل. ({e})", True)
                self.notify("danger", "تفعيل الحماية بالعقود",
                            f"السعر {mid:.2f} كسر أسفل الشبكة. بيع على المكشوف {inventory} لتجميد الخسارة.", True)
            return
        # الحماية مفعّلة
        release = self.hedge_trigger * (ONE + D(self.s.HEDGE_RELEASE_PERCENT) / HUNDRED)
        try:
            actual = h.sync()
        except Exception as e:
            actual = None
            log.warning("Hedge sync failed: %s", e)
        if actual is not None and actual == 0 and h.qty > 0:
            # أُغلق العقد على Binance (أمر الأمان نُفّذ أثناء غياب البوت، أو إغلاق يدوي)
            PaperHedge.set_short(h, ZERO, release)
            h.cancel_protect()
            self.hedge_on, self.recentering = False, False
            self.notify("info", "أُغلق عقد الحماية على Binance",
                        f"نُفّذ أمر الأمان عند حوالي {release:.2f}. البوت يستأنف العمل.", True)
            return
        hours = float(getattr(self.s, "RECENTER_AFTER_HOURS", 0) or 0)
        if (getattr(self.s, "RECENTER_ENABLED", False) and hours > 0 and not self.recentering
                and time.time() - self.hedge_opened_at >= hours * 3600):
            # إعادة التمركز: بيع كل العملات المحتجزة (الخسارة مجمدة أصلاً بالعقد) ثم شبكة جديدة حول السعر
            self.recentering = True
            for t in self.trades:
                if t.qty > 0:
                    t.stopping = True
            self.notify("warning", "إعادة التمركز",
                        f"الحماية مفعّلة منذ {hours:.0f} ساعة. بيع {inventory} وإغلاق العقد تدريجياً ثم شبكة جديدة حول {mid:.2f}.", True)
        if self.recentering and inventory <= 0:
            try:
                h.set_short(ZERO, mid)
                h.cancel_protect()
            except Exception as e:
                self.last_error = f"HEDGE close: {e}"
                log.error(self.last_error)
                return
            self.hedge_on, self.recentering = False, False
            self.recenters += 1
            self.pending_respace = True
            self.notify("success", "اكتملت إعادة التمركز",
                        f"الكاش متحرر. شبكة جديدة حول {mid:.2f} (ربح الحماية الإجمالي {h.total_pnl(mid):.2f}$).", True)
            return
        try:
            if mid > release or not getattr(self.s, "HEDGE_ENABLED", False):
                h.set_short(ZERO, mid)
                h.cancel_protect()
                self.hedge_on = False
                self.stop_hunt()
                if self.recentering:  # السعر عاد: نلغي إعادة التمركز ونترك ما لم يُبع
                    self.recentering = False
                    for t in self.trades:
                        t.stopping = False
                self.notify("success", "رفع الحماية",
                            f"عاد السعر إلى {mid:.2f}. أُغلق العقد (ربح/خسارة الحماية الإجمالية {h.total_pnl(mid):.2f}$).", True)
            elif ((self.recentering or not getattr(self.s, "HUNT_ENABLED", False)) and inventory > 0
                  and h.qty > (inventory + (ZERO if self.recentering else self.hedge_extra_qty))
                  * (ONE + (D("0.02") if self.recentering else D("0.1")))):
                # تقليص الحماية حين تُباع عملات (مع الإبقاء على الجزء الزائد إلا أثناء إعادة التمركز)
                h.set_short(inventory + (ZERO if self.recentering else self.hedge_extra_qty), mid)
        except Exception as e:
            self.last_error = f"HEDGE adjust: {e}"
            log.error(self.last_error)

    def start_hunt(self, mid, fraction=None):
        """شبكة صيد الهبوط: جزء من العملات يُتداول (بيع في الارتداد، شراء أرخص) — أثناء الحماية أو في تدوير العالق."""
        if fraction is None and not getattr(self.s, "HUNT_ENABLED", False):
            return
        if any(t.kind == "HUNT" for t in self.trades):
            return
        holdings = sorted([t for t in self.trades if t.qty > 0 and t.kind in ("GRID", "BOTTOM") and not t.stopping],
                          key=lambda x: x.buy_price)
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
        if self.rotating and (not on or not self.any_stuck()):
            self.stop_hunt()
            self.rotating = False
            self.notify("success", "انتهى تدوير العالق", "عادت الشبكة لوضعها العادي.", False)
            return
        if not on or self.rotating or self.control != RUNNING or not self.any_stuck():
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
                t.sell_price = ceil_step(t.buy_price * (ONE + self.step_pct("GRID")), self.f.tick)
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
            cands = [t for t in slots if t.status in (BUY_OPEN, BUY_PENDING)]
            if not cands:
                return
            low = min(cands, key=lambda x: x.buy_price)
            if low.buy_price >= new_level:
                return
            if low.status == BUY_OPEN and self._cancel(low) == "FILLED":
                continue
            low.buy_price, low.order_value = new_level, self.order_value(kind)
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

    def manage_bottom(self):
        stuck = self.any_stuck()
        live = self.slots("BOTTOM")
        if stuck and self.control == RUNNING:
            if not live and not self.fee_frozen and int(self.s.BOTTOM_LAYERS) > 0:
                alloc = min(D(self.s.RESERVE_CAPITAL) * D(self.s.BOTTOM_RESERVE_PERCENT) / HUNDRED,
                            D(self.s.RESERVE_CAPITAL) - self.reserve_in_use)
                if alloc > 0:
                    n = int(self.s.BOTTOM_LAYERS)
                    ov, step = alloc / D(n), self.step_pct("BOTTOM")
                    for i in range(1, n + 1):
                        t = self.new_trade("BOTTOM", floor_step(self.bid * (ONE - step) ** i, self.f.tick), ov)
                        self.place_buy(t)
                    self.reserve_in_use += alloc
                    self.notify("info", "فتح شبكة القاع",
                                f"{n} طبقات × {ov:.2f}$ من الاحتياطي بفارق {self.s.BOTTOM_STEP_PERCENT}%", True)
            else:
                self.trail("BOTTOM")
        elif not stuck:
            for b in live:
                if b.status in (BUY_OPEN, BUY_PENDING):
                    if b.status == BUY_OPEN and self._cancel(b) == "FILLED":
                        b.winding = True
                        continue
                    if b in self.trades and b.status == BUY_PENDING:
                        self.trades.remove(b)
                else:
                    b.winding = True
            if self.offset_pool > 0:  # لا عالقة → أرباح الصندوق تصبح أرباحاً محققة
                self.realized += self.offset_pool
                self.compound_pending += self.offset_pool
                log.info("Offset pool %.4f moved to realized profit", self.offset_pool)
                self.offset_pool = ZERO
            if not any(t.kind == "BOTTOM" for t in self.trades):
                self.reserve_in_use = ZERO

    def apply_offset(self):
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
        self.sync_orders()
        self.update_regime()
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
                self.compound()
        self.apply_offset()
        self.place_pending()
        self.manage_sell_grid(mid)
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
            "profit_per_cycle": float(self.order_value() * self.step_pct("GRID")),
            "layers": len(self.slots("GRID")), "reserve_in_use": float(self.reserve_in_use),
            "open_buys": sum(1 for t in self.trades if t.status == BUY_OPEN),
            "open_sells": sum(1 for t in self.trades if t.status == SELL_OPEN),
            "pending": sum(1 for t in self.trades if t.status in (BUY_PENDING, SELL_PENDING)),
            "stuck_count": len(stuck),
            "unrealized": float(unrealized), "equity": float(equity),
            "start_equity": float(self.start_equity or 0),
            "base_balance": float(base), "quote_balance": float(quote),
            "base_ratio": float(base_val / equity * HUNDRED) if equity > 0 else 0.0,
            "regime": {**self.regime, "adaptive": bool(getattr(self.s, "ADAPTIVE_STEP", False)),
                       "step_now": float(self.step_pct("GRID") * 100)},
            "hedge": {"enabled": bool(getattr(self.s, "HEDGE_ENABLED", False)), "on": self.hedge_on,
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
            },
            "sell_grid": self.sg_snapshot(mid) if (self.sg_on() or self._sg_slots()) else {"enabled": False},
            "history": self.history[-200:],
            "started_at": int(self.started_at), "last_error": self.last_error,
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
            f" Fee guard  : maker={s['fee']['maker']}  {'FROZEN' if s['fee']['frozen'] else 'OK'}",
        ]
        for x in s["stuck"][:5]:
            lines.append(f"   STUCK #{x['id']}: buy {x['buy']} → sell {x['sell']} (+{x['dist']:.1f}%) offset {x['offset']:.3f}")
        lines.append("=" * 64)
        print("\n".join(lines), flush=True)
