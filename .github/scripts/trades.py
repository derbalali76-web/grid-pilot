import json
d = json.load(open('/opt/gridbot/server/state_SOLFDUSD_live.json'))
for t in sorted(d['trades'], key=lambda t: -float(t['buy_price'])):
    f = ''.join(c for c, k in (('F', 'funded'), ('B', 'bridge'), ('S', 'sup2'), ('R', 'recall')) if t.get(k))
    print(t['id'], t['kind'], t['status'], t['buy_price'][:7], t['sell_price'][:7], t['order_value'][:6], t['qty'][:6], f)
print({k: d.get(k) for k in ('dyn_step', 'dyn_sell_step')})
u = d.get('upbelt') or {}
print('UPBELT', {k: (round(v, 4) if isinstance(v, float) else v) for k, v in u.items() if k not in ('sells', 'rebuys')})
print('UB sells', [[round(a, 3), round(b, 3)] for a, b in u.get('sells', [])])
print('UB rebuys', [[round(a, 3), round(b, 2)] for a, b in u.get('rebuys', [])])
import time as _t
print('KEYS', [k for k in d.keys()][:60])
for k in ('started_at', 'start_time', 'created_at', 'realized', 'cycles', 'day_start_realized'):
    if k in d: print('K', k, d[k])
h = d.get('history') or []
if h: print('HIST0', h[0] if not isinstance(h[0], dict) else {k: h[0][k] for k in list(h[0])[:6]}, 'len', len(h))
dl = d.get('daily_log') or []
print('DAILY', dl[-10:] if isinstance(dl, list) else dl)
try:
    so = json.load(open('/opt/gridbot/server/settings_override.json'))
    print('CAP', {k: so.get(k) for k in ('ACTIVE_CAPITAL', 'RESERVE_CAPITAL')})
except Exception as e:
    print('CAP err', e)
from collections import Counter
print('KINDS', Counter((t['kind'], t['status']) for t in d['trades']))
print('FUND', {k: d.get(k) for k in ('fund', 'capital_bonus', 'fund_withdrawn')})
