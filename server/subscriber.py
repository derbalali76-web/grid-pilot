# -*- coding: utf-8 -*-
"""
subscriber.py — توزيع الأرباح التلقائي (المدير والمشتركون؛ الحجز 10% للمشتركين فقط)

كل ربح محقق جديد:
  • 10% تُحجز لاشتراك المشترك (تخرج من مال البوت وتبقى في حسابه جاهزة للدفع)
  • 90% حسب اختياره:
      AUTO    → 56% تكبّر الصفقات، 44% تُضاف لرأس مال الاحتياط
      CUSTOM  → نفس الفكرة بنسبة يحددها المستخدم (split% للتداول والباقي للاحتياط)
      COLLECT → (الافتراضي) تخرج من مال البوت وتبقى في حسابه جاهزة للسحب
      GAP     → الأرباح المجمّعة والجديدة تُستعمل حسب حالة السوق:
                  الأساسية تعمل        → تبقى مجمّعة (وتُسترجع طبقات الدعم إن وُجدت)
                  الأساسية نفدت والاحتياط لم يبدأ → طبقات تسد الفجوة بينهما
                  نفد الاثنان           → دعم ثانٍ تحت الاحتياط بالمتاح (طبقات ≥25$، حتى 10 ثم حتى 25)
"""
import json
import logging
import os
from decimal import Decimal as D

log = logging.getLogger("subscriber")
FILE = "sub_profit.json"
HOLD = D("0")       # لا حجز من الأرباح: الأجرة صارت ثابتة 20$
TRADE_SHARE = D("0.56")
MODES = ("AUTO", "CUSTOM", "GAP", "COLLECT")
MIN_APPLY = D("1")          # لا نوزع أقل من 1$ (يتجمع)


