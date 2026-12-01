# -*- coding: utf-8 -*-
"""真端到端：agent 的宏引擎 -> Interception -> 真实键鼠。

之前所有"宏走 Interception"的验证都是**假后端抓调用**（因为驱动当时没生效）。
现在驱动生效了，必须验证真实链路：录制/构造宏 -> 播放 -> 光标真的动、
修饰键真的被按下。这是唯一能证明"用户要的宏走 Interception"真正成立的测试。
"""
import ctypes
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent.agent as A                                    # noqa: E402

user32 = ctypes.windll.user32
VK_SHIFT, VK_CONTROL, VK_LBUTTON = 0x10, 0x11, 0x01

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  {extra}" if extra else ""))


def down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def cur():
    return A._cursor_pos() if hasattr(A, "_cursor_pos") else (0, 0)


print("=== 1. agent 选中了 Interception 作为宏后端 ===")
A._init_macro_backend()
name = getattr(A.MACRO_IN, "name", None) if A.MACRO_IN else None
from agent import icp as _icp                       # noqa: E402
check("驱动就绪", _icp.driver_ready(), _icp._load_err or "")
check("宏后端是 interception（不是 sendinput）",
      name == "interception", f"实际={name}")
check("实时控制后端仍是 sendinput（刻意不改，鼠标相对移动更跟手）",
      getattr(A.IN, "name", "") == "sendinput", f"实际={getattr(A.IN,'name','')}")

if name != "interception":
    print("\n致命：驱动就绪但宏后端没切到 Interception，后续测试无意义")
    print(f"结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    raise SystemExit(1)

print()
print("=== 2. 注入专用 context 真的建立了（不能靠枚举线程的）===")
ctx = _icp._INJECT.get()
check("注入 context 非空", bool(ctx))

print()
print("=== 3. 构造一个真宏（移动+点击+修饰键）===")
macro_name = "_icp_e2e_真实宏"
A.MACRO.delete(macro_name)
# 事件结构必须是 {"t": 毫秒, "op": {指令}} —— 录制产生的就是这个形状。
# 一开始我图省事写成 {"op":"move",...}（少了外层包装），结果 play() 报"0 步"
# 却不报错，排查绕了一圈。构造宏必须照抄真实结构。
_t = 0.0


def _ev(op, dt=120.0):
    global _t
    _t += dt
    return {"t": _t, "op": op}


evs = [
    _ev({"op": "move", "x": 0.30, "y": 0.30}),
    _ev({"op": "click", "button": "left"}),
    _ev({"op": "move", "x": 0.70, "y": 0.65}),
    _ev({"op": "key", "key": "shift", "down": True}),
    _ev({"op": "key", "key": "a", "down": True}, dt=40),
    _ev({"op": "key", "key": "a", "down": False}, dt=40),
    _ev({"op": "key", "key": "shift", "down": False}),
    _ev({"op": "move", "x": 0.45, "y": 0.80}),
    _ev({"op": "rclick"}),
]
A.MACRO.save(macro_name, evs, source="local")
check("宏已保存", any(m["name"] == macro_name for m in A.MACRO.list()),
      f"共 {len(A.MACRO.list())} 个宏")
# 展开必须非空，否则播放就是空转（这是"0 步"的直接判据）
plan = A.MACRO._expand(A.MACRO.load(macro_name), 0.2, True, 1.0)
check("_expand 展开出非空执行计划", len(plan) > 0, f"{len(plan)} 步")

print()
print("=== 4. 播放宏，光标必须真的走到目标位置 ===")


def cursor_now():
    class P(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = P()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


user32.SetCursorPos(100, 100)
time.sleep(0.25)
start = cursor_now()
print(f"     播放前光标 = {start}")
r = A.MACRO.play(macro_name)
print(f"     play() -> {r}")
time.sleep(3.0)
stop_r = A.MACRO.stop()
print(f"     stop() -> {stop_r}")
time.sleep(0.5)
end = cursor_now()
print(f"     播放后光标 = {end}")
d = abs(end[0] - start[0]) + abs(end[1] - start[1])
check("播放宏后光标发生了真实位移", d > 200, f"位移={d}px")
check("宏播放完后修饰键无残留（不卡键）",
      not down(VK_SHIFT) and not down(VK_CONTROL),
      f"shift={down(VK_SHIFT)} ctrl={down(VK_CONTROL)}")
check("宏播放完后鼠标左键无残留", not down(VK_LBUTTON))

print()
print("=== 5. 落到宏最后一个目标点附近（端到端绝对定位精度）===")
# 宏最后是 rclick（不改位置），所以当前位置应 ≈ (0.45, 0.80)。
# 注意 _expand 会把长距离 move 拆成多步并加抖动，所以给容差而不是要求精确。
exp = (int(0.45 * 1920), int(0.80 * 1080))
dist = abs(end[0] - exp[0]) + abs(end[1] - exp[1])
check("宏最终光标落在最后指定的归一化位置附近", dist <= 60,
      f"期望≈{exp} 实际={end} 曼哈顿距离={dist}px（拆步+抖动会有偏差）")

print()
print("=== 6. 清理 ===")
A.MACRO.delete(macro_name)
check("宏已删除", not any(m["name"] == macro_name for m in A.MACRO.list()))

print(f"\n{'=' * 58}")
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
if FAIL:
    for f in FAIL:
        print("  - " + f)
    raise SystemExit(1)
print("=> 宏 -> Interception -> 真实键鼠 端到端验证通过 ✔")