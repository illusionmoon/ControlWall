# -*- coding: utf-8 -*-
"""CameraTile —— 屏幕墙上的一个格子。

2026-10-04 重构后它**只负责看**：显示一路画面、显示名字/状态点、单击选中、
双击或点 ⛶ 打开这台机器的**独立控制窗口**（真正动手的地方在 gui/remote.py）。

以前这里塞了键鼠接管、合成光标、键盘转发、焦点页搬移 —— 全删了。
取流/绘制/坐标换算都在基类 MjpegView（gui/view.py）。

2026-10-09 新增：**格子可拖拽排序**。左键在格子上按下并移动超过系统拖拽阈值即
开始拖动（拖动时抓一张当前画面当拖影），松手落到另一格上 → 把被拖动的那台
插到落点那台的位置。单击仍只做选中、双击仍只开控制窗，三者互不打架。
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QPoint, Signal, QMimeData
from PySide6.QtGui import QColor, QCursor, QDrag, QPainter, QPen
from PySide6.QtWidgets import QPushButton, QApplication

from .view import MjpegView

# 拖拽数据用的私有 MIME 类型：载荷就是源机的全局下标（self.cams 里的位置）。
TILE_MIME = "application/x-camerawall-tile"


class CameraTile(MjpegView):
    """墙上的一个格子 = 一台被控机的一路画面。"""

    clicked = Signal()                  # 单击选中
    openRequested = Signal()            # 双击 / ⛶ —— 打开独立控制窗口
    dragStarted = Signal()              # 开始拖动（墙用来暂停轮换，免得拖一半被重建）
    dragEnded = Signal()                # 拖动结束（墙恢复轮换）
    dropRequested = Signal(int, int)    # (源机全局下标, 落点机全局下标) → 墙做重排

    def __init__(self, parent: Optional["QWidget"] = None) -> None:  # noqa: F821
        super().__init__(parent, hud=True)
        self._selected = False
        self.setFocusPolicy(Qt.ClickFocus)

        # 拖拽相关状态
        self._press_pos: Optional[QPoint] = None
        self._dragging = False
        self.cam_index = -1             # 由墙在 rebuild_tiles 时写入（self.cams 下标）
        self._drop_hover = False
        self.setAcceptDrops(True)
        self.setCursor(Qt.OpenHandCursor)

        self._zoom_btn = QPushButton("⛶", self)
        self._zoom_btn.setCursor(Qt.PointingHandCursor)
        self._zoom_btn.setFocusPolicy(Qt.NoFocus)
        self._zoom_btn.setToolTip("打开独立控制窗口（完全控制这台机器）")
        self._zoom_btn.setStyleSheet(
            "QPushButton{color:white; background-color:rgba(0,0,0,110); border:none; padding:4px 8px;}"
            "QPushButton:hover{background-color:rgba(0,0,0,170);}")
        self._zoom_btn.clicked.connect(self.openRequested.emit)

    def set_selected(self, on: bool) -> None:
        if on == self._selected:
            return
        self._selected = bool(on)
        self.update()

    def is_selected(self) -> bool:
        return self._selected

    def resizeEvent(self, ev) -> None:
        """格子大小一变就告诉 view：按新宽度重新挑分辨率档位。"""
        super().resizeEvent(ev)
        try:
            dpr = self.devicePixelRatioF() or 1.0
            self.set_prefer_width(int(self.width() * dpr))
        except Exception:
            pass

    def _update_hud(self) -> None:
        super()._update_hud()
        pad = 8
        z = self._zoom_btn.sizeHint()
        self._zoom_btn.move(self.width() - z.width() - pad, pad)
        self._zoom_btn.resize(z)

    # ---- 事件：只做「选中 / 打开控制窗 / 拖拽排序」，绝不接管键鼠 ----
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._press_pos = ev.position().toPoint()
        self.clicked.emit()             # 按下即选中（拖拽也顺便把源机选中，符合直觉）
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        # 左键按住且移动超过系统拖拽阈值 → 起拖；否则当普通移动交给基类。
        if (self._press_pos is not None
                and (ev.buttons() & Qt.MouseButton.LeftButton)
                and not self._dragging):
            dist = (ev.position().toPoint() - self._press_pos).manhattanLength()
            if dist >= QApplication.startDragDistance():
                self._start_drag()
                return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        self._press_pos = None
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.openRequested.emit()
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)

    # ---------------------------------------------------------- 拖拽源
    def _start_drag(self) -> None:
        if self.cam_index < 0:
            return
        self._dragging = True
        self.dragStarted.emit()
        mime = QMimeData()
        mime.setData(TILE_MIME, str(self.cam_index).encode("utf-8"))
        drag = QDrag(self)
        drag.setMimeData(mime)
        pm = self.grab()
        if not pm.isNull():
            drag.setPixmap(pm)
            drag.setHotSpot(self.mapFromGlobal(QCursor.pos()))
        self._press_pos = None
        drag.exec(Qt.DropAction.MoveAction)
        # exec 返回时本对象可能已被墙的重建计划销毁（deleteLater），但仍在当前
        # 调用栈内，C++ 侧尚未真正析构，设置属性/发信号是安全的。
        self._dragging = False
        self.dragEnded.emit()

    # ---------------------------------------------------------- 拖拽目标
    def dragEnterEvent(self, ev) -> None:
        if ev.mimeData().hasFormat(TILE_MIME) and not self._dragging:
            ev.acceptProposedAction()
            self._drop_hover = True
            self.update()
        else:
            ev.ignore()

    def dragMoveEvent(self, ev) -> None:
        if ev.mimeData().hasFormat(TILE_MIME):
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragLeaveEvent(self, ev) -> None:
        self._drop_hover = False
        self.update()
        ev.accept()

    def dropEvent(self, ev) -> None:
        if not ev.mimeData().hasFormat(TILE_MIME):
            ev.ignore()
            return
        src = -1
        try:
            src = int(bytes(ev.mimeData().data(TILE_MIME)).decode("utf-8"))
        except Exception:
            src = -1
        tgt = self.cam_index
        ev.acceptProposedAction()
        self._drop_hover = False
        if src >= 0 and src != tgt:
            # ⛔ 先 emit 再 return：墙会在槽里重建所有格子（含本对象），
            #    一旦 emit 返回本对象已 scheduled for deletion，绝不能再去碰它。
            self.dropRequested.emit(src, tgt)
            return
        self.update()

    def _paint_extra(self, p: QPainter) -> None:
        if self._drop_hover:
            p.setPen(QPen(QColor("#ffcc00"), 3, Qt.PenStyle.DashLine))
            p.drawRect(self.rect().adjusted(2, 2, -2, -2))
        if not self._selected:
            return
        p.setPen(QPen(QColor("#4ea3ff"), 2))
        p.drawRect(self.rect().adjusted(1, 1, -1, -1))

    def stop(self) -> None:
        # 格子被移除/关墙时调：连解码线程一起停，否则 QThread 会在对象销毁时
        # 报 "Destroyed while thread is still running"（重建网格时每格一次）
        # ⛔ 别在这里调 shutdown()：shutdown 内部会调 stop()，会无限递归
        super().stop()
        self.stop_worker()
