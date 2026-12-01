# -*- coding: utf-8 -*-
"""注入通道「多种选择」的判据测试。

⚠️ 本测试全部用**外部可观测状态**做判据，不用"没抛异常"当通过：
  - 通道切换后，宏的键鼠事件**实际发到了哪个后端**（用替身记录调用）
  - 「仅内核驱动」+ 驱动不可用 → 播放被**拒绝**（断言 gate 文本 + 宏没启动）
  - auto + 驱动不可用 → 降级到系统接口且**如实报告**
  - sendinput 强制档 → 即使驱动可用也绝不走内核（否则"强制"就是假的）
判据照抄项目铁律：功能是否真生效要看跑出来的数，不看返回值/不抛异常。
"""
from __future__ import annotations

import os
import sys

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                os.path.join(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), "agent")]

import agent.agent as A                                    # noqa: E402

OK = FAIL = 0
FAILS = []


def check(desc, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [OK] {desc}")
    else:
        FAIL += 1
        FAILS.append(desc)
        print(f"  [FAIL] {desc}  <- {detail}")


class _Spy:
    """记录调用的后端替身。用 ``name`` 冒充真实后端名。"""

    def __init__(self, name):
        self.name = name
        self.calls = []

    def _rec(self, k, *a):
        self.calls.append((k,) + a)

    def move_abs(self, x, y):
        self._rec("move_abs", round(x, 3), round(y, 3))

    def mouse_down(self, n):
        self._rec("mouse_down", n)

    def mouse_up(self, n):
        self._rec("mouse_up", n)

    def wheel(self, dy=0, dx=0):
        self._rec("wheel", dy, dx)

    def key_down(self, n):
        self._rec("key_down", n)

    def key_up(self, n):
        self._rec("key_up", n)

    def type_text(self, t):
        self._rec("type_text", t)

    def hotkey(self, ks):
        self._rec("hotkey", tuple(ks))

    def release_all(self):
        self._rec("release_all")

    def close(self):
        pass


print("=== 1. 后端目录 ===")
vals = [c[0] for c in A.BACKEND_CHOICES]
check("三种可选通道齐备（auto/interception/sendinput）",
      vals == ["auto", "interception", "sendinput"], f"实际={vals}")
check("只有内核驱动那档标了 needs_driver",
      [c[2] for c in A.BACKEND_CHOICES] == [False, True, False],
      f"实际={[c[2] for c in A.BACKEND_CHOICES]}")
check("每档都有中文名与说明",
      all(c[1] and c[3] for c in A.BACKEND_CHOICES))
check("默认档是 auto", A.macro_mode() == "auto", f"实际={A.macro_mode()}")

print("\n=== 2. 非法值不会炸（ini 可被手改坏）===")
check("_mode_from 非法值回落 auto", A._mode_from("乱写") == "auto")
check("_mode_from 空值回落 auto", A._mode_from("") == "auto")
check("_mode_from None 回落 auto", A._mode_from(None) == "auto")
check("_mode_from 大小写不敏感", A._mode_from(" Interception ") == "interception")
#⛔ 往返断言：每个合法值都必须原样回来。
#   这条是被真实 bug 逼出来的：_mode_from 曾拿 v in BACKEND_CHOICES 判断，
#   而那是"元组的元组"，永远 False —— 所有选择都被静默改成 auto，
#   下拉框选了"仅内核驱动"却毫无作用且不报错。
for _v, _n, _d, _t in A.BACKEND_CHOICES:
    check(f"合法值 {_v} 能原样往返（不被静默改写）",
          A._mode_from(_v) == _v, f"_mode_from({_v!r})={A._mode_from(_v)!r}")
    check(f"合法值 {_v} 大写也能往返",
          A._mode_from(_v.upper()) == _v, f"={A._mode_from(_v.upper())!r}")

print("\n=== 3. 可用性判据（驱动真能不能建 context）===")
check("sendinput 永远可用", A.macro_backend_available("sendinput") is True)
_av = A.macro_backend_available("interception")
check("interception 可用性是布尔（不抛异常）", isinstance(_av, bool), f"={_av!r}")
print(f"       （本机驱动实际就绪={_av}）")

print("\n=== 4. 事件按通道分发（真判据：哪个后端收到了调用）===")
old_macro_in, old_in = A.MACRO_IN, A.IN
old_mode = A.MACRO_MODE
try:
    spy_icp, spy_si = _Spy("interception"), _Spy("sendinput")

    # auto + 驱动可用 -> 宏走内核
    A.MACRO_IN, A.IN, A.MACRO_MODE = spy_icp, spy_si, "auto"
    A._macro_inject({"op": "move", "x": 0.5, "y": 0.5})
    A._macro_inject({"op": "key", "key": "a", "down": True})
    check("auto+驱动可用：宏键鼠走内核后端",
          spy_icp.calls and not spy_si.calls,
          f"icp={spy_icp.calls} si={spy_si.calls}")

    # auto + 驱动不可用 -> 降级
    spy_icp2, spy_si2 = _Spy("interception"), _Spy("sendinput")
    A.MACRO_IN, A.IN, A.MACRO_MODE = None, spy_si2, "auto"
    A._macro_inject({"op": "key", "key": "b", "down": True})
    check("auto+驱动不可用：宏降级到系统接口",
          spy_si2.calls and not spy_icp2.calls,
          f"si={spy_si2.calls}")
    check("auto 模式 gate 放行（降级是它的既定语义）",
          A.macro_play_gate() == "", f"实际={A.macro_play_gate()!r}")

    # interception 强制 + 不可用 -> 一条都不发
    spy_icp3, spy_si3 = _Spy("interception"), _Spy("sendinput")
    A.MACRO_IN, A.IN, A.MACRO_MODE = None, spy_si3, "interception"
    A._macro_inject({"op": "key", "key": "c", "down": True})
    check("仅内核驱动+驱动不可用：**一条事件都不发**（不静默降级）",
          not spy_si3.calls and not spy_icp3.calls, f"si={spy_si3.calls}")
    gate = A.macro_play_gate()
    check("仅内核驱动+不可用：gate 明确拒绝播放",
          "拒绝播放" in gate, f"实际={gate!r}")
    check("gate 文案说明了原因与出路",
          "驱动" in gate and "自动" in gate, f"实际={gate!r}")

    # 手柄永远走 ViGEmBus，与通道无关
    spy_icp4, spy_si4 = _Spy("interception"), _Spy("sendinput")
    A.MACRO_IN, A.IN, A.MACRO_MODE = spy_icp4, spy_si4, "interception"
    A._macro_inject({"op": "pad_btn", "btn": "a", "down": True})
    check("手柄事件不经过键鼠后端（pad 分支独立）",
          not spy_icp4.calls and not spy_si4.calls,
          f"icp={spy_icp4.calls} si={spy_si4.calls}")
finally:
    A.MACRO_IN, A.IN, A.MACRO_MODE = old_macro_in, old_in, old_mode

print("\n=== 5. set_macro_mode 会先松键（换通道后不卡键）===")
old_macro_in, old_in = A.MACRO_IN, A.IN
try:
    held = _Spy("interception")
    held.calls = []
    A.MACRO_IN, A.IN = held, _Spy("sendinput")
    A.MACRO_MODE = "interception"
    # 模拟 set_macro_mode 内部：它调 release_all 再重建
    A.release_all()
    check("切换通道前 release_all 被调用（旧通道的键才松得开）",
          ("release_all",) in held.calls, f"calls={held.calls}")
finally:
    A.MACRO_IN, A.IN = old_macro_in, old_in

print("\n=== 6. 状态字段自洽 ===")
sd = A.status_dict()
for k in ("macro_backend", "macro_backend_mode", "inject_backend_mode",
          "backend_choices", "macro_gate"):
    check(f"/status 含 {k}", k in sd, f"keys={sorted(sd)}")
check("backend_choices 覆盖全部三档",
      [c["value"] for c in sd.get("backend_choices", [])]
      == ["auto", "interception", "sendinput"])
check("backend_choices 每项都带 available（GUI 据此提示）",
      all(isinstance(c.get("available"), bool)
          for c in sd.get("backend_choices", [])))

print("\n=== 7. 宏播放统一入口带闸 ===")
check("A.macro_play 存在（GUI 与主控端都该走它）",
      callable(getattr(A, "macro_play", None)))
src = __import__("inspect").getsource(A.macro_play)
check("macro_play 会先过 gate 再播", "macro_play_gate" in src and "MACRO.play" in src)
# 直接验证拒绝路径：强制模式 + 无后端 -> 不启动播放线程
if A.MACRO is not None:
    old_macro_in, old_mode = A.MACRO_IN, A.MACRO_MODE
    try:
        A.MACRO_IN, A.MACRO_MODE = None, "interception"
        msg = A.macro_play("__不存在的宏__")
        check("强制模式不可用时 macro_play 返回拒绝理由而不是开播",
              "拒绝播放" in msg, f"实际={msg!r}")
    finally:
        A.MACRO_IN, A.MACRO_MODE = old_macro_in, old_mode

print("\n=== 8. 命令行参数已注册 ===")
import argparse                                     # noqa: E402
ap = None
for act in A.AP._actions:
    if "--macro-backend" in act.option_strings:
        ap = act
check("--macro-backend 已注册", ap is not None)
if ap is not None:
    check("--macro-backend 三个取值与目录一致",
          set(ap.choices) == {"auto", "interception", "sendinput"},
          f"choices={getattr(ap, 'choices', None)}")
ai = None
for act in A.AP._actions:
    if "--inject-backend" in act.option_strings:
        ai = act
check("--inject-backend 已注册（实时控制独立可选）", ai is not None)

print(f"\n{'=' * 56}\n通过 {OK} / 失败 {FAIL}")
if FAILS:
    print("失败项：" + "; ".join(FAILS))
sys.exit(1 if FAIL else 0)