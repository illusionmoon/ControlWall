# -*- coding: utf-8 -*-
"""实测 flags=MOVE_ABSOLUTE 的坐标语义与精度。

已知：INTERCEPTION_MOUSE_MOVE_ABSOLUTE = 0x0001（在 flags 里，不是 state）。
实测步骤 3 里发 x=960, y=540 -> 光标落在 (28, 8)，明显不是像素坐标。
头文件的定义是：绝对坐标用 0..65535 归一化覆盖**整个虚拟桌面**。
验证这个假设，并把精度测出来 —— 如果够准，就用它替掉闭环相对移动。
"""
import ctypes
import time

from interception import ffi, lib

user32 = ctypes.windll.user32
ctx = lib.interception_create_context()
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
lib.interception_set_filter(ctx, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)
DEV = 11


class P(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cur():
    p = P()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def send_abs(x, y):
    ms = ffi.new("InterceptionMouseStroke *")
    ms.state = 0
    ms.flags = 0x0001                      # MOVE_ABSOLUTE
    ms.rolling = 0
    ms.x = x
    ms.y = y
    ms.information = 0
    return lib.interception_send(ctx, DEV, ms, 1)


SW, SH = 1920, 1080

print("=== 假设：绝对坐标是 0..65535 覆盖虚拟桌面 ===")
print(f"   屏幕 {SW}x{SH}，虚拟屏原点 = "
      f"({user32.GetSystemMetrics(76)}, {user32.GetSystemMetrics(77)})")
print()
print(f"{'目标像素':>14} | {'发送值(65535归一)':>22} | {'实际落点':>14} {'误差':>12}")
print("-" * 72)

worst = 0
for (px, py) in ((0, 0), (SW - 1, 0), (0, SH - 1), (SW - 1, SH - 1),
                 (SW // 2, SH // 2), (SW // 4, SH // 3), (SW - 100, SH - 100)):
    nx = int(round(px * 65535 / (SW - 1)))
    ny = int(round(py * 65535 / (SH - 1)))
    send_abs(nx, ny)
    time.sleep(0.22)
    cx, cy = cur()
    err = max(abs(cx - px), abs(cy - py))
    worst = max(worst, err)
    print(f"({px:>4},{py:>4})     | ({nx:>6},{ny:>6})            | "
          f"({cx:>4},{cy:>4})  ({cx-px:+d},{cy-py:+d})")

print()
print(f"最大误差 = {worst} px")
print()
print("=== 对比：闭环相对移动能到多准（上一版方案）===")
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent import icp

b = icp.make_backend()
worst2 = 0
for (px, py) in ((10, 10), (SW - 20, 20), (20, SH - 20), (SW - 30, SH - 30),
                 (SW // 2, SH // 2)):
    user32.SetCursorPos(0, 0)
    time.sleep(0.1)
    b.move_abs(px / SW, py / SH)
    time.sleep(0.2)
    cx, cy = cur()
    err = max(abs(cx - px), abs(cy - py))
    worst2 = max(worst2, err)
    print(f"  目标({px:>4},{py:>4}) -> 实际({cx:>4},{cy:>4})  误差 {err} px")
print(f"最大误差 = {worst2} px")

lib.interception_destroy_context(ctx)