"""_t_central_swap —— 探针：setCentralWidget 换视图时的旧部件/QThread 命运。

怀疑：set_h264_mode 里 `self.setCentralWidget(v)` 换掉 MjpegView 后：
  1. Qt 是否当场 delete 旧 central widget（PySide6 引用会变"已销毁"壳）？
  2. 旧 view 的 _DecodeWorker QThread 在 stop() 之后 isRunning() 还是 True 吗
     （若是 → 部件被删时 QThread 还在跑 → "Destroyed while thread is
     still running" → qFatal abort → 用户看到的"闪退"）？
  3. 切回时 self.setCentralWidget(jpeg) 对已销毁壳调会发生什么？
判据全部外部可观测（id()/isRunning()/异常），不靠猜。
⛔ print flush=True；用 .venv；真窗口（offscreen 删除语义可能不同）。
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow


def p(*a):
    print(*a, flush=True)


app = QApplication(sys.argv)
win = QMainWindow()
win.resize(400, 300)

# 用 RemoteView 真身上（不是 QLabel 替身）：它 __init__ 就起了 QThread
from gui.view import MjpegView

view = MjpegView(win)
win.setCentralWidget(view)
p(f"1) MjpegView 已设为 central，id={id(view)}")
p(f"   worker 线程 isRunning（未 start 流）= {view._worker.isRunning()}")
p(f"   _worker 线程数（QThread 对象存活）= {view._worker is not None}")

# 模拟 set_h264_mode 里的动作：先 stop() 再换 central
view.stop()
p(f"2) view.stop() 之后 worker isRunning = {view._worker.isRunning()}")

keep = view                      # 对应 self._jpeg_view = jpeg_view（保 Python 引用）
lbl = QLabel("H264View 替身", win)
win.setCentralWidget(lbl)
p("3) setCentralWidget(新部件) 已执行")

alive = True
try:
    n = keep._worker
    p(f"4) 旧 view 的 _worker 还能访问：{n}")
except RuntimeError as e:
    alive = False
    p(f"4) 旧 view 已变销毁壳：{e}")

try:
    keep.stop()                  # set_h264_mode(False) 里对旧 view 调 stop
    p("5) 对旧 central 调 stop()：没抛异常")
except RuntimeError as e:
    p(f"5) 对旧 central 调 stop() 抛 RuntimeError（会被 Qt 当致命异常 abort）：{e}")

# 关键判据：旧部件还在不在 Qt 的对象树里（findChild 能找到 = 没被 delete）
found = win.findChildren(MjpegView)
p(f"6) win.findChildren(MjpegView) = {len(found)} 个"
  f"（1 = 旧部件还活着；0 = 已被 Qt delete）")

# 再模拟切回：把"已可能销毁"的旧 view 塞回 central
try:
    win.setCentralWidget(keep)
    p("7) setCentralWidget(旧 view) 成功")
    keep.start("http://127.0.0.1:9/stream?fps=30", "fit")
    p("8) 旧 view.start() 成功")
except RuntimeError as e:
    p(f"7/8) 切回时抛 RuntimeError：{type(e).__name__}: {e}")
except Exception as e:
    p(f"7/8) 切回时抛其他异常：{type(e).__name__}: {e}")

p("9) 探针结束（进程还活着 = 没有 abort）")
sys.exit(0)
