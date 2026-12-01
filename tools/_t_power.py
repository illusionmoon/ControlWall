# -*- coding: utf-8 -*-
"""远程电源（锁定 / 注销 / 重启 / 关机）的判据 —— 2026-10-11 新增。

⛔⛔ 安全底线：**本脚本绝不能真的关机/重启/注销任何机器**。
所有系统 API（LockWorkStation / ExitWindowsEx / shutdown.exe）都在这里换成
只做记录的假实现，判据看的是"打算怎么调"和"回了什么"，不是真的执行了。

判据要点（外部可观测，不靠"没抛异常"）：
  1. 不认识的 action 必须报错，且**一次系统 API 都不许碰**；
  2. lock 只能走锁屏，绝不能顺手把机器关掉（flags 里不许出现关机位）；
  3. reboot/shutdown 的标志位必须正确（EWX_REBOOT=2 / EWX_SHUTDOWN=1）；
  4. force 要真的并上 EWX_FORCE=4；
  5. ExitWindowsEx 失败要退回 shutdown.exe（how == "shell"），不是直接认输；
  6. 两条路都失败必须 ok=False + error（绝不假成功）；
  7. delay 越界要夹到 0~600，不能原样传给系统；
  8. 主控端：点了关机但**没确认** → 一个 /power 包都不许发出去。
"""
from __future__ import annotations

import ast
import io
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ.setdefault("CW_NO_AUTOSTART_ASK", "1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT", "1")

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

PASS: list = []
FAIL: list = []


