# -*- coding: utf-8 -*-
"""复现实验：隔离空闲态 7.9 核的元凶。

变体（用 argv[1] 选择，全部按 agent 空闲节奏 8fps / 113ms 圈）：
  base      —— 只有 dxcam grab
  mean      —— grab + _looks_changed 同款 reshape(...).mean()
  encode    —— grab + cv2.imencode 全尺寸
  cv2mean   —— grab + cv2.resize 换掉 mean（候选优化）
  all       —— grab + mean + imencode（模拟当前 agent）
  all_off   —— all 但 cv2.setNumThreads(0)（验证 OpenCV 线程池嫌疑）

每个变体跑 8 秒，打印进程 CPU（单核口径）。判据=外部可观测。
"""
import os
import sys
import time

import numpy as np

variant = sys.argv[1] if len(sys.argv) > 1 else "all"
if variant == "all_off":
    import cv2
    cv2.setNumThreads(0)
else:
    import cv2

import dxcam
import psutil

cam = dxcam.create(output_idx=0, output_color="BGR", processor_backend="numpy")
proc = psutil.Process(os.getpid())

_prev = None


def looks_changed_mean(f):
    """agent.py 现行实现（float64 全图 mean）"""
    global _prev
    h, w = f.shape[0], f.shape[1]
    n = 32
    gh, gw = max(1, h // n), max(1, w // n)
    small = f[:gh * n, :gw * n].reshape(n, gh, n, gw, 3).mean(axis=(1, 3))
    if _prev is None or _prev.dtype != small.dtype:
        _prev = small
        return True
    d = np.abs(small - _prev)
    return bool(d.max() >= 2.0 or d.mean() > 0.5)


_prev2 = None


def looks_changed_cv2(f):
    """候选：cv2.resize INTER_AREA（uint8）"""
    global _prev2
    small = cv2.resize(f, (32, 32), interpolation=cv2.INTER_AREA)
    if _prev2 is None:
        _prev2 = small
        return True
    d = cv2.absdiff(small, _prev2).astype(np.int16)
    changed = bool(d.max() >= 2 or d.mean() > 0.5)
    if changed:
        _prev2 = small
    return changed


def run(seconds: float):
    global _prev, _prev2
    proc.cpu_percent(None)
    t_end = time.time() + seconds
    n = 0
    while time.time() < t_end:
        t0 = time.time()
        f = cam.grab()
        if f is not None:
            if variant in ("mean", "all", "all_off"):
                looks_changed_mean(f)
            if variant == "cv2mean":
                looks_changed_cv2(f)
            if variant in ("encode", "all", "all_off"):
                cv2.imencode(".jpg", f, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            n += 1
        dt = time.time() - t0
        time.sleep(max(0.002, 0.113 - dt))
    v = proc.cpu_percent()
    print(f"[{variant:>8}] frames={n:3d}  cpu={v:7.1f}% 单核 = {v/12:5.1f}% 全机")


run(8.0)
