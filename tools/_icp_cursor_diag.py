# -*- coding: utf-8 -*-
"""查 GetCursorPos 返回 (0,0) 的原因。

线索：上一条测试里 SetCursorPos(960,540) 之后读到的却是 (0,0)，
而更早的诊断里读到过 (1919,373) 和 (1919,589)。
如果 GetCursorPos 读不到（比如因为 Interception 把光标锁了/会话问题），
那 move_abs 的闭环校正就全靠"读不回来 -> 一直发" -> 光标被推到角落。
这正是 move_abs 失效的真凶候选。
"""
import ctypes
import time

from interception import ffi, lib

user32 = ctypes.windll.user32


class P(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor():
    p = P()
    ok = user32.GetCursorPos(ctypes.byref(p))
    return ok, p.x, p.y


print("=== 1. 裸测（未创建 Interception context）===")
print("   GetCursorPos ->", cursor())
user32.SetCursorPos(960, 540)
time.sleep(0.15)
print("   SetCursorPos(960,540) 后 ->", cursor())
user32.SetCursorPos(400, 300)
time.sleep(0.15)
print("   SetCursorPos(400,300) 后 ->", cursor())

print()
print("=== 2. 创建 Interception context 并 set_filter 后再测 ===")
ctx = lib.interception_create_context()
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
lib.interception_set_filter(ctx, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)
print("   set_filter 后 GetCursorPos ->", cursor())
user32.SetCursorPos(960, 540)
time.sleep(0.15)
print("   SetCursorPos(960,540) 后 ->", cursor())

print()
print("=== 3. 用 SendInput 移一下，再读 ===")
MOUSEEVENTF_MOVE = 0x0001


class MI(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _U(ctypes.Union):
    _fields_ = [("mi", MI), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


inp = INPUT(type=0)
inp.mi = MI(80, 50, 0, MOUSEEVENTF_MOVE, 0, None)
print("   SendInput ->", user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
time.sleep(0.2)
print("   SendInput 后 GetCursorPos ->", cursor())

print()
print("=== 4. 关键：是否存在第二个鼠标/虚拟桌面（GetSystemMetrics vs 虚拟屏）===")
print("   SM_CXSCREEN/SM_CYSCREEN      =", user32.GetSystemMetrics(0),
      "x", user32.GetSystemMetrics(1))
print("   SM_XVIRTUALSCREEN            =", user32.GetSystemMetrics(76))
print("   SM_YVIRTUALSCREEN            =", user32.GetSystemMetrics(77))
print("   SM_CXVIRTUALSCREEN           =", user32.GetSystemMetrics(78))
print("   SM_CYVIRTUALSCREEN           =", user32.GetSystemMetrics(79))
print("   SM_MOUSEXPRESENT             =", user32.GetSystemMetrics(43))
print("   SM_REMOTESESSION             =", user32.GetSystemMetrics(0x1000))
try:
    print("   SM_CMONITORS                 =", user32.GetSystemMetrics(80))
except Exception:
    pass

print()
print("=== 5. 鼠标被哪个窗口独占？（GetCursorPos 在独占/锁定时返回 0）===")
hwnd = user32.GetForegroundWindow()
print("   ForegroundWindow =", hwnd)
user32.SetCursorPos(960, 540)
time.sleep(0.2)
ok, x, y = cursor()
print(f"   SetCursorPos 后 GetCursorPos ok={ok} -> ({x},{y})")
if not ok:
    print("   >>> GetCursorPos 返回 0 = 调用失败（lastError="
          f"{ctypes.get_last_error()}）")
    print("   >>> 这就是 move_abs 闭环失效的真凶：读不回当前位置 ->")
    print("       永远发大位移 -> 光标被推到角落")

lib.interception_destroy_context(ctx)