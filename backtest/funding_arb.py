# -*- coding: utf-8 -*-
"""
funding_arb.py — اختبار مراجحة التمويل (Cash & Carry) على بيانات Binance الحقيقية

الاستراتيجية: شراء العملة فورياً + بيع نفس الكمية في العقد الدائم (USDT-M).
الربح = رسوم التمويل المقبوضة − رسوم التداول. التعرض للسعر ≈ صفر.

النموذج:
  - رأس المال C يُقسم: فوري = C·L/(L+1) ، ضمان العقد = C/(L+1)  (L = الرافعة)
  - التمويل يُضاف/يُخصم من حساب العقد عند كل دفعة (كل 8 ساعات عادة)
  - التصفية تُفحص بأعلى سعر في كل ساعة (أسوأ حالة)
  - إعادة التوازن: إذا انخفض الهامش إلى نصف المستهدف أو تضاعف، يُعاد توزيع رأس المال
  - الرسوم: فوري 0.10% ، عقد 0.05% (Taker) على كل صفقة دخول/خروج/توازن
"""
import argparse, csv, io, json, os, sys, urllib.error, urllib.request, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".cache")
BASE = "https://data.binance.vision/data"


def months(start, end):
    y, m = map(int, start.split("-")); ey, em = map(int, end.split("-"))
    while (y, m) <= (ey, em):
        yield f"{y:04d}-{m:02d}"
        m += 1
        if m > 12: y, m = y + 1, 1


def fetch(path):
    os.makedirs(CACHE, exist_ok=True)
    local = os.path.join(CACHE, path.replace("/", "_"))
    if not os.path.exists(local):
        try:
            with urllib.request.urlopen(f"{BASE}/{path}", timeout=120) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            print(f"  !! missing {path} ({e.code})", flush=True)
            return []
        open(local, "wb").write(data)
    with zipfile.ZipFile(local) as z, z.open(z.namelist()[0]) as fh:
        return [row for row in csv.reader(io.TextIOWrapper(fh)) if row and row[0][:1].isdigit()]


def ts_ms(v):
    t = int(v)
    return t // 1000 if t > 10 ** 14 else t


