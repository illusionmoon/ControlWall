# -*- coding: utf-8 -*-
"""抖动压力测试：连续改变显示宽度，确认换档**收敛**（不会无限重连）。

模拟用户真实操作序列：
  400(墙格小) -> 1200(控制窗/双击放大) -> 380(拖窄) -> 1000 -> 300(很小)
每步停 4 秒，记录该步内的重连次数。判据：
  ★ 重连次数 > 6/step  = 又在死循环
  ✔ 每步 <= 3 次重连 = 收敛
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from gui.view import MjpegView

HOST = "http://127.0.0.1:27610/stream"
STEP_MS = 4000
WIDTHS = [400, 1200, 380, 1000, 300, 400]

app = QApplication(sys.argv[:1])
v = MjpegView(hud=False)
v.resize(400, 260)
v.show()

connects = []
_orig = v._do_connect


def spy():
    connects.append((round(time.time() - t0, 2), v._req_scale, v._src_w))
    _orig()


v._do_connect = spy
t0 = time.time()
v.start(f"{HOST}?fps=20&scale=0.35")

steps = []
state = {"i": 0, "mark": 0, "t_mark": time.time()}


def next_step():
    i = state["i"]
    if i >= len(WIDTHS):
        app.quit()
        return
    w = WIDTHS[i]
    v.set_prefer_width(w)
    v.resize(max(120, w), 300)
    print(f"\n--- 步骤 {i}: 显示宽 -> {w}px ---", flush=True)
    state["mark"] = len(connects)
    state["t_mark"] = time.time()


def report():
    n = len(connects) - state["mark"]
    el = time.time() - state["t_mark"]
    f = v._frames_in
    print(f"    本步重连 {n} 次 | src_w={v._src_w} 档={v._req_scale} "
          f"frames={f} stalled={v._stalled} "
          f"{'★ 死循环' if n > 6 else '✔ 收敛'}", flush=True)
    steps.append((WIDTHS[state["i"]], n, v._src_w, v._req_scale))
    state["i"] += 1
    if state["i"] >= len(WIDTHS):
        app.quit()
        return
    next_step()


tt = QTimer()
tt.timeout.connect(report)
tt.start(STEP_MS)
QTimer.singleShot(300, next_step)
QTimer.singleShot(STEP_MS * len(WIDTHS) + 4000, app.quit)
app.exec()

print("\n===== 每步汇总 =====")
bad = 0
for w, n, sw, sc in steps:
    if n > 6:
        bad += 1
    print(f"显示宽 {w:5d}px -> 重连 {n:2d} 次  src_w={sw:5d} 档={sc:<5} "
          f"{'★ 死循环' if n > 6 else '✔'}")
print(f"\n抖动步骤数: {bad}/{len(steps)}")
print("总重连次数 :", len(connects))
print("→ " + ("★ 仍有死循环，必须继续修" if bad else "✔ 全部收敛，画面稳定"))
v.shutdown()
