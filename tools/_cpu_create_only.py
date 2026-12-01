# -*- coding: utf-8 -*-
"""create-only：dxcam.create() 后一次 grab 都不再调，纯 sleep 8 秒。
若 CPU 仍高 => create 本身拉起了自旋线程；若低 => 烧在每次 grab 里。
"""
import os
import time

import dxcam
import psutil

cam = dxcam.create(output_idx=0, output_color="BGR", processor_backend="numpy")
print("cam =", cam)
try:
    cam.grab()
except Exception as e:
    print("warm grab err:", e)
proc = psutil.Process(os.getpid())
proc.cpu_percent(None)
time.sleep(8)
v = proc.cpu_percent()
print(f"[create_only] cpu={v:7.1f}% 单核 = {v/12*100:5.1f}% 全机")
