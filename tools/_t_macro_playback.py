# -*- coding: utf-8 -*-
"""宏回放键名解析 + 真·回放注入 —— 2026-10-29 自测抓出的致命缺口补锁。

背景 BUG：录制端 pynput 按物理键送来带左右后缀的名字（ctrl_l/ctrl_r/
  shift_l/shift_r/alt_l/alt_r/alt_gr/cmd_r…）以及拼写与别名不同的名字
  （caps_lock/page_up/page_down/print_screen/media_*），但回放端 _resolve_key
  只认 _KEYMAP（只有无后缀 ctrl/shift/alt + 别名）。这些名字回放时
  ValueError 被 _macro_inject 吞掉 —— **宏里的修饰键/特殊键静默丢失**
  （游戏连招 Ctrl/Shift 组合全废）。本判据锁死：
    P1  pynput 所有 Key 名字都能被 _resolve_key 解析（穷举，绝不留缺口）
    P2  真·回放：含 ctrl_l/shift_l/alt_r/f8/enter 的宏，inject 必须真的
        收到这些键（修前会被丢弃）；每步都过 _resolve_key 不抛
    P3  _VK_TO_NAME 反向表：KeyCode 无 char 时 vk->名（如 F10 vk=0x79 必须
        解析成 'f10'，绝不 chr(vk) 误成 'y'）
    P4  录制 on_key：构造 vk-only 的 KeyCode，验证不会再产出垃圾字符
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ["no_proxy"] = "*"
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS, FAIL = [], []


def check(name, ok, extra=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {extra}", flush=True)


print("== 宏回放键名解析 / 真·回放判据 ==")

import agent.macro as M
import agent.agent as A

# --------------------------------------------------- P1 全量键名解析
names = [m.name for m in A.KbKey.__members__.values()]
# 补 f1..f12（已是成员，但确保即使枚举变动也不漏）
names += [f"f{i}" for i in range(1, 25)]
seen, uniq = set(), []
for n in names:
    if n not in seen:
        seen.add(n)
        uniq.append(n)

unresolved = []
for n in uniq:
    try:
        A._resolve_key(n)
    except Exception as e:
        unresolved.append(f"{n}:{e}")
check("P1 pynput 所有 Key 名字均可被 _resolve_key 解析", not unresolved,
      f"不可解析={unresolved[:6]}")
# 关键左右变体 + 命名差异专项
critical = ["ctrl_l", "ctrl_r", "shift_l", "shift_r", "alt_l", "alt_r",
            "alt_gr", "cmd_l", "cmd_r", "caps_lock", "page_up", "page_down",
            "print_screen", "media_play_pause", "media_volume_mute",
            "num_lock", "pause", "scroll_lock", "f13", "f24"]
miss = []
for n in critical:
    try:
        A._resolve_key(n)
    except Exception:
        miss.append(n)
check("P1 关键修饰键/特殊键左右变体全部可解析", not miss, f"缺失={miss}")

# --------------------------------------------------- P2 真·回放注入（含修饰键）
# 模拟录制产出：名字就是 pynput 物理键名（ctrl_l 而非 ctrl）
rec_events = [
    {"t": 0.0,   "op": {"op": "key", "key": "ctrl_l", "down": True}},
    {"t": 10.0,  "op": {"op": "key", "key": "a", "down": True}},   # Ctrl+A
    {"t": 60.0,  "op": {"op": "key", "key": "a", "down": False}},
    {"t": 70.0,  "op": {"op": "key", "key": "ctrl_l", "down": False}},
    {"t": 200.0, "op": {"op": "key", "key": "shift_l", "down": True}},
    {"t": 250.0, "op": {"op": "key", "key": "shift_l", "down": False}},
    {"t": 400.0, "op": {"op": "key", "key": "f8", "down": True}},
    {"t": 450.0, "op": {"op": "key", "key": "f8", "down": False}},
    {"t": 600.0, "op": {"op": "key", "key": "enter", "down": True}},
    {"t": 650.0, "op": {"op": "key", "key": "enter", "down": False}},
    {"t": 800.0, "op": {"op": "key", "key": "alt_r", "down": True}},
    {"t": 850.0, "op": {"op": "key", "key": "alt_r", "down": False}},
]
collected = []


def inject(op):
    if op.get("op") == "key":
        # 真实回放会做的事：把名字解析成键。修前 ctrl_l 等会 ValueError 被吞。
        A._resolve_key(op["key"])
        collected.append((op["key"], bool(op.get("down", True))))
    elif op.get("op") == "release_all":
        collected.append(("release_all", None))


eng = M.MacroEngine(inject=inject, screen_size_fn=lambda: (1920, 1080))
eng.save("_t_pb", rec_events, "local")
rc = eng.play("_t_pb")
ok_start = rc.startswith("开始播放")
# 等回放线程跑完
deadline = time.time() + 12
while eng.playing is not None and time.time() < deadline:
    time.sleep(0.02)
keys = [(k, d) for k, d in collected if k not in ("release_all",)]
expected = [("ctrl_l", True), ("a", True), ("a", False), ("ctrl_l", False),
            ("shift_l", True), ("shift_l", False), ("f8", True), ("f8", False),
            ("enter", True), ("enter", False), ("alt_r", True), ("alt_r", False)]
present = all(e in keys for e in expected)
# 每对 down/up 都成对出现（修饰键没被吞）
downs = [k for k, d in keys if d]
ups = [k for k, d in keys if not d]
paired = all(k in ups for k in downs)
check("P2 回放正常启动", ok_start, rc[:30])
check("P2 回放线程已结束", eng.playing is None, f"playing={eng.playing}")
check("P2 含修饰键的宏全部键都注入（ctrl_l/shift_l/alt_r/f8/enter 一个没丢）",
      present, f"收到={[k for k,_ in keys]}")
check("P2 每个按下都有对应松开（无卡键）", paired,
      f"down={downs} up={ups}")
eng.delete("_t_pb")

# --------------------------------------------------- P3 反向 vk->名（录制兜底）
f10_vk = getattr(getattr(A.KbKey.f10, "value", None), "vk", None)
check("P3 _keycode_name 把 F10 的 vk 解析成 'f10'（不误成 'y'）",
      f10_vk is not None and M._keycode_name(f10_vk) == "f10", f"f10_vk={f10_vk}")
# 几个特殊键的 vk 都能反查回**可解析**的名字（反向表优先取首个成员，
#   可能命中泛型 shift/ctrl，但都能被 _resolve_key 解析，功能正确）
samples = [("f10", f10_vk)]
for nm in ("enter", "shift_l", "ctrl_l", "f8"):
    vk = getattr(getattr(A.KbKey, nm, None), "value", None)
    if vk is not None and getattr(vk, "vk", None) is not None:
        samples.append((nm, getattr(vk, "vk")))


def _reversible(nm, vk):
    if vk is None:
        return True
    got = M._keycode_name(vk)
    if not got:
        return False
    try:
        A._resolve_key(got)
        return True
    except Exception:
        return False


bad_vk = [(nm, vk, M._keycode_name(vk)) for nm, vk in samples
          if vk is not None and not _reversible(nm, vk)]
check("P3 各键 vk->名 反向查出的名字均可解析（绝不垃圾）", not bad_vk,
      f"异常={bad_vk}")
# 未知 vk 必须返回 ''（绝不产垃圾字符）
check("P3 未知 vk 返回 ''（不录垃圾）", M._keycode_name(0xDEAD) == "", "")

# --------------------------------------------------- P4 录制 on_key 不再产垃圾
# 用 ast 锁住 on_key 不再包含 chr(...) 字面量（防回归），并实证：构造一个
# vk-only 的 KeyCode，_keycode_name 给出的是合法键名而非单字符。
try:
    import ast
    src = ast.parse(open(os.path.join(ROOT, "agent", "macro.py"),
                        encoding="utf-8").read())
    bad = False
    for node in ast.walk(src):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id == "chr":
                bad = True
    check("P4 macro.on_key 不再使用危险的 chr(key.vk) 兜底", not bad,
          "" if not bad else "源码仍含 chr(...) 调用")
    # 实证：vk-only KeyCode 经 _keycode_name 得到合法名
    fake_vk = f10_vk if f10_vk else 0x79
    name = M._keycode_name(fake_vk)
    check("P4 vk-only 键经反向查得到合法键名（非 'y' 之类垃圾）",
          name == "f10" and len(name) > 1, f"name={name!r}")
except Exception as e:
    check("P4 录制反向查可用", False, str(e))

# --------------------------------------------------- P5 鼠标拟人化插值时序
# 修前两个 BUG：① 目标落点追加在窗口起点(prev_t)而非末尾 → sorted 后
#    "先瞬移到位、再沿路径倒退扫回起点"；② continue 跳过 prev=t 导致后续
#    事件用陈旧 prev 算 gap → 长宏时间漂移累积。
import random as _rnd
_rnd.seed(12345)
evs5 = [
    {"t": 0.0,   "op": {"op": "move", "x": 0.10, "y": 0.10}},
    {"t": 200.0, "op": {"op": "move", "x": 0.60, "y": 0.55}},  # 大距离
    {"t": 400.0, "op": {"op": "move", "x": 0.20, "y": 0.20}},  # 大距离
    {"t": 600.0, "op": {"op": "move", "x": 0.80, "y": 0.80}},  # 大距离
]
plan5 = eng._expand(evs5, 0.2, True, 1.0)
mv5 = [(e["t"], e["op"].get("x"), e["op"].get("y")) for e in plan5
       if e["op"]["op"] == "move"]
# 找 (0.6,0.55) 精确落点（去掉抖动后的目标）的下标
tgt = next((i for i, (t, x, y) in enumerate(mv5)
            if abs(x - 0.6) < 1e-6 and abs(y - 0.55) < 1e-6), None)
# 目标紧邻的下一步必须靠近目标(0.6)而非起点(0.1)：修前目标落在窗口起点、
#   其后插值步从起点(0.1)走向目标(0.6) → 下一步在起点附近；修后目标在窗口
#   末尾、下一步是下一移动（从 0.6 走向 0.2）→ 靠近目标。
after_step = mv5[tgt + 1] if (tgt is not None and tgt + 1 < len(mv5)) else None
near_origin = (after_step is not None
               and abs(after_step[1] - 0.1) < 0.3
               and abs(after_step[2] - 0.1) < 0.3)
check("P5 大移动目标落在其插值窗口末尾（紧邻步靠近目标而非起点→倒退扫回）",
      tgt is not None and not near_origin, f"tgt={tgt} next={after_step}")
# 时间漂移：第三/第四个录制移动的目标时刻应贴近录制时刻（修前 stale prev 会让
#    它们被推到几百毫秒之外）。固定随机种子后上限保守：3rd<560 / 4th<860。
t3 = next((t for t, x, y in mv5 if abs(x - 0.2) < 1e-6 and abs(y - 0.2) < 1e-6),
          None)
t4 = next((t for t, x, y in mv5 if abs(x - 0.8) < 1e-6 and abs(y - 0.8) < 1e-6),
          None)
check("P5 第三移动目标时刻无时间漂移（修前 stale prev）",
      t3 is not None and t3 < 560, f"t3={t3}")
check("P5 第四移动目标时刻无时间漂移",
      t4 is not None and t4 < 860, f"t4={t4}")
# 时间戳整体单调（兜底）
ts5 = [t for t, _, _ in mv5]
check("P5 移动时间戳整体单调非减",
      all(ts5[i] <= ts5[i + 1] for i in range(len(ts5) - 1)), "")

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
if FAIL:
    for f in FAIL:
        print("  FAIL:", f)
    sys.exit(1)
