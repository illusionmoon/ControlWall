"""_wall_post —— 用 PostMessage 直发窗口消息驱动 Wall exe（不依赖光标/激活）。

为什么不用 SetCursorPos+mouse_event（2026-10-22 实测的坑）：
  - 合成鼠标按**屏幕位置**投递，非激活窗的第一次点击会被 Windows 吃掉去激活它；
  - 宿主 WorkBuddy 最大化盖住墙时点击全打到宿主身上；
  - 任务栏开始按钮在 Win11 是居中的，点 (20,1060) 什么都没发生。
PostMessage(hwnd, WM_LBUTTONDOWN/UP, wParam, MAKELONG(x,y)) 直接把消息送进
目标窗的 WndProc，坐标是**客户区**坐标，与焦点/光标/遮挡无关 —— Qt 的 WndProc
会正常翻译成 QMouseEvent 派发给该位置的子控件。

判据（外部可观测）：点格子 → 格子出现选中高亮（截图对比）。
用法：
  post click  <标题子串> <x> <y>
  post dclick <标题子串> <x> <y>
  post find   <标题子串>
⛔ 截屏坐标 = 客户区坐标（PrintWindow 出来的就是整个窗含框，客户区原点
   在框内 (8,31) 左右，用 client_origin() 现算，别硬编码）。
"""

import ctypes
import ctypes.wintypes as w
import sys

user32 = ctypes.WinDLL("user32")
user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
user32.FindWindowExW.argtypes = [w.HWND, w.HWND, w.LPWSTR, w.LPWSTR]

WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
MK_LBUTTON = 0x0001


def find_win(sub: str):
    out = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def cb(h, _):
        n = user32.GetWindowTextLengthW(h)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(h, buf, n + 1)
            if sub in buf.value and user32.IsWindowVisible(h):
                r = w.RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                out.append((h, (r.left, r.top, r.right - r.left,
                                r.bottom - r.top)))
        return True

    user32.EnumWindows(cb, 0)
    return out[0] if out else (None, None)


def client_origin(hwnd):
    """客户区 (0,0) 的屏幕坐标。"""
    r = w.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    pt = w.POINT(r.left, r.top)
    user32.ScreenToClient(hwnd, ctypes.byref(pt))
    return (r.left - pt.x, r.top - pt.y)


def post_click(hwnd, x, y, dbl=False):
    lparam = (y << 16) | (x & 0xFFFF)
    msgs = ([WM_LBUTTONDBLCLK] if dbl else
            [WM_LBUTTONDOWN, WM_LBUTTONUP])
    for m in msgs:
        wp = MK_LBUTTON if m != WM_LBUTTONUP else 0
        ok = user32.PostMessageW(hwnd, m, wp, lparam)
        if not ok:
            print(f"PostMessage 失败 err={ctypes.get_last_error()}", flush=True)
            return False
    if dbl:
        # Qt 双击常要 up+再 down/up 收尾，补一套标准序列
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lparam)
    return True


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "find":
        h, r = find_win(sys.argv[2])
        print(f"hwnd={h} rect={r}")
        if h:
            print(f"客户区原点={client_origin(h)}")
        sys.exit(0 if h else 1)
    sub = sys.argv[2]
    x, y = int(sys.argv[3]), int(sys.argv[4])
    h, r = find_win(sub)
    if not h:
        print(f"找不到窗口「{sub}」")
        sys.exit(1)
    dbl = cmd == "dclick"
    ok = post_click(h, x, y, dbl)
    print(f"{'双击' if dbl else '单击'} ({x},{y}) → hwnd={h} ok={ok}")
    sys.exit(0 if ok else 1)
