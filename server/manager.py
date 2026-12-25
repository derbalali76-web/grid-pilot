# -*- coding: utf-8 -*-
"""
manager.py — مدير المشتركين (خدمة gridbot-manager، تعمل كـ root)

لا يتداول بنفسه. عمله:
  1) ينشر المفتاح العام للخادم وعنوان IP في  public/server  ليشفّر التطبيق مفاتيح المشترك قبل إرسالها.
  2) يراقب  subscribers/{uid}:
       - مفاتيح مشفرة جديدة  → يفك التشفير، يتحقق من صلاحياتها في Binance، يحفظها في ملف محمي على الخادم،
                                ثم يحذف النص المشفر من Firebase.
       - status = approved    → ينشئ مجلد المشترك ويقسم رأس المال 56/44 ويشغّل نسخة بوت مستقلة (gridbot@uid).
       - status = paused      → يرسل لبوته أمر "إيقاف مؤقت" (لا شراء جديد، البيع مستمر).
       - status = removed     → يرسل أمر "إيقاف كامل" ثم يوقف الخدمة.
بوت المدير (main) لا يُمسّ: يبقى في خدمته gridbot كما هو.
"""
import base64
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time

import firebase_admin
from firebase_admin import credentials, firestore
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ROOT = os.getenv("GP_ROOT", "/opt/gridbot")
CODE_DIR = os.path.join(ROOT, "server")
USERS_DIR = os.path.join(ROOT, "users")
KEY_FILE = os.path.join(ROOT, "manager", "server_rsa.pem")
CRED = os.getenv("FIREBASE_CREDENTIALS", os.path.join(CODE_DIR, "firebase-key.json"))
OWNER_UID = os.getenv("OWNER_UID", "gSK9pjkc0AfnQzzmy8LH6NqwHj43")
MAX_SUBSCRIBERS = int(os.getenv("MAX_SUBSCRIBERS", "10"))
MIN_CAPITAL = float(os.getenv("MIN_CAPITAL", "500"))
TRADE_SHARE = 0.56          # قاعدتنا: 56% تداول / 44% احتياط
UID_RE = re.compile(r"^[A-Za-z0-9]{10,40}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s manager: %(message)s",
                    handlers=[logging.StreamHandler(sys.stdout)])
logging.getLogger("google").setLevel(logging.WARNING)
log = logging.getLogger("manager")


# ---------------------------------------------------------------- التشفير
def load_or_create_key():
    os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "rb") as fh:
            return serialization.load_pem_private_key(fh.read(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with open(KEY_FILE, "wb") as fh:
        fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()))
    os.chmod(KEY_FILE, 0o600)
    log.info("New server RSA key created")
    return key


