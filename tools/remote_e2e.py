# -*- coding: utf-8 -*-
"""新架构端到端：真实的 RemoteWindow → 真实被控端 → 真实 Windows 桌面。

2026-10-04 重构后控制逻辑搬到了独立窗口 gui/remote.py，这条链路必须验证：
构造 Qt 事件喂给 RemoteWindow（和真人按键鼠标等效），然后**不看返回值，
只看被控端桌面真的发生了什么**：光标动没动、记事本开没开、字打对没打对。

被控端先起好（本机双击 dist\\ControlWallHost.exe 即可）：

    .venv/Scripts/python.exe tools/remote_e2e.py 127.0.0.1:27610
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"
if "://" not in BASE:
    BASE = "http://" + BASE

# 局域网直连：开着代理软件时 127.0.0.1 / 192.168.x.x 会被送去代理 → 502
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEvent, QPointF, Qt          # noqa: E402
from PySide6.QtGui import QKeyEvent, QMouseEvent        # noqa: E402
from PySide6.QtWidgets import QApplication              # noqa: E402

from gui.remote import RemoteWindow                     # noqa: E402
from gui.wall import CameraWallWindow                   # noqa: E402

u = ctypes.WinDLL("user32", use_last_error=True)
WM_GETTEXT, WM_GETTEXTLENGTH = 0x000D, 0x000E
EnumWindows = u.EnumWindows
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
GetWindowTextW = u.GetWindowTextW
GetWindowTextLengthW = u.GetWindowTextLengthW
FindWindowExW = u.FindWindowExW

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {extra}" if extra else ""))


def wtext(h):
    n = GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1)
    GetWindowTextW(h, b, n + 1)
    return b.value


def find(part):
    res = []
    EnumWindows(EnumWindowsProc(
        lambda h, l: (res.append(h) if part in wtext(h) else None, True)[1]), 0)
    return res


def status():
    with urllib.request.urlopen(BASE + "/status", timeout=4) as r:
        return json.loads(r.read())


def kill(proc):
    subprocess.run(["taskkill", "/F", "/IM", proc], capture_output=True)


app = QApplication([])

kill("notepad.exe")          # 清场：旧记事本会让"读回"读到上一轮的内容
time.sleep(0.5)

print(f"[0] 屏幕墙 → 双击打开控制窗口（完整链路，目标 {BASE}）")
w = CameraWallWindow()
host = BASE.split("://")[-1]
ip, _, port = host.partition(":")
w.hosts = [{"name": "本机", "ip": ip, "port": int(port or 27610), "token": ""}]
w.reload_cams()
w.selected_index = 0
check("墙里有一台被控机", len(w.cams) == 1, str([c.get("name") for c in w.cams]))
w.open_selected()            # 等价于双击格子 / 点 ⛶ / Ctrl+O
check("墙打开了一个控制窗口", len(w._remote_windows) == 1)
rw = w._remote_windows[0]
check("墙里不再自己接管键鼠（只留全屏）", not hasattr(w, "_focus_tile"))

print(f"[1] 控制窗口已接管（{BASE}）")
rw.view.resize(1600, 900)    # 给画面一个确定尺寸，归一化坐标才好对照
check("RemoteWindow 已接管", rw.view.is_controlling())

print("[2] 鼠标移动 → 被控端光标真的动")
for tx, ty in ((0.9, 0.9), (0.1, 0.1)):
    rw.view.mouseMoveEvent(QMouseEvent(
        QEvent.Type.MouseMove, QPointF(1600 * tx, 900 * ty),
        QPointF(1600 * tx, 900 * ty), Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    time.sleep(0.5)
    n = status().get("cursorN")
    check(f"光标移到 ({tx},{ty})",
          n is not None and abs(n[0] - tx) < 0.03 and abs(n[1] - ty) < 0.03,
          f"cursorN={n}")

print("[3] 工具栏发 Win+R → 被控端真的弹「运行」，再打字开记事本")
rw.send_combo(["win", "r"])
time.sleep(1.5)
check("被控端弹出「运行」", bool(find("运行")))


def type_text(s: str) -> None:
    """模拟真人敲键（走 RemoteWindow 的 keyPress/Release）。"""
    for ch in s:
        # ⚠ 只有 ASCII 字母才有 Qt.Key_X；中文/数字/标点走 text 兜底
        #   （'世'.isalpha() 也是 True，直接 getattr(Qt,'Key_世') 会 AttributeError）
        # ⚠ 真人大写字母是要按 Shift 的（Qt 键码不带大小写），模拟必须带上修饰键
        if ch.isascii() and ch.isalpha():
            key = getattr(Qt, f"Key_{ch.upper()}")
            mod = Qt.ShiftModifier if ch.isupper() else Qt.NoModifier
        else:
            key, mod = 0, Qt.NoModifier
        rw.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mod, ch))
        rw.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, key, mod, ch))
        time.sleep(0.04)


type_text("notepad")
rw.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Return,
                           Qt.KeyboardModifier.NoModifier, "\r"))
rw.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, Qt.Key_Return,
                             Qt.KeyboardModifier.NoModifier, "\r"))
time.sleep(2.0)
hs = find("记事本")
check("被控端打开了记事本", bool(hs))

print("[4] 大小写/上档符号：打进去再 WM_GETTEXT 读回")
if hs:
    ed = FindWindowExW(hs[-1], None, "Edit", None)
    msg = 'Hello 世界 123!@#'
    type_text(msg)
    time.sleep(0.8)
    n = u.SendMessageW(ed, WM_GETTEXTLENGTH, 0, 0)
    b = ctypes.create_unicode_buffer(n + 2)
    u.SendMessageW(ed, WM_GETTEXT, n + 1, ctypes.cast(b, ctypes.c_void_p))
    check("文本逐字一致", b.value.strip() == msg,
          f"发出={msg!r} 读回={b.value!r}")

print("[5] 鼠标点击不留卡键")
rw.view.mousePressEvent(QMouseEvent(
    QEvent.Type.MouseButtonPress, QPointF(800, 450), QPointF(800, 450),
    Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
    Qt.KeyboardModifier.NoModifier))
rw.view.mouseReleaseEvent(QMouseEvent(
    QEvent.Type.MouseButtonRelease, QPointF(800, 450), QPointF(800, 450),
    Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
    Qt.KeyboardModifier.NoModifier))
time.sleep(0.5)
s = status()
check("点击后无残留按键/钮", s["keys"] == 0 and s["buttons"] == 0,
      f"keys={s['keys']} buttons={s['buttons']}")

print("[6] 关墙：所有控制窗口一起收掉，远端全松开、不再接管")
w.close()                    # 用户关墙 = 每个控制窗各自 detach（release_all）
time.sleep(1.0)
s = status()
check("关墙后被控端键钮全松开", s["keys"] == 0 and s["buttons"] == 0,
      f"keys={s['keys']} buttons={s['buttons']}")
check("已不再接管", rw.view.is_controlling() is False)

kill("notepad.exe")
print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
sys.exit(1 if FAIL else 0)
