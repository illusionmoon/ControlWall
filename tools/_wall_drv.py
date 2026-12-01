"""_wall_drv —— 驱动真 exe 复现「控制端选原画就闪退」。

为什么需要它：用户在 192.168.1.109 那台机器上跑 Wall，本机复现不了跨机环境；
且"闪退"必须用**用户同款产物**（dist exe）复现才算数。本脚本用 Win32
（SetCursorPos/mouse_event/PrintWindow）像人一样点：开墙 → 双击格子 →
开控制窗 → 点「画质 ▾」→ 点「原画」→ 盯进程死活 + 被控端 /perf。

用法（分步，每步存截屏供核对）：
  drv launch  <exe> <rundir> <tag>      起 exe，等墙窗出现，等格子连上，截屏
  drv dclick  <tag> <dx> <dy>           相对墙窗客户区双击（dx,dy=相对左上角）
  drv ctrl    <tag>                     找「控制：」窗，截屏，打印工具栏区坐标
  drv click   <tag> <win> <dx> <dy>     相对指定窗客户区单击
  drv watch   <tag> <exe名> <秒>        盯 Wall 进程 + 被控端 /perf 的 h264 指标
  drv kill    <tag>                     收尾
⛔ 坐标一律相对窗口客户区左上角（截屏同坐标系），避免多显示器/缩放搞错。
⛔ 截屏用 PrintWindow(PW_RENDERFULLCONTENT)，Qt 窗不会被挡黑。
"""

import ctypes
import ctypes.wintypes as w
import json
import os
import subprocess
import sys
import time
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
user32 = ctypes.WinDLL("user32")
gdi32 = ctypes.WinDLL("gdi32")
PW_RENDERFULLCONTENT = 0x00000002

# ⛔⛔ 64 位 Windows：HDC/HWND/HBITMAP 都是 64 位句柄。ctypes 默认 restype
#    是 c_int（32 位）——不显式声明就会把句柄截断，后续调用全在野指针上跑，
#    直接段错误（2026-10-21 实测：驱动脚本自己崩在截屏处）。全部按 64 位声明。
user32.GetWindowDC.restype = w.HDC
user32.GetWindowDC.argtypes = [w.HWND]
user32.ReleaseDC.argtypes = [w.HWND, w.HDC]
user32.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
user32.PrintWindow.restype = w.BOOL
user32.SetForegroundWindow.argtypes = [w.HWND]
user32.SetForegroundWindow.restype = w.BOOL
user32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
user32.IsWindowVisible.argtypes = [w.HWND]
user32.GetWindowTextLengthW.argtypes = [w.HWND]
user32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
user32.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
user32.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
user32.ScreenToClient.argtypes = [w.HWND, ctypes.POINTER(w.POINT)]
user32.GetDC.argtypes = [w.HWND]
user32.GetDC.restype = w.HDC
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.mouse_event.argtypes = [w.DWORD, w.DWORD, w.DWORD, w.DWORD,
                               ctypes.c_void_p]
gdi32.CreateCompatibleDC.argtypes = [w.HDC]
gdi32.CreateCompatibleDC.restype = w.HDC
gdi32.CreateCompatibleBitmap.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = w.HBITMAP
gdi32.SelectObject.argtypes = [w.HDC, w.HGDIOBJ]
gdi32.SelectObject.restype = w.HGDIOBJ
gdi32.BitBlt.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, w.HDC, ctypes.c_int, ctypes.c_int,
                         w.DWORD]
gdi32.GetDIBits.argtypes = [w.HDC, w.HBITMAP, w.UINT, w.UINT,
                            ctypes.c_void_p, ctypes.c_void_p, w.UINT]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [w.HGDIOBJ]
gdi32.DeleteDC.argtypes = [w.HDC]

PROCS = {}          # tag -> Popen
META = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_drv_meta.json")


def p(*a):
    print(*a, flush=True)


def _save_meta():
    with open(META, "w") as f:
        json.dump({k: v.pid for k, v in PROCS.items()}, f)


def _load_meta():
    if os.path.exists(META):
        with open(META) as f:
            return json.load(f)
    return {}


# ---------------------------------------------------------------- 窗口
def find_win(sub: str):
    """按标题子串找窗口，返回 (hwnd, rect)。rect = (x, y, w, h) 屏幕坐标。"""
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


