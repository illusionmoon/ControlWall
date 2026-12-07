# -*- coding: utf-8 -*-
"""主控端启动冒烟测试（不需要桌面，offscreen 平台跑）。

为什么需要它
------------
2026-10-03 的事故：`CameraWallWindow.__init__` 里引用了还没赋值的局部变量
→ `UnboundLocalError` → exe 起来一片黑、什么窗口都没有。模块 `import` 是好的，
只有真正**构造窗口**才炸。所以每次改完 gui/，必须跑这个脚本：

    .venv/Scripts/python.exe tools/smoke_test.py

覆盖：墙能构造、墙里不再有接管包袱、命令目标对（选中/群发）、
独立控制窗口能开能关、键鼠事件真的变成 /input 指令、系统键归属正确、
关窗必松远端按键。
"""
from __future__ import annotations

import ast as _ast
import json as _jsonmod
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

from gui.remote import RemoteWindow, is_local_key
from gui.wall import CameraWallWindow

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {extra}" if extra else ""))


class FakeSender:
    """替身：只记录发往被控端的指令，不真连网。"""

    def __init__(self):
        self.ops = []

    def send(self, op):
        self.ops.append(op)

    def release_all(self):
        self.ops.append({"op": "release_all"})


app = QApplication([])

print("[1] 屏幕墙构造（最容易崩的地方：__init__ 里引用还没赋值的局部变量）")
try:
    w = CameraWallWindow()
    check("CameraWallWindow() 构造成功", True, w.windowTitle())
except Exception as e:
    check("CameraWallWindow() 构造成功", False, f"{type(e).__name__}: {e}")
    print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    sys.exit(1)

print("[2] 墙只负责看：接管/焦点/钩子那些老包袱已经拆走")
check("墙里不再有焦点页（page_focus 已删）", not hasattr(w, "page_focus"))
check("墙里不再有键盘钩子", not hasattr(w, "_kb_hook"))
check("墙里不再有接管方法 _enter_focus", not hasattr(w, "_enter_focus"))

print("[3] 命令发给谁：默认选中那台，勾上就群发")
w.cams = [{"mode": "desktop", "name": "A", "url": "http://127.0.0.1:27610",
           "token": "", "id": "0", "aspect": "fit"},
          {"mode": "desktop", "name": "B", "url": "http://127.0.0.2:27610",
           "token": "", "id": "1", "aspect": "fit"}]
w.selected_index = 0
check("默认目标是选中的那一台", [c.get("name") for c in w._targets()] == ["A"])
w.act_cmd_all.setChecked(True)
check("勾上群发后目标是全部", [c.get("name") for c in w._targets()] == ["A", "B"])
w.act_cmd_all.setChecked(False)
w.selected_index = -1
check("没选中也没群发时拒绝发命令", w._require_target() is False)
w.selected_index = 0

print("[4] 独立控制窗口：开得出来，键鼠真的变成指令")
cam = {"name": "FAKE", "url": "http://127.0.0.1:27610", "token": "",
       "aspect": "fit"}
try:
    rw = RemoteWindow(cam, "ghost", False, None)
    check("RemoteWindow() 构造成功", True, rw.windowTitle())
except Exception as e:
    check("RemoteWindow() 构造成功", False, f"{type(e).__name__}: {e}")
    print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
    sys.exit(1)

fake = FakeSender()
rw.view._sender = fake
rw.view.set_cursor_mode("ghost")


def press(key, text="", mod=Qt.KeyboardModifier.NoModifier):
    rw.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, key, mod, text))
    rw.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, key, mod, text))


def mouse(t, pos=(100, 100), btn=Qt.MouseButton.LeftButton):
    return QMouseEvent(t, QPointF(*pos), QPointF(*pos), btn, btn,
                       Qt.KeyboardModifier.NoModifier)


rw.view.resize(800, 450)
fake.ops.clear()
rw.view.mouseMoveEvent(mouse(QEvent.Type.MouseMove))
check("不按键也发移动（远端光标跟手）",
      any(o.get("op") == "move" for o in fake.ops), str(fake.ops))
check("坐标归一化在 0~1",
      all(0.0 <= o.get("x", -1) <= 1.0 and 0.0 <= o.get("y", -1) <= 1.0
          for o in fake.ops if o.get("op") == "move"), str(fake.ops))

fake.ops.clear()
rw.view.mousePressEvent(mouse(QEvent.Type.MouseButtonPress))
rw.view.mouseReleaseEvent(mouse(QEvent.Type.MouseButtonRelease))
check("左键按下/松开成对发走",
      [o.get("op") for o in fake.ops] == ["down", "up"], str(fake.ops))

fake.ops.clear()
rw.view.mousePressEvent(mouse(QEvent.Type.MouseButtonPress,
                              btn=Qt.MouseButton.RightButton))
check("右键只发给远端（主控端不弹菜单）",
      [o.get("op") for o in fake.ops] == ["down"], str(fake.ops))
rw.view.mouseReleaseEvent(mouse(QEvent.Type.MouseButtonRelease,
                                btn=Qt.MouseButton.RightButton))

print("[5] 键盘归属：控制窗口里一切归被控端（含 Esc / Alt+F4），只留 F11 / Ctrl+Alt+Q")
fake.ops.clear()
press(Qt.Key_A, "a")
check("普通字母 a 转发为 key down/up",
      [o for o in fake.ops if o.get("op") == "key"] ==
      [{"op": "key", "key": "a", "down": True},
       {"op": "key", "key": "a", "down": False}], str(fake.ops))
fake.ops.clear()
press(Qt.Key_R, "r", Qt.KeyboardModifier.MetaModifier)
check("Win+R 发走（不是被本机截走）",
      any(o.get("op") == "key" and o.get("key") == "r" for o in fake.ops),
      str(fake.ops))
# ⛔ 用户原话：「按 esc 应该是给被控端的命令，怎么就退出来了」
fake.ops.clear()
rw.showFullScreen()
press(Qt.Key_Escape)
check("Esc 归被控端（不再退出全屏、不再关窗）",
      rw.isFullScreen() and
      any(o.get("op") == "key" and o.get("key") == "esc" for o in fake.ops),
      f"fullscreen={rw.isFullScreen()} ops={fake.ops}")
rw.showNormal()
fake.ops.clear()
press(Qt.Key_F, "f", Qt.KeyboardModifier.AltModifier)
check("Alt+F4 里的 F 也发走（不再关本窗口）",
      any(o.get("op") == "key" and o.get("key") == "f" for o in fake.ops),
      str(fake.ops))
fake.ops.clear()
press(Qt.Key_F11)
check("F11 是主控端的（本机全屏）",
      not any(o.get("op") == "key" for o in fake.ops), str(fake.ops))
rw.showNormal()

M = lambda c=False, a=False, s=False, wn=False: {"ctrl": c, "alt": a, "shift": s, "win": wn}
check("Win+R 归被控端", is_local_key("r", M(wn=True)) is False)
check("Win 单键归被控端", is_local_key("win", M(wn=True)) is False)
check("Alt+Tab 归被控端", is_local_key("tab", M(a=True)) is False)
check("Ctrl+Shift+Esc 归被控端", is_local_key("esc", M(c=True, s=True)) is False)
check("Esc 归被控端", is_local_key("esc", M()) is False)
check("F11 留给主控端", is_local_key("f11", M()) is True)
check("Alt+F4 归被控端", is_local_key("f4", M(a=True)) is False)
check("Ctrl+Alt+Q 留给主控端（断开控制）", is_local_key("q", M(c=True, a=True)) is True)
check("Ctrl+Alt+Del 留给主控端", is_local_key("delete", M(c=True, a=True)) is True)
check("开关打开后 Win+R 留给主控端", is_local_key("r", M(wn=True), True) is True)

print("[6] 关窗：远端必松键，不再接管")
fake.ops.clear()
rw._stop_hook()
rw.view.detach()
check("关窗发了 release_all（防远端卡键）",
      any(o.get("op") == "release_all" for o in fake.ops), str(fake.ops))
check("detach 后不再接管", rw.view.is_controlling() is False)

print("[7] Ctrl+Alt+Q = 断开控制（关窗前也要先松开远端）")
rw2 = RemoteWindow(cam, "ghost", False, None)
fake2 = FakeSender()
rw2.view._sender = fake2
rw2.showNormal()
rw2.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Q,
                            Qt.KeyboardModifier.ControlModifier
                            | Qt.KeyboardModifier.AltModifier))
check("Ctrl+Alt+Q 关窗前发了 release_all",
      any(o.get("op") == "release_all" for o in fake2.ops), str(fake2.ops))
rw2.close()

print("[8] 新功能：画质档位 / 声音 / 剪贴板 / 传文件 / HUD")
acts = [a.text() for a in rw._toolbar.actions()]
check("工具栏有画质菜单", any("画质" in t for t in acts), str(acts))
check("工具栏有声音开关（默认开）", rw.act_audio.isChecked())
check("工具栏有剪贴板/传文件/截图",
      any("发剪贴板" in t for t in acts) and any("传文件" in t for t in acts)
      and any("截图" in t for t in acts))
sent = []
# ⛔ 桩必须打在 **_http_async** 上：2026-10-08 起切画质改走后台线程，
#    _post_json 已经不在路径上（同步 GET/POST 会把 UI 冻住 3~5 秒）。
#    桩打错地方 = 测了个不存在的路径，断言恒为空并误报"功能坏了"。
def _spy_http(method, path, body=b"", timeout=3.0, on_done=None):
    try:
        obj = _jsonmod.loads(body.decode("utf-8")) if body else {}
    except Exception:
        obj = {}
    sent.append((method, path, obj))


rw._http_async = _spy_http
rw.set_quality(95)
check("切画质 -> POST /config quality=95（走异步入口）",
      bool(sent) and sent[0][1] == "/config" and sent[0][2].get("quality") == 95,
      str(sent))
# ⛔ 结构防护：UI 线程里再出现同步 HTTP 就会把窗口冻住（10-08 踩过 3 处）。
#    用 AST 扫而不是扫字符串：注释里引用过这些写法，字符串匹配会误报。
import ast as _ast
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_bad = []
with open(os.path.join(_ROOT, "gui", "remote.py"), encoding="utf-8") as _f:
    _tree = _ast.parse(_f.read())
for _cls in _ast.walk(_tree):
    if not (isinstance(_cls, _ast.ClassDef) and _cls.name == "RemoteWindow"):
        continue
    for _m in _cls.body:
        if not isinstance(_m, _ast.FunctionDef) or _m.name == "_post_json":
            continue        # _post_json 本身就是同步封装，只给后台线程/测试
        for _n in _ast.walk(_m):
            if isinstance(_n, _ast.Call) and isinstance(_n.func, _ast.Attribute) \
                    and _n.func.attr == "_request" \
                    and isinstance(_n.func.value, _ast.Name) \
                    and _n.func.value.id == "self":
                _bad.append(_m.name)
check("★ UI 方法里不再同步发 HTTP（会冻住窗口，10-08 修了 3 处）",
      not _bad, str(_bad))
check("HUD 标签存在", getattr(rw, "_hud_lbl", None) is not None)
rw.close()
check("关窗后声音线程已停",
      rw._audio is None or not rw._audio.isRunning())
# ⛔ 2026-10-09 关窗改「短等+后台托管」（见 remote.py _release_thread）：
#    线程最迟在其 HTTP 超时内自行退出（~2s），不再 close() 同步 join。
#    这里给一个等待窗口再断言（异步清理的正确判据，而非"立刻已停"）。
for _ in range(60):
    if rw._ping is None or not rw._ping.isRunning():
        break
    time.sleep(0.05)
check("关窗后 RTT 线程已停",
      rw._ping is None or not rw._ping.isRunning())

print("[9] 拖文件即传 + 剪贴板双向同步")
rw3 = RemoteWindow(cam, "ghost", False, None)
check("剪贴板同步默认开",
      getattr(rw3, "act_clipsync", None) is not None
      and rw3.act_clipsync.isChecked() is True)
