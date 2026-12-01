# -*- coding: utf-8 -*-
"""多键同时按住·端到端实验：复用 RemoteView 的真实事件处理链路。

  构造 QMouseEvent(press) -> RemoteView.mousePressEvent -> InputSender
    -> HTTP /input -> agent pynput 注入 -> 全局 GetAsyncKeyState 验证
键盘同理（QKeyEvent -> keyPressEvent 走 RemoteWindow 的逻辑较重，
直接验证 agent 端 key op 的多键按住，主控端逐键转发是同一通道）。
"""
import sys
import time

sys.path.insert(0, r"C:\Users\Public\WorkBuddy\CameraWall")

from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

app = QApplication(sys.argv)

from gui.remote import RemoteView          # noqa: E402
from gui.input import InputSender          # noqa: E402
from agent import agent as A               # noqa: E402

user32 = A.__dict__.get("user32") or __import__("ctypes").WinDLL("user32")
ctypes = __import__("ctypes")

PORT = 27798
A.parse_args(["--port", str(PORT), "--no-discovery", "--no-pad", "--fps", "2"])
srv = A.start_agent()
time.sleep(0.8)

view = RemoteView()
view.resize(1152, 648)
view.attach(InputSender(f"http://127.0.0.1:{PORT}", ""))
time.sleep(0.3)


def press(btn: Qt.MouseButton) -> None:
    ev = QMouseEvent(QEvent.Type.MouseButtonPress, view.rect().center(),
                     view.mapToGlobal(view.rect().center()), btn, btn,
                     Qt.KeyboardModifier.NoModifier)
    view.mousePressEvent(ev)


def release(btn: Qt.MouseButton) -> None:
    ev = QMouseEvent(QEvent.Type.MouseButtonRelease, view.rect().center(),
                     view.mapToGlobal(view.rect().center()), btn,
                     Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    view.mouseReleaseEvent(ev)


def key(name: str, k: Qt.Key, down: bool) -> None:
    view.send({"op": "key", "key": name, "down": down})


def down_state() -> dict:
    return {n: bool(user32.GetAsyncKeyState(vk) & 0x8000)
            for n, vk in (("left", 0x01), ("right", 0x02), ("w", 0x57), ("d", 0x44))}


print("== 鼠标左+右同时按住（经完整客户端链路）==")
press(Qt.MouseButton.LeftButton)
time.sleep(0.25)
s = down_state()
print(f"  按左后           : {s}")
press(Qt.MouseButton.RightButton)
time.sleep(0.25)
s = down_state()
print(f"  再按右           : {s}  -> 同时按住={s['left'] and s['right']}")
release(Qt.MouseButton.RightButton)
time.sleep(0.25)
s = down_state()
print(f"  松右（左应仍在） : {s}")
release(Qt.MouseButton.LeftButton)
time.sleep(0.25)
print(f"  全松             : {down_state()}")

print("== 键盘 W+D 同时按住（agent 端逐键注入）==")
key("w", Qt.Key_W, True)
time.sleep(0.25)
s = down_state()
print(f"  按 W 后          : {s}")
key("d", Qt.Key_D, True)
time.sleep(0.25)
s = down_state()
print(f"  再按 D           : {s}  -> 同时按住={s['w'] and s['d']}")
key("w", Qt.Key_W, False)
key("d", Qt.Key_D, False)
time.sleep(0.25)
print(f"  全松             : {down_state()}")

view.detach()
srv.shutdown()
srv.server_close()
A.stop_agent()
print("PROBE-DONE", flush=True)