def ck(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


import agent.agent as A                                  # noqa: E402

# ⛔ 先把系统 API 全换成记录器 —— 这一步必须在任何用例之前，
#    否则一个手滑就把开发机关了。
CALLS: list = []


def _rec(tag):
    def _f(*a, **k):
        CALLS.append((tag, a))
        return True
    return _f


A._win_lock = _rec("lockws")
A._win_lock_fallback = _rec("rundll32")
A._win_exit = _rec("exitwindows")
A._enable_shutdown_priv = _rec("priv")
A._shell_power = _rec("shell")

# ---------------------------------------------------------------- 1. 非法 action
CALLS.clear()
r = A._power_do("format")
ck("不认识的 action 必须报错", (not r.get("ok")) and bool(r.get("error")), str(r)[:90])
ck("不认识的 action 绝不碰系统 API", CALLS == [], str(CALLS))
CALLS.clear()
r0 = A._power_do("")
ck("空 action 也要报错", not r0.get("ok"))
ck("空 action 也不碰系统", CALLS == [], str(CALLS))

# ---------------------------------------------------------------- 2. 锁屏
CALLS.clear()
r = A._power_do("lock")
ck("锁定成功并回执", bool(r.get("ok")) and r.get("action") == "lock", str(r)[:90])
ck("锁定走的是 LockWorkStation（不是关机那条路）",
   CALLS == [("lockws", ())], str(CALLS))

# 第一条路失败 → 退回 rundll32
CALLS.clear()
A._win_lock = lambda: False
r = A._power_do("lock")
ck("LockWorkStation 失败时退回 rundll32",
   bool(r.get("ok")) and r.get("how") == "rundll32", str(r)[:100])
A._win_lock = _rec("lockws")

# 两条路都失败 → 如实报错
CALLS.clear()
A._win_lock = lambda: False
A._win_lock_fallback = lambda: False
r = A._power_do("lock")
ck("锁定两条路都失败 → ok=False 且带 error",
   (not r.get("ok")) and bool(r.get("error")), str(r)[:110])
A._win_lock = _rec("lockws")
A._win_lock_fallback = _rec("rundll32")

# ---------------------------------------------------------------- 3/4. 重启关机标志位
CALLS.clear()
r = A._power_do("reboot")
_ewx = [c for c in CALLS if c[0] == "exitwindows"]
ck("重启会调 ExitWindowsEx", bool(_ewx), str(CALLS))
ck("重启标志位 = EWX_REBOOT(2)", _ewx and _ewx[0][1][0] == 0x2,
   str(_ewx[0][1] if _ewx else None))
ck("重启前会先尝试提权（SeShutdownPrivilege）",
   any(c[0] == "priv" for c in CALLS), str([c[0] for c in CALLS]))

CALLS.clear()
r = A._power_do("shutdown")
_ewx = [c for c in CALLS if c[0] == "exitwindows"]
ck("关机标志位 = EWX_SHUTDOWN(1)", _ewx and _ewx[0][1][0] == 0x1,
   str(_ewx[0][1] if _ewx else None))

CALLS.clear()
r = A._power_do("logoff")
_ewx = [c for c in CALLS if c[0] == "exitwindows"]
ck("注销标志位 = EWX_LOGOFF(0)", _ewx and _ewx[0][1][0] == 0x0,
   str(_ewx[0][1] if _ewx else None))

CALLS.clear()
r = A._power_do("reboot", force=True)
_ewx = [c for c in CALLS if c[0] == "exitwindows"]
ck("force 要并上 EWX_FORCE(4) → 标志位 = 6",
   _ewx and _ewx[0][1][0] == 0x6, str(_ewx[0][1] if _ewx else None))

# ---------------------------------------------------------------- 5/6. 兜底与失败
CALLS.clear()
A._win_exit = lambda flags: False
r = A._power_do("shutdown")
ck("ExitWindowsEx 失败 → 退回 shutdown.exe",
   bool(r.get("ok")) and r.get("how") == "shell", str(r)[:110])
ck("兜底时会把 delay 传给 shutdown.exe",
   ("shell", ("shutdown", 0)) in CALLS, str(CALLS))

A._shell_power = lambda action, delay: False
r = A._power_do("shutdown")
ck("两条路都失败 → ok=False 且带 error（绝不假成功）",
   (not r.get("ok")) and bool(r.get("error")), str(r)[:110])
A._win_exit = _rec("exitwindows")
A._shell_power = _rec("shell")

# ---------------------------------------------------------------- 7. delay 夹紧
CALLS.clear()
r = A._power_do("shutdown", delay=99999)
ck("delay 上限夹到 600", r.get("delay") == 600, str(r.get("delay")))
CALLS.clear()
r = A._power_do("shutdown", delay=-5)
ck("负 delay 夹到 0", r.get("delay") == 0, str(r.get("delay")))
CALLS.clear()
r = A._power_do("shutdown", delay="abc")
ck("非数字 delay 当 0 处理（不能传脏值给系统）",
   bool(r.get("ok")) and r.get("delay") == 0, str(r)[:110])

# 注销没有"延迟"这个说法，delay 不该影响它的成功与否
r = A._power_do("logoff", delay=30)
ck("注销也能正常发出（delay 对它无意义但不该报错）", bool(r.get("ok")), str(r)[:90])

# ---------------------------------------------------------------- 8. 路由挂上了
_src = io.open(os.path.join(_ROOT, "agent", "agent.py"), encoding="utf-8").read()
_tree = ast.parse(_src)
_in_post = False
_ok_whitelist = False
_ok_token = False
for _n in ast.walk(_tree):
    if isinstance(_n, ast.FunctionDef) and _n.name == "do_POST":
        for _sub in ast.walk(_n):
            if isinstance(_sub, ast.Constant) and isinstance(_sub.value, str) \
                    and _sub.value == "/power":
                _ok_whitelist = True
            if isinstance(_sub, ast.Constant) and isinstance(_sub.value, str) \
                    and _sub.value == "bad token":
                _ok_token = True
        _in_post = True
ck("do_POST 白名单里挂了 /power", _in_post and _ok_whitelist)
ck("/power 路径里要求 token（设了口令时）", _ok_token)

# ---------------------------------------------------------------- 9. 主控端必须确认
from PySide6.QtWidgets import QApplication, QMessageBox, QInputDialog  # noqa: E402
app = QApplication.instance() or QApplication([])

import gui.remote as R                                   # noqa: E402

_sent = {"n": 0, "path": "", "body": b""}
R.RemoteWindow._http_async = lambda self, m, p, body=None, on_done=None: (
    _sent.__setitem__("n", _sent["n"] + 1),
    _sent.__setitem__("path", p),
    _sent.__setitem__("body", body or b"")) and None

win = R.RemoteWindow.__new__(R.RemoteWindow)
win.cam = {"name": "8802", "ip": "10.255.255.1", "port": 27610, "token": ""}
win._rec = None
# ⛔ 用 __new__ 造的窗口没有 C++ 底座，任何 Qt 调用（含 statusBar()）都会抛
#    "libshiboken: '__init__' method of object's base class not called" ——
#    那样 power() 会在半路炸掉，"绝不能发包"这条就变成"因为崩了才没发"，
#    判据等于没判。所以这里必须先把状态栏桩上。
class _FakeStatusBar:
    def __init__(self) -> None:
        self.msgs: list = []

    def showMessage(self, m, t=0) -> None:
        self.msgs.append(m)


_sb = _FakeStatusBar()
win.statusBar = lambda: _sb

# 场景 A：点了关机，确认框选「否」→ 一个包都不许发
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)
QInputDialog.getInt = staticmethod(lambda *a, **k: (30, False))
_sent["n"] = 0
try:
    win.power("shutdown")
