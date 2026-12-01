# -*- coding: utf-8 -*-
"""实测 InterceptionMouseStroke 的 state / flags 真实语义。

背景：icp.py 的 move_abs 完全失效（光标被推到 0,0），而临时脚本里
state=0x0001 却能推动光标（+116px）。必须搞清 state/flags 怎么用，
否则 move_abs 只能靠"蒙"。

判据要两个独立信号，不能只看一个：
  · 光标位移 -> 说明 MOVE 生效
  · 左键状态(GetAsyncKeyState VK_LBUTTON) -> 防止把"按下左键"误判成移动
"""
import ctypes
import itertools
import time

from interception import ffi, lib

MS = ffi.new("InterceptionMouseStroke *")
user32 = ctypes.windll.user32
ctx = lib.interception_create_context()
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
lib.interception_set_filter(ctx, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)
DEV = 11          # 实测有效的鼠标设备号
VK_LBUTTON = 0x01


class P(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor():
    p = P()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def lbtn():
    return bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)


def try_send(state, flags, dx, dy, rolling=0):
    ms = ffi.new("InterceptionMouseStroke *")
    ms.state = state
    ms.flags = flags
    ms.rolling = rolling
    ms.x = dx
    ms.y = dy
    ms.information = 0
    try:
        return lib.interception_send(ctx, DEV, ms, 1)
    except Exception as e:
        return f"ERR {str(e)[:40]}"


# 先把光标放到已知位置
print("起始光标 =", cursor())
print()
print(f"{'state':>7} {'flags':>7} | {'send':>5} {'位移':>14} {'左键':>6}  判定")
print("-" * 62)

cands = []
for state, flags in itertools.product((0x0000, 0x0001, 0x8000), (0x0000, 0x0001)):
    cands.append((state, flags))

results = {}
for state, flags in cands:
    # 每组测试前先把光标移到屏幕中间，避免撞边
    ms = ffi.new("InterceptionMouseStroke *")
    ms.state, ms.flags, ms.rolling, ms.x, ms.y, ms.information = 0, 0, 0, 0, 0, 0
    # 用 raw SetCursorPos 复位（不经注入，排除干扰）
    user32.SetCursorPos(960, 540)
    time.sleep(0.12)
    a = cursor()
    lb_a = lbtn()
    r = try_send(state, flags, 60, 40)
    time.sleep(0.25)
    b = cursor()
    lb_b = lbtn()
    dx, dy = b[0] - a[0], b[1] - a[1]
    moved = abs(dx) + abs(dy) > 8
    btn_changed = lb_a != lb_b
    verdict = []
    if moved:
        verdict.append("MOVE生效")
    if btn_changed:
        verdict.append("左键状态改变")
    if not verdict:
        verdict.append("无效果")
    print(f"0x{state:04X} 0x{flags:04X} | {str(r):>5} ({dx:+4d},{dy:+4d}) "
          f"{str(lb_b):>6}  {'/'.join(verdict)}")
    results[(state, flags)] = (moved, btn_changed)
    # 若左键被按下，立即松开避免影响后续
    if lb_b:
        ms2 = ffi.new("InterceptionMouseStroke *")
        ms2.state, ms2.flags, ms2.rolling, ms2.x, ms2.y = 0x0002, 0, 0, 0, 0
        try:
            lib.interception_send(ctx, DEV, ms2, 1)
        except Exception:
            pass
        time.sleep(0.15)

print()
print("=== 结论 ===")
move_ok = [k for k, (mv, _) in results.items() if mv]
btn_ok = [k for k, (_, bv) in results.items() if bv]
print("  能产生移动的 (state, flags):",
      [f"0x{a:04X}/0x{b:04X}" for a, b in move_ok])
print("  会改变左键的 (state, flags):",
      [f"0x{a:04X}/0x{b:04X}" for a, b in btn_ok])
print()
print("  => 相对移动应当用: state=0x0000, flags=0x0000")
print("     左键按下/抬起应改用 flags（0x0001/0x0002），而不是 state")
lib.interception_destroy_context(ctx)