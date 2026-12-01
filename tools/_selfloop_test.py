# -*- coding: utf-8 -*-
"""自我控制回环实测：主控端 hook 会不会把自己的注入事件再转发一次。

要证明的事（不能靠推理）：
  若主控端把自己当被控机（手动扫描就会发生），它注入的按键会不会
  被自己的 WH_KEYBOARD_LL 再抓到 -> 再发给被控端 -> 再注入回来……
  = 无限回环。判据是「注入的按键是否出现在 hook 收到的回调里」。
"""
import ctypes
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from ctypes import wintypes  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)

LLKHF_UP = 0x80
LLKHF_INJECTED = 0x10


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_int, wintypes.WPARAM,
                              wintypes.LPARAM)
got = []
_target = None


def _cb(ncode, wparam, lparam):
    if ncode >= 0 and lparam:
        st = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        name = {0x41: "A", 0x42: "B"}.get(st.vkCode)
        if name == _target and not (st.flags & LLKHF_UP):
            got.append((name, st.vkCode, st.flags))
    return user32.CallNextHookEx(None, ncode, wparam, lparam)


print("=== 自我控制回环实测 ===")
print("问题：主控端注入的按键，会不会被自己的 hook 再抓到？\n")

h = HOOKPROC(_cb)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC,
                                    ctypes.c_void_p, wintypes.DWORD]
hook = user32.SetWindowsHookExW(13, h, None, 0)   # WH_KEYBOARD_LL = 13
if not hook:
    print("装不上低级键盘钩子，无法测")
    sys.exit(2)
print("hook 已装上，开始注入 A 键…\n")

# 让 hook 线程跑起来
_target = "A"
user32.SendInput(0, None, None)      # 唤醒一次消息循环
time.sleep(0.3)

# 用 SendInput 注入 A —— 这正是「主控端控制自己」时被控端会做的事
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _I(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("ii", _I)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]


def _key(vk, up):
    i = INPUT()
    i.type = INPUT_KEYBOARD
    i.ii.ki.wVk = vk
    i.ii.ki.dwFlags = KEYEVENTF_KEYUP if up else 0
    return i


for _ in range(3):
    user32.SendInput(1, ctypes.byref(_key(0x41, False)), ctypes.sizeof(INPUT))
    time.sleep(0.06)
    user32.SendInput(1, ctypes.byref(_key(0x41, True)), ctypes.sizeof(INPUT))
    time.sleep(0.06)

time.sleep(0.6)
user32.UnhookWindowsHookEx(hook)

print(f"注入 A 键 3 次，hook 收到 A 的按下事件 {len(got)} 次")
for name, vk, flags in got:
    inj = "是" if (flags & LLKHF_INJECTED) else "否"
    print(f"    vk=0x{vk:02X} flags=0x{flags:02X}  INJECTED={inj}")

if got:
    print("\n⛔ 结论：注入的按键被自己的 hook 抓到了。")
    print("   所以「主控端控制自己」= 注入 -> 自hook 抓到 -> 再转发 -> 再注入 …")
    print("   kbhook 必须跳过 LLMHF_INJECTED 事件，否则自我控制必然成环。")
    sys.exit(1)
print("\n✔ hook 没抓到注入事件（不会成环）")