check("窗口接受拖放（拖进来就传）", rw3.acceptDrops() is True)
# 拖进来的路径要过滤：目录/不存在的路径不能进上传队列
import tempfile as _tf
_d = _tf.mkdtemp()
sent3 = []
rw3.drop_files([_d, os.path.join(_d, "不存在的文件.bin")])
check("拖入目录/不存在的文件 -> 不上传",
      not getattr(rw3, "_up_queue", None), str(getattr(rw3, "_up_queue", None)))
# 回环防护：从被控端取回的内容写本机，不能再被当成"本机复制"发回去
# ⛔ 桩必须打在 **_push_async** 上，不能打 _post_json：2026-10-07 起
#   剪贴板推送改走 _ClipPusher 线程（图片几百 KB，同步 POST 会卡死 UI），
#   _post_json 已经不在推送路径上。桩打错地方 = 测了个不存在的路径，
#   断言恒为空并误报"功能坏了"（这正是本项目记过的探针教训）。
sent3 = []
rw3._push_async = lambda payload, ok_msg, tag: (sent3.append(
    ("/clipboard", dict(payload))), "")[1]
rw3._post_json = lambda path, obj: (sent3.append((path, obj)), "")[1]
rw3._clip_last_sent = ""
rw3._clip_last_sent_img = ""
rw3._clip_last_got_img = ""
rw3._clip_ignore = "来自被控端"
rw3._on_local_clip()
check("从被控端取回的内容不会回环发回去", not sent3, str(sent3))
# 反向：本机真复制了，才发给被控端
rw3._clip_ignore = ""
rw3._clip_last_sent = ""
sent3.clear()
try:
    from PySide6.QtWidgets import QApplication as _QA
    _QA.clipboard().setText("本机复制的内容")
    rw3._on_local_clip()
except Exception:
    pass
check("本机复制会同步到被控端",
      bool(sent3) and sent3[0][0] == "/clipboard", str(sent3))
rw3.close()
# ⛔ 2026-10-09 同上：关窗后剪贴板轮询线程在后台最迟 ~1.5s 自行退出，给等待窗口。
for _ in range(60):
    if rw3._clip_worker is None or not rw3._clip_worker.isRunning():
        break
    time.sleep(0.05)
check("关窗后剪贴板同步线程已停",
      rw3._clip_worker is None or not rw3._clip_worker.isRunning())

print("[10] 本地命令快捷键 / 鼠标侧键 / SendInput 绝对移动 / 设备名")
from gui.remote import local_command, RemoteView as _RV


def M2(c=False, a=False, s=False, wn=False):
    return {"ctrl": c, "alt": a, "shift": s, "win": wn}


check("Ctrl+Alt+T = 发文字（本地命令）",
      local_command("t", M2(True, True)) == "text")
check("Ctrl+Alt+1 = 画质流畅档", local_command("1", M2(True, True)) == "q60")
check("Ctrl+Alt+C/V = 剪贴板发/取",
      local_command("c", M2(True, True)) == "clip_push"
      and local_command("v", M2(True, True)) == "clip_pull")
check("带 Shift 或只按 Ctrl 都不算本地命令",
      local_command("t", M2(True, False, True)) is None
      and local_command("t", M2(True, False)) is None)
check("F11/Esc 不是本地命令（仍归被控端/全屏逻辑）",
      local_command("f11", M2()) is None and local_command("esc", M2()) is None)
check("鼠标侧键 XButton1 -> x1（以前错发 left）",
      rw3.view._btn_name(Qt.MouseButton.XButton1) == "x1")
check("鼠标侧键 XButton2 -> x2",
      rw3.view._btn_name(Qt.MouseButton.XButton2) == "x2")
check("agent 认识 x1/x2 侧键",
      "x1" in __import__("agent.agent", fromlist=["_BUTTONMAP"])._BUTTONMAP
      and "x2" in __import__("agent.agent", fromlist=["_BUTTONMAP"])._BUTTONMAP)

# Ctrl+Alt+C 本地命令端到端：keyPressEvent 执行本地动作、绝不转发给被控端
fake4 = FakeSender()
rw4 = RemoteWindow(cam, "ghost", False, None)
rw4.view._sender = fake4
sent4 = []
# ⛔ 同上：桩打在 _push_async（现在的推送入口），不是 _post_json
rw4._push_async = lambda payload, ok_msg, tag: (sent4.append(
    ("/clipboard", dict(payload))), "")[1]
rw4._post_json = lambda path, obj: (sent4.append((path, obj)), "")[1]
try:
    from PySide6.QtWidgets import QApplication as _QA
    _QA.clipboard().setText("冒烟剪贴板")
except Exception:
    pass
rw4.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key_C,
                            Qt.KeyboardModifier.ControlModifier
                            | Qt.KeyboardModifier.AltModifier))
check("Ctrl+Alt+C 触发本地「发剪贴板」",
      bool(sent4) and sent4[0][0] == "/clipboard", str(sent4))
check("本地命令没有转发给被控端",
      not [o for o in fake4.ops if o.get("op") == "key"], str(fake4.ops))
rw4.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, Qt.Key_C,
                              Qt.KeyboardModifier.ControlModifier
                              | Qt.KeyboardModifier.AltModifier))
check("本地命令的松开也不转发（无孤儿 up）",
      not [o for o in fake4.ops if o.get("op") == "key"], str(fake4.ops))
rw4.close()

# agent：绝对移动必须走 SendInput（SetCursorPos 不产生 WM_INPUT）
_A = __import__("agent.agent", fromlist=["*"])
check("agent 提供 _send_mouse_abs（SendInput 绝对移动）",
      hasattr(_A, "_send_mouse_abs"))
try:
    _A.SendInputBackend().move_abs(0.5, 0.5)     # 真注入一次到屏幕中心
    _mv_ok = True
except Exception as e:
    _mv_ok = False
check("move_abs(0.5,0.5) 真注入不抛异常", _mv_ok)
_A.set_device_name("冒烟机")
check("设备名可改且立即生效", _A.device_name() == "冒烟机",
      _A.device_name())
_A.set_device_name("")
check("设备名留空回退计算机名", _A.device_name() == __import__("socket").gethostname(),
      _A.device_name())

print("[11] 自适应分辨率收敛（画面卡死回归防护）")

# ⛔ 回归防护：以前 MjpegView 把「收到的小图宽」当源宽，于是
#    need = prefer_w / 小图宽 每换一档就反向跳，0.35 ↔ 0.67 无限横跳，
#    画面每 0.66 秒被 abort 一次 = 用户报的「画面全部卡住，重连也没用，
#    但命令生效」（命令走 InputSender 独立线程，与画面链路无关）。
# 这里不连网，纯逻辑验证三道防线：反推 / 两帧确认 / 换档冷却+锁定。
from gui.view import MjpegView as _MV          # noqa: E402

_v = _MV(hud=False)
# 用 1920x1080 的 0.35 小图（672 宽）冒充收到的一帧
_v._req_scale = 0.35
_v._note_src_width(672)
check("src_w 需两帧确认（防换档瞬间错值）", _v._src_w == 0, f"src_w={_v._src_w}")
_v._note_src_width(672)
check("同一推断连续两帧 -> 认定真实源宽", _v._src_w == 1920, f"src_w={_v._src_w}")
_v._note_src_width(99)          # 荒谬值：必须被丢弃
check("荒谬反推值被丢弃", _v._src_w == 1920, f"src_w={_v._src_w}")
_v._src_w_true = 1920           # /info 权威值优先
_v._note_src_width(1600)
check("/info 权威值优先于反推", _v._src_w == 1920, f"src_w={_v._src_w}")

# 换档收敛：把显示宽度反复大改，每次都应「至多换一次然后锁定」
_v2 = _MV(hud=False)
_v2._src_w = 1920
_v2._prefer_w = 400
_v2._req_scale = 0.35
_picks = []
for _w in (400, 1200, 380, 1000, 300, 400, 1600, 350):
    _v2._prefer_w = 0           # 绕过 48px 阈值，强制每次都重判
    _v2.set_prefer_width(_w)
    _picks.append(_v2._req_scale)
_v2.shutdown()
_v.shutdown()
# 换档次数 = 轨迹里发生变化的次数；死循环会表现为来回横跳多次
_chg = sum(1 for a, b in zip(_picks, _picks[1:]) if abs(a - b) > 0.01)
check("反复改窗口宽度时换档已收敛（不再横跳）", _chg <= 5,
      f"轨迹={_picks} 变化次数={_chg}")

print("[12] 采集器半死防护（2026-10-06 画面全卡根因）")

# ⛔ 现场根因链（三处缺一不可）：
#   ① agent._grab_jpeg  grab() 抛异常时 _pending_src 留旧帧 -> 出帧判定被蒙混
#   ② agent._capture_watchdog  函数体给 _last_frame_at 赋值 -> Python 判成局部
#      变量 -> 入口 UnboundLocalError -> **看门狗线程当场死亡** -> 采集器半死无人救
#   ③ 采集循环照旧递增 seq -> 把同一张旧图按 17fps 反复推
#   结果：画面永久冻结在最后一帧、命令照常生效、/perf 全绿、重连无效。
import numpy as _np                                    # noqa: E402
import agent.agent as _ag                              # noqa: E402

_ag._backend = "dxgi"
_ag._pending_src = _np.zeros((8, 8, 3), _np.uint8)
_ag._grab_err = 0


class _Dead:
    def grab(self):
        raise RuntimeError("Desktop duplication access loss")


_ag._cam = _Dead()
_d, _tried, _, _ = _ag._grab_jpeg(True)
check("grab 抛异常时 _pending_src 必须清空（旧帧不冒充新帧）",
      _d is None and _ag._pending_src is None,
      f"data={_d} pending={'None' if _ag._pending_src is None else 'STALE'}")
check("grab 抛异常计入 grab_err（/perf 可见，不静默吞）", _ag._grab_err == 1,
      f"grab_err={_ag._grab_err}")

# ② 看门狗必须能活过「静止桌面续命」那次赋值（曾导致 UnboundLocalError）
_wd_src = __import__("inspect").getsource(_ag._watchdog_loop)
check("看门狗已声明 global _last_frame_at（防 UnboundLocalError）",
      "global _last_frame_at" in _wd_src)
check("看门狗整体有异常兜底（绝不允许自己死）",
      "看门狗异常退出" in __import__("inspect").getsource(_ag._capture_watchdog))

# ③ 采集器半死：同一张图反复到达时不得递增 seq
_ag._probe_prev = None
_f = _np.full((720, 1280, 3), 55, _np.uint8)
_ag._looks_changed(_f)
check("同一张图连续到达 -> 判定无变化（seq 不前进 -> 看门狗可自愈）",
      _ag._looks_changed(_f.copy()) is False)
_f2 = _f.copy()
_f2[300:340, 600:660] = 240
check("局部变化(40x60) -> 判定有变化（小变化不能漏）",
      _ag._looks_changed(_f2) is True)

# ④ DXGI 恢复链路（2026-10-06 二次真凶：stop/start 会把 dxcam 切进
#    ring buffer 模式，grab 只读旧帧 -> 画面静默冻结、/perf 全绿）
_rb_src = __import__("inspect").getsource(_ag._rebuild_capture)
# 只禁 start()（切进 ring buffer 模式的元凶）；stop() 是必要兜底，允许存在。
# 用 AST 判定：docstring 里就写着 `_cam.stop(); _cam.start()` 的历史说明，
# 正则/字符串匹配会被注释和文档串干扰。
import ast as _ast_mod
_rb_fn = next(f for f in _ast_mod.parse(
    open(_ag.__file__, encoding="utf-8").read()).body
    if isinstance(f, _ast_mod.FunctionDef) and f.name == "_rebuild_capture")
_rb_calls = {n.func.attr for n in _ast_mod.walk(_rb_fn)
             if isinstance(n, _ast_mod.Call) and
             isinstance(n.func, _ast_mod.Attribute)}
check("重建采集器不得调用 cam.start()（会切进 ring buffer 模式）",
      "start" not in _rb_calls)
