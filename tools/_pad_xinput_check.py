# -*- coding: utf-8 -*-
"""真机功能断言：直接调 XInputGetState 读虚拟手柄的实际报告。

LanRemote 日志的血泪教训：「手柄 API 调用要打真机功能断言，不能只查不抛」——
他们的摇杆写了错 API，被 try/except 吞掉半个月，冒烟只查"无异常"永远查不出来。
这里不查 vgamepad 有没有报错，而是从 XInput（游戏那一侧）读回真实状态。
"""
import ctypes
import json
import time
import urllib.request

BASE = "http://127.0.0.1:27610"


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


def post(op):
    req = urllib.request.Request(BASE + "/input", data=json.dumps(op).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=3).read().decode()


def read(user=0):
    st = XINPUT_STATE()
    rc = LIB.XInputGetState(user, ctypes.byref(st))
    return rc, st


LIB, NAME = load_xinput()
if LIB is None:
    print("找不到 XInput DLL，跳过")
    raise SystemExit(1)
print(f"XInput 库: {NAME}\n")

print("=== 基线（应全 0）===")
rc, st = read()
print(f"  rc={rc} wButtons=0x{st.Gamepad.wButtons:04X} LT={st.Gamepad.bLeftTrigger} "
      f"RT={st.Gamepad.bRightTrigger} LX={st.Gamepad.sThumbLX} LY={st.Gamepad.sThumbLY}")
if rc != 0:
    print("  ⚠ XInputGetState 返回非 0（玩家 1 无设备？），后续断言无意义")
    raise SystemExit(2)

print()
print("=== 按下 A(0x1000) + LB(0x0100)，左杆推到 (1.0, 1.0)，RT 拉满 ===")
post({"op": "pad_btn", "btn": "a", "down": True})
post({"op": "pad_btn", "btn": "lb", "down": True})
post({"op": "pad_stick", "side": "left", "x": 1.0, "y": 1.0})
post({"op": "pad_trigger", "side": "rt", "value": 1.0})
time.sleep(0.6)
rc, st = read()
g = st.Gamepad
print(f"  wButtons=0x{g.wButtons:04X}  LT={g.bLeftTrigger} RT={g.bRightTrigger} "
      f"LX={g.sThumbLX} LY={g.sThumbLY}")

ok_btn = bool(g.wButtons & 0x1000) and bool(g.wButtons & 0x0100)
ok_stick = g.sThumbLX > 30000 and g.sThumbLY > 30000
ok_trig = g.bRightTrigger > 200
print(f"  A+LB 生效: {'PASS' if ok_btn else 'FAIL'}")
print(f"  左杆生效: {'PASS' if ok_stick else 'FAIL'}（XInput 侧读回真值）")
print(f"  RT 生效: {'PASS' if ok_trig else 'FAIL'}")

print()
print("=== 回中后应归零 ===")
post({"op": "pad_reset"})
time.sleep(0.6)
rc, st = read()
g = st.Gamepad
print(f"  wButtons=0x{g.wButtons:04X} LT={g.bLeftTrigger} RT={g.bRightTrigger} "
      f"LX={g.sThumbLX} LY={g.sThumbLY}")
ok_zero = g.wButtons == 0 and abs(g.sThumbLX) < 2000 and abs(g.sThumbLY) < 2000
print(f"  归零: {'PASS' if ok_zero else 'FAIL'}")

print()
print("========== 真机断言 ==========")
for n, v in (("按键 A+LB", ok_btn), ("左摇杆", ok_stick), ("扳机 RT", ok_trig), ("回中归零", ok_zero)):
    print(f"  {'PASS' if v else 'FAIL'}  {n}")
print("总判定:", "全部通过 —— 游戏侧真的能读到这块虚拟手柄"
      if all([ok_btn, ok_stick, ok_trig, ok_zero]) else "存在失败项")
