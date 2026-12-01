# -*- coding: utf-8 -*-
"""按键劫持防护实测（用 /status 做客观判定，不靠日志）。

  A. 控制端按下后彻底失声（崩溃/断网/关页面）      -> 6s 内自动松开
  B. 控制端按下后一直有活动（丢了 up 却还在发事件） -> 20s 上限强制松开
  C. 显式 release_all                             -> 立即清空
样本用 shift（按下不产生字符，不干扰用户操作）。
"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:27610"
RESULT = []


def post(op):
    req = urllib.request.Request(BASE + "/input", data=json.dumps(op).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=3).read().decode()


def status():
    with urllib.request.urlopen(BASE + "/status", timeout=3) as r:
        return json.loads(r.read().decode())


def wait_until_released(limit, tick=1.0):
    """轮询直到没有按住的键钮，返回耗时；超时返回 None。"""
    t0 = time.time()
    while time.time() - t0 < limit:
        time.sleep(tick)
        s = status()
        if s["keys"] == 0 and s["buttons"] == 0:
            return round(time.time() - t0, 1)
    return None


print("=== A. 按下后彻底失声（期望 ≲7s 自动松开）===")
post({"op": "key", "key": "shift", "down": True})
print("  按下后状态:", status())
dt = wait_until_released(12)
print(f"  松开耗时: {'超时未松开!' if dt is None else str(dt) + 's'}")
RESULT.append(("A 失声自动松开", dt is not None and dt <= 8))

print()
print("=== B. 按下后持续发无害事件续命（期望 ~20s 被按住上限强制松开）===")
post({"op": "key", "key": "shift", "down": True})
t0 = time.time()
dt = None
while time.time() - t0 < 30:
    time.sleep(1)
    post({"op": "scroll", "dy": 0})            # 无害活动，模拟“还在发 move 续命”
    s = status()
    print(f"  按住 {int(time.time()-t0):2d}s -> keys={s['keys']} held={s['held']}s silence={s['silence']}s")
    if s["keys"] == 0 and s["buttons"] == 0:
        dt = round(time.time() - t0, 1)
        break
print(f"  松开耗时: {'超时未松开!' if dt is None else str(dt) + 's'}")
RESULT.append(("B 长按上限强制松开", dt is not None and dt <= 26))

print()
print("=== C. 显式 release_all ===")
post({"op": "key", "key": "shift", "down": True})
post({"op": "down", "button": "left", "x": 0.5, "y": 0.5})
print("  按下 1 键 + 1 鼠标键后:", status())
post({"op": "release_all"})
time.sleep(0.3)
print("  release_all 后:", status())
RESULT.append(("C 显式全松", status()["keys"] == 0 and status()["buttons"] == 0))

print()
print("========== 判定 ==========")
for name, ok in RESULT:
    print(("  PASS  " if ok else "  FAIL  ") + name)
print("总判定:", "全部通过" if all(o for _, o in RESULT) else "存在失败项")
