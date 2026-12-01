# -*- coding: utf-8 -*-
"""单独测 dxcam 的 grab 行为，回答两个问题：
  1) 屏幕静止 + 只有鼠标在动时，grab() 到底返回 None 还是阻塞？
  2) 每次 grab 的耗时分布（有没有卡死在某一次调用里几十秒不返回）？

用法：python tools/_dxcam_probe.py [秒数]
"""
import ctypes
import sys
import threading
import time

import dxcam

SEC = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
_stop = time.time() + SEC


def poke_mouse():
    """持续用 SendInput 移动光标，制造画面变化。"""
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("mi", MOUSEINPUT)]

    MOVE = 0x0001
    ABS = 0x8000
    i = 0
    while time.time() < _stop:
        i += 1
        x = int(10000 + 40000 * ((i % 40) / 40.0))
        inp = INPUT(0, MOUSEINPUT(x, 30000, 0, MOVE | ABS, 0, None))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
        time.sleep(0.02)


print(f"创建 dxcam ... 目标时长 {SEC}s")
cam = dxcam.create(output_idx=0, output_color="BGR")
if cam is None:
    print("dxcam.create 返回 None —— 采集器创建失败（显卡/权限/无显示器）")
    sys.exit(1)
print("start ...", cam)
cam.start()

threading.Thread(target=poke_mouse, daemon=True).start()

ok = none_c = 0
max_dt = 0.0
slow = []
t0 = time.time()
last_report = t0
prev_ok = 0

while time.time() < _stop:
    ta = time.time()
    f = cam.grab()
    dt = (time.time() - ta) * 1000
    if f is None:
        none_c += 1
    else:
        ok += 1
    if dt > max_dt:
        max_dt = dt
    if dt > 200:
        slow.append(round(dt, 1))
    now = time.time()
    if now - last_report >= 5.0:
        print(f"[{now - t0:5.1f}s] 成功 {ok:5d} (本段 {ok - prev_ok:4d})  "
              f"None {none_c:5d}  最大单次 {max_dt:8.1f} ms  "
              f"慢调用(>200ms) {len(slow)} 次 {slow[-5:]}")
        prev_ok = ok
        last_report = now

print(f"结束：成功 {ok}  None {none_c}  最大单次耗时 {max_dt:.1f} ms")
print(f"      慢调用明细（前 10）：{slow[:10]}")
try:
    cam.stop()
except Exception as e:
    print("stop 异常", e)
print("done")
