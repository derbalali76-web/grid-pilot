"""مطابقة للقراءة فقط: يقارن دفتر البوت بما في Binance. لا يضع ولا يلغي أي أمر."""
import json, os, time
from decimal import Decimal as D
from binance.client import Client

env = {}
for line in open("/opt/gridbot/server/.env"):
    if "=" in line and not line.startswith("#"):
        k, v = line.strip().split("=", 1)
        env[k] = v.strip().strip('"').strip("'")
c = Client(env.get("BINANCE_API_KEY"), env.get("BINANCE_API_SECRET"))
SYM = "SOLFDUSD"
st = json.load(open("/opt/gridbot/server/state_SOLFDUSD_live.json"))
trades = st["trades"]

def bal(a):
    b = c.get_asset_balance(asset=a) or {}
    return D(b.get("free", "0")), D(b.get("locked", "0"))
for a in ("SOL", "FDUSD"):
    f, l = bal(a)
    print(f"BAL {a}: free {f} locked {l} total {f + l}")

held = sum(D(str(t.get("qty", 0))) for t in trades)
print(f"BOT trades {len(trades)} held_qty {held} fund {st.get('fund')} realized {st.get('realized')}")
for t in sorted(trades, key=lambda x: float(x.get("buy_price", 0))):
    print("  T", t.get("id"), t.get("kind"), t.get("status"), "qty", t.get("qty"), "buy", t.get("buy_price"),
          "sell", t.get("sell_price"), "oid", t.get("order_id"), "funded" if t.get("funded") else "", "frag" if t.get("fragment") else "")

allo = c.get_open_orders()
print(f"ALL OPEN ORDERS (all pairs): {len(allo)}")
from collections import defaultdict
g = defaultdict(lambda: [0, D(0), D(0)])
for o in allo:
    k = (o["symbol"], o["side"]); g[k][0] += 1; g[k][1] += D(o["origQty"]); g[k][2] += D(o["executedQty"])
for k, (n, q, e) in sorted(g.items()):
    print(f"  {k[0]} {k[1]} n={n} orig={q} executed={e} remaining={q - e}")
for o in allo:
    if D(o["executedQty"]) > 0 or o["symbol"] != SYM:
        print("  OPEN", o["symbol"], o["side"], o["price"], o["origQty"], "exec", o["executedQty"], o["clientOrderId"][:14])
oo = c.get_open_orders(symbol=SYM)
print(f"OPEN ORDERS {len(oo)}: buys {sum(o['side']=='BUY' for o in oo)} sells {sum(o['side']=='SELL' for o in oo)}")
open_ids = {int(o["orderId"]) for o in oo}
bot_ids = {int(t["order_id"]) for t in trades if t.get("order_id")}
for o in oo:
    if int(o["orderId"]) not in bot_ids:
        print("  ORPHAN-OPEN", o["side"], o["price"], o["origQty"], o["clientOrderId"])
for t in trades:
    oid = t.get("order_id")
    if oid and int(oid) not in open_ids:
        o = c.get_order(symbol=SYM, orderId=int(oid))
        print("  BOT-ORDER-NOT-OPEN", t.get("id"), o["side"], o["status"], o["executedQty"], o["price"], o["clientOrderId"])
    if not oid and float(t.get("qty", 0)) > 0:
        print("  HELD-WITHOUT-ORDER", t.get("id"), t.get("qty"))

start = int((time.time() - 26 * 3600) * 1000)
orders = c.get_all_orders(symbol=SYM, startTime=start, limit=1000)
fill = [o for o in orders if D(o["executedQty"]) > 0]
print(f"ORDERS last 26h with fills: {len(fill)}")
agg = {}
for o in fill:
    tag = o["clientOrderId"][:4] if o["clientOrderId"].startswith("SG") else "MANUAL/OTHER"
    k = (tag, o["side"])
    q, v = agg.get(k, (D(0), D(0)))
    agg[k] = (q + D(o["executedQty"]), v + D(o["cummulativeQuoteQty"]))
for k, (q, v) in sorted(agg.items()):
    print(f"  {k[0]:>13} {k[1]:4} qty {q} quote {v}")
print("  NET SOL from fills:", sum((D(o["executedQty"]) if o["side"] == "BUY" else -D(o["executedQty"])) for o in fill))
for o in fill:
    tag = o["clientOrderId"]
    if not tag.startswith("SG") or tag[2:4] in ("BB", "BS"):
        print("  FILL", time.strftime("%H:%M:%S", time.gmtime(o["updateTime"] / 1000)), o["side"], o["executedQty"], o["price"], o["status"], tag)

for sym in ("SOLUSDT", "SOLUSDC", "SOLBTC", "SOLBNB", "SOLEUR"):
    try:
        tr = c.get_my_trades(symbol=sym, startTime=int((time.time() - 48 * 3600) * 1000), limit=1000)
    except Exception as e:
        continue
    if tr:
        b = sum(D(t["qty"]) for t in tr if t["isBuyer"]); s_ = sum(D(t["qty"]) for t in tr if not t["isBuyer"])
        fee = [(t["commission"], t["commissionAsset"]) for t in tr]
        print(f"MYTRADES {sym} 48h: buys {b} sells {s_} n={len(tr)}")
        for t in tr:
            print("   ", time.strftime("%m-%d %H:%M", time.gmtime(t["time"] / 1000)), "BUY" if t["isBuyer"] else "SELL", t["qty"], t["price"], "fee", t["commission"], t["commissionAsset"])