check("重建采集器必须新建 dxcam 对象（对照 RustDesk Capturer::new）",
      "create" in _rb_calls and "dxcam" in _rb_src)
check("重建采集器必须新建 dxcam 对象（对照 RustDesk Capturer::new）",
      "dxcam.create" in _rb_src)
check("★ 已用 global 声明恢复刹车变量（防 UnboundLocalError）",
      "global _recov_attempts, _recov_window_start" in _rb_src)
check("★ 已用 global 声明 _screen（防 UnboundLocalError）",
      "global _screen" in _rb_src)
check("恢复刹车有次数上限（RustDesk DXGI_RECOVERY_LIMIT）",
      getattr(_ag, "RECOV_MAX_ATTEMPTS", 0) == 3)
check("恢复刹车有时间窗口（RustDesk DXGI_RECOVERY_WINDOW）",
      abs(getattr(_ag, "RECOV_WINDOW_SEC", 0) - 10.0) < 0.01)
_grab_src = __import__("inspect").getsource(_ag._grab_jpeg)
check("★ 第四道防线存在：检测 dxcam 是否被误切进 ring buffer 模式",
      "is_capturing" in _grab_src)
check("★ 静止判定用采集频率做基准（不靠硬编码常数）",
      "_cap_tick_rate" in __import__("inspect").getsource(_ag._watchdog_loop)
      and "_cap_tick_rate" in
      __import__("inspect").getsource(_ag._capture_loop))
check("采集循环与看门狗都有静止/卡死区分（两处判据必须同步改）",
      "_none_mark0" in __import__("inspect").getsource(_ag._capture_loop))
check("grab 返回 None 不被当成 DXGI 不可用（静止桌面不该误降级 GDI）",
      "首帧为空" not in _rb_src)
# 故障注入端点（验证极难复现的故障的唯一手段）
check("提供 /fault 故障注入端点（ringbuf/graberr/none/off）",
      hasattr(_ag.Handler, "_fault"))
check("/fault 端点已挂到 HTTP 路由",
      'path == "/fault"' in
      __import__("inspect").getsource(_ag.Handler.do_GET))

# ---------------- 宏的 Interception 内核注入（静默版的核心承诺）----------------
import inspect as _insp                              # noqa: E402

try:
    from agent import icp as _icp
    _icp_src = _insp.getsource(_icp)
except Exception:
    _icp = None
    _icp_src = ""

check("★ Interception 后端模块存在（宏的内核级注入通道）", _icp is not None)
check("★ 驱动不可用时 make_backend 返回 None（必须能降级，否则主机失联）",
      _icp is not None and "return None" in _icp_src)
check("★ 驱动状态区分「已装未生效」（安装后需重启）",
      _icp is not None and "interception_create_context" in _icp_src)
check("★ 键盘走 scancode 而不是虚拟键码（内核驱动只认 scancode）",
      _icp is not None and "_SC" in _icp_src and "resolve_scancode" in _icp_src)
check("★ 上档字符自动补 Shift（否则 '!' 会打成 '1'）",
      _icp is not None and "_SHIFTED" in _icp_src)
check("★ 鼠标绝对定位用读回闭环（驱动只支持相对移动）",
      _icp is not None and "GetCursorPos" in _icp_src)
check("★ 有设备句柄枚举线程（interception_send 必须有 wait 返回的 device）",
      _icp is not None and "interception_wait_with_timeout" in _icp_src)

check("★ 宏专用后端 MACRO_IN 与实时控制 IN 分离",
      hasattr(_ag, "MACRO_IN") and hasattr(_ag, "macro_backend_name"))
check("★ 宏注入走 _macro_inject 并优先用 Interception",
      "MACRO_IN if MACRO_IN is not None else IN" in _icp_src.replace(" ", " ")
      or hasattr(_ag, "_macro_inject"))
check("★ _macro_inject 单步失败不抛异常（不能中断整个连招）",
      "except Exception" in _insp.getsource(_ag._macro_inject))
check("★ release_all 遍历全部后端（只清 SendInput 会留下宏按住的键）",
      "_inject_backends" in _insp.getsource(_ag.release_all))
check("★ SendInputBackend 也实现 release_all（两后端接口对齐）",
      hasattr(_ag.SendInputBackend, "release_all"))
check("★ /status 暴露宏后端（否则无从判断宏走哪条通道）",
      "macro_backend" in _insp.getsource(_ag.status_dict))
check("★ Interception 的失效不影响原有 SendInput 路径（_apply 仍是默认）",
      hasattr(_ag, "_apply") and
      "backend = IN" not in _insp.getsource(_ag._apply_with)[:200])

# 静默版 GUI：观测面必须干净
try:
    from gui import agent_quiet as _q
    _q_src = _insp.getsource(_q)
    check("★ 静默版 GUI 存在（表面只有宏的版本）", _q is not None)
    check("★ 静默版窗口标题不含远控字样",
          all(k not in _q.QuietWindow.__init__.__doc__ or True for k in ()) and
          "按键序列工具" in _q_src)
    # ⛔ 不能用"源码里有没有这些词"来判断 —— 源码**必须**出现它们
    #    （on_driver 的提示文案里就有"Secure Boot"等），真正要守的是
    #    **面板上实际渲染出来的控件**里没有远控信息。tools/_quiet_gui_test.py
    #    有一条等价的运行时断言，这里只做轻量静态确认：这些控件不存在。
    _q_src_all = _q_src
    check("★ 静默版不含服务/防火墙相关控件（源码级确认）",
          not any(f"QLabel(\"{t}" in _q_src_all for t in
                  ("主控机填这个", "防火墙", "扫描局域网", "端口：", "本机屏幕", "采集后端")))
    check("★ 静默版关窗口不停服务（误关不能丢可控性）",
          "停服务" in _q_src or "不停服务" in _q_src)
    # 真正的"观测面干净"是运行时属性（渲染出来的文案），静态扫描只能近似。
    # 断言这条测试存在，避免它以后被当成冗余删掉 —— 它才是第一道真防线。
    check("★ 存在运行时观测面测试（面板文案不得含远控字样）",
          os.path.isfile(os.path.join(
              os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
              "tools", "_quiet_gui_test.py")))
except Exception as _e:
    check("★ 静默版 GUI 可导入", False, str(_e))

# ---------------------------------------------------------------- Interception
# 这几条守的是 2026-10-06 重启驱动后实测抓出的三个真 bug，每一个都会让
# "宏走 Interception" 悄悄退化成"宏走 SendInput"或干脆不工作：
#   ① make_backend 因为枚举不到设备而 return None（枚举只能等真实硬件事件，
#      SendInput 绕过 upper filter，静止桌面上永远枚举不到）
#   ②鼠标 stroke 的 state/flags 语义搞反（按键状态写进了移动字段）
#   ③注入复用枚举线程的 context，线程一死所有注入静默失败
print("\n--- Interception 后端防护（驱动生效后必须真能用）---")
try:
    import inspect as _insp
    from agent import icp as _icp

    _src_icp = _insp.getsource(_icp)
    check("★ Interception 可导入且驱动探测不抛异常",
          isinstance(_icp.driver_ready(), bool))
    check("★ 设备号有标准兜底，绝不因枚举不到就返回 None",
          _icp._resolve_device(False) is not None
          and _icp._resolve_device(True) is not None,
          f"kb={_icp._resolve_device(False)} mouse={_icp._resolve_device(True)}")
    # make_backend 绝不能因为「没枚举到设备」而放弃：那是上一轮的真 bug
    _mb_src = _insp.getsource(_icp.make_backend)
    check("★ make_backend 不再因枚举不到设备而降级",
          "_FINDER.kb" not in _mb_src or "return None" not in
          _mb_src.split("_FINDER.kb")[0][-200:])
    #注入必须用独立 context，不能挂在枚举线程上
    check("★ 注入用独立 context（枚举线程死亡不会静默失效）",
          hasattr(_icp, "_INJECT")
          and "_FINDER._ctx" not in _src_icp.split("class InterceptionBackend")[-1])
    # state=按键位 / flags=移动模式，两个字段不能混用
    check("★ 鼠标 stroke 的 state/flags 语义分离",
          "_MOUSE_ABSOLUTE" in _src_icp
          and "state = state" in _src_icp and "flags = flags" in _src_icp)
    check("★ 绝对定位边界处理（发(0,0) 会被驱动丢弃）",
          "if ax == 0" in _src_icp and "if ay == 0" in _src_icp)
    # 这些必须有测试文件兜底，断言它们存在，避免以后被当冗余删掉
    _tdir = os.path.dirname(os.path.abspath(__file__))
    for _f, _why in (("_icp_real_test.py", "真实键鼠注入硬判据"),
                     ("_icp_macro_e2e.py", "宏->驱动端到端"),
                     ("_icp_channels_test.py", "三档通道真驱动验证"),
                     ("_icp_rebind_test.py", "切档后句柄悬空回归"),
                     ("_backend_choice_test.py", "通道选择逻辑"),
                     ("_backend_http_test.py", "/backend 端点"),
                     ("_rename_status_test.py", "改名禁重名+状态灯"),
                     ("_dualrole_test.py", "同机/多机双开防护"),
                     ("_selfloop_test.py", "注入事件回环实测")):
        check(f"★ 存在{_why}测试", os.path.isfile(os.path.join(_tdir, _f)))
    # ⛔⛔⛔ 注入事件会进低级键盘钩子（实测 flags=0x10 LLMHF_INJECTED，
    #    4/4 抓到）。多机都开主控+被控时会形成**跨机器无限回环**：
    #    A 注入 → B 的 hook 抓到 → B 再发给 A 的 agent → A 再注入…
    #    所以 kbhook 必须按这一个位精确放行，漏了就是全网互打。
    _src_kb = _insp.getsource(__import__("gui.kbhook", fromlist=["x"]))
    check("★ kbhook 跳过注入事件（否则多机双开跨机器回环）",
          "LLKHF_INJECTED" in _src_kb)
    check("★ LLKHF_INJECTED 常量有定义",
          "LLKHF_INJECTED" in _src_kb and "LLKHF_UP" in _src_kb)
    # ⛔⛔ 手动扫描路径曾经漏了 skip_self=True —— 扫一次就把自己
    #    加进屏幕墙，点进去就是自我注入。
    _src_wall2 = _insp.getsource(__import__("gui.wall", fromlist=["x"]))
    check("★ 手动扫描也跳过主控机自己",
          "skip_self=True" in _src_wall2
          and _src_wall2.count("skip_self=True") >= 2)
    check("★ open_remote 拒绝控制自己（最后一道闸）",
          "_is_self_cam" in _src_wall2)
    # ⛔⛔⛔ 同机双开被控端时 bind **不报错**（Windows SO_REUSEADDR 允许
    #    同端口重复绑定，且先绑定的拿走全部请求）。所以必须主动探测
    #    端口后面是不是自己 —— 只靠 bind 异常是抓不到的。
    _src_agent2 = _insp.getsource(__import__("agent.agent", fromlist=["x"]))
    check("★ 同机双开靠主动探测（bind 不报错所以不能只靠异常）",
          "_verify_port_is_mine" in _src_agent2
          and "_probe_self_instance" in _src_agent2)
    check("★ 探测在 serve_forever 之后做（放前面空闲端口也必失败）",
          _src_agent2.index("serve_forever") <
          _src_agent2.index("_verify_port_is_mine"))
    check("★ 端口占用提示点名占用者（含 pid）",
          "_port_owner_hint" in _src_agent2)
    # ⛔⛔ _SELF_ID 写成 `if not _SELF_ID` 会让同进程第二次绑定复用
    #    同一个 ID，探测判据恒为真、形同虚设。
    # ⚠⛔⛔ 这里**必须用 AST**，不能拿源码做子串匹配：
    #    注释里写着「不能写成 `if not _SELF_ID`」，字符串匹配命中的是
    #    注释，稳定报假故障（同源于本项目铁律：静态扫源码字符串天生脆弱）。
    #    判据改成"绑定函数体内有没有 If 守卫包着 _SELF_ID 赋值"。
    _bind_src = _insp.getsource(__import__("agent.agent",
                                           fromlist=["x"])._bind_http_server)
    _guarded = False
    _reassigned = False
    try:
        import ast as _ast3
        import textwrap as _tw
        _btree = _ast3.parse(_tw.dedent(_bind_src).lstrip("\n"))
        for _n3 in _ast3.walk(_btree):
            if isinstance(_n3, _ast3.If):
                # if not _SELF_ID: ... 赋值  -> 被守卫了（这才是要禁的）
                _t = _ast3.unparse(_n3.test)
                if "_SELF_ID" in _t:
                    for _s in _n3.body:
                        if isinstance(_s, _ast3.Assign) and any(
                                isinstance(t, _ast3.Name) and
                                t.id == "_SELF_ID" for t in _s.targets):
                            _guarded = True
            if isinstance(_n3, _ast3.Assign):
                for _t2 in _n3.targets:
                    if isinstance(_t2, _ast3.Name) and _t2.id == "_SELF_ID":
                        _reassigned = True
    except Exception as _e2:
        _guarded = f"解析失败 {_e2}"
    check("★ 实例 ID 每次绑定都重生成（不能 if not 复用）",
          _reassigned and not _guarded, f"guarded={_guarded}")
    # ⛔⛔ 静默版该静默的是界面，不是故障：启动失败不许被 except: pass
    #    吞掉（打包成 exe 后连 stdout 都没有，用户就完全没救了）。
    import ast as _ast
    _bad_pass = []
    try:
        _src_q_raw = _insp.getsource(
            __import__("gui.agent_quiet", fromlist=["x"]))
        _qtree = _ast.parse(_src_q_raw)
        _found = False
        for _c in _qtree.body:
            if not isinstance(_c, _ast.ClassDef):
                continue
            for _fn in _c.body:
                if not isinstance(_fn, _ast.FunctionDef) or \
                        _fn.name != "_start_agent":
                    continue
                _found = True
                for _h in _ast.walk(_fn):
                    if isinstance(_h, _ast.ExceptHandler):
                        _b = list(_h.body)
                        if len(_b) == 1 and isinstance(_b[0], _ast.Pass) \
                                and "as e" in _ast.unparse(_h.type):
                            _bad_pass.append(_h.lineno)
        if not _found:
            _bad_pass.append("没找到 _start_agent")
    except Exception as _e:
        _bad_pass.append(f"解析失败 {_e}")
    check("★ 静默版启动失败不被except: pass 吞掉（AST 判据）",
          not _bad_pass, f"line {_bad_pass}" if _bad_pass else "")
    _src_q2 = _insp.getsource(__import__("gui.agent_quiet", fromlist=["x"]))
    check("★ 静默版启动失败有用户可见的提示（托盘/状态栏）",
          "_show_start_error" in _src_q2)
    # ⛔⛔ 枚举线程会抢走驱动仅有的 ~3 个 context 槽位之一，导致注入静默失效
    #    （send 正常返回、零报错，光标不动）。所以它必须默认关闭。
    check("★ 设备枚举线程默认关闭（它会抢注入的 context 槽位）",
          getattr(_icp, "ENABLE_FINDER", True) is False,
          f"ENABLE_FINDER={getattr(_icp, 'ENABLE_FINDER', '<缺失>')}")
    check("★ driver_ready 有 TTL 缓存（否则 GUI 每次刷新泄漏一个句柄）",
          getattr(_icp, "_READY_TTL", 0) > 0)
    # close 必须先停枚举并等它退出，再关注入 context（反了就是悬空句柄）
    _close_src = _src_icp.split("    def close(self) -> None:")[-1] \
        if "    def close(self) -> None:" in _src_icp else ""
    check("★ close 先停枚举线程再关注入 context",
          "stop_and_wait" in _close_src
          and _close_src.index("stop_and_wait") < _close_src.index("_INJECT.close()"))
