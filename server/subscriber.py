# -*- coding: utf-8 -*-
"""
subscriber.py — توزيع الأرباح التلقائي (المدير والمشتركون؛ الحجز 10% للمشتركين فقط)

كل ربح محقق جديد:
  • 10% تُحجز لاشتراك المشترك (تخرج من مال البوت وتبقى في حسابه جاهزة للدفع)
  • 90% حسب اختياره:
      AUTO    → 56% تكبّر الصفقات، 44% تُضاف لرأس مال الاحتياط
      CUSTOM  → نفس الفكرة بنسبة يحددها المستخدم (split% للتداول والباقي للاحتياط)
      GAP     → طبقات دعم تسد الفجوة بين الشبكة والاحتياط (إن لم توجد فجوة: AUTO)
      COLLECT → تخرج من مال البوت وتبقى في حسابه جاهزة للسحب
"""
import json
import logging
import os
from decimal import Decimal as D

log = logging.getLogger("subscriber")
FILE = "sub_profit.json"
HOLD = D("0.10")
TRADE_SHARE = D("0.56")
MODES = ("AUTO", "CUSTOM", "GAP", "COLLECT")
MIN_APPLY = D("1")          # لا نوزع أقل من 1$ (يتجمع)


class SubProfit:
    def __init__(self, engine, settings, save_settings_cb, hold=HOLD):
        self.e, self.s, self.save_settings, self.hold = engine, settings, save_settings_cb, D(str(hold))
        self.mode, self.held, self.ready, self.pending, self.mark = "AUTO", D(0), D(0), D(0), None
        self.split = TRADE_SHARE
        self.held_paid = D(0)
        if os.path.exists(FILE):
            with open(FILE, encoding="utf-8") as fh:
                d = json.load(fh)
            self.mode = d.get("mode", self.mode)
            self.split = D(d.get("split", str(TRADE_SHARE)))
            self.held, self.ready = D(d.get("held", "0")), D(d.get("ready", "0"))
            self.pending, self.held_paid = D(d.get("pending", "0")), D(d.get("held_paid", "0"))
            self.mark = D(d["mark"]) if d.get("mark") is not None else None

    def save(self):
        d = {"mode": self.mode, "split": str(self.split), "held": str(self.held), "ready": str(self.ready), "pending": str(self.pending),
             "held_paid": str(self.held_paid), "mark": str(self.mark) if self.mark is not None else None}
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, FILE)

    # ---------------- إخراج مال من البوت (يبقى في حساب المشترك) ----------------
    def _take_out(self, amt):
        amt = min(amt, max(D(0), self.e.fund))
        if amt > 0:
            self.e.fund -= amt
            self.e.fund_withdrawn += amt
        return amt

    def _apply(self, amt):
        """يوزع amt (من الصندوق) حسب الاختيار. يعيد الجزء الذي لم يُوزَّع بعد."""
        e = self.e
        amt = min(amt, max(D(0), e.fund))
        if amt < MIN_APPLY:
            return amt
        if self.mode == "COLLECT":
            self.ready += self._take_out(amt)
            return D(0)
        if self.mode == "GAP":
            grid_active, reserve_active = e.fund_state()
            if not grid_active and reserve_active and e.fund > 0:
                try:
                    pct = min(D(100), amt / e.fund * D(100))
                    before = e.fund
                    msg = e.fund_action("RESERVE", pct)
                    log.info("Sub GAP: %s", msg)
                    return max(D(0), amt - (before - e.fund))
                except Exception as ex:
                    log.info("Sub GAP fallback to AUTO: %s", ex)
        # AUTO / CUSTOM (أو GAP بلا فجوة)
        grid_active, _ = e.fund_state()
        share = self.split if self.mode == "CUSTOM" else TRADE_SHARE
        size = (amt * share).quantize(D("0.01"))
        res = amt - size
        left = D(0)
        if grid_active:
            e.capital_bonus += size
            e.fund -= size
            e.pending_respace = True
        else:
            left = size               # الشبكة نفدت: يبقى في الصندوق حتى تعود
        # الاحتياط: يُرفع رأس مال الاحتياط ويُحتسب كخارج من الصندوق حتى لا يُعدّ مرتين
        if res > 0:
            res = self._take_out(res)
            self.s.values["RESERVE_CAPITAL"] = float(D(str(self.s.values["RESERVE_CAPITAL"])) + res)
            self.save_settings()
        return left

    # ---------------- كل دقائق ----------------
    def tick(self):
        e = self.e
        if self.mode == "NONE":
            return
        real = D(e.realized)
        if self.mark is None:          # أول تشغيل: ما في الصندوق الآن يوزَّع حسب الاختيار، ثم نعدّ الأرباح الجديدة
            self.mark = real
            self.pending += max(D(0), e.fund)
            if self.pending >= MIN_APPLY:
                self.pending = self._apply(self.pending)
            self.save()
            return
        new = real - self.mark
        if new <= 0 and self.pending < MIN_APPLY:
            return
        if new > 0:
            self.mark = real
            if self.hold > 0:
                self.held += self._take_out((new * self.hold).quantize(D("0.0001")))
            self.pending += new * (1 - self.hold)
        if self.pending >= MIN_APPLY:
            self.pending = self._apply(self.pending)
        self.save()

    # ---------------- أوامر الهاتف / المدير ----------------
    def command(self, typ, p):
        if typ == "profit_mode":
            m = str(p.get("mode", "")).upper()
            if m not in MODES:
                raise ValueError("اختيار غير معروف")
            self.mode = m
            if m == "CUSTOM":
                self.split = max(D(0), min(D(1), D(str(p.get("split", 56))) / D(100)))
            self.save()
            pct = int(self.split * 100)
            return {"AUTO": "تلقائي: 56% تكبير الصفقات و44% للاحتياط",
                    "CUSTOM": f"أنت تحدد: {pct}% لرأس المال و{100 - pct}% للاحتياط",
                    "GAP": "سدّ الفجوة بين الشبكة والاحتياط", "COLLECT": "تُجمع أرباحك جانباً للسحب"}[m]
        if typ == "release_hold":
            amt = self.held
            if amt <= 0:
                raise ValueError("لا يوجد مبلغ محجوز")
            self.held = D(0)
            self.e.fund_withdrawn -= amt     # يعود لمال البوت
            self.e.fund += amt
            self.pending += amt
            self.pending = self._apply(self.pending)
            self.save()
            return f"أُلغي حجز {amt:.2f}$ وعاد للتداول (المستحق للاشتراك لم يتغير)"
        if typ == "hold_used":               # المدير: وصلت دفعة → ينقص المحجوز بقدرها
            amt = min(self.held, D(str(p.get("amount", 0))))
            self.held -= amt
            self.held_paid += amt
            self.save()
            return f"دُفع {amt:.2f}$ من المحجوز"
        if typ == "ready_reset":             # المشترك سحب أرباحه المجمّعة
            self.ready = D(0)
            self.save()
            return "صُفّر رصيد الأرباح الجاهزة"
        raise ValueError("أمر غير معروف")

    def snapshot(self):
        return {"mode": self.mode, "split": int(self.split * 100), "hold": float(self.hold), "held": float(self.held), "ready": float(self.ready), "pending": float(self.pending)}
