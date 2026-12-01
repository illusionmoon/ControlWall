# -*- coding: utf-8 -*-
"""悬浮端到端实验·驱动方：完全复用主控端真实代码路径。

  构造 QMouseEvent(MouseMove) -> RemoteView.mouseMoveEvent
    -> InputSender(合并/125Hz 限流) -> HTTP POST /input -> agent pynput 注入
  目标：真实桌面屏幕中心（接收方窗口盖在那里）。

对照 RustDesk 的做法，agent 侧本应走 SendInput 绝对移动 ——
本实验先测当前实现（SetCursorPos），修完 agent 后重跑对比。
"""
import sys
import time

sys.path.insert(0, r"C:\Users\Public\WorkBuddy\CameraWall")

from PySide6.QtCore import Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

app = QApplication(sys.argv)          # offscreen 即可：只调 handler，不吃真实光标

from gui.remote import RemoteView     # noqa: E402  （Qt 应用必须先建）

from agent import agent as A          # noqa: E402
PORT = 27799
A.parse_args(["--port", str(PORT), "--no-discovery", "--no-pad", "--fps", "2"])
srv = A.start_agent()
time.sleep(0.8)

view = RemoteView()
view.resize(1152, 648)
base = f"http://127.0.0.1:{PORT}"
view.attach(__import__("gui.input", fromlist=["InputSender"])
            .InputSender(base, ""))

# 目标：归一化 (0.5, 0.5) —— agent 会把真实光标送到屏幕正中
# 模拟用户悬停：从角落一路滑进来，最后停在中心（不按任何键）
W, H = view.width(), view.height()
t0 = time.perf_counter()
N = 40
for i in range(N + 1):
    fx = 0.05 + (0.5 - 0.05) * i / N
    fy = 0.9 + (0.5 - 0.9) * i / N
    ev = QMouseEvent(QMouseEvent.Type.MouseMove,
                     view.rect().center(), view.mapToGlobal(view.rect().center()),
                     Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                     Qt.KeyboardModifier.NoModifier)
    view.mouseMoveEvent(ev)
    view._last_n = (fx, fy)          # 直接覆盖发送坐标：精确定点到中心
    from gui.input import InputSender  # noqa: F401
    view._sender.send({"op": "move", "x": fx, "y": fy})
    time.sleep(0.01)
print(f"DRIVER: 已发 {N + 1} 个 move（含 40 次真实 handler 调用），等待落点…",
      flush=True)
time.sleep(3.0)                      # 给 InputSender 限流 + HTTP + 注入留时间
view.detach()
srv.shutdown()
srv.server_close()
A.stop_agent()
print("DRIVER-DONE", flush=True)
