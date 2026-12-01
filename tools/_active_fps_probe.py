# -*- coding: utf-8 -*-
"""受控实验：屏幕有变化时，各档流的真实 fps，以及拉流同时的输入 RTT。

判据（都能失败）：
  1. 变化期间 fps=60 全尺寸应接近 60fps，若只有个位数 = 采集/推流跟不上
  2. 空闲 RTT vs 拉流中 RTT —— 若拉流时 RTT 翻 10 倍 = 推流饿死输入路径
  3. lap_ms 在变化期应降到 <10ms，若仍 ~68ms = 采集循环自身有固定睡眠
"""
import json
import subprocess
import sys
import threading
import time
import urllib.request

BASE = "http://127.0.0.1:27610"
PY = sys.executable

stop = threading.Event()


def change_source():
    """移动鼠标制造真实屏幕变化（照抄 _fault_e2e_test 的做法）。"""
    import ctypes
    user32 = ctypes.windll.user32
    w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    i = 0
    while not stop.is_set():
        x = 100 + (i * 37) % (w - 200)
        y = 100 + (i * 23) % (h - 200)
        user32.SetCursorPos(x, y)
        i += 1
        time.sleep(0.03)


def pull_stream(path: str, seconds: float, result: dict):
    try:
        u = urllib.request.urlopen(f"{BASE}{path}", timeout=10)
        n = total = 0
        start = time.time()
        while time.time() - start < seconds:
            chunk = u.read(65536)
            if not chunk:
                break
            total += len(chunk)
            n += chunk.count(b"\xff\xd8\xff")
        result["fps"] = n / seconds
        result["kbps"] = total / seconds / 1024
        result["per_frame"] = total / max(1, n) / 1024
        try:
            u.close()
        except Exception:
            pass
    except Exception as e:
        result["err"] = str(e)


def rtt_while(seconds: float, result: dict):
    ts = []
    start = time.time()
    while time.time() - start < seconds:
        t0 = time.time()
        try:
            urllib.request.urlopen(f"{BASE}/status", timeout=3).read()
        except Exception:
            pass
        ts.append(time.time() - t0)
        time.sleep(0.02)
    ts.sort()
    result["rtt_med"] = ts[len(ts) // 2] * 1000
    result["rtt_p95"] = ts[int(len(ts) * 0.95)] * 1000


def perf():
    return json.loads(urllib.request.urlopen(f"{BASE}/perf", timeout=3).read())


def main() -> None:
    th = threading.Thread(target=change_source, daemon=True)
    th.start()
    time.sleep(1.0)          # 让变化先跑起来

    for label, path in [("控制窗档 fps=60 全尺寸", "/stream?fps=60"),
                        ("墙格档 fps=15 scale=0.35", "/stream?fps=15&scale=0.35")]:
        res, rt = {}, {}
        t1 = threading.Thread(target=pull_stream, args=(path, 6.0, res))
        t2 = threading.Thread(target=rtt_while, args=(6.0, rt))
        t1.start(); t2.start(); t1.join(); t2.join()
        p = perf()
        print(f"[变化中 {label}] {res.get('fps', 0):.1f} fps, "
              f"{res.get('kbps', 0):.0f} KB/s, 每帧 {res.get('per_frame', 0):.0f} KB | "
              f"RTT 中位 {rt.get('rtt_med', 0):.1f}ms p95 {rt.get('rtt_p95', 0):.1f}ms | "
              f"lap_ms={p.get('lap_ms')} grab={p.get('grab_ms')} "
              f"enc={p.get('encode_ms')} none={p.get('grab_none')}")

    stop.set()
    time.sleep(0.5)
    # 空闲 RTT 基线
    rt = {}
    rtt_while(3.0, rt)
    print(f"[空闲] RTT 中位 {rt['rtt_med']:.1f}ms p95 {rt['rtt_p95']:.1f}ms")


if __name__ == "__main__":
    main()
