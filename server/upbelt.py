# -*- coding: utf-8 -*-
"""الحزام العلوي: يستعير نسبة من عملات الصفقات المعلقة البعيدة ويتداول بها قرب السعر (بيع ثم إعادة شراء).

- «بعيدة» = هدف بيعها أعلى من السعر الحالي بأكثر من FAR%.
- يستعير PCT من عملاتها، يقسمها على N أوامر بيع بفارق STEP% فوق السعر، وكل بيع يُعاد شراؤه تحته بنفس الفارق.
- حين تقترب صفقة من هدفها (أو تُباع) تُعاد عملاتها؛ إن كان الحزام يحمل نقداً بدلها يشتريها بالسعر الحالي.

هذا الملف هو النموذج الحسابي نفسه المستخدم في الاختبار التاريخي. وضع SHADOW: محاكاة على الأسعار الحية
دون أي أمر حقيقي (للمقارنة بالاختبار قبل التشغيل الفعلي).
"""


class UpBelt:
    def __init__(self, pct, n, step, far, ret=None):
        self.pct, self.n, self.s, self.far = float(pct), int(n), float(step) / 100, float(far) / 100
        # تأخير الإعادة: يستعير حين يبعد الهدف أكثر من far، ولا يعيد إلا حين يقترب إلى أقل من ret
        self.ret = self.far if ret is None else min(self.far, float(ret) / 100)
        self.ids = set()      # الصفقات المستعار منها حالياً
        self.coins = 0.0      # عملات حرة لدى الحزام
        self.cash = 0.0
        self.lent = 0.0       # عملات مستعارة يجب إعادتها
        self.sells = []       # [price, qty]
        self.rebuys = []      # [price, cash]
        self.cycles, self.forced = 0, 0
        self.forced_cost = 0.0
        self.cycle_profit = 0.0

    # ---------------- الحفظ ----------------
    def to_dict(self):
        return {"coins": self.coins, "cash": self.cash, "lent": self.lent, "sells": self.sells, "rebuys": self.rebuys,
                "cycles": self.cycles, "forced": self.forced, "forced_cost": self.forced_cost,
                "cycle_profit": self.cycle_profit, "ids": sorted(self.ids)}

    def load(self, d):
        for k in ("coins", "cash", "lent", "forced_cost", "cycle_profit"):
            setattr(self, k, float(d.get(k, 0) or 0))
        self.cycles, self.forced = int(d.get("cycles", 0)), int(d.get("forced", 0))
        self.sells = [list(map(float, x)) for x in d.get("sells", [])]
        self.rebuys = [list(map(float, x)) for x in d.get("rebuys", [])]
        self.ids = set(d.get("ids", []))
        return self

    def pnl(self, p):
        coins = self.coins + sum(q for _, q in self.sells)
        cash = self.cash + sum(c for _, c in self.rebuys)
        return cash + (coins - self.lent) * p

    def far_qty(self, trades, p):
        tot, ids = 0.0, set()
        for t in trades:
            st = t.status if isinstance(t.status, str) else str(t.status)
            if st != "SELL_OPEN" or float(t.qty) <= 0:
                continue
            tgt = float(t.sell_price)
            if tgt > p * (1 + self.far) or (t.id in self.ids and tgt > p * (1 + self.ret)):
                tot += float(t.qty)
                ids.add(t.id)
        self.ids = ids
        return tot

    def tick(self, bid, ask, trades, calm=True):
        """calm=False (صعود واضح): لا استعارة جديدة ولا أوامر بيع جديدة؛ العملات تعود لصفقاتها بهدوء."""
        bid, ask = float(bid), float(ask)
        p = bid
        want = self.pct * self.far_qty(trades, p)
        if not calm:
            want = min(want, self.lent)
            for _, q in self.sells:
                self.coins += q
            self.sells = []
            give = min(self.coins, self.lent)
            self.coins -= give
            self.lent -= give
            want = min(want, self.lent)
        if want > self.lent * 1.05 + 1e-9:                # استعارة إضافية
            self.coins += want - self.lent
            self.lent = want
        elif want < self.lent * 0.95 - 1e-9:               # إعادة
            back = self.lent - want
            give = min(self.coins, back)                    # 1) العملات الحرة
            self.coins -= give
            back -= give
            for o in sorted(self.sells, key=lambda x: -x[0]):   # 2) إلغاء أوامر البيع (الأبعد أولاً)
                if back <= 1e-12:
                    break
                q = min(o[1], back)
                o[1] -= q
                back -= q
            self.sells = [o for o in self.sells if o[1] > 1e-12]
            if back > 1e-12:                                # 3) شراء بالسعر الحالي من نقد أوامر إعادة الشراء
                need = back * ask
                for o in sorted(self.rebuys, key=lambda x: x[0]):   # الأبعد أولاً
                    if need <= 1e-9:
                        break
                    c = min(o[1], need)
                    o[1] -= c
                    self.cash += c
                    need -= c
                self.rebuys = [o for o in self.rebuys if o[1] > 1e-9]
                self.cash -= back * ask
                self.forced += 1
                self.forced_cost += back * ask
            self.lent = want
        for o in self.sells[:]:
            if ask > o[0]:
                self.sells.remove(o)
                self.rebuys.append([o[0] * (1 - self.s), o[1] * o[0]])
        for o in self.rebuys[:]:
            if bid < o[0]:
                self.rebuys.remove(o)
                got = o[1] / o[0]
                self.cycle_profit += (got - o[1] / (o[0] / (1 - self.s))) * o[0]
                self.coins += got
                self.cycles += 1
        if self.cash >= 5:                                  # نقد خامل (من إعادة سابقة) يعود أمر إعادة شراء
            self.rebuys.append([bid * (1 - self.s), self.cash])
            self.cash = 0.0
        # ملاحقة نزولاً: أوامر البيع البعيدة تقترب من السعر
        low = min((o[0] for o in self.sells), default=None)
        if low is not None and ask < low * (1 - self.s) ** 2:
            for _, q in self.sells:
                self.coins += q
            self.sells = []
        if calm and self.coins * p >= 5 and len(self.sells) < self.n:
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