def shot(hwnd, path):
    """截一个窗口存 PNG。返回 (宽, 高)。"""
    r = w.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    wdt, hgt = r.right - r.left, r.bottom - r.top
    hdc = user32.GetWindowDC(hwnd)
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, wdt, hgt)
    gdi32.SelectObject(mdc, bmp)
    ok = user32.PrintWindow(hwnd, mdc, PW_RENDERFULLCONTENT)
    if not ok:                      # 兜底：屏幕 BitBlt（窗要在最上）
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
        sdc = user32.GetWindowDC(None)
        gdi32.BitBlt(mdc, 0, 0, wdt, hgt, sdc, r.left, r.top, 0x00CC0020)
    # 存 PNG（用 venv 里的 PIL；DIBits 直接吐 BGRA）
    from PIL import Image

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", w.DWORD), ("biWidth", w.LONG),
                    ("biHeight", w.LONG), ("biPlanes", w.WORD),
                    ("biBitCount", w.WORD), ("biCompression", w.DWORD),
                    ("biSizeImage", w.DWORD), ("biXPelsPerMeter", w.LONG),
                    ("biYPelsPerMeter", w.LONG), ("biClrUsed", w.DWORD),
                    ("biClrImportant", w.DWORD)]

    bi = BITMAPINFOHEADER()
    bi.biSize = 40
    bi.biWidth = wdt
    bi.biHeight = -hgt
    bi.biPlanes = 1
    bi.biBitCount = 32
    bi.biCompression = 0          # BI_RGB
    bi.biSizeImage = wdt * hgt * 4
    buf = ctypes.create_string_buffer(wdt * hgt * 4)
    gdi32.GetDIBits(mdc, bmp, 0, hgt, buf, ctypes.byref(bi), 0)
    img = Image.frombuffer("RGBA", (wdt, hgt), buf, "raw", "BGRA", 0, 1)
    img = img.convert("RGB")
    img.save(path)
    gdi32.DeleteObject(bmp); gdi32.DeleteDC(mdc); user32.ReleaseDC(hwnd, hdc)
    return wdt, hgt


def click_on(hwnd, dx, dy, dbl=False):
    """在指定窗口客户区坐标 (dx,dy) 处点击（绝对屏幕坐标落点，不依赖前台）。

    ⛔ 2026-10-21 修：原来用 GetForegroundWindow + SetForegroundWindow，
       控制台进程设不了前台（静默失败）→ 点击全打到别的窗口上，"双击格子
       没反应"排查半天。鼠标输入按**屏幕位置**投递，只要目标窗不被遮挡就行，
       根本不需要焦点。
    """
    r = w.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    pt = w.POINT(r.left, r.top)
    user32.ScreenToClient(hwnd, ctypes.byref(pt))     # 客户区左上角的屏幕坐标
    x = r.left - pt.x + dx
    y = r.top - pt.y + dy
    p(f"   click_on: 客户区({dx},{dy}) → 屏幕({x},{y})")
    user32.SetCursorPos(x, y)
    time.sleep(0.2)
    n = 2 if dbl else 1
    for i in range(n):
        user32.mouse_event(0x0002, 0, 0, 0, 0)     # LEFTDOWN
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)     # LEFTUP
        time.sleep(0.08 if dbl else 0.15)


def click(dx, dy, dbl=False):
    """相对当前前台窗客户区左上角点击（dx,dy）。"""
    h = user32.GetForegroundWindow()
    click_on(h, dx, dy, dbl)


def client_of(sub):
    """返回 (hwnd, 客户区左上角屏幕坐标, 客户区宽高)。"""
    h, _ = find_win(sub)
    if not h:
        return None, None, None
    r = w.RECT()
    user32.GetWindowRect(h, ctypes.byref(r))
    pt = w.POINT(r.left, r.top)
    user32.ScreenToClient(h, ctypes.byref(pt))
    pr = w.RECT()
    user32.GetClientRect(h, ctypes.byref(pr))
    return h, (r.left - pt.x, r.top - pt.y), (pr.right, pr.bottom)


# ---------------------------------------------------------------- 子命令
def cmd_launch(exe, rundir, tag):
    """起 exe 并**常驻**（等它退出、记录退出码）——必须用 run_in_background 跑，
    否则命令一结束工具会收掉子进程树，exe 被误杀（2026-10-21 实测：
    前台 launch 的墙活不过截屏那一步，害我误判成"自己崩了"）。"""
    env = dict(os.environ)
    env["CW_NO_AUTOSTART_ASK"] = "1"
    env["CW_NO_CONFIRM_QUIT"] = "1"
    env["NO_PROXY"] = "*"
    proc = subprocess.Popen([exe], cwd=rundir, env=env)
    PROCS[tag] = proc
    _save_meta()
    p(f"launched pid={proc.pid} exe={exe}")
    t0 = time.time()
    hwnd = None
    while time.time() - t0 < 40:
        hwnd, _ = find_win("ControlWall — 屏幕墙")
        if hwnd:
            break
        if proc.poll() is not None:
            p(f"!! 墙窗还没出现进程就退了 exit={proc.returncode}")
            return 1
        time.sleep(0.5)
    if not hwnd:
        p("!! 40s 没等到墙窗")
        return 1
    user32.SetForegroundWindow(hwnd)
    user32.ShowWindow(hwnd, 3)
    p(f"墙窗 hwnd={hwnd}")
    time.sleep(12)                      # 等格子连上（绿）
    wd, ht = shot(hwnd, os.path.join(rundir, f"shot_{tag}_wall.png"))
    p(f"墙窗截屏 {wd}x{ht} → {rundir}/shot_{tag}_wall.png")
    p("== 驻留等退出（崩溃时这里拿退出码）…")
    rc = proc.wait()
    with open(os.path.join(rundir, f"exit_{tag}.txt"), "w") as f:
        f.write(f"exit_code={rc} at={time.strftime('%H:%M:%S')}\n")
    p(f"!! Wall 退出 exit={rc}（0xC0000005=3221225477 段错误；"
      f"0xC0000409=3221226505 fail-fast；0=正常退出）")
    return 0


def cmd_dclick(tag, dx, dy):
    h, org, size = client_of("ControlWall — 屏幕墙")
    if not h:
        p("!! 找不到墙窗")
        return 1
    click_on(h, dx, dy, dbl=True)
    p(f"已双击 ({dx},{dy}) 相对墙客户区；等控制窗…")
    t0 = time.time()
    while time.time() - t0 < 15:
        h2, org2, size2 = client_of("控制：")
        if h2:
            break
        time.sleep(0.5)
    if not h2:
        p("!! 15s 没出现控制窗（格子可能没连上）")
        return 1
    p(f"控制窗出现，等 JPEG 流…")
    time.sleep(5)
    wd, ht = shot(h2, os.path.join(ROOT, "dist", "_drv21",
                                   f"shot_{tag}_ctrl.png"))
    p(f"控制窗截屏 {wd}x{ht}（工具栏在窗顶，画质按钮约在第 8~10 个）")
    return 0


def cmd_click(tag, win_sub, dx, dy):
    h, org, size = client_of(win_sub)
    if not h:
        p(f"!! 找不到窗口 {win_sub}")
        return 1
    click_on(h, dx, dy)
    wd, ht = shot(h, os.path.join(ROOT, "dist", "_drv21",
                                  f"shot_{tag}_after.png"))
    p(f"已点 ({dx},{dy}) 相对「{win_sub}」；截屏 {wd}x{ht}")
    return 0


def cmd_watch(tag, exe_name, secs):
    meta = _load_meta()
    pid = meta.get(tag)
    p(f"盯 pid={pid}（{exe_name}）+ 被控端 /perf，{secs}s")
    t0 = time.time()
    last = None
    while time.time() - t0 < secs:
        alive = _pid_alive(pid)
        try:
            with urlopen("http://127.0.0.1:27610/perf", timeout=2) as r:
                import json as _j
                d = _j.loads(r.read().decode())
            h = (f"h264_clients={d.get('h264_clients')} "
                 f"frames={d.get('h264_frames')} err={d.get('h264_err')!r}")
        except Exception as e:
            h = f"/perf 失败 {e}"
        line = f"[{time.time() - t0:5.1f}s] Wall存活={alive} | {h}"
        if line != last:
            p(line)
            last = line
        if not alive:
            p(f"!! Wall 进程在 {time.time() - t0:.1f}s 时死了 → 闪退复现")
            return 2
        time.sleep(0.4)
    p(f"== {secs}s 结束，Wall 仍存活 → 未复现")
    return 0


def _pid_alive(pid):
    if not pid:
        return None
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                         capture_output=True, text=True).stdout
    return exe_name_hint(out)


def exe_name_hint(s):
    return str(pid) in s and "ControlWallWall" in s


def cmd_top(tag, win_sub):
    """把指定窗置顶（SetWindowPos HWND_TOP）——宿主 WorkBuddy 最大化盖住墙时用。"""
    h, _ = find_win(win_sub)
    if not h:
        p(f"!! 找不到窗口 {win_sub}")
        return 1
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_SHOWWINDOW = 0x0040
    user32.SetWindowPos(h, w.HWND(-1), 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    p(f"已置顶：{win_sub} hwnd={h}")
    return 0


def cmd_closewin(win_sub):
    """按标题子串发 WM_CLOSE（收尾误开的窗，如资源管理器）。"""
    out = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def cb(h, _):
        n = user32.GetWindowTextLengthW(h)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(h, buf, n + 1)
            if win_sub in buf.value:
                out.append(h)
        return True

    user32.EnumWindows(cb, 0)
    for h in out:
        user32.PostMessageW(h, 0x0010, 0, 0)      # WM_CLOSE
        p(f"已发 WM_CLOSE：hwnd={h}")
    if not out:
        p(f"没有匹配「{win_sub}」的窗")
    return 0


def cmd_kill(tag):
    meta = _load_meta()
    pid = meta.get(tag)
    if pid:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True)
        p(f"killed pid={pid}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        p(__doc__)
        sys.exit(1)
    cmd = a[0]
    if cmd == "launch":
        sys.exit(cmd_launch(a[1], a[2], a[3]))
    if cmd == "dclick":
        sys.exit(cmd_dclick(a[1], int(a[2]), int(a[3])))
    if cmd == "click":
        sys.exit(cmd_click(a[1], a[2], int(a[3]), int(a[4])))
    if cmd == "watch":
        sys.exit(cmd_watch(a[1], a[2], float(a[3])))
    if cmd == "kill":
        sys.exit(cmd_kill(a[1]))
    if cmd == "top":
        sys.exit(cmd_top(a[1], a[2]))
    if cmd == "closewin":
        sys.exit(cmd_closewin(a[1]))
    p("未知子命令")
    sys.exit(1)