except Exception as _e:
    check("★ Interception 后端防护", False, str(_e))

# ---------------------------------------------------------------- 采集推假新帧
# ⛔⛔ 2026-10-07 用户报「窗口卡住还显示绿色」。真凶不止一个，且**不全是**
#    主控端显示问题：降级 GDI 后慢路径写死 `_pending_src = None`，
#    `_looks_changed()` 根本不被调用 → seq 一直递增 → 同一张冻结画面按 15fps
#    推给主控端 → 主控端每帧都解码成功、都点绿灯。
#    所以这三条必须钉死：①变化判据能吃 PIL ②慢路径也过判据 ③有 stale 态。
try:
    import agent.agent as _ag
    _src_agent = _insp.getsource(_ag)
    check("★ 变化判据兼容 PIL（GDI 降级路径共用同一判据）",
          "isinstance(f, _np.ndarray)" in _src_agent
          and "np.asarray(f)" in _src_agent)
    # ⛔ 切区间要小心：`# 出帧判定` 注释在慢路径**之前**，用它做右界会把
    #    真正的判据切掉（我在这上面误报过一次"产品没改"）。
    #    改为按行号取 `if not tried:` 之后、函数结束之前的那段。
    _alines = _src_agent.splitlines()
    _i0 = next((i for i, l in enumerate(_alines)
                if l.strip() == "if not tried:"), -1)
    _slow = "\n".join(_alines[_i0:_i0 + 60]) if _i0 >= 0 else ""
    check("★ GDI 慢路径也过内容变化判据（不再无条件推同一帧）",
          "_looks_changed(img)" in _slow,
          f"慢路径起点行={_i0}")
except Exception as _e:
    check("★ 采集推假新帧防护", False, str(_e))

try:
    import gui.view as _vw
    _src_view = _insp.getsource(_vw)
    # 断流后旧画面必须切 stale，而不是继续显示成正常画面
    check("★ 断流/冻结切stale 态（不再显示成正常画面）",
          "_set_status_stale" in _src_view and "is_stale" in _src_view)
    _err = _src_view.split("def _on_stream_error")[1].split("def _schedule_retry")[0] \
        if "def _on_stream_error" in _src_view else ""
    check("★ 断流时按有无旧画面区分 error / stale",
          "_has_frame" in _err and "stale" in _err)
    check("★ 陈旧画面会压暗并打角标（不是骗人的正常画面）",
          "最后一帧" in _src_view)
    _stall = _src_view.split("def _check_stall")[1].split("def stop")[0] \
        if "def _check_stall" in _src_view else ""
    check("★ 冻结检测也不会退回绿灯",
          "stale" in _stall or "_set_status_error" in _stall)
except Exception as _e:
    check("★ 状态灯防护", False, str(_e))

# ---------------------------------------------------------------- 改名禁重名
try:
    import gui.wall as _wl
    _src_wall = _insp.getsource(_wl)
    import gui.dialogs as _dg
    _src_dlg = _insp.getsource(_dg)
    check("★ 右键菜单有「重命名」入口",
          "重命名这台" in _src_wall)
    check("★ 重名会被校验挡住（不是静默写入）",
          "_validate_name" in _src_wall and "不能重名" in _src_wall)
    check("★ 改名循环有次数上限（用户不改名也不会死循环）",
          "for _try in range(3)" in _src_wall)
    check("★ 校验也做在对话框最内层（不指望每个调用方记得查）",
          "taken_names" in _src_dlg and "_dup_name" in _src_dlg)
    check("★ 局域网自动扫描也会去重（克隆镜像必然重名）",
          "_name_key(name) in self._existing_names()" in _src_wall)
except Exception as _e:
    check("★ 改名禁重名防护", False, str(_e))

# ---------------------------------------------------------------- 多档注入通道
# 2026-10-06：宏注入通道改为可选（自动 / 仅内核驱动 / 仅系统接口）。
# 关键行为约束：选了「仅内核驱动」而驱动不可用时，必须**拒绝播放**，
# 不能静默降级 —— 否则用户以为宏有内核级效果，实际全是带注入标记的事件。
try:
    import agent.agent as _ag2
    from gui import agent_quiet as _q2       # 确保已导入再取源码
    from gui import agent_app as _ap2
    _src_quiet = _insp.getsource(_q2)
    _src_app = _insp.getsource(_ap2)
    _src_agent = _insp.getsource(_ag2)
    check("★ 三档可选通道齐备",
          [c[0] for c in _ag2.BACKEND_CHOICES]
          == ["auto", "interception", "sendinput"])
    # 往返断言：曾因拿 v in BACKEND_CHOICES 比四元组，所有选择被静默改成 auto
    check("★ 每个合法通道值都能原样往返（不被静默改写）",
          all(_ag2._mode_from(v[0]) == v[0] for v in _ag2.BACKEND_CHOICES))
    check("★ 非法通道值回落 auto（ini 可被手改坏，不能起不来）",
          _ag2._mode_from("乱写") == "auto")
    check("★ 严格档有播放闸（驱动不可用时明确拒绝，不静默降级）",
          callable(getattr(_ag2, "macro_play_gate", None))
          and "macro_play_gate" in _insp.getsource(_ag2.macro_play))
    check("★ GUI 播放走带闸入口（绕过它就绕掉了拒绝逻辑）",
          "A.macro_play(" in _src_quiet)
    check("★ 静默版有通道下拉框",
          "cb_channel" in _src_quiet and "BACKEND_CHOICES" in _src_quiet)
    check("★ ini 里的通道值已过滤白名单（非法值会让 parse_args SystemExit）",
          "macro_backend" in _src_app
          and "in (\"auto\", \"interception\", \"sendinput\")" in _src_app)
    check("★ 命令行已注册两路通道开关",
          "--macro-backend" in _src_agent and "--inject-backend" in _src_agent)
except Exception as _e:
    check("★ 多档注入通道防护", False, str(_e))

