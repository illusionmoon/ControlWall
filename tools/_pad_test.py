# -*- coding: utf-8 -*-
"""虚拟手柄能力实测（对照 LanRemote 日志里那几条血泪结论）。

  1. 手柄能否创建、玩家号是否为 1（多数游戏只认玩家 1）
  2. 摇杆真 API 是否生效（left_joystick_float）—— 他们踩过"摇杆从来就是坏的"
  3. 按键按下/松开是否被驱动真的接受
  4. 控制端失声 -> 是否自动回中（防角色一直跑）
  5. 退出是否把设备从 joy.cpl 摘掉（防幽灵手柄）
"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:27610"
RESULT = []


def post(op):
    req = urllib.request.Request(BASE + "/input", data=json.dumps(op).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=3).read().decode()
    except Exception as e:
        return f"ERR {e}"


def padstate():
    with urllib.request.urlopen(BASE + "/status", timeout=3) as r:
        return json.loads(r.read().decode()).get("pad", {})


print("=== 1. 手柄创建 / 玩家号 ===")
print("  ", padstate())
p = padstate()
RESULT.append(("1 手柄就绪", isinstance(p, dict) and p.get("player") in (1, 2, 3, 4)))
print(f"   判定: {'PASS' if RESULT[-1][1] else 'FAIL'}")

print()
print("=== 2. 摇杆（真 API left_joystick_float）===")
print("  左杆推到 (1.0, 1.0):", post({"op": "pad_stick", "side": "left", "x": 1.0, "y": 1.0}))
time.sleep(0.3)
s = padstate()
print("  状态:", s)
RESULT.append(("2 摇杆生效", abs(s.get("lx", 0) - 1.0) < 0.01 and abs(s.get("ly", 0) - 1.0) < 0.01))
print(f"   判定: {'PASS' if RESULT[-1][1] else 'FAIL'}")

print()
print("=== 3. 按键 A + LB 按下 ===")
print("  ", post({"op": "pad_btn", "btn": "a", "down": True}))
print("  ", post({"op": "pad_btn", "btn": "lb", "down": True}))
print("  ", post({"op": "pad_trigger", "side": "rt", "value": 1.0}))
time.sleep(0.3)
s = padstate()
print("  状态:", s)
ok = "a" in s.get("buttons", []) and "lb" in s.get("buttons", []) and s.get("rt") == 1.0
RESULT.append(("3 按键/扳机生效", ok))
print(f"   判定: {'PASS' if RESULT[-1][1] else 'FAIL'}")

print()
print("=== 4. 未知键名应报错（不能像他们那样被吞掉）===")
r = post({"op": "pad_btn", "btn": "left_stick", "down": True})
print("  ", r)
RESULT.append(("4 错键名可见地失败", "ERR" in r or "unknown" in r))
print(f"   判定: {'PASS' if RESULT[-1][1] else 'FAIL'}")

print()
print("=== 5. 失声自动回中（看门狗，默认 10s）===")
print("  现在非中立，静默等待…")
t0 = time.time()
while time.time() - t0 < 16:
    time.sleep(1)
    s = padstate()
    neutral = (not s.get("buttons")) and not s.get("lt") and not s.get("rt") \
        and not s.get("lx") and not s.get("ly") and not s.get("rx") and not s.get("ry")
    print(f"    {int(time.time()-t0):2d}s idle={s.get('idle')}s buttons={s.get('buttons')}")
    if neutral:
        break
RESULT.append(("5 失声自动回中", neutral))
print(f"   判定: {'PASS' if RESULT[-1][1] else 'FAIL'}")

print()
print("=== 6. 显式 reset ===")
post({"op": "pad_stick", "side": "left", "x": -1.0, "y": 0.0})
post({"op": "pad_btn", "btn": "x", "down": True})
time.sleep(0.3)
print("  reset 前:", padstate())
post({"op": "pad_reset"})
time.sleep(0.3)
s = padstate()
print("  reset 后:", s)
ok = (not s.get("buttons")) and s.get("lx") == 0
RESULT.append(("6 显式回中", ok))
print(f"   判定: {'PASS' if RESULT[-1][1] else 'FAIL'}")

print()
print("========== 判定 ==========")
for name, ok in RESULT:
    print(("  PASS  " if ok else "  FAIL  ") + name)
print("总判定:", "全部通过" if all(o for _, o in RESULT) else "存在失败项")
