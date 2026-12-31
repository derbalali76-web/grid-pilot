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
from firebase_admin import credentials, firestore, messaging
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ROOT = os.getenv("GP_ROOT", "/opt/gridbot")
CODE_DIR = os.path.join(ROOT, "server")
USERS_DIR = os.path.join(ROOT, "users")
KEY_FILE = os.path.join(ROOT, "manager", "server_rsa.pem")
CRED = os.getenv("FIREBASE_CREDENTIALS", os.path.join(CODE_DIR, "firebase-key.json"))
OWNER_UID = os.getenv("OWNER_UID", "gSK9pjkc0AfnQzzmy8LH6NqwHj43")
MAX_SUBSCRIBERS = int(os.getenv("MAX_SUBSCRIBERS", "10"))
MIN_CAPITAL = float(os.getenv("MIN_CAPITAL", "4000"))
TRADE_SHARE = 0.56          # قاعدتنا: 56% تداول / 44% احتياط
UID_RE = re.compile(r"^[A-Za-z0-9]{10,40}$")
# الاشتراك
FEE_RATE = 0.0               # أُلغيت النسبة من الأرباح (ديسمبر 2026)
FEE_FLAT = 20.0              # أجرة ثابتة 20$ كل 30 يوماً بعد الشهر المجاني
CARRY_UNDER = 1.0            # أقل من 1$ يُرحّل للشهر التالي
PERIOD_DAYS = 30
GRACE_DAYS = 3
PAY_COINS = ("USDT", "FDUSD", "USDC")   # عملات مستقرة تُقبل 1:1
def _owner_keys():
    """مفتاح التحقق من الدفعات: مفتاح قراءة خاص إن وُجد، وإلا مفتاح بوت المدير نفسه (يملك صلاحية القراءة)."""
    k, sec = os.getenv("OWNER_PAY_KEY", ""), os.getenv("OWNER_PAY_SECRET", "")
    if k and sec:
        return k, sec
    env = {}
    try:
        with open(os.path.join(CODE_DIR, ".env")) as fh:
            for line in fh:
                if "=" in line:
                    a, b = line.strip().split("=", 1)
                    env[a] = b
    except OSError:
        pass
    return env.get("BINANCE_API_KEY", ""), env.get("BINANCE_API_SECRET", "")


PAY_KEY, PAY_SECRET = _owner_keys()
OWNER_BINANCE_ID = os.getenv("OWNER_BINANCE_ID", "")
SEEN_FILE = os.path.join(ROOT, "manager", "pay_seen.json")
DAY_MS = 86_400_000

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
    check_binance.last_bal = bal
    return True, "✅ المفتاح سليم — رصيدك: " + ", ".join(f"{a} {v:,.2f}" for a, v in bal.items())


# ---------------------------------------------------------------- systemd
def sh(*args):
    r = subprocess.run(list(args), capture_output=True, text=True)
    if r.returncode:
        log.warning("%s → %s", " ".join(args), (r.stderr or r.stdout).strip()[:200])
    return r.returncode == 0


def unit(uid):
    return f"gridbot@{uid}.service"


def now_ms():
    return int(time.time() * 1000)


def user_client(uid):
    from binance.client import Client
    if uid == "main":
        return Client(*_owner_keys())
    env = {}
    with open(os.path.join(USERS_DIR, uid, ".env")) as fh:
        for line in fh:
            if "=" in line:
                k, v = line.strip().split("=", 1)
                env[k] = v
    return Client(env["BINANCE_API_KEY"], env["BINANCE_API_SECRET"])


def free_bal(c, asset):
    return float(c.get_asset_balance(asset=asset)["free"])


