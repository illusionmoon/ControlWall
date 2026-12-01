# -*- coding: utf-8 -*-
"""接管态的低级键盘钩子（WH_KEYBOARD_LL，纯 ctypes，零依赖）。

为什么必须有它
--------------
只用 Qt 窗口层转发键盘时，**系统热键根本走不到 Qt**：
  * Win+R / Win+E / Win+D —— Explorer 注册的全局热键，先被 shell 吃掉，
    本机弹「运行」框，被控端什么都没收到（用户原话：「所有的 win 命令只在
    控制端生效，被控端无视」）。
  * Alt+Tab —— 本机弹出任务切换器并让主控窗失焦（失焦又触发 release_all）。
  * Ctrl+Esc / Ctrl+Shift+Esc / PrintScreen 同理。

Qt 层即使 ev.accept() 也拦不住这些：它们是热键，优先级高于窗口消息。
唯一用户态办法就是 WH_KEYBOARD_LL（在热键之前被调用，返回非 0 即掐断）。

设计
----
  * 独立线程安装钩子 + 自带消息循环（低级钩子要求安装线程 pump 消息）
  * 回调只做三件事：取 vk → 查键名 → 交给 handler 判断吞/放；全程 try/except，
    一旦异常立刻放行，绝不把用户的键盘锁死
  * 放行名单（Esc/F11/←→/Alt+F4/Ctrl+Alt+Del/本机快捷键）由 handler 决定，
    钩子自己不管业务
  * auto-repeat 自己过滤：已经按下又来 down 就是系统重复，不转发
    （远端注入的 down 不会被系统重复，发 N 次 down 会让远端按住状态错乱）
"""
from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012

LLKHF_EXTENDED = 0x01
LLKHF_UP = 0x80          # transition state：1 = 松开
LLKHF_INJECTED = 0x10    # ⛔ 1 = 本进程(或被注入进程)合成的按键，
#   实测它照样进低级钩子 —— 多机互开主控/被控时会形成跨机器无限回环，
#   详见 _callback 里的注释。必须按这一个位精确过滤。


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),     # ULONG_PTR
    ]


_HOOKPROC = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                             ctypes.c_size_t, ctypes.c_size_t)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC,
                                      wintypes.HMODULE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int,
                                   ctypes.c_size_t, ctypes.c_size_t]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL
_user32.ToUnicodeEx.argtypes = [wintypes.UINT, wintypes.UINT,
                                ctypes.POINTER(ctypes.c_ubyte),
                                ctypes.c_wchar_p, ctypes.c_int,
                                wintypes.UINT, wintypes.HKL]
_user32.ToUnicodeEx.restype = ctypes.c_int
_user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
_user32.GetKeyboardLayout.restype = wintypes.HKL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND


