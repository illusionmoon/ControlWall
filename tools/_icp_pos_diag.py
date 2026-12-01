# -*- coding: utf-8 -*-
"""定位绝对定位的 768px 误差：逐点打印，看是特定值还是普遍现象。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent import icp                                    # noqa: E402

b = icp.make_backend()
sw, sh = icp._screen_size()
vx0, vy0, vw, vh = icp._virtual_screen()
print(f"屏幕={sw}x{sh}  虚拟桌面=({vx0},{vy0}) {vw}x{vh}")
print()
print(f"{'归一化':>14} {'目标像素':>14} | {'发送(ABS)':>16} | {'实际落点':>14} {'误差':>10}")
print("-" * 76)
for (nx, ny) in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0),
                 (0.5, 0.5), (0.25, 0.75), (0.8, 0.2), (0.33, 0.66)):
    px = icp._norm_to_sc(nx, sw)
    py = icp._norm_to_sc(ny, sh)
    ax = int(round((px + vx0) * 65535 / max(1, vw - 1)))
    ay = int(round((py + vy0) * 65535 / max(1, vh - 1)))
    b.move_abs(nx, ny)
    time.sleep(0.2)
    cx, cy = icp._cursor_pos()
    e = max(abs(cx - px), abs(cy - py))
    flag = "" if e <= 1 else "  ← 偏"
    print(f"({nx:>5.2f},{ny:>5.2f}) ({px:>5},{py:>5}) | ({ax:>6},{ay:>6}) | "
          f"({cx:>5},{cy:>5}) {e:>6}px{flag}")

print()
print("=== 单独复核四角（各测 3 次，看是否稳定）===")
for (nx, ny) in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0)):
    px = icp._norm_to_sc(nx, sw)
    py = icp._norm_to_sc(ny, sh)
    res = []
    for _ in range(3):
        b.move_abs(nx, ny)
        time.sleep(0.18)
        res.append(icp._cursor_pos())
    errs = [max(abs(x - px), abs(y - py)) for x, y in res]
    print(f"  ({nx},{ny}) 目标=({px},{py}) 三次落点={res} 误差={errs}")

print()
print("=== 关键：是不是 SendInput/SetCursorPos 被别的进程抢了光标？===")
print("  测试期间可能有真实鼠标移动（用户手在动）也会造成偏差。")
print("  用『连续 5 次同一目标』看稳定性：")
for _ in range(1):
    b.move_abs(0.5, 0.5)
    time.sleep(0.2)
seq = []
for _ in range(5):
    b.move_abs(0.5, 0.5)
    time.sleep(0.12)
    seq.append(icp._cursor_pos())
print("   5 次 move_abs(0.5,0.5) ->", seq)
print("   全相同 =", len(set(seq)) == 1)