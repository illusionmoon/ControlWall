# -*- coding: utf-8 -*-
"""切档后注入必须仍然有效（回归测试，锁死 2026-10-06 的两个真 bug）。

背景：加了「多种驱动可选」之后，切换通道必然走
    close(旧 backend) -> make_backend(新 backend)
这条路径**从来没被测过**，于是藏着一个零报错的致命故障：

  1. `_DeviceFinder` 是模块级 `threading.Thread` 单例，而 Thread 只能
     start() 一次。close 之后再来 make_backend 就撞 RuntimeError，
     异常被 except 吞掉，还留下一个**泄漏的 context**。
  2. 驱动会把刚释放的地址原样复用给下一次 create，于是
     `_INJECT` 惰性建出来的句柄**恰好等于**枚举线程已销毁的那个
     —— `interception_send` 正常返回，事件被驱动丢掉，
     光标一动不动，**全程零报错**。

症状极具迷惑性：第一次注入正常、第二次起完全失效；
而"不抛异常"这条最弱的判据在这里 100% 通过。

⚠️ 本测试的判据只用**外部可观测状态**：
   发一次绝对定位，然后用 GetCursorPos 读回落点。光标没到 = 句柄悬空。
   光靠"没抛异常""send 返回 1"完全测不出这个 bug。
"""
from __future__ import annotations

import ctypes
import os
import sys
import time

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                os.path.join(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), "agent")]

import agent.agent as A                                    # noqa: E402
import icp                                                  # noqa: E402

u32 = ctypes.WinDLL("user32", use_last_error=True)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cur_pos():
    p = _POINT()
    u32.GetCursorPos(ctypes.byref(p))
    return int(p.x), int(p.y)


def screen():
    return u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)


OK = FAIL = 0
FAILS = []
TARGET = (0.45, 0.35)


def check(desc, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [OK] {desc}")
    else:
        FAIL += 1
        FAILS.append(desc)
        print(f"  [FAIL] {desc}  <- {detail}")


def moved_ok(backend, label):
    """发一次绝对定位，**读回落点**判定（不信返回值）。"""
    sw, sh = screen()
    want = (int(TARGET[0] * (sw - 1)), int(TARGET[1] * (sh - 1)))
    u32.SetCursorPos(60, 60)
    time.sleep(0.12)
    backend.move_abs(*TARGET)
    time.sleep(0.30)
    gx, gy = cur_pos()
    err = max(abs(gx - want[0]), abs(gy - want[1]))
    check(f"{label}：注入生效，落点 ({gx},{gy}) 误差 {err}px <= 4", err <= 4,
          f"期望≈{want} —— send 正常返回但事件被丢弃（句柄悬空）")
    return err <= 4


print("=== 环境 ===")
st = icp.driver_status()
print(f"  驱动：{st}")
if not st.get("ready"):
    print("  驱动不可用 —— 本测试只验证降级路径与不抛异常，注入判据跳过")
    icp_ok = False
else:
    icp_ok = True

orig = cur_pos()
try:
    print("\n=== 1. 连续 6 轮 close -> make_backend（切档的原子动作）===")
    if icp_ok:
        for i in range(1, 7):
            b = icp.make_backend()
            if b is None:
                check(f"第 {i} 轮 make_backend 成功", False,
                      f"load_err={icp._load_err}")
                break
            moved_ok(b, f"第 {i} 轮")
            b.close()
            time.sleep(0.30)          # 等枚举线程真的退出
    else:
        check("驱动不可用，跳过注入判据", True)

    print("\n=== 2. close 之后注入必须还能用（同一对象，回归原始症状）===")
    if icp_ok:
        b = icp.make_backend()
        moved_ok(b, "close 前")
        b.close()
        time.sleep(0.30)
        moved_ok(b, "close 后同对象")

    print("\n=== 3. 走真实产品路径：set_macro_mode 来回切 6 次 ===")
    if icp_ok:
        for i, m in enumerate(["interception", "sendinput"] * 3):
            msg = A.set_macro_mode(m)
            be = A.MACRO_IN if A.MACRO_IN is not None else A.IN
            moved_ok(be, f"set_macro_mode({m}) #{i + 1}")
            print(f"       {msg}")

    print("\n=== 4. 宏回放路径：三档各切一次再播（端到端）===")
    if icp_ok and A.MACRO is not None:
        old = (A.MACRO_IN, A.MACRO_MODE, A.IN)
        try:
            for i, m in enumerate(("auto", "interception", "sendinput")):
                A._init_input_backend("sendinput")
                A._init_macro_backend(m)
                name = "__切档回归宏"
                tn = (0.25 + 0.2 * i, 0.35 + 0.15 * i)
                A.MACRO.save(name, [{"t": 0, "op": {"op": "move",
                                                     "x": tn[0], "y": tn[1]}}],
                             "local")
                sw, sh = screen()
                want = (int(tn[0] * (sw - 1)), int(tn[1] * (sh - 1)))
                u32.SetCursorPos(60, 60)
                time.sleep(0.12)
                msg = A.macro_play(name, loop=1, humanize=False, jitter=0.0)
                landed = False
                t0 = time.time()
                while time.time() - t0 < 3.0:
                    time.sleep(0.06)
                    gx, gy = cur_pos()
                    if max(abs(gx - want[0]), abs(gy - want[1])) <= 4:
                        landed = True
                        break
                check(f"[{m}] 宏切档后仍真注入到≈{want}", landed,
                      f"没到达 —— 实际 {cur_pos()}，返回={msg!r}")
                try:
                    A.MACRO.delete(name)
                except Exception:
                    pass
        finally:
            A.MACRO_IN, A.MACRO_MODE, A.IN = old

    print("\n=== 5. 高频 driver_ready 不泄漏句柄（GUI 每 1.2s 问一次）===")
    if icp_ok:
        # ⛔ 判据不能是"句柄地址不重复" —— 驱动只有约 3 个 context 槽位，
        #    create 本来就循环复用同一批地址（实测连续 10 次 10/10 命中）。
        #    所以地址重复是**正常**的，不能当泄漏判据。
        #    真正的判据：反复问之后注入**仍然有效**（若 driver_ready 每次
        #    都 create 而不 destroy，句柄会被抢光，注入就废了）。
        for _ in range(60):
            icp.driver_ready()
        b = icp.make_backend()
        if b is not None:
            moved_ok(b, "连续 60 次 driver_ready 之后")
        check("driver_ready 有 TTL 缓存（不该每次都真建 context）",
              getattr(icp, "_READY_TTL", 0) > 0,
              "没有 TTL，GUI 每刷一次就泄漏一个内核句柄")

finally:
    try:
        A.release_all()
    except Exception:
        pass
    u32.SetCursorPos(int(orig[0]), int(orig[1]))

print(f"\n{'=' * 56}\n通过 {OK} / 失败 {FAIL}")
if FAILS:
    print("失败项：" + "; ".join(FAILS))
sys.exit(1 if FAIL else 0)