def decrypt_keys(priv, b64):
    """التطبيق يشفّر بـ RSA-OAEP/SHA-256 (WebCrypto) نص JSON: {"k": apiKey, "s": secret}"""
    raw = priv.decrypt(base64.b64decode(b64),
                       padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    d = json.loads(raw.decode())
    k, s = str(d.get("k", "")).strip(), str(d.get("s", "")).strip()
    if not (re.fullmatch(r"[A-Za-z0-9]{20,100}", k) and re.fullmatch(r"[A-Za-z0-9]{20,100}", s)):
        raise ValueError("صيغة المفتاح غير صحيحة")
    return k, s


def server_ip():
    ip = os.getenv("SERVER_IP")
    if ip:
        return ip
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
        so.connect(("8.8.8.8", 80))
        return so.getsockname()[0]


# ---------------------------------------------------------------- Binance
def check_binance(key, secret):
    """يعيد (ok, رسالة). المطلوب: تداول Spot مفعّل، السحب معطّل، مقيّد على IP."""
    from binance.client import Client
    try:
        c = Client(key, secret)
        p = c.get_account_api_permissions()
    except Exception as e:
        msg = str(e)
        if "-2015" in msg or "IP" in msg:
            return False, "المفتاح مرفوض: تأكد أنه مقيّد على عنوان IP الخادم وأن الصلاحيات صحيحة"
        if "-2014" in msg or "-1022" in msg:
            return False, "المفتاح أو الـ Secret غير صحيح"
        return False, "تعذّر التحقق من المفتاح: " + msg[:120]
    if p.get("enableWithdrawals"):
        return False, "⛔ صلاحية السحب مفعّلة — عطّلها في بايننس ثم أعد المحاولة"
    if not p.get("enableSpotAndMarginTrading"):
        return False, "فعّل صلاحية Spot Trading في المفتاح"
    if not p.get("ipRestrict"):
        return False, "قيّد المفتاح على عنوان IP الخادم"
    try:
        bal = {b["asset"]: float(b["free"]) for b in c.get_account()["balances"]
               if b["asset"] in ("USDT", "FDUSD")}
    except Exception:
        bal = {}
    return True, "✅ المفتاح سليم — رصيدك: " + ", ".join(f"{a} {v:,.2f}" for a, v in bal.items())


# ---------------------------------------------------------------- systemd
def sh(*args):
    r = subprocess.run(list(args), capture_output=True, text=True)
    if r.returncode:
        log.warning("%s → %s", " ".join(args), (r.stderr or r.stdout).strip()[:200])
    return r.returncode == 0


def unit(uid):
    return f"gridbot@{uid}.service"


class Manager:
    def __init__(self):
        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(CRED))
        self.db = firestore.client()
        self.priv = load_or_create_key()
        self.lock = threading.Lock()
        self.seen = {}

    def publish_public(self):
        pub = self.priv.public_key().public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        self.db.collection("public").document("server").set({
            "pubkey": base64.b64encode(pub).decode(), "ip": server_ip(),
            "min_capital": MIN_CAPITAL, "trade_share": TRADE_SHARE,
            "updated_at": firestore.SERVER_TIMESTAMP})
        log.info("Public key + IP published (%s)", server_ip())

    # ---------------- مجلد المشترك ----------------
    def udir(self, uid):
        return os.path.join(USERS_DIR, uid)

    def save_keys(self, uid, key, secret):
        d = self.udir(uid)
        os.makedirs(d, exist_ok=True)
        env = os.path.join(d, ".env")
        with open(env, "w") as fh:
            fh.write(f"BINANCE_API_KEY={key}\nBINANCE_API_SECRET={secret}\n"
                     f"BOT_ID={uid}\nGP_HOME={d}\nFIREBASE_CREDENTIALS={CRED}\n")
        os.chmod(env, 0o600)
        sh("chown", "-R", "gridbot:gridbot", d)

    def prepare(self, uid, capital):
        d = self.udir(uid)
        s_file = os.path.join(d, "settings_override.json")
        if not os.path.exists(s_file):  # أول تشغيل فقط؛ بعده يملك المشترك إعداداته
            active = round(capital * TRADE_SHARE, 2)
            with open(s_file, "w", encoding="utf-8") as fh:
                json.dump({"ACTIVE_CAPITAL": active, "RESERVE_CAPITAL": round(capital - active, 2)}, fh)
        c_file = os.path.join(d, "control.json")
        if not os.path.exists(c_file):
            with open(c_file, "w") as fh:
                json.dump({"state": "running", "dry_run": False}, fh)
        sh("chown", "-R", "gridbot:gridbot", d)

    def send_cmd(self, uid, typ):
        self.db.collection("bots").document(uid).collection("commands").add(
            {"type": typ, "payload": {}, "status": "pending", "created_at": firestore.SERVER_TIMESTAMP,
             "by": "manager"})

    def running_count(self):
        n = 0
        for d in (os.listdir(USERS_DIR) if os.path.isdir(USERS_DIR) else []):
            if subprocess.run(["systemctl", "is-active", "--quiet", unit(d)]).returncode == 0:
                n += 1
        return n

    # ---------------- معالجة مستند مشترك ----------------
    def handle(self, uid, data):
        ref = self.db.collection("subscribers").document(uid)
        if not UID_RE.match(uid) or uid == OWNER_UID:
            return
        upd = {}
        # 1) مفاتيح جديدة مشفرة
        if data.get("enc_keys"):
            try:
                k, s = decrypt_keys(self.priv, data["enc_keys"])
                ok, msg = check_binance(k, s)
                if ok:
                    self.save_keys(uid, k, s)
            except Exception as e:
                ok, msg = False, f"تعذّر قراءة المفتاح ({type(e).__name__})"
            upd.update({"enc_keys": firestore.DELETE_FIELD, "key_ok": ok, "key_msg": msg,
                        "key_checked_at": firestore.SERVER_TIMESTAMP})
            data = {**data, "key_ok": ok}
            log.info("Keys checked for %s: %s", uid, ok)

        status = data.get("status")
        has_keys = os.path.exists(os.path.join(self.udir(uid), ".env"))
        active = subprocess.run(["systemctl", "is-active", "--quiet", unit(uid)]).returncode == 0

        # 2) موافقة المدير → تشغيل
        if status == "approved" and has_keys and data.get("key_ok"):
            if not active:
                cap = float(data.get("capital") or 0)
                if cap < MIN_CAPITAL:
                    upd["run_msg"] = f"رأس المال أقل من الحد الأدنى ({MIN_CAPITAL:.0f}$)"
                elif self.running_count() >= MAX_SUBSCRIBERS:
                    upd["run_msg"] = "الخادم ممتلئ حالياً"
                else:
                    self.prepare(uid, cap)
                    if sh("systemctl", "enable", "--now", unit(uid)):
                        upd.update({"running": True, "run_msg": "البوت يعمل",
                                    "started_at": firestore.SERVER_TIMESTAMP})
                        log.info("Started bot for %s (capital %.2f)", uid, cap)
            elif data.get("bot_state") == "paused":   # عاد من الإيقاف المؤقت
                self.send_cmd(uid, "start")
                upd["bot_state"] = "running"
        # 3) إيقاف مؤقت (انتهاء الاشتراك أو قرار المدير): لا شراء جديد، البيع مستمر
        elif status == "paused" and active and data.get("bot_state") != "paused":
            self.send_cmd(uid, "pause")
            upd["bot_state"] = "paused"
        # 4) حذف المشترك: إيقاف كامل (إلغاء الأوامر) ثم إيقاف الخدمة
        elif status == "removed" and active:
            self.send_cmd(uid, "stop")
            threading.Timer(45, lambda: sh("systemctl", "disable", "--now", unit(uid))).start()
            upd.update({"running": False, "run_msg": "أُوقف البوت"})
            log.info("Removing bot for %s", uid)

        if upd:
            ref.set(upd, merge=True)

    def on_snapshot(self, docs, changes, read_time):
        for ch in changes:
            if ch.type.name == "REMOVED":
                continue
            uid, data = ch.document.id, ch.document.to_dict() or {}
            with self.lock:
                try:
                    self.handle(uid, data)
                except Exception as e:
                    log.exception("handle %s failed: %s", uid, e)

    def run(self):
        os.makedirs(USERS_DIR, exist_ok=True)
        self.publish_public()
        watch = self.db.collection("subscribers").on_snapshot(self.on_snapshot)
        log.info("Manager running (max %d subscribers)", MAX_SUBSCRIBERS)
        try:
            while True:
                time.sleep(3600)
                self.publish_public()
        finally:
            watch.unsubscribe()


if __name__ == "__main__":
    Manager().run()
