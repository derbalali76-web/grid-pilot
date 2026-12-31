# -*- coding: utf-8 -*-
"""
backtest.py — اختبار البوت على بيانات Binance التاريخية الحقيقية (شموع دقيقة واحدة)

يستخدم نفس محرك البوت (server/engine.py) دون تعديل، مع ساعة محاكاة ودفتر أوامر افتراضي.
كل شمعة دقيقة تُحوَّل إلى مسار سعري: صاعدة O→L→H→C ، هابطة O→H→L→C.
التنفيذ متحفظ: أمر الشراء يُنفَّذ فقط إذا نزل السعر تحته (لا مجرد ملامسته)،
والتذبذبات داخل الدقيقة الواحدة لا تُحتسب، لذلك النتائج أقل من الواقع غالباً لا أعلى.

الاستخدام:
  python backtest/backtest.py --config A --start 2025-01 --end 2026-11
  python backtest/backtest.py --config A --csv data.csv      (ملف محلي)
"""
import argparse
import csv
import io
import json
import logging
import os
import sys
import tempfile
import time as _real_time
import types
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "server"))
import config as C  # noqa: E402
import engine as E  # noqa: E402
import core_hold  # noqa: E402,F401  تجربة نواة عملة Spot (اختبار فقط)
import sell_grid  # noqa: E402,F401  تجربة جانب «بيع ثم شراء» (اختبار فقط)
import belt  # noqa: E402  تجربة الحزام المزدوج (اختبار فقط)
import accum  # noqa: E402  تجربة التجميع الذكي (اختبار فقط)

logging.getLogger("engine").setLevel(logging.ERROR)

DATA_URL = "https://data.binance.vision/data/spot/monthly/klines/{s}/{i}/{s}-{i}-{m}.zip"
CACHE = os.path.join(HERE, ".cache")


# ----------------------------------------------------------------------
# البيانات
# ----------------------------------------------------------------------
def months(start, end):
    y, m = map(int, start.split("-"))
    ey, em = map(int, end.split("-"))
    while (y, m) <= (ey, em):
        yield f"{y:04d}-{m:02d}"
        m += 1
        if m > 12:
            y, m = y + 1, 1


def load_month(symbol, month, interval="1m"):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{symbol}-{interval}-{month}.zip")
    if not os.path.exists(path):
        url = DATA_URL.format(s=symbol, m=month, i=interval)
        print(f"  downloading {url}", flush=True)
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            print(f"  !! {month} not available ({e.code}) — skipped", flush=True)
            return
        with open(path, "wb") as fh:
            fh.write(data)
    with zipfile.ZipFile(path) as z:
        with z.open(z.namelist()[0]) as fh:
            for row in csv.reader(io.TextIOWrapper(fh)):
                if not row or not row[0].isdigit():
                    continue
                yield parse_row(row)


def parse_row(row):
    ts = int(row[0])
    if ts > 10 ** 14:  # منذ 2025 أرشيف Binance بالميكروثانية
        ts //= 1000
    return ts / 1000.0, float(row[1]), float(row[2]), float(row[3]), float(row[4])


def load_csv(path):
    with open(path) as fh:
        for row in csv.reader(fh):
            if row and row[0].isdigit():
                yield parse_row(row)


# ----------------------------------------------------------------------
# بيئة المحاكاة
# ----------------------------------------------------------------------
class SimClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, s):
        pass

    def strftime(self, *a):
        return _real_time.strftime(*a)


# دقة السعر وحجم الكمية لكل عملة (كما في Binance تقريباً)
FILTERS = {"FDUSD": ("0.0001", "1"), "BTC": ("0.01", "0.00001"), "ETH": ("0.01", "0.0001"), "SOL": ("0.01", "0.001"),
           "BNB": ("0.01", "0.001"), "XRP": ("0.0001", "0.1"), "DOGE": ("0.00001", "1"), "LINK": ("0.001", "0.01")}


