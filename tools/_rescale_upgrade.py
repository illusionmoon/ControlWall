# -*- coding: utf-8 -*-
"""验证「窗口放大后档位能升上去」——_rescale_locked 的解锁逻辑对不对。

上一版压力测试里轨迹全停在 0.25（因为宽度来回变、没有单调放大到底），
掩盖了一个潜在问题：_rescale_locked 置位后，只有 set_prefer_width 检测到
「变大」才解锁。如果解锁判据写错，窗口从 300 拉到 1600 也不会升档
= 画面永远模糊（用户会报「画质差」）。

判据：显示宽 300 -> 1600（放大 5 倍）后，档位必须显著上升。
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
app = QApplication(sys.argv[:1])
v = MjpegView(hud=False)
v.resize(320, 200)
v.show()
v.start(f"{HOST}?fps=20&scale=0.35")
v.set_prefer_width(320)

t0 = time.time()
log = []


def step1():
    print(f"t={time.time()-t0:4.1f}s 小窗(320) 稳定中: src_w={v._src_w} "
          f"档={v._req_scale} frames={v._frames_in}", flush=True)
    log.append(("small", v._req_scale))
    # 模拟双击格子放大：窗口大幅变宽
    v.resize(1600, 900)
    v.set_prefer_width(1600)
    QTimer.singleShot(4000, step2)


def step2():
    big = v._req_scale
    print(f"t={time.time()-t0:4.1f}s 放大(1600): src_w={v._src_w} "
          f"档={big} frames={v._frames_in} stalled={v._stalled}", flush=True)
    log.append(("big", big))
    # 再缩小：应该降档省带宽
    v.resize(300, 200)
    v.set_prefer_width(300)
    QTimer.singleShot(4000, step3)


def step3():
    print(f"t={time.time()-t0:4.1f}s 缩小(300) : src_w={v._src_w} "
          f"档={v._req_scale} frames={v._frames_in} stalled={v._stalled}",
          flush=True)
    log.append(("tiny", v._req_scale))
    app.quit()


QTimer.singleShot(3500, step1)
QTimer.singleShot(20000, app.quit)
app.exec()

small = dict(log).get("small", 0)
big = dict(log).get("big", 0)
tiny = dict(log).get("tiny", 0)
print("\n===== 结论 =====")
print(f"小窗 320px 档位 = {small}")
print(f"放大 1600px 档位 = {big}")
print(f"缩小 300px  档位 = {tiny}")
ok = True
if big <= small:
    print("→ ★ 放大后档位没升上去：解锁逻辑坏了（画面会一直糊）")
    ok = False
else:
    print("→ ✔ 放大后档位正确上升")
if tiny > small:
    print(f"→ 缩小后档位 {tiny} 未降到 {small} 以下（省带宽不积极，但不影响正确性）")
print("最终:", "通过" if ok else "失败")
v.shutdown()
sys.exit(0 if ok else 1)
