"""تجربة اختبار فقط (Spot): جزء من رأس المال عملة محتفظ بها (نواة) خارج الشبكة.
BT_CORE_CAPITAL   مبلغ النواة بالدولار (يُضاف إلى رأس المال الكلي)
BT_CORE_MA_DAYS   0 = احتفاظ دائم؛ N = نملك النواة فقط فوق متوسط N يوماً ونبيعها تحته (بهامش BT_CORE_BAND %)
رسوم/انزلاق كل تبديل: 0.1%
"""
import engine as E

D, ZERO, ONE, HUNDRED = E.D, E.ZERO, E.ONE, E.HUNDRED
COST = D("0.001")


class Core:
    def __init__(self, s):
        self.cash = D(str(s.BT_CORE_CAPITAL))
        self.start = self.cash
        self.qty = ZERO
        self.n = int(getattr(s, "BT_CORE_MA_DAYS", 0) or 0)
        self.band = D(str(getattr(s, "BT_CORE_BAND", 2))) / HUNDRED
        self.ma, self.at = None, -1e18
        self.switches = 0

    def tick(self, eng):
        p = (eng.bid + eng.ask) / 2
        if p <= 0:
            return
        if self.n == 0:
            want = True
        else:
            now = E.time.time()
            if now - self.at >= 3600:
                self.at = now
                try:
                    c = eng.ex.daily_closes(self.n)
                    self.ma = sum(c[-self.n:], ZERO) / D(self.n) if len(c) >= self.n else None
                except Exception:
                    self.ma = None
            if self.ma is None:
                return
            holding = self.qty > 0
            want = p > self.ma * (ONE + self.band) if not holding else p > self.ma * (ONE - self.band)
        if want and self.qty == 0 and self.cash > 0:
            self.qty = self.cash * (ONE - COST) / p
            self.cash = ZERO
            self.switches += 1
        elif not want and self.qty > 0:
            self.cash = self.qty * p * (ONE - COST)
            self.qty = ZERO
            self.switches += 1

    def pnl(self, p):
        return self.cash + self.qty * p - self.start


_step, _pnl = E.Engine.step, E.Engine.hedge_pnl


def step(self):
    r = _step(self)
    if float(getattr(self.s, "BT_CORE_CAPITAL", 0) or 0) > 0:
        c = self.__dict__.get("_core") or self.__dict__.setdefault("_core", Core(self.s))
        c.tick(self)
    return r


def hedge_pnl(self, mid):
    v = _pnl(self, mid)
    c = self.__dict__.get("_core")
    return v + c.pnl(mid) if c else v


E.Engine.step, E.Engine.hedge_pnl = step, hedge_pnl
