# -*- coding: utf-8 -*-
"""本机宏引擎端到端测试（真实 HTTP + 真实键鼠）。

断言：
  1) 录制（remote 源）能存下事件与时序
  2) 列表可见
  3) 播放真的动了鼠标/按了键
  4) 时序精度：实际间隔 vs 录制间隔，偏差应在 ms 级
  5) 拟人化抖动：两次播放耗时不同（不是严格等间隔）
  6) stop 能中断无限循环；播完自动 release_all（不卡键）
"""
import json
import os
import statistics
import sys
import time
import urllib.request

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 27610
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ["no_proxy"] = "*"
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

PASS, FAIL = [], []


def check(name, ok, extra=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {extra}")


def post(path, obj):
    req = urllib.request.Request(f"http://{HOST}:{PORT}{path}",
                                 data=json.dumps(obj).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=5).read().decode())


def get(path):
    return json.loads(urllib.request.urlopen(
        f"http://{HOST}:{PORT}{path}", timeout=5).read().decode())


def cursor():
    import ctypes

    class P(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = P()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


print("== 本机宏端到端测试 ==")
NAME = "_macro_selftest"

# ---------------------------------------------------------------- 1 录制
print(post("/macro", {"action": "record_start", "source": "remote"})["msg"])
t0 = time.perf_counter()
post("/input", {"op": "move", "x": 0.20, "y": 0.20})
time.sleep(0.20)
post("/input", {"op": "move", "x": 0.80, "y": 0.80})
time.sleep(0.20)
post("/input", {"op": "key", "key": "a", "down": True})
time.sleep(0.10)
post("/input", {"op": "key", "key": "a", "down": False})
rec_ms = (time.perf_counter() - t0) * 1000
msg = post("/macro", {"action": "record_stop", "name": NAME})["msg"]
print(msg)
check("1 录制并保存", NAME in msg, msg)

lst = get("/macro")
m = next((x for x in lst["macros"] if x["name"] == NAME), None)
check("2 列表可见", m is not None, str(m))
if not m:
    sys.exit(1)
check("2b 时序记录正确",
      abs(m["ms"] - rec_ms) < 60, f'录制 {rec_ms:.0f}ms / 存下 {m["ms"]}ms')

# ---------------------------------------------------------------- 3 播放真的动了
post("/input", {"op": "move", "x": 0.05, "y": 0.05})
time.sleep(0.15)
start = cursor()
t0 = time.perf_counter()
r = post("/macro", {"action": "play", "name": NAME, "jitter": 0.0,
                    "humanize": False})
print(" ", r["msg"])
time.sleep(0.55)
mid = cursor()
dur1 = (time.perf_counter() - t0) * 1000
check("3 播放真的移动了鼠标",
      abs(mid[0] - start[0]) > 200, f"{start} -> {mid}")
time.sleep(0.6)
st = get("/status")
check("3b 播完不卡键", st["keys"] == 0 and st["buttons"] == 0, str(st)[:80])

# ---------------------------------------------------------------- 4 时序精度
# 4a 进程内精确量：不走网络，直接量回放线程每一步的真实落点
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
import macro as _macro  # noqa: E402

plan_ms = [0, 200, 400, 700, 900]
hits = []
_t0 = time.perf_counter()
eng = _macro.MacroEngine(
    inject=lambda op: hits.append((time.perf_counter() - _t0) * 1000),
    screen_size_fn=lambda: (1920, 1080))
eng.save("_timing_probe", [{"t": t, "op": {"op": "move", "x": 0.1, "y": 0.1}}
                           for t in plan_ms])
eng.play("_timing_probe", jitter=0.0, humanize=False)
while eng.playing and time.perf_counter() - _t0 < 10:
    time.sleep(0.02)
real = [h - hits[0] for h in hits[:-1]]        # 最后一条是收尾 release_all
errs = [abs(a - b) for a, b in zip(real, plan_ms)] if len(real) == len(plan_ms) else [999]
check("4a 回放时序误差 < 2ms", max(errs) < 2,
      f"计划 {plan_ms} / 实际 {[round(r,1) for r in real]}")

# 4b HTTP 播放：总时长应接近宏时长
t0 = time.perf_counter()
post("/macro", {"action": "play", "name": NAME, "jitter": 0.0, "humanize": False})
while get("/macro")["playing"] and time.perf_counter() - t0 < 5:
    time.sleep(0.02)
d = (time.perf_counter() - t0) * 1000
check("4b 播放总时长吻合", abs(d - m["ms"]) < 80, f"{d:.0f}ms vs {m['ms']}ms")

# ---------------------------------------------------------------- 5 拟人化抖动
# 录一段 5 步等间隔宏，量每一次播放的耗时离散（验证抖动真的生效）
post("/macro", {"action": "record_start", "source": "remote"})
for i in range(5):
    post("/input", {"op": "move", "x": 0.1 + i * 0.05, "y": 0.5})
    time.sleep(0.10)
post("/macro", {"action": "record_stop", "name": NAME + "_t"})

durs = []
for _ in range(3):
    t0 = time.perf_counter()
    post("/macro", {"action": "play", "name": NAME + "_t",
                    "jitter": 0.35, "humanize": True})
    while get("/macro")["playing"]:
        time.sleep(0.02)
    durs.append((time.perf_counter() - t0) * 1000)
    time.sleep(0.2)
spread = max(durs) - min(durs)
check("5 抖动生效（多次播放耗时不同）", spread > 5,
      f"耗时 {[round(d) for d in durs]}ms，离散 {spread:.0f}ms")

# ---------------------------------------------------------------- 6 stop
post("/macro", {"action": "play", "name": NAME, "loop": 0, "jitter": 0.0,
                "humanize": False})
time.sleep(0.5)
playing = get("/macro")["playing"]
post("/macro", {"action": "stop"})
time.sleep(0.3)
check("6 无限循环可中断",
      playing == NAME and get("/macro")["playing"] is None,
      f"中断前 playing={playing}")
st = get("/status")
check("6b 中断后无卡键", st["keys"] == 0 and st["buttons"] == 0)

# ---------------------------------------------------------------- 清理
post("/macro", {"action": "delete", "name": NAME})
post("/macro", {"action": "delete", "name": NAME + "_t"})
print(f"\n== PASS {len(PASS)} / FAIL {len(FAIL)} ==")
for f in FAIL:
    print("  失败项：", f)
sys.exit(1 if FAIL else 0)
