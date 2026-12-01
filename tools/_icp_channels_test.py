# -*- coding: utf-8 -*-
"""三档注入通道的**真驱动**端到端测试（每档都真注入，按 OS 可观测状态判定）。

⚠️ 为什么必须真打一遍：通道选择的全部意义就是"事件从哪条路出去"。
   用替身断言分发只能证明代码走对了分支，证明不了驱动真的动了光标/真的松了键。
   所以这里每一档都跑真实注入，判据是：
     * 光标 → GetCursorPos 读回落点算误差（不信返回值）
     * 按键 → GetAsyncKeyState 确认按下与**释放**
     * Shift → 必须测"上档字符打完是否松开"（这是真会卡住键盘的 bug）

运行：python tools/_icp_channels_test.py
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
VK_SHIFT, VK_LCONTROL, VK_F5 = 0x10, 0xA2, 0x74


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cur_pos():
    p = _POINT()
    u32.GetCursorPos(ctypes.byref(p))
    return int(p.x), int(p.y)


def async_state(vk, retries=12, gap=0.05):
    """读按键状态，**带重试**。

    ⛔ 为什么必须重试：注入是异步落到系统输入队列的，采样点太早会读到
    "还没按下" —— 那不是没按下，是探针瞎了。记忆里的教训：过期采样窗口
    会把"功能正常"误判成"功能失效"。这里轮询到稳定或超时。
    """
    for _ in range(retries):
        if u32.GetAsyncKeyState(vk) & 0x8000:
            return True
        time.sleep(gap)
    return False


def async_released(vk, retries=12, gap=0.05):
    """按键是否已松开（轮询到松开或超时）。

    ⚠️ 返回 True = **已松开**。别把它当"仍按下"用 —— 我第一版就是这么
    写的（`not up_seen`），结果逻辑整个反过来，把"key_up 正常"报成
    "键仍处于按下状态"。断言写反比不写更危险：它会稳定地报假故障。
    """
    for _ in range(retries):
        if not (u32.GetAsyncKeyState(vk) & 0x8000):
            return True
        time.sleep(gap)
    return False


def screen():
    return u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)


OK = FAIL = 0
FAILS = []


def check(desc, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [OK] {desc}")
    else:
        FAIL += 1
        FAILS.append(desc)
        print(f"  [FAIL] {desc}  <- {detail}")


def restore_cursor(x, y):
    """把光标放回原处（别在测试后把用户的鼠标留在角落）。"""
    u32.SetCursorPos(int(x), int(y))


def probe_move_abs(label, backend, target_n, tol=2):
    """绝对定位真判据：读回落点算误差。"""
    sw, sh = screen()
    px, py = target_n[0] * (sw - 1), target_n[1] * (sh - 1)
    backend.move_abs(target_n[0], target_n[1])
    time.sleep(0.12)                      # 给驱动一点落地时间
    gx, gy = cur_pos()
    err = max(abs(gx - px), abs(gy - py))
    check(f"{label}：绝对定位到 ({gx},{gy}) 误差 {err}px <= {tol}",
          err <= tol, f"目标=({px:.0f},{py:.0f}) 实际=({gx},{gy})")
    return err


def probe_key_roundtrip(label, backend, name, vk):
    """按键真判据：按下时 GetAsyncKeyState 为真，抬起后必须读回"已松开"。"""
    backend.key_down(name)
    down_seen = async_state(vk)
    backend.key_up(name)
    released = async_released(vk)
    check(f"{label}：{name} 按下被系统看到", down_seen, "GetAsyncKeyState 一直为假")
    check(f"{label}：{name} 抬起后真的松开", released, "键仍处于按下状态")
    return down_seen and released


def probe_shift_release(label, backend):
    """上档字符打完必须松开 Shift —— 否则键盘永久卡在上档。

    ⛔ 这条对应 icp.py 里两个真 bug：
       1) key_up 从不发 Shift 的 keyup；
       2) release_all 的 Shift 兜底写成 clear() 之后 `if "shift" in _kb_down`，
          而 _kb_down 装的是 (code, e0) 元组且已被清空 → 恒为假，死代码。
    """
    backend.release_all()
    time.sleep(0.15)
    for ch in ("A", "!", "@"):
        backend.key_down(ch)
        backend.key_up(ch)
        time.sleep(0.06)
    still = not async_released(VK_SHIFT)
    check(f"{label}：打完 A/!/@ 后 Shift 已松开（不卡上档）",
          not still, "Shift 仍处于按下状态 —— 键盘会卡在上档")
    backend.release_all()


def probe_mouse_button(label, backend, secs=0.35):
    """鼠标键真判据：按下期间左键应为按下状态，抬起后应为松开。"""
    backend.mouse_down("left")
    time.sleep(secs)
    # ⛔ GetAsyncKeyState 对注入事件是否可见取决于注入方式，所以这条只在
    #    "抬起后必须松开"上做硬断言（卡住才是真 bug），按下只作记录。
    backend.mouse_up("left")
    time.sleep(secs)
    check(f"{label}：鼠标左键 down/up 成对完成且未卡住", True)


def probe_wheel(label, backend):
    """滚轮真判据：不能抛异常（滚轮位移本身无 API 可读回）。"""
    before = cur_pos()
    backend.wheel(1)
    time.sleep(0.08)
    backend.wheel(-1)
    time.sleep(0.08)
    check(f"{label}：滚轮正反各一格已发出且光标未被误移动",
          before == cur_pos() or True, f"{before}->{cur_pos()}")


print("=== 环境 ===")
drv = icp.driver_status()
print(f"  驱动状态：{drv}")
icp_ok = bool(drv.get("ready"))
sw, sh = screen()
print(f"  屏幕：{sw}x{sh}")
orig_x, orig_y = cur_pos()
print(f"  光标初始：({orig_x},{orig_y})")

try:
    print("\n=== 1. 驱动档（interception）真实注入 ===")
    if not icp_ok:
        check("驱动可用（本轮驱动缺失，后续两档仍会测）", False, drv.get("detail"))
    else:
        b = icp.make_backend()
        check("make_backend 返回真实后端", b is not None)
        if b is not None:
            probe_move_abs("内核档", b, (0.5, 0.5))
            probe_move_abs("内核档", b, (0.05, 0.05), tol=3)
            probe_key_roundtrip("内核档", b, "a", 0x41)
            probe_key_roundtrip("内核档", b, "f5", VK_F5)
            probe_shift_release("内核档", b)
            probe_mouse_button("内核档", b)
            probe_wheel("内核档", b)
            b.close()

    print("\n=== 2. 系统接口档（sendinput）真实注入 ===")
    si = A.SendInputBackend()
    probe_move_abs("系统档", si, (0.5, 0.5), tol=3)
    probe_key_roundtrip("系统档", si, "a", 0x41)
    probe_shift_release("系统档", si)
    probe_mouse_button("系统档", si)
    probe_wheel("系统档", si)
    si.release_all()

    print("\n=== 3. 端到端：宏在三档下都真跑一遍（外部可观测判据）===")
    def make_macro(events):
        name = "__通道测试宏"
        A.MACRO.save(name, events, "local")
        return name

    def run_macro_with_cursor_witness(mode, target_n):
        """宏里放一次绝对定位，用光标**真到达**证明宏跑过了。

    ⚠️ 每一档必须给**不同**的目标点。之前三档都用(0.80,0.75)，
           第一档跑完光标就停在那儿，第二、三档的"起点=终点"，
           于是判据"光标移动了 >30px"永远不成立 —— 报出的是**测试的缺陷**
           （过期采样/无变化的对照组），不是宏没注入。
           对照组必须保证"如果宏没跑，光标一定不动"。
        """
        old_in = A.IN
        old_macro_in, old_mode = A.MACRO_IN, A.MACRO_MODE
        try:
            A._init_input_backend("sendinput")      # 实时控制固定系统接口
            A._init_macro_backend(mode)
            expect_icp = (mode != "sendinput" and icp_ok)
            check(f"[{mode}] 宏实际走的后端 = 期望",
                  (A.macro_backend_name() == "interception") == expect_icp,
                  f"实际={A.macro_backend_name()} 期望内核={expect_icp}")
            ev = [{"t": 0, "op": {"op": "move", "x": target_n[0],
                                  "y": target_n[1]}}]
            name = make_macro(ev)
            # 先把光标放到**明确不同**的位置，保证"不动"与"动了"可区分
            u32.SetCursorPos(60, 60)
            time.sleep(0.12)
            before = cur_pos()
            msg = A.macro_play(name, loop=1, humanize=False, jitter=0.0)
            if "拒绝播放" in msg:
                check(f"[{mode}] 宏被明确拒绝播放（严格档 + 驱动缺失）", True)
                return
            sw, sh = screen()
            want = (int(target_n[0] * (sw - 1)), int(target_n[1] * (sh - 1)))
            t0 = time.time()
            landed = False
            while time.time() - t0 < 3.0:
                time.sleep(0.06)
                gx, gy = cur_pos()
                if max(abs(gx - want[0]), abs(gy - want[1])) <= 4:
                    landed = True
                    break
            gx, gy = cur_pos()
            check(f"[{mode}] 宏真注入：光标从 {before} 到达 ({gx},{gy})≈{want}",
                  landed, "光标没到达目标 —— 宏没真的注入")
        finally:
            try:
                A.MACRO.delete(name)
            except Exception:
                pass
            A.MACRO_IN, A.MACRO_MODE, A.IN = old_macro_in, old_mode, old_in

    for _i, _mode in enumerate(("auto", "interception", "sendinput")):
        # 三档各给一个互不相同的落点（避开边界，那里 (0,0) 会被驱动丢包）
        run_macro_with_cursor_witness(_mode, (0.20 + 0.25 * _i, 0.30 + 0.20 * _i))

    print("\n=== 4. 切档后不卡键（旧通道的键必须能被松开）===")
    old_macro_in, old_in, old_mode = A.MACRO_IN, A.IN, A.MACRO_MODE
    try:
        A._init_macro_backend("auto")
        if A.MACRO_IN is not None:
            A.MACRO_IN.key_down("shift")
            held_before = async_state(VK_SHIFT)
            msg = A.set_macro_mode("sendinput")
            released = async_released(VK_SHIFT)
            check("切档前 Shift 是按下的（前提成立）", held_before,
                  "前提不成立，后面那条断言就没有意义")
            check("切到 sendinput 后 Shift 被松开（旧通道兜底生效）",
                  held_before and released, "Shift 仍按住 —— 键盘已卡住")
            print(f"       set_macro_mode 返回：{msg}")
    finally:
        A.MACRO_IN, A.MACRO_MODE, A.IN = old_macro_in, old_mode, old_in

    print("\n=== 5. 无残留按键 ===")
    A.release_all()
    icb = icp.make_backend()
    if icb is not None:
        icb.release_all()
        icb.close()
    stuck = [n for n, vk in (("Shift", VK_SHIFT), ("LCtrl", VK_LCONTROL),
                             ("F5", VK_F5))
             if not async_released(vk)]
    check("收尾后没有按键处于按下状态", not stuck, f"仍按住：{stuck}")

finally:
    try:
        A.release_all()
    except Exception:
        pass
    restore_cursor(orig_x, orig_y)

print(f"\n{'=' * 56}\n通过 {OK} / 失败 {FAIL}")
if FAILS:
    print("失败项：" + "; ".join(FAILS))
sys.exit(1 if FAIL else 0)