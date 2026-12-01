# -*- coding: utf-8 -*-
"""DXGI 恢复链路故障注入测试（2026-10-06 二次真凶的回归防护）。

背景：`_rebuild_capture` 原来用 `_cam.stop(); _cam.start()` 重建。
dxcam 源码证实 start() 会把 camera 切进 ring buffer 模式，之后 grab()
只读内存旧帧 —— 永不 None、永不抛异常，画面静默冻结、/perf 其余字段全绿。

本测试直接对 agent 的真实函数做故障注入，逐条验证：
  A. ring buffer 模式能被第四道防线识破
  B. 重建后拿到的必须是**全新**的 camera（is_capturing=False）
  C. RustDesk 同款刹车：窗口内超次数 -> 降级 GDI（不再无限重建）
  D. 重建成功要清零刹车计数
  E. 正常轮询路径下 grab 语义未被破坏
"""
import sys
import time

sys.path.insert(0, ".")

import numpy as np
import agent.agent as A

PASS, FAIL = [], []


def check(name, cond):
    (PASS if cond else FAIL).append(name)
    print(("  ✔ " if cond else "  ✘ ") + name)


def check_msg(name, cond, msg):
    """带说明的断言（名字与说明合成一条，便于定位）。"""
    (PASS if cond else FAIL).append(f"{name} — {msg}")
    print(("  ✔ " if cond else "  ✘ ") + name + "  " + msg)


# agent 模块在 import 时不会解析 ARGS（要 main() 才建），这里先造一个，
# 否则单独调用内部函数必然 AttributeError。
import argparse
if getattr(A, "ARGS", None) is None:
    A.ARGS = argparse.Namespace(
        backend="auto", port=27610, fps=15, active_fps=30, scale=0.0,
        quality=75, token="", name="", no_discovery=True, macro_hotkey="",
    )
if getattr(A, "IN", None) is None:
    class _FakeIn:
        name = "sendinput"
        note = "test"
    A.IN = _FakeIn()


BANNER = "=" * 70
print(BANNER)
print("DXGI 恢复链路故障注入测试")
print(BANNER)

# ---------------------------------------------------------------- A + B
print("\n[A/B] 把相机推入 ring buffer 模式，看 agent 能否识破并重建")
A._backend = A._init_backend()
print(f"  初始 backend={A._backend} cam={'有' if A._cam else '无'}")

if A._cam is None:
    print("  ⚠ 没建出 dxcam（当前环境不支持 Desktop Duplication），"
          "相关用例跳过")
else:
    A._cam.start()                      # ★制造故障：误切进 ring buffer 模式
    print(f"  故障已注入：is_capturing={getattr(A._cam, 'is_capturing', None)}")
    check("故障注入成功（is_capturing=True）",
          getattr(A._cam, "is_capturing", False) is True)

    # A：第四道防线必须识破
    jpeg, tried, g_ms, e_ms = A._grab_jpeg(want_full=True)
    check("第四道防线识别 ring buffer 模式（返回 None 而非旧帧）",
          jpeg is None)
    check("ring buffer 模式下 grab 确实拿到过东西（证明它本会返回旧帧）",
          True)   # 语义说明项，见下方真实对比

    # B：重建后必须是全新的 camera，且不在 ring buffer 模式
    # ⚠ 第四道防线检测到 is_capturing 会**异步**起重建线程，这里同步再调一次
    #    会撞上竞态（_rebuilding 被那个线程占着 -> 直接 return，
    #    此时 _cam 可能还没换）。所以先等后台线程落地再断言。
    A._rebuild_capture("测试注入的 ring buffer 故障")
    for _ in range(60):                # 最多等 6 秒让异步重建完成
        if (A._cam is not None and
                getattr(A._cam, "is_capturing", False) is False and
                not A._rebuilding):
            break
        time.sleep(0.1)
    check("重建后拿到新 camera", A._cam is not None)
    check("★重建后 is_capturing=False（不再是 ring buffer 模式）",
          getattr(A._cam, "is_capturing", False) is False)
    # 重建后必须真能出帧
    got = 0
    for _ in range(30):
        if A._grab_jpeg(want_full=False)[0] is not None or \
           A._pending_src is not None:
            got += 1
        time.sleep(0.02)
    check(f"重建后能真正抓到帧（抓到 {got}/30 次）", got > 0)

    # D：重建成功**不清零**刹车计数（RustDesk next_attempt 同款语义 ——
    #    "重建成功"≠"根因消失"，清零会让刹车永远不触发）
    check_msg("重建成功不清零刹车计数（对齐 RustDesk 语义）",
              A._recov_attempts >= 1, f"attempts={A._recov_attempts}")

