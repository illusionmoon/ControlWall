# -*- coding: utf-8 -*-
"""实测 /stream 的实际帧间隔：对比「不带 fps 参数」和「带 ?fps=60」。

用法：python tools/_fps_probe.py [host:port]
"""
import os
import sys
import time
import urllib.request

for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"


def poke(stop_at):
    """持续发 move 指令：① 让画面有变化（dxcam 屏幕不变就不产帧，测不出上限）
    ② 把 agent 切到"操作中"档。"""
    import json
    import urllib.request as u2
    i = 0
    while time.time() < stop_at:
        i += 1
        x = 0.3 + 0.4 * ((i % 40) / 40.0)
        try:
            req = u2.Request(f"http://{BASE}/input",
                             data=json.dumps({"op": "move", "x": x,
                                              "y": 0.5}).encode(),
                             headers={"Content-Type": "application/json"})
            u2.urlopen(req, timeout=2).read()
        except Exception:
            pass
        time.sleep(0.02)


def measure(path, seconds=4.0, active=False):
    """固定时长内数帧：帧数 / 时长 = 实测 fps（比"逐帧间隔"稳，不受批量到达影响）。"""
    import threading
    if active:
        threading.Thread(target=poke, args=(time.time() + seconds + 0.5,),
                         daemon=True).start()
        time.sleep(0.4)
    try:
        r = urllib.request.urlopen(f"http://{BASE}{path}", timeout=5)
    except Exception as e:
        return None, f"ERR {type(e).__name__} {e}"
    for attr in ("_sock",):
        try:
            getattr(r.fp, attr).settimeout(seconds + 3)      # type: ignore[attr-defined]
            break
        except Exception:
            pass
    frames = 0
    tail = b""
    t0 = time.time()
    try:
        while time.time() - t0 < seconds:
            b = r.read(65536)
            if not b:
                break
            data = tail + b
            frames += data.count(b"\xff\xd8\xff")
            tail = data[-2:]
    except Exception:
        pass
    dt = time.time() - t0
    try:
        r.close()
    except Exception:
        pass
    if frames < 3:
        return None, f"只收到 {frames} 帧"
    return (frames, dt), None


for label, path in (("墙格子（无参数，操作中）", "/stream"),
                    ("控制窗（?fps=60）", "/stream?fps=60")):
    r, err = measure(path, active=True)
    if err:
        print(f"{label:26s} -> {err}")
    else:
        n, dt = r
        print(f"{label:26s} -> {dt:.1f}s 内 {n} 帧 "
              f"=> 约 {n / dt:5.1f} fps（帧间隔 ~{dt / n * 1000:.1f} ms）")
