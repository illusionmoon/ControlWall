# -*- coding: utf-8 -*-
"""验证 agent/icp.py：降级行为 + 键名覆盖 + scancode 正确性。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import icp                         # noqa: E402  走包内引用

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  {extra}" if extra else ""))


print("=== 1. 驱动探测与降级 ===")
ok = icp.driver_ready()
print(f"  driver_ready = {ok} | {icp._load_err or '-'}")
b = icp.make_backend()
print(f"  make_backend = {b!r}")
check("未生效时 make_backend 返回 None（必须能降级，绝不能让主机失联）", b is None or ok)
check("driver_status 可用且含 ready/detail",
      set(icp.driver_status()) == {"ready", "detail"})

print("\n=== 2. 键名覆盖（宏回放遇到未映射键会抛异常中断连招）===")
from agent import agent as A                  # noqa: E402

need = set()
for n in A._KEYMAP:
    need.add(n)
need |= set("abcdefghijklmnopqrstuvwxyz")
need |= set("0123456789")
need |= set('~!@#$%^&*()_+{}|":<>?')
need |= set("-=[]\\;',./`")
miss = []
for k in sorted(need):
    try:
        icp.resolve_scancode(k)
    except KeyError:
        miss.append(k)
check(f"全部 {len(need)} 个键名都有 scancode", not miss, f"缺失={miss}")

print("\n=== 3. scancode 取值正确性（对照 PC 键盘 set 1）===")
# (键名, 期望 code, 期望 shift, 期望 e0)
cases = [
    ("a", 0x1E, False, False), ("z", 0x2C, False, False),
    ("0", 0x0B, False, False), ("9", 0x0A, False, False),
    ("enter", 0x1C, False, False), ("esc", 0x01, False, False),
    ("space", 0x39, False, False), ("f1", 0x3B, False, False),
    ("f12", 0x58, False, False), ("shift", 0x2A, False, False),
    ("ctrl", 0x1D, False, False), ("alt", 0x38, False, False),
    ("up", 0x48, False, True), ("delete", 0x53, False, True),
    ("home", 0x47, False, True), ("end", 0x4F, False, True),
    ("pageup", 0x49, False, True), ("pagedown", 0x51, False, True),
    ("win", 0x5B, False, True), ("menu", 0x5D, False, True),
    ("-", 0x0C, False, False), ("=", 0x0D, False, False),
    ("[", 0x1A, False, False), ("]", 0x1B, False, False),
    ("\\", 0x2B, False, False), (";", 0x27, False, False),
    ("'", 0x28, False, False), (",", 0x33, False, False),
    (".", 0x34, False, False), ("/", 0x35, False, False),
    ("`", 0x29, False, False),
    # 上档字符：必须带 Shift，否则打出来是下档
    ("A", 0x1E, True, False), ("!", 0x02, True, False), ("?", 0x35, True, False),
    (":", 0x27, True, False), ("~", 0x29, True, False),
]
bad = []
for name, code, shift, e0 in cases:
    got = icp.resolve_scancode(name)
    if got != (code, shift, e0):
        bad.append(f"{name}: 期望({code},{shift},{e0}) 实得{got}")
check(f"{len(cases)} 个代表性键的 scancode 全部正确", not bad, "; ".join(bad))

print("\n=== 4. 未映射键必须抛 KeyError（而不是静默吞掉）===")
try:
    icp.resolve_scancode("完全不存在")
    check("未知键抛 KeyError", False)
except KeyError:
    check("未知键抛 KeyError", True)

print("\n=== 5. 归一化 -> 像素换算 ===")
cases5 = [(0.0, 1920, 0), (1.0, 1920, 1919), (0.5, 1920, 960),
          (0.5, 1921, 960), (-1, 1920, 0), (2, 1920, 1919)]
bad5 = []
for n, ext, want in cases5:
    got = icp._norm_to_sc(n, ext)
    if got != want:
        bad5.append(f"{n}*{ext} -> {got} (期望 {want})")
check("边界/取整正确（含越界钳制）", not bad5, "; ".join(bad5))

print("\n=== 6. 鼠标键映射 ===")
for n in ("left", "right", "middle", "x1", "x2", "back", "forward"):
    if n not in icp._MB:
        check(f"鼠标键 {n} 有映射", False)
check("7 个鼠标键名全部有映射", all(n in icp._MB for n in
      ("left", "right", "middle", "x1", "x2", "back", "forward")))

print(f"\n===== {len(PASS)}/{len(PASS) + len(FAIL)} =====")
if FAIL:
    print("失败：", FAIL)
sys.exit(1 if FAIL else 0)