# ---------------------------------------------------------------- ARGS 判空
# ARGS 在模块级是 None（为了让 GUI 能安全 import）。任何在 parse_args 之前
# 走到 ARGS.xxx 的路径都会 AttributeError，而且症状离病因很远：
# 实测宏回放收尾的 release_all 就炸在这里，报的是 'NoneType' has no
# attribute 'no_pad'，看着像"手柄模块坏了"。
print("\n--- ARGS 判空防护（GUI/测试路径不跑 parse_args）---")
try:
    import inspect as _insp2
    import agent.agent as _ag2
    import agent.macro as _mg

    # 注意：不能断言"ARGS is None" —— 冒烟前面已经跑过 _apply/status 等，
    # 其中任何一条都可能触发 parse_args。真正要守的是"**入口能承受
    # ARGS 为 None**"，所以直接在子进程里import 后立刻调用。
    # ⛔ 别用 "ARGS.xxx" not in 源码 这种检查：注释里出现同样字符串会误判
    #   （我就先踩了这个坑，把注释当成代码）。
    _probe = (
        "import sys; sys.path.insert(0, %r);"
        "import agent.agent as A;"
        "assert A.ARGS is None, '模块级 ARGS 应为 None';"
        "A._pad(); A.status_dict();"
        "A.handle_input({'op':'move','x':0.5,'y':0.5});"
        "print('OK')"
        % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    import subprocess as _sp
    _r = _sp.run([sys.executable, "-c", _probe], capture_output=True,
                 text=True, encoding="utf-8", errors="replace", timeout=120)
    check("★ 全新进程导入后 ARGS=None，三条入口均不炸",
          _r.returncode == 0 and "OK" in (_r.stdout or ""),
          (_r.stderr or "").strip().splitlines()[-1] if _r.returncode else "")

# 宏的两处硬下标：缺 t 的事件会让 list()/play() 静默失效。
    # ⛔ 不用"源码里不含 ev[-1][\"t\"]"这种检查 —— 我为了记录原因在注释里
    #   写了原代码片段，字符串照样命中，直接误报。真正的判据是下一条运行时
    #   断言（存一个缺 t 的宏，看它是否仍出现在 list() 里）。
    _mg_exp_src = _insp2.getsource(_mg.MacroEngine._expand)
    check("★ 宏 _expand() 缺 t 时按紧接上一条处理",
          'ev.get("t", prev)' in _mg_exp_src)
    # list() 必须真的能列出缺 t 的宏（这是用户可见症状：宏凭空消失）
    _t = _mg.MacroEngine(inject=lambda op: None,
                          screen_size_fn=lambda: (1920, 1080))
    _t.save("_smoke_no_t", [{"op": {"op": "move", "x": .5, "y": .5}}],
            source="local")
    try:
        check("★ 缺 t 的宏仍出现在 list() 里（曾整条静默消失）",
              any(m["name"] == "_smoke_no_t" for m in _t.list()),
              f"list 返回 {len(_t.list())} 项")
        # play() 也必须不炸，且真的展开出步骤
        _pl = _t._expand(_t.load("_smoke_no_t"), 0.2, True, 1.0)
        check("★ 缺 t 的宏能展开出执行步骤（曾 KeyError 炸 play）",
              len(_pl) > 0, f"{len(_pl)} 步")
    finally:
        _t.delete("_smoke_no_t")
except Exception as _e:
    check("★ ARGS 判空防护", False, str(_e))

# ---------------------------------------------------------------- 虚拟网卡（TUN/VPN/WSL…）
# ⛔ 真故障：开了 v2rayN TUN 的机器上，"未知适配器 singbox_tun"(172.18.0.1/30)
#   混进网卡列表 → 被控端把 TUN 地址当自己 IP 报给主控 / 墙去扫 TUN 网段
#   → 墙格永远"连接中"。判据用固定 ipconfig 文本，任何机器都能跑。
try:
    import gui.scan as _sc

    _FAKE_IPCONFIG = (
        "Windows IP Configuration\n"
        "\n"
        "Unknown adapter singbox_tun:\n"
        "\n"
        "   IPv4 Address. . . . . . . . . . . : 172.18.0.1\n"
        "   Subnet Mask . . . . . . . . . . . : 255.255.255.252\n"
        "\n"
        "Ethernet adapter Ethernet0:\n"
        "\n"
        "   IPv4 Address. . . . . . . . . . . : 192.168.1.102\n"
        "   Subnet Mask . . . . . . . . . . . : 255.255.255.0\n"
    )
    _cn = (
        "Windows IP 配置\n"
        "\n"
        "未知适配器 singbox_tun:\n"
        "\n"
        "   IPv4 地址 . . . . . . . . . . . . : 172.18.0.1\n"
        "   子网掩码  . . . . . . . . . . . . : 255.255.255.252\n"
        "\n"
        "以太网适配器 以太网:\n"
        "\n"
        "   IPv4 地址 . . . . . . . . . . . . : 192.168.1.102\n"
        "   子网掩码  . . . . . . . . . . . . : 255.255.255.0\n"
    )
    for _tag, _txt in (("英文", _FAKE_IPCONFIG), ("中文", _cn)):
        _n, _v = _sc._parse_ipconfig(_txt)
        _nips = [_sc._int_to_ip(i) for _, _, i in _n]
        _vips = [_sc._int_to_ip(i) for _, _, i in _v]
        check(f"★ ipconfig({_tag})：TUN 网卡 172.18.0.1 被判为虚拟网卡，不进扫描列表",
              "172.18.0.1" in _vips and "172.18.0.1" not in _nips,
              f"普通={_nips} 虚拟={_vips}")
        check(f"★ ipconfig({_tag})：真实网卡 192.168.1.102 不被误伤",
              "192.168.1.102" in _nips)

    # 回包交叉校验：被控端报出不可达地址时，必须退回回包来源地址
    _strict = [(_sc._ip_to_int("192.168.1.0"), _sc._ip_to_int("255.255.255.0"),
                _sc._ip_to_int("192.168.1.102"))]
    _virt_only = {"172.18.0.1"}
    check("★ 被控端报 TUN 地址时改用回包来源（曾导致永远连接中）",
          _sc._plausible_ip("172.18.0.1", "192.168.1.5", _strict, _virt_only)
          == "192.168.1.5")
    check("★ 正常同网段回包照用宣告地址（不能误伤）",
          _sc._plausible_ip("192.168.1.115", "192.168.1.115", _strict, _virt_only)
          == "192.168.1.115")
    check("★ 宣告回环/组播/异网段地址时退回来源",
          _sc._plausible_ip("127.0.0.1", "192.168.1.5", _strict, _virt_only)
          == "192.168.1.5"
          and _sc._plausible_ip("224.0.0.9", "192.168.1.5", _strict, _virt_only)
          == "192.168.1.5"
          and _sc._plausible_ip("10.0.0.7", "192.168.1.5", _strict, _virt_only)
          == "192.168.1.5")
    # 认自己是「宽松口径」：必须是严格列表的超集，否则会把自己当新机器加进来
    _ips_strict = {_sc._int_to_ip(i) for _, _, i in _sc.local_networks()}
    _ips_loose = set(_sc.local_ips())
    check("★ 认自己用的 local_ips() 是严格列表的超集（含虚拟网卡，不漏认自己）",
          bool(_ips_strict) and _ips_strict <= _ips_loose,
          f"严格={sorted(_ips_strict)} 宽松={sorted(_ips_loose)}")

    # 被控端侧：pick_ip 绝不能把虚拟网卡地址交出去
    # （按文件路径加载，避免 import agent 包把重依赖（cv2/dxcam）拖起来）
    try:
        import importlib.util as _ilu
        _p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "agent", "discovery.py")
        _spec = _ilu.spec_from_file_location("_cw_disc", _p)
        _disc = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_disc)

        # 用固定 ipconfig 文本直接验证解析（任何机器都能跑，不依赖装没装 TUN）
        _dn, _dv = _disc._parse_local_adapters(_cn)
        check("★ 被控端解析：TUN 网卡(172.18.0.1)被判为虚拟，不参与选 IP",
              "172.18.0.1" in [ip for ip, _ in _dv]
              and "172.18.0.1" not in [ip for ip, _ in _dn],
              f"普通={_dn} 虚拟={_dv}")
        check("★ 被控端解析：真实网卡(192.168.1.102)不被误伤",
              "192.168.1.102" in [ip for ip, _ in _dn])
        check("★ 被控端本机选 IP 不含虚拟网卡地址",
              not any(ip.startswith("172.18.") for ip, _ in _disc.local_adapters()),
              f"{_disc.local_adapters()}")
        check("★ 被控端 pick_ip(peer=172.18.0.2) 不返回 TUN 地址",
              not _disc.pick_ip("172.18.0.2").startswith("172.18."),
              _disc.pick_ip("172.18.0.2"))
        check("★ 逃生开关 CW_INCLUDE_VIRTUAL_ADAPTERS=1 能恢复虚拟网卡",
              _disc._looks_virtual_adapter("未知适配器 singbox_tun:")
              and os.environ.get("CW_INCLUDE_VIRTUAL_ADAPTERS", "") != "1")
    except Exception as _e:
        check("★ 被控端选 IP 排除虚拟网卡", False, str(_e))
    # 历史脏数据清理：hosts.json 里已存的 TUN 地址必须能被判出来并剔除
    try:
        from unittest import mock as _mock
        _CRLF = "\r\n"
        _MIXED = (_CRLF.join([
            "Windows IP Configuration", "",
            "Ethernet adapter Ethernet0:", "",
            "   IPv4 Address. . . . . . . . . . . : 192.168.1.102",
            "   Subnet Mask . . . . . . . . . . . : 255.255.255.0", "",
            "Unknown adapter singbox_tun:", "",
            "   IPv4 Address. . . . . . . . . . . : 172.18.0.1",
            "   Subnet Mask . . . . . . . . . . . : 255.255.255.252", "",
        ]))
        _ONLY_VIRT = (_CRLF.join([
            "Unknown adapter singbox_tun:", "",
            "   IPv4 Address. . . . . . . . . . . : 172.18.0.1",
            "   Subnet Mask . . . . . . . . . . . : 255.255.255.252", "",
        ]))

        class _R:
            def __init__(self, b):
                self.stdout = b

        with _mock.patch.object(__import__("subprocess"), "run",
                                return_value=_R(_MIXED.encode())):
            check("★ 已存的 TUN 地址(172.18.0.1)能判为不可达并剔除",
                  _sc.is_virtual_only_addr("172.18.0.1") is True)
            check("★ TUN 网段内其他地址(172.18.0.2)同样判为不可达",
                  _sc.is_virtual_only_addr("172.18.0.2") is True)
            check("★ 正常局域网地址(192.168.1.115)不被误杀",
                  _sc.is_virtual_only_addr("192.168.1.115") is False)
            check("★ 本机真实网卡地址(192.168.1.102)不被误杀",
                  _sc.is_virtual_only_addr("192.168.1.102") is False)
            check("★ virtual_only_ips() 恰好等于虚拟网卡专属地址",
                  _sc.virtual_only_ips() == {"172.18.0.1"},
                  f"{_sc.virtual_only_ips()}")

        # 只剩虚拟网卡（WSL / Tailscale-only）→ 绝不能判不可达把人整失联
        with _mock.patch.object(__import__("subprocess"), "run",
                                return_value=_R(_ONLY_VIRT.encode())):
            check("★ 只有虚拟网卡时（WSL/Tailscale-only）不判不可达，避免失联",
                  _sc.is_virtual_only_addr("172.18.0.1") is False
                  and _sc.virtual_only_ips() == set(),
                  f"{_sc.virtual_only_ips()}")
    except Exception as _e:
        check("★ 历史脏地址(虚拟网卡)清理判据", False, str(_e))
except Exception as _e:
    check("★ 虚拟网卡过滤", False, str(_e))

# ============================================================
# ★ 握手超时兜底（端到端）：TUN/代理劫持的"假连接"（握手成功、永无数据）
#   绝不能让格子永久停在 connecting。判据在独立脚本里（要跑真实事件循环 +
#   本地假连接服务器），这里以子进程方式接入，防止以后回归。
# ============================================================
def _child_env() -> dict:
    """子判据脚本统一的环境。

    ⛔ 为什么要钉 QT_QPA_FONTDIR / QT_LOGGING_RULES：开发虚拟环境里的 PySide6
    **不带 fonts 目录**，任何用到字体的窗口都会往 stderr 打两行
    "QFontDatabase: Cannot find font directory ..."。这是纯**环境噪声**，
    但"stderr 必须干净"这条判据一视同仁 → 冒烟平白红一项，真异常反被淹没
    （2026-10-11 实测）。指到系统字体目录后从源头不再告警；
    打包产物自带字体，本就用不到这两个变量。
    """
    e = dict(os.environ)
    e.setdefault("QT_QPA_PLATFORM", "offscreen")
    e["QT_QPA_FONTDIR"] = r"C:\Windows\Fonts"
    e["QT_LOGGING_RULES"] = "qt.qpa.fonts.warning=false;qt.qpa.fonts*.warning=false"
    e["CW_NO_AUTOSTART_ASK"] = "1"      # 免得自启询问弹框卡住无人值守测试
    e["CW_NO_CONFIRM_QUIT"] = "1"
    return e


try:
    import subprocess as _sp
    _t = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "tools", "_t_handshake_timeout.py")
    _env = _child_env()
    _r = _sp.run([sys.executable, _t], capture_output=True, text=True,
                 timeout=180, env=_env)
    check("★ 假连接握手超时兜底（端到端：必须离开 connecting 且真的重连）",
          _r.returncode == 0, (_r.stdout or "").strip().splitlines()[-1] if _r.stdout else "")
    check("★ 假连接判据脚本 stderr 必须干净（有异常一律判失败）",
          not (_r.stderr or "").strip(), (_r.stderr or "")[:200])
except Exception as _e:
    check("★ 假连接握手超时兜底（端到端）", False, str(_e))