def foreground_hwnd() -> int:
    """当前前台（有焦点）窗口的 HWND；取不到返回 0。

    ⛔ 为什么必须有这个函数、且只能是 Win32 调用：
      低级钩子的回调运行在**安装它的那个线程**（这里的 _loop 线程），
      不是 Qt 的 GUI 线程。在那边调 `widget.isActiveWindow()` /
      `QApplication.activeWindow()` 是跨线程碰 Qt 对象 —— 轻则读到脏值，
      重则直接崩（"QObject: Cannot create children for a parent that is in
      a different thread" 那一类）。
      所以判断"焦点还在不在我这扇窗"只能走 GetForegroundWindow，
      它是纯内核对象查询，任何线程调都安全。
    """
    try:
        return int(_user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


# ---------------------------------------------------------------- vk -> 键名
# agent 端 _KEYMAP 认的名字（agent/agent.py），不认识的键返回 "" 表示忽略
_VK_NAMES = {
    0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x1B: "esc",
    0x10: "shift", 0x11: "ctrl", 0x12: "alt",
    0x14: "capslock", 0x20: "space",
    0x21: "pageup", 0x22: "pagedown", 0x23: "end", 0x24: "home",
    0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down",
    0x2C: "printscreen", 0x2D: "insert", 0x2E: "delete",
    0x5B: "win", 0x5C: "win", 0x5D: "menu",
    0x6A: "*", 0x6B: "+", 0x6D: "-", 0x6E: ".", 0x6F: "/",
    0xA0: "shift", 0xA1: "shift", 0xA2: "ctrl", 0xA3: "ctrl",
    0xA4: "alt", 0xA5: "alt",
}
for _i in range(10):                       # 主键盘数字
    _VK_NAMES[0x30 + _i] = chr(ord("0") + _i)
for _i in range(26):                       # 字母
    _VK_NAMES[0x41 + _i] = chr(ord("a") + _i)
for _i in range(1, 25):                    # F1..F24
    _VK_NAMES[0x6F + _i] = f"f{_i}"

_IGNORE_VK = {0x13, 0x90, 0x91, 0x2F, 0x5F}   # Pause / NumLock / ScrollLock / 休眠 / 睡眠

_MOD_VK = {"shift": (0x10, 0xA0, 0xA1), "ctrl": (0x11, 0xA2, 0xA3),
           "alt": (0x12, 0xA4, 0xA5), "win": (0x5B, 0x5C)}


def vk_name(vk: int, scan: int = 0) -> str:
    """虚拟键码 -> agent 认识的键名；"" 表示不转发（Pause/NumLock 之类）。

    字母/数字/OEM 标点统一走 ToUnicodeEx：这样中文输入法下按的是哪个键、
    有没有按 Shift，都按当前键盘布局翻译，不会把 Shift+2 发成 "2"。
    """
    vk = int(vk)
    if vk in _IGNORE_VK:
        return ""
    n = _VK_NAMES.get(vk)
    if n is not None and (0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A):
        # 数字/字母：Shift 状态由 ToUnicode 处理更准（也覆盖非 QWERTY 布局）
        ch = _to_char(vk, scan)
        return ch or n
    if n is not None:
        return n
    if 0x60 <= vk <= 0x69:                 # 小键盘：agent 没有 numpad 键名，发数字
        return chr(ord("0") + vk - 0x60)
    return _to_char(vk, scan)              # OEM 标点等


def _to_char(vk: int, scan: int) -> str:
    """用当前键盘布局把 vk 翻译成可打印字符；失败返回空串。"""
    try:
        state = (ctypes.c_ubyte * 256)()
        if not _user32.GetKeyboardState(state):
            return ""
        buf = ctypes.create_unicode_buffer(8)
        n = _user32.ToUnicodeEx(vk, scan, state, buf, 8, 0,
                                _user32.GetKeyboardLayout(0))
        if n > 0:
            s = buf.value[:n]
            return s if len(s) == 1 and s.isprintable() else ""
        if n < 0:                          # dead key：再来一次把缓冲清干净
            _user32.ToUnicodeEx(vk, scan, state, buf, 8, 0,
                                _user32.GetKeyboardLayout(0))
    except Exception:
        pass
    return ""


class KeyboardHook:
    """低级键盘钩子。handler(name, down, mods) -> True=吞掉（已转走）/False=放行。"""

    def __init__(self, handler) -> None:
        self._handler = handler
        self._proc: _HOOKPROC | None = None
        self._hhook = None
        self._tid = 0
        self._thread: threading.Thread | None = None
        self._down: set[str] = set()        # 已按住的键名（过滤 auto-repeat）
        self._mods = {"shift": False, "ctrl": False, "alt": False, "win": False}
        self.running = False

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        if self.running:
            return True
        self._proc = _HOOKPROC(self._callback)     # 必须长期持有，否则回调被回收
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        for _ in range(50):                        # 等钩子装好（最多 1s）
            if self.running:
                return True
            threading.Event().wait(0.02)
        return self.running

    def stop(self) -> None:
        if not self.running:
            return
        try:
            if self._tid:
                _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        except Exception:
            pass
        self.running = False
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._down.clear()
        for k in self._mods:
            self._mods[k] = False

    def held(self) -> list[str]:
        """当前仍被按住的键名（退出接管时用来补发松开）。"""
        return sorted(self._down)

    def clear_held(self) -> None:
        self._down.clear()

    # ------------------------------------------------------------ 线程主体
    def _loop(self) -> None:
        try:
            self._tid = _kernel32.GetCurrentThreadId()
            hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
            if not hook:
                return                      # 装不上就当没这功能，Qt 层照旧兜底
            self._hhook = hook
            self.running = True
            msg = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            try:
                if self._hhook:
                    _user32.UnhookWindowsHookEx(self._hhook)
            except Exception:
                pass
            self._hhook = None
            self.running = False

    # ------------------------------------------------------------ 回调
    def _callback(self, ncode: int, wparam: int, lparam: int) -> int:
        # 任何异常都必须放行 —— 钩子吞键吞出错 = 用户键盘当场失灵
        try:
            if ncode < 0 or not lparam:
                return _user32.CallNextHookEx(self._hhook, ncode, wparam, lparam)
            st = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
            # ⛔⛔⛔ 2026-10-07 必须跳过「注入事件」。
            #   实测（tools/_selfloop_test.py）：SendInput 注入的按键
            #   flags=0x10（LLMHF_INJECTED），**照样会进低级钩子**，3/3 抓到。
            #   为什么致命 —— 多台机器同时开主控端 + 被控端时：
            #     A 主控注入 → B 被控注入 → B 的 hook 抓到这次注入
            #     → B 主控再发给 A 的 agent → A 再注入 → …
            #   两台都开主控就是**跨机器无限回环**，按键会疯狂重发，
            #   且两边 agent 都被打满，命令侧和画面侧一起卡死。
            #   这不是理论风险，是「几台电脑同时开两种端」这个用法本身
            #   一定会踩到的，所以必须在这里按 flags 精确过滤。
            #   ⚠ 不能改成「忽略所有 flags 异常」—— auto-repeat 与注入
            #     是两回事，只认 LLMHF_INJECTED 这一个位。
            if st.flags & LLKHF_INJECTED:
                return _user32.CallNextHookEx(self._hhook, ncode, wparam, lparam)
            down = not (st.flags & LLKHF_UP)
            name = vk_name(st.vkCode, st.scanCode)
            if not name:
                return _user32.CallNextHookEx(self._hhook, ncode, wparam, lparam)
            if name in self._mods:
                self._mods[name] = down
            if down and name in self._down:
                # 系统 auto-repeat：已经在按住状态，不再转发（但继续吞，
                # 否则长按 Win 时本机会冒出开始菜单）
                try:
                    if self._handler(name, True, dict(self._mods), repeat=True):
                        return 1
                except Exception:
                    pass
                return _user32.CallNextHookEx(self._hhook, ncode, wparam, lparam)
            swallow = False
            try:
                swallow = bool(self._handler(name, down, dict(self._mods),
                                             repeat=False))
            except Exception:
                swallow = False
            if swallow:
                if down:
                    self._down.add(name)
                else:
                    self._down.discard(name)
                return 1
            if not down:
                self._down.discard(name)
            return _user32.CallNextHookEx(self._hhook, ncode, wparam, lparam)
        except Exception:
            try:
                return _user32.CallNextHookEx(self._hhook, ncode, wparam, lparam)
            except Exception:
                return 0
