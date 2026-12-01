# -*- coding: utf-8 -*-
"""启动瘦身版 exe 并用 _cpu_probe 三态实测（保持进程在窗口内存活）。"""
import os
import subprocess
import sys
import time

import psutil

DIST = r"C:\Users\Public\WorkBuddy\CameraWall\dist"
PORT = 27610
PROBE = r"C:\Users\Public\WorkBuddy\CameraWall\tools\_cpu_probe.py"

os.chdir(DIST)
proc = subprocess.Popen(["ControlWallHostQuiet.exe"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(14)
ps = [p for p in psutil.process_iter(["name"])
      if p.info["name"] == "ControlWallHostQuiet.exe"]
real = max(ps, key=lambda p: p.memory_info().rss)
print(f"真身 pid={real.pid}")

sys.argv = ["_cpu_probe.py", str(real.pid), str(PORT)]
exec(open(PROBE, encoding="utf-8").read())

try:
    proc.terminate()
except Exception:
    pass
