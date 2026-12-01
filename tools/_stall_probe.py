# -*- coding: utf-8 -*-
"""长时间 /stream 探针：每 N 秒统计一次收到的帧数，用来抓「画面卡住」发生在第几秒。

同时周期性取 /perf，看采集线程是否还活着、采集帧号是否还在涨。
用法：python tools/_stall_probe.py [host:port] [总秒数] [fps参数]
"""
import json
import os
import sys
import threading
import time
import urllib.request

for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"
TOTAL = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0
FPS = sys.argv[3] if len(sys.argv) > 3 else "60"
WIN = 5.0

_stop = time.time() + TOTAL
_frames = [0]
_lock = threading.Lock()


_fail = [0]


def poke():
    """持续 move：让画面一直有变化，同时把 agent 切到『操作中』档。"""
    i = 0
    while time.time() < _stop:
        i += 1
        x = 0.3 + 0.4 * ((i % 40) / 40.0)
        try:
            req = urllib.request.Request(
                f"http://{BASE}/input",
                data=json.dumps({"op": "move", "x": x, "y": 0.5}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=2).read()
        except Exception as e:
            _fail[0] += 1
            if _fail[0] <= 3:
                print(f"    [poke] /input 失败 {type(e).__name__} {e}")
        time.sleep(0.02)


def reader():
    url = f"http://{BASE}/stream?fps={FPS}" if FPS else f"http://{BASE}/stream"
    try:
        r = urllib.request.urlopen(url, timeout=5)
    except Exception as e:
        print(f"[stream] 连接失败 {type(e).__name__} {e}")
        return
    tail = b""
    try:
        while time.time() < _stop:
            b = r.read(65536)
            if not b:
                print("[stream] 流被关闭（read 返回空）")
                break
            data = tail + b
            n = data.count(b"\xff\xd8\xff")
            tail = data[-2:]
            with _lock:
                _frames[0] += n
    except Exception as e:
        print(f"[stream] 读异常 {type(e).__name__} {e}")
    finally:
        try:
            r.close()
        except Exception:
            pass


def poll_perf():
    while time.time() < _stop:
        try:
            r = urllib.request.urlopen(f"http://{BASE}/perf", timeout=2)
            d = json.loads(r.read().decode("utf-8", "replace"))
            print(f"    perf: {d}")
        except Exception as e:
            print(f"    perf ERR {type(e).__name__} {e}")
        time.sleep(WIN)


print(f"探针目标 {BASE}  fps={FPS}  时长 {TOTAL}s  窗口 {WIN}s")
threading.Thread(target=poke, daemon=True).start()
threading.Thread(target=poll_perf, daemon=True).start()

t0 = time.time()
last = t0
prev = 0
while time.time() < _stop:
    time.sleep(WIN)
    now = time.time()
    with _lock:
        cur = _frames[0]
    got = cur - prev
    prev = cur
    dt = now - last
    last = now
    fps = got / dt if dt > 0 else 0
    flag = "  <<< 卡住！" if got == 0 else ""
    print(f"[{now - t0:5.1f}s] 本窗口 {got:4d} 帧 => {fps:5.1f} fps"
          f"   (累计 {cur})  poke失败 {_fail[0]}{flag}")

print(f"结束：总帧数 {_frames[0]}  平均 {_frames[0] / (time.time() - t0):.1f} fps")
