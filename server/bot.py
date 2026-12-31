# -*- coding: utf-8 -*-
"""
bot.py — نقطة التشغيل: يدير المحرك، ويستقبل الأوامر والإعدادات من الهاتف عبر Firebase،
ويرسل لوحة المتابعة والتنبيهات والإشعارات.

التشغيل:  python bot.py
"""
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request

import config as C
import engine as E

try:  # طرفية Windows: طباعة العربية دون أخطاء
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# نسخ المشتركين: نفس الكود، ومجلد عمل خاص بكل مشترك (الحالة، الإعدادات، السجل)
os.chdir(os.getenv("GP_HOME") or BASE_DIR)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(C.LOG_FILE, encoding="utf-8")],
)
logging.getLogger("google").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("bot")

CONTROL_FILE = "control.json"
SETTINGS_FILE = "settings_override.json"

# ----------------------------------------------------------------------
# الإعدادات القابلة للتعديل من الهاتف: (النوع، الحد الأدنى، الحد الأقصى)
# ----------------------------------------------------------------------
EDITABLE = {
    "SYMBOL": (str, None, None),
    "ACTIVE_CAPITAL": (float, 10, 10_000_000),
    "RESERVE_CAPITAL": (float, 0, 10_000_000),
    "GRID_LAYERS": (int, 1, 300),
    "GRID_STEP_PERCENT": (float, 0.01, 20),
    "BOTTOM_STEP_PERCENT": (float, 0.01, 20),
    "STUCK_DISTANCE_PERCENT": (float, 0.5, 95),
    "COMPOUND_MODE": (str, None, None),
    "BOTTOM_LAYERS": (int, 0, 50),
    "BOTTOM_RESERVE_PERCENT": (float, 0, 100),
    "STUCK_EXIT_PROFIT_PERCENT": (float, 0, 20),
    "OFFSET_MIN_APPLY": (float, 0, 1_000_000),
    "COMPOUND_SIZE_MIN": (float, 0, 1_000_000),
    "CANCEL_BUYS_ON_FEE_CHANGE": (bool, None, None),
    "NOTIFY_EACH_CYCLE": (bool, None, None),
    "CYCLE_SUMMARY_MINUTES": (int, 0, 1440),
    "TREND_FILTER": (bool, None, None),
    "TREND_MA_DAYS": (int, 5, 200),
    "TREND_BAND_PERCENT": (float, 0, 10),
    "CRASH_GUARD": (bool, None, None),
    "CRASH_DROP_PERCENT": (float, 0.5, 30),
    "CRASH_WINDOW_MIN": (int, 1, 240),
    "CRASH_PAUSE_MIN": (int, 5, 1440),
    "STUCK_STOP_LOSS_PERCENT": (float, 0, 90),
    "ADAPTIVE_STEP": (bool, None, None),
    "ATR_MULT": (float, 0.05, 5),
    "STEP_MIN_PERCENT": (float, 0.05, 5),
    "STEP_MAX_PERCENT": (float, 0.1, 20),
    "ER_TREND_THRESHOLD": (float, 0.05, 1),
    "GRID_TIER_GROWTH": (float, 1, 1.5),
    "RESPACE_ON_REGIME": (bool, None, None),
    "RESPACE_CHANGE_RATIO": (float, 0.1, 5),
    "RECENTER_ENABLED": (bool, None, None),
    "RECENTER_AFTER_HOURS": (int, 1, 720),
    "POOL_POLICY": (str, None, None),
    "STEP_MODE": (str, None, None),
    "RANGE_BOOST_ENABLED": (bool, None, None),
    "RANGE_BOOST_MAX": (float, 1, 20),
    "RANGE_BOOST_LAYERS": (int, 1, 30),
    "RANGE_BOOST_RESERVE_PERCENT": (float, 0, 100),
    "RANGE_ER_THRESHOLD": (float, 0.05, 0.9),
    "RANGE_BOOST_CRASH_PERCENT": (float, 0.2, 10),
    "ROTATE_ENABLED": (bool, None, None),
    "ROTATE_FRACTION": (float, 5, 80),
    "ROTATE_STEP_PERCENT": (float, 0.2, 5),
    "SELL_GRID_ENABLED": (bool, None, None),
    "SELL_GRID_CAPITAL": (float, 0, 10_000_000),
    "SELL_GRID_LAYERS": (int, 0, 300),
    "SELL_GRID_STEP_PERCENT": (float, 0, 20),
    "REBALANCE_ENABLED": (bool, None, None),
    "REBALANCE_DRIFT_PERCENT": (float, 2, 80),
}


