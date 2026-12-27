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
