# -*- coding: utf-8 -*-
"""تجربة اختبار فقط: «التجميع الذكي» بجزء من الاحتياط.

يحسب متوسط الإغلاق اليومي لآخر MA يوماً. حين يكون السعر أقل من المتوسط بـ ENTRY% يشتري دفعة
(1/N من الميزانية)، وكل نزول إضافي بـ STEP% يشتري دفعة أخرى. يبيع كل الكمية حين يعود السعر إلى
المتوسط (أو حين يربح EXIT_GAIN% فوق متوسط تكلفته، أيهما أسبق). شراء وبيع بسعر السوق تقريباً (Maker صفر).
"""


class Accum:
    def __init__(self, budget, ma_days=50, entry=15.0, step=10.0, n=4, exit_gain=None):
        self.cash = float(budget)
        self.start = float(budget)
        self.ma_days, self.entry, self.step, self.n = int(ma_days), entry / 100, step / 100, int(n)
        self.exit_gain = None if exit_gain is None else exit_gain / 100
        self.qty, self.cost, self.buys = 0.0, 0.0, 0
        self.closes, self.day, self.last = [], None, 0.0
        self.trades, self.realized = 0, 0.0
        self.chunk = self.start / self.n

    def value(self, p):
        return self.cash + self.qty * p

    def tick(self, ts, p):
        d = int(ts // 86400)
        if d != self.day:
            if self.day is not None:
                self.closes.append(self.last)
                if len(self.closes) > self.ma_days:
                    del self.closes[0]
            self.day = d
        self.last = p
        if len(self.closes) < self.ma_days:
            return
        ma = sum(self.closes) / len(self.closes)
        # بيع
        if self.qty > 0:
            avg = self.cost / self.qty
            if p >= ma or (self.exit_gain is not None and p >= avg * (1 + self.exit_gain)):
                self.cash += self.qty * p
                self.realized += self.qty * p - self.cost
                self.qty, self.cost, self.buys = 0.0, 0.0, 0
                self.trades += 1
                return
        # شراء على مراحل
        if self.buys < self.n:
            lvl = ma * (1 - self.entry - self.step * self.buys)
            if p <= lvl and self.cash >= 5:
                amt = min(self.chunk, self.cash)
                self.qty += amt / p
                self.cost += amt
                self.cash -= amt
                self.buys += 1