class FeedClient:
    """يحل محل Binance: يعطي السعر الحالي من البيانات التاريخية."""

    def __init__(self, tick, tick_str="0.01"):
        self.tick = tick
        self.tick_str = tick_str
        self.dec = max(0, len(tick_str.split(".")[1]) if "." in tick_str else 0)
        self.price = 0.0
        self.daily, self.cur_day, self.last_close = [], None, 0.0
        self.lot = "0.001"
        self.hourly, self.cur_hour, self.hbar = [], None, None

    def get_symbol_info(self, symbol):
        return {"baseAsset": "SOL", "quoteAsset": "USD", "orderTypes": ["LIMIT", "LIMIT_MAKER"],
                "filters": [{"filterType": "PRICE_FILTER", "tickSize": self.tick_str},
                            {"filterType": "LOT_SIZE", "stepSize": self.lot, "minQty": self.lot},
                            {"filterType": "NOTIONAL", "minNotional": "5"}]}

    def observe(self, ts, close, high=None, low=None):
        """يسجل الإغلاق اليومي (فلتر الاتجاه) وشموع الساعة (الفارق المتكيف)."""
        hour = int(ts // 3600)
        hi, lo = (high if high is not None else close), (low if low is not None else close)
        if hour != self.cur_hour:
            if self.cur_hour is not None:
                self.hourly.append(self.hbar)
                if len(self.hourly) > 600:
                    del self.hourly[:100]
            self.cur_hour, self.hbar = hour, [hi, lo, close]
        else:
            b = self.hbar
            b[0], b[1], b[2] = max(b[0], hi), min(b[1], lo), close
        day = int(ts // 86400)
        if day != self.cur_day:
            if self.cur_day is not None:
                self.daily.append(self.last_close)
            self.cur_day = day
        self.last_close = close

    def get_klines(self, symbol, interval, limit):
        if interval == "1h":
            bars = self.hourly[-(limit - 1):] + [self.hbar]
            return [[0, 0, f"{h:.4f}", f"{l:.4f}", f"{c:.4f}"] for h, l, c in bars]
        rows = [[0, 0, 0, 0, f"{c:.4f}"] for c in self.daily[-(limit - 1):]]
        return rows + [[0, 0, 0, 0, f"{self.last_close:.4f}"]]  # الأخيرة = يوم غير مكتمل

    def get_orderbook_ticker(self, symbol):
        p = round(self.price, self.dec)
        return {"bidPrice": f"{p:.{self.dec}f}", "askPrice": f"{p + self.tick:.{self.dec}f}"}


def make_settings(overrides):
    s = types.SimpleNamespace(**{k: getattr(C, k) for k in dir(C) if k.isupper()})
    s.HISTORY_POINT_MINUTES = 60
    s.NOTIFY_EACH_CYCLE = False
    s.DRY_RUN_SIMULATED_MAKER_FEE = None
    s.UP_BELT_MODE = "OFF"   # وضع المحاكاة الحي معطل في الاختبار (الحزام يُختبر عبر BT_BELT_*)
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


# ----------------------------------------------------------------------
# التشغيل
# ----------------------------------------------------------------------
def run(cfg_name, cfg, candles, label="", warmup=(), sec=False):
    clock = SimClock()
    E.time = clock  # ساعة المحاكاة داخل المحرك
    S = make_settings(cfg.get("settings", {}))
    base = next((k for k in FILTERS if cfg.get("symbol", "").startswith(k)), "SOL")
    tick_s, lot_s = FILTERS[base]
    feed = FeedClient(float(tick_s), tick_s)
    feed.lot = cfg.get("lot", lot_s)
    for ts, o, h, l, c in warmup:  # بيانات ما قبل البداية لحساب المتوسطات
        feed.observe(ts, c, h, l)
    grid_cap = float(S.ACTIVE_CAPITAL) + float(S.RESERVE_CAPITAL)
    external = float(getattr(S, "BT_CORE_CAPITAL", 0) or 0) + float(getattr(S, "BT_SELLGRID_CAPITAL", 0) or 0)
    engine_sg = float(getattr(S, "SELL_GRID_CAPITAL", 0) or 0) if getattr(S, "SELL_GRID_ENABLED", False) else 0.0
    low = belt.LowBelt(S.BT_BELT_LOW_CAP, getattr(S, "BT_BELT_LOW_N", 5), getattr(S, "BT_BELT_STEP", 0.12)) \
        if float(getattr(S, "BT_BELT_LOW_CAP", 0) or 0) > 0 else None
    up = belt.UpBelt(S.BT_BELT_UP_PCT, getattr(S, "BT_BELT_UP_N", 5), getattr(S, "BT_BELT_STEP", 0.12),
                     getattr(S, "BT_BELT_UP_FAR", 1.0), getattr(S, "BT_BELT_UP_RET", None)) if float(getattr(S, "BT_BELT_UP_PCT", 0) or 0) > 0 else None
    if up and getattr(S, "BT_BELT_UP_ER", None) is not None:
        up.er_up = float(S.BT_BELT_UP_ER)
    acc = accum.Accum(S.BT_ACC_BUDGET, getattr(S, "BT_ACC_MA", 50), getattr(S, "BT_ACC_ENTRY", 15.0),
                      getattr(S, "BT_ACC_STEP", 10.0), getattr(S, "BT_ACC_N", 4), getattr(S, "BT_ACC_EXIT_GAIN", None)) \
        if float(getattr(S, "BT_ACC_BUDGET", 0) or 0) > 0 else None
    if acc:
        acc.closes = list(feed.daily[-acc.ma_days:])   # المتوسط من بيانات ما قبل البداية
    # تقسيم مرن حسب الاتجاه (اختبار): نسبة الشبكة فوق المتوسط اليومي غيرها تحته
    tr_ma = int(getattr(S, "BT_TREND_MA", 0) or 0)
    tr = {"up": None, "days": 0, "switches": 0, "up_days": 0} if tr_ma else None

    def trend_check(px):
        if len(feed.daily) == tr["days"]:
            return
        tr["days"] = len(feed.daily)
        if len(feed.daily) < tr_ma:
            return
        ma = sum(feed.daily[-tr_ma:]) / tr_ma
        band = float(getattr(S, "BT_TREND_BAND", 0.02))
        st = tr["up"]
        if st is None:
            st = px >= ma
        elif st and px < ma * (1 - band):
            st = False
        elif not st and px > ma * (1 + band):
            st = True
        if st:
            tr["up_days"] += 1
        if st != tr["up"]:
            if tr["up"] is not None:
                tr["switches"] += 1
            tr["up"] = st
            share = float(S.BT_TREND_UP_SHARE if st else S.BT_TREND_DN_SHARE)
            tot = float(S.ACTIVE_CAPITAL) + float(S.RESERVE_CAPITAL)
            S.ACTIVE_CAPITAL = round(tot * share, 2)
            S.RESERVE_CAPITAL = round(tot - S.ACTIVE_CAPITAL, 2)
            if started:
                eng.sync_layer_count()
    start_cap = grid_cap + external + engine_sg + (low.start if low else 0) + (acc.start if acc else 0)

    def belts_value(px):
        return (low.value(px) if low else 0.0) + (up.pnl(px) if up else 0.0) + (acc.value(px) if acc else 0.0)
    paper = {"quote": str(grid_cap), "base": "0"}
    tmp = tempfile.mkdtemp()
    ex = E.PaperExchange(S.SYMBOL, paper, feed, None, None)
    eng = E.Engine(S.SYMBOL, True, S, lambda *a, **k: None, exchange=ex, state_dir=tmp)
    eng.paper = paper
    sp, sp_at = None, 0.0
    if getattr(S, "BT_PROFIT_MODE", ""):   # توزيع الأرباح كما في البوت الحي (COLLECT / GAP / AUTO / CUSTOM)
        import subscriber
        sp = subscriber.SubProfit(eng, S, lambda: None, hold=0, path=os.path.join(tmp, "sub.json"))
        sp.mode = str(S.BT_PROFIT_MODE).upper()
    phases, sup2_max, gap_opens = {}, 0, 0

    series = []          # [ts, equity, realized+pool, stuck_count, base_ratio]
    first_price = None
    peak, max_dd, max_stuck = 0.0, 0.0, 0
    stuck_minutes, minutes = 0, 0
    last_sample = 0.0
    started = False
    t0 = _real_time.time()
    n = 0

    for ts, o, h, l, c in candles:
        feed.observe(ts, c, h, l)
        if tr:
            trend_check(c)
        path = (c,) if sec else ((l, h, c) if c >= o else (h, l, c))
        if not started:
            clock.now = ts
            feed.price = o
            first_price = o
            eng.startup()
            eng.control = E.RUNNING
            started = True
        for i, p in enumerate(path):
            clock.now = ts + (1 if sec else 15 * (i + 1))
            feed.price = p
            eng.step()
            if acc:
                acc.tick(ts, p)
            if low:
                low.tick(p)
            if up:
                up.tick(p, eng.trades, eng=eng)
        if sp and ts - sp_at >= 300:
            sp_at = ts
            ph = eng.support_phase()
            phases[ph] = phases.get(ph, 0) + 1
            sp.tick(now=ts)
            sup2_max = max(sup2_max, len(eng.sup2_layers()))
        n += 1
        minutes += 1
        stuck_now = sum(1 for t in eng.trades if t.stuck)
        if stuck_now:
            stuck_minutes += 1
        max_stuck = max(max_stuck, stuck_now)
        if ts - last_sample >= 3600:
            last_sample = ts
            base, quote = ex.balances(eng.f)
            eq = float(quote) + float(base) * c + float(eng.hedge_pnl(E.D(c))) + external + belts_value(c)
            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100 if peak else 0)
            series.append([int(ts), round(eq, 2), round(float(eng.realized + eng.offset_pool), 2),
                           stuck_now, round(float(base) * c / eq * 100, 1) if eq else 0, round(c, 3)])
        if n % 43200 == 0:
            print(f"  [{cfg_name}{label}] {n // 1440} days, equity {series[-1][1]:.0f}, "
                  f"{_real_time.time() - t0:.0f}s", flush=True)

    base, quote = ex.balances(eng.f)
    last_price = c
    hedge_pnl = float(eng.hedge_pnl(E.D(last_price)))
    eq = float(quote) + float(base) * last_price + hedge_pnl + external + belts_value(last_price)
    days = minutes / 1440
    bh = start_cap * last_price / first_price
    return {
        "config": cfg_name, "title": cfg.get("title", cfg_name), "settings": cfg.get("settings", {}),
        "days": round(days, 1), "start_capital": start_cap,
        "first_price": first_price, "last_price": last_price,
        "final_equity": round(eq, 2), "return_pct": round((eq / start_cap - 1) * 100, 2),
        "buy_hold_equity": round(bh, 2), "buy_hold_pct": round((bh / start_cap - 1) * 100, 2),
        "realized": round(float(eng.realized), 2), "offset_pool": round(float(eng.offset_pool), 2),
        "bottom_profit": round(float(eng.bottom_profit_total), 2),
        "cycles": eng.cycles, "grid_cycles": eng.grid_cycles, "bottom_cycles": eng.bottom_cycles,
        "cycles_per_day": round(eng.cycles / days, 1) if days else 0,
        "max_drawdown_pct": round(max_dd, 2), "max_stuck": max_stuck,
        "stuck_time_pct": round(stuck_minutes / minutes * 100, 1) if minutes else 0,
        "final_stuck": sum(1 for t in eng.trades if t.stuck),
        "extra_layers": eng.extra_layers,
        "hedge_pnl": round(hedge_pnl, 2), "hedge_opens": eng.hedge_state.get("opens", 0),
        "hedge_fees": round(float(eng.hedge_state.get("fees", 0)), 2), "recenters": eng.recenters,
        **({"core_pnl": round(float(eng._core.pnl(E.D(last_price))), 2), "core_switches": eng._core.switches} if "_core" in eng.__dict__ else {}),
        **({"sell_cycles": eng._sellg.cycles, "sell_start_coins": round(float(eng._sellg.start_coins), 3),
            "sell_end_coins": round(float(eng._sellg.coins()), 3), "sell_end_cash": round(float(eng._sellg.cash()), 2),
            "sell_coin_equiv": round(float(eng._sellg.coins() + eng._sellg.cash() / E.D(last_price)), 3),
            "sell_pnl": round(float(eng._sellg.value(E.D(last_price)) - eng._sellg.start), 2)} if "_sellg" in eng.__dict__ else {}),
        **({"sg_cycles": eng.sg.get("cycles", 0), "sg_start_coins": round(float(eng.sg.get("start_coins", 0)), 3),
            "sg_coin_equiv": round(eng.sg_snapshot(E.D(last_price))["coin_equiv"], 3),
            "sg_coin_gain": round(float(E.D(eng.sg.get("coin_gain", "0"))), 3), "sg_rebal": eng.sg.get("rebal_count", 0),
            "sg_rebal_spent": round(float(E.D(eng.sg.get("rebal_spent", "0"))), 2)} if eng.sg.get("slots") else {}),
        "hunt_cycles": eng.hunt_cycles,
        **({"trend_switches": tr["switches"], "trend_up_days": tr["up_days"]} if tr else {}),
        **({"low_cycles": low.cycles, "low_profit": round(low.profit, 2), "low_value": round(low.value(last_price), 2),
            "low_open_pos": len(low.pos)} if low else {}),
        **({"up_cycles": up.cycles, "up_pnl": round(up.pnl(last_price), 2), "up_forced": up.forced,
            "up_lent": round(up.lent, 3)} if up else {}),
        **({"acc_trades": acc.trades, "acc_realized": round(acc.realized, 2), "acc_value": round(acc.value(last_price), 2),
            "acc_open_qty": round(acc.qty, 3)} if acc else {}),
        **({"shadow_cycles": eng.ub.cycles, "shadow_pnl": round(eng.ub.pnl(last_price), 2),
            "shadow_forced": eng.ub.forced} if getattr(eng, "ub", None) else {}),
        **({"profit_mode": sp.mode, "ready": round(float(sp.ready), 2),
            "sup2_layers": sum(1 for t in eng.trades if t.sup2), "sup2_max": sup2_max,
            "phase_hours": {k: round(v * 5 / 60) for k, v in phases.items()}} if sp else {}),
        "stop_exits": eng.stop_exits, "stop_loss_total": round(float(eng.stop_loss_total), 2),
        "final_coin_pct": round(float(base) * last_price / eq * 100, 1) if eq else 0,
        "runtime_sec": round(_real_time.time() - t0),
        "series": series,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--configs", default=os.path.join(HERE, "configs.json"))
    ap.add_argument("--symbol", default="SOLUSDT", help="مصدر الأسعار التاريخية")
    ap.add_argument("--start", default="2025-01")
    ap.add_argument("--end", default="2026-11")
    ap.add_argument("--csv", help="ملف شموع محلي بدل التحميل")
    ap.add_argument("--warmup-months", type=int, default=4)
    ap.add_argument("--out", default=os.path.join(HERE, "out"))
    ap.add_argument("--interval", default="1m", help="1m أو 1s (بيانات الثواني: كل التذبذبات الصغيرة)")
    a = ap.parse_args()

    cfgs = json.load(open(a.configs, encoding="utf-8"))
    cfg = dict(cfgs[a.config], symbol=a.symbol)
    warmup = ()
    if a.csv:
        candles = load_csv(a.csv)
    else:
        candles = (row for m in months(a.start, a.end) for row in load_month(a.symbol, m, a.interval))
        y, mo = map(int, a.start.split("-"))
        ws = []
        tma = int(cfg.get("settings", {}).get("BT_TREND_MA", 0) or 0)
        for _ in range(max(a.warmup_months, tma // 30 + 1)):  # أشهر قبل البداية لحساب المتوسط المتحرك
            mo -= 1
            if mo == 0:
                y, mo = y - 1, 12
            ws.insert(0, f"{y:04d}-{mo:02d}")
        warmup = (row for m in ws for row in load_month(a.symbol, m))
    print(f"Running config {a.config}: {cfg.get('title')}", flush=True)
    res = run(a.config, cfg, candles, warmup=warmup, sec=(a.interval == "1s"))
    res.update({"symbol": a.symbol, "period": f"{a.start} → {a.end}" if not a.csv else a.csv})
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, f"result_{a.config}.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False)
    summary = {k: v for k, v in res.items() if k != "series"}
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
