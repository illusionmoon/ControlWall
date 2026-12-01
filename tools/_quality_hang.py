"""一次性复现 v2：墙 + 控制窗 + 假远程 agent，切画质「未响应退出」。

忠实用户场景：屏幕墙开着（格子还在同一 agent 上拉流）→ 双击开控制窗 →
切清晰度/流畅度/原画。假远程 agent 用 127.0.0.2:27612（墙的防回环闸只认
127.0.0.1 与真实网卡 IP，127.0.0.2 会被当成远程机器 —— 正好用来复现）。
自带 UI 心跳看门狗：15s 无心跳 = 卡死 → faulthandler 全线程栈转储 +
退出码 2。正常走完 = NO-HANG，退出码 0。
⛔ 不动用户真 hosts.json：备份→改写→用完还原。
"""
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import threading
import time

os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

HOSTS = os.path.join(_ROOT, "CameraWall-hosts.json")
CAM = {"name": "fake-remote", "ip": "127.0.0.2", "port": 27612}
FAKE_PORT = 27612


def main() -> int:
    # 1) 假远程 agent
    agent = subprocess.Popen(
        [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
         "--port", str(FAKE_PORT), "--no-pad", "--no-discovery",
         "--backend", "auto", "--active-fps", "30", "--fps", "8",
         "--name", "fake-remote"],
        cwd=_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # 2) hosts.json 备份→改写
    backup = HOSTS + ".reprobak"
    shutil.copyfile(HOSTS, backup)
    try:
        with open(HOSTS, "w", encoding="utf-8") as f:
            json.dump([CAM], f)

        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        from gui.wall import CameraWallWindow

        app = QApplication(sys.argv)
        win = CameraWallWindow()
        win._scan_timer.stop()                 # 别扫局域网（免动用户 hosts）
        win.act_autoscan.setChecked(False)
        win.show()
        print("[repro] 墙已起，等格子连上假远程 agent…", flush=True)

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
                        f.write(f"[repro][hang] UI 线程 {gap:.0f}s 无响应，"
                                f"全线程栈转储：\n")
                        faulthandler.dump_traceback(f)
                    print(f"[repro] HANG（{gap:.0f}s），栈已写入 {log}",
                          flush=True)
                    os._exit(2)

        threading.Thread(target=_watch, daemon=True).start()

        def later(ms, fn):
            QTimer.singleShot(ms, fn)

        def chain(tries=0):
            # 诊断：拒绝时把格子状态打出来，并重试最多 10 次（每 3s）
            idx = next((i for i, c in enumerate(win.cams)
                        if win._base(c) == win._base(CAM)), -1)
            tile = win.tiles[idx] if 0 <= idx < len(win.tiles) else None
            st = None
            if tile is not None:
                try:
                    st = (tile.is_connected(), getattr(tile, "_status", None),
                          getattr(tile, "status", None))
                except Exception as e:
                    st = f"ERR {e}"
            print(f"[repro] open_remote 尝试 {tries}: cams={len(win.cams)} "
                  f"tile_state={st} agent_alive={agent.poll() is None}",
                  flush=True)
            rw = win.open_remote(CAM)
            if rw is None:
                if tries < 10:
                    later(3000, lambda: chain(tries + 1))
                else:
                    print("[repro] FAIL open_remote 一直被拒", flush=True)
                    app.quit()
                return
            print("[repro] 控制窗已开，开始切画质序列", flush=True)

            def q1():
                print("[repro] set_quality(60)", flush=True)
                rw.set_quality(60)
                later(6000, lambda: (print("[repro] set_quality(85)", flush=True),
                                     rw.set_quality(85), later(6000, f1)))

            def f1():
                print("[repro] set_fps(60)", flush=True)
                rw.set_fps(60)
                later(8000, lambda: (print("[repro] set_fps(30)", flush=True),
                                     rw.set_fps(30), later(6000, h1)))

            def h1():
                print("[repro] set_h264_mode(True)", flush=True)
                rw.set_h264_mode(True)
                later(20000, lambda: (
                    print("[repro] set_h264_mode(False)", flush=True),
                    rw.set_h264_mode(False), later(10000, finish)))

            def finish():
                print("[repro] NO-HANG：全序列走完", flush=True)
                app.quit()

            later(3000, q1)      # 等控制窗自己的流连上

        # 等格子绿（tile.is_connected）
        def wait_tile():
            for i, c in enumerate(win.cams):
                t = win.tiles[i] if i < len(win.tiles) else None
                if t is not None and t.is_connected():
                    later(1000, chain)
                    return
            later(1000, wait_tile)

        later(2000, wait_tile)
        # 60s 还连不上就放弃（别干等）
        QTimer.singleShot(60000, lambda: (
            print("[repro] FAIL 60s 格子没连上", flush=True), app.quit()))

        rc = app.exec()
        print(f"[repro] exec rc={rc}", flush=True)
        return 0
    finally:
        try:
            agent.kill()
        except Exception:
            pass
        shutil.copyfile(backup, HOSTS)
        os.remove(backup)


if __name__ == "__main__":
    sys.exit(main())
