# -*- coding: utf-8 -*-
"""真机诊断：ViGEm 虚拟手柄到底落在 XInput 哪个槽位 + 断开重连能否抢到槽位 0。

背景：之前日志 09:45 结论「ViGEm 固有跳槽位 0」是错的。GamePadStudio 现成项目证明
ViGEmBus 是「谁先插谁占低位」，reclaim_slot_zero = 断开重连抢空出的槽位 0。
本脚本用 XInputGetState 从系统层遍历 4 槽位（游戏真正读的），并实测 reclaim 机制。
"""
import ctypes
import json
import sys
import time

# --- XInput 遍历（游戏真正读的槽位，唯一可信依据）---
class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]

class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", XINPUT_GAMEPAD)]


def load_xinput():
    for dll in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
        try:
            lib = ctypes.WinDLL(dll)
            lib.XInputGetState.argtypes = [ctypes.c_uint, ctypes.POINTER(XINPUT_STATE)]
            lib.XInputGetState.restype = ctypes.c_uint
            return lib, dll
        except OSError:
            continue
    return None, None


LIB, NAME = load_xinput()
if LIB is None:
    print("找不到 XInput DLL，跳过")
    sys.exit(1)
print(f"XInput 库: {NAME}\n", flush=True)


def occupied_slots():
    """返回当前被占用的 XInput 槽位列表（ERROR_SUCCESS=有设备）。"""
    out = []
    for i in range(4):
        st = XINPUT_STATE()
        if LIB.XInputGetState(i, ctypes.byref(st)) == 0:  # ERROR_SUCCESS
            out.append(i)
    return out


def dump(label):
    slots = occupied_slots()
    print(f"  [{label}] XInput 占用槽位 = {slots}  (玩家{', '.join(str(s+1) for s in slots) if slots else '无'})",
          flush=True)
    return slots


# --- 1. 基线：当前谁占着 ---
print("=== 1. 基线（创建 ViGEm 手柄前，看谁占着槽位）===", flush=True)
dump("基线")

# --- 2. 创建 ViGEm 手柄 ---
print("\n=== 2. 创建 ViGEm 手柄，看真实落点 ===", flush=True)
import vgamepad as vg
pad = vg.VX360Gamepad()

# 读 ViGEm 内部索引（get_index）和 user_index，对比真实槽位
try:
    gi = pad.get_index()
except Exception as e:
    gi = f"err:{e}"
try:
    from vgamepad.win import vigem_client as vcli
    u = ctypes.c_ulong()
    rc = vcli.vigem_target_x360_get_user_index(pad._busp, pad._devicep, ctypes.byref(u))
    ui = u.value
except Exception as e:
    ui = f"err:{e}"

before = dump("创建后")
print(f"  get_index()={gi}  vigem_target_x360_get_user_index()={ui}", flush=True)
print(f"  -> 真实落点(系统层)={before}，ViGEm 自报 user_index={ui}", flush=True)

# 按 A 键确认到底哪个槽位真的是它
pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
pad.update()
time.sleep(0.3)
for i in range(4):
    st = XINPUT_STATE()
    if LIB.XInputGetState(i, ctypes.byref(st)) == 0 and st.Gamepad.wButtons & 0x1000:
        print(f"  -> A 键确认：真实槽位 = {i}（玩家{i+1}）", flush=True)
pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
pad.update()

# --- 3. 断开重连，看能否抢到槽位 0 ---
print("\n=== 3. 断开重连（reclaim_slot_zero 核心），看能否抢到槽位 0 ===", flush=True)
for attempt in range(1, 4):
    # 断开
    try:
        from vgamepad.win.vigem_client import vigem_target_remove, vigem_target_free
        busp, devp = pad._busp, pad._devicep
        vigem_target_remove(busp, devp)
        vigem_target_free(devp)
        pad._devicep = None
        pad._busp = None
    except Exception as e:
        print(f"  断开异常: {e}", flush=True)
    time.sleep(0.5)
    mid = dump(f"第{attempt}次 断开后")
    # 重连
    pad = vg.VX360Gamepad()
    time.sleep(0.5)
    after = dump(f"第{attempt}次 重连后")
    try:
        gi = pad.get_index()
    except Exception:
        gi = "?"
    print(f"    get_index()={gi}  槽位变化: {mid} -> {after}", flush=True)
    if 0 in after:
        print(f"    ★★★ 第{attempt}次重连成功抢到槽位 0（玩家1）！", flush=True)
        break
else:
    print("\n  ⚠ 3 次重连都没抢到槽位 0 —— 说明槽位 0 一直被别的东西占着（UU/物理手柄/Steam）",
          flush=True)

# --- 4. 清理：销毁，不留幽灵节点 ---
print("\n=== 4. 清理 ===", flush=True)
try:
    from vgamepad.win.vigem_client import vigem_target_remove, vigem_target_free
    if getattr(pad, "_busp", None) and getattr(pad, "_devicep", None):
        vigem_target_remove(pad._busp, pad._devicep)
        vigem_target_free(pad._devicep)
        pad._devicep = None
        pad._busp = None
except Exception:
    pass
time.sleep(0.5)
dump("清理后")

print("\n=== 结论 ===", flush=True)
print("若第3步任一次重连后槽位含 0 → reclaim 机制有效，移植即可。", flush=True)
print("若始终不含 0 → 槽位 0 被外部设备占着，需 HidHide 隐藏或先关 UU/物理手柄。", flush=True)