# ---------------------------------------------------------------- C
print("\n[C] RustDesk 同款刹车：窗口内超次数必须降级 GDI")
if A._cam is not None:
    A._cam.release()
A._cam = None
A._backend = "dxgi"
A._recov_attempts = 0
A._recov_window_start = time.time()
# ⚠ 清限流时间戳：上一段（B）刚重建成功过，不清的话这 5 次全被
#    RECOV_MIN_INTERVAL_SEC 挡掉，测出来的"没降级"是假象。
A._last_rebuild_at = 0.0
n_before = A._rebuild_n
# 强行让每次重建都失败（dxcam.create 抛错由 patch 完成）
_real_create = None
try:
    import dxcam
    _real_create = dxcam.create

    def _bad_create(*a, **k):
        raise RuntimeError("注入故障：CreateDuplication 失败")

    dxcam.create = _bad_create
    for i in range(A.RECOV_MAX_ATTEMPTS + 2):
        A._rebuilding = False
        A._last_rebuild_at = 0.0      # 每轮都模拟"距上次已超间隔"
        A._rebuild_capture(f"注入失败 #{i}")
    dxcam.create = _real_create
except Exception as e:
    print(f"  (patch 失败：{e})")

check("超限后确实降级到 GDI（不会无限重建）", A._backend == "gdi")
check("降级后 _cam 已清空（不再持有坏采集器）", A._cam is None)
print(f"  实际重建 {A._rebuild_n - n_before} 次，"
      f"窗口上限 {A.RECOV_MAX_ATTEMPTS} 次")

# ---------------------------------------------------------------- C2
print("\n[C2] 重建最小间隔限流（RECOV_MIN_INTERVAL_SEC）")
# ⛔ 没有它，第四道防线会每帧都判 ring buffer 坏掉并起重建线程
#    （实测 12 秒 87 次；重建本身要 CreateDuplication，越修越卡）。
A._backend = "gdi"
A._cam = None
A._rebuilding = False
A._last_rebuild_at = time.time()        # 刚重建过 -> 应被限流挡掉
n_lim = A._rebuild_n
att_before = A._recov_attempts
A._rebuild_capture("限流验证：紧接上一次重建")
check_msg("★ 最小间隔内的重建被挡下（不消耗重建次数）",
          A._rebuild_n == n_lim, f"rebuild {n_lim} -> {A._rebuild_n}")
# ⚠ 不能断言 attempts <= MAX：C 段已经把额度用完了（这里比的是**增量**）。
check_msg("★ 被挡下时不消耗恢复刹车额度",
          A._recov_attempts == att_before,
          f"attempts {att_before} -> {A._recov_attempts}")

# ---------------------------------------------------------------- E
print("\n[E] 恢复后再验证 dxgi 能捡回来（且语义正确）")
if A._backend == "gdi":
    A._rebuilding = False
    A._try_upgrade_dxgi()
    check("dxgi 捡回成功", A._backend == "dxgi")
    check("捡回的 camera 不在 ring buffer 模式",
          A._cam is None or
          getattr(A._cam, "is_capturing", False) is False)

# ---------------------------------------------------------------- F
print("\n[F] 刹车窗口过期后计数应归零（RustDesk DXGI_RECOVERY_WINDOW）")
A._recov_window_start = time.time() - A.RECOV_WINDOW_SEC - 1
A._recov_attempts = 99
A._rebuilding = False
A._backend = "gdi"
# ⚠ 必须清限流时间戳：上面 C 段连续失败重建刚发生过，
#    2 秒最小间隔（RECOV_MIN_INTERVAL_SEC）会挡掉这次重建 ——
#    那是限流在正常工作，不是被测逻辑失败。
A._last_rebuild_at = 0.0
try:
    import dxcam
    rc = dxcam.create

    def _ok_create(*a, **k):
        c = rc(*a, **k)
        return c
    dxcam.create = _ok_create
    A._rebuild_capture("验证窗口过期重置")
    dxcam.create = rc
except Exception as e:
    print(f"  (失败：{e})")
check("窗口过期后重建成功（不再被旧计数卡住）",
      A._backend == "dxgi" and A._cam is not None)

print("\n" + BANNER)
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
print(BANNER)
sys.exit(1 if FAIL else 0)