# -*- coding: utf-8 -*-
"""逐步调试 move_abs 为什么把光标推到 (0,0)。"""
import ctypes
import time

from interception import ffi, lib

user32 = ctypes.windll.user32


class P(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cur():
    p = P()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


ctx = lib.interception_create_context()
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
lib.interception_set_filter(ctx, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)

# ---------- 步骤 1：直接发一串大位移，观察是否撞边界 ----------
print("=== 1. 单发大位移 (dx=960) 会发生什么 ===")
user32.SetCursorPos(100, 100)
time.sleep(0.15)
print("   起点", cur())
ms = ffi.new("InterceptionMouseStroke *")
ms.state, ms.flags, ms.rolling, ms.x, ms.y, ms.information = 0, 0, 0, 960, 540, 0
r = lib.interception_send(ctx, 11, ms, 1)
time.sleep(0.25)
print(f"   send={r} 后 ->", cur(), "（期望约 (1060,640)）")

print()
print("=== 2. 拆成小步累加（模拟闭环）===")
user32.SetCursorPos(100, 100)
time.sleep(0.15)
print("   起点", cur())
cx, cy = cur()
for i in range(10):
    ms = ffi.new("InterceptionMouseStroke *")
    ms.state, ms.flags, ms.rolling, ms.x, ms.y, ms.information = 0, 0, 0, 96, 54, 0
    lib.interception_send(ctx, 11, ms, 1)
    time.sleep(0.05)
    print(f"     第{i+1}步 ->", cur())
time.sleep(0.2)
print("   最终", cur(), "（期望约 (1060,640)）")

print()
print("=== 3. 试 flags=1(ABSOLUTE)：x/y 当绝对像素坐标 ===")
user32.SetCursorPos(100, 100)
time.sleep(0.15)
print("   起点", cur())
ms = ffi.new("InterceptionMouseStroke *")
ms.state, ms.flags, ms.rolling, ms.x, ms.y, ms.information = 0, 1, 0, 960, 540, 0
r = lib.interception_send(ctx, 11, ms, 1)
time.sleep(0.25)
print(f"   flags=1 送 (960,540) ->", cur())

print()
print("=== 4. 用 icp 的 move_abs 走一遍，逐步打印 ===")
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent import icp

b = icp.make_backend()
print("   _dev(mouse) =", b._dev(True), " _screen_size() =", icp._screen_size())
print("   _norm_to_sc(0.5, 1920) =", icp._norm_to_sc(0.5, 1920),
      " _norm_to_sc(0.5, 1080) =", icp._norm_to_sc(0.5, 1080))
user32.SetCursorPos(100, 100)
time.sleep(0.2)
print("   move_abs 前光标 =", cur())
print("   icp._cursor_pos() =", icp._cursor_pos())
try:
    b.move_abs(0.5, 0.5)
except Exception as e:
    print("   move_abs 异常:", e)
time.sleep(0.3)
print("   move_abs(0.5,0.5) 后光标 =", cur(), "（期望 960,540）")

lib.interception_destroy_context(ctx)