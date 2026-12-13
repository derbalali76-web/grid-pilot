# -*- coding: utf-8 -*-
"""يجمع نتائج كل الإعدادات في ملف واحد مع منحنيات يومية مختصرة."""
import glob, json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
src = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "out")
sym = sys.argv[2] if len(sys.argv) > 2 else "SOLUSDT"
dest = os.path.join(HERE, "results", f"results_{sym}.json")
prev = json.load(open(dest, encoding="utf-8")) if os.path.exists(dest) else {"results": []}
out = {"generated": None, "results": []}
for f in sorted(glob.glob(os.path.join(src, "**", "result_*.json"), recursive=True)):
    r = json.load(open(f, encoding="utf-8"))
    daily, last_day = [], None
    for row in r.pop("series"):
        d = row[0] // 86400
        if d != last_day:
            daily.append(row); last_day = d
    r["daily"] = daily
    out["results"].append(r)
import datetime
out["generated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
new = {r["config"] for r in out["results"]}
out["results"] = [r for r in prev["results"] if r["config"] not in new] + out["results"]
out["results"].sort(key=lambda r: r["config"])
json.dump(out, open(dest, "w", encoding="utf-8"), ensure_ascii=False)
for r in out["results"]:
    print(f"{r['config']}: return {r['return_pct']}% | buy&hold {r['buy_hold_pct']}% | maxDD {r['max_drawdown_pct']}% "
          f"| cycles/day {r['cycles_per_day']} | stuck time {r['stuck_time_pct']}% | final stuck {r['final_stuck']}")
