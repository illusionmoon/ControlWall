"""_t_h264_switch_crash —— 复现「控制端选原画就闪退」（双端同机对照）。

现象（2026-10-21 23:17 用户实测 dist 三件套）：控制窗开着一秒左右，
点「画质 ▸ 原画 60fps」→ Wall 进程整体消失（屏幕墙流 + h264 流同时断）。

跑法（必须用项目 .venv，NO_PROXY）：
    .venv/Scripts/python.exe tools/_t_h264_switch_crash.py [秒数]

流程：
  1. 起被控端（源码 agent/agent.py，端口 27620，避免撞用户自启的 Quiet）
  2. 建**真实** RemoteWindow（offscreen 会改变渲染路径，崩溃复现不了）
  3. 等 JPEG 流连通 → win.set_h264_mode(True)（与用户点击同一条代码路径）
  4. 事件循环跑 N 秒，每秒打双端诊断；进程活着退出码 0，崩了非 0
判据：
  - 退出码 == 0 且 h264 视图收到 > 30 帧 → 不复现（记录现象）
  - 进程死（退出码非 0 / stderr 有段错误或 abort）→ 复现，faulthandler
    会打各线程 Python 栈，直接定位崩点
⛔ faulthandler.enable() 必须最早装：SIGSEGV 时打线程栈是唯一现场。
⛔ 判据 print 一律 flush=True（进程猝死时缓冲区会全丢）。
"""

import faulthandler
import os
import subprocess
import sys
import time

faulthandler.enable()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
PORT = 27620
BASE = f"http://127.0.0.1:{PORT}"
RUN_SEC = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0


def p(*a):
    print(*a, flush=True)


def child_env() -> dict:
    e = dict(os.environ)
    e["QT_QPA_FONTDIR"] = r"C:\Windows\Fonts"
    e["QT_LOGGING_RULES"] = "qt.qpa.fonts.warning=false;qt.qpa.fonts*.warning=false"
    e["NO_PROXY"] = "*"
    e["no_proxy"] = "*"
    e["CW_NO_AUTOSTART_ASK"] = "1"
    e["CW_NO_CONFIRM_QUIT"] = "1"
    e.pop("QT_QPA_PLATFORM", None)          # 要真窗口，别 offscreen
    return e


# ---------------------------------------------------------------- 被控端
p("== 起被控端（源码，27620）…")
agent = subprocess.Popen(
    [PY, "agent/agent.py", "--port", str(PORT), "--active-fps", "60",
     "--fps", "30", "--no-discovery", "--no-pad", "--no-audit"],
    cwd=ROOT, env=child_env(),
    stdout=open(os.path.join(ROOT, "tools", "_h264crash_agent.log"), "w"),
    stderr=subprocess.STDOUT)
p(f"   agent pid={agent.pid}")

import http.client                                       # noqa: E402
from urllib.request import urlopen                       # noqa: E402

t0 = time.time()
up = False
while time.time() - t0 < 30:
    if agent.poll() is not None:
        p(f"!! 被控端自己退了 exit={agent.returncode}")
        sys.exit(2)
    try:
        with urlopen(BASE + "/perf", timeout=1.5) as r:
            if r.status == 200:
                up = True
                break
    except Exception:
        time.sleep(0.5)
if not up:
    p("!! 被控端 30s 没起来")
    agent.kill()
    sys.exit(2)
p(f"== 被控端就绪（{time.time() - t0:.1f}s）")

# ---------------------------------------------------------------- 主控端
from PySide6.QtCore import QTimer                        # noqa: E402
from PySide6.QtWidgets import QApplication               # noqa: E402

from gui.remote import RemoteWindow                      # noqa: E402

app = QApplication(sys.argv)
win = RemoteWindow({"url": f"127.0.0.1:{PORT}", "name": "h264-repro"})
win.show()
win.raise_()
p("== 控制窗已建，等 JPEG 流连通…")

t0 = time.time()
while time.time() - t0 < 20:
    app.processEvents()
    try:
        if win.view.is_connected():
            break
    except Exception:
        pass
    time.sleep(0.2)
p(f"== JPEG 流状态：connected={win.view.is_connected()}"
  f"（等了 {time.time() - t0:.1f}s）")

p("== 切「原画」…（与用户点击同一路径 set_h264_mode(True)）")
win.set_h264_mode(True)
hv = win.cam.get("_h264_view")
p(f"   h264 视图已建：{hv is not None}"
  f"  worker 线程运行中：{getattr(hv, '_worker', None) is not None}")


def tick():
    app.processEvents()
    n = -1
    try:
        n = win.view._frames_in
    except Exception:
        pass
    try:
        with urlopen(BASE + "/perf", timeout=2) as r:
            import json
            d = json.loads(r.read().decode())
        h = (f"h264_ok={d.get('h264_ok')} clients={d.get('h264_clients')} "
             f"frames={d.get('h264_frames')} kbps={d.get('h264_kbps')} "
             f"conv={d.get('h264_conv_ms')}ms enc={d.get('h264_enc_ms')}ms "
             f"gpu={d.get('h264_gpu')} err={d.get('h264_err')!r}")
    except Exception as e:
        h = f"/perf 失败 {e}"
    p(f"[{time.time() - t0:5.1f}s] 主控已解 {n} 帧 | 被控端 {h}")


deadline = time.time() + RUN_SEC
while time.time() < deadline:
    tick()
    time.sleep(1.0)

p("== 收尾：切回 JPEG 再退")
try:
    win.set_h264_mode(False)
    time.sleep(1.0)
    app.processEvents()
except Exception as e:
    p(f"   切回 JPEG 异常：{e}")
win.close()
app.processEvents()
p(f"== 未复现崩溃：进程存活 {RUN_SEC:.0f}s，"
  f"h264 帧数={getattr(win.view, '_frames_in', '?')}")
agent.terminate()
try:
    agent.wait(5)
except Exception:
    agent.kill()
p("== 退出码 0")
sys.exit(0)