# ما يغيّره المستخدم من الهاتف فقط؛ كل ما عداه تلقائي ويُؤخذ من config.py
USER_KEYS = {"SYMBOL", "ACTIVE_CAPITAL", "RESERVE_CAPITAL", "GRID_LAYERS", "COMPOUND_MODE", "POOL_POLICY",
             "CYCLE_SUMMARY_MINUTES", "NOTIFY_EACH_CYCLE"}


class Settings:
    """القيم من config.py، ثم settings_override.json، ثم ما يرسله الهاتف."""

    def __init__(self):
        self.values = {k: getattr(C, k) for k in EDITABLE}
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, encoding="utf-8") as fh:
                saved = json.load(fh)
            clean, _ = self.validate(saved)
            self.values.update(clean)

    def __getattr__(self, name):
        vals = self.__dict__.get("values", {})
        if name in vals:
            return vals[name]
        return getattr(C, name)

    def validate(self, incoming):
        clean, errors = {}, {}
        for k, (typ, lo, hi) in EDITABLE.items():
            if k not in USER_KEYS or k not in incoming or incoming[k] is None:
                continue
            v = incoming[k]
            try:
                if typ is bool:
                    v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes")
                elif typ is str:
                    v = str(v).strip().upper()
                else:
                    v = typ(v)
                    if (lo is not None and v < lo) or (hi is not None and v > hi):
                        raise ValueError(f"خارج النطاق ({lo} – {hi})")
                if k == "SYMBOL" and not re.fullmatch(r"[A-Z0-9]{5,20}", v):
                    raise ValueError("اسم زوج غير صالح")
                if k == "POOL_POLICY" and v not in ("STUCK", "PROFIT", "LAYERS", "MANUAL"):
                    raise ValueError("القيم المسموحة: STUCK / PROFIT / LAYERS / MANUAL")
                if k == "COMPOUND_MODE" and v not in ("OFF", "LAYERS", "SIZE"):
                    raise ValueError("القيم المسموحة: OFF / LAYERS / SIZE")
                clean[k] = v
            except (TypeError, ValueError) as e:
                errors[k] = str(e)
        return clean, errors

    def save(self):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(self.values, fh, indent=1, ensure_ascii=False)