def usdt_to_fdusd(c, amount):
    """يشتري FDUSD بـ USDT بأوامر LIMIT_MAKER (بلا عمولة) على FDUSDUSDT. يعيد الكمية المشتراة."""
    from decimal import Decimal as D, ROUND_DOWN
    sym = "FDUSDUSDT"
    info = c.get_symbol_info(sym)
    flt = {f["filterType"]: f for f in info["filters"]}
    step, tick = D(flt["LOT_SIZE"]["stepSize"]), D(flt["PRICE_FILTER"]["tickSize"])
    got, want = D(0), D(str(amount))
    try:                                   # أوامر تحويل قديمة معلّقة من محاولة سابقة
        for o in c.get_open_orders(symbol=sym):
            c.cancel_order(symbol=sym, orderId=o["orderId"])
    except Exception:
        pass
    for attempt in range(12):
        if attempt >= 3:                   # أمر الانتظار لم يُنفّذ (طابور طويل): نكمل بأمر سوق
            usdt = D(str(free_bal(c, "USDT")))
            ask = D(c.get_orderbook_ticker(symbol=sym)["askPrice"])
            quote = (min((want - got) * ask, usdt * D("0.999")) / tick).to_integral_value(rounding=ROUND_DOWN) * tick
            if quote < D("5"):
                break
            try:
                o = c.create_order(symbol=sym, side="BUY", type="MARKET", quoteOrderQty=str(quote))
                got += D(o["executedQty"])
                log.info("Market convert %s USDT → %s FDUSD", quote, o["executedQty"])
            except Exception as e:
                log.warning("market convert failed: %s", e)
                time.sleep(5)
                continue
            if got >= want * D("0.995") or D(str(free_bal(c, "USDT"))) < D("6"):
                break
            continue
        left = want - got
        bid = D(c.get_orderbook_ticker(symbol=sym)["bidPrice"])
        usdt = D(str(free_bal(c, "USDT")))
        qty = (min(left, usdt / bid * D("0.999")) / step).to_integral_value(rounding=ROUND_DOWN) * step
        if qty * bid < D("5"):
            break
        price = (bid / tick).to_integral_value(rounding=ROUND_DOWN) * tick
        try:
            o = c.create_order(symbol=sym, side="BUY", type="LIMIT_MAKER", quantity=str(qty), price=str(price))
        except Exception as e:
            log.warning("convert order failed: %s", e)
            time.sleep(5)
            continue
        for _ in range(12):           # حتى دقيقة
            time.sleep(5)
            st = c.get_order(symbol=sym, orderId=o["orderId"])
            if st["status"] == "FILLED":
                break
        if st["status"] != "FILLED":
            try:
                c.cancel_order(symbol=sym, orderId=o["orderId"])
            except Exception:
                pass
            st = c.get_order(symbol=sym, orderId=o["orderId"])
        got += D(st["executedQty"])
        if got >= want * D("0.995"):
            break
        if attempt == 2 and got == 0:
            continue
    return float(got)


def pay_history(c):
    fn = getattr(c, "get_pay_trade_history", None)
    r = fn() if fn else c._request_margin_api("get", "pay/transactions", True, data={})
    return (r or {}).get("data") or []


