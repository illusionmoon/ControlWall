# -*- coding: utf-8 -*-
"""悬浮端到端实验·接收方：真实桌面窗口，落在屏幕中心，统计收到的鼠标消息。

用法：python tools/_hover_receiver.py [存活秒数]
输出：RECEIVER-RESULT {"mousemove": n, "hover": n, ...}
"""
import atexit
import ctypes
import json
import sys
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_MOUSEMOVE = 0x0200
WM_MOUSEHOVER = 0x02A1
WM_MOUSELEAVE = 0x02A3
TME_HOVER, TME_LEAVE = 0x1, 0x2

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, ctypes.c_uint,
                             wintypes.WPARAM, ctypes.c_ssize_t)


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


count = {"mousemove": 0, "hover": 0, "leave": 0}
_armed = [False]
_hwnd = [None]


@WNDPROC
def _proc(hwnd, msg, wp, lp):
    if msg == WM_MOUSEMOVE:
        count["mousemove"] += 1
        if not _armed[0]:
            t = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT),
                                TME_HOVER | TME_LEAVE, hwnd, 80)
            _armed[0] = bool(user32.TrackMouseEvent(ctypes.byref(t)))
    elif msg == WM_MOUSEHOVER:
        count["hover"] += 1
        _armed[0] = False
    elif msg == WM_MOUSELEAVE:
        count["leave"] += 1
        _armed[0] = False
    return user32.DefWindowProcW(hwnd, msg, wp, lp)


def main() -> None:
    alive = float(sys.argv[1]) if len(sys.argv) > 1 else 8.0
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    x, y = (sw - 400) // 2, (sh - 300) // 2        # 正中盖住屏幕中心
    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = _proc
    wc.hInstance = hinst
    wc.lpszClassName = "CWHoverRecv"
    user32.RegisterClassW(ctypes.byref(wc))
    _hwnd[0] = user32.CreateWindowExW(0, wc.lpszClassName, "hover recv",
                                      0x90000000, x, y, 400, 300,
                                      None, None, hinst, None)
    # 把真实光标先挪到左下角，确保"进入中心"是一次真实位移
    user32.SetCursorPos(20, sh - 40)

    def report():
        print("RECEIVER-RESULT " + json.dumps(count), flush=True)

    atexit.register(report)
    end = time.perf_counter() + alive
    msg = wintypes.MSG()
    while time.perf_counter() < end:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.004)


if __name__ == "__main__":
    main()
