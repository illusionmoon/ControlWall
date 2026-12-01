# -*- coding: utf-8 -*-
"""验证注入是否真落地：用光标位移（不依赖焦点）+ 物理键鼠能否被枚举到。

上一条诊断里 SendInput 返回 1（成功）但 GetAsyncKeyState 观测不到按下，
可能只是"没有前台窗口接收键盘"。鼠标不需要焦点，用光标位移判断更可靠。
"""
import ctypes
import threading
import time

from interception import ffi, lib

KS = ffi.new("InterceptionKeyStroke *")
MS = ffi.new("InterceptionMouseStroke *")
user32 = ctypes.windll.user32
MOUSEEVENTF_MOVE = 0x0001


def cursor():
    class P(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = P()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


def move(dx, dy):
    inp = INPUT(type=0)
    inp.mi = MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, None)
    return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


print("=== A. SendInput 鼠标移动是否真落地 ===")
a = cursor()
for _ in range(5):
    move(30, 20)
    time.sleep(0.05)
time.sleep(0.3)
b = cursor()
print(f"  光标 {a} -> {b}  位移=({b[0]-a[0]}, {b[1]-a[1]})")
print("  =>", "✔ SendInput 真实生效" if (abs(b[0]-a[0]) + abs(b[1]-a[1])) > 5
      else "✘ SendInput 没生效（本会话可能没有交互式桌面）")

print()
print("=== B. Interception 能否收到鼠标移动事件 ===")
ctx = lib.interception_create_context()
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
lib.interception_set_filter(ctx, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)
got = []
stop = threading.Event()


def loop():
    t0 = time.time()
    while not stop.is_set() and time.time() - t0 < 5:
        d = lib.interception_wait_with_timeout(ctx, 100)
        if not d:
            continue
        try:
            lib.interception_receive(ctx, d, KS, 1)
            got.append(("kb", int(d)))
        except Exception:
            try:
                lib.interception_receive(ctx, d, MS, 1)
                got.append(("mouse", int(d), MS.state))
            except Exception as e:
                got.append(("?", int(d), str(e)[:30]))


th = threading.Thread(target=loop, daemon=True)
th.start()
time.sleep(0.4)
print("  注入 30 次鼠标移动...")
for _ in range(30):
    move(7, 5)
    time.sleep(0.03)
time.sleep(1.2)
stop.set()
time.sleep(0.3)
lib.interception_destroy_context(ctx)
print(f"  收到 {len(got)} 个事件: {got[:8]}")

print()
print("=== C. 桌面/会话信息（判断有没有交互式桌面）===")
print("  GetSystemMetrics(SM_CXSCREEN) =", user32.GetSystemMetrics(0),
      "x", user32.GetSystemMetrics(1))
print("  GetForegroundWindow =", user32.GetForegroundWindow())
k32 = ctypes.windll.kernel32
print("  WTSGetActiveConsoleSessionId =", k32.WTSGetActiveConsoleSessionId()
      if hasattr(k32, "WTSGetActiveConsoleSessionId") else "N/A")
pid = k32.GetCurrentProcessId()
sid = ctypes.c_ulong()
ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid))
print(f"  本进程 pid={pid} session={sid.value}")
print("  (session 0 = 服务会话，无桌面；session>0 且有桌面才收得到输入)")