# -*- coding: utf-8 -*-
"""ControlWall 全链路延迟实测（ms 级分辨率）。

分段测量，最后给出端到端闭环数字：
  1) TCP 建连
  2) POST /input 短连接 RTT（GUI 当前用法：urllib，每次新建连接）
  3) POST /input keep-alive RTT（复用连接后的理论下限）
  4) 输入闭环：发出 move 指令 -> 被控端光标真的动  （真实"手感"延迟）
  5) 服务端单帧成本：GDI 截屏 / JPEG 编码
  6) /snapshot 端到端（请求 -> 收完 JPEG）
  7) /stream 实际帧间隔（服务端推送节奏）

用法：python tools/_latency_bench.py [host] [port]
注意：会真实移动本机鼠标做闭环测量，测完会放回原位。
"""
from __future__ import annotations

import os
import ctypes
import http.client

# 系统代理会污染本机测量（127.0.0.1 也走代理）——必须显式关掉
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ["no_proxy"] = "*"
import io
import json
import socket
import urllib.request

urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))
import statistics as st
import sys
import threading
import time
import urllib.request

HOST = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 27610
N = 100

try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass


def pct(a, p):
    if not a:
        return 0.0
    s = sorted(a)
    i = min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))
    return s[i]


def line(name, vals, unit="ms"):
    if not vals:
        print(f"{name:<34} —")
        return
    print(f"{name:<34} avg {st.mean(vals):7.2f}  p50 {pct(vals,50):7.2f}  "
          f"p95 {pct(vals,95):7.2f}  max {max(vals):7.2f}  {unit}")


print(f"== ControlWall 延迟实测  目标 {HOST}:{PORT}  ({N} 次/项) ==\n")

# ---------------------------------------------------------------- 1 TCP 建连
conn_ms = []
for _ in range(N):
    t0 = time.perf_counter()
    s = socket.create_connection((HOST, PORT), timeout=1)
    conn_ms.append((time.perf_counter() - t0) * 1000)
    s.close()
line("1 TCP 建连（三次握手）", conn_ms)

# ---------------------------------------------------------------- 2 短连接 POST
body = json.dumps({"op": "move", "x": 0.5, "y": 0.5}).encode()
short_ms = []
for _ in range(N):
    t0 = time.perf_counter()
    req = urllib.request.Request(f"http://{HOST}:{PORT}/input", data=body,
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=2).read()
    short_ms.append((time.perf_counter() - t0) * 1000)
line("2 POST /input 短连接（GUI 现状）", short_ms)

# ---------------------------------------------------------------- 3 keep-alive
ka = http.client.HTTPConnection(HOST, PORT, timeout=2)
ka_ms = []
for _ in range(N):
    t0 = time.perf_counter()
    ka.request("POST", "/input", body=body,
               headers={"Content-Type": "application/json",
                        "Connection": "keep-alive"})
    ka.getresponse().read()
    ka_ms.append((time.perf_counter() - t0) * 1000)
ka.close()
line("3 POST /input keep-alive（复用）", ka_ms)

# ---------------------------------------------------------------- 4 输入闭环
Pt = ctypes.wintypes.POINT if hasattr(ctypes, "wintypes") else None


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor():
    p = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


try:
    from PIL import ImageGrab
    import ctypes.windll
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
except Exception:
    sw, sh = 1920, 1080

start = cursor()
targets = [(0.20, 0.20), (0.80, 0.80)]
loop_ms, loop_ka_ms = [], []

def move_abs(x, y, conn=None):
    b = json.dumps({"op": "move", "x": x, "y": y}).encode()
    if conn is None:
        urllib.request.urlopen(urllib.request.Request(
            f"http://{HOST}:{PORT}/input", data=b,
            headers={"Content-Type": "application/json"}), timeout=2).read()
    else:
        conn.request("POST", "/input", body=b,
                     headers={"Content-Type": "application/json"})
        conn.getresponse().read()


def wait_cursor(px, py, t0, limit=0.5):
    while time.perf_counter() - t0 < limit:
        cx, cy = cursor()
        if abs(cx - px) <= 2 and abs(cy - py) <= 2:
            return True
        time.sleep(0)
    return False


# 预热：先让鼠标停到 0.20/0.20，避免首帧把"从静止启动"算进去
move_abs(0.20, 0.20)
time.sleep(0.2)

ka2 = http.client.HTTPConnection(HOST, PORT, timeout=2)
for i in range(40):
    tx, ty = targets[i % 2]
    px, py = int(tx * sw), int(ty * sh)
    # 短连接闭环
    t0 = time.perf_counter()
    move_abs(tx, ty)
    wait_cursor(px, py, t0)
    loop_ms.append((time.perf_counter() - t0) * 1000)
    time.sleep(0.05)
    # keep-alive 闭环
    t0 = time.perf_counter()
    move_abs(tx, ty, ka2)
    wait_cursor(px, py, t0)
    loop_ka_ms.append((time.perf_counter() - t0) * 1000)
    time.sleep(0.05)
