# -*- coding: utf-8 -*-
"""تجربة اختبار فقط: «الحزام المزدوج» بجانب الشبكة الأساسية (لا يمس المحرك الحي).

الحزام السفلي (LowBelt): ميزانية نقدية منفصلة. دائماً N أوامر شراء بفارق ثابت تحت السعر.
  كل شراء يُباع عند سعره + الفارق. حجم الأمر = النقد الحر ÷ N (يصغر تلقائياً كلما امتلأ = انحراف المخزون).
  الأوامر تلاحق السعر صعوداً، ولا تتباعد أبداً.

الحزام العلوي (UpBelt): يستعير نسبة من عملات الصفقات المعلقة البعيدة عن السعر.
  يبيعها بفارق ثابت فوق السعر ويعيد شراءها تحت سعر البيع بنفس الفارق.
  حين تقترب الصفقة الأصلية من هدفها (أو تُباع) تُعاد العملات المستعارة؛ إن كان الحزام يحمل نقداً
  بدل العملات يشتريها بسعر السوق (هنا تظهر خسارة «الربح الفائت»).
الرسوم صفر (FDUSD Maker). التنفيذ متحفظ كالمحرك: شراء إذا نزل السعر تحت الأمر، بيع إذا صعد فوقه.
"""
D = float


class LowBelt:
    def __init__(self, cap, n, step):
        self.cash = D(cap)          # نقد حر (غير موضوع في أوامر)
        self.start = D(cap)
        self.n, self.s = int(n), D(step) / 100
        self.buys = []              # [price, cash]
        self.pos = []               # [buy_px, qty, sell_px]
        self.cycles, self.profit = 0, 0.0

    def value(self, p):
        return self.cash + sum(c for _, c in self.buys) + sum(q * p for _, q, _ in self.pos)

    def tick(self, p, tick=0.01):
        bid, ask = p, p + tick
        changed = False
        for o in self.buys[:]:
            if bid < o[0]:
                self.buys.remove(o)
                self.pos.append([o[0], o[1] / o[0], o[0] * (1 + self.s)])
                changed = True
        for x in self.pos[:]:
            if ask > x[2]:
                self.pos.remove(x)
                self.cash += x[1] * x[2]
                self.cycles += 1
                self.profit += x[1] * (x[2] - x[0])
                changed = True
        top = max((o[0] for o in self.buys), default=0)
        if changed or not self.buys or bid > top * (1 + self.s) ** 2:
            self._rebuild(bid)

    def _rebuild(self, bid):
        for o in self.buys:
            self.cash += o[1]
        self.buys = []
        free = self.cash
        size = free / self.n
        if size < 5:
            return
        k = 1
        held = [x[0] for x in self.pos]
        while len(self.buys) < self.n and k < 200:
            px = bid * (1 - self.s * k)
            if all(abs(px - h) > h * self.s / 2 for h in held):
                self.buys.append([px, size])
                self.cash -= size
            k += 1


import upbelt as _ub  # noqa: E402  النموذج نفسه المستخدم في وضع المحاكاة على الخادم


class UpBelt(_ub.UpBelt):
    er_up = None   # إن حُدد: يتوقف الحزام في الصعود الواضح (اتجاه صاعد و ER ≥ هذه القيمة)

    def tick(self, p, trades, tick=0.01, eng=None):
        calm = True
        if self.er_up is not None and eng is not None:
            calm = not (getattr(eng, "regime_dir", "up") == "up" and float(getattr(eng, "regime_er", 0) or 0) >= self.er_up)
        super().tick(p, p + tick, trades, calm)
