# -*- coding: utf-8 -*-
"""Interception 收不到事件的根因排查。

已确认事实：
  · 驱动已生效（create_context 非空、keyboard.sys/mouse.sys 已替换、
    服务 RUNNING、UpperFilters=[keyboard, kbdclass]）
  · SendInput 真实生效（光标 +216px）
  · 但 interception_wait 从不返回设备

要查的：Windows 版本 / 驱动文件版本 / precedence / 阻塞 wait 行为。
"""
import ctypes
import threading
import time

import winreg
from interception import ffi, lib

KS = ffi.new("InterceptionKeyStroke *")
MS = ffi.new("InterceptionMouseStroke *")

print("=== 1. Windows 版本（Interception 是 2007 年的驱动）===")
try:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as k:
        for nm in ("ProductName", "DisplayVersion", "CurrentBuild",
                   "UBR", "BuildLabEx", "InstallationType"):
            try:
                print(f"   {nm:18s} = {winreg.QueryValueEx(k, nm)[0]}")
            except OSError:
                pass
except Exception as e:
    print("   ERR", e)

print()
print("=== 2. 驱动文件版本信息 ===")
for f in (r"C:\Windows\System32\drivers\keyboard.sys",
          r"C:\Windows\System32\drivers\mouse.sys"):
    try:
        import os
        sz = os.path.getsize(f)
        raw = open(f, "rb").read()
        # 找版本字符串
        import re
        vs = set(re.findall(rb"[\x20-\x7e]{6,60}Driver[\x20-\x7e]{0,40}", raw))
        print(f"   {f}  {sz} bytes")
        print("      片段:", [v.decode('latin1')[:70] for v in list(vs)[:3]])
    except Exception as e:
        print(f"   {f} ERR {e}")

print()
print("=== 3. 阻塞式 interception_wait（不用 with_timeout）能否返回 ===")
ctx = lib.interception_create_context()
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
print("   set_filter 后 get_filter =", hex(lib.interception_get_filter(ctx) or 0))
print("   interception_precedence =", lib.interception_precedence())

res = {}


def blocking():
    t0 = time.time()
    d = lib.interception_wait(ctx)          # 无超时，永久阻塞
    res["dev"] = d
    res["t"] = time.time() - t0


th = threading.Thread(target=blocking, daemon=True)
th.start()
time.sleep(2.5)
print("   阻塞 wait 2.5 秒后有返回吗 ->", "dev" in res)

# 试着显式设 precedence 0（最优先）
try:
    lib.interception_set_precedence(ctx, 0)
    print("   interception_set_precedence(0) 调用成功")
except Exception as e:
    print("   interception_set_precedence ERR", e)

# 用 SendInput 打一发，看阻塞 wait 是否被唤醒
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _U)]


inp = INPUT(type=0)
inp.mi = MOUSEINPUT(60, 40, 0, 0x0001, 0, None)
print("   SendInput 鼠标移动 ->", ctypes.windll.user32.SendInput(
    1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
time.sleep(2.0)
print("   阻塞 wait 被唤醒了吗 ->", "dev" in res, res)
if "dev" in res:
    try:
        print("   receive ->", lib.interception_receive(ctx, res["dev"], KS, 1),
              "press=", KS.press, "scan=", hex(KS.scan))
    except Exception as e:
        print("   receive ERR", e)

print()
print("=== 4. 硬件 ID（interception_get_hardware_id）===")
ctx2 = lib.interception_create_context()
lib.interception_set_filter(ctx2, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)
for wait_ms in (300, 300):
    d = lib.interception_wait_with_timeout(ctx2, wait_ms)
    print(f"   mouse filter wait({wait_ms}) -> {d}")
    if d:
        break
lib.interception_destroy_context(ctx2)
print("\n诊断结束")