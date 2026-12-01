"""_oldrun —— 用「用户机器上那份 21:18 旧代码」跑原画切换复现。

背景：用户在 192.168.1.109 跑的是 21:18 的 Wall build；本地 22:22 修过
cwmf.H264Decoder._open（显式设 NV12 输出类型，+740B）与 drain。
两个 build 的 h264view 都已是 QImage 渲染（旧假设“GL 版”被解包证伪）。

做法：从旧 exe 解出的 .pyc（marshal code object）直接装进当前进程
（Python 3.13 同版本，字节码兼容），替换 gui.mfdec / gui.h264view / cwmf，
其余（remote/view/tile…）用当前源码（与用户版逐字节一致，remote.py
21:10 后没再动）。然后走与用户完全相同的路径：建 RemoteWindow →
等 JPEG 连通 → set_h264_mode(True) → 事件循环 N 秒。
⛔ .pyc 是 PyInstaller 解出来的**无头** marshal（没有 16 字节 pyc 头），
   marshal.loads 后 exec，别当普通 pyc 读。
⛔ cwmf 必须先于任何 import cwmf 的模块装好（mfdec 的 sys.path 兜底
   指向解出目录，不对）。
⛔ faulthandler 最早开；print flush=True。
"""

import faulthandler
import marshal
import os
import sys
import time
import types

faulthandler.enable()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLD = os.path.join(ROOT, "tools", "_extract_old21")
sys.path.insert(0, ROOT)

PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
PORT = 27620
BASE = f"http://127.0.0.1:{PORT}"
RUN_SEC = float(sys.argv[1]) if len(sys.argv) > 1 else 25.0


def p(*a):
    print(*a, flush=True)


def load_pyc(rel: str, modname: str):
    """把解出的无头 pyc 装成模块。rel 如 'gui/h264view'。"""
    path = os.path.join(OLD, rel + ".pyc")
    with open(path, "rb") as f:
        code = marshal.loads(f.read())
    mod = types.ModuleType(modname)
    mod.__file__ = path[:-4] + ".py"      # 让模块内 __file__ 运算有合理值
    mod.__package__ = modname.rpartition(".")[0]
    sys.modules[modname] = mod
    exec(code, mod.__dict__)
    return mod


def child_env() -> dict:
    e = dict(os.environ)
    e["QT_QPA_FONTDIR"] = r"C:\Windows\Fonts"
    e["QT_LOGGING_RULES"] = "qt.qpa.fonts.warning=false;qt.qpa.fonts*.warning=false"
    e["NO_PROXY"] = "*"
    e["no_proxy"] = "*"
    e["CW_NO_AUTOSTART_ASK"] = "1"
    e["CW_NO_CONFIRM_QUIT"] = "1"
    e.pop("QT_QPA_PLATFORM", None)
    return e


# ---------------------------------------------------------------- 被控端
import subprocess

p("== 起被控端（源码，27620）…")
agent = subprocess.Popen(
    [PY, "agent/agent.py", "--port", str(PORT), "--active-fps", "60",
     "--fps", "30", "--no-discovery", "--no-pad", "--no-audit"],
    cwd=ROOT, env=child_env(),
    stdout=open(os.path.join(ROOT, "tools", "_oldrun_agent.log"), "w"),
    stderr=subprocess.STDOUT)
p(f"   agent pid={agent.pid}")

from urllib.request import urlopen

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

# ---------------------------------------------------------------- 装旧模块
p("== 装载 21:18 旧代码（cwmf / gui.mfdec / gui.h264view）…")
old_cwmf = load_pyc("cwmf", "cwmf")
p(f"   cwmf: MF_VERSION={hex(old_cwmf.MF_VERSION)} "
  f"ensure_com={'thread-local' if hasattr(old_cwmf._tls, 'mf_started') else '?'}")
old_mfdec = load_pyc("gui/mfdec", "gui.mfdec")
old_h264 = load_pyc("gui/h264view", "gui.h264view")
p(f"   gui.mfdec.H264Decoder={old_mfdec.H264Decoder}")
p(f"   gui.h264view.H264View={old_h264.H264View}")

# ---------------------------------------------------------------- 主控端
from PySide6.QtCore import QTimer                        # noqa: E402
from PySide6.QtWidgets import QApplication               # noqa: E402

app = QApplication(sys.argv)
from gui.remote import RemoteWindow                      # noqa: E402

p("== 建控制窗（RemoteWindow 会用已装载的旧 h264view）…")
win = RemoteWindow({"url": f"127.0.0.1:{PORT}", "name": "old-run"})
win.show()
win.raise_()
p("== 等 JPEG 流连通…")

t0 = time.time()
while time.time() - t0 < 20:
    app.processEvents()
    try:
        if win.view.is_connected():
            break
    except Exception:
        pass
    time.sleep(0.2)
p(f"== JPEG connected={win.view.is_connected()}（{time.time() - t0:.1f}s）")

p("== 切「原画」（旧代码路径）…")
win.set_h264_mode(True)
hv = win.cam.get("_h264_view")
p(f"   h264 视图：{type(hv).__module__}.{type(hv).__name__}"
  f"  worker={getattr(hv, '_worker', None) is not None}")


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
        h = (f"clients={d.get('h264_clients')} frames={d.get('h264_frames')} "
             f"err={d.get('h264_err')!r}")
    except Exception as e:
        h = f"/perf 失败 {e}"
    p(f"[{time.time() - t0:5.1f}s] 主控已解 {n} 帧 | 被控端 {h}")


deadline = time.time() + RUN_SEC
while time.time() < deadline:
    tick()
    time.sleep(1.0)

p(f"== {RUN_SEC:.0f}s 旧代码未崩：主控帧数={getattr(win.view, '_frames_in', '?')}")
agent.terminate()
try:
    agent.wait(5)
except Exception:
    agent.kill()
sys.exit(0)
