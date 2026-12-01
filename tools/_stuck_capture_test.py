# -*- coding: utf-8 -*-
"""复现「采集器半死」并验证三道防线能否自愈。

故障注入（对应 2026-10-06 现场）：
  旧版行为 = grab() 抛异常时 _pending_src 保留旧帧 -> 出帧判定被蒙混成
  「成功」-> _last_frame_at 一直刷新 -> 看门狗不触发 -> 同一张旧图推 17fps。

验证三件事：
  A. _grab_jpeg 抛异常后 _pending_src 必须为 None（旧帧不许冒充新帧）
  B. _looks_changed 能识别「同一张图」（内容不变 -> 不递增 seq）
  C. 完整链路：注入假帧后推流内容不再冻结
"""
from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

import agent.agent as A

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}   {detail}")


print("[A] grab 异常时不得留下旧帧冒充新帧")
A._backend = "dxgi"
A._pending_src = np.zeros((10, 10, 3), np.uint8)     # 假装上一帧还在
A._grab_err = 0


class _Boom:
    def grab(self):
        raise RuntimeError("Desktop duplication access loss")


A._cam = _Boom()
data, tried, g_ms, e_ms = A._grab_jpeg(True)
check("grab 抛异常 -> 返回 None", data is None, f"data={data}")
check("grab 抛异常 -> _pending_src 被清空（旧帧不冒充新帧）",
      A._pending_src is None, f"_pending_src={'None' if A._pending_src is None else 'STALE'}")
check("grab 抛异常 -> grab_err 计数 +1", A._grab_err == 1, f"grab_err={A._grab_err}")

print("\n[B] _looks_changed：内容不变时必须判定为「没变」")
A._probe_prev = None
f1 = np.full((1080, 1920, 3), 77, np.uint8)
check("第一帧总是算变化（没有基准）", A._looks_changed(f1) is True)
check("完全相同的第二帧 -> 判定没变化", A._looks_changed(f1.copy()) is False)
f2 = f1.copy()
f2[::17, ::13] = 250            # 规则网格变化：必然落在采样点上
check("网格状变化 -> 判定有变化", A._looks_changed(f2) is True)
f3 = f1.copy()
f3[500:540, 500:540] = 250      # 块状变化 40x40
check("块状变化(40x40) -> 判定有变化", A._looks_changed(f3) is True)
f4 = f1.copy()
f4[1000:1008, 300:308] = 250    # 极小变化 8x8（16 点采样必漏，降采样必抓）
check("极小变化(8x8) -> 判定有变化（16点采样会漏，降采样不能漏）",
      A._looks_changed(f4) is True)
# 基准语义 = 「上次推送的帧」。此刻基准是 f4（8x8 变化那张），
# 回到 f1 确实又变了 —— 该推（否则主控端停在 f4，而实际画面已是 f1）。
check("回到原图 -> 判定有变化（基准是刚才推过的那张）",
      A._looks_changed(f1.copy()) is True)
check("再一张同样的图 -> 没变化（半死采集器的核心场景）",
      A._looks_changed(f1.copy()) is False)
check("连续同一张第三次 -> 依旧没变化（seq 不前进 -> 看门狗能自愈）",
      A._looks_changed(f1.copy()) is False)

print("\n[C] 采集循环出帧判定：旧帧不得让 seq 前进")
# 模拟采集循环里那段判定的等价逻辑
A._frame_seq = 100
A._probe_prev = None
src = np.full((1080, 1920, 3), 30, np.uint8)
A._pending_src = src
# 第一遍：认作新帧
assert A._looks_changed(A._pending_src) is True
A._frame_seq += 1
seq_after_first = A._frame_seq
# 第二遍：同一张图 -> 不许再递增
A._pending_src = src
if A._looks_changed(A._pending_src):
    A._frame_seq += 1
check("同一张图重复到达 -> seq 不再递增（主控端不会收到假新帧）",
      A._frame_seq == seq_after_first,
      f"seq {seq_after_first} -> {A._frame_seq}")

print("\n[D] 真实 numpy 帧上的行为（不手工构造）")
rng = np.random.default_rng(7)
real1 = rng.integers(0, 255, (720, 1280, 3), dtype=np.uint8)
real2 = rng.integers(0, 255, (720, 1280, 3), dtype=np.uint8)
A._probe_prev = None
a = A._looks_changed(real1)
b = A._looks_changed(real1.copy())
c = A._looks_changed(real2)
check("随机噪声帧：首帧变化 / 自身不变 / 另一帧变化",
      a is True and b is False and c is True, f"{a}/{b}/{c}")

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
sys.exit(1 if FAIL else 0)
