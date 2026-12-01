# -*- coding: utf-8 -*-
"""输入注入取证探针（真机实测，只读结论不改任何状态）。

A. SetCursorPos  vs  SendInput(MOVE|ABSOLUTE)：谁能产生 WM_MOUSEMOVE / WM_MOUSEHOVER
   —— 这决定"被控端鼠标悬浮效果"是否生效（浏览器链接高亮、工具提示、菜单悬停
      都靠这两条消息；TrackMouseEvent 的 HOVER 只认进过输入队列的事件）。
B. pynput 同时按住左+右键后 GetAsyncKeyState 的真实状态
   —— 验证"两个键同时按识别不到"出在哪一层。
C. SendInput 绝对坐标映射精度（0.5,0.5 是否真的落在屏幕中心）。
"""
import ctypes
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WM_MOUSEMOVE = 0x0200
WM_MOUSEHOVER = 0x02A1
WM_MOUSELEAVE = 0x02A3
TME_HOVER, TME_LEAVE = 0x1, 0x2

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, ctypes.c_uint,
                             wintypes.WPARAM, wintypes.LPARAM)


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD)]


class WNDCLASSW(ctypes.Structure):
    """ctypes.wintypes 没带 WNDCLASSW，自己补。"""
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


_names = {WM_MOUSEMOVE: "MOUSEMOVE", WM_MOUSEHOVER: "MOUSEHOVER",
          WM_MOUSELEAVE: "MOUSELEAVE"}
_events = []          # (phase, msg_name)
_phase = ["init"]
_armed = [False]


def _arm(hwnd):
    t = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT),
                        TME_HOVER | TME_LEAVE, hwnd, 100)
    _armed[0] = bool(user32.TrackMouseEvent(ctypes.byref(t)))


@WNDPROC
def _proc(hwnd, msg, wp, lp):
    if msg in _names:
        _events.append((_phase[0], _names[msg]))
        if msg == WM_MOUSEMOVE and not _armed[0]:
            _arm(hwnd)
        elif msg in (WM_MOUSEHOVER, WM_MOUSELEAVE):
            _armed[0] = False
    return user32.DefWindowProcW(hwnd, msg, wp, lp)


# ---- SendInput 绝对移动 ----
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTU(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTU)]


MOVE_ABS = 0x0001 | 0x8000


def send_input_abs(nx: float, ny: float) -> None:
    inp = _INPUT(type=0)
    inp.mi = _MOUSEINPUT(int(nx * 65535), int(ny * 65535), 0, MOVE_ABS, 0, 0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def set_cursor_pos(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))


def get_cursor_pos():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def main() -> None:
    sw = user32.GetSystemMetrics(0)      # SM_CXSCREEN
    sh = user32.GetSystemMetrics(1)
    print(f"主屏: {sw}x{sh}")

    # ---- 造一个带 TrackMouseEvent 的原生窗口 ----
    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = _proc
    wc.hInstance = hinst
    wc.lpszClassName = "CWInputProbe"
    if not user32.RegisterClassW(ctypes.byref(wc)):
        print("RegisterClass 失败", ctypes.get_last_error())
        return
    hwnd = user32.CreateWindowExW(0, wc.lpszClassName, "input probe",
                                  0x90000000,           # WS_POPUP|WS_VISIBLE
                                  100, 100, 400, 300, None, None, hinst, None)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.3)

    cx, cy = 100 + 200, 100 + 150        # 窗口中心（屏幕坐标）

    def pump(seconds: float) -> None:
        end = time.perf_counter() + seconds
        msg = wintypes.MSG()
        while time.perf_counter() < end:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.005)

    def worker():
        # 阶段 1：SetCursorPos 进入窗口中心
        set_cursor_pos(20, sh - 40)
        time.sleep(0.4)
        _phase[0] = "A1-SetCursorPos"
        set_cursor_pos(cx, cy)
        time.sleep(1.2)
        # 阶段 2：SendInput 绝对移动进入窗口中心
        set_cursor_pos(20, sh - 40)
        time.sleep(0.4)
        _phase[0] = "A2-SendInputAbs"
        send_input_abs(cx / sw, cy / sh)
        time.sleep(1.2)
        _phase[0] = "done"

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    pump(3.5)

    got = {}
    for ph, name in _events:
        got.setdefault(ph, set()).add(name)
    print("\n== A. 悬浮消息实测 ==")
    for ph in ("A1-SetCursorPos", "A2-SendInputAbs"):
        print(f"  {ph:18s}: {sorted(got.get(ph, set())) or '无任何鼠标消息'}")

    # ---- C. 绝对坐标映射精度 ----
    print("\n== C. SendInput 绝对坐标精度 ==")
    for nx, ny in ((0.5, 0.5), (0.25, 0.75), (0.999, 0.001)):
        send_input_abs(nx, ny)
        time.sleep(0.15)
        px, py = get_cursor_pos()
        print(f"  归一({nx},{ny}) -> 实际({px},{py}) 期望({round(nx*sw)},{round(ny*sh)})")

    # ---- B. pynput 左右键同时按住 ----
    print("\n== B. 左右键同时按住（pynput 注入后 GetAsyncKeyState）==")
    from pynput.mouse import Button, Controller
    m = Controller()
    m.position = (sw // 2, sh // 2)
    m.press(Button.left)
    time.sleep(0.08)
    l1 = bool(user32.GetAsyncKeyState(0x01) & 0x8000)
    m.press(Button.right)
    time.sleep(0.08)
    l2 = bool(user32.GetAsyncKeyState(0x01) & 0x8000)
    r2 = bool(user32.GetAsyncKeyState(0x02) & 0x8000)
    print(f"  按住左后:  left={l1}")
    print(f"  再按住右:  left={l2}  right={r2}  ->  两键同时按住={l2 and r2}")
    # 顺带验证 WM_LBUTTONDOWN/WM_RBUTTONDOWN 是否都到达（光标停在探针窗口上）
    btn_events = [n for _, n in _events if "MOVE" not in n]
    print(f"  探针窗口收到的按键消息: {btn_events or '（光标不在窗口上，正常可空）'}")
    m.release(Button.right)
    m.release(Button.left)
    time.sleep(0.05)
    print(f"  松开后: left={bool(user32.GetAsyncKeyState(0x01)&0x8000)} "
          f"right={bool(user32.GetAsyncKeyState(0x02)&0x8000)}")

    user32.DestroyWindow(hwnd)
    user32.UnregisterClassW(wc.lpszClassName, hinst)


if __name__ == "__main__":
    main()
