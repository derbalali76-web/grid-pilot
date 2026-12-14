"""تجربة اختبار فقط: قلب الشبكة حسب الاتجاه.
- الاتجاه صاعد (السعر فوق متوسط N يوماً): الشبكة العادية في Spot.
- الاتجاه هابط (تحت المتوسط بهامش): Spot لا يشتري (فلتر الاتجاه)، وتعمل شبكة بيع في Futures:
  بيع على المكشوف في كل ارتداد وإغلاق في كل هبوط بنفس الفارق، وتلاحق السعر نزولاً.
- عند عودة الاتجاه صاعداً: تُغلق كل عقود الشبكة بسعر السوق.

الإعدادات: BT_SG, BT_SG_MA_DAYS, BT_SG_BAND (%), BT_SG_LAYERS, BT_SG_STEP (%), BT_SG_CAPITAL
الرسوم: Maker 0.02%، Taker 0.05% (USDⓈ-M)
"""
import engine as E

D, ZERO, ONE, HUNDRED = E.D, E.ZERO, E.ONE, E.HUNDRED
MAKER, TAKER = D("0.0002"), D("0.0005")


class ShortGrid:
    def __init__(self, s):
        self.s = s
        self.n = int(getattr(s, "BT_SG_LAYERS", 0) or s.GRID_LAYERS)
        self.step = D(str(getattr(s, "BT_SG_STEP", 0) or s.GRID_STEP_PERCENT)) / HUNDRED
        self.ov = D(str(getattr(s, "BT_SG_CAPITAL", 0) or s.ACTIVE_CAPITAL)) / D(self.n)
        self.ma_days = int(getattr(s, "BT_SG_MA_DAYS", 50))
        self.band = D(str(getattr(s, "BT_SG_BAND", 2))) / HUNDRED
        self.active = False
        self.slots = []      # dict(entry, qty, open)  open=True → في مركز بيع ينتظر الإغلاق
        self.realized = ZERO
        self.fees = ZERO
        self.cycles = 0
        self.switches = 0
        self.ma, self.ma_at = None, -1e18
        self.max_notional = ZERO
        self.stop = D(str(getattr(s, "BT_SG_STOP", 0) or 0)) / HUNDRED
        self.low = None          # أدنى سعر منذ التفعيل
        self.rearm_below = None  # بعد الوقف: لا تفعيل حتى كسر هذا القاع
        self.stops = 0

    # --------------------------------------------------------------
    def _ma(self, eng):
        now = E.time.time()
        if now - self.ma_at >= 3600:
            self.ma_at = now
            try:
                c = eng.ex.daily_closes(self.ma_days)
                self.ma = sum(c[-self.ma_days:], ZERO) / D(self.ma_days) if len(c) >= self.ma_days else None
            except Exception:
                self.ma = None
        return self.ma

    def _layout(self, p):
        # طبقات بيع فوق السعر الحالي
        self.slots = [{"entry": p * (ONE + self.step * D(k + 1)), "qty": ZERO, "open": False} for k in range(self.n)]

    def _close_all(self, p):
        for sl in self.slots:
            if sl["open"]:
                self.realized += (sl["entry"] - p) * sl["qty"]
                self.fees += p * sl["qty"] * TAKER
        self.slots = []

    def pnl(self, p):
        u = sum(((sl["entry"] - p) * sl["qty"] for sl in self.slots if sl["open"]), ZERO)
        return self.realized + u - self.fees

    # --------------------------------------------------------------
    def tick(self, eng):
        bid, ask = eng.bid, eng.ask
        if bid <= 0:
            return
        p = (bid + ask) / 2
        ma = self._ma(eng)
        if ma is None:
            return
        if not self.active and p < ma * (ONE - self.band) and (self.rearm_below is None or p < self.rearm_below):
            self.active = True
            self.low = p
            self.rearm_below = None
            self.switches += 1
            self._layout(p)
        elif self.active and p > ma * (ONE + self.band):
            self.active = False
            self._close_all(p)
            return
        elif self.active and self.stop > 0 and p > self.low * (ONE + self.stop):
            # وقف: ارتداد قوي من القاع → إغلاق الشبكة وانتظار قاع جديد
            self.active = False
            self.stops += 1
            self.rearm_below = self.low
            self._close_all(p)
            return
        if self.active:
            self.low = min(self.low, p)
        else:
            if self.rearm_below is not None and p > ma * (ONE + self.band):
                self.rearm_below = None
        if not self.active:
            return
        for sl in self.slots:
            if not sl["open"] and ask > sl["entry"]:            # بيع على المكشوف (Maker)
                sl["qty"] = self.ov / sl["entry"]
                sl["open"] = True
                self.fees += self.ov * MAKER
            elif sl["open"] and bid < sl["entry"] * (ONE - self.step):  # إغلاق بربح (Maker)
                cover = sl["entry"] * (ONE - self.step)
                self.realized += (sl["entry"] - cover) * sl["qty"]
                self.fees += cover * sl["qty"] * MAKER
                self.cycles += 1
                sl["open"], sl["qty"] = False, ZERO
        # ملاحقة السعر نزولاً: الطبقات الفارغة البعيدة تنزل قرب السعر
        free = [sl for sl in self.slots if not sl["open"]]
        if free:
            lowest = min(sl["entry"] for sl in free)
            if bid <= lowest * (ONE - self.step) ** 2:
                busy = sorted(sl["entry"] for sl in self.slots if sl["open"])
                k, placed = 1, 0
                free.sort(key=lambda x: x["entry"])
                targets = []
                while len(targets) < len(free):
                    t = p * (ONE + self.step * D(k))
                    if all(abs(t - b) / b > self.step / 2 for b in busy):
                        targets.append(t)
                    k += 1
                for sl, t in zip(free, targets):
                    sl["entry"] = t
        notional = sum((sl["qty"] * p for sl in self.slots if sl["open"]), ZERO)
        self.max_notional = max(self.max_notional, notional)


_orig_step = E.Engine.step
_orig_pnl = E.Engine.hedge_pnl


def step(self):
    r = _orig_step(self)
    if getattr(self.s, "BT_SG", False):
        sg = self.__dict__.get("_sg")
        if sg is None:
            sg = self.__dict__["_sg"] = ShortGrid(self.s)
        sg.tick(self)
    return r


def hedge_pnl(self, mid):
    v = _orig_pnl(self, mid)
    sg = self.__dict__.get("_sg")
    return v + sg.pnl(mid) if sg else v


E.Engine.step = step
E.Engine.hedge_pnl = hedge_pnl
