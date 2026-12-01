# -*- coding: utf-8 -*-
"""GUI 侧按键劫持防护实测（不发真实指令，_post 被替换成记录器）。

验证：
  1. 按下后鼠标移出格子 -> 自动补发 up（否则远端左键永久按住）
  2. rebuild_tiles（增删改后重建）前 -> 先退出焦点并 release_all
  3. 关闭窗口 -> release_all
"""
import sys
import time

sys.path.insert(0, ".")

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

import gui.input as gi

SENT = []
gi.InputSender._post = lambda self, op: SENT.append(op)   # 拦截，不发真实指令

from gui.tile import CameraTile  # noqa: E402
from gui.wall import CameraWallWindow  # noqa: E402

app = QApplication([])
WIN = CameraWallWindow()

ok = []


def step1_tile():
    """格子级：按下 -> 移出，必须补发 up。"""
    t = CameraTile()
    t.resize(800, 450)
    t.enable_control("http://127.0.0.1:27610")
    ev = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(100, 100),
                     QPointF(100, 100), Qt.MouseButton.LeftButton,
                     Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    t.mousePressEvent(ev)
    held_after_press = set(t._held)
    SENT.clear()
    t.leaveEvent(QEvent(QEvent.Type.Leave))     # 模拟拖到格子外松手
    time.sleep(0.6)                             # up 走异步队列，给工作线程一点时间
    ups = [o for o in SENT if o.get("op") == "up"]
    print(f"[1] 按下后 held={held_after_press}；移出格子补发 up={ups}")
    ok.append(bool(held_after_press) and len(ups) == 1 and ups[0]["button"] == "left")
    print(f"    判定: {'PASS' if ok[-1] else 'FAIL'}")


def step2_rebuild():
    """窗口级：焦点态重建瓷砖必须先 release_all。"""
    idx = next((i for i, c in enumerate(WIN.cams) if c.get("mode") == "desktop"), None)
    if idx is None:
        print("[2] 跳过：墙上没有 desktop 通道")
        ok.append(True)
        return
    WIN._enter_focus(idx)
    controlling = WIN._focus_tile.is_controlling() if WIN._focus_tile else False
    SENT.clear()
    WIN.rebuild_tiles()                          # 模拟“添加/删除摄像头”触发重建
    rel = [o for o in SENT if o.get("op") == "release_all"]
    print(f"[2] 焦点接管={controlling}；rebuild_tiles 发出 release_all={len(rel)} 条")
    ok.append(controlling and len(rel) >= 1)
    print(f"    判定: {'PASS' if ok[-1] else 'FAIL'}")


def step3_close():
    """窗口级：关窗必须 release_all。"""
    idx = next((i for i, c in enumerate(WIN.cams) if c.get("mode") == "desktop"), None)
    if idx is None:
        print("[3] 跳过：墙上没有 desktop 通道")
        ok.append(True)
        return
    WIN._enter_focus(idx)
    SENT.clear()
    WIN.close()
    rel = [o for o in SENT if o.get("op") == "release_all"]
    print(f"[3] 关窗发出 release_all={len(rel)} 条")
    ok.append(len(rel) >= 1)
    print(f"    判定: {'PASS' if ok[-1] else 'FAIL'}")


def report():
    print()
    print("=== 结果 ===", "全部 PASS" if all(ok) else "存在 FAIL")
    app.quit()


QTimer.singleShot(1500, step1_tile)
QTimer.singleShot(6000, step2_rebuild)
QTimer.singleShot(7000, step3_close)
QTimer.singleShot(8000, report)
app.exec()
print("GUI HIJACK TEST", "PASS" if all(ok) and ok else "CHECK")
