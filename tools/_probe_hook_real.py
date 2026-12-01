# -*- coding: utf-8 -*-
"""真 GUI 验证：控制窗激活时吞键，焦点切到别的窗口后放行。

前面 _t_hook_scope.py 跑在 offscreen 下（winId() 是假值），判据里手动注入了
前台 HWND。这里用**真实窗口 + 真实焦点切换**验一遍真机行为：
  1. 控制窗 show+activate  -> 装钩，且 _hook_hwnd == 真实前台 HWND（会吞键）
  2. 另一个窗口抢焦点      -> 卸钩（WindowDeactivate 正路）
  3. 模拟「Deactivate 事件丢失」-> 兜底必须让 _on_hook_key 放行
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("CW_NO_AUTOSTART_ASK", "1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT", "1")
# ⛔ 故意不设 QT_QPA_PLATFORM=offscreen：要的就是真窗口、真焦点。

from PySide6.QtWidgets import QApplication, QMainWindow       # noqa: E402

app = QApplication.instance() or QApplication([])
print("platform =", app.platformName(), flush=True)

import gui.kbhook as KB                                        # noqa: E402
import gui.remote as R                                         # noqa: E402


class _FakeSender:
    def __init__(self):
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


def pump(n=20):
    for _ in range(n):
        app.processEvents()
        time.sleep(0.02)


ok_all = True


def ck(name, ok, detail=""):
    global ok_all
    if not ok:
        ok_all = False
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


win = None
other = None
try:
    win = R.RemoteWindow({"url": "127.0.0.1:1", "token": "", "name": "真机"},
                         "ghost", False, None)
    fake = _FakeSender()
    win._sender = fake
    win.view._sender = fake
    win.show()
    win.raise_()
    win.activateWindow()
    pump(30)

    ck("控制窗已激活", win.isActiveWindow(), f"active={win.isActiveWindow()}")
    ck("装上了全局钩子", win._kb_hook is not None)
    fg = KB.foreground_hwnd()
    ck("⛔ 缓存的 HWND == 真实前台 HWND（真窗口下两者必须相等，否则钩子白装）",
       win._hook_hwnd == fg and fg != 0, f"hook={win._hook_hwnd} fg={fg}")

    fake.sent.clear()
    r = win._on_hook_key("c", True, _mods(ctrl=True))
    ck("控制窗有焦点：Ctrl+C 归被控端（吞）", r is True)
    ck("键真的发出去了", any(o.get("op") == "key" for o in fake.sent))
    ck("控制窗有焦点：标题显示「已接管」", "已接管" in win.windowTitle(),
       win.windowTitle())

    # ---- 焦点切到另一个真实窗口 ----
    other = QMainWindow()
    other.setWindowTitle("别的软件")
    other.show()
    other.raise_()
    other.activateWindow()
    pump(30)

    ck("焦点已切走", not win.isActiveWindow(), f"active={win.isActiveWindow()}")
    ck("⛔ WindowDeactivate 正路生效：钩子已卸", win._kb_hook is None)
    ck("⛔ 卸钩后 HWND 缓存清零", win._hook_hwnd == 0)
    fake.sent.clear()
    ck("⛔ 卸钩后本机键盘完全放行（别的软件 Ctrl+C 正常）",
       win._on_hook_key("c", True, _mods(ctrl=True)) is False and fake.sent == [])
    ck("标题已去掉「已接管」", "已接管" not in win.windowTitle(), win.windowTitle())

    # ---- 模拟「Deactivate 事件丢失」：钩子还在，焦点却在外面 ----
    win._stop_hook()
    win._start_hook()
    ck("重新装钩（模拟事件丢失前）", win._kb_hook is not None)
    other.raise_()
    other.activateWindow()
    pump(20)
    # 人为制造"事件丢了"：把钩子留在手上，但焦点已经不在控制窗
    fake.sent.clear()
    r = win._on_hook_key("c", True, _mods(ctrl=True))
    ck("⛔ 兜底：事件丢失时钩子虽在，但焦点不在本窗 → 放行（不劫持）",
       r is False, f"返回={r}")
    ck("⛔ 兜底：一个包都没发给被控端", fake.sent == [])
    ck("兜底补发了 release_all（被控端不会卡 Ctrl）", fake.rel >= 1, f"rel={fake.rel}")

finally:
    for w in (win, other):
        if w is None:
            continue
        try:
            w._stop_hook()
        except Exception:
            pass
        if w is not win:
            try:
                w.close()
            except Exception:
                pass
    if win is not None:
        try:
            win.view.shutdown()
        except Exception:
            pass
        try:
            win.close()
        except Exception:
            pass

print("\n真机验证：" + ("全部通过" if ok_all else "有失败项"), flush=True)
sys.exit(0 if ok_all else 1)
