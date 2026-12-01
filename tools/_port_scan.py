# 一次性：并发扫 192.168.1.0/24 的 27610，找出所有在监听的被控端
import concurrent.futures
import http.client
import json
import socket


def probe(ip):
    s = socket.socket()
    s.settimeout(1.5)
    try:
        t0 = __import__("time").time()
        if s.connect_ex((ip, 27610)) != 0:
            return None
        took = __import__("time").time() - t0
        s.close()
    except Exception:
        return None
    # 端口通，再问 /status 拿名字
    try:
        c = http.client.HTTPConnection(ip, 27610, timeout=3)
        c.request("GET", "/status")
        r = c.getresponse()
        b = r.read(400)
        c.close()
        d = json.loads(b.decode("utf-8", "replace"))
        return (ip, r.status, d.get("name"), d.get("build"), d.get("exe"),
                round(took, 2))
    except Exception as e:
        return (ip, "ERR", type(e).__name__, str(e)[:60], "", 0)


with concurrent.futures.ThreadPoolExecutor(64) as ex:
    futs = {ex.submit(probe, f"192.168.1.{i}"): i for i in range(1, 255)}
    for f in concurrent.futures.as_completed(futs):
        r = f.result()
        if r:
            print(r, flush=True)
print("scan done", flush=True)
