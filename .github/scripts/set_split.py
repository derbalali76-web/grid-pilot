import os, time, json
import firebase_admin
from firebase_admin import credentials, firestore
SHARE = float(os.environ.get("SHARE", "0.75"))
firebase_admin.initialize_app(credentials.Certificate("/opt/gridbot/server/firebase-key.json"))
ref = firestore.client().collection("bots").document("main").collection("config").document("settings")
d = ref.get().to_dict() or {}
so = json.load(open("/opt/gridbot/server/settings_override.json"))
a, r = float(so["ACTIVE_CAPITAL"]), float(so["RESERVE_CAPITAL"])
tot = a + r
na = round(tot * SHARE, 2); nr = round(tot - na, 2)
print("BEFORE", a, r, "doc", d.get("ACTIVE_CAPITAL"), d.get("RESERVE_CAPITAL"))
ref.set({"ACTIVE_CAPITAL": na, "RESERVE_CAPITAL": nr, "version": int(time.time() * 1000)}, merge=True)
print("AFTER", na, nr)