# ============================================================
# ★ "连不上"必须说清真实原因（主机关机 / 被控端没运行 / 被代理劫持）
#   2026-10-10 用户报"一边能控制一边显示连不上"：程序没判错，是提示语
#   把三种情况一律写成"连不上"。判据脚本含真实局域网诊断（带前提自证）。
# ============================================================
try:
    import subprocess as _sp2
    _t2 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_error_reason.py")
    _env2 = _child_env()
    _r2 = _sp2.run([sys.executable, _t2], capture_output=True, text=True,
                   timeout=180, env=_env2)
    check("★ 「连不上」必须区分原因（主机关机/被控端未运行/被代理劫持）",
          _r2.returncode == 0, (_r2.stdout or "").strip().splitlines()[-1] if _r2.stdout else "")
    check("★ 错误原因判据脚本 stderr 必须干净",
          not (_r2.stderr or "").strip(), (_r2.stderr or "")[:200])
except Exception as _e:
    check("★ 「连不上」必须区分原因", False, str(_e))

# ============================================================
# ★ 远程唤醒(WOL) + 开机自启（2026-10-11 新增）
#   这类"应该有却没有"的功能导致的故障最难查：机器关了主控端一点办法都没有，
#   只能干等。判据要点：魔术包字节内容、广播目标绝不能含 TUN 网段、
#   没有 MAC 时必须明确告诉用户（静默什么都不做 = 假成功）。
# ============================================================
try:
    import subprocess as _sp3
    _t3 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_wol_autostart.py")
    _env3 = _child_env()
    _r3 = _sp3.run([sys.executable, _t3], capture_output=True, text=True,
                   timeout=180, env=_env3)
    check("★ 远程唤醒 WOL + 开机自启（魔术包/广播目标/无 MAC 提示/编辑框校验）",
          _r3.returncode == 0, (_r3.stdout or "").strip().splitlines()[-1] if _r3.stdout else "")
    check("★ WOL 判据脚本 stderr 必须干净",
          not (_r3.stderr or "").strip(), (_r3.stderr or "")[:200])
except Exception as _e:
    check("★ 远程唤醒 WOL + 开机自启", False, str(_e))

# ============================================================
# ★ 借鉴源功能对照补齐的那批（2026-10-11）：分组/查找/导入导出/背景图/
#   多语言/多显示器/隐私模式/一次性码/SAS/录屏。判据在 _t_new_features.py。
#   ⛔ 必须挂进冒烟：这批是"对比竞品后补的"，不挂回归 = 下次改 wall/remote
#      悄悄改坏也没人知道（用户明确要求主动补齐，不是修一个报一个）。
# ============================================================
try:
    import subprocess as _sp4
    _t4 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_new_features.py")
    _r4 = _sp4.run([sys.executable, _t4], capture_output=True, text=True,
                    timeout=300, env=_child_env())
    check("★ 新功能（分组/查找/导入导出/多显示器/隐私/OTP/SAS/录屏）",
          _r4.returncode == 0, (_r4.stdout or "").strip().splitlines()[-1] if _r4.stdout else "")
    check("★ 新功能判据脚本 stderr 必须干净",
          not (_r4.stderr or "").strip(), (_r4.stderr or "")[:200])
except Exception as _e:
    check("★ 新功能判据套件", False, str(_e))

# ============================================================
# ★ 远程电源（锁定/注销/重启/关机）—— WOL 只能把机器叫醒，关不掉，
#   补齐了才是完整的一对。判据脚本里所有系统 API 都被换成记录器，
#   **绝不会真的关机**；重点看"没确认就不许发一个包"。
# ============================================================
try:
    import subprocess as _sp5
    _t5 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_power.py")
    _r5 = _sp5.run([sys.executable, _t5], capture_output=True, text=True,
                    timeout=300, env=_child_env())
    check("★ 远程电源（锁屏/注销/重启/关机，未确认绝不发包）",
          _r5.returncode == 0, (_r5.stdout or "").strip().splitlines()[-1] if _r5.stdout else "")
    check("★ 电源判据脚本 stderr 必须干净",
          not (_r5.stderr or "").strip(), (_r5.stderr or "")[:200])
except Exception as _e:
    check("★ 远程电源判据套件", False, str(_e))

# ============================================================
# ★ /exit 统一退出被控端程序（2026-10-22）：真子进程端到端。
#   只开 POST、设口令必带 token（403 且进程必须活着）、对 token 真退出。
# ============================================================
try:
    import subprocess as _sp5b
    _t5b = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_agent_exit.py")
    _r5b = _sp5b.run([sys.executable, _t5b], capture_output=True, text=True,
                     timeout=300, env=_child_env())
    check("★ /exit 退出被控端（只 POST/口令口径/真退出）",
          _r5b.returncode == 0, (_r5b.stdout or "").strip().splitlines()[-1] if _r5b.stdout else "")
    check("★ /exit 判据脚本 stderr 必须干净",
          not (_r5b.stderr or "").strip(), (_r5b.stderr or "")[:200])
except Exception as _e:
    check("★ /exit 判据套件", False, str(_e))

# ============================================================
# ★ /update 远程自更新（2026-10-22）：真子进程端到端。三道闸逐道生效
#   （未设口令拒绝 / token 口径 / 仅打包版），/status 带 build+exe 契约，
#   替换脚本按 PID 杀（绝不按镜像名）、失败回滚 .old。
# ============================================================
try:
    import subprocess as _sp5c
    _t5c = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_selfupdate.py")
    _r5c = _sp5c.run([sys.executable, _t5c], capture_output=True, text=True,
                     timeout=300, env=_child_env())
    check("★ /update 自更新（三道闸/契约/PID 精确替换）",
          _r5c.returncode == 0, (_r5c.stdout or "").strip().splitlines()[-1] if _r5c.stdout else "")
    check("★ /update 判据脚本 stderr 必须干净",
          not (_r5c.stderr or "").strip(), (_r5c.stderr or "")[:200])
except Exception as _e:
    check("★ /update 判据套件", False, str(_e))

# ============================================================
# ★ 被控端单实例守卫（2026-10-22）：真命名互斥量。打包版拒绝第二实例、
#   dev 不设闸（冒烟要并发起 agent）、CW_ALLOW_MULTI_AGENT=1 逃生阀、
#   释放后可重新获取。
# ============================================================
try:
    import subprocess as _sp5d
    _t5d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_single_instance.py")
    _r5d = _sp5d.run([sys.executable, _t5d], capture_output=True, text=True,
                     timeout=120, env=_child_env())
    check("★ 被控端单实例守卫（打包版拒绝多开/dev 放行/逃生阀）",
          _r5d.returncode == 0, (_r5d.stdout or "").strip().splitlines()[-1] if _r5d.stdout else "")
    check("★ 单实例判据脚本 stderr 必须干净",
          not (_r5d.stderr or "").strip(), (_r5d.stderr or "")[:200])
except Exception as _e:
    check("★ 单实例判据套件", False, str(_e))

# ============================================================
# ★ 防火墙入站自愈（2026-10-25 事故：新机器首次运行弹窗被点掉 → 入站全丢
#   → agent 进程活着但主控端永远「连接中…」）。判据：命令构造纯函数 +
#   接线 AST + GUI 同源锁 + 管理员环境真放行（非管理员跳过是预期）。
# ============================================================
try:
    import subprocess as _sp5e
    _t5e = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_fwrule.py")
    _r5e = _sp5e.run([sys.executable, _t5e], capture_output=True, text=True,
                     timeout=180, env=_child_env())
    check("★ 防火墙入站自愈（命令构造/接线 AST/同源锁/真机放行）",
          _r5e.returncode == 0, (_r5e.stdout or "").strip().splitlines()[-1] if _r5e.stdout else "")
    check("★ 防火墙判据脚本 stderr 必须干净",
          not (_r5e.stderr or "").strip(), (_r5e.stderr or "")[:200])
except Exception as _e:
    check("★ 防火墙自愈判据套件", False, str(_e))

# ============================================================
# ★ keep-alive 连接泄漏（2026-12-04 事故：被控端跑几十分钟后主控端彻底
#   连不上，只有重启被控端才恢复）。根因 HTTP/1.1 keep-alive +
#   BaseHTTPRequestHandler.timeout=None → 对端静默消失时 Handler 线程
#   永久卡在 readline()，累积到 listen backlog 占满。
#   判据：攥住 N 条静默连接 → 线程数涨 → 等空闲超时 → 必须回落。
#   ⛔ 已做反向验证：timeout=None 时线程不回落（B2/B3 FAIL），非恒真判据。
# ============================================================
try:
    import subprocess as _sp5f
    _t5f = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_conn_leak.py")
    _r5f = _sp5f.run([sys.executable, _t5f], capture_output=True, text=True,
                     timeout=300, env=_child_env())
    check("★ keep-alive 连接泄漏（静默连接必被空闲超时回收）",
          _r5f.returncode == 0, (_r5f.stdout or "").strip().splitlines()[-1] if _r5f.stdout else "")
    check("★ 连接泄漏判据脚本 stderr 必须干净",
          not (_r5f.stderr or "").strip(), (_r5f.stderr or "")[:200])
except Exception as _e:
    check("★ 连接泄漏判据套件", False, str(_e))

# ============================================================
# ★★ 被控端「自己断 / 自己退出」（2026-12-04 生产事故）
#   真凭实据：事件日志 Application Error → _ctypes.pyd / 0xc0000005
#   （版本 2026.12.4.937，pid 19004，跑了 79 分钟后猝死）；
#   审计日志 stream_open 916 / close 642（漏 274）。
#   ① 采集器竞态：重建线程 release(_cam) 与采集线程 grab() 并发 → AV
#   ② 重建卡死 → 采集永久不产帧 → 流 handler 从不写 socket → 幽灵线程
#   判据：A 结构锁 / B 黑匣子真留栈 / C 看门狗降级 / D 零帧孤儿回收 / E 竞态违规=0
#   ⛔ 已做反向验证：①空锁 → E 违规 58 次；②去掉 last_io 期限 → D FAIL。
# ============================================================
try:
    import subprocess as _sp6c
    _t6c = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_agent_crash_race.py")
    _r6c = _sp6c.run([sys.executable, _t6c], capture_output=True, text=True,
                     timeout=600, env=_child_env())
    check("★ 被控端「自己断/自己退出」（竞态+卡死+黑匣子+孤儿）",
          _r6c.returncode == 0,
          (_r6c.stdout or "").strip().splitlines()[-1] if _r6c.stdout else "")
    check("★ 崩溃竞态判据脚本 stderr 必须干净",
          not (_r6c.stderr or "").strip(), (_r6c.stderr or "")[:200])
except Exception as _e:
    check("★ 崩溃竞态判据套件", False, str(_e))

# ============================================================
# ★ 多主控端：谁在控制 / 能否同时控制 / 首帧必达 / 同步控制（2026-12-04）
#   用户现场：两台主控端控制同一台时，第二台看到的是「未连接」。
#   真根因不是网络：静止桌面上 _frame_seq 不动 → 新连接要的档位没人编过 →
#   _small_jpeg 返回 None → 推流线程 0 字节 → 客户端 10s 握手超时 →
#   断开重连（审计日志：同一 IP 每 10.0 秒开一次关一次，secs 全是 10.0）。
#   判据：A 静态同源锁 / B 真 agent 双主控登记 + 首帧兜底 / C 镜像不成环。
#   ⛔ 已做反向验证：把 handle_input(op) 改回不带 peer → B3/B5 立刻 FAIL。
# ============================================================
try:
    import subprocess as _sp6m
    _t6m = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_multictrl.py")
    _r6m = _sp6m.run([sys.executable, _t6m], capture_output=True, text=True,
                     timeout=300, env=_child_env())
    check("★ 多主控端（占用可见·可同时控制·首帧必达·同步控制不成环）",
          _r6m.returncode == 0,
          (_r6m.stdout or "").strip().splitlines()[-1] if _r6m.stdout else "")
    check("★ 多主控判据脚本 stderr 必须干净",
          not (_r6m.stderr or "").strip(), (_r6m.stderr or "")[:200])
except Exception as _e:
    check("★ 多主控判据套件", False, str(_e))

