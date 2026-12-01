# -*- coding: utf-8 -*-
"""键盘钩子的作用域判据（2026-10-13 补）。

现象（用户原话）
---------------
「发现指令被劫持，比如 ctrl+c 复制粘贴命令，其他的软件就复制粘贴不了。
  如果打开了主控端，被控端没测试。」

低级键盘钩子（WH_KEYBOARD_LL）装上以后是**全局**的：任何窗口的按键都会
先经过它。原来卸钩只靠 `WindowDeactivate` 一个 Qt 事件 —— 单点依赖。
这个事件在模态框、跨屏切换、锁屏/解锁、别的程序抢焦点等场景下并不保证
送达；漏一次，钩子就装上卸不掉，本机所有软件的 Ctrl+C / Ctrl+V 全被吞给
被控端，表现就是"键盘被劫持"。

修法：在**钩子回调内部**自查前台窗口（GetForegroundWindow），跟 Qt 事件
彻底解耦。两条路独立，任何一条单独失效都不会劫持用户键盘。

⛔ 判据铁律
----------
* 判据必须**外部可观测**：这里断言的是 `_on_hook_key()` 的返回值
  （True=吞 / False=放行）和假 sender 记到的包，而不是"没抛异常"。
* 用**真实的** `RemoteWindow` 和**真实的** `KeyboardHook`（真线程、真钩子），
  不重写一份替身 —— 替身过了不代表真代码过了。
* ⛔ 回调运行在钩子线程：绝不能在判据里从别的线程碰 Qt widget。
* print 必须 flush=True。
"""
import ast
import inspect
import os
import sys
import textwrap
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("CW_NO_AUTOSTART_ASK", "1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT", "1")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def ck(name: str, ok: bool, detail: str = "") -> None:
    PASS.append(name) if ok else FAIL.append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


from PySide6.QtWidgets import QApplication           # noqa: E402

app = QApplication.instance() or QApplication([])    # noqa: E402

import gui.kbhook as KB                              # noqa: E402
import gui.remote as R                               # noqa: E402

CAM = {"url": "127.0.0.1:1", "token": "", "name": "probe"}


class _FakeSender:
    """记录器：只记"打算发什么"，一个字节都不真的发。"""

    def __init__(self) -> None:
        self.sent = []
        self.rel = 0

    def send(self, op):
        self.sent.append(op)
        return True

    def release_all(self):
        self.rel += 1

    def stop(self):
        pass


def _mods(ctrl=False, alt=False, shift=False, win=False):
    return {"ctrl": ctrl, "alt": alt, "shift": shift, "win": win}


