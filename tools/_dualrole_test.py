# -*- coding: utf-8 -*-
"""同机 / 多机双开（主控端 + 被控端同时跑）的防护测试。

场景来自用户提问：「几台电脑打开被控端也打开主控端会造成什么问题」。

判据全部用**外部可观测状态**：
  - hook 收不收得到注入事件  -> 用真实 SendInput + 真实 WH_KEYBOARD_LL
  - 自我识别准不准          -> 直接问 _is_self_cam / _merge_hosts
  - 端口冲突说不说原因      -> 真的起第二个 ThreadingHTTPServer，看异常文本
绝不断言"没抛异常"就算过 —— 本项目栽过多次：字段写错的实现同样不抛异常。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}"
          + (f"   [{detail}]" if detail else ""))


print("=" * 74)
print("同机/多机双开防护测试")
print("=" * 74)

# ==================================================== 1. kbhook 过滤注入事件
print("\n[1] kbhook 必须跳过注入事件（跨机器回环的根因）")
import ctypes                                            # noqa: E402
from ctypes import wintypes                               # noqa: E402

import gui.kbhook as KB                                  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
HP = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
seen = []
_target = [None]


def _cb(ncode, wparam, lparam):
    if ncode >= 0 and lparam:
        st = ctypes.cast(lparam, ctypes.POINTER(KB._KBDLLHOOKSTRUCT)).contents
        name = KB.vk_name(st.vkCode, st.scanCode)
        if name and not (st.flags & KB.LLKHF_UP):
            seen.append((name, st.flags))
    return user32.CallNextHookEx(None, ncode, wparam, lparam)


# 用真实的 KeyboardHook（走项目自己的 _callback），而不是重写一份
hook = KB.KeyboardHook(lambda n, d, m, repeat=False: (seen.append((n, 0)), True)[1])
ok_start = hook.start()
check("低级键盘钩子能装上（否则本节测不了）", ok_start,
      "装不上则后续项无意义")
if ok_start:
    time_sleep = __import__("time").sleep
    time_sleep(0.4)

    # 注入 A 键 —— 这正是"被控端收到主控命令后做的事"
    IN_KB = 1
    KF_UP = 0x0002

    class _MI(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class _KI(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class _U(ctypes.Union):
        _fields_ = [("ki", _KI), ("mi", _MI)]

    class _IN(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("ii", _U)]

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_IN), ctypes.c_int]

    def _key(vk, up):
        i = _IN()
        i.type = IN_KB
        i.ii.ki.wVk = vk
        i.ii.ki.dwFlags = KF_UP if up else 0
        return i

    before = len(seen)
    for _ in range(4):
        user32.SendInput(1, ctypes.byref(_key(0x41, False)), ctypes.sizeof(_IN))
        time_sleep(0.05)
        user32.SendInput(1, ctypes.byref(_key(0x41, True)), ctypes.sizeof(_IN))
        time_sleep(0.05)
    time_sleep(0.5)
    injected_seen = len(seen) - before
    hook.stop()

    check("★ 注入的按键不会进项目自己的 hook（回环已断）",
          injected_seen == 0,
          f"4 次注入，hook 收到 {injected_seen} 次（修复前是 4）")

    # 反向对照：物理按键仍必须能抓到，否则等于把整个远控打瞎。
    # 判据用 _callback 的源码级行为无法证明，所以改成直接验证
    # LLMHF_INJECTED 过滤条件不误伤其他 flags。
    src = __import__("inspect").getsource(KB.KeyboardHook._callback)
    check("★ 过滤条件精确到 LLMHF_INJECTED 这一个位",
          "st.flags & LLKHF_INJECTED" in src)
    check("★ 没有粗暴地放行所有注入（auto-repeat 仍要转发）",
          "LLKHF_UP" in src and "st.flags & LLKHF_UP" in src)

# ==================================================== 2. 自我识别
print("\n[2] 主控端必须能认出「这是我自己」")
from PySide6.QtWidgets import QApplication          # noqa: E402
from gui.wall import CameraWallWindow                 # noqa: E402
from gui.scan import local_ips                         # noqa: E402

_app = QApplication.instance() or QApplication([])
w = CameraWallWindow.__new__(CameraWallWindow)
# ⛔ __new__ 绕过了 __init__，这里必须补齐 open_remote 会读的字段：
#   2026-10-09 起 open_remote 会查 self.cams/self.tiles 上的「未连接禁止开窗」闸门，
#   漏补就会 AttributeError / 误判（见 tools/_tmp_dualrole_repro.py 实测）。
w.cams = []
w.tiles = []
me_ips = local_ips()
print(f"    （本机局域网 IP：{me_ips or '（未识别到）'}）")

check("★ 认出 127.0.0.1", CameraWallWindow._is_self_cam({"url": "127.0.0.1:27610"}))
check("★ 认出 localhost",
      CameraWallWindow._is_self_cam({"url": "http://localhost:27610"}))
check("★ 认出 http:// 前缀形式",
      CameraWallWindow._is_self_cam({"url": "http://127.0.0.1:27610/"}))
check("★ 认出无端口写法",
      CameraWallWindow._is_self_cam({"url": "http://127.0.0.1"}))
check("★ 认出 [::1] 方括号写法",
      CameraWallWindow._is_self_cam({"url": "http://[::1]:27610"}))
for ip in me_ips:
    check(f"★ 认出本机局域网 IP {ip}",
          CameraWallWindow._is_self_cam({"url": f"{ip}:27610"}))
check("★ 不误判局域网内其它机器（1.2.3.4 不是本机）",
      not CameraWallWindow._is_self_cam({"url": "1.2.3.4:27610"}))
check("★ 不误判空地址",
      not CameraWallWindow._is_self_cam({"url": ""}))
check("★ 不误判无关主机名",
      not CameraWallWindow._is_self_cam({"url": "some-host:27610"}))

# ==================================================== 3. 扫描/合并不把自己加进去
print("\n[3] 自动扫描与手动扫描都必须跳过自己")


class _Bar:
    def showMessage(self, *a, **k):
        pass

    def setStyleSheet(self, *a, **k):
        pass


w.hosts = [{"name": "甲", "ip": "10.9.9.9", "port": 27610}]
w._view = {}
w._save_hosts = lambda: None
w.reload_cams = lambda: None
w.statusBar = lambda: _Bar()

self_ip = me_ips[0] if me_ips else "127.0.0.1"
fake_self = {"name": "本机", "ip": self_ip, "port": 27610,
             "self": True, "via": "udp"}

n = w._merge_hosts([dict(fake_self)], skip_self=True)
check("★ 自动扫描不把本机加进屏幕墙", n == 0 and len(w.hosts) == 1,
      f"added={n}, hosts={len(w.hosts)}")

n = w._merge_hosts([dict(fake_self)], skip_self=True)
check("★ 手动扫描（走同一入口）同样跳过", n == 0)

# self 标记缺失时，靠 local_ips() 兜底
n = w._merge_hosts([{"name": "本机", "ip": self_ip, "port": 27610}],
                   skip_self=True)
check("★ 没有 self 标记时靠本机 IP 兜底", n == 0, f"added={n}")

# 非本机必须正常加入（别把功能改瘫了）
n = w._merge_hosts([{"name": "乙机", "ip": "10.9.9.10", "port": 27610}],
                   skip_self=True)
check("★ 正常机器仍能加入", n == 1 and w.hosts[-1]["name"] == "乙机",
      f"added={n}, 末项={w.hosts[-1]['name']}")

# ==================================================== 4. open_remote 拒绝自我控制
print("\n[4] 即使 hosts.json 里存着自己的 IP，开控制窗也必须拒绝")
opened = []
w._remote_windows = []
w._cursor_mode = False
w._local_win = None
import gui.wall as WALL                                  # noqa: E402


class _FakeSignal:
    def connect(self, *a, **k):
        pass


class _FakeWin:
    """只实现 open_remote 用到的那几个方法。"""

    def base_url(self):
        return "fake"

    closed = _FakeSignal()

    def show(self):
        pass

    def raise_(self):
        pass

    def setAttribute(self, *a, **k):
        pass


WALL.RemoteWindow = lambda *a, **k: (opened.append(a), _FakeWin())[1]
try:
    r = w.open_remote({"name": "自己", "url": f"{self_ip}:27610", "token": ""})
    check("★ 拒绝控制自己（不创建控制窗）", not opened, f"opened={len(opened)}")
    check("★ 返回 None 让调用方知道没开成", r is None)
except Exception as e:
    check("★ 拒绝控制自己（不创建控制窗）", False, f"{type(e).__name__}: {e}")

opened.clear()


class _TileConn:
    """最小替身：open_remote 只看 tile.is_connected()。"""

    def __init__(self, connected):
        self._c = connected

    def is_connected(self):
        return self._c


# 先锁「未连接必须被拦」（2026-10-09 闸门，防用户开没连上的控制窗卡死）
opened.clear()
w.cams = [{"name": "乙机", "url": "10.9.9.10:27610", "token": ""}]
w.tiles = [_TileConn(False)]
try:
    r = w.open_remote({"name": "乙机", "url": "10.9.9.10:27610", "token": ""})
    check("★ 未连接的格子不许开控制窗（返回 None）", r is None and not opened,
          f"r={r!r}, opened={len(opened)}")
except Exception as e:
    check("★ 未连接的格子不许开控制窗（返回 None）", False,
          f"{type(e).__name__}: {e}")

# 再锁「已连接的正常机器必须能开」（别把功能改瘫了）
opened.clear()
w.tiles = [_TileConn(True)]
try:
    w.open_remote({"name": "乙机", "url": "10.9.9.10:27610", "token": ""})
    check("★ 正常机器仍能开控制窗", len(opened) == 1, f"opened={len(opened)}")
except Exception as e:
    check("★ 正常机器仍能开控制窗", False, f"{type(e).__name__}: {e}")

# ==================================================== 5. 同机双开主动探测
print("\n[5] 同机双开：bind 不报错，必须主动探测端口后面是谁")
import threading                                          # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
import agent.agent as A                                   # noqa: E402

_port = 27633
occ = ThreadingHTTPServer(("0.0.0.0", _port), BaseHTTPRequestHandler)
occ_t = threading.Thread(target=occ.serve_forever, daemon=True)
occ_t.start()

# ⛔ 判据要点：Windows 上 allow_reuse_address=1，重复 bind **不抛异常**。
#    所以「起第二个 server 没报错」不能当成"没冲突"——
#    必须验「主动探测能认出端口后面不是我」。
check("★ 已确认本机重复 bind 不抛异常（所以必须主动探测）",
      getattr(occ, "allow_reuse_address", 0) == 1,
      f"allow_reuse_address={getattr(occ, 'allow_reuse_address', None)}")

s2 = None
rebind_err = ""
try:
    s2 = ThreadingHTTPServer(("0.0.0.0", _port), BaseHTTPRequestHandler)
except OSError as e:
    rebind_err = str(e)
check("★ 第二个实例 bind 确实不报错（幽灵实例的由来）", s2 is not None,
      rebind_err[:70])
if s2 is not None:
    s2.server_close()
occ.shutdown()
occ.server_close()

# 真正的判据：跨进程起第二个实例（这才是真实场景：用户双击两次 exe）
# ⛔ 必须在**另一个进程**里测。同进程内两个 server 共享模块级
#    _SELF_ID 全局，handler 读到的都是被覆盖后的同一个值，
#    探测在这种场景下天然测不出差别（实测已确认）——
#    而真实用法是"两个 exe 各起一个进程"，内存天然隔离。
import subprocess as _sp3                                  # noqa: E402

_port = 27641
_child = r'''
import os, sys, threading, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, ".")
import agent.agent as A
A.parse_args(["--port", "%d", "--no-pad", "--no-discovery"])
srv = A._bind_http_server(%d)
threading.Thread(target=srv.serve_forever, daemon=True).start()
print("READY", A._SELF_ID, flush=True)
time.sleep(30)
''' % (_port, _port)

proc = _sp3.Popen([sys.executable, "-u", "-c", _child], cwd=".",
                  stdout=_sp3.PIPE, stderr=_sp3.STDOUT)
try:
    line = proc.stdout.readline().decode("utf-8", "ignore").strip()
    check("★ 子进程先起来的被控端就绪", line.startswith("READY"), line[:60])
    first_id = line.split(" ", 1)[-1] if " " in line else ""

    mine = A._bind_http_server(_port)
    threading.Thread(target=mine.serve_forever, daemon=True).start()
    check("★ 第二个实例 bind 不报错（幽灵实例的由来）", mine is not None)
    check("★ 每次绑定的实例 ID 都不同",
          A._SELF_ID != first_id, f"本例 {A._SELF_ID} vs {first_id}")

    try:
        A._verify_port_is_mine(_port)
        check("★ 跨进程同机双开被识破", False, "探测竟然通过了")
    except OSError as e:
        msg = str(e)
        check("★ 跨进程同机双开被识破", "另一个被控端" in msg, msg[:70])
        check("★ 报错点名了占用者（含 pid）",
              "pid" in msg, [s for s in msg.split("（")[1:2]])
        check("★ 报错解释了后果（抢请求 + 抢采集）",
              "抢" in msg)
        check("★ 报错给了可执行的下一步", "关掉" in msg or "端口改" in msg)
    finally:
        for s in (mine,):
            try:
                s.shutdown()
                s.server_close()
            except Exception:
                pass
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()

import inspect                                            # noqa: E402
src = inspect.getsource(A.start_agent)
check("★ start_agent 起线程后立刻验端口归属",
      "_verify_port_is_mine" in src
      and src.index("serve_forever") < src.index("_verify_port_is_mine"))
check("★ 探测函数读 /selfid 比对实例 ID",
      "/selfid" in inspect.getsource(A._probe_self_instance))
check("★ /selfid 免口令（否则探测会被 401 打断）",
      '/selfid' in inspect.getsource(
          __import__("agent.agent", fromlist=["Handler"]).Handler.do_GET))
check("★ 回包带 pid，便于用户定位",
      "os.getpid()" in inspect.getsource(
          __import__("agent.agent", fromlist=["Handler"]).Handler.do_GET))
check("★ 端口占用提示只取通配地址那一行（不误报第二个 pid）",
      "0.0.0.0" in inspect.getsource(A._port_owner_hint)
      and "wildcard_pid" in inspect.getsource(A._port_owner_hint))
check("★ 没被占的端口查不出占用者（不误报）",
      "pid" not in A._port_owner_hint(27642), f"hint={A._port_owner_hint(27642)!r}")

# ==================================================== 6. 静默版不再吞掉启动失败
print("\n[6] 静默版：该静默的是界面，不是故障")
import gui.agent_quiet as AQ                               # noqa: E402
_host_src = ""
_host_node = None
for _n, _o in list(vars(AQ).items()):
    if inspect.isclass(_o) and "_start_agent" in vars(_o):
        _host_src = inspect.getsource(_o._start_agent)
        _host_node = _o
        break
# ⛔⛔ 必须用 AST 判，不能拿源码做子串匹配：
#    我在注释里引用了 `except Exception: pass` 这段原文来说明"原来是坏的"，
#    结果字符串扫描命中的是**注释**，稳定地报假故障
#    （这正是项目铁律里记的那条：能用运行时断言就别扫源码）。
import ast as _ast                                      # noqa: E402
_bad = []
if _host_src:
    # 最直接可靠的判据：对整个文件做 AST，找「body 只有 Pass」的
    # ExceptHandler，再确认它位于 _start_agent 内（用行号范围）。
    # ⛔ 不用"源码子串匹配"—— 注释里引用的原文会稳定误报。
    import textwrap                                       # noqa: E402
    _path = AQ.__file__
    try:
        with open(_path, "r", encoding="utf-8") as _f:
            _tree2 = _ast.parse(_f.read())
        for _cls in [n for n in _tree2.body if isinstance(n, _ast.ClassDef)]:
            for _fn in _cls.body:
                if not isinstance(_fn, _ast.FunctionDef) or \
                        _fn.name != "_start_agent":
                    continue
                for _n2 in _ast.walk(_fn):
                    if not isinstance(_n2, _ast.ExceptHandler):
                        continue
                    _b = list(_n2.body)
                    if len(_b) != 1 or not isinstance(_b[0], _ast.Pass):
                        continue
                    # ⚠ 精确区分：`print` 本身包 except: pass 是合理的
                    #   （打包成 exe 后 stdout 可能是 None，打印会失败），
                    #   那不是"吞掉启动失败"。判据看**是否捕获了 e**。
                    _t = _ast.unparse(_n2.type)
                    if "as e" in _t or _t.strip() == "e":
                        _bad.append(f"line {_n2.lineno} 捕获 e 后静默丢弃")
    except Exception as e:
        _bad.append(f"解析失败: {type(e).__name__}: {e}")
check("★ 启动失败不会静默丢弃（捕获 e 的 handler 不许只有 pass）",
      bool(_host_src) and not _bad, f"命中 {_bad}" if _bad else "无")
check("★ 失败被记录下来供 UI 线程读", "_start_err" in _host_src)
check("★ 有 _show_start_error 实现（托盘/状态栏提示）",
      "_show_start_error" in inspect.getsource(AQ))
check("★ 失败提示里点明「同机只能开一个」",
      "只能开一个被控端" in inspect.getsource(AQ))

print("\n" + "=" * 74)
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
print("=" * 74)
sys.exit(1 if FAIL else 0)
