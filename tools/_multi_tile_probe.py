# -*- coding: utf-8 -*-
"""多路并发复现：模拟屏幕墙 N 格 + 控制窗同时取流。

单路已验证正常（219 帧/8s 全解码）。这里复现用户的真实场景：
  8 路墙格 scale=0.35 fps=15  +  1 路控制窗 scale=0.8 fps=60
看是否出现「全部卡住」。每路独立报告帧数，最后给总判定。

⛔⛔ 2026-10-10 判据修正（这个探针原来会误报"全卡住"）：
  原判据是「每路 fps > 3 才算 OK」。但本项目**静止桌面本来就不推帧**
  （内容没变 → `_looks_changed()` 判否 → 不递增 seq，这是省带宽的设计，
   见 MEMORY「变化率判据先自证前提」）。桌面没人动时 9 路全 2~3fps 属于
  **正常**，却被判成「卡住路数 9/9」，浪费排查时间。
  新判据分三步：
    1) **跳过预热**：等首帧到达才开始计时（原来把连接建立的 1~2s 算进去了）。
    2) **自证前提**：整个窗口内 agent 一帧都没出（`frames` 不涨）＝画面根本
       没变化 → 判"跳过(环境原因)"，绝不当故障。
    3) **相对判据**：agent 出帧健康时，**某一路**几乎收不到帧（< 1fps）才算
       真卡住——单路冻死 vs 全员静止，这是两码事。
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from gui.view import MjpegView

HOST = "http://127.0.0.1:27610/stream"
TILES = int(os.environ.get("TILES", "8"))
SECS = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
# 单路低于这个帧率、且 agent 侧确实在出帧，才算"这一路卡住"
STUCK_FPS = 1.0

app = QApplication(sys.argv[:1])


def agent_perf():
    import json
    import urllib.request
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open("http://127.0.0.1:27610/perf", timeout=2) as r:
            return json.loads(r.read().decode())
    except Exception:
        return {}


views = []
for i in range(TILES):
    v = MjpegView(hud=False)
    v.resize(400, 260)
    v.show()
    v.start(f"{HOST}?fps=15&scale=0.35")
    views.append(v)
# 控制窗那一路：要大图 + 高帧率
ctl = MjpegView(hud=False)
ctl.resize(1100, 620)
ctl.show()
ctl.start(f"{HOST}?fps=60&scale=0.8")
views.append(ctl)

# ---- 1) 跳过预热：等所有路都收到首帧（最多 5s），再开始计时 ----
_warm_deadline = time.time() + 5.0
while time.time() < _warm_deadline and any(v._frames_in == 0 for v in views):
    app.processEvents()
    time.sleep(0.02)
time.sleep(0.5)                 # 再稳半秒
for v in views:
    v._frames_in = 0            # 归零，只统计稳态窗口
    v._bytes_in = 0

t0 = time.time()
p_start = agent_perf()
fa0 = p_start.get("frames", 0)
print(f"{'t(s)':>5} | " + " ".join(f"{'v'+str(i):>7}" for i in range(len(views)))
      + " | agent本秒出帧", flush=True)

last = [v._frames_in for v in views]
_frames_prev = fa0
_t_prev = t0


def tick():
    global last, _frames_prev, _t_prev
    el = time.time() - t0
    cur = [v._frames_in for v in views]
    d = [c - l for c, l in zip(cur, last)]
    last = cur
    p = agent_perf()
    pf = p.get("frames", 0)
    now = time.time()
    inst_fps = (pf - _frames_prev) / max(1e-6, now - _t_prev)
    _frames_prev, _t_prev = pf, now
    print(f"{el:5.1f} | " + " ".join(f"{x:7d}" for x in d)
          + f" | {inst_fps:5.1f} (lap={p.get('lap_ms', 0):.0f}ms "
            f"small={p.get('small_ms', 0):.1f}ms grab={p.get('grab_ms', 0):.1f}ms "
            f"none={p.get('grab_none', 0)} err={p.get('grab_err', 0)})", flush=True)


tt = QTimer()
tt.timeout.connect(tick)
tt.start(1000)
QTimer.singleShot(int(SECS * 1000), app.quit)
app.exec()

el = max(1e-6, time.time() - t0)
p_end = agent_perf()
agent_frames = p_end.get("frames", 0) - fa0

print("\n===== 每路总帧 / 判定 =====")
per = []
for i, v in enumerate(views):
    tag = "控制窗" if i == TILES else f"墙格{i}"
    fps = v._frames_in / el
    per.append((tag, fps))
    print(f"{tag:8s} frames={v._frames_in:5d}  {fps:5.1f}fps  "
          f"bytes={v._bytes_in/1048576:6.1f}MB  stalled={v._stalled}")

# ---- 2) 前提守卫：agent 整窗口没出帧 = 画面没变化，环境原因，不算故障 ----
if agent_frames <= 1:
    print(f"\n[跳过] 本窗口 agent 只出了 {agent_frames} 帧 —— 画面基本没变化"
          f"（静止桌面本来就不推帧），判据前提不成立，不当故障。")
    print("       要测真负载请在跑的同时制造屏幕变化（移动鼠标/播放视频）。")
    for v in views:
        v.shutdown()
    sys.exit(0)

# ---- 3) 相对判据：agent 出帧健康时，单路几乎收不到帧 = 真卡住 ----
bad = [tag for tag, fps in per if fps < STUCK_FPS]
print(f"\nagent 本窗口出帧 {agent_frames} 帧（{agent_frames/el:.1f}/s），"
      f"单路卡住阈值 < {STUCK_FPS}fps")
print(f"卡住路数: {len(bad)}/{len(views)}  {bad if bad else ''}")
for v in views:
    v.shutdown()
sys.exit(1 if bad else 0)