def load(symbol, start, end):
    spot, fut, fund = {}, {}, []
    for m in months(start, end):
        for r in fetch(f"spot/monthly/klines/{symbol}/1h/{symbol}-1h-{m}.zip"):
            spot[ts_ms(r[0]) // 3600000] = float(r[4])
        for r in fetch(f"futures/um/monthly/klines/{symbol}/1h/{symbol}-1h-{m}.zip"):
            fut[ts_ms(r[0]) // 3600000] = (float(r[2]), float(r[4]))  # high, close
        for r in fetch(f"futures/um/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip"):
            fund.append((ts_ms(r[0]), float(r[-1])))
    return spot, fut, sorted(fund)


def simulate(spot, fut, fund, lev, capital=8000.0, fee_s=0.001, fee_f=0.0005, mmr=0.01):
    hours = sorted(h for h in fut if h in spot)
    fund_by_hour = {}
    for t, rate in fund:
        fund_by_hour[t // 3600000] = fund_by_hour.get(t // 3600000, 0) + rate
    p0 = spot[hours[0]]
    fees = 0.0

    def allocate(equity, price):
        s_val = equity * lev / (lev + 1)
        return s_val / price, equity / (lev + 1)  # qty, margin

    q, margin = allocate(capital, p0)
    entry = fut[hours[0]][1]
    fees += q * p0 * fee_s + q * entry * fee_f
    margin -= q * entry * fee_f
    spot_qty = q
    cash = capital - capital * lev / (lev + 1) - q * p0 * fee_s  # يبقى 0 تقريباً (الضمان منفصل)
    cash = 0.0
    funding_total, neg_events, events = 0.0, 0, 0
    rebalances, liquidations = 0, 0
    peak, max_dd, min_buffer = capital, 0.0, 9e9
    series = []
    for h in hours:
        sp = spot[h]; fhigh, fclose = fut[h]
        # 1) التصفية: أسوأ سعر في الساعة
        eq_worst = margin + (entry - fhigh) * q
        buffer = (eq_worst - mmr * q * fhigh) / (q * fhigh) * 100  # % متبقي قبل التصفية
        min_buffer = min(min_buffer, buffer)
        if eq_worst <= mmr * q * fhigh:
            liquidations += 1
            # خسارة الضمان كاملة، ثم إعادة فتح المركز بما تبقى
            margin = 0.0
            equity = spot_qty * sp
            q, margin = allocate(equity, sp)
            fees += abs(spot_qty - q) * sp * fee_s + q * fclose * fee_f
            margin -= q * fclose * fee_f
            spot_qty, entry = q, fclose
            continue
        # 2) التمويل
        if h in fund_by_hour:
            r = fund_by_hour[h]
            pay = q * fclose * r
            margin += pay
            funding_total += pay
            events += 1
            neg_events += r < 0
        # 3) إعادة التوازن
        f_eq = margin + (entry - fclose) * q
        target = q * fclose / lev
        if f_eq < target * 0.5 or f_eq > target * 2:
            equity = spot_qty * sp + f_eq
            new_q, new_margin = allocate(equity, sp)
            fees_now = abs(spot_qty - new_q) * sp * fee_s + (q + new_q) * fclose * fee_f
            fees += fees_now
            spot_qty, q, margin, entry = new_q, new_q, new_margin - fees_now, fclose
            rebalances += 1
            f_eq = margin
        equity = spot_qty * sp + f_eq
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100)
        if h % 24 == 0:
            series.append([h * 3600, round(equity, 2), round(funding_total, 2)])
    # الخروج
    fees += spot_qty * sp * fee_s + q * fclose * fee_f
    final = spot_qty * sp + margin + (entry - fclose) * q - (spot_qty * sp * fee_s + q * fclose * fee_f)
    days = len(hours) / 24
    ret = (final / capital - 1) * 100
    return {
        "leverage": lev, "days": round(days, 1), "final_equity": round(final, 2),
        "return_pct": round(ret, 2), "apr_pct": round(ret / days * 365, 2) if days else 0,
        "funding_total": round(funding_total, 2), "fees_total": round(fees, 2),
        "funding_events": events, "negative_funding_pct": round(neg_events / events * 100, 1) if events else 0,
        "rebalances": rebalances, "liquidations": liquidations,
        "max_drawdown_pct": round(max_dd, 2), "min_liq_buffer_pct": round(min_buffer, 1),
        "first_price": p0, "last_price": sp, "series": series,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="SOLUSDT,BTCUSDT,ETHUSDT")
    ap.add_argument("--start", default="2025-01")
    ap.add_argument("--end", default="2026-11")
    ap.add_argument("--leverages", default="1,2,3,5")
    a = ap.parse_args()
    out = {"period": f"{a.start} → {a.end}", "results": []}
    for sym in a.symbols.split(","):
        print(f"== {sym}", flush=True)
        spot, fut, fund = load(sym, a.start, a.end)
        if not spot or not fut or not fund:
            print("  no data"); continue
        rates = [r for _, r in fund]
        for lev in map(float, a.leverages.split(",")):
            r = simulate(spot, fut, fund, lev)
            r["symbol"] = sym
            r["avg_funding_8h_pct"] = round(sum(rates) / len(rates) * 100, 4)
            out["results"].append(r)
            print(f"  {lev:g}x: return {r['return_pct']}% (APR {r['apr_pct']}%) | funding {r['funding_total']} "
                  f"| fees {r['fees_total']} | neg {r['negative_funding_pct']}% | rebal {r['rebalances']} "
                  f"| liq {r['liquidations']} | maxDD {r['max_drawdown_pct']}% | min buffer {r['min_liq_buffer_pct']}%", flush=True)
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    json.dump(out, open(os.path.join(HERE, "results", "funding_arb.json"), "w"), ensure_ascii=False)


if __name__ == "__main__":
    main()
