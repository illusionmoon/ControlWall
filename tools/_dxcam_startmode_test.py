# -*- coding: utf-8 -*-
"""实测 dxcam 的 stop()/start() 对 grab() 语义的破坏性影响。

复现 _rebuild_capture 里的 `cam.stop(); cam.start()`：
start() 会把 camera 切到「后台线程 + ring buffer」模式，
此后 grab() 走 _peek_latest_buffered_frame()，不再真抓 Desktop Duplication。
"""
import sys, time
sys.path.insert(0, ".")

import dxcam
import numpy as np

BANNER = "=" * 68


def probe(tag, seconds=2.0):
    """在 seconds 内统计 grab() 返回帧的内容变化率。"""
    hashes = []
    nones = 0
    errs = 0
    t_end = time.time() + seconds
    while time.time() < t_end:
        try:
            f = cam.grab()
        except Exception as e:
            errs += 1
            time.sleep(0.01)
            continue
        if f is None:
            nones += 1
            time.sleep(0.01)
            continue
        # 用缩略图签名判断内容
        h = f[:64, ::64]
        hashes.append(int(h.sum()))
        time.sleep(0.02)
    uniq = len(set(hashes))
    print(f"[{tag}] 帧={len(hashes)} None={nones} 异常={errs} "
          f"唯一内容={uniq} is_capturing={getattr(cam, 'is_capturing', '?')}")
    return uniq, len(hashes)


print(BANNER)
print("实验：_rebuild_capture 的 cam.stop()+cam.start() 对 grab() 的影响")
print(BANNER)

cam = dxcam.create(output_idx=0, output_color="BGR", processor_backend="numpy")
cam.grab()
print(f"初始 is_capturing={cam.is_capturing}  （我们项目一直是 False，靠轮询 grab）")
print()

print("--- 阶段 A：正常轮询 grab（当前代码路径）---")
probe("A 正常轮询", 2.5)
print()

print("--- 执行 _rebuild_capture 的等价动作 ---")
try:
    cam.stop()
    print("cam.stop() ok")
except Exception as e:
    print("cam.stop() 异常:", e)
try:
    cam.start()
    print("cam.start() ok  <-- 注意这里")
except Exception as e:
    print("cam.start() 异常:", type(e).__name__, e)
print(f"现在 is_capturing={cam.is_capturing}  "
      f"{'★ 已切到 ring buffer 模式' if cam.is_capturing else ''}")
print()

print("--- 阶段 B：stop()+start() 之后同样的轮询 grab ---")
u2, n2 = probe("B 重建后", 3.0)
print()

print("--- 验证：此时 grab 是否还在真抓 Desktop Duplication ---")
print("    若 grab 走 ring buffer，即使后台线程死了也会一直返回同一张旧帧；")
print("    且永远不会返回 None、也永远不会抛异常。")
f1 = cam.grab()
time.sleep(0.3)
f2 = cam.grab()
same = (f1 is not None and f2 is not None and
        np.array_equal(f1[:64, ::64], f2[:64, ::64]))
print(f"    两次 grab 内容相同: {same}")

print()
print(BANNER)
verdict = "★★ 证实：start() 破坏语义" if getattr(cam, "is_capturing", False) else "未复现"
print(f"结论：{verdict}")
print("=" * 68)
try:
    cam.stop()
    cam.release()
except Exception:
    pass