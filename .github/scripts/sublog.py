import subprocess, os, sys
sys.path.insert(0, "/opt/gridbot/server"); os.chdir("/opt/gridbot/server")
for uid in os.listdir("/opt/gridbot/users"):
    out = subprocess.run(["journalctl", "-u", f"gridbot@{uid}", "--since", "-40 min", "--no-pager"], capture_output=True, text=True).stdout
    lines = [l for l in out.splitlines() if "api_key" not in l.lower() and "secret" not in l.lower()]
    skip = ("=====", "SOLFDUSD |", "Price  ", "Realized", "Order value", "Offset", "Orders", "Equity", "Caution", "Fee guard")
    lines = [l for l in lines if not any(k in l for k in skip)]
    for l in lines[-5:]:
        print("SL", l[-240:])
import firebase_admin
from firebase_admin import credentials, firestore
firebase_admin.initialize_app(credentials.Certificate("/opt/gridbot/server/firebase-key.json"))
db = firestore.client()
for uid in os.listdir("/opt/gridbot/users"):
    d = db.collection("bots").document(uid).collection("live").document("status").get().to_dict() or {}
    print("ST", {k: d.get(k) for k in ("control", "price", "trades_open", "cycles", "mode", "state", "updated_at")})
    for k in ("layers", "extra_layers", "open_buys", "open_sells", "quote_balance", "base_balance", "fund", "guards", "last_error", "regime", "stable", "hedge", "pending", "order_value", "sub", "compound_pending", "capital_bonus"):
        print("F", k, str(d.get(k))[:300])
    st = d.get("settings") or {}
    print("SET", {k: st.get(k) for k in ("ACTIVE_CAPITAL", "RESERVE_CAPITAL", "LAYERS_MIN", "LAYERS_MAX", "TOP_SHIFT", "STEP_MIN_PERCENT", "SYMBOL")})
