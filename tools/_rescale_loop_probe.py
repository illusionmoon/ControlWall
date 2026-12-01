# -*- coding: utf-8 -*-
"""验证「自适应分辨率无限重连」假设。

真实客户端路径：墙格子/控制窗在 resizeEvent 里调 set_prefer_width(显示宽)。
MjpegView._maybe_rescale 用 need = prefer_w / _src_w 选档 —— 但 _src_w 是
**收到的小图宽度**，不是源分辨率！所以每换一档 _src_w 就变，need 跟着反向跳，
于是在两个档位之间来回横跳，600ms 一重连，画面永远出不来。

打点统计 _do_connect 被调了几次，以及每次请求的 scale 档位。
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
SECS = float(sys.argv[1]) if len(sys.argv) > 1 else 12.0

app = QApplication(sys.argv[:1])
v = MjpegView(hud=False)
v.resize(400, 260)
v.show()

connects = []
_orig_connect = v._do_connect


def spy_connect():
    connects.append((round(time.time() - t0, 2), v._req_scale, v._src_w))
    _orig_connect()


v._do_connect = spy_connect

t0 = time.time()
# 墙格子就是这么起的：带 scale 参数，然后按显示宽度上报
v.start(f"{HOST}?fps=15&scale=0.35")
# 复现 tile/控制窗的 resizeEvent 上报
v.set_prefer_width(400)

tt = QTimer()
tt.timeout.connect(lambda: print(
    f"  t={time.time()-t0:5.1f}s src_w={v._src_w:5d} prefer_w={v._prefer_w} "
    f"req_scale={v._req_scale:<5} frames={v._frames_in:4d} "
    f"stalled={v._stalled} connects={len(connects)}", flush=True))
tt.start(1000)
QTimer.singleShot(int(SECS * 1000), app.quit)
app.exec()

print("\n===== 连接/换档轨迹 (t, req_scale, src_w) =====")
for t, s, sw in connects:
    print(f"  t={t:5.2f}s  scale={s:<6} src_w={sw}")
uniq = {s for _, s, _ in connects}
print(f"\n总重连次数 : {len(connects)}")
print(f"出现过的档位: {sorted(uniq)}")
if len(connects) > 6 and len(uniq) > 1:
    print("→ ★ 确认无限重连循环：档位在两个值之间来回跳，画面永远显示不出来")
elif len(connects) > 6:
    print("→ ★ 同一档位反复重连（另一种形式的抖动）")
else:
    print("→ 重连次数正常")
v.shutdown()
