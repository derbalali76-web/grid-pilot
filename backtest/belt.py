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


class UpBelt:
    def __init__(self, pct, n, step, far):
        self.pct, self.n, self.s, self.far = D(pct), int(n), D(step) / 100, D(far) / 100
        self.coins = 0.0      # عملات حرة لدى الحزام
        self.cash = 0.0
        self.lent = 0.0       # عملات مستعارة يجب إعادتها
        self.sells = []       # [price, qty]
        self.rebuys = []      # [price, cash]
        self.cycles, self.forced = 0, 0
        self.forced_cost = 0.0

    def pnl(self, p):
        coins = self.coins + sum(q for _, q in self.sells)
        cash = self.cash + sum(c for _, c in self.rebuys)
        return cash + (coins - self.lent) * p

    def _cancel_all(self):
        for _, q in self.sells:
            self.coins += q
        for _, c in self.rebuys:
            self.cash += c
        self.sells, self.rebuys = [], []

    def tick(self, p, trades, tick=0.01):
        bid, ask = p, p + tick
        far = sum(float(t.qty) for t in trades
                  if t.status == "SELL_OPEN" and float(t.qty) > 0 and float(t.sell_price) > p * (1 + self.far))
        want = self.pct * far
        if want > self.lent * 1.05 + 1e-9:                # استعارة إضافية
            self.coins += want - self.lent
            self.lent = want
        elif want < self.lent * 0.95 - 1e-9:               # إعادة
            self._cancel_all()
            back = self.lent - want
            give = min(self.coins, back)
            self.coins -= give
            short = back - give
            if short > 1e-9:                                # شراء بالسوق لإعادة العملات
                self.cash -= short * ask
                self.forced += 1
                self.forced_cost += short * ask
            self.lent = want
            if self.cash > 0 and self.lent > 0 and self.coins < 1e-9:
                pass
        for o in self.sells[:]:
            if ask > o[0]:
                self.sells.remove(o)
                self.rebuys.append([o[0] * (1 - self.s), o[1] * o[0]])
        for o in self.rebuys[:]:
            if bid < o[0]:
                self.rebuys.remove(o)
                self.coins += o[1] / o[0]
                self.cycles += 1
        # ملاحقة نزولاً: أوامر البيع البعيدة تقترب من السعر
        low = min((o[0] for o in self.sells), default=None)
        if low is not None and ask < low * (1 - self.s) ** 2:
            for _, q in self.sells:
                self.coins += q
            self.sells = []
        if self.coins * p >= 5 and len(self.sells) < self.n:
            slots = self.n - len(self.sells)
            q = self.coins / slots
            if q * p < 5:
                slots, q = 1, self.coins
            busy = [o[0] for o in self.sells] + [o[0] for o in self.rebuys]
            k = 1
            while slots and k < 200:
                px = ask * (1 + self.s * k)
                if all(abs(px - b) > b * self.s / 2 for b in busy):
                    self.sells.append([px, q])
                    self.coins -= q
                    busy.append(px)
                    slots -= 1
                k += 1
