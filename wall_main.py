# -*- coding: utf-8 -*-
"""主控端（屏幕墙）独立入口 —— 供 PyInstaller 打包用。

gui/__main__.py 在 `python -m gui` 下没问题，但被 PyInstaller 当顶层脚本
执行时 __main__ 没有父包，相对导入会失败；这里用顶层 `from gui.wall import`
规避，同时保留崩溃日志落盘。
"""
from __future__ import annotations

import faulthandler
import os
import sys
import traceback

_STAGE = os.path.join(os.environ.get("TEMP", os.getcwd()),
                     "CameraWall_wall_crash.log")


def stage(msg: str) -> None:
    try:
        with open(_STAGE, "a", encoding="utf-8") as f:
            f.write(f"[stage] {msg}\n")
    except Exception:
        pass


def _install_crash_capture() -> None:
    """让「闪退」留下现场（2026-10-22 用户实测原画闪退，双端都查不出崩点）。

    窗口版 exe（runw 引导）没有控制台：Python 的 traceback、Qt 的
    "Qt has caught an exception"、段错误的崩栈全都没处去 —— 之前排查
    「选原画就闪退」只能看到 stage 日志停在 "show() done, exec"，
    崩因完全抓瞎。三路全接上：
      1. faulthandler → 同一文件：SIGSEGV/SIGABRT（含 Qt qFatal 的 abort）
         崩时 dump **所有线程**的 Python 栈，崩溃点直接可见；
      2. stderr → 同一文件：PySide6 在槽里抛未处理异常时会往 stderr 打
         traceback，窗口版里这些输出 otherwise 全部丢失；
      3. excepthook（原有）：顶层未处理异常。
    ⛔ 文件用追加模式且行缓冲：崩得再快也能落盘。
    """
    try:
        fh = open(_STAGE, "a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=fh, all_threads=True)
        _KEEP.append(fh)                     # 防被 GC 关掉
    except Exception:
        pass
    try:
        sys.stderr = open(_STAGE, "a", encoding="utf-8", buffering=1)
        _KEEP.append(sys.stderr)
    except Exception:
        pass


def _install_hang_watchdog() -> None:
    """UI 线程卡死看门狗：把「未响应」变成可诊断的全线程栈转储。

    2026-10-23 用户实测「控制端切画质未响应退出」：崩溃日志停在
    "show() done, exec" 之后一片空白 —— 段错误 faulthandler 会转储，
    **纯挂死没有任何事件**，最后只看到进程消失，查无可查。
    这里：UI 线程每轮事件循环经 QTimer 更新心跳；独立线程每 2s 检查，
    超过阈值（默认 20s，CW_HANG_WATCHDOG_SEC 可调，<=0 关闭）没心跳
    = UI 线程卡死 → dump 所有线程栈进同一份崩溃日志，然后退出看门狗。
    ⛔ 看门狗线程绝不碰 Qt（只读心跳变量 + faulthandler）。
    ⛔ 阈值别调太短：开控制窗/重连流最坏会阻塞 UI 数秒，误报比漏报糟。
    """
    import threading
    import time as _time
    try:
        limit = float(os.environ.get("CW_HANG_WATCHDOG_SEC", "20") or 20)
    except (TypeError, ValueError):
        limit = 20.0
    if limit <= 0:
        return None
    state = {"t": _time.time(), "dumped": False}
    globals()["_HEARTBEAT"] = state

    def _beat() -> None:
        state["t"] = _time.time()

    def _watch() -> None:
        while True:
            _time.sleep(2)
            if state["dumped"]:
                return
            gap = _time.time() - state["t"]
            if gap > limit:
                state["dumped"] = True
                stage(f"[hang] UI 线程 {gap:.0f}s 无响应（疑似卡死），"
                      f"转储全部线程栈")
                try:
                    if _KEEP:
                        faulthandler.dump_traceback(_KEEP[0])
                    else:
                        faulthandler.dump_traceback()
                except Exception:
                    pass

    threading.Thread(target=_watch, daemon=True).start()
    return _beat


_KEEP: list = []


def parse_cli(argv: list) -> dict:
    """命令行开关（借鉴源有 --screen / --debug，我们以前完全没有）。

      --screen N      开机就停在第 N 块显示器（1 起数），并记住
      --fullscreen    直接全屏
      --debug         打印调试日志（Qt 消息 + 扫描/连接事件）
      --no-scan       这次启动不做局域网扫描（离线演示/排障用）
    解析结果写回 ini 的只有 --screen（"记住"是借鉴源的语义：
    值班机固定插在某块屏上，每次都要手动拖过去太蠢）。
    """
    out = {"screen": 0, "fullscreen": False, "debug": False, "no_scan": False}
    i = 0
    n = len(argv)
    while i < n:
        a = str(argv[i] or "").strip().lower()
        if a in ("--screen", "-s") and i + 1 < n:
            try:
                out["screen"] = int(str(argv[i + 1]))
            except ValueError:
                out["screen"] = 0
            i += 2
            continue
        if a == "--fullscreen":
            out["fullscreen"] = True
        elif a == "--debug":
            out["debug"] = True
        elif a == "--no-scan":
            out["no_scan"] = True
        i += 1
    return out


def main() -> int:
    # --probe-h264：子进程探测快速通道（gui/remote._h264_supported_isolated
    # 用它把 MFT 枚举隔离出墙进程——枚举与 Qt 并发会崩/挂，2026-10-23 实测）。
    # 纯打印快进快出，不建 QApplication。
    if "--probe-h264" in sys.argv[1:]:
        _install_crash_capture()
        try:
            from gui.mfdec import h264_supported
            sys.stdout.write("1" if h264_supported() else "0")
        except Exception:
            sys.stdout.write("0")
        return 0
    # --h264-decoder：解码子进程入口（MF 永不进墙进程，2026-10-23）。
    if "--h264-decoder" in sys.argv[1:]:
        from gui.h264dec_child import main as _dec_main
        return _dec_main()
    from PySide6.QtWidgets import QApplication

    _install_crash_capture()
    # ⛔ 会话第一行先报版本：崩溃日志是**跨版本追加**的同一份文件，旧 build
    #    写的行会一直留在文件里；不报版本就分不清哪段日志出自哪个 exe
    #    （2026-10-22 用户实测教训：拿旧版日志分析新版崩溃，白猜）。
    #    BUILD_ID 由 tools/build.py 打包时写进 version.py。
    try:
        from version import BUILD_ID
    except Exception:
        BUILD_ID = "unknown"
    stage(f"===== ControlWallWall build {BUILD_ID} start "
          f"pid={os.getpid()} exe={sys.executable} =====")
    sys.excepthook = lambda t, v, tb: stage(
        "[excepthook]\n" + "".join(traceback.format_exception(t, v, tb)))
    stage("importing QApplication")
    app = QApplication(sys.argv)
    app.setApplicationName("ControlWall 屏幕墙")
    stage("QApplication ok")
    # 挂死看门狗的心跳 QTimer 必须在 QApplication **之后**建（2026-10-23
    # 实测：放前面引用还没赋值的 app → UnboundLocalError，墙起不来）。
    _beat = _install_hang_watchdog()
    if _beat is not None:
        from PySide6.QtCore import QTimer
        hb = QTimer(app)                  # 挂在 app 上，进程存活期间一直跳
        hb.setInterval(500)
        hb.timeout.connect(_beat)
        hb.start()

    cli = parse_cli(sys.argv[1:])
    if cli["debug"]:
        os.environ["CW_DEBUG"] = "1"
        try:                                  # Qt 自己的警告/调试也放开
            from PySide6.QtCore import QLoggingCategory
            QLoggingCategory.setFilterRules("*.debug=true\nqt.*.debug=true")
        except Exception:
            pass
        stage("debug 模式：开")

    from gui.wall import CameraWallWindow
    stage("importing CameraWallWindow ok, constructing")
    win = CameraWallWindow()
    # --no-scan：这次不扫（离线演示/排障：别让背景扫描干扰）
    if cli["no_scan"]:
        try:
            win._scan_timer.stop()
            win.act_autoscan.setChecked(False)
        except Exception:
            pass
    stage("constructed, show()")
    win.show()
    # --screen N：挪到第 N 块屏（1 起数）。挪完写回 ini，下次开机自己就在这。
    if cli["screen"] > 0:
        try:
            win.apply_start_screen(cli["screen"])
        except Exception as e:
            stage(f"apply_start_screen 失败：{e}")
    if cli["fullscreen"]:
        try:
            win.showFullScreen()
        except Exception:
            pass
    stage("show() done, exec")
    rc = app.exec()
    stage(f"exec returned rc={rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
