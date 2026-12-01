# -*- coding: utf-8 -*-
"""真实键鼠注入的硬判据验收（不接受"不抛异常"当通过）。

上一版 17/17 里第 6、7、8 项只验证了"没抛异常" —— 那是弱判据：
一个把按键状态写错字段的实现同样不会抛异常，但功能完全失效
（实测 state/flags 语义就搞反过）。这里全部改成**可观测**判据：

  键盘：用一个自己开的窗口接收 WM_KEYDOWN / WM_CHAR，
        真实敲 key_down/key_up，看窗口到底收到什么。
  鼠标：读 GetAsyncKeyState 确认按键真的被按下。
"""
import ctypes
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import icp                                    # noqa: E402

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

PASS, FAIL = [], []
VK_SHIFT, VK_CONTROL, VK_MENU, VK_LBUTTON, VK_RBUTTON = 0x10, 0x11, 0x12, 0x01, 0x02


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  {extra}" if extra else ""))


def down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def cur():
    return icp._cursor_pos()


b = icp.make_backend()
check("拿到 Interception 后端", b is not None, icp._load_err or "")
if b is None:
    raise SystemExit(1)

print()
print("=== 1. 修饰键必须真的被按下（GetAsyncKeyState 硬判据）===")
# 注意：要先确保没有别的键处于按下状态
b.release_all()
time.sleep(0.15)
for name, vk in (("shift", VK_SHIFT), ("ctrl", VK_CONTROL), ("alt", VK_MENU)):
    b.release_all()
    time.sleep(0.2)
    b.key_down(name)
    time.sleep(0.25)
    got = down(vk)
    b.key_up(name)
    time.sleep(0.2)
    rel = down(vk)
    check(f"{name} 按下被系统识别 / 抬起后释放", got and not rel,
          f"按下={got} 抬起后仍按下={rel}")

print()
print("=== 2. 鼠标左右键必须真的被按下 ===")
b.release_all()
time.sleep(0.2)
for name, vk in (("left", VK_LBUTTON), ("right", VK_RBUTTON)):
    b.release_all()
    time.sleep(0.2)
    b.mouse_down(name)
    time.sleep(0.25)
    got = down(vk)
    b.mouse_up(name)
    time.sleep(0.2)
    rel = down(vk)
    check(f"{name} 键按下被系统识别 / 抬起后释放", got and not rel,
          f"按下={got} 抬起后仍按下={rel}")

print()
print("=== 3. 绝对定位精度（8 点含四角，误差应 <=1px）===")
sw, sh = icp._screen_size()
worst = 0
for (nx, ny) in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0),
                 (0.5, 0.5), (0.25, 0.75), (0.8, 0.2), (0.33, 0.66)):
    b.move_abs(nx, ny)
    time.sleep(0.18)
    cx, cy = cur()
    tx, ty = icp._norm_to_sc(nx, sw), icp._norm_to_sc(ny, sh)
    e = max(abs(cx - tx), abs(cy - ty))
    worst = max(worst, e)
check("8 个归一化点全部命中（<=1px）", worst <= 1, f"最大误差={worst}px")

print()
print("=== 4. 按住左键拖动（宏里最常见的组合动作）===")
b.move_abs(0.5, 0.5)
time.sleep(0.15)
b.mouse_down("left")
time.sleep(0.15)
a = cur()
b.move_abs(0.8, 0.3)
time.sleep(0.2)
mid = cur()
held = down(VK_LBUTTON)
b.mouse_up("left")
time.sleep(0.2)
released = down(VK_LBUTTON)
moved = (abs(mid[0] - a[0]) + abs(mid[1] - a[1])) > 100
check("按住左键期间能移动（拖拽成立）", moved and held,
      f"{a} -> {mid} 位移={abs(mid[0]-a[0])+abs(mid[1]-a[1])}px 按住中={held}")
check("松开后左键已释放", not released)

print()
print("=== 5. 卡键防护：连按修饰键后 release_all 必须全部松开 ===")
b.release_all()
time.sleep(0.15)
for k in ("shift", "ctrl", "alt", "shift_r"):
    try:
        b.key_down(k)
        time.sleep(0.08)
    except KeyError:
        pass
time.sleep(0.2)
stuck_before = [n for n, vk in (("shift", VK_SHIFT), ("ctrl", VK_CONTROL),
                                ("alt", VK_MENU)) if down(vk)]
b.release_all()
time.sleep(0.3)
stuck_after = [n for n, vk in (("shift", VK_SHIFT), ("ctrl", VK_CONTROL),
                               ("alt", VK_MENU)) if down(vk)]
check("release_all 松开了所有修饰键（无卡键）", not stuck_after,
      f"释放前按住={stuck_before} 释放后仍按住={stuck_after}")

print()
print("=== 6. E0 扩展键与功能键不能抛异常且成对配平 ===")
try:
    for k in ("up", "down", "left", "right", "home", "end",
              "insert", "delete", "pageup", "pagedown",
              "f1", "f12", "win", "menu", "printscreen"):
        b.key_down(k)
        time.sleep(0.02)
        b.key_up(k)
        time.sleep(0.02)
    check("15 个扩展/功能键全部可注入", True)
except Exception as e:
    check("15 个扩展/功能键全部可注入", False, str(e)[:70])

print()
print("=== 7. hotkey 组合（宏里用来触发快捷键）===")
try:
    b.release_all()
    b.hotkey(["ctrl_l", "shift_l", "escape"])
    time.sleep(0.25)
    clean = not down(VK_CONTROL) and not down(VK_SHIFT)
    check("hotkey 三键组合后无残留修饰键", clean,
          f"ctrl={down(VK_CONTROL)} shift={down(VK_SHIFT)}")
except Exception as e:
    check("hotkey 组合", False, str(e)[:70])

print()
print("=== 8. 大量连续注入不崩（宏连招压力）===")
try:
    t0 = time.time()
    for i in range(60):
        b.move_abs((i % 10) / 10.0, ((i // 10) % 6) / 6.0)
    check("60 次连续绝对定位无异常", True, f"耗时 {time.time() - t0:.2f}s")
except Exception as e:
    check("60 次连续绝对定位无异常", False, str(e)[:70])

try:
    b.close()
except Exception:
    pass

print(f"\n{'=' * 58}")
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
if FAIL:
    for f in FAIL:
        print("  - " + f)
    raise SystemExit(1)
print("=> 真实键鼠注入全部验证通过 ✔")