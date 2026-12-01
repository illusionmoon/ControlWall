# -*- coding: utf-8 -*-
"""分场景实测「每条连接真正收到多少 fps」——量化"低且不稳定"。

不走 Qt，纯网络层收 /stream，按秒统计帧数，输出每路的
min / p50 / max / 平均，抖动大小一眼可见。

用法：
    python tools/_fps_scene.py                 # 场景B：1 控制窗(60fps) + 7 墙格子
    python tools/_fps_scene.py wall            # 场景A：8 个墙格子(8fps,半尺寸)
    python tools/_fps_scene.py solo            # 场景C：只开 1 个控制窗(60fps 全尺寸)
    python tools/_fps_scene.py wall 20 127.0.0.1:27610
"""
from __future__ import annotations

import os
import statistics
import sys
import threading
import time
import urllib.request

for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(_k, None)
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

SCENE = sys.argv[1] if len(sys.argv) > 1 else "mixed"
DUR = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
BASE = sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1:27610"

if SCENE == "wall":
    ROUTES = [("墙格%d" % (i + 1), f"http://{BASE}/stream?fps=15&scale=0.35")
              for i in range(8)]
elif SCENE == "solo":
    ROUTES = [("控制窗", f"http://{BASE}/stream?fps=60")]
else:
    ROUTES = [("控制窗", f"http://{BASE}/stream?fps=60")] + \
             [("墙格%d" % (i + 1), f"http://{BASE}/stream?fps=15&scale=0.35")
              for i in range(7)]


def reader(name: str, url: str, out: dict) -> None:
    counts: list[int] = []
    try:
        r = urllib.request.urlopen(urllib.request.Request(url), timeout=15)
    except Exception as e:
        out[name] = ("ERR", str(e))
        return
    buf = b""
    n = 0
    t_end = time.time() + DUR
    t_next = time.time() + 1.0
    try:
        while time.time() < t_end:
            chunk = r.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                i = buf.find(b"\xff\xd8\xff")
                if i < 0:
                    break
                j = buf.find(b"\xff\xd9", i + 3)
                if j < 0:
                    break
                n += 1
                buf = buf[j + 2:]
            now = time.time()
            if now >= t_next:
                counts.append(n)
                n = 0
                t_next = now + 1.0
    except Exception as e:
        out[name] = ("ERR", str(e))
        return
    try:
        r.close()
    except Exception:
        pass
    out[name] = ("OK", counts)


out: dict = {}
ths = []
for name, url in ROUTES:
    t = threading.Thread(target=reader, args=(name, url, out), daemon=True)
    t.start()
    ths.append(t)
for t in ths:
    t.join()

print(f"\n场景 {SCENE}（{len(ROUTES)} 路 / {DUR:.0f}s，对 {BASE}）")
print(f"{'连接':<8}{'平均fps':>9}{'最低':>7}{'中位':>7}{'最高':>7}{'抖动(std)':>11}   每秒帧数序列")
print("-" * 100)
for name, _ in ROUTES:
    st, counts = out.get(name, ("ERR", []))
    if st != "OK":
        print(f"{name:<8}{'失败: ' + str(counts)[:60]}")
        continue
    c = [x for x in counts if True]
    avg = sum(c) / max(1, len(c))
    sd = statistics.pstdev(c) if len(c) > 1 else 0.0
    s = sorted(c)
    print(f"{name:<8}{avg:9.1f}{min(c) if c else 0:7d}"
          f"{s[len(s)//2] if s else 0:7d}{max(c) if c else 0:7d}{sd:11.1f}   {c}")