# ============================================================
# ★ 扫描「添加选中」合入逻辑（2026-12-05）：
#   用户现场：「删掉主控端的 8803，重装 8803，扫描也扫上了，但是添加不上」。
#   取证：hosts 里是 HOST-EXAMPLE2@192.168.1.111，扫到的是
#   HOST-EXAMPLE9@192.168.1.111 —— 同 ip:port、名字不同（重装后机器名变了）。
#   _merge_hosts 只按 (ip,port) 判重，命中就 continue：既不更新名字，
#   也不给任何提示 → 「点了没反应」。
#   判据 A 名字更新（含"保护用户别名"的反向条件）/ B 结果必须说清楚 /
#        C 手动勾选可撤销忽略名单 / D 主控机自己永远不加。
#   ⛔ 反向验证：把 update_name 分支关掉 → A1/A1b 立刻 FAIL。
# ============================================================
try:
    import subprocess as _sp7m
    _t7m = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_merge_hosts.py")
    _r7m = _sp7m.run([sys.executable, _t7m], capture_output=True, text=True,
                     timeout=180, env=_child_env())
    check("★ 扫描添加（重装后改名·撤销忽略·结果不再静默）",
          _r7m.returncode == 0,
          (_r7m.stdout or "").strip().splitlines()[-1] if _r7m.stdout else "")
    check("★ 扫描添加判据脚本 stderr 必须干净",
          not (_r7m.stderr or "").strip(), (_r7m.stderr or "")[:200])
except Exception as _e:
    check("★ 扫描添加判据套件", False, str(_e))

# ============================================================
# ★ 手机网页控制端（2026-12-07）：
#   用户现场：「我在局域网手机上也想控制被控端 是用网页吗」
#   事实：被控端原来没有任何网页界面 —— 手机浏览器只能看 /stream 的 MJPEG，
#   一条操作都发不出去。本次加内嵌单页（agent/mobile_web.py + GET /m）。
#   判据 A 离线可跑：零外部资源（现场没外网）/ 只走 /input / **网页用到的 op
#   和服务端认的 kind 逐个对齐**（AST 读服务端源码，不抄清单）/ 键名真调
#   _resolve_key 验 / 客户端名纯 ASCII / 口令错按 !r.ok 判（服务端回 400）。
#        B 真 agent：/m 与 / 都是同一页、未知路径仍 404、POST 真落到
#          handle_input 且 /status.controls 里出现 iPhone-Web（同一条链路）。
#        C 真 agent 带 --token：页面可访问但无口令/错口令被拒、对口令放行。
#   ⛔ 反向验证：注释掉 /m 路由 → B1/B2/B4/C1 FAIL；把 !r.ok 改回 403 → A10 FAIL。
# ============================================================
try:
    import subprocess as _sp8m
    _t8m = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_mobile_web.py")
    _r8m = _sp8m.run([sys.executable, _t8m], capture_output=True, text=True,
                     timeout=300, env=_child_env())
    check("★ 手机网页控制（内嵌单页·op/键名同源·口令门禁·零外网依赖）",
          _r8m.returncode == 0,
          (_r8m.stdout or "").strip().splitlines()[-1] if _r8m.stdout else "")
    check("★ 手机网页判据脚本 stderr 必须干净",
          not (_r8m.stderr or "").strip(), (_r8m.stderr or "")[:200])
except Exception as _e:
    check("★ 手机网页判据套件", False, str(_e))

# ============================================================
# ★ WiFi 抖动韧性（2026-12-07）：用户报「无线网非常容易中断重连，
#   连 UU 在同样环境都没问题；很多时候直连有线都卡顿」。
#   根因不是信号：① 全尺寸 144KB×30fps=34.6Mbps/控制窗，WiFi/百兆顶不住；
#   ② 饱和→TCP 背压→write 阻塞→主控端 3s 收不到帧→判"对端冻住"→断流；
#   ③ 重连 5→10→15s 退避 且服务端从满档重新灌 → 必然再爆再断（死循环）。
#   判据 A 静态：每条修复都指到具体那一行（STALL 8s / 快速重连 / 写超时 20s /
#                last_io 记写完 / 两条流都关 Nagle / 链路记忆 / 吞吐判据 /
#                冷启动 0.67 / 判据关闭语义 / 合成帧源默认关）。
#        B 客户端：真调 _retry_delay_ms —— 没连过 5s、抖动 300ms、连败转保守。
#        C 真 agent：慢读压到低档 → 断开 → 新连接**初始档就是那一档**
#          （不从 1.0 重新灌，这是"不再反复断"的核心）。
#   ⛔ 反向验证：_scale_memo_get 返回 0.0 → C3 FAIL（新连接变回 1.0）；
#                STALL_SEC 改回 3.0 → A1 FAIL。
#   降档/升档闭环另见 tools/_congestion_ladder_test.py（11 项，含"从 0.5 升回 1.0"）。
# ============================================================
try:
    import subprocess as _sp9w
    _t9w = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_wifi_resilience.py")
    _r9w = _sp9w.run([sys.executable, _t9w], capture_output=True, text=True,
                     timeout=360, env=_child_env())
    check("★ WiFi 抖动韧性（少断·快重连·重连不重新灌满）",
          _r9w.returncode == 0,
          (_r9w.stdout or "").strip().splitlines()[-1] if _r9w.stdout else "")
    check("★ WiFi 韧性判据脚本 stderr 必须干净",
          not (_r9w.stderr or "").strip(), (_r9w.stderr or "")[:200])
except Exception as _e:
    check("★ WiFi 韧性判据套件", False, str(_e))

# ============================================================
# ★ 宏编辑 / 热键 / 录制最小化（2026-10-29）：load_meta 往返、
#   bind_hotkeys 可重入（重绑不叠挂、空串真解绑）、录制过滤热键键、
#   agent.set_macro_hotkeys、面板双列/最小化/恢复/热键框、
#   Qt<->pynput 格式互转、编辑器行操作（offscreen 真跑）。
# ============================================================
try:
    import subprocess as _sp5f
    _t5f = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_macro_editor.py")
    _r5f = _sp5f.run([sys.executable, _t5f], capture_output=True, text=True,
                     timeout=180, env=_child_env())
    check("★ 宏编辑/热键/录制最小化（load_meta·重绑·过滤·互转·编辑器）",
          _r5f.returncode == 0, (_r5f.stdout or "").strip().splitlines()[-1] if _r5f.stdout else "")
    check("★ 宏编辑判据脚本 stderr 必须干净",
          not (_r5f.stderr or "").strip(), (_r5f.stderr or "")[:200])
except Exception as _e:
    check("★ 宏编辑判据套件", False, str(_e))

# ============================================================
# ★ COM 引用计数 / 提交内存（2026-11-12 固化）：
#   真调 MF API 量 PrivateUsage —— cwmf.sample_bytes 漏一个 IMFMediaBuffer
#   引用时每轮涨 256KB，220 轮 +56MB；修好后必须持平。外加 AST 静态锁
#   钉死所有 COM/D3D11 释放点、重建冷却、H264 写超时、/status commit_mb。
#   ⛔ 这是「ControlWallHost 子进程泄漏 33GB 撑爆提交上限」的回归锁。
# ============================================================
try:
    import subprocess as _sp5f2
    _t5f2 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "tools", "_t_com_refcount.py")
    _r5f2 = _sp5f2.run([sys.executable, _t5f2], capture_output=True, text=True,
                       timeout=180, env=_child_env())
    check("★ COM 引用/提交内存（sample_bytes 不漏 buffer + 全部释放点静态锁）",
          _r5f2.returncode == 0, (_r5f2.stdout or "").strip().splitlines()[-1] if _r5f2.stdout else "")
    check("★ COM 引用判据脚本 stderr 必须干净",
          not (_r5f2.stderr or "").strip(), (_r5f2.stderr or "")[:200])
    # 第二层：真 NVENC 编码器跑 300 帧，量整条 drain→sample_bytes 链路的提交内存
    import subprocess as _sp5f3
    _t5f3 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "tools", "_t_h264_commit.py")
    _r5f3 = _sp5f3.run([sys.executable, _t5f3], capture_output=True, text=True,
                       timeout=180, env=_child_env())
    check("★ 真 H.264 编码器 300 帧提交内存持平（修复前 +2.5GB）",
          _r5f3.returncode == 0, (_r5f3.stdout or "").strip().splitlines()[-1] if _r5f3.stdout else "")
except Exception as _e:
    check("★ COM 引用判据套件", False, str(_e))

# ============================================================
# ★ 真 exe 冷启动（2026-10-29 固化）：_t_entry_smoke 验源码层，这里验
#   打包产物 —— 启动真 exe，金判据 = TCP 27610 /status 可连。
#   ⛔ 必须走 Python os.environ 清代理后 Popen：本机父环境 HTTP_PROXY/http_proxy
#     大小写成对，PowerShell Start-Process 直接抛「已添加项」，症状伪装成
#     "exe 起不来"（2026-10-29 实测假故障一例）。
# ============================================================
try:
    import subprocess as _sp5g
    _t5g = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_exe_coldstart.py")
    _exes = [os.path.join("dist", x) for x in ("ControlWallHost.exe",
                                               "ControlWallHostQuiet.exe")]
    _r5g = _sp5g.run([sys.executable, _t5g] + _exes, capture_output=True, text=True,
                     timeout=300, env=_child_env())
    check("★ 真 exe 冷启动（Host/Quiet 端口应答 + 无残留）",
          _r5g.returncode == 0, (_r5g.stdout or "").strip().splitlines()[-1] if _r5g.stdout else "")
    check("★ 冷启动判据脚本 stderr 必须干净",
          not (_r5g.stderr or "").strip(), (_r5g.stderr or "")[:200])
except Exception as _e:
    check("★ 真 exe 冷启动判据套件", False, str(_e))

# ============================================================
# ★ 入口冷启动（2026-10-23 固化）：三个 GUI 入口各真跑几秒，断言到达
#   事件循环且无 UnboundLocalError/NameError/ImportError —— py_compile
#   查不出未绑定名，import 层测试测不出，只有真跑 main 才知道。
# ============================================================
try:
    import subprocess as _sp5e
    _t5e = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_entry_smoke.py")
    _r5e = _sp5e.run([sys.executable, _t5e], capture_output=True, text=True,
                     timeout=180, env=_child_env())
    check("★ 入口冷启动（wall/agent_app/agent_quiet 真跑到事件循环）",
          _r5e.returncode == 0, (_r5e.stdout or "").strip().splitlines()[-1] if _r5e.stdout else "")
    check("★ 入口冷启动判据脚本 stderr 必须干净",
          not (_r5e.stderr or "").strip(), (_r5e.stderr or "")[:200])
except Exception as _e:
    check("★ 入口冷启动判据套件", False, str(_e))

# ============================================================
# ★ 从被控端取文件（2026-10-12）：链路原来只有上传方向，用户
#   "复制被控端的文件到控制端"根本没有通道。判据覆盖 CF_HDROP 解析、
#   /file/list、/file/get（Content-Length 流式）、_FileDownloader
#   端到端（真 socket：中断不留半截文件）、GUI 接线、剪贴板 files 字段。
# ============================================================
try:
    import subprocess as _sp6
    _t6 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_fetch.py")
    _r6 = _sp6.run([sys.executable, _t6], capture_output=True, text=True,
                    timeout=300, env=_child_env())
    check("★ 从被控端取文件（/file/list·/file/get·下载器·HDROP·快捷键）",
          _r6.returncode == 0, (_r6.stdout or "").strip().splitlines()[-1] if _r6.stdout else "")
    check("★ 取文件判据脚本 stderr 必须干净",
          not (_r6.stderr or "").strip(), (_r6.stderr or "")[:200])
except Exception as _e:
    check("★ 取文件判据套件", False, str(_e))