# ----------------------------------------------------------------------
# المشرف: يربط المحرك بالسحابة
# ----------------------------------------------------------------------
class Supervisor:
    def __init__(self):
        self.running = True
        self.inbox = queue.Queue()
        self.outbox = queue.Queue()
        self.settings = Settings()
        self.ctl = {"state": E.RUNNING if C.AUTO_START else E.STOPPED, "dry_run": C.DRY_RUN}
        if os.path.exists(CONTROL_FILE):
            with open(CONTROL_FILE, encoding="utf-8") as fh:
                self.ctl.update(json.load(fh))
        self.ctl["state"] = str(self.ctl.get("state", E.STOPPED)).upper()   # "running" → "RUNNING"
        self.settings_ack = {"version": None, "errors": {}, "at": 0}
        self.cloud = None
        self.restored, self.last_backup = False, 0.0
        self._init_cloud()
        threading.Thread(target=self._cloud_worker, daemon=True).start()
        self.engine = self._make_engine()
        self.sub, self.sub_at = None, 0.0
        import subscriber        # توزيع الأرباح حسب اختيار صاحب البوت؛ حجز 10% للمشتركين فقط
        self.sub = subscriber.SubProfit(self.engine, self.settings, self._save_sub_settings,
                                        hold=0 if C.BOT_ID == "main" else subscriber.HOLD)
        self.last_status = self.last_dash = 0.0
        self.summary_at, self.summary_cycles, self.summary_profit = time.time(), 0, 0.0

    # ---------------- السحابة ----------------
    def _init_cloud(self):
        if not os.path.exists(C.FIREBASE_CREDENTIALS):
            log.warning("Firebase key '%s' not found — running WITHOUT phone app", C.FIREBASE_CREDENTIALS)
            return
        try:
            import cloud
            self.cloud = cloud.Cloud(C.FIREBASE_CREDENTIALS, C.BOT_ID, self.inbox)
            self.cloud.ensure_settings_doc(self.settings.values)
            self.cloud.start()
        except Exception as e:
            log.error("Firebase init failed: %s — running without phone app", e)
            self.cloud = None

    def _cloud_worker(self):
        """كل عمليات الكتابة للسحابة في خيط منفصل حتى لا يتعطل التداول إذا انقطع الإنترنت."""
        while True:
            fn, args = self.outbox.get()
            for attempt in range(3):
                try:
                    fn(*args)
                    break
                except Exception as e:
                    log.warning("Cloud op %s failed (%s), retry %d", getattr(fn, "__name__", fn), e, attempt + 1)
                    time.sleep(2 * (attempt + 1))

    def cloud_call(self, fn_name, *args):
        if self.cloud:
            # تجنب تراكم تحديثات اللوحة عند انقطاع الاتصال
            if fn_name == "push_status" and self.outbox.qsize() > 20:
                return
            self.outbox.put((getattr(self.cloud, fn_name), args))

    def notify(self, level, title, body, push=True):
        log.log(logging.WARNING if level in ("warning", "danger") else logging.INFO, "[%s] %s — %s", level, title, body)
        self.cloud_call("add_event", level, title, body)
        if push:
            self.cloud_call("send_push", title, body, level)
            if C.TELEGRAM_BOT_TOKEN and C.TELEGRAM_CHAT_ID:
                self.outbox.put((self._telegram, (f"{title}\n{body}",)))

    @staticmethod
    def _telegram(text):
        data = urllib.parse.urlencode({"chat_id": C.TELEGRAM_CHAT_ID, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{C.TELEGRAM_BOT_TOKEN}/sendMessage", data=data, timeout=10)

    # ---------------- المحرك ----------------
    def _backup_key(self):
        return f"{self.settings.SYMBOL}_{'dry' if self.ctl['dry_run'] else 'live'}"

    def _restore_if_missing(self):
        """خادم جديد أو ملف حالة مفقود: نستعيد آخر نسخة احتياطية من Firebase."""
        path = os.path.join(".", f"state_{self.settings.SYMBOL}_{'dry' if self.ctl['dry_run'] else 'live'}.json")
        if os.path.exists(path) or not self.cloud:
            return
        try:
            data = self.cloud.load_backup(self._backup_key())
            if data:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(data)
                log.warning("State restored from Firebase backup (%s)", self._backup_key())
                self.restored = True
        except Exception as e:
            log.warning("Backup restore failed: %s", e)

    def backup(self, force=False):
        if not self.cloud or (not force and time.time() - self.last_backup < C.BACKUP_INTERVAL_SEC):
            return
        self.last_backup = time.time()
        try:
            self.cloud_call("backup_state", self._backup_key(), json.dumps(self.engine.state_dict()))
        except Exception as e:
            log.warning("Backup failed: %s", e)

    def _make_engine(self):
        self._restore_if_missing()
        eng = E.Engine(self.settings.SYMBOL, self.ctl["dry_run"], self.settings, self.notify)
        eng.startup()
        eng.control = E.STOPPED
        eng.set_control(self.ctl["state"])
        return eng

    def _save_sub_settings(self):
        """تغيّر رأس مال الاحتياط من الأرباح: يُحفظ محلياً وفي مستند الإعدادات حتى لا يُستبدل عند إعادة التشغيل."""
        self.settings.save()
        self.cloud_call("set_settings_doc", dict(self.settings.values))

    def _save_ctl(self):
        with open(CONTROL_FILE, "w", encoding="utf-8") as fh:
            json.dump(self.ctl, fh)

    def set_state(self, state):
        self.ctl["state"] = state
        self._save_ctl()
        self.engine.set_control(state)
        self.engine.save_state()

    # ---------------- الأوامر ----------------
    def handle_command(self, cmd_id, data):
        typ = data.get("type")
        payload = data.get("payload") or {}
        log.info("Command from phone: %s %s", typ, payload)
        try:
            msg = self._exec_command(typ, payload)
            self.cloud_call("ack_command", cmd_id, "done", msg)
        except Exception as e:
            log.warning("Command %s rejected: %s", typ, e)
            self.cloud_call("ack_command", cmd_id, "error", str(e))
        self.push_status(force=True)

    def _exec_command(self, typ, p):
        if typ == "start":
            self.set_state(E.RUNNING)
            self.notify("success", "تشغيل البوت", "البوت يعمل الآن", False)
            return "البوت يعمل"
        if typ == "pause":
            self.set_state(E.PAUSED)
            self.notify("info", "إيقاف مؤقت", "لا أوامر شراء جديدة؛ أوامر البيع مستمرة", False)
            return "إيقاف مؤقت: البيع مستمر والشراء متوقف"
        if typ == "stop":
            self.set_state(E.STOPPED)
            self.notify("warning", "إيقاف كامل", "أُلغيت كل أوامر البوت المفتوحة. العملات المملوكة باقية.", True)
            return "تم إلغاء كل الأوامر"
        if typ == "switch_mode":
            want_dry = bool(p.get("dry_run", True))
            if self.ctl["state"] != E.STOPPED:
                raise ValueError("أوقف البوت إيقافاً كاملاً أولاً")
            if not want_dry:
                if not C.ALLOW_REMOTE_LIVE_SWITCH:
                    raise ValueError("التبديل للحقيقي من الهاتف معطّل في config.py")
                if not (C.API_KEY and C.API_SECRET):
                    raise ValueError("لا توجد مفاتيح Binance على الخادم")
            if want_dry == self.ctl["dry_run"]:
                return "الوضع مطابق مسبقاً"
            self.engine.save_state()
            self.ctl["dry_run"] = want_dry
            self._save_ctl()
            self.engine = self._make_engine()
            label = "المحاكاة" if want_dry else "التداول الحقيقي"
            self.notify("danger" if not want_dry else "info", "تغيير الوضع", f"تم التبديل إلى {label}. اضغط تشغيل للبدء.", True)
            return f"الوضع الآن: {label}"
        if typ == "reset_paper":
            if not self.ctl["dry_run"] or self.ctl["state"] != E.STOPPED:
                raise ValueError("متاح فقط في المحاكاة وبعد الإيقاف الكامل")
            if os.path.exists(self.engine.state_file):
                os.remove(self.engine.state_file)
            self.engine = self._make_engine()
            return "أُعيد ضبط المحاكاة"
        if typ in ("profit_mode", "release_hold", "hold_used", "ready_reset", "use_ready"):
            msg = self.sub.command(typ, p or {})
            self.engine.save_state()
            return msg
        if typ == "check_binance":
            return self.check_binance(p or {})
        if typ == "fund":
            q = p or {}
            msg = self.engine.fund_action(str(q.get("action", "")).upper(), q.get("percent", 100))
            self.engine.save_state()
            self.notify("success", "صندوق الأرباح", msg, True)
            return msg
        if typ == "pool":
            msg = self.engine.pool_action(str((p or {}).get("action", "")).upper())
            self.engine.save_state()
            return msg
        if typ == "recenter":
            msg = self.engine.manual_recenter()
            self.engine.save_state()
            return msg
        if typ == "check_fee":
            self.engine.check_fee(force=True)
            fee = self.engine.maker_fee
            return f"عمولة Maker: {'غير معروفة' if fee is None else f'{float(fee) * 100:.4f}%'}"
        if typ == "test_push":
            self.notify("info", "إشعار تجريبي", "الإشعارات تعمل ✓", True)
            return "أُرسل الإشعار"
        raise ValueError(f"أمر غير معروف: {typ}")

    def handle_settings(self, data):
        version = data.get("version")
        if version is not None and version == self.settings_ack["version"]:
            return
        clean, errors = self.settings.validate(data)
        if "SYMBOL" in clean and clean["SYMBOL"] != self.settings.SYMBOL and self.ctl["state"] != E.STOPPED:
            errors["SYMBOL"] = "تغيير الزوج يتطلب الإيقاف الكامل أولاً"
            clean.pop("SYMBOL")
        changed = {k: v for k, v in clean.items() if self.settings.values.get(k) != v}
        symbol_changed = "SYMBOL" in changed
        self.settings.values.update(clean)
        self.settings.save()
        if symbol_changed:
            self.engine.save_state()
            self.engine = self._make_engine()
        elif changed and self.engine.initialized:
            self.engine.sync_layer_count()  # تطبيق عدد الطبقات/رأس المال الجديد
        self.settings_ack = {"version": version, "errors": errors, "at": int(time.time())}
        self.cloud_call("publish_settings", dict(self.settings.values), self.settings_ack)
        if changed:
            log.info("Settings updated from phone: %s", changed)
            self.notify("info", "تحديث الإعدادات", "، ".join(f"{k}={v}" for k, v in changed.items()), False)
        if errors:
            log.warning("Settings rejected: %s", errors)

    def check_binance(self, draft=None):
        """فحص الربط مع Binance قبل التداول الحقيقي: كل سطر ✅ أو ❌ مع السبب."""
        from binance.client import Client
        out = []
        ok = lambda c, t: out.append(("✅ " if c else "❌ ") + t)
        pub = Client(None, None)
        try:
            diff = abs(pub.get_server_time()["serverTime"] - int(time.time() * 1000))
            ok(diff < 1000, f"توقيت الخادم: فرق {diff} ملّي ثانية" + ("" if diff < 1000 else " (يجب أقل من 1000)"))
        except Exception as e:
            ok(False, f"الاتصال بـ Binance: {e}")
        if not (C.API_KEY and C.API_SECRET):
            out.append("❌ لا توجد مفاتيح API على الخادم (ملف .env)")
            return "\n".join(out)
        cl = Client(C.API_KEY, C.API_SECRET)
        try:
            acc = cl.get_account()
            ok(True, "المفتاح صالح")
            sym = self.settings.SYMBOL
            info = pub.get_symbol_info(sym) or {}
            quote = info.get("quoteAsset", "FDUSD")
            bal = sum(float(b["free"]) + float(b["locked"]) for b in acc["balances"] if b["asset"] == quote)
            # عملات البوت نفسه (لا العملات اليدوية) تُحسب ضمن رأس ماله
            base_asset = info.get("baseAsset", "SOL")
            wallet_base = sum(float(b["free"]) + float(b["locked"]) for b in acc["balances"] if b["asset"] == base_asset)
            bot_qty = min(wallet_base, float(sum((t.qty for t in self.engine.trades if t.qty > 0), 0)))
            px = float(pub.get_symbol_ticker(symbol=sym)["price"]) if bot_qty > 0 else 0.0
            total = bal + bot_qty * px
            draft = draft or {}
            act = float(draft.get("ACTIVE_CAPITAL", self.settings.ACTIVE_CAPITAL) or 0)
            res = float(draft.get("RESERVE_CAPITAL", self.settings.RESERVE_CAPITAL) or 0)
            is_draft = abs(act - float(self.settings.ACTIVE_CAPITAL)) > 1e-9 or abs(res - float(self.settings.RESERVE_CAPITAL)) > 1e-9
            if is_draft:
                out.append(f"📝 حسب الأرقام التي كتبتها (لم تُرسَل بعد): {act:,.2f} + {res:,.2f}")
            need = act + res
            extra = f" + عملات البوت {bot_qty * px:,.2f}" if bot_qty > 0 else ""
            ok(total >= need * 0.98, f"الرصيد {bal:,.2f} {quote}{extra} (المطلوب {need:,.0f})")
            # المال غير المستعمل: الرصيد + تكلفة عملات البوت − رأس المال − الأرباح (الصندوق وما استُثمر منها)
            e = self.engine
            held_cost = float(sum((t.cost - t.offset for t in e.trades if t.qty > 0), 0))
            profits = float(e.fund) + float(e.capital_bonus)
            idle = bal + held_cost - need - profits
            if idle >= 0.5:
                out.append(f"💰 مال غير مستعمل: {idle:,.2f}$ — أضفه إلى رأس المال ليتداول")
            elif idle <= -0.5:
                out.append(f"⚠️ رأس المال المكتوب أكبر من المتاح بـ {-idle:,.2f}$ — خفّضه أو حوّل المبلغ")
            else:
                out.append("✅ كل المال يتداول (لا يوجد مال غير مستعمل)")
            out.append(f"   (الأرباح {profits:,.2f}$ محسوبة منفصلة في صندوق الأرباح)")
        except Exception as e:
            ok(False, f"المفتاح أو الحساب: {e}")
            return "\n".join(out)
        try:
            perm = cl.get_account_api_permissions()
            spot = bool(perm.get("enableSpotAndMarginTrading"))
            ok(spot and bool(acc.get("canTrade")), "صلاحية التداول Spot" if spot and acc.get("canTrade")
               else ("صلاحية Spot غير مفعّلة في المفتاح" if not spot else "الحساب لا يسمح بالتداول حالياً (canTrade)"))
            ok(not perm.get("enableWithdrawals"), "السحب معطّل" if not perm.get("enableWithdrawals") else "السحب مفعّل — عطّله فوراً")
            ok(bool(perm.get("ipRestrict")), "المفتاح مقيّد بعنوان IP" if perm.get("ipRestrict") else "المفتاح غير مقيّد بعنوان IP")
            ok(not perm.get("enableFutures"), "Futures معطّل" if not perm.get("enableFutures") else "Futures مفعّل — عطّله (البوت Spot فقط)")
        except Exception as e:
            ok(False, f"قراءة صلاحيات المفتاح: {e}")
        try:
            fee = cl.get_trade_fee(symbol=self.settings.SYMBOL)
            mk = float(fee[0]["makerCommission"]) if fee else None
            ok(mk == 0, f"رسوم Maker على {self.settings.SYMBOL}: {mk * 100:.3f}%" if mk is not None else "تعذّر قراءة الرسوم")
        except Exception as e:
            ok(False, f"الرسوم: {e}")
        return "\n".join(out)

    # ---------------- الحالة ----------------
    def push_status(self, force=False):
        now = time.time()
        if not force and now - self.last_status < C.STATUS_PUSH_INTERVAL_SEC:
            return
        self.last_status = now
        try:
            snap = self.engine.snapshot()
        except Exception as e:
            log.warning("snapshot failed: %s", e)
            return
        snap["settings_ack"] = self.settings_ack
        snap["settings"] = dict(self.settings.values)
        if self.sub:
            snap["sub"] = self.sub.snapshot()
        snap["allow_live_switch"] = bool(C.ALLOW_REMOTE_LIVE_SWITCH and C.API_KEY and C.API_SECRET)
        self.cloud_call("push_status", snap)

    def cycle_summary(self):
        mins = int(self.settings.CYCLE_SUMMARY_MINUTES or 0)
        if mins <= 0 or time.time() - self.summary_at < mins * 60:
            return
        e = self.engine
        d_cycles = e.cycles - self.summary_cycles if self.summary_cycles else 0
        d_profit = float(e.realized + e.offset_pool) - self.summary_profit if self.summary_cycles else 0.0
        if d_cycles > 0:
            self.notify("success", f"ملخص {mins} دقيقة", f"{d_cycles} دورة • +{d_profit:.2f}$ • الإجمالي {float(e.realized):.2f}$", True)
        self.summary_at, self.summary_cycles = time.time(), e.cycles
        self.summary_profit = float(e.realized + e.offset_pool)

    # ---------------- الحلقة الرئيسية ----------------
    def run(self):
        signal.signal(signal.SIGINT, self._stop)
        signal.signal(signal.SIGTERM, self._stop)
        mode = "DRY-RUN" if self.ctl["dry_run"] else "LIVE"
        self.notify("info", "البوت متصل", f"{self.settings.SYMBOL} • {mode} • {self.ctl['state']}"
                    + (" • استُعيدت الحالة من النسخة الاحتياطية" if self.restored else ""), self.restored)  # لا إشعار عند كل تشغيل
        backoff = C.POLL_INTERVAL_SEC
        while self.running:
            try:
                while not self.inbox.empty():
                    item = self.inbox.get_nowait()
                    if item[0] == "command":
                        self.handle_command(item[1], item[2])
                    elif item[0] == "settings":
                        self.handle_settings(item[1])
                self.engine.step()
                if self.sub and time.time() - self.sub_at >= 300 and self.engine.control != E.STOPPED:
                    self.sub_at = time.time()
                    self.sub.tick()
                self.engine.save_state()
                self.push_status()
                self.backup()
                self.cycle_summary()
                if time.time() - self.last_dash >= C.DASHBOARD_INTERVAL_SEC:
                    self.last_dash = time.time()
                    self.engine.console_dashboard()
                backoff = C.POLL_INTERVAL_SEC
            except Exception as e:  # انقطاع إنترنت أو خطأ API: انتظار ثم المتابعة
                self.engine.last_error = f"{type(e).__name__}: {e}"
                log.error("Loop error: %s", self.engine.last_error)
                backoff = min(60, backoff * 2)
                try:
                    self.engine.save_state()
                except Exception:
                    pass
            self._sleep(backoff)
        self.engine.save_state()
        self.push_status(force=True)
        self.backup(force=True)
        time.sleep(2)  # إتاحة الوقت لإرسال آخر تحديث
        log.info("Bot stopped (orders on exchange were left as they are).")

    def _sleep(self, sec):
        end = time.time() + sec
        while self.running and time.time() < end:
            if not self.inbox.empty():
                return  # استجابة فورية لأوامر الهاتف
            time.sleep(0.2)

    def _stop(self, *_):
        log.info("Shutdown requested…")
        self.running = False


if __name__ == "__main__":
    Supervisor().run()
