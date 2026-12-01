# -*- coding: utf-8 -*-
"""给桌面制造**高频**画面变化，用来测帧率链路的真实上限。

为什么需要它：dxcam 的 grab() 在屏幕没变化时返回 None（Desktop Duplication
没有更新就是没有）。之前用「发鼠标移动」当变化源，实测只有 ~20 次/秒，
于是测出来"每路 9fps" —— 那不是链路能力，是画面变化频率。
这个窗口以 60fps 重绘，等于给采集端一个稳定的 60fps 画面源。

用法：python tools/_animate.py [秒数]      （真实窗口，不要设 offscreen）
"""
from __future__ import annotations

import sys
import time

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QApplication, QWidget

SECS = float(sys.argv[1]) if len(sys.argv) > 1 else 40.0


class Anim(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("CameraWall 帧率测试画面源（60fps）")
        self.resize(640, 400)
        self.i = 0
        self.t = QTimer(self)
        self.t.setInterval(16)
        self.t.timeout.connect(self._tick)
        self.t.start()
        self.t0 = time.time()

    def _tick(self) -> None:
        self.i += 1
        self.update()
        if time.time() - self.t0 > SECS:
            self.close()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor((self.i * 7) % 255, 60,
                                       (self.i * 13) % 255))
        x = (self.i * 8) % max(1, self.width() - 60)
        p.fillRect(x, 100, 60, 60, QColor(255, 255, 0))
        p.setPen(QColor(255, 255, 255))
        p.drawText(20, 30, f"frame {self.i}")
        p.end()


app = QApplication(sys.argv)
w = Anim()
w.show()
app.exec()
print("animate done")
