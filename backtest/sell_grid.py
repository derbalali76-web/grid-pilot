"""تجربة اختبار فقط (Spot): الجانب الثاني من الشبكة — «بيع ثم شراء» بعملات مملوكة.
رأس مال هذا الجانب عملات تُشترى عند البداية، وتُقسم إلى طبقات:
- طبقة تملك عملة → أمر بيع فوق السعر بفارق الشبكة. عند التنفيذ تصبح نقداً بأمر إعادة شراء أدنى بنفس الفارق.
- عند إعادة الشراء تعود عملة (بعدد أكبر قليلاً = ربح الدورة بالعملة) بأمر بيع جديد.
- الملاحقة: إذا نزل السعر بعيداً عن أوامر البيع، تنزل أوامر الطبقات المالكة للعملة قرب السعر.
الإعدادات: BT_SELLGRID_CAPITAL, BT_SELLGRID_LAYERS, BT_SELLGRID_STEP (%) — الرسوم صفر (FDUSD Maker)
"""
import engine as E

D, ZERO, ONE, HUNDRED = E.D, E.ZERO, E.ONE, E.HUNDRED


class SellGrid:
    def __init__(self, s, p):
        cap = D(str(s.BT_SELLGRID_CAPITAL))
        self.n = int(getattr(s, "BT_SELLGRID_LAYERS", 0) or s.GRID_LAYERS)
        self.step = D(str(getattr(s, "BT_SELLGRID_STEP", 0) or s.GRID_STEP_PERCENT)) / HUNDRED
        self.start = cap
        self.start_coins = cap / p
        q = self.start_coins / D(self.n)
        self.slots = [{"coin": q, "cash": ZERO, "px": p * (ONE + self.step * D(k + 1))} for k in range(self.n)]
        self.cycles = 0

    def tick(self, bid, ask, p):
        for sl in self.slots:
            if sl["coin"] > 0 and bid > sl["px"]:              # بيع (Maker)
                sl["cash"], sl["coin"] = sl["coin"] * sl["px"], ZERO
                sl["px"] = sl["px"] * (ONE - self.step)
            elif sl["cash"] > 0 and ask < sl["px"]:            # إعادة شراء (Maker)
                sl["coin"], sl["cash"] = sl["cash"] / sl["px"], ZERO
                sl["px"] = sl["px"] * (ONE + self.step)
                self.cycles += 1
        holders = [sl for sl in self.slots if sl["coin"] > 0]
        if holders:
            lowest = min(sl["px"] for sl in holders)
            if ask <= lowest * (ONE - self.step) ** 2:           # ملاحقة السعر نزولاً
                busy = [sl["px"] for sl in self.slots if sl["cash"] > 0]
                k, targets = 1, []
                while len(targets) < len(holders):
                    t = p * (ONE + self.step * D(k))
                    if all(abs(t - b) / b > self.step / 2 for b in busy):
                        targets.append(t)
                    k += 1
                for sl, t in zip(sorted(holders, key=lambda x: x["px"]), targets):
                    sl["px"] = t

    def value(self, p):
        return sum((sl["coin"] * p + sl["cash"] for sl in self.slots), ZERO)

    def coins(self):
        return sum((sl["coin"] for sl in self.slots), ZERO)

    def cash(self):
        return sum((sl["cash"] for sl in self.slots), ZERO)


_step, _pnl = E.Engine.step, E.Engine.hedge_pnl


def step(self):
    r = _step(self)
    if float(getattr(self.s, "BT_SELLGRID_CAPITAL", 0) or 0) > 0 and self.bid > 0:
        p = (self.bid + self.ask) / 2
        g = self.__dict__.get("_sellg")
        if g is None:
            g = self.__dict__["_sellg"] = SellGrid(self.s, p)
        g.tick(self.bid, self.ask, p)
    return r


def hedge_pnl(self, mid):
    v = _pnl(self, mid)
    g = self.__dict__.get("_sellg")
    return v + (g.value(mid) - g.start) if g else v


E.Engine.step, E.Engine.hedge_pnl = step, hedge_pnl
