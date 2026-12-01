# -*- coding: utf-8 -*-
"""入口：python -m gui / python gui_main.py。

先起 QApplication 再建任何 QWidget（⛔ 无 QApplication 时 Qt 直接 abort
整个进程，except 抓不到——LanRemote 项目已验证的坑）。
windowed 运行 stderr 可能丢失，异常落 %TEMP%/CameraWall_gui_crash.log。
"""
from __future__ import annotations

import os
import sys
import traceback

_STAGE_LOG = os.path.join(os.environ.get("TEMP", os.getcwd()),
                          "CameraWall_gui_crash.log")


def stage(msg: str) -> None:
    try:
        with open(_STAGE_LOG, "a", encoding="utf-8") as f:
            f.write(f"[stage] {msg}\n")
    except Exception:
        pass


def main(argv: list[str]) -> int:
    from PySide6.QtWidgets import QApplication

    sys.excepthook = lambda t, v, tb: stage(
        "[excepthook]\n" + "".join(traceback.format_exception(t, v, tb)))
    sys.unraisablehook = lambda h: stage(f"[unraisable] {h.exc_value!r}")

    stage("importing QApplication")
    app = QApplication(argv)
    app.setApplicationName("CameraWall")
    app.setOrganizationName("CameraWall")
    stage("QApplication ok")

    # ⛔ 不能用裸的 `from .wall import`：PyInstaller 把本文件当顶层脚本执行时
    # __main__ 没有父包，相对导入直接 ImportError（表现＝双击 exe 没反应）。
    # 这里补一条：把项目根塞进 sys.path，再用绝对导入兜底。
    try:
        from .wall import CameraWallWindow
    except ImportError:
        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _root not in sys.path:
            sys.path.insert(0, _root)
        from gui.wall import CameraWallWindow
    stage("importing CameraWallWindow ok, constructing")
    win = CameraWallWindow()
    stage("CameraWallWindow constructed")
    win.show()
    stage("show() done, entering exec")
    rc = app.exec()
    stage(f"exec returned rc={rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
