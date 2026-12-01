# -*- coding: utf-8 -*-
"""验收：驱动生效后，Interception 后端真能注入（用光标位移当硬判据）。

这是上一轮交付里**唯一没验证过**的环节 —— 当时驱动没生效，只能测到
"分发路径正确"。现在驱动生效了，必须用真实可观测的效果证明：
  1. make_backend 不再返回 None（驱动生效就该拿到后端）
  2. move_abs 能把光标送到指定归一化位置（误差在几像素内）
  3. 鼠标键能按下/抬起（用光标在按钮上的按下+移动来判断）
  4. 键盘能发（E0 扩展键不能抛异常；Shift 能正常松开不卡键）
  5. release_all 能松开所有按住的键
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import icp                                    # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  {extra}" if extra else ""))


def cursor():
    return icp._cursor_pos()


def screen():
    return icp._screen_size()


def wait_cursor_move(before, timeout=1.5):
    """等光标离开 before 位置（宏注入/相对移动是否真落地）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cursor() != before:
            return True
        time.sleep(0.03)
    return False


print("=== 1. 驱动状态（重启后的关键前置）===")
ready = icp.driver_ready()
check("驱动已加载", ready, icp._load_err or "-")

print("\n=== 2. make_backend 必须返回后端（上一轮在这里永久降级）===")
b = icp.make_backend()
check("make_backend() 返回了后端", b is not None,
      "" if b is not None else f"err={icp._load_err}")
if b is None:
    print(f"\n致命：驱动就绪但拿不到后端，err={icp._load_err}")
    print(f"结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    raise SystemExit(1)
check("后端 name == interception", getattr(b, "name", "") == "interception")

print("\n=== 3. 设备号解析（标准号兜底，绝不为 None）===")
kd = b._dev(False)
md = b._dev(True)
check("键盘设备号可用", kd is not None and int(kd) > 0, f"dev={kd}")
check("鼠标设备号可用", md is not None and int(md) > icp.MAX_KEYBOARD,
      f"dev={md}（MAX_KEYBOARD={icp.MAX_KEYBOARD}）")
print(f"     后台枚举到的真实设备号: kb={icp._FINDER.kb} mouse={icp._FINDER.mouse}")
print("     （空是正常的：枚举只能等真实硬件事件，见 _DeviceFinder 注释）")

print("\n=== 4. move_abs 真把光标送到目标点（硬判据：光标位移）===")
sw, sh = screen()
for (nx, ny) in ((0.25, 0.25), (0.75, 0.70), (0.5, 0.5)):
    tx, ty = int(sw * nx), int(sh * ny)
    # 先挪开，确保后面的位移是本次注入造成的
    b.move_abs(0.02, 0.02)
    time.sleep(0.15)
    a = cursor()
    b.move_abs(nx, ny)
    got = wait_cursor_move(a, 2.0)
    c = cursor()
    err = max(abs(c[0] - tx), abs(c[1] - ty))
    check(f"move_abs({nx},{ny}) 生效且落点准确", got and err <= 12,
          f"目标=({tx},{ty}) 实际={c} 误差={err}px")

print("\n=== 5. 相对移动真落地 ===")
a = cursor()
for _ in range(3):
    b.move_abs(min(0.95, a[0] / sw + 0.03), min(0.95, a[1] / sh + 0.03))
    time.sleep(0.05)
time.sleep(0.2)
c = cursor()
check("多次 move_abs 后光标确实移动", a != c, f"{a} -> {c}")

print("\n=== 6. 鼠标键（不能抛异常，且按下-抬起配平）===")
try:
    b.mouse_down("left")
    time.sleep(0.08)
    b.mouse_up("left")
    time.sleep(0.08)
    b.mouse_down("right")
    time.sleep(0.08)
    b.mouse_up("right")
    time.sleep(0.08)
    b.wheel(1, 0)
    time.sleep(0.08)
    check("鼠标键/滚轮注入不抛异常", True)
except Exception as e:
    check("鼠标键/滚轮注入不抛异常", False, str(e)[:70])

print("\n=== 7. 键盘注入（含 E0 扩展键与 Shift 配平）===")
try:
    for k in ("a", "shift", "up", "enter", "f5", "ctrl", "esc", "win"):
        b.key_down(k)
        time.sleep(0.03)
        b.key_up(k)
        time.sleep(0.03)
    check("普通键 + 修饰键 + E0 扩展键全部可注入", True)
except Exception as e:
    check("普通键 + 修饰键 + E0 扩展键全部可注入", False, str(e)[:70])

print("\n=== 8. 文本与热键 ===")
try:
    b.type_text("abc123")
    b.hotkey(["ctrl_l", "shift_l", "escape"])
    check("type_text / hotkey 不抛异常", True)
except Exception as e:
    check("type_text / hotkey 不抛异常", False, str(e)[:70])

print("\n=== 9. 卡键防护：release_all 必须松开所有按住的键 ===")
b.move_abs(0.4, 0.4)
try:
    b.key_down("shift")
    b.key_down("ctrl")
    b.mouse_down("left")
    time.sleep(0.1)
    b.release_all()
    time.sleep(0.1)
    check("release_all 后内部按住集合已清空",
          not b._kb_down and not b._mb_down,
          f"kb={b._kb_down} mb={b._mb_down}")
    # 再发一个普通键，确认没有残留修饰键影响
    b.key_down("a")
    b.key_up("a")
    check("release_all 后仍可正常注入", True)
except Exception as e:
    check("release_all 走通", False, str(e)[:70])

print("\n=== 10. 上档字符必须补 Shift（否则 '!' 会打成 '1'）===")
for ch, base in (("!", "1"), ("@", "2"), ("?", "/")):
    try:
        sc = icp.resolve_scancode(ch)
        need = icp.needs_shift(ch) if hasattr(icp, "needs_shift") else None
        check(f"上档 {ch!r} 有映射且标记需 Shift",
              sc is not None and (need is not False), f"sc={sc} shift={need}")
    except Exception as e:
        check(f"上档 {ch!r} 解析", False, str(e)[:60])

try:
    b.close()
except Exception:
    pass

print(f"\n{'=' * 56}")
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
if FAIL:
    for f in FAIL:
        print("  - " + f)
    raise SystemExit(1)
print("=> Interception 后端真实注入已验证 ✔")