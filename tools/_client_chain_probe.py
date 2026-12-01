# -*- coding: utf-8 -*-
"""客户端侧逐级取证：定位「命令生效但画面不更新」到底卡在哪一环。

链路：QNetworkReply(收字节) -> _on_data(切包) -> _DecodeWorker(QImage) -> _on_decoded(显示)

打印四个计数：
  bytes_in  —— 收到了多少字节（网络层）
  submits   —— 切出多少完整 JPEG 帧（切包层）
  frames_in —— 真正解码出多少帧（解码层）  ★ 这个不涨 = 解码线程死了
  stalled   —— 客户端自己判定"卡住"的次数
另外报告解码线程是否还活着（QThread.isRunning）。
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from gui.remote import RemoteView

URL = sys.argv[1] if len(sys.argv) > 1 else \
    "http://127.0.0.1:27610/stream?fps=30&scale=0.35"
SECS = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0

app = QApplication(sys.argv[:1])
view = RemoteView()
view.resize(900, 520)
view.show()
view.start(URL)

state = {"submits": 0}
_orig_submit = view._worker.submit


def counting_submit(data):
    state["submits"] += 1
    _orig_submit(data)


view._worker.submit = counting_submit

stall_events = {"n": 0}
_orig_stall = view._check_stall


def stall_probe():
    before = view._stalled
    _orig_stall()
    if view._stalled and not before:
        stall_events["n"] += 1


view._check_stall = stall_probe
view._stall_timer.timeout.disconnect()
view._stall_timer.timeout.connect(stall_probe)

t0 = time.time()
prev = (0, 0, 0)
print(f"{'t(s)':>5} {'bytes':>10} {'MB/s':>7} {'jpg':>7} {'decoded':>8} "
      f"{'worker':>7} {'stall':>6}", flush=True)


def tick():
    global prev
    el = time.time() - t0
    b, d = view._bytes_in, view._frames_in
    mb = (b - prev[0]) / max(1e-6, (el - prev[3])) / 1048576 if el > prev[3] else 0
    print(f"{el:5.1f} {b:10d} {mb:7.2f} {state['submits']:7d} {d:8d} "
          f"{'alive' if view._worker.isRunning() else 'DEAD':>7} "
          f"{stall_events['n']:6d}", flush=True)
    prev = (b, d, state["submits"], el)


tt = QTimer()
tt.timeout.connect(tick)
tt.start(1000)
QTimer.singleShot(int(SECS * 1000), app.quit)
app.exec()

print("\n===== 结论 =====")
print(f"网络层收到字节 : {view._bytes_in}")
print(f"切出完整 JPEG  : {state['submits']}")
print(f"真正解码出帧   : {view._frames_in}")
print(f"解码线程 alive : {view._worker.isRunning()}")
print(f"判定卡住次数   : {stall_events['n']}")
if view._bytes_in > 10000 and view._frames_in == 0:
    print("→ 字节在收、帧没出来：解码线程死了或提交路径断了")
elif view._frames_in > 0 and state["submits"] > view._frames_in * 3:
    print("→ 提交远多于解码：解码跟不上（CPU 不够）")
elif view._bytes_in < 10000:
    print("→ 字节都没收到：网络/推流层断了")
else:
    print("→ 链路正常")
view.shutdown()
