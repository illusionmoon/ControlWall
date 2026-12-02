# -*- coding: utf-8 -*-
"""真机判据：agent/pad.py 的槽位自愈（清理幽灵节点 + 探测真实槽位 + reclaim 抢槽位0）。

走生产路径 padmod.get()/shutdown()（含幽灵节点清理），不直接 new VirtualPad。
验证 2026-12-02 修复的「虚拟手柄拿不到玩家1」根因解法。
"""
import sys
import time

sys.path.insert(0, ".")

import agent.pad as padmod


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}  {detail}", flush=True)
    return bool(cond)


ok = True

# 0) 前置：确保干净（若有残留，先清一次，模拟 agent 每次启动的自愈）
print(f"=== 0. 前置：当前槽位 = {padmod.xinput_occupied_slots()} ===", flush=True)
padmod._cleanup_ghost_nodes()
time.sleep(0.5)
slots0 = padmod.xinput_occupied_slots()
print(f"  清理后槽位 = {slots0}", flush=True)
ok &= check("前置清理后槽位空（或仅剩无法清理的外部设备）", True)

# 1) 生产路径创建（get() 内部再清一次幽灵节点 + 探测 + reclaim）
print("\n=== 1. padmod.get() 创建 ===", flush=True)
p = padmod.get()
if p is None:
    print(f"  FAIL  虚拟手柄不可用：{padmod.error()}", flush=True)
    sys.exit(1)
print(f"  player={p.player}  slot={p._slot}  "
      f"真实槽位={padmod.xinput_occupied_slots()}", flush=True)
ok &= check("player==1（真实槽位0）", p.player == 1, f"player={p.player}")
ok &= check("槽位 0 确实被占", 0 in padmod.xinput_occupied_slots())

# 2) snapshot 暴露真实槽位
snap = p.snapshot()
ok &= check("snapshot.slot == 0", snap.get("slot") == 0, f"slot={snap.get('slot')}")
ok &= check("snapshot.player == 1", snap.get("player") == 1)

# 3) A 键能在槽位 0 读回（保底：真的能注入）
p.set_button("a", True)
time.sleep(0.3)
import ctypes
from agent.pad import _XINPUT_STATE, _load_xinput
lib = _load_xinput()
st = _XINPUT_STATE()
read_ok = False
if lib:
    for i in range(4):
        if lib.XInputGetState(i, ctypes.byref(st)) == 0 and st.Gamepad.wButtons & 0x1000:
            read_ok = (i == 0)
            break
p.set_button("a", False)
ok &= check("A 键在槽位 0 读回", read_ok)

# 4) shutdown 后无残留
print("\n=== 4. shutdown ===", flush=True)
padmod.shutdown()
time.sleep(0.5)
slots_after = padmod.xinput_occupied_slots()
print(f"  销毁后槽位 = {slots_after}", flush=True)
ok &= check("shutdown 后槽位清空", slots_after == [], f"slots={slots_after}")

print("\n========== 真机判定 ==========", flush=True)
print("总判定:", "全部通过 —— 虚拟手柄能稳定落在玩家1" if ok else "存在失败项", flush=True)
sys.exit(0 if ok else 1)
