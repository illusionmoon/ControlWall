# -*- coding: utf-8 -*-
"""定位：驱动已生效但设备枚举收不到事件。

逐项排除：单 filter vs 双 filter、wait 超时长度、SendInput 是否真的产生事件。
"""
import sys
import threading
import time

from interception import ffi, lib
from pynput.keyboard import Controller as KC

KS = ffi.new("InterceptionKeyStroke *")
MS = ffi.new("InterceptionMouseStroke *")


def trial(name, setup_mouse, timeout_ms, gen, wait_after=1.2):
    ctx = lib.interception_create_context()
    lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                                lib.INTERCEPTION_FILTER_KEY_ALL)
    if setup_mouse:
        lib.interception_set_filter(ctx, lib.interception_is_mouse,
                                    lib.INTERCEPTION_FILTER_MOUSE_ALL)
    got = []
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            d = lib.interception_wait_with_timeout(ctx, timeout_ms)
            if not d:
                continue
            got.append(("kb", d))
            try:
                lib.interception_receive(ctx, d, KS, 1)
            except Exception as e:
                try:
                    lib.interception_receive(ctx, d, MS, 1)
                    got[-1] = ("mouse", d)
                except Exception as e2:
                    got[-1] = ("fail", f"{e} / {e2}")

    th = threading.Thread(target=loop, daemon=True)
    th.start()
    time.sleep(0.4)
    gen()
    time.sleep(wait_after)
    stop.set()
    time.sleep(0.3)
    lib.interception_destroy_context(ctx)
    print(f"{name:36s} -> {len(got):>2} 个事件  {got[:3]}")
    return got


def kb_gen():
    KC().press("j")
    time.sleep(0.06)
    KC().release("j")


def real_mouse_gen():
    import ctypes
    ctypes.windll.user32.mouse_event(0x0001, 30, 20, 0, 0)   # MOVE
    ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)     # DOWN
    ctypes.windll.user32.mouse32_event = None
    ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)     # UP


print("=== 1. 只有键盘 filter ===")
trial("kb only / 200ms", False, 200, kb_gen)

print("\n=== 2. 键盘 + 鼠标 双 filter ===")
trial("kb+mouse / 200ms", True, 200, kb_gen)

print("\n=== 3. 键盘 only + 2 秒超时 ===")
trial("kb only / 2000ms", False, 2000, kb_gen, wait_after=3.0)

print("\n=== 4. 键盘 + 真实鼠标移动事件 ===")
trial("kb+mouse / 真实鼠标", True, 200, real_mouse_gen, wait_after=1.5)

print("\n=== 5. 连续按多个键（排除单次事件丢失）===")
def many():
    for c in "abcdef":
        KC().press(c)
        time.sleep(0.05)
        KC().release(c)
        time.sleep(0.05)


trial("kb only / 6 连击", False, 200, many, wait_after=1.5)