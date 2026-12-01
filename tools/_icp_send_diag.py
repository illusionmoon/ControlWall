# -*- coding: utf-8 -*-
"""决定性测试：SendInput 产生的输入，Interception 收不收得到。

分三步独立验证，不混在一起：
  A. SendInput 是否真的作用到系统（GetAsyncKeyState 轮询确认）
  B. Interception 的 wait 是否能收到**任何**事件（含鼠标）
  C. 用 ctypes 直接 SendInput（绕开 pynput，排除 pynput 不工作的可能）
"""
import ctypes
import threading
import time

from interception import ffi, lib

KS = ffi.new("InterceptionKeyStroke *")
MS = ffi.new("InterceptionMouseStroke *")
user32 = ctypes.windll.user32

INPUT_KEYBOARD, INPUT_MOUSE = 1, 0
KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE = 0x0002, 0x0008
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0001, 0x0002, 0x0004


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


def send_scan(vk, scan, up=False):
    flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(0, scan, flags, 0, None)
    n = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
    return n


def send_mouse(dx, dy, flag):
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(dx, dy, 0, flag, 0, None)
    return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def start_listener(seconds=6.0):
    ctx = lib.interception_create_context()
    lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                                lib.INTERCEPTION_FILTER_KEY_ALL)
    lib.interception_set_filter(ctx, lib.interception_is_mouse,
                                lib.INTERCEPTION_FILTER_MOUSE_ALL)
    got = []
    stop = threading.Event()

    def loop():
        t0 = time.time()
        while not stop.is_set() and time.time() - t0 < seconds:
            d = lib.interception_wait_with_timeout(ctx, 100)
            if not d:
                continue
            try:
                lib.interception_receive(ctx, d, KS, 1)
                got.append(("kb", int(d), KS.press, KS.scan))
                continue
            except Exception:
                pass
            try:
                lib.interception_receive(ctx, d, MS, 1)
                got.append(("mouse", int(d), MS.state, MS.x, MS.y))
            except Exception as e:
                got.append(("?", int(d), str(e)[:40]))
    th = threading.Thread(target=loop, daemon=True)
    th.start()
    return ctx, got, stop


print("=== A. 先确认 SendInput 真的作用到系统（GetAsyncKeyState 轮询）===")
# F6 的 scancode = 0x21，VK_F6 = 0x75
seen = []
def poll():
    t0 = time.time()
    while time.time() - t0 < 2.0:
        if user32.GetAsyncKeyState(0x75) & 0x8000:
            seen.append("down")
        time.sleep(0.01)


pt = threading.Thread(target=poll, daemon=True)
pt.start()
time.sleep(0.2)
print("  SendInput(F6 down) 返回 =", send_scan(0x75, 0x21))
time.sleep(0.3)
print("  SendInput(F6 up)   返回 =", send_scan(0x75, 0x21, up=True))
pt.join()
print("  GetAsyncKeyState 观测到按下 =", len(seen), "次  ->",
      "✔ SendInput 有效" if seen else "✘ SendInput 无效")

print()
print("=== B/C. Interception 能否收到 ctypes SendInput 产生的键鼠事件 ===")
ctx, got, stop = start_listener(7.0)
time.sleep(0.5)
print("  发 F6 down/up")
send_scan(0x75, 0x21)
time.sleep(0.15)
send_scan(0x75, 0x21, up=True)
time.sleep(0.5)
print("  发鼠标移动 + 左键")
send_mouse(40, 25, MOUSEEVENTF_MOVE)
time.sleep(0.15)
send_mouse(0, 0, MOUSEEVENTF_LEFTDOWN)
time.sleep(0.15)
send_mouse(0, 0, MOUSEEVENTF_LEFTUP)
time.sleep(1.2)
print("  发 A/Z/Q 三个键")
for sc, vk in ((0x1E, 0x41), (0x2C, 0x5A), (0x10, 0x51)):
    send_scan(vk, sc)
    time.sleep(0.12)
    send_scan(vk, sc, up=True)
    time.sleep(0.12)
time.sleep(1.5)
stop.set()
time.sleep(0.3)
lib.interception_destroy_context(ctx)

print(f"\n  Interception 收到 {len(got)} 个事件")
for g in got[:12]:
    print("    ", g)
if not got:
    print("  => 一个事件都收不到：过滤器没真正参与数据通路")
else:
    devs = {g[1] for g in got}
    print(f"  => 设备号集合 {devs}（键盘 <=10，鼠标 >10）")