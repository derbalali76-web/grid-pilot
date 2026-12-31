import os, sys
sys.path.insert(0, "/opt/gridbot/server"); os.chdir("/opt/gridbot/server")
import manager as M
for uid in os.listdir("/opt/gridbot/users"):
    try:
        c = M.user_client(uid)
        print("BAL", uid[:6], "USDT", M.free_bal(c, "USDT"), "FDUSD", M.free_bal(c, "FDUSD"))
        for o in c.get_open_orders(symbol="FDUSDUSDT"):
            print("OPEN", o["side"], o["price"], o["origQty"], o["executedQty"], o["status"])
        for o in c.get_all_orders(symbol="FDUSDUSDT", limit=8):
            print("ORD", o["time"], o["side"], o["price"], o["origQty"], o["executedQty"], o["status"])
    except Exception as e:
        print("ERR", uid[:6], repr(e)[:300])
