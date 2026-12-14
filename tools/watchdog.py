# -*- coding: utf-8 -*-
"""مراقب خارجي: يعمل على GitHub كل 10 دقائق ويتحقق أن البوت يرسل تحديثاته إلى Firebase.
إذا توقف البوت أكثر من STALE_MIN دقيقة يرسل تنبيهاً (سجل التطبيق + إشعار الهاتف + Telegram إن وُجد)،
ويذكر إن كانت الحماية بالعقود مفتوحة. وعند عودة البوت يرسل تنبيه العودة.
لا يتصل بالخادم ولا بـ Binance — يقرأ من Firebase فقط."""
import json, os, sys, time, urllib.parse, urllib.request
import firebase_admin
from firebase_admin import credentials, firestore, messaging

STALE_MIN = int(os.getenv("STALE_MIN", "10"))
BOT_ID = os.getenv("BOT_ID", "main")
firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_KEY_JSON"])))
db = firestore.client()
root = db.collection("bots").document(BOT_ID)
status = root.collection("live").document("status").get()
wd_ref = root.collection("config").document("watchdog")
wd_doc = wd_ref.get()
wd = (wd_doc.to_dict() or {}) if wd_doc.exists else {}

if not status.exists:
    print("no status yet")
    sys.exit(0)
st = status.to_dict()
age_min = (time.time() * 1000 - st.get("server_time_ms", 0)) / 60000
hedge = st.get("hedge") or {}
print(f"last update {age_min:.1f} min ago | control={st.get('control')} | hedge_on={hedge.get('on')}")


def alert(level, title, body):
    root.collection("events").add({"level": level, "title": title, "body": body, "ts": firestore.SERVER_TIMESTAMP})
    tokens = [d.id for d in root.collection("devices").stream()]
    if tokens:
        try:
            messaging.send_each_for_multicast(messaging.MulticastMessage(
                tokens=tokens, notification=messaging.Notification(title=title, body=body),
                android=messaging.AndroidConfig(priority="high")))
        except Exception as e:
            print("push failed:", e)
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        data = urllib.parse.urlencode({"chat_id": chat, "text": f"{title}\n{body}"}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=10)
        except Exception as e:
            print("telegram failed:", e)
    print("ALERT:", title, "|", body)


down = age_min > STALE_MIN
if down and not wd.get("alerted"):
    extra = (" ⚠️ الحماية بالعقود مفتوحة: أمر الأمان على Binance سيغلقها عند سعر الرفع، لكن أعد تشغيل البوت سريعاً."
             if hedge.get("on") else "")
    alert("danger", "البوت متوقف!",
          f"آخر تحديث قبل {age_min:.0f} دقيقة. تحقق من الخادم في Vultr أو شغّل Deploy bot to server من Actions.{extra}")
    wd_ref.set({"alerted": True, "since": firestore.SERVER_TIMESTAMP})
elif not down and wd.get("alerted"):
    alert("success", "عاد البوت للعمل", "البوت يرسل تحديثاته من جديد.")
    wd_ref.set({"alerted": False})
