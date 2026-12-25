# -*- coding: utf-8 -*-
"""
cloud.py — جسر Firebase بين البوت وتطبيق الهاتف

هيكل Firestore:
  bots/{BOT_ID}/live/status        ← البوت يكتب لوحة المتابعة كل STATUS_PUSH_INTERVAL_SEC
  bots/{BOT_ID}/config/settings    ← التطبيق يكتب الإعدادات، البوت يستمع ويطبّق
  bots/{BOT_ID}/commands/{id}      ← التطبيق يرسل أوامر (start/pause/stop/...)، البوت ينفذ ويرد
  bots/{BOT_ID}/events/{id}        ← سجل التنبيهات
  bots/{BOT_ID}/devices/{token}    ← رموز إشعارات FCM للهواتف
"""
import logging
import queue
import time
from datetime import datetime, timezone

log = logging.getLogger("cloud")

try:
    import firebase_admin
    from firebase_admin import credentials, firestore, messaging
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
    except ImportError:
        FieldFilter = None
except ImportError:
    firebase_admin = None

COMMAND_MAX_AGE_SEC = 120  # تُتجاهل الأوامر القديمة (مثلاً أُرسلت والخادم متوقف)


class Cloud:
    def __init__(self, cred_path, bot_id, inbox: queue.Queue):
        if firebase_admin is None:
            raise RuntimeError("ثبّت المكتبة: pip install firebase-admin")
        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(cred_path))
        self.db = firestore.client()
        self.root = self.db.collection("bots").document(bot_id)
        self.inbox = inbox
        self._tokens, self._tokens_at = [], 0.0
        self._watches = []

    # ---------------- الاستماع ----------------
    def start(self):
        settings_ref = self.root.collection("config").document("settings")
        self._watches.append(settings_ref.on_snapshot(self._on_settings))
        q = self.root.collection("commands")
        q = q.where(filter=FieldFilter("status", "==", "pending")) if FieldFilter else q.where("status", "==", "pending")
        self._watches.append(q.on_snapshot(self._on_commands))
        log.info("Cloud listeners started")

    def stop(self):
        for w in self._watches:
            try:
                w.unsubscribe()
            except Exception:
                pass

    def _on_settings(self, docs, changes, read_time):
        for d in docs:
            if d.exists:
                self.inbox.put(("settings", d.to_dict() or {}))

    def _on_commands(self, docs, changes, read_time):
        for ch in changes:
            if ch.type.name != "ADDED":
                continue
            data = ch.document.to_dict() or {}
            created = data.get("created_at")
            age = (datetime.now(timezone.utc) - created).total_seconds() if isinstance(created, datetime) else 0
            if age > COMMAND_MAX_AGE_SEC:
                self.ack_command(ch.document.id, "expired", "انتهت صلاحية الأمر (أُرسل والبوت غير متصل)")
                continue
            self.inbox.put(("command", ch.document.id, data))

    # ---------------- الكتابة ----------------
    def push_status(self, status: dict):
        status = dict(status)
        status["updated_at"] = firestore.SERVER_TIMESTAMP
        status["server_time_ms"] = int(time.time() * 1000)
        self.root.collection("live").document("status").set(status)

    def publish_settings(self, values: dict, ack: dict):
        self.root.collection("config").document("applied").set(
            {"values": values, "ack": ack, "updated_at": firestore.SERVER_TIMESTAMP})

    def set_settings_doc(self, values: dict):
        self.root.collection("config").document("settings").set({**values, "version": int(time.time() * 1000)})

    def ensure_settings_doc(self, values: dict):
        ref = self.root.collection("config").document("settings")
        if not ref.get().exists:
            ref.set({**values, "version": 0})

    def ack_command(self, cmd_id, status, message=""):
        try:
            self.root.collection("commands").document(cmd_id).update(
                {"status": status, "message": message, "done_at": firestore.SERVER_TIMESTAMP})
        except Exception as e:
            log.warning("ack failed: %s", e)

    def backup_state(self, key, state_json):
        self.root.collection("backup").document(key).set({"json": state_json, "at": int(time.time() * 1000)})

    def load_backup(self, key):
        doc = self.root.collection("backup").document(key).get()
        return doc.to_dict().get("json") if doc.exists else None

    def add_event(self, level, title, body):
        self.root.collection("events").add(
            {"level": level, "title": title, "body": body, "ts": firestore.SERVER_TIMESTAMP})

    # ---------------- الإشعارات (FCM) ----------------
    def _device_tokens(self):
        if time.time() - self._tokens_at > 300:
            self._tokens = [d.id for d in self.root.collection("devices").stream()]
            self._tokens_at = time.time()
        return self._tokens

    def send_push(self, title, body, level="info"):
        tokens = self._device_tokens()
        if not tokens:
            return
        msg = messaging.MulticastMessage(
            tokens=tokens,
            notification=messaging.Notification(title=title, body=body),
            data={"level": level},
            android=messaging.AndroidConfig(priority="high",
                                            notification=messaging.AndroidNotification(channel_id="alerts")),
            webpush=messaging.WebpushConfig(headers={"Urgency": "high"}),
        )
        resp = messaging.send_each_for_multicast(msg)
        for tok, r in zip(tokens, resp.responses):  # حذف الرموز المنتهية
            if not r.success and r.exception and "registration" in str(r.exception).lower():
                self.root.collection("devices").document(tok).delete()
                self._tokens_at = 0
