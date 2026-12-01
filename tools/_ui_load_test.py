# -*- coding: utf-8 -*-
"""主控端 UI 负载实测：/stream 的数据是在**主线程**里切包的（view._on_data），
对端 60fps × 每帧 ~100KB，主线程被 readAll + bytearray 拼接 + find 扫描吃满
=> 屏幕墙和控制窗口一起卡住（它们共用 MjpegView，都在主线程）。

本脚本量化这件事：
  - frames：20 秒内真正解码显示出来的帧数
  - timer 抖动：10ms 的定时器实测回调间隔，间隔越大 = 主线程被阻塞越久
用法：python tools/_ui_load_test.py [路数] [秒数]
"""
import json
import os
import sys
import threading
import time
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer                    # noqa: E402
from PySide6.QtWidgets import QApplication           # noqa: E402

from gui.view import MjpegView                       # noqa: E402

ROUTES = int(sys.argv[1]) if len(sys.argv) > 1 else 1
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
BASE = sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1:27610"

frames = [0] * 64
on_data_ms = [0.0]
on_data_n = [0]


class Probe(MjpegView):
    def __init__(self, idx: int):
        super().__init__()
        self.idx = idx

    def _on_decoded(self, img):
        frames[self.idx] += 1
        super()._on_decoded(img)

    def _on_data(self):
        t = time.perf_counter()
        super()._on_data()
        on_data_ms[0] += (time.perf_counter() - t) * 1000
        on_data_n[0] += 1


def poke():
    """让画面**持续变化** —— 否则测出来的不是链路能力，是"桌面多久变一次"。

    ⛔ 踩过的坑：dxcam 的 grab() 在屏幕没变化时返回 None（Desktop Duplication
       没有新帧就是没有），静止桌面上 /perf 的 frames 每秒只涨 1~4，
       看起来像"帧率只有 2fps"，其实是被测对象根本没画面可出。
    这里持续移动被控端光标制造变化，同时也把 agent 切到『有人操作』档。
    """
    i = 0
    while True:
        i += 1
        x = 0.30 + 0.40 * ((i % 60) / 60.0)
        y = 0.30 + 0.30 * ((i % 37) / 37.0)
        try:
            req = urllib.request.Request(
                f"http://{BASE}/input",
                data=json.dumps({"op": "move", "x": x, "y": y}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=2).read()
        except Exception:
            pass
        time.sleep(0.02)


threading.Thread(target=poke, daemon=True).start()

app = QApplication([])
views = []
for i in range(ROUTES):
    v = Probe(i)
    v.resize(480, 270)
    views.append(v)
    # 第 0 路 = 控制窗口（全分辨率 60fps），其余 = 屏幕墙格子（15fps + 按格子缩放）
    v.start(f"http://{BASE}/stream"
            + ("?fps=60" if i == 0 else "?fps=15&scale=0.35"))
    # 真实用法：控件会告诉 view 自己显示多宽，view 据此挑分辨率档位
    v.set_prefer_width(1280 if i == 0 else 480)

ticks = []
last = [time.perf_counter()]
t0 = last[0]
report_at = [t0 + 4.0]


def on_tick():
    now = time.perf_counter()
    ticks.append((now - last[0]) * 1000)
    last[0] = now
    if now >= report_at[0]:
        recent = [x for x in ticks[-400:]]
        recent.sort()
        p50 = recent[len(recent) // 2] if recent else 0
        p95 = recent[int(len(recent) * 0.95)] if recent else 0
        n = max(1, on_data_n[0])
        print(f"[{now - t0:5.1f}s] 已解码 {sum(frames):5d} 帧 "
              f"({frames[0] / (now - t0):5.1f} fps)  "
              f"定时器抖动 p50={p50:6.1f}ms p95={p95:7.1f}ms max={recent[-1]:7.1f}ms  "
              f"_on_data 均耗时 {on_data_ms[0] / n:5.2f}ms（调用 {on_data_n[0]} 次）")
        report_at[0] = now + 4.0


timer = QTimer()
timer.setInterval(10)
timer.timeout.connect(on_tick)
timer.start()

stop = QTimer()
stop.setSingleShot(True)
stop.setInterval(int(SECONDS * 1000))
stop.timeout.connect(app.quit)
stop.start()

app.exec()

dt = time.perf_counter() - t0
ticks.sort()
print(f"\n结束（{ROUTES} 路 / {dt:.1f}s）：")
print(f"  解码总帧数 {sum(frames)}  =>  {sum(frames) / dt:.1f} fps")
for i in range(ROUTES):
    tag = "控制窗" if i == 0 else f"墙格{i}"
    print(f"    {tag:<7} {frames[i]:5d} 帧 => {frames[i] / dt:5.1f} fps")
print(f"  定时器抖动  p50={ticks[len(ticks)//2]:.1f}ms  "
      f"p95={ticks[int(len(ticks)*0.95)]:.1f}ms  max={ticks[-1]:.1f}ms")
print(f"  _on_data 总耗时 {on_data_ms[0]:.0f}ms / 调用 {on_data_n[0]} 次 "
      f"=> 均 {on_data_ms[0] / max(1, on_data_n[0]):.2f}ms，"
      f"占主线程 {on_data_ms[0] / dt / 10:.1f}%")
