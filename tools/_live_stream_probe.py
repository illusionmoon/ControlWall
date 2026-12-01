# -*- coding: utf-8 -*-
"""对运行中的真实被控端实测：各档流的真实 fps / 带宽 / 每帧大小 / RTT。

用法：python tools/_live_stream_probe.py [host[:port]]
不传参默认 127.0.0.1:27610（本机被控端）。
"""
import socket
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"
if "/" not in BASE:
    BASE = "http://" + BASE


def pull(path: str, seconds: float):
    url = f"{BASE}{path}"
    t0 = time.time()
    u = urllib.request.urlopen(url, timeout=10)
    ttfb = time.time() - t0
    n = 0
    total = 0
    buf = b""
    start = time.time()
    while time.time() - start < seconds:
        chunk = u.read(65536)
        if not chunk:
            break
        total += len(chunk)
        buf += chunk
        # 按 JPEG 帧头计数（boundary 里每帧都以 FFD8 开头）
        n += chunk.count(b"\xff\xd8\xff")
        if len(buf) > 1 << 22:
            buf = buf[-65536:]
    el = time.time() - start
    try:
        u.close()
    except Exception:
        pass
    return n, total, el, ttfb


def rtt(path: str = "/status", rounds: int = 15):
    ts = []
    for _ in range(rounds):
        t0 = time.time()
        try:
            urllib.request.urlopen(f"{BASE}{path}", timeout=3).read()
        except Exception as e:
            print(f"  RTT 失败: {e}")
            return None
        ts.append(time.time() - t0)
        time.sleep(0.03)
    ts.sort()
    return ts[len(ts) // 2] * 1000, ts[int(len(ts) * 0.95)] * 1000


def main() -> None:
    print(f"目标 {BASE}")
    cases = [
        ("墙格子档 fps=15 scale=0.35", "/stream?fps=15&scale=0.35"),
        ("控制窗档 fps=60 全尺寸", "/stream?fps=60"),
        ("墙格子档 fps=30 scale=0.5", "/stream?fps=30&scale=0.5"),
    ]
    for label, path in cases:
        try:
            n, total, el, ttfb = pull(path, 5.0)
        except Exception as e:
            print(f"[{label}] 失败: {e}")
            continue
        if n == 0:
            print(f"[{label}] 0 帧（流没通？）")
            continue
        print(f"[{label}] {n} 帧 / {el:.1f}s = {n/el:.1f} fps, "
              f"{total/el/1024:.0f} KB/s, 每帧 {total/n/1024:.0f} KB, "
              f"TTFB {ttfb*1000:.0f}ms")

    r = rtt()
    if r:
        print(f"HTTP RTT: 中位 {r[0]:.1f}ms  p95 {r[1]:.1f}ms")

    # 被控端自报的采集性能
    try:
        import json
        perf = json.loads(urllib.request.urlopen(f"{BASE}/perf", timeout=3).read())
        print(f"/perf: backend={perf.get('backend')} lap_ms={perf.get('lap_ms')} "
              f"grab_ms={perf.get('grab_ms')} encode_ms={perf.get('encode_ms')} "
              f"grab_none={perf.get('grab_none')} grab_err={perf.get('grab_err')} "
              f"clients={perf.get('stream_clients')} fps_req={perf.get('stream_client_fps')}")
    except Exception as e:
        print(f"/perf 读取失败: {e}")


if __name__ == "__main__":
    main()
