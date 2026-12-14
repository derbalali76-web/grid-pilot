"""تجربة اختبار فقط (لا تُستخدم في البوت الحقيقي):
جني ربح عقد الحماية عند ارتداد السعر من القاع، ثم إعادة فتحه إذا كُسر القاع.

BT_HEDGE_TP_BOUNCE      نسبة الارتداد من أدنى سعر أثناء الحماية لإغلاق العقد (0 = معطّل)
BT_HEDGE_TP_MAX_REOPEN  أقصى عدد لإعادة الفتح؛ بعده يبقى العقد مفتوحاً حتى خط الرفع العادي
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
    if st["reopens"] >= max_re:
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
