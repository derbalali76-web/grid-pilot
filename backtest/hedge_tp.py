"""تجربة اختبار فقط (لا تُستخدم في البوت الحقيقي):
جني ربح عقد الحماية عند ارتداد السعر من القاع، ثم إعادة فتحه إذا كُسر القاع.

BT_HEDGE_TP_BOUNCE      نسبة الارتداد من أدنى سعر أثناء الحماية لإغلاق العقد (0 = معطّل)
BT_HEDGE_TP_MAX_REOPEN  أقصى عدد لإعادة الفتح؛ بعده يبقى العقد مفتوحاً حتى خط الرفع العادي
BT_HEDGE_TP_STOP        بعد الإغلاق: لا إعادة فتح، والبوت لا يشتري حتى يعود السعر فوق خط الرفع
                        (يحاكي «إيقاف البوت حتى يستقر السوق ثم إعادته»)
"""
import engine as E

D, ZERO, ONE, HUNDRED = E.D, E.ZERO, E.ONE, E.HUNDRED
_orig = E.Engine.manage_hedge


def _open(self, mid):
    h = self._get_hedge()
    inventory = sum((t.qty for t in self.trades if t.qty > 0), ZERO)
    if inventory <= 0:
        return False
    extra = D(getattr(self.s, "HEDGE_EXTRA_PERCENT", 0) or 0) / HUNDRED
    target = inventory * (ONE + extra)
    lev = D(int(self.s.HEDGE_LEVERAGE))
    have = D(getattr(self.s, "HEDGE_MARGIN_USDT", 0) or 0)
    if have > 0:
        target = min(target, have / D("1.1") * lev / mid)
    h.set_short(target, mid)
    self.hedge_on = True
    self.hedge_extra_qty = max(ZERO, target - inventory)
    self.start_hunt(mid)
    h.protect(self.hedge_trigger * (ONE + D(self.s.HEDGE_RELEASE_PERCENT) / HUNDRED))
    return True


def manage_hedge(self, mid):
    bounce = D(getattr(self.s, "BT_HEDGE_TP_BOUNCE", 0) or 0)
    if bounce <= 0:
        return _orig(self, mid)
    st = self.__dict__.setdefault("_tp", {"low": None, "armed": False, "reopens": 0, "closes": 0, "profit": ZERO})
    if st["armed"]:
        # العقد مُغلق بربح، ننتظر: صعود فوق خط الرفع = انتهى، كسر القاع = إعادة فتح
        release = self.hedge_trigger * (ONE + D(self.s.HEDGE_RELEASE_PERCENT) / HUNDRED)
        if mid > release:
            st["armed"] = False
            st["low"] = None
            return
        if getattr(self.s, "BT_HEDGE_TP_STOP", False):
            return  # متوقف: لا حماية جديدة، العملات مكشوفة حتى يعود السعر
        if mid < st["low"] and _open(self, mid):
            st["armed"] = False
            st["reopens"] += 1
            st["low"] = mid
        return
    was_on = self.hedge_on
    _orig(self, mid)
    if not self.hedge_on:
        st["low"] = None
        return
    if not was_on:
        st["low"] = mid
        return
    st["low"] = min(st["low"] or mid, mid)
    max_re = int(getattr(self.s, "BT_HEDGE_TP_MAX_REOPEN", 2) or 0)
    if st["reopens"] >= max_re and not getattr(self.s, "BT_HEDGE_TP_STOP", False):
        return  # استُنفدت إعادات الفتح: يبقى العقد حتى خط الرفع
    if mid >= st["low"] * (ONE + bounce / HUNDRED):
        h = self._get_hedge()
        before = h.total_pnl(mid)
        h.set_short(ZERO, mid)
        h.cancel_protect()
        self.hedge_on = False
        self.stop_hunt()
        st["closes"] += 1
        st["armed"] = True
        st["profit"] += before


E.Engine.manage_hedge = manage_hedge


_orig_guards = E.Engine.update_guards


def update_guards(self, mid):
    _orig_guards(self, mid)
    st = self.__dict__.get("_tp")
    if st and st["armed"] and getattr(self.s, "BT_HEDGE_TP_STOP", False) and not self.buys_blocked:
        self.buys_blocked = True  # البوت «متوقف» عن الشراء
        for t in list(self.trades):
            if t.status == E.BUY_OPEN and t in self.trades:
                self._cancel(t)


E.Engine.update_guards = update_guards


# ----------------------------------------------------------------------
# بوابة الاتجاه (اختبار فقط): لا تُفتح الحماية إلا إذا كان السعر تحت متوسط N يوماً
# BT_HEDGE_MA_DAYS = 0 → معطّلة
# ----------------------------------------------------------------------
_inner = E.Engine.manage_hedge


def gated_manage_hedge(self, mid):
    n = int(getattr(self.s, "BT_HEDGE_MA_DAYS", 0) or 0)
    if n > 0 and not self.hedge_on and not (self.__dict__.get("_tp") or {}).get("armed"):
        g = self.__dict__.setdefault("_gate", {"ma": None, "at": -1e18})
        now = E.time.time()
        if now - g["at"] >= 3600:
            g["at"] = now
            try:
                closes = self.ex.daily_closes(n)
                g["ma"] = sum(closes[-n:], ZERO) / D(n) if len(closes) >= n else None
            except Exception:
                g["ma"] = None
        if g["ma"] is None or mid >= g["ma"]:
            return  # الاتجاه ليس هابطاً: هبوط مؤقت، لا عقد
    return _inner(self, mid)


E.Engine.manage_hedge = gated_manage_hedge
