# -*- coding: utf-8 -*-
"""验证主控端 exe：能起来 → 能显示窗口 → 关窗后**干净退出**（退出码 0）。

为什么需要
----------
2026-10-10 自测发现：本项目 GUI 套件（smoke_test 等）全绿却以 0xC0000409
(fast-fail) 退出 —— 根因是 QThread 未停就退出（见 gui/view.py 顶部的修复说明）。
这个脚本把「exe 退出码必须干净」固化成可复跑的判据。

⛔ 两个坑（都踩过）：
  1) PyInstaller onefile 会**派生一个子进程**跑真正的 GUI。用 Popen 拿到的是
     **引导父进程**，在它 pid 下永远找不到 Qt 主窗口 —— 必须按窗口类名/标题
     全局找（Qt*QWindow* / 标题含"屏幕墙"）。
  2) 找错窗口（父进程的 PyInstallerOnefileHiddenWindow / IME）后发 WM_CLOSE
     只会得到"关窗不退出"的假故障。

用法：python tools/_verify_wall_exit.py [exe路径]
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes

DEFAULT = r"C:\Users\Public\WorkBuddy\CameraWall\dist\ControlWallWall.exe"
EXE = sys.argv[1] if len(sys.argv) > 1 else DEFAULT

u = ctypes.WinDLL("user32", use_last_error=True)
WM_CLOSE = 0x0010
_E = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)


def _find_app_windows() -> list:
    """全局找本 app 的可见 Qt 窗口（不看 pid —— onefile 的真身在子进程里）。"""
    hits = []

    def cb(h, _):
        title = ctypes.create_unicode_buffer(512)
        u.GetWindowTextW(h, title, 512)
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(h, cls, 256)
        if u.IsWindowVisible(h) and (cls.value.startswith("Qt")
                                     or "屏幕墙" in title.value
                                     or "ControlWall" in title.value):
            hits.append((h, cls.value, title.value))
        return True

    u.EnumWindows(_E(cb), 0)
    return hits


def main() -> int:
    print(f"启动 exe: {EXE}")
    # ⛔ 必须给这两个开关：墙默认「退出时确认」（防误关）+ 首次启动会问自启，
    #    任意一个弹出来，本脚本发完 WM_CLOSE 就永远等不到退出
    #    （2026-10-11 实测：关窗后 25s 不退出，就是卡在确认框上）。
    _env = dict(os.environ)
    _env["CW_NO_CONFIRM_QUIT"] = "1"
    _env["CW_NO_AUTOSTART_ASK"] = "1"
    p = subprocess.Popen([EXE], env=_env)
    deadline = time.time() + 25
    wins = []
    while time.time() < deadline:
        wins = _find_app_windows()
        if wins:
            break
        if p.poll() is not None:
            print(f"✗ 进程提前退出，rc={p.poll() & 0xFFFFFFFF:#x}")
            return 1
        time.sleep(0.5)
    if not wins:
        print("✗ 25s 内没出现 Qt 主窗口")
        subprocess.run(["taskkill", "/F", "/IM",
                        EXE.rsplit("\\", 1)[-1]], capture_output=True)
        return 1
    for h, cls, title in wins:
        print(f"✓ 主窗口: class={cls!r} title={title!r}")
    for h, _, _ in wins:
        u.PostMessageW(h, WM_CLOSE, 0, 0)
    try:
        rc = p.wait(timeout=25)
    except subprocess.TimeoutExpired:
        print("✗ 关窗后 25s 没退出（卡在 closeEvent 等线程？）")
        subprocess.run(["taskkill", "/F", "/IM",
                        EXE.rsplit("\\", 1)[-1]], capture_output=True)
        return 1
    code = rc & 0xFFFFFFFF
    # onefile 父进程退出码 0 即视为干净（0xC0000409 = 线程未停的 fast-fail）
    print(f"父进程退出码 = {code:#x}")
    if code == 0:
        print("✓ 干净退出")
        return 0
    print("✗ 非零退出（0xC0000409 = QThread 未停干净的 fast-fail）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
