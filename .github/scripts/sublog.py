import subprocess, os, sys
sys.path.insert(0, "/opt/gridbot/server"); os.chdir("/opt/gridbot/server")
for uid in os.listdir("/opt/gridbot/users"):
    out = subprocess.run(["journalctl", "-u", f"gridbot@{uid}", "--since", "-40 min", "--no-pager"], capture_output=True, text=True).stdout
    lines = [l for l in out.splitlines() if "api_key" not in l.lower() and "secret" not in l.lower()]
    skip = ("=====", "SOLFDUSD |", "Price  ", "Realized", "Order value", "Offset", "Orders", "Equity", "Caution", "Fee guard")
    lines = [l for l in lines if not any(k in l for k in skip)]
    for l in lines[-40:]:
        print("SL", l[-240:])
import firebase_admin
from firebase_admin import credentials, firestore
firebase_admin.initialize_app(credentials.Certificate("/opt/gridbot/server/firebase-key.json"))
db = firestore.client()
for uid in os.listdir("/opt/gridbot/users"):
    d = db.collection("bots").document(uid).collection("live").document("status").get().to_dict() or {}
    print("ST", {k: d.get(k) for k in ("control", "price", "trades_open", "cycles", "mode", "state", "updated_at")})
    print("STKEYS", sorted(d.keys())[:60])
