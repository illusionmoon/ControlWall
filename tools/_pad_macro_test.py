# -*- coding: utf-8 -*-
"""手柄宏端到端验证：录制虚拟手柄动作 -> 本机回放 -> 验证手柄状态变化。

验证重点（只做手柄相关）：
  * record(source=remote) 能否抓到 pad_btn / pad_stick / pad_trigger
  * play 时这些 pad 事件能否真的驱动 ViGEmBus 虚拟手柄（玩家 1 状态随之变化）
  * 回放结束是否自动归中（不卡键/不卡摇杆）
"""
import json
import os
import time
import urllib.request
from urllib.request import Request

os.environ["no_proxy"] = "*"
urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))


def post(path, o=None):
    data = json.dumps(o).encode() if o is not None else None
    req = Request(f"http://127.0.0.1:27610{path}", data=data,
                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=5).read().decode())


def get(path):
    return json.loads(urllib.request.urlopen(f"http://127.0.0.1:27610{path}",
                                            timeout=5).read().decode())


def pad_state():
    return get("/status")["pad"]


def check(name, ok, extra=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{('  ' + extra) if extra else ''}")
    return ok


NAME = "_pad_selftest"
ok = True

# 归中起点
post("/input", {"op": "pad_reset"})
time.sleep(0.3)
s0 = pad_state()
ok &= check("起点已归中", s0["buttons"] == [] and s0["lx"] == 0 and s0["rt"] == 0,
            f"buttons={s0['buttons']} lx={s0['lx']} rt={s0['rt']}")

# 1) 录制：远程驱动虚拟手柄做一套连招
post("/macro", {"action": "record_start", "source": "remote"})
time.sleep(0.05)
post("/input", {"op": "pad_btn", "btn": "a", "down": True})
time.sleep(0.15)
post("/input", {"op": "pad_btn", "btn": "a", "down": False})
post("/input", {"op": "pad_stick", "side": "left", "x": 1.0, "y": 0.0})   # 左摇杆推满右
time.sleep(0.05)
post("/input", {"op": "pad_trigger", "side": "rt", "value": 1.0})
time.sleep(0.1)
post("/input", {"op": "pad_trigger", "side": "rt", "value": 0.0})
post("/input", {"op": "pad_stick", "side": "left", "x": 0.0, "y": 0.0})
time.sleep(0.05)
r = post("/macro", {"action": "record_stop", "name": NAME})
print("   录制返回:", r)
ok &= check("2 录制并保存手柄宏", NAME in r.get("msg", ""), r.get("msg", ""))

# 列表里应能看到该宏且事件含 pad 动作
mlist = get("/macro")["macros"]
m = next((x for x in mlist if x["name"] == NAME), None)
ok &= check("3 宏出现在列表", m is not None)
if m:
    ok &= check("4 事件数 >=4", m["events"] >= 4, f"{m['events']} 事件")

# 归中后回放
post("/input", {"op": "pad_reset"})
time.sleep(0.3)
p = post("/macro", {"action": "play", "name": NAME, "humanize": False, "jitter": 0.0})
print("   播放返回:", p)
time.sleep(0.05)

# 回放中途：应能观察到 a 被按下过、右摇杆/扳机阶段性触发
# 由于回放在本机 1ms 精度调度，0.5s 内完成；这里抓几个采样点
seen_a, seen_rt, seen_stick = False, False, False
for _ in range(40):
    st = pad_state()
    if "a" in st["buttons"]:
        seen_a = True
    if st["rt"] > 0.5:
        seen_rt = True
    if st["lx"] > 0.5:
        seen_stick = True
    time.sleep(0.02)

# 等回放彻底结束
time.sleep(0.8)
sf = pad_state()
ok &= check("5 回放中按下过 A", seen_a)
ok &= check("6 回放中扳机 RT 触发过", seen_rt)
ok &= check("7 回放中左摇杆推过满", 'seen_stick' in dir() and seen_stick)
ok &= check("8 播完自动归中（不卡）",
            sf["buttons"] == [] and sf["lx"] == 0 and sf["rt"] == 0 and sf["ly"] == 0,
            f"buttons={sf['buttons']} lx={sf['lx']} rt={sf['rt']}")

print(f"\n== {'PASS' if ok else 'FAIL'} {'全部通过' if ok else '有失败项'} ==")
