# -*- coding: utf-8 -*-
"""桌面 GUI 的虚拟手柄窗口（控制端操作 → 被控机的 Xbox360 虚拟手柄）。

与网页端面板共用同一套 /input 协议（pad_btn / pad_trigger / pad_stick / pad_reset）。
防卡原则一致：摇杆松手必回中、窗口关闭必 pad_reset、非中立时每 2s 续命
（被控端看门狗 10s 无事件会自动回中，防止角色一直跑）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QPointF, QRectF, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QDialog, QGridLayout, QHBoxLayout, QLabel,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from .input import InputSender

BTN_ORDER = [
    ("Y", "y"), ("X", "x"), ("B", "b"), ("A", "a"),
    ("LB", "lb"), ("RB", "rb"), ("Back", "back"), ("Start", "start"),
    ("▲", "dpad_up"), ("▼", "dpad_down"), ("◀", "dpad_left"), ("▶", "dpad_right"),
]
TRIGGERS = [("LT", "lt"), ("RT", "rt")]


class StickWidget(QWidget):
    """一个圆形摇杆：拖拽输出 -1..1，松手回中。"""

    def __init__(self, label: str, side: str, on_move) -> None:
        super().__init__()
        self.side = side
        self.on_move = on_move
        self.setFixedSize(110, 110)
        self.setCursor(Qt.CrossCursor)
        self.value = (0.0, 0.0)
        self._dragging = False
        self._label = label

    def paintEvent(self, ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.rect()
        p.setPen(QPen(QColor("#2f4165"), 2))
        p.setBrush(QColor("#16203a"))
        p.drawEllipse(QRectF(r).adjusted(2, 2, -2, -2))
        cx, cy = r.center().x(), r.center().y()
        p.setPen(QPen(QColor("#7f93ad")))
        p.drawText(QRectF(0, -2, r.width(), 14), Qt.AlignCenter, self._label)
        p.setPen(QPen(QColor("#2a3850"), 1))
        p.drawLine(QPointF(cx - 46, cy), QPointF(cx + 46, cy))
        p.drawLine(QPointF(cx, cy - 46), QPointF(cx, cy + 46))
        x, y = self.value
        p.setPen(QPen(QColor("#8ac4ff"), 2))
        p.setBrush(QColor("#4da3ff"))
        p.drawEllipse(QPointF(cx + x * 32, cy - y * 32), 15, 15)
        p.end()

    def _set(self, pos) -> None:
        r = self.rect()
        x = (pos.x() - r.center().x()) / (r.width() / 2 - 15)
        y = -(pos.y() - r.center().y()) / (r.height() / 2 - 15)
        m = (x * x + y * y) ** 0.5
        if m > 1:
            x, y = x / m, y / m
        self.value = (max(-1.0, min(1.0, x)), max(-1.0, min(1.0, y)))
        self.on_move(self.side, self.value[0], self.value[1])
        self.update()

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        self._dragging = True
        self._set(ev.position())

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        if self._dragging:
            self._set(ev.position())

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        if not self._dragging:
            return
        self._dragging = False
        self.value = (0.0, 0.0)          # 松手必回中，否则被控端角色一直跑
        self.on_move(self.side, 0.0, 0.0)
        self.update()


class _StatusProbe(QThread):
    """后台探测被控端虚拟手柄可用性，结果经 result(str) 回主线程。

    ⛔ 不能覆盖 QThread 自带的 finished() 信号（框架靠它做线程回收），
    结果另起一个 result 信号，finished 仍保留无参原语义。
    """

    result = Signal(str)

    def __init__(self, base_url: str, token: str, parent=None) -> None:
        super().__init__(parent)
        self._base_url = base_url
        self._token = token

    def run(self) -> None:  # noqa: D102
        try:
            import json
            import urllib.request
            u = self._base_url if "://" in self._base_url \
                else "http://" + self._base_url
            req = urllib.request.Request(u.rstrip("/") + "/status")
            if self._token:
                req.add_header("X-Token", self._token)
            d = json.loads(urllib.request.urlopen(req, timeout=2).read().decode())
            pad = d.get("pad", {})
            if pad.get("available"):
                hz = pad.get("hz")
                s = f"已就绪（虚拟手柄 {hz}Hz）" if hz else "已就绪"
            else:
                s = "不可用：" + str(pad.get("reason") or "未启用")
        except Exception as e:
            s = f"连不上被控端：{e}"
        self.result.emit(s)


# ---- 与被控机「主控手柄」面板共用的样式：两套手柄 UI 以前颜色/字号各不相同，
#      用户以为是两个功能（其实是"物理手柄广播"和"鼠标模拟手柄"）。
PAD_TITLE = "虚拟手柄（鼠标操作 → 被控机的 Xbox360 手柄）"
QSS_TARGET = "color:#cfe3ff; font-size:12px; font-weight:600;"
QSS_STATUS = "color:#9fb2c8; font-size:12px;"
QSS_HINT = "color:#6b7f99; font-size:11px;"


class PadWindow(QDialog):
    """虚拟手柄窗口（非模态，可一直开着边看画面边操作）。"""

    def __init__(self, base_url: str, title: str = "", parent=None,
                 token: str = "") -> None:
        super().__init__(parent)
        self._target = title or base_url
        self.setWindowTitle(f"{PAD_TITLE} — {self._target}")
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.sender = InputSender(base_url, token)
        self._base_url = base_url
        self._token = token
        self._active = False

        root = QVBoxLayout(self)
        self.lb_target = QLabel(f"目标：{self._target}")
        self.lb_target.setStyleSheet(QSS_TARGET)
        self.lb_target.setWordWrap(True)
        root.addWidget(self.lb_target)
        self.status = QLabel("被控端手柄：检测中…")
        self.status.setStyleSheet(QSS_STATUS)
        root.addWidget(self.status)

        sticks = QHBoxLayout()
        self.st_l = StickWidget("左摇杆", "left", self._on_stick)
        self.st_r = StickWidget("右摇杆", "right", self._on_stick)
        sticks.addWidget(self.st_l)
        sticks.addStretch(1)
        sticks.addWidget(self.st_r)
        root.addLayout(sticks)

        grid = QGridLayout()
        for i, (text, key) in enumerate(BTN_ORDER):
            b = QPushButton(text)
            b.setFixedSize(52, 34)
            b.pressed.connect(lambda k=key: self._btn(k, True))
            b.released.connect(lambda k=key: self._btn(k, False))
            grid.addWidget(b, i // 4, i % 4)
        for i, (text, side) in enumerate(TRIGGERS):
            b = QPushButton(text)
            b.setFixedSize(52, 30)
            b.pressed.connect(lambda s=side: self._trigger(s, 1.0))
            b.released.connect(lambda s=side: self._trigger(s, 0.0))
            grid.addWidget(b, 3, i)
        root.addLayout(grid)

        tip = QLabel("按住 = 按下，松开 = 释放；摇杆松手回中。\n"
                     "空闲 10 秒被控端自动回中，关窗也会回中。\n"
                     "（插在**主控机**上的真手柄请用墙菜单：手柄 → 主控手柄）")
        tip.setStyleSheet(QSS_HINT)
        tip.setWordWrap(True)
        root.addWidget(tip)

        self._keep = QTimer(self)
        self._keep.setInterval(2000)
        self._keep.timeout.connect(self._keepalive)
        self._keep.start()

        # 状态检测：每 2s 轮询一次被控端 /status 的 pad.available，
        # 把「检测中…」换成真实结果（已就绪 / 不可用+原因 / 连不上）。
        self._probe = QTimer(self)
        self._probe.setInterval(2000)
        self._probe.timeout.connect(self._probe_status)
        self._probe.start()
        self._probe_status()   # 立即先查一次，别干等 2s

        self.resize(300, 330)

    def _probe_status(self) -> None:
        """异步查被控端虚拟手柄是否可用，避免阻塞 UI 线程。"""
        # 每个 PadWindow 只挂一个在飞的探测线程，避免连点堆积。
        if getattr(self, "_probing", False):
            return
        self._probing = True
        t = _StatusProbe(self._base_url, self._token, self)
        t.result.connect(self._on_probe_done)
        t.finished.connect(t.deleteLater)
        t.start()

    def _on_probe_done(self, text: str) -> None:
        self._probing = False
        # 统一前缀：两个手柄窗口第一行都是「目标：…」，第二行都是「…手柄：状态」
        self.status.setText("被控端手柄：" + str(text or ""))

    # ---- 指令 ----
    def _btn(self, key: str, down: bool) -> None:
        self.sender.send({"op": "pad_btn", "btn": key, "down": down})
        self._active = down or self._active

    def _trigger(self, side: str, value: float) -> None:
        self.sender.send({"op": "pad_trigger", "side": side, "value": value})

    def _on_stick(self, side: str, x: float, y: float) -> None:
        self.sender.send({"op": "pad_stick", "side": side, "x": x, "y": y})

    def _keepalive(self) -> None:
        """非中立时续命，避免被被控端看门狗回中。"""
        moving = any(self.st_l.value) or any(self.st_r.value)
        if self._active or moving:
            self.sender.send({"op": "pad_ping"})
            if not moving:
                self._active = False

    # ---- 生命周期 ----
    def closeEvent(self, ev) -> None:  # noqa: N802
        self.sender.send({"op": "pad_reset"})   # 关窗必回中
        self._keep.stop()
        self._probe.stop()
        # release_all + 结束发送线程（含同步镜像的那些），否则每开一次手柄窗
        # 就留下 N 条常驻线程和 keep-alive 连接（同机多台时尤其明显）
        try:
            self.sender._shutdown()
        except Exception:
            self.sender.release_all()
        super().closeEvent(ev)

    def reject(self) -> None:
        self.close()

    def set_status(self, text: str) -> None:
        self.status.setText(text)