def _wait(cond, timeout=5.0, step=0.02):
    """等条件成立 + 超时上限（机器忙时固定 sleep 会偶发假红）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(step)
    return False


win = None
try:
    # ============================================================
    print("\n[A] 钩子只在本窗有焦点时才吞键", flush=True)
    # ============================================================
    win = R.RemoteWindow(CAM, "ghost", False, None)
    fake = _FakeSender()
    win._sender = fake
    win.view._sender = fake          # 绕过 attach，避免真连一次网络

    ck("_hook_blurred 已初始化为 False", win._hook_blurred is False)
    ck("装钩前 _kb_hook 为空", win._kb_hook is None and win._hook_hwnd == 0)

    win._start_hook()
    ok_hook = win._kb_hook is not None and win._kb_hook.running
    ck("_start_hook 真的装上了全局钩子（不是静默失败）", ok_hook,
       f"running={getattr(win._kb_hook, 'running', None)}")
    ck("装钩时缓存了本窗 HWND（回调判断焦点要用）", win._hook_hwnd != 0,
       hex(win._hook_hwnd))

    # ---- 焦点在本窗：Ctrl+C 应该被吞，转给被控端 ----
    # ⚠ offscreen 平台下 winId() 是假值（=1），跟真前台窗口对不上；
    #    这里手动注入真前台 HWND 来模拟"焦点就在控制窗"这一真实运行态。
    real_fg = KB.foreground_hwnd()
    win._hook_hwnd = real_fg
    fake.sent.clear()
    r_in = win._on_hook_key("c", True, _mods(ctrl=True))
    ck("焦点在本窗：Ctrl+C 被吞（键盘归被控端，这是设计）", r_in is True)
    ck("焦点在本窗：键真的转发给了被控端",
       any(o.get("op") == "key" and o.get("key") == "c" for o in fake.sent),
       str(fake.sent))

    # ---- 焦点在别的窗：必须放行（本次修复的核心） ----
    win._hook_hwnd = 0x0EADBEEF          # 一个不可能存在的 HWND
    fake.sent.clear()
    r_out = win._on_hook_key("c", True, _mods(ctrl=True))
    ck("⛔ 焦点不在本窗：Ctrl+C 一律放行（别的软件能正常复制）",
       r_out is False)
    ck("⛔ 焦点不在本窗：一个包都没发给被控端", fake.sent == [], str(fake.sent))

    # 别的组合键同样放行（不能只放 Ctrl+C，那是打补丁不是修 bug）
    for nm, md in (("v", _mods(ctrl=True)), ("c", _mods()), ("tab", _mods(alt=True)),
                   ("r", _mods(win=True)), ("a", _mods(ctrl=True))):
        fake.sent.clear()
        ck(f"焦点不在本窗：{md} + {nm} 放行",
           win._on_hook_key(nm, True, md) is False and fake.sent == [])

    # ---- 焦点回来：恢复吞键 ----
    win._hook_hwnd = real_fg
    fake.sent.clear()
    ck("焦点回到本窗：恢复吞键", win._on_hook_key("c", True, _mods(ctrl=True)) is True)
    ck("焦点回到本窗：_hook_blurred 复位", win._hook_blurred is False)

    # ============================================================
    print("\n[B] 焦点切走要补发松开（且不刷屏）", flush=True)
    # ============================================================
    # 按下是在焦点还在时发出去的（被控端认为 Ctrl 还按着）。焦点切走后，
    # 松开的 up 走的是"放行"分支、不会转发 —— 不补发，被控端就永久卡键。
    fake.rel = 0
    win._hook_hwnd = 0x0EADBEEF
    win._on_hook_key("c", True, _mods(ctrl=True))
    ck("焦点切走：补发一次 release_all（别让被控端卡住 Ctrl）", fake.rel == 1,
       f"rel={fake.rel}")
    win._on_hook_key("x", True, _mods())
    win._on_hook_key("y", True, _mods())
    ck("焦点在外面连按：不重复补发（每按一键刷一包会打满链路）", fake.rel == 1,
       f"rel={fake.rel}")

    win._hook_hwnd = real_fg
    win._on_hook_key("c", True, _mods(ctrl=True))
    ck("焦点回来后不再补发", fake.rel == 1, f"rel={fake.rel}")
    win._hook_hwnd = 0x0EADBEEF
    win._on_hook_key("c", True, _mods(ctrl=True))
    ck("再次切走会重新补发（复位逻辑有效）", fake.rel == 2, f"rel={fake.rel}")

    # ⛔ 反面：绝不能调 hook.clear_held() —— 那只清本地记录，
    #    被控端那边的按下状态没人管，正是"卡键"的成因。
    src_hook = textwrap.dedent(inspect.getsource(R.RemoteWindow._on_hook_key))
    # ⛔ 源码级断言一律走 AST：注释里提一句"不能调 clear_held"就会被
    #    字符串匹配误判 —— 项目铁律「静态扫字符串脆弱 → 用 AST」。
    _tree = ast.parse(src_hook)
    _calls = {n.func.attr for n in ast.walk(_tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    _names = {n.func.id for n in ast.walk(_tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    ck("⛔ 回调里没有真调 clear_held（清本地记录会让被控端永久卡键）",
       "clear_held" not in _calls, str(sorted(_calls)))

    # ============================================================
    print("\n[C] 装卸生命周期（钩子必须真的卸掉）", flush=True)
    # ============================================================
    th = win._kb_hook._thread
    hk = win._kb_hook
    win._stop_hook()
    ck("_stop_hook 后钩子对象已丢弃", win._kb_hook is None)
    ck("_stop_hook 后 HWND 缓存清零（下次装钩重新取）", win._hook_hwnd == 0)
    ck("⛔ 钩子线程真的退了（不是只把标记改成 False）",
       th is not None and not th.is_alive(), f"alive={th.is_alive() if th else None}")
    ck("⛔ 钩子句柄真的 Unhook 了（不是只置了 running=False）",
       _wait(lambda: hk._hhook is None, 3.0), f"hhook={hk._hhook}")
    ck("卸钩（HWND 归零）状态下回调不吞键",
       win._on_hook_key("c", True, _mods(ctrl=True)) is False)

    win._start_hook()
    ck("可以重新装钩（切回控制窗还能继续控制）",
       win._kb_hook is not None and win._kb_hook.running)
    win._stop_hook()

    # ============================================================
    print("\n[D] 源码级护栏（防以后改回去）", flush=True)
    # ============================================================
    ck("⛔ 回调里有前台窗口自查（缺了就是这次的劫持 bug）",
       "foreground_hwnd" in _names, str(sorted(_names)))
    ck("⛔ 回调里不碰 Qt：没有 isActiveWindow / winId（跨线程调会崩）",
       not ({"isActiveWindow", "winId"} & _calls), str(sorted(_calls)))
    ck("⛔ 回调里不调 _stop_hook / .stop()（钩子线程 join 自己 = 死锁）",
       not ({"_stop_hook", "stop"} & _calls), str(sorted(_calls)))
    # ⛔ 自查不能写成 `if self._hook_hwnd and foreground_hwnd() != ...`：
    #    HWND 取不到（=0）时那个短路会让自查整体失效，退化成"装上就永远吞"。
    #    这条同样走 AST —— 注释里举这个反例会让字符串匹配误判。
    _shorted = False
    for _n in ast.walk(_tree):
        if isinstance(_n, ast.BoolOp) and isinstance(_n.op, ast.And):
            _vs = [ast.unparse(v) for v in _n.values]
            if (any("foreground_hwnd" in v for v in _vs)
                    and any("_hook_hwnd" in v for v in _vs)):
                _shorted = True
    ck("⛔ 自查无条件比较（取不到 HWND 时不能短路成'放行'=劫持）", not _shorted)

    src_start = inspect.getsource(R.RemoteWindow._start_hook)
    ck("装钩时缓存 HWND（回调要用）", "_hook_hwnd" in src_start)
    src_stop = inspect.getsource(R.RemoteWindow._stop_hook)
    ck("卸钩时清 HWND 缓存", "_hook_hwnd = 0" in src_stop)

    src_fg = inspect.getsource(KB.foreground_hwnd)
    ck("⛔ foreground_hwnd 是纯 ctypes（可跨线程调用）",
       "GetForegroundWindow" in src_fg and "PySide6" not in src_fg
       and "QtWidgets" not in src_fg)

    # kbhook 的放行语义：handler 抛异常也必须放行，绝不锁死键盘
    src_cb = inspect.getsource(KB.KeyboardHook._callback)
    ck("钩子回调异常时放行（不锁死用户键盘）",
       src_cb.count("except Exception") >= 2)

    # ============================================================
    print("\n[E] 兜底之外：Qt 事件那条正路仍然有效", flush=True)
    # ============================================================
    from PySide6.QtCore import QEvent
    win._start_hook()
    ck("装钩成功（正路起点）", win._kb_hook is not None)
    app.sendEvent(win, QEvent(QEvent.Type.WindowDeactivate))
    ck("WindowDeactivate 到达即卸钩（正路没被兜底顶掉）", win._kb_hook is None)
    app.sendEvent(win, QEvent(QEvent.Type.WindowActivate))
    ck("WindowActivate 到达即装钩", win._kb_hook is not None)
    win._stop_hook()

    # ============================================================
    print("\n[F] 接管状态必须让用户看得见", flush=True)
    # ============================================================
    # 用户原话「其他的软件就复制粘贴不了」却不知道为什么 —— 全局钩子装上后
    # 键盘全归被控端，这是设计，但原来**没有任何可见提示**，用户只能靠
    # "别的软件突然不听使唤"来反推。这里断言提示真的挂到窗口标题上了。
    win._start_hook()
    t_on = win.windowTitle()
    ck("装钩后标题明示「键盘已接管」", "已接管" in t_on, t_on)
    ck("标题里写明了解除方式（不是只说状态）",
       "焦点离开" in t_on and "Ctrl+Alt+Q" in t_on, t_on)
    win._stop_hook()
    t_off = win.windowTitle()
    ck("卸钩后标题恢复（不留过期状态）", "已接管" not in t_off, t_off)
    ck("标题恢复成原来的「控制：xxx」", t_off.startswith("控制："), t_off)

    ck("hookFocusLost 信号存在（钩子线程通知 UI 线程的唯一合法通道）",
       hasattr(R.RemoteWindow, "hookFocusLost"))
    ck("⛔ 回调里用 emit 通知 UI，而不是直接改 UI（跨线程改 UI 会崩）",
       "emit" in _calls, str(sorted(_calls)))
    ck("⛔ 回调里没有直接 setWindowTitle / statusBar",
       not ({"setWindowTitle", "statusBar"} & _calls), str(sorted(_calls)))

finally:
    # ⛔ 起过线程的窗口必须收干净：MjpegView.__init__ 就起了 worker，
    #    被 GC 时 Qt 直接 abort（smoke 退出码会变 0xC0000409）。
    if win is not None:
        try:
            win._stop_hook()
        except Exception:
            pass
        try:
            win.view.shutdown()
        except Exception:
            pass
        try:
            win.close()
        except Exception:
            pass

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
if FAIL:
    for f in FAIL:
        print("  ✗ " + f, flush=True)
    sys.exit(1)