ka2.close()

# 鼠标归位
urllib.request.urlopen(urllib.request.Request(
    f"http://{HOST}:{PORT}/input",
    data=json.dumps({"op": "move", "x": start[0] / max(1, sw),
                     "y": start[1] / max(1, sh)}).encode(),
    headers={"Content-Type": "application/json"}), timeout=2).read()

line("4 输入闭环 指令->光标真动(短连接)", loop_ms)
line("  输入闭环 指令->光标真动(keep-alive)", loop_ka_ms)

# ---------------------------------------------------------------- 5 单帧成本
try:
    info = json.loads(urllib.request.urlopen(
        f"http://{HOST}:{PORT}/info", timeout=2).read().decode())
    print(f"\n  [agent 当前采集后端] {info.get('backend')} —— {info.get('backend_note')}")
    print(f"  [agent 帧率配置]     空闲 {info.get('fps')}fps / 操作中 {info.get('active_fps')}fps")
except Exception:
    pass

# 以下 GDI/JPEG 数字是“本机单帧成本参考”，只有 agent 回退到 gdi 后端时才计入端到端
print("\n  -- 参考：若回退到 GDI 后端，单帧成本如下 --")
try:
    from PIL import ImageGrab
    grab_ms, enc_ms, size = [], [], []
    for _ in range(30):
        t0 = time.perf_counter()
        img = ImageGrab.grab(all_screens=True)
        grab_ms.append((time.perf_counter() - t0) * 1000)
        if 0.6 != 1.0:
            img = img.resize((int(img.width * 0.6), int(img.height * 0.6)))
        t0 = time.perf_counter()
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=60)
        enc_ms.append((time.perf_counter() - t0) * 1000)
        size.append(len(buf.getvalue()) / 1024)
    line("5 GDI 截屏 ImageGrab", grab_ms)
    line("  JPEG 编码 q60/0.6x", enc_ms)
    print(f"  单帧大小                          avg {st.mean(size):7.1f} KB")
    print(f"  => 服务端单帧总成本               {st.mean(grab_ms)+st.mean(enc_ms):7.2f} ms"
          f"  => 理论上限 {1000/(st.mean(grab_ms)+st.mean(enc_ms)):.1f} fps")
except Exception as e:
    print("5 截屏/编码测量跳过：", e)

# ---------------------------------------------------------------- 6 snapshot
snap_ms = []
for _ in range(30):
    t0 = time.perf_counter()
    urllib.request.urlopen(f"http://{HOST}:{PORT}/snapshot", timeout=2).read()
    snap_ms.append((time.perf_counter() - t0) * 1000)
line("6 /snapshot 端到端", snap_ms)

# ---------------------------------------------------------------- 7 stream 帧间隔
def _stream_fps(label, keep_busy):
    """测 /stream 帧间隔；keep_busy=True 时并发发 move 模拟“有人正在操作”。"""
    stop = threading.Event()

    def pinger():
        c = http.client.HTTPConnection(HOST, PORT, timeout=2)
        while not stop.is_set():
            try:
                c.request("POST", "/input",
                          body=json.dumps({"op": "move", "x": 0.5, "y": 0.5}).encode(),
                          headers={"Content-Type": "application/json"})
                c.getresponse().read()
            except Exception:
                pass
            time.sleep(0.05)

    if keep_busy:
        threading.Thread(target=pinger, daemon=True).start()
    time.sleep(1.0)
    r = urllib.request.urlopen(f"http://{HOST}:{PORT}/stream", timeout=3)
    times, t_end, buf = [], time.perf_counter() + 3.0, b""
    while time.perf_counter() < t_end:
        chunk = r.read(65536)
        if not chunk:
            break
        buf += chunk
        while True:
            i = buf.find(b"--camerawall")
            j = buf.find(b"--camerawall", i + 12)
            if i < 0 or j < 0:
                break
            times.append(time.perf_counter())
            buf = buf[j:]
    stop.set()
    r.close()
    gaps = [(times[k + 1] - times[k]) * 1000 for k in range(len(times) - 1)]
    line(label, gaps)
    if gaps:
        print(f"  => 实测推送帧率                   {1000/st.mean(gaps):7.1f} fps")


_stream_fps("7 /stream 帧间隔（空闲档）", False)
_stream_fps("8 /stream 帧间隔（操作中档）", True)

print("\n== 完 ==")