except Exception as e:
    ck("关机（用户选否）不应抛异常", False, str(e))
ck("关机但用户选「否」→ 绝不发 /power", _sent["n"] == 0, f"发了 {_sent['n']} 次")

# 场景 B：确认了，但倒计时框选取消 → 同样不许发
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
QInputDialog.getInt = staticmethod(lambda *a, **k: (30, False))
_sent["n"] = 0
try:
    win.power("reboot")
except Exception as e:
    ck("重启（倒计时取消）不应抛异常", False, str(e))
ck("重启但倒计时框取消 → 绝不发 /power", _sent["n"] == 0, f"发了 {_sent['n']} 次")

# 场景 C：全程确认 → 必须真的发出去，且 action 正确
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
QInputDialog.getInt = staticmethod(lambda *a, **k: (45, True))
_sent["n"] = 0
try:
    win.power("shutdown")
except Exception as e:
    ck("确认后关机不应抛异常", False, str(e))
ck("确认后必须真的发出 /power", _sent["n"] == 1 and _sent["path"] == "/power",
   f"{_sent['n']} 次 / {_sent['path']}")
import json as _json                                     # noqa: E402
try:
    _body = _json.loads(_sent["body"].decode("utf-8"))
except Exception:
    _body = {}
ck("发出的包里 action/shutdown 正确",
   _body.get("action") == "shutdown", str(_body))
ck("倒计时 45 秒要带过去", _body.get("delay") == 45, str(_body.get("delay")))

# 场景 D：锁屏不需要确认框（不结束程序、不丢数据）→ 直接发
QMessageBox.question = staticmethod(
    lambda *a, **k: (_sent.__setitem__("asked", True), QMessageBox.No)[1])
_sent["n"] = 0
_sent["asked"] = False
try:
    win.power("lock")
except Exception as e:
    ck("锁屏不应抛异常", False, str(e))
ck("锁屏不用弹确认框（不丢数据，弹了反而添乱）",
   (not _sent.get("asked")) and _sent["n"] == 1, f"弹了={_sent.get('asked')}")
try:
    _b2 = _json.loads(_sent["body"].decode("utf-8"))
except Exception:
    _b2 = {}
ck("锁屏的包 action=lock", _b2.get("action") == "lock", str(_b2))

# 场景 E：被控端拒绝（400）要有失败提示，不能显示"已关机"
_msgs = []
win.statusBar = lambda: type("S", (), {"showMessage": lambda self, m, t=0: _msgs.append(m)})()
R.RemoteWindow._http_async = lambda self, m, p, body=None, on_done=None: (
    on_done(400, '{"error":"policy denied"}'.encode("utf-8")) if on_done else None)
try:
    win.power("lock")
except Exception as e:
    ck("回执 400 不应抛异常", False, str(e))
ck("被控端拒绝时要说失败（不能显示「已锁定」）",
   any("失败" in m for m in _msgs), str(_msgs[:1]))

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
for f in FAIL:
    print("  失败：" + f, flush=True)
os._exit(1 if FAIL else 0)
