import os, sys, json, time
sys.path.insert(0, "/opt/gridbot/server")
os.chdir("/opt/gridbot/server")
import manager as M
from binance.client import Client
print("PAYKEY", bool(M.PAY_KEY), "own_pay_key", bool(os.getenv("OWNER_PAY_KEY")))
import firebase_admin
from firebase_admin import credentials, firestore
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate("/opt/gridbot/server/firebase-key.json"))
db = firestore.client()
subs = {}
for d in db.collection("subscribers").stream():
    x = d.to_dict() or {}
    bid = str(x.get("binance_id", "")).strip()
    subs[bid] = d.id
    print("SUB", d.id[:6], "status", x.get("status"), "running", x.get("running"), "bid_tail", bid[-3:], "bid_len", len(bid),
          "bill", {k: x.get("bill", {}).get(k) for k in ("status", "due", "paid", "first")}, "run_msg", x.get("run_msg"))
seen = set(json.load(open(M.SEEN_FILE))) if os.path.exists(M.SEEN_FILE) else set()
try:
    txs = M.pay_history(Client(M.PAY_KEY, M.PAY_SECRET))
    print("TXS", len(txs))
    for t in txs[:15]:
        p = str((t.get("payerInfo") or {}).get("binanceId", "")).strip()
        print("TX", time.strftime("%m-%d %H:%M", time.gmtime(int(t.get("transactionTime", 0)) / 1000)), t.get("amount"), t.get("currency"),
              "orderType", t.get("orderType"), "payer_tail", p[-3:], "payer_len", len(p), "match", p in subs, "seen", str(t.get("transactionId")) in seen)
except Exception as e:
    print("PAYERR", repr(e)[:300])
