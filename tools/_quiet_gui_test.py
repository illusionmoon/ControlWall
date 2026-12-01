# -*- coding: utf-8 -*-
"""静默版被控端 GUI 的行为测试。

核心断言分两类：
  A. **观测面干净** —— 面板/窗口标题上不能出现任何"远控"相关字样。
     这条最容易在后续改动里悄悄破掉（比如有人"顺手加个状态栏"），
     所以用关键词扫描整个窗口文案来守。
  B. **可控性不减** —— agent 服务照常在进程内起来，宏照常能录/播，
     宏注入确实按 Interception 分发（驱动缺失时优雅回落）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication, QGroupBox, QLabel, QPushButton  # noqa: E402

import agent.agent as A                                                     # noqa: E402
from gui.agent_quiet import QuietWindow                                     # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  {extra}" if extra else ""))


def texts_of(w) -> list:
    """收集窗口内所有可见文案（控件文本 + 状态栏 + 标题）。"""
    out = [w.windowTitle()]
    for lb in w.findChildren(QLabel):
        if lb.text():
            out.append(lb.text())
    for gb in w.findChildren(QGroupBox):
        if gb.title():
            out.append(gb.title())
        for lb in gb.findChildren(QLabel):
            if lb.text():
                out.append(lb.text())
    for b in w.findChildren(QPushButton):
        if b.text():
            out.append(b.text())
    st = w.statusBar()
    if st is not None and st.currentMessage():
        out.append(st.currentMessage())
    return out


app = QApplication.instance() or QApplication([])

print("=== 1. 窗口能构建 ===")
win = QuietWindow()
check("QuietWindow 构建成功", win is not None)
check("窗口标题不含远控字样",
      not any(k in win.windowTitle() for k in ("被控", "远控", "远程", "服务", "ControlWall")),
      f"标题={win.windowTitle()}")

print("\n=== 2. 观测面干净（面板文案不得出现远控相关字样）===")
BAD = ("被控", "远控", "远程", "主控", "屏幕墙", "扫码", "扫描局域网",
       "防火墙", "端口", "IP", "采集后端", "注入层级", "虚拟手柄",
       "ControlWall", "被接管", "连接", "在线", "已连接")
all_text = texts_of(win)
# 宏后端那行允许出现 SendInput/Interception/驱动 等技术词，但不许出现远控词
hits = []
for t in all_text:
    for k in BAD:
        if k in t:
            hits.append(f"{k!r} in {t!r}")
check(f"全部 {len(all_text)} 条可见文案均无远控字样", not hits, "; ".join(hits[:5]))

print("\n=== 3. 宏后端文案必须明确（这是唯一允许的技术信息）===")
be = [t for t in all_text if "宏注入通道" in t]
check("显示宏注入通道", bool(be), (be[0] if be else "未找到"))
if be:
    check("宏通道文案不含远控字样",
          not any(k in be[0] for k in ("远控", "远程", "主控", "被控")))

print("\n=== 4. 可控性不减：agent 服务确实起来了 ===")
import time                                                          # noqa: E402
import urllib.request                                                  # noqa: E402

port = int(A.ARGS.port) if A.ARGS else 27610
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ok = False
for _ in range(40):                       # 等后台线程把服务拉起来
    try:
        op.open(f"http://127.0.0.1:{port}/status", timeout=3).read()
        ok = True
        break
    except Exception:
        time.sleep(0.5)
check(f"进程内 HTTP 服务在 {port} 响应（主控端可连）", ok)

if ok:
    import json                                                     # noqa: E402
    st = json.loads(op.open(f"http://127.0.0.1:{port}/status", timeout=5)
                    .read().decode("utf-8", "ignore"))
    check("/status 含 screen（主控端取画面元数据用）", "screen" in st)
    check("/status 含 macro_backend（可观测宏走哪条通道）",
          "macro_backend" in st, f"macro_backend={st.get('macro_backend')}")
    check("/status 含 input_backend（实时控制通道）",
          "input_backend" in st, f"input_backend={st.get('input_backend')}")

print("\n=== 5. 宏注入按 Interception 分发（驱动缺失时优雅回落）===")
check("macro_backend_name() 可调用", isinstance(A.macro_backend_name(), str),
      A.macro_backend_name())
check("宏后端与实时控制后端都已初始化",
      bool(A._inject_backends()), f"后端={[b.name for b in A._inject_backends()]}")
# _macro_inject 不能因缺驱动抛异常（抛了就意味着宏播到一半会断）
try:
    A._macro_inject({"op": "key", "key": "a", "down": True})
    A._macro_inject({"op": "key", "key": "a", "down": False})
    check("_macro_inject 在驱动缺失时不抛异常（单步失败不得中断连招）", True)
except Exception as e:
    check("_macro_inject 在驱动缺失时不抛异常（单步失败不得中断连招）", False, str(e))

print("\n=== 6. 宏功能可用（录/存/列/播）===")
name = "静默版冒烟"
try:
    # ⛔ 必须先造出**非空**事件。之前这版测试在空录制上跑，
    #    play() 返回"是空的"也算"不抛异常" -> 断言恒真，等于没测。
    ev = [{"t": 0.0, "op": {"op": "key", "key": "a", "down": True}},
          {"t": 80.0, "op": {"op": "key", "key": "a", "down": False}},
          {"t": 160.0, "op": {"op": "key", "key": "b", "down": True}},
          {"t": 240.0, "op": {"op": "key", "key": "b", "down": False}}]
    A.MACRO.save(name, ev, "local")
    lst = A.MACRO.list()
    check("保存→列表 走通", any(m["name"] == name for m in lst))
    check("列表里事件数正确", any(m["name"] == name and m["events"] == 4
                                   for m in A.MACRO.list()))

    r3 = A.MACRO.play(name)
    check("播放真启动了（不能是「是空的」）", "开始播放" in r3, r3)
    # ⛔ 4 步宏总共 0.24s，sleep 0.5 之后必然已经播完 —— 查 playing 只会得到 None，
    #    那是**正常**结果不是 bug。要断言"播放中"必须用长宏（下面单独做）。
    time.sleep(0.5)
    check("短宏播完后 playing 自动清空",
          A.MACRO.playing is None, f"playing={A.MACRO.playing}")

    # 用一个 2 秒的宏验证"播放中"确实可见（loop=3 保证采样期内还在播）
    long_ev = [{"t": float(i * 500), "op": {"op": "key", "key": "a", "down": bool(i % 2)}}
               for i in range(4)]
    A.MACRO.save(name + "-long", long_ev, "local")
    r3b = A.MACRO.play(name + "-long", loop=5, speed=0.1, humanize=False)
    time.sleep(0.4)
    playing_mid = A.MACRO.playing
    check("播放中状态可见（用长宏采样）", playing_mid == name + "-long",
          f"playing={playing_mid}")
    r4 = A.MACRO.stop()
    check("停止走通", "已停止" in r4, r4)
    A.MACRO.delete(name + "-long")

    r5 = A.MACRO.record_start("local")
    check("开始录制走通", "开始录制" in r5, r5)
    r6 = A.MACRO.record_stop(name + "-rec")
    # ⛔ 宏引擎 record_stop 对**空录制**只返回名字（macro.py:85），不带"已保存"前缀。
    #    offscreen 环境没有真实输入事件，空录制是正常路径 —— 断言不能写死"已保存"。
    check("停止录制返回正常（空录制时只有名字）",
          r6 == name + "-rec" or "已保存" in r6, r6)
    A.MACRO.delete(name + "-rec")

    A.MACRO.delete(name)
    check("删除走通", not any(m["name"] == name for m in A.MACRO.list()))
except Exception as e:
    check("宏功能走通", False, str(e))

print("\n=== 7. 宏确实走 Interception（用假后端抓调用，不依赖真实驱动）===")
# 为什么要有这条：真驱动要重启才生效，本机此刻装不了。
# 而"宏有没有走内核驱动"是本版本的核心承诺，不能等下次重启才第一次验证。
# 用一个记录调用的替身顶替 MACRO_IN，直接断言分发目标。


class _Spy:
    name = "interception-spy"
    note = "spy"

    def __init__(self):
        self.calls = []

    def __getattr__(self, k):
        def f(*a, **kw):
            self.calls.append((k, a))
        return f


spy = _Spy()
old_macro_in, old_in = A.MACRO_IN, A.IN
inner = _Spy()
old_in_real = old_in


class _Proxy:
    """把 IN 的调用也转进 inner，便于对比"宏没走 IN"。"""

    def __init__(self, spy):
        self._spy = spy
        self.name = "sendinput-spy"

    def __getattr__(self, k):
        return getattr(inner, k)


try:
    A.MACRO_IN = spy
    A.IN = _Proxy(spy)
    spy.calls.clear()
    inner.calls.clear()
    A._macro_inject({"op": "key", "key": "a", "down": True})
    A._macro_inject({"op": "key", "key": "a", "down": False})
    A._macro_inject({"op": "click", "button": "left", "x": 0.4, "y": 0.6})
    check("有 MACRO_IN 时，宏的键鼠走它而非 SendInput",
          len(spy.calls) > 0 and len(inner.calls) == 0,
          f"icp={spy.calls} sendinput={inner.calls}")
    check("宏的鼠标移动也走 Interception（click 带 x/y）",
          any(c[0] == "move_abs" for c in spy.calls), f"{[c[0] for c in spy.calls]}")

    # 手柄事件与 backend 无关，必须照常走 _apply 的 pad 分支
    A._macro_inject({"op": "pad_ping"})
    check("手柄事件不受后端切换影响（未被塞进 Interception）",
          not any(c[0] == "pad_ping" for c in spy.calls))

    # 反向：MACRO_IN 为 None 时必须回落 SendInput（驱动缺失场景）
    spy.calls.clear()
    inner.calls.clear()
    A.MACRO_IN = None
    A._macro_inject({"op": "key", "key": "c", "down": True})
    A._macro_inject({"op": "key", "key": "c", "down": False})
    check("MACRO_IN=None 时回落 SendInput",
          len(inner.calls) > 0 and len(spy.calls) == 0,
          f"icp={spy.calls} sendinput={inner.calls}")
finally:
    A.MACRO_IN, A.IN = old_macro_in, old_in_real

print("\n=== 8. release_all 会清掉 Interception 按住的键（防卡键）===")
# 只清 _pressed 的话，宏经 Interception 按下的 Shift/Ctrl 会永远卡住。
# 这条断言守的是"两个后端都要被遍历"。
A.MACRO_IN = _Spy()
A._pressed["keys"].clear()
A._pressed["buttons"].clear()
try:
    A.release_all()
    check("release_all 调用了所有后端的 release_all",
          any(c[0] == "release_all" for c in A.MACRO_IN.calls),
          f"calls={[c[0] for c in A.MACRO_IN.calls]}")
finally:
    A.MACRO_IN = old_macro_in

print("\n=== 9. 关窗不停服务（误关窗口不能丢可控性）===")
win.close()
time.sleep(0.4)
still = False
try:
    op.open(f"http://127.0.0.1:{port}/status", timeout=3).read()
    still = True
except Exception:
    pass
check("关闭窗口后服务仍在跑（可控性不减）", still)
check("窗口已隐藏", not win.isVisible())

print("\n=== 10. 注入通道下拉框（多种驱动可选）===")
cb = win.cb_channel
vals = [cb.itemData(i) for i in range(cb.count())]
check("下拉框含三档通道", vals == ["auto", "interception", "sendinput"], f"实际={vals}")
check("下拉框每档都有中文名",
      all(cb.itemText(i).strip() for i in range(cb.count())))
# 可用性标注：驱动缺失的档要标出来（但不置灰 —— 用户需能选中才看得到原因）
# ⚠️ 先 refresh()：面板靠定时器刷新，断言可能落在上一轮的状态上。
#    这就是"过期采样"—— 断言必须对着**刚发生的动作**取样。
win.refresh()
txt = win.lb_channel.text()
check("通道说明里有当前实际生效的通道",
      A.macro_backend_name() in txt, f"实际文案={txt!r}")
check("驱动不可用的档被标注（用户才知道为什么）",
      ("当前不可用" in txt) or A.macro_backend_available("interception"),
      f"实际文案={txt!r}")
# 切换通道：下拉框 -> on_channel -> A.set_macro_mode -> 写回 cfg
cb.blockSignals(True)
cb.setCurrentIndex(cb.findData("sendinput"))
cb.blockSignals(False)
win.on_channel()
check("切到「仅系统接口」后模块状态随之改变",
      A.macro_mode() == "sendinput", f"实际={A.macro_mode()}")
check("选择写回配置（下次启动沿用）",
      win.cfg.get("macro_backend") == "sendinput",
      f"cfg={win.cfg.get('macro_backend')}")
cb.blockSignals(True)
cb.setCurrentIndex(cb.findData("interception"))
cb.blockSignals(False)
win.on_channel()
check("切到「仅内核驱动」生效", A.macro_mode() == "interception",
      f"实际={A.macro_mode()}")
# 严格档 + 驱动不可用 -> 必须拒绝播放（不能静默降级成带注入标记的事件）
if not A.macro_backend_available("interception"):
    gate = A.macro_play_gate()
    check("驱动不可用时给出明确拒绝理由",
          "拒绝播放" in gate, f"实际={gate!r}")
    win.refresh()
    check("GUI 的通道说明里也提示了拒绝原因", "拒绝播放" in win.lb_channel.text())
else:
    check("驱动可用时不误报拒绝（闸应放行）", A.macro_play_gate() == "")
# 恢复自动档，别把测试状态留给后面
cb.blockSignals(True)
cb.setCurrentIndex(cb.findData("auto"))
cb.blockSignals(False)
win.on_channel()
check("能切回「自动」", A.macro_mode() == "auto", f"实际={A.macro_mode()}")

print("\n=== 11. 通道下拉框不破坏「观测面干净」===")
allt = " ".join(texts_of(win))
check("下拉框相关文案不含远控字样",
      not any(k in allt for k in ("被控", "远控", "远程", "ControlWall")),
      f"命中={[k for k in ('被控','远控','远程','ControlWall') if k in allt]}")

print(f"\n===== {len(PASS)}/{len(PASS) + len(FAIL)} =====")
if FAIL:
    print("失败：")
    for f in FAIL:
        print("  -", f)
try:
    A.release_all()
    A.stop_agent()
except Exception:
    pass
sys.exit(1 if FAIL else 0)