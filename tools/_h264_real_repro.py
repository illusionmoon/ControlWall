"""一次性复现：真墙场景（控制窗直连真实远程 agent 192.168.1.109）切原画。

对齐 2026-10-23 用户实况：1918 会话日志 `set_h264_mode: starting h264 stream`
之后 worker 从未连上（无 [h264] breadcrumb）。带 worker 状态诊断 + UI 看门狗。
"""
import faulthandler
import os
import sys
import threading
import time

os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

CAM = {"name": "DESKTOP-EXAMPLE1", "ip": "192.168.1.109", "port": 27610}


def main() -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from gui.remote import RemoteWindow

    app = QApplication(sys.argv)
    win = RemoteWindow(CAM, "ghost", False, None)
    win.show()
    print("[repro] RemoteWindow 已开（192.168.1.109），等 JPEG 流…", flush=True)

    state = {"t": time.time(), "dumped": False}

    def _beat():
        state["t"] = time.time()

    hb = QTimer(app)
    hb.setInterval(500)
    hb.timeout.connect(_beat)
    hb.start()

    def _watch():
        while not state["dumped"]:
            time.sleep(2)
            gap = time.time() - state["t"]
            if gap > 15 and not state["dumped"]:
                state["dumped"] = True
                log = os.path.join(os.environ.get("TEMP", "."),
                                   "CameraWall_wall_crash.log")
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"[repro][hang] UI {gap:.0f}s，全线程栈：\n")
                    faulthandler.dump_traceback(f)
                print(f"[repro] HANG {gap:.0f}s", flush=True)
                os._exit(2)

    threading.Thread(target=_watch, daemon=True).start()

    def later(ms, fn):
        QTimer.singleShot(ms, fn)

    def diag():
        v = win.cam.get("_h264_view")
        w = getattr(v, "_worker", None) if v is not None else None
        print(f"[repro] view={'Y' if v is not None else 'N'} "
              f"status={getattr(v, '_status', None)!r} "
              f"worker_running={w.isRunning() if w is not None else None} "
              f"worker_finished={w.isFinished() if w is not None else None}",
              flush=True)
        later(4000, diag)

    def toggle():
        print("[repro] set_h264_mode(True)", flush=True)
        win.set_h264_mode(True)
        later(5000, diag)
        later(40000, lambda: (print("[repro] NO-CRASH：40s 无崩", flush=True),
                              app.quit()))

    later(8000, toggle)      # 等 JPEG 流连上
    rc = app.exec()
    print(f"[repro] exec rc={rc}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