class Manager:
    def __init__(self):
        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(CRED))
        self.db = firestore.client()
        self.priv = load_or_create_key()
        self.lock = threading.Lock()
        self.busy = set()          # مشتركون عندهم عملية جارية (تحويل/تشغيل)
        self.pay_seen = set()
        if os.path.exists(SEEN_FILE):
            with open(SEEN_FILE) as fh:
                self.pay_seen = set(json.load(fh))

    def publish_public(self):
        pub = self.priv.public_key().public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        self.db.collection("public").document("server").set({
            "pubkey": base64.b64encode(pub).decode(), "ip": server_ip(),
            "min_capital": MIN_CAPITAL, "trade_share": TRADE_SHARE, "pay_id": OWNER_BINANCE_ID,
            "fee_rate": FEE_RATE, "fee_flat": FEE_FLAT, "carry_under": CARRY_UNDER, "grace_days": GRACE_DAYS,
            "updated_at": firestore.SERVER_TIMESTAMP})
        log.info("Public key + IP published (%s)", server_ip())

    # ---------------- إشعارات ----------------
    def notify(self, bot_id, title, body, level="info"):
        root = self.db.collection("bots").document(bot_id)
        try:
            root.collection("events").add({"level": level, "title": title, "body": body, "ts": firestore.SERVER_TIMESTAMP})
            tokens = [d.id for d in root.collection("devices").stream()]
            if tokens:
                messaging.send_each_for_multicast(messaging.MulticastMessage(
                    tokens=tokens, notification=messaging.Notification(title=title, body=body),
                    android=messaging.AndroidConfig(priority="high",
                                                    notification=messaging.AndroidNotification(channel_id="alerts"))))
        except Exception as e:
            log.warning("notify %s failed: %s", bot_id, e)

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
                check_binance.last_bal = {}
                ok, msg = check_binance(k, s)
                bal = check_binance.last_bal
                total = bal.get("FDUSD", 0) + bal.get("USDT", 0)
                if ok and float(data.get("capital") or 0) > total + 0.5:
                    ok, msg = False, f"رأس المال ({float(data.get('capital') or 0):,.0f}$) أكبر من رصيدك في بايننس ({total:,.2f}$ من FDUSD و USDT) — عدّل المبلغ"
                if ok:
                    self.save_keys(uid, k, s)
                if bal:
                    upd["bal"] = {"fdusd": bal.get("FDUSD", 0), "usdt": bal.get("USDT", 0), "at": now_ms()}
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
                elif uid not in self.busy:
                    self.busy.add(uid)
                    threading.Thread(target=self.start_bot, args=(uid, cap), daemon=True).start()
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

        # 5) طلب زيادة رأس المال
        req = data.get("add_req") or {}
        if req.get("id") and req.get("id") != data.get("add_done") and active and uid not in self.busy:
            self.busy.add(uid)
            threading.Thread(target=self.add_capital, args=(uid, req), daemon=True).start()
        # 6) إشعار المدير بطلب جديد سليم
        if status == "pending" and upd.get("key_ok") is True:
            self.notify("main", "طلب اشتراك جديد", f"{data.get('name', '')} — رأس المال {float(data.get('capital') or 0):,.0f}$")

        if upd:
            ref.set(upd, merge=True)

    # ---------------- تشغيل بوت مشترك (مع تحويل USDT → FDUSD) ----------------
    def start_bot(self, uid, cap):
        ref = self.db.collection("subscribers").document(uid)
        try:
            # الدفع مقدّماً: لا تشغيل قبل دفع اشتراك الشهر (أو داخل فترة مدفوعة سابقاً)
            d = ref.get().to_dict() or {}
            t0 = now_ms()
            b0, bill0 = dict(d.get("billing") or {}), dict(d.get("bill") or {})
            credit0 = float(b0.get("credit", 0))
            if t0 < float(b0.get("next_at", 0)) and not b0.get("trial"):
                billing = b0                                   # ما زال داخل شهر مدفوع
            elif bill0.get("first") and bill0.get("status") == "paid":
                billing = {"credit": credit0}                  # دفع الشهر الأول
                bill0["first"] = False
            elif credit0 >= FEE_FLAT:
                billing = {"credit": round(credit0 - FEE_FLAT, 2)}   # من رصيده
            else:
                if not (bill0.get("first") and bill0.get("status") == "open"):
                    due = round(FEE_FLAT - credit0, 2)
                    ref.set({"bill": {"id": t0, "first": True, "profit": 0.0, "fee": FEE_FLAT, "credit_in": round(credit0, 2),
                                      "due": due, "paid": 0.0, "deadline": t0 + GRACE_DAYS * DAY_MS, "status": "open"},
                             "billing": {**b0, "credit": 0.0},
                             "run_msg": f"💳 ادفع اشتراك الشهر الأول {due:.2f} USDT عبر Binance Pay، ويبدأ بوتك تلقائياً فور وصول الدفع."}, merge=True)
                    self.notify(uid, "💳 ادفع لتشغيل بوتك", f"الاشتراك {due:.2f} USDT شهرياً، يُدفع مقدّماً.")
                return
            c = user_client(uid)
            fd = free_bal(c, "FDUSD")
            if fd < cap * 0.995:
                need = cap - fd
                ref.set({"run_msg": f"جارٍ تحويل {need:,.2f} USDT إلى FDUSD…"}, merge=True)
                got = usdt_to_fdusd(c, need)
                log.info("Converted %.2f USDT→FDUSD for %s", got, uid)
                fd = free_bal(c, "FDUSD")
            if fd < cap * 0.98:
                ref.set({"run_msg": f"الرصيد غير كافٍ: FDUSD {fd:,.2f} من {cap:,.0f} المطلوبة (مع USDT)"}, merge=True)
                return
            self.prepare(uid, cap)
            if sh("systemctl", "enable", "--now", unit(uid)):
                t = now_ms()
                if "next_at" not in billing:
                    billing = {"start_ms": t, "start_realized": 0.0, "next_at": t + PERIOD_DAYS * DAY_MS,
                               "trial": False, "carry": 0.0, "credit": billing.get("credit", 0.0)}
                upd = {"running": True, "run_msg": "البوت يعمل", "started_at": firestore.SERVER_TIMESTAMP, "billing": billing}
                if bill0.get("id"):
                    upd["bill"] = bill0
                ref.set(upd, merge=True)
                self.notify(uid, "🚀 بوتك يعمل", f"رأس المال {cap:,.0f}$ — اشتراكك ساري حتى {time.strftime('%Y-%m-%d', time.gmtime(billing['next_at'] / 1000))}.", "success")
                log.info("Started bot for %s (capital %.2f)", uid, cap)
        except Exception as e:
            log.exception("start_bot %s: %s", uid, e)
            ref.set({"run_msg": "تعذّر التشغيل: " + str(e)[:120]}, merge=True)
        finally:
            self.busy.discard(uid)

    # ---------------- زيادة رأس المال ----------------
    def add_capital(self, uid, req):
        ref = self.db.collection("owner").document("main") if uid == "main" else self.db.collection("subscribers").document(uid)
        try:
            amount = float(req.get("amount") or 0)
            from_usdt = max(0.0, min(amount, float(req.get("from_usdt") or 0)))
            share = max(0.0, min(1.0, float(req.get("split", TRADE_SHARE * 100)) / 100))
            if amount < 10:
                raise ValueError("مبلغ غير صحيح")
            c = user_client(uid)
            usdt, fd = free_bal(c, "USDT"), free_bal(c, "FDUSD")
            if from_usdt > usdt + 0.01:
                raise ValueError(f"رصيد USDT غير كافٍ ({usdt:,.2f})")
            if amount - from_usdt > fd + 0.01:
                raise ValueError(f"رصيد FDUSD غير كافٍ ({fd:,.2f})")
            if from_usdt >= 5:
                ref.set({"add_msg": f"جارٍ تحويل {from_usdt:,.2f} USDT إلى FDUSD…"}, merge=True)
                got = usdt_to_fdusd(c, from_usdt)
                if got < from_usdt * 0.98:
                    amount -= (from_usdt - got)
            sref = self.db.collection("bots").document(uid).collection("config").document("settings")
            st = sref.get().to_dict() or {}
            a = round(amount * share, 2)
            st["ACTIVE_CAPITAL"] = round(float(st.get("ACTIVE_CAPITAL", 0)) + a, 2)
            st["RESERVE_CAPITAL"] = round(float(st.get("RESERVE_CAPITAL", 0)) + amount - a, 2)
            st["version"] = now_ms()
            sref.set(st)
            ref.set({"add_done": req.get("id"), **({} if uid == "main" else {"capital": firestore.Increment(round(amount, 2))}),
                     "add_msg": f"✅ أُضيف {amount:,.2f}$ — تداول +{a:,.2f} / احتياط +{amount - a:,.2f}"}, merge=True)
            self.notify(uid, "➕ زيادة رأس المال", f"أُضيف {amount:,.2f}$ لبوتك", "success")
        except Exception as e:
            log.exception("add_capital %s: %s", uid, e)
            ref.set({"add_done": req.get("id"), "add_msg": "تعذّرت الزيادة: " + str(e)[:120]}, merge=True)
        finally:
            self.busy.discard(uid)

    # ---------------- الاشتراك الشهري ----------------
    def realized_of(self, uid):
        d = self.db.collection("bots").document(uid).collection("live").document("status").get()
        return float((d.to_dict() or {}).get("realized") or 0) if d.exists else None

    def balances_tick(self):
        """رصيد بايننس الحقيقي (FDUSD/USDT) لكل مشترك يعمل وللمدير: يُعرض في نافذة الزيادة ويمنع إضافة أكثر مما يملك."""
        targets = [("main", self.db.collection("owner").document("main"))]
        for doc in self.db.collection("subscribers").stream():
            d = doc.to_dict() or {}
            if d.get("running") and d.get("status") in ("approved", "paused"):
                targets.append((doc.id, doc.reference))
        for uid, ref in targets:
            try:
                c = user_client(uid)
                ref.set({"bal": {"fdusd": free_bal(c, "FDUSD"), "usdt": free_bal(c, "USDT"), "at": now_ms()}}, merge=True)
            except Exception as e:
                log.warning("balance %s failed: %s", uid, e)

    def on_owner(self, docs, changes, read_time):
        for d in docs:
            data = d.to_dict() or {}
            req = data.get("add_req") or {}
            if req.get("id") and req.get("id") != data.get("add_done") and "main" not in self.busy:
                self.busy.add("main")
                threading.Thread(target=self.add_capital, args=("main", req), daemon=True).start()

    def billing_tick(self):
        t = now_ms()
        for doc in self.db.collection("subscribers").stream():
            uid, d = doc.id, doc.to_dict() or {}
            if d.get("status") not in ("approved", "paused") or not d.get("running") or not d.get("billing"):
                continue
            b, bill, ref = dict(d["billing"]), dict(d.get("bill") or {}), doc.reference
            upd = {}
            # نهاية فترة → فاتورة
            if t >= b.get("next_at", 0):
                real = self.realized_of(uid)
                if real is None:
                    continue
                profit = max(0.0, real - float(b.get("start_realized", 0)))
                if b.get("trial"):
                    b.update({"trial": False})
                    note = "انتهى الشهر المجاني"
                    fee = 0.0
                else:
                    fee = round(FEE_FLAT + profit * FEE_RATE, 2) + float(b.get("carry", 0))
                    note = ""
                b.update({"start_ms": t, "start_realized": real, "next_at": t + PERIOD_DAYS * DAY_MS, "carry": 0.0})
                if fee > 0:
                    credit = float(b.get("credit", 0))
                    if fee < CARRY_UNDER:
                        b["carry"] = round(fee, 4)
                        note = f"↪ {fee:.2f}$ أقل من {CARRY_UNDER:.0f}$ — رُحّلت للشهر التالي"
                    elif credit >= fee:
                        b["credit"] = round(credit - fee, 2)
                        note = f"دُفعت من رصيدك ({fee:.2f}$)"
                    else:
                        due = round(fee - credit, 2)
                        b["credit"] = 0.0
                        bill = {"id": t, "profit": round(profit, 2), "fee": round(fee, 2), "credit_in": round(credit, 2),
                                "due": due, "paid": 0.0, "deadline": t + GRACE_DAYS * DAY_MS, "status": "open"}
                        upd["bill"] = bill
                        self.notify(uid, "🔔 حان وقت التجديد", f"الاشتراك الشهري {due:.2f} USDT. مهلة {GRACE_DAYS} أيام.")
                upd["billing"] = b
                if note:
                    upd["bill_note"] = note
            # انتهت المهلة دون دفع → إيقاف مؤقت (لا شراء جديد، البيع مستمر)
            if bill.get("status") == "open" and t > bill.get("deadline", 0) and d.get("status") == "approved":
                upd.update({"status": "paused", "pause_reason": "unpaid"})
                self.notify(uid, "⛔ انتهت مهلة الدفع", "بوتك لا يفتح صفقات شراء جديدة حتى تجديد الاشتراك. لا يُمسّ أي مال.", "warning")
            if upd:
                ref.set(upd, merge=True)

    def payments_tick(self):
        if not (PAY_KEY and PAY_SECRET):
            return
        from binance.client import Client
        try:
            txs = pay_history(Client(PAY_KEY, PAY_SECRET))
        except Exception as e:
            log.warning("pay history failed: %s", e)
            return
        subs = {str(d.to_dict().get("binance_id", "")).strip(): d for d in self.db.collection("subscribers").stream()}
        changed = False
        for tx in txs:
            tid = str(tx.get("transactionId", ""))
            amt = float(tx.get("amount") or 0)
            if not tid or tid in self.pay_seen or amt <= 0 or tx.get("currency") not in PAY_COINS:
                continue
            payer = str((tx.get("payerInfo") or {}).get("binanceId", "")).strip()
            doc = subs.get(payer)
            self.pay_seen.add(tid)
            changed = True
            if not doc:
                continue
            uid, d = doc.id, doc.to_dict() or {}
            bill = dict(d.get("bill") or {})
            # المبلغ الدقيق فقط (20 بالضبط) وأثناء فاتورة مفتوحة؛ أي تحويل آخر بينكما يُتجاهل تماماً
            if bill.get("status") != "open" or abs(amt - float(bill.get("due", 0))) > 0.005:
                log.info("Ignored transfer %.2f from %s (not an exact subscription payment)", amt, uid)
                continue
            upd = {"payments": firestore.ArrayUnion([{"id": tid, "amount": amt, "at": int(tx.get("transactionTime") or now_ms())}])}
            bill["paid"] = round(amt, 2)
            bill["status"] = "paid"
            if d.get("status") == "paused" and d.get("pause_reason") == "unpaid":
                upd.update({"status": "approved", "pause_reason": firestore.DELETE_FIELD})
            self.notify(uid, "✅ تم تجديد اشتراكك", f"وصلت {amt:.2f} — شكراً لك", "success")
            upd["bill"] = bill
            doc.reference.set(upd, merge=True)
            # الدفعة تُنقص المحجوز في بوته
            self.db.collection("bots").document(uid).collection("commands").add(
                {"type": "hold_used", "payload": {"amount": amt}, "status": "pending",
                 "created_at": firestore.SERVER_TIMESTAMP, "by": "manager"})
            self.notify("main", "💰 دفعة اشتراك", f"{d.get('name', '')}: {amt:.2f} {tx.get('currency')}", "success")
            log.info("Payment %.2f from %s", amt, uid)
        if changed:
            with open(SEEN_FILE, "w") as fh:
                json.dump(sorted(self.pay_seen)[-2000:], fh)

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
        self.db.collection("owner").document("main").on_snapshot(self.on_owner)
        log.info("Manager running (max %d subscribers)", MAX_SUBSCRIBERS)
        if PAY_KEY and not os.path.exists(SEEN_FILE):   # أول تشغيل: لا نحتسب التحويلات القديمة كدفعات
            try:
                from binance.client import Client
                self.pay_seen = {str(t.get("transactionId")) for t in pay_history(Client(PAY_KEY, PAY_SECRET))}
                with open(SEEN_FILE, "w") as fh:
                    json.dump(sorted(self.pay_seen), fh)
            except Exception as e:
                log.warning("pay history init failed: %s", e)
        last_pub = time.time()
        try:
            while True:
                time.sleep(120)
                for fn in (self.payments_tick, self.billing_tick, self.balances_tick):
                    try:
                        with self.lock:
                            fn()
                    except Exception as e:
                        log.exception("%s failed: %s", fn.__name__, e)
                if time.time() - last_pub > 3600:
                    last_pub = time.time()
                    self.publish_public()
        finally:
            watch.unsubscribe()


if __name__ == "__main__":
    Manager().run()
