# -*- coding: utf-8 -*-
"""بحث رياضي للحزام: هل يوجد نظام سوق يكون فيه «بيع فوق السعر ثم إعادة الشراء تحته» ذا قيمة متوقعة موجبة؟

لكل نقطة زمنية (كل 15 دقيقة):
  أمر بيع عند a = c·(1+s). إن نُفّذ، ينتظر إعادة الشراء عند a·(1−s) (ربح +s)
  أو يُجبر على الإعادة إن صعد السعر إلى a·(1+f) (خسارة −f)، أو يُقيَّم بسعر السوق بعد 30 يوماً.
في مشي عشوائي (مارتينغال) القيمة المتوقعة = صفر تماماً (نظرية الإيقاف الاختياري / خراب المقامر):
  P(ربح) = f/(s+f).  أي ربح حقيقي يحتاج «ارتداداً» أقوى من العشوائي في نظام سوق يمكن رصده مسبقاً.
نقيس القيمة المتوقعة بالنقاط الأساسية (bp) مقسّمة حسب مؤشرات تُعرف لحظة القرار:
  ER60 (كفاءة الحركة)، VR (نسبة التباين: <1 ارتداد، >1 اتجاه)، الاتجاه عن متوسط 24 ساعة، التذبذب، البعد عن قمة 3 أيام.
"""
import os
import sys
import json
import numpy as np
from numba import njit

sys.path.insert(0, os.path.dirname(__file__))
from backtest import load_month, months  # noqa: E402


@njit(cache=True)
def outcomes(h, l, c, idx, s, f, fill_h, hold_h):
    n = len(c)
    res = np.full(len(idx), np.nan)
    kind = np.zeros(len(idx), np.int8)   # 0 لا تنفيذ، 1 ربح، 2 خسارة إجبارية، 3 تقييم بالسوق
    for k in range(len(idx)):
        t = idx[k]
        a = c[t] * (1 + s)
        j = -1
        for u in range(t + 1, min(n, t + fill_h)):
            if h[u] >= a:
                j = u
                break
        if j < 0:
            continue
        lo, hi = a * (1 - s), a * (1 + f)
        done = False
        for u in range(j + 1, min(n, j + hold_h)):
            win, loss = l[u] <= lo, h[u] >= hi
            if win and loss:          # نفس الدقيقة: نفترض الأسوأ
                res[k] = -f
                kind[k] = 2
                done = True
                break
            if win:
                res[k] = s
                kind[k] = 1
                done = True
                break
            if loss:
                res[k] = -f
                kind[k] = 2
                done = True
                break
        if not done:
            e = min(n - 1, j + hold_h - 1)
            res[k] = (a - c[e]) / a
            kind[k] = 3
    return res, kind


def features(c, idx):
    r = np.diff(np.log(c), prepend=np.log(c[0]))
    cs = np.cumsum(np.abs(np.diff(c, prepend=c[0])))
    out = {}
    er = np.full(len(idx), np.nan)
    vr = np.full(len(idx), np.nan)
    tr = np.full(len(idx), np.nan)
    vol = np.full(len(idx), np.nan)
    dd = np.full(len(idx), np.nan)
    ma = np.convolve(c, np.ones(1440) / 1440, mode="full")[:len(c)]
    for k, t in enumerate(idx):
        if t < 4320:
            continue
        path = cs[t] - cs[t - 60]
        er[k] = abs(c[t] - c[t - 60]) / path if path > 0 else 0
        w = r[t - 1440 + 1:t + 1]
        v1 = w.var()
        r15 = np.log(c[t - 1440 + 15:t + 1:15] / c[t - 1440:t + 1 - 15:15])
        vr[k] = r15.var() / (15 * v1) if v1 > 0 else 1
        tr[k] = c[t] / ma[t] - 1
        vol[k] = r[t - 59:t + 1].std()
        dd[k] = c[t] / c[t - 4320:t + 1].max() - 1
    out.update(er=er, vr=vr, trend=tr, vol=vol, dd=dd)
    return out


def main():
    start, end = sys.argv[1], sys.argv[2]
    rows = [row for m in months(start, end) for row in load_month("SOLUSDT", m)]
    a = np.array([[x[2], x[3], x[4]] for x in rows], dtype=np.float64)
    h, l, c = a[:, 0], a[:, 1], a[:, 2]
    print(f"minutes {len(c)}  price {c[0]:.2f} → {c[-1]:.2f}", flush=True)
    idx = np.arange(4320, len(c) - 1, 15)
    F = features(c, idx)
    report = {}
    for s in (0.0012, 0.002, 0.003, 0.005):
        for f in (0.01, 0.02, 0.03, 0.05):
            res, kind = outcomes(h, l, c, idx, s, f, 1440, 43200)
            m = ~np.isnan(res)
            ev = res[m].mean() * 1e4
            pw = (kind[m] == 1).mean()
            key = f"s{s*100:.2f}_f{f*100:.0f}"
            row = {"fills": int(m.sum()), "ev_bp": round(ev, 2), "p_win": round(pw, 4),
                   "p_rw": round(f / (s + f), 4), "forced": round((kind[m] == 2).mean(), 4)}
            # حسب المؤشرات (خُمسيات)
            for name, x in F.items():
                xm = x[m]
                ok = ~np.isnan(xm)
                q = np.nanquantile(xm[ok], [0.2, 0.4, 0.6, 0.8])
                b = np.digitize(xm[ok], q)
                rr = res[m][ok]
                row[name] = [[round(float(np.quantile(xm[ok], (i + 0.5) / 5)), 5), round(rr[b == i].mean() * 1e4, 2), int((b == i).sum())] for i in range(5)]
            # أفضل فلتر مركّب: VR منخفض + ER منخفض
            vr, er = F["vr"][m], F["er"][m]
            for vt in (0.8, 0.9):
                for et in (0.2, 0.3):
                    sel = (vr < vt) & (er < et)
                    if sel.sum() > 50:
                        row[f"vr<{vt}&er<{et}"] = [round(res[m][sel].mean() * 1e4, 2), int(sel.sum())]
            report[key] = row
            print(key, {k: v for k, v in row.items() if not isinstance(v, list)}, flush=True)
            for name, v in row.items():
                if isinstance(v, list):
                    print("   ", name, v, flush=True)
    os.makedirs("research_out", exist_ok=True)
    json.dump(report, open(f"research_out/belt_{start}_{end}.json", "w"), indent=1)


if __name__ == "__main__":
    main()