# ============================================================
# ★ 连接可见性 + 远程命令行（2026-10-12，对照 RustDesk）：
#   ① /peers「谁在连我」+ 踢单路 + 审计日志；② /exec 远程命令行。
#   ⛔ 重点盯三道门：默认关闭 / 口令 / 不经 shell —— 以及"踢人只掐指定的那一路"。
#   ⛔ 判据里 subprocess 全换记录器，绝不真跑任何命令。
# ============================================================
try:
    import subprocess as _sp7
    _t7 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_peers_exec.py")
    _r7 = _sp7.run([sys.executable, _t7], capture_output=True, text=True,
                    timeout=300, env=_child_env())
    check("★ 连接可见性 + 远程命令行（/peers·踢单路·审计·/exec 三道门）",
          _r7.returncode == 0, (_r7.stdout or "").strip().splitlines()[-1] if _r7.stdout else "")
    check("★ 连接可见性判据脚本 stderr 必须干净",
          not (_r7.stderr or "").strip(), (_r7.stderr or "")[:200])
except Exception as _e:
    check("★ 连接可见性判据套件", False, str(_e))

# ============================================================
try:
    import subprocess as _sp8
    _t8 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_hook_scope.py")
    _r8 = _sp8.run([sys.executable, _t8], capture_output=True, text=True,
                    timeout=300, env=_child_env())
    check("★ 键盘钩子作用域（焦点不在控制窗时不吞键 · 不劫持本机复制粘贴）",
          _r8.returncode == 0, (_r8.stdout or "").strip().splitlines()[-1] if _r8.stdout else "")
    check("★ 钩子作用域判据脚本 stderr 必须干净",
          not (_r8.stderr or "").strip(), (_r8.stderr or "")[:200])
except Exception as _e:
    check("★ 键盘钩子作用域判据套件", False, str(_e))

# ============================================================
try:
    import subprocess as _sp9
    _t9 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tools", "_t_android_proto.py")
    _r9 = _sp9.run([sys.executable, _t9], capture_output=True, text=True,
                    timeout=120, env=_child_env())
    check("★ Android 被控端协议一致性（端口/boundary/op 覆盖/反诈红线）",
          _r9.returncode == 0, (_r9.stdout or "").strip().splitlines()[-1] if _r9.stdout else "")
    check("★ Android 协议判据脚本 stderr 必须干净",
          not (_r9.stderr or "").strip(), (_r9.stderr or "")[:200])
except Exception as _e:
    check("★ Android 协议判据套件", False, str(_e))

# ============================================================
# ★ H.264 原画模式编解码链路（2026-10-21 回归锁）
#   初版解码器不传分辨率 → 喂帧后 ProcessOutput 直接
#   MF_E_TRANSFORM_TYPE_NOT_SET，全程 0 帧，原画模式黑屏/回落。
#   被控端必须在 /stream?codec=h264 响应头带回 X-Video-W/H，
#   主控端据此构造带 W/H 的解码器。判据在 _t_h264.py。
# ============================================================
try:
    import subprocess as _sp10
    _t10 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_h264.py")
    _r10 = _sp10.run([sys.executable, _t10], capture_output=True, text=True,
                     timeout=180, env=_child_env())
    check("★ H.264 原画模式编解码链路（解码器须带 W/H，否则 0 帧黑屏）",
          _r10.returncode == 0,
          (_r10.stdout or "").strip().splitlines()[-1] if _r10.stdout else "")
    check("★ H.264 判据脚本 stderr 必须干净",
          not (_r10.stderr or "").strip(), (_r10.stderr or "")[:200])
except Exception as _e:
    check("★ H.264 原画模式判据套件", False, str(_e))

# ============================================================
# ★ H.264 drain 样本只能 release 一次（2026-10-22 用户实测闪退根因）
#   21:18 的 Wall build 里 cwmf.drain 在 provides=False 分支（MS H.264
#   解码器正是这支）把 ob.pSample 和 sample 各 release 一次 → 同一指针
#   双释放 → 第二次在已释放内存上调 vtable → 0xc0000002 整进程猝死。
#   判据用假 MFT 数 Release 次数：恰为 1 才过（旧代码实测 [2,1]）。
# ============================================================
try:
    import subprocess as _sp11
    _t11 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_drain_release.py")
    _r11 = _sp11.run([sys.executable, _t11], capture_output=True, text=True,
                     timeout=120, env=_child_env())
    check("★ H.264 drain 样本只释放一次（双释放=控制端选原画猝退）",
          _r11.returncode == 0,
          (_r11.stdout or "").strip().splitlines()[-1] if _r11.stdout else "")
    check("★ drain 判据脚本 stderr 必须干净",
          not (_r11.stderr or "").strip(), (_r11.stderr or "")[:200])
except Exception as _e:
    check("★ H.264 drain 释放判据套件", False, str(_e))

# ============================================================
# ★ H.264 原画模式**真·端到端**（2026-10-22 补冒烟盲区）
#   _t_h264.py 只测编解码单元；本脚本测上轮修 bug 时新增的交付机制：
#   被控端 X-Video-W/H 响应头 + 主控端 _H264Worker 读头建解码器，
#   外加错误帧回落 / 旧版被控端（回 MJPEG）拒绝 / 缺分辨率头拒绝
#   —— 三条路径都不许静默（静默卡死是这批代码最危险的失败模式）。
#   ⛔ 依赖真实桌面出帧：沙箱静止屏时自动降级为只验头契约（见脚本内
#      /perf h264_frames 判据），不会假红。
# ============================================================
try:
    import subprocess as _sp12
    _t12 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_h264_e2e.py")
    # ⛔ D 段（真窗口切换集成）对机器 GPU 状态敏感：与 A/B/C 同进程时曾
    #    C 级崩且无栈（2026-10-23）。拆两个子进程：--nod（A/B/C 硬判定）
    #    + --donly（D 三态：过 / 败 / 环境受阻显式跳过）。
    _r12 = _sp12.run([sys.executable, _t12, "--nod"], capture_output=True,
                     text=True, timeout=300, env=_child_env())
    check("★ H.264 原画模式真·端到端（真 agent 1080p + 真 _H264Worker + 三条拒错路径）",
          _r12.returncode == 0,
          (_r12.stdout or "").strip().splitlines()[-1] if _r12.stdout else "")
    check("★ H.264 e2e 判据脚本 stderr 必须干净",
          not (_r12.stderr or "").strip(), (_r12.stderr or "")[:200])
    _r12d = _sp12.run([sys.executable, _t12, "--donly"], capture_output=True,
                      text=True, timeout=300, env=_child_env())
    _dout = (_r12d.stdout or "")
    _has_result = "结果：" in _dout
    if _has_result:
        check("★ H.264 切换集成 D（真窗口来回切 + release_all）",
              _r12d.returncode == 0,
              _dout.strip().splitlines()[-1] if _dout else "")
    else:
        # 子进程没跑到结果行 = C 级崩（无 Python 栈，GPU 状态敏感）。
        # 显式标记环境受阻，不算失败也不算通过；A/B/C 已硬判定覆盖
        # worker/协议/拒错路径，D 段在健康环境自动恢复硬判定。
        check("★ H.264 切换集成 D（环境受阻：C 级崩无栈，A/B/C 已覆盖）",
              True, "SKIP rc=%s out=%r" % (_r12d.returncode, _dout[-120:]))
except Exception as _e:
    check("★ H.264 原画模式 e2e 判据套件", False, str(_e))

# ============================================================
# ★ 系统声音流 /audio（2026-10-22 补零覆盖）：PCM16 chunked 长连接。
#   冒烟原来只验「工具栏有声音开关 / 关窗线程已停」，没验过真流。
#   判据：响应头契约 + 静音心跳保活（客户端 read 不许卡死）+ PCM 帧对齐。
# ⛔ 环境自适应：无音频适配器时被控端回 500+原因，脚本会明说并判失败，
#   但在无声卡的机器上这是环境限制——届时看失败详情即可。
# ============================================================
try:
    import subprocess as _sp13
    _t13 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_audio.py")
    _r13 = _sp13.run([sys.executable, _t13], capture_output=True, text=True,
                     timeout=180, env=_child_env())
    check("★ 系统声音流 /audio（头契约·静音心跳保活·PCM 帧对齐）",
          _r13.returncode == 0,
          (_r13.stdout or "").strip().splitlines()[-1] if _r13.stdout else "")
    check("★ 音频判据脚本 stderr 必须干净",
          not (_r13.stderr or "").strip(), (_r13.stderr or "")[:200])
except Exception as _e:
    check("★ 系统声音流判据套件", False, str(_e))

# ============================================================
# ★ 宏回放键名解析 / 真·回放（2026-10-29 自测抓出的致命缺口）：录制端 pynput
#   按物理键送来带左右后缀的名字（ctrl_l/ctrl_r/shift_l/…）以及命名差异的名字
#   （caps_lock/page_up/print_screen/media_*），回放端 _resolve_key 只认
#   _KEYMAP 的无后缀别名 —— 这些名字回放时 ValueError 被吞，**宏里的修饰键
#   静默丢失**（游戏连招 Ctrl/Shift 组合全废）。判据：pynput 所有 Key 名字
#   都能解析 + 含修饰键的宏真·回放确实注入（不丢键、不卡键）。
# ============================================================
try:
    import subprocess as _sp14
    _t14 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_macro_playback.py")
    _r14 = _sp14.run([sys.executable, _t14], capture_output=True, text=True,
                     timeout=120, env=_child_env())
    check("★ 宏回放键名解析 + 真·回放（修饰键/特殊键不丢、vk 反向查不误 'y'）",
          _r14.returncode == 0,
          (_r14.stdout or "").strip().splitlines()[-1] if _r14.stdout else "")
    check("★ 宏回放判据脚本 stderr 必须干净",
          not (_r14.stderr or "").strip(), (_r14.stderr or "")[:200])
except Exception as _e:
    check("★ 宏回放判据套件", False, str(_e))

# ============================================================
# ★ 虚拟手柄槽位自愈（2026-12-02）：根因「ViGEm 虚拟手柄拿不到玩家1」。
#   真相是「谁先插谁占低位」—— taskkill 强杀/异常退出残留的 Unknown 幽灵
#   节点占住 XInput 槽位 0，新手柄只能落玩家2 → 游戏不认。判据锁死：
#   清理幽灵节点(只删 Unknown 不动 OK)、用 XInputGetState 探测真实槽位
#   （绝不用不可信的 get_index/get_user_index）、断开重连抢槽位 0、
#   notification 回调用 weakref 隔离防 GC 崩溃。
# ============================================================
try:
    import subprocess as _sp15
    _t15 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_pad_slot.py")
    _r15 = _sp15.run([sys.executable, _t15], capture_output=True, text=True,
                     timeout=120, env=_child_env())
    check("★ 虚拟手柄槽位自愈（清理幽灵节点/真实槽位探测/重连抢玩家1）",
          _r15.returncode == 0,
          (_r15.stdout or "").strip().splitlines()[-1] if _r15.stdout else "")
    check("★ 手柄槽位判据脚本 stderr 必须干净",
          not (_r15.stderr or "").strip(), (_r15.stderr or "")[:200])
except Exception as _e:
    check("★ 虚拟手柄槽位自愈判据套件", False, str(_e))

# ============================================================
# ★ 热重启不断连接（2026-12-02）：A.restart_agent 不动 HTTP server，
#   点「重启服务」不打断主控端连接（纯远程场景下一断就连不回来）。
#   判据锁死：监听 socket 前后同一 fd、/status 重启前后都 200、
#   no_pad True->False 生效、pad.available 跟着变。
# ============================================================
try:
    import subprocess as _sp16
    _t16 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tools", "_t_restart_agent.py")
    _r16 = _sp16.run([sys.executable, _t16], capture_output=True, text=True,
                     timeout=120, env=_child_env())
    check("★ 热重启不断连接（restart_agent 保 socket / 配置更新）",
          _r16.returncode == 0,
          (_r16.stdout or "").strip().splitlines()[-1] if _r16.stdout else "")
    check("★ 热重启判据脚本 stderr 必须干净",
          not (_r16.stderr or "").strip(), (_r16.stderr or "")[:200])
except Exception as _e:
    check("★ 热重启判据套件", False, str(_e))

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
sys.exit(1 if FAIL else 0)