class SubProfit:
    def __init__(self, engine, settings, save_settings_cb, hold=HOLD, path=FILE):
        self.e, self.s, self.save_settings, self.hold = engine, settings, save_settings_cb, D(str(hold))
        self.mode, self.held, self.ready, self.pending, self.mark = "COLLECT", D(0), D(0), D(0), None
        self.split, self.path, self.last_respace = TRADE_SHARE, path, 0.0
        self.held_paid = D(0)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            self.mode = d.get("mode", self.mode)
            if self.mode == "NONE":
                self.mode = "COLLECT"
            self.split = D(d.get("split", str(TRADE_SHARE)))
            self.held, self.ready = D(d.get("held", "0")), D(d.get("ready", "0"))
            self.pending, self.held_paid = D(d.get("pending", "0")), D(d.get("held_paid", "0"))
            self.mark = D(d["mark"]) if d.get("mark") is not None else None

    def save(self):
        d = {"mode": self.mode, "split": str(self.split), "held": str(self.held), "ready": str(self.ready), "pending": str(self.pending),
             "held_paid": str(self.held_paid), "mark": str(self.mark) if self.mark is not None else None}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        os.replace(tmp, self.path)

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
        # AUTO / CUSTOM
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
            vals = getattr(self.s, "values", None)
            if isinstance(vals, dict):
                vals["RESERVE_CAPITAL"] = float(D(str(vals["RESERVE_CAPITAL"])) + res)
            else:
                setattr(self.s, "RESERVE_CAPITAL", float(D(str(self.s.RESERVE_CAPITAL)) + res))
            self.save_settings()
        return left

    # ---------------- سدّ الفجوة / الدعم الثاني ----------------
    def _gap_tick(self, now):
        e = self.e
        phase = e.support_phase()
        if phase == "MAIN":
            if any(t.funded and t.kind == "BOTTOM" and not t.recall for t in e.trades):
                back = e.recall_support()
                log.info("Main grid back: support recalled (%.2f$ back)", back)
            amt = max(D(0), e.fund)     # الأرباح + مال الدعم المسترجع → الأرباح المجمّعة
            if amt > 0:
                self.ready += self._take_out(amt)
            self.pending = D(0)
            return
        if self.ready > 0:              # الأساسية نفدت: الأرباح المجمّعة تعود للعمل
            e.fund += self.ready
            e.fund_withdrawn -= self.ready
            self.ready = D(0)
        self.pending = D(0)
        if e.fund >= e.SUP2_MIN and not e.crash_hold():
            if phase == "GAP":
                gap_layers = [t for t in e.trades if t.funded and t.kind == "BOTTOM" and not t.sup2 and not t.recall]
                if not gap_layers:
                    try:
                        log.info("GAP: %s", e.fund_action("RESERVE", 100))
                    except Exception as ex:
                        log.info("GAP skipped: %s", ex)
            elif phase == "SUP2":
                e.sup2_add(e.fund)
        if now - self.last_respace >= 600:
            self.last_respace = now
            e.sup2_respace()

    # ---------------- كل دقائق ----------------
    def tick(self, now=None):
        import time as _t
        now = now if now is not None else _t.time()
        e = self.e
        real = D(e.realized)
        if self.mark is None:          # أول تشغيل: ما في الصندوق الآن يوزَّع حسب الاختيار، ثم نعدّ الأرباح الجديدة
            self.mark = real
            self.pending += max(D(0), e.fund)
            if self.mode == "GAP":
                self._gap_tick(now)
            elif self.pending >= MIN_APPLY:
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
        if self.mode == "GAP":
            self._gap_tick(now)
        elif self.pending >= MIN_APPLY:
            self.pending = self._apply(self.pending)
        self.save()

    # ---------------- أوامر الهاتف / المدير ----------------
    def command(self, typ, p):
        if typ == "profit_mode":
            m = str(p.get("mode", "")).upper()
            if m not in MODES:
                raise ValueError("اختيار غير معروف")
            if self.mode == "GAP" and m != "GAP":
                self.e.recall_support()
            self.mode = m
            if m == "CUSTOM":
                self.split = max(D(0), min(D(1), D(str(p.get("split", 56))) / D(100)))
            self.save()
            pct = int(self.split * 100)
            return {"AUTO": "تلقائي: 56% تكبير الصفقات و44% للاحتياط",
                    "CUSTOM": f"أنت تحدد: {pct}% لرأس المال و{100 - pct}% للاحتياط",
                    "GAP": "سدّ الفجوة: تُستعمل الأرباح المجمّعة حين تنفد الشبكة", "COLLECT": "تُجمع أرباحك جانباً للسحب"}[m]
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
        if typ == "use_ready":               # إعادة الأرباح المجمّعة للتداول حسب الاختيار (تلقائي / أنا أحدد)
            m = str(p.get("mode", self.mode)).upper()
            if m not in ("AUTO", "CUSTOM"):
                raise ValueError("اختر «تلقائي» أو «أنا أحدد» أولاً")
            if self.ready <= 0:
                raise ValueError("لا توجد أرباح مجمّعة")
            self.mode = m
            if m == "CUSTOM" and p.get("split") is not None:
                self.split = max(D(0), min(D(1), D(str(p.get("split"))) / D(100)))
            amt = self.ready
            try:                              # التحقق أن المبلغ ما زال في الرصيد الحر (لم يُسحب من Binance)
                free = D(self.e.ex.free_quote(self.e.f)) - max(D(0), self.e.fund) - self.held
                amt = max(D(0), min(amt, free))
            except Exception as ex:
                log.warning("use_ready balance check failed: %s", ex)
                raise ValueError("تعذّر التحقق من رصيدك على Binance — حاول لاحقاً")
            amt = amt.quantize(D("0.01"), rounding="ROUND_DOWN")
            if amt < MIN_APPLY:
                raise ValueError("الأرباح المجمّعة غير موجودة في رصيدك الحر على Binance (ربما سحبتها)")
            self.ready -= amt
            self.e.fund += amt
            self.e.fund_withdrawn -= amt
            self.pending += amt
            self.pending = self._apply(self.pending)
            self.save()
            part = "" if self.ready <= 0 else f" (المتبقي غير الموجود في رصيدك: {self.ready:.2f}$)"
            return f"أُضيف {amt:.2f}$ من الأرباح المجمّعة للتداول{part}"
        if typ == "ready_reset":             # المشترك سحب أرباحه المجمّعة
            self.ready = D(0)
            self.save()
            return "صُفّر رصيد الأرباح الجاهزة"
        raise ValueError("أمر غير معروف")

    def snapshot(self):
        return {"mode": self.mode, "split": int(self.split * 100), "hold": float(self.hold), "held": float(self.held), "ready": float(self.ready), "pending": float(self.pending)}
