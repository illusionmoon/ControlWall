# -*- coding: utf-8 -*-
"""显示器枚举（多屏切换用）—— 纯 ctypes，不引第三方依赖。

被控端以前只能抓 output 0 那一屏：双屏用户想看副屏的画面，只能去拔线或者
把窗口拖到主屏。远控工具的标配是「显示器 1 / 2 / 全部」，所以这里补上。

⛔ 用 EnumDisplayMonitors 而不是 dxcam 自带信息：dxcam 的 output_idx 顺序
   和"人眼看到的 1 号 2 号屏"不一定一致，而 EnumDisplayMonitors 给的是
   真实桌面坐标，可以按左→右排序，正好对应 Windows 显示设置里的编号。

坐标用**虚拟桌面坐标系**：主屏不一定在 (0,0)，副屏可能在左边（坐标为负）。
GDI 抓全屏（ImageGrab.grab(all_screens=True)）返回的也是这套坐标系，
所以裁剪时直接用 rect，不需要额外换算（但要减掉虚拟桌面原点）。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
    ctypes.POINTER(wintypes.RECT), ctypes.c_long)


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


def list_monitors() -> list[dict]:
    """返回 [{"index","left","top","right","bottom","w","h","primary"}...]。

    按 (left, top) 排序，主屏排最前 —— 和 Windows「显示设置」里的编号一致，
    控制窗里显示「显示器 1/2」不会跟系统对不上。失败返回 []。
    """
    try:
        u32 = ctypes.windll.user32
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # 拿物理像素
        except Exception:
            try:
                u32.SetProcessDPIAware()
            except Exception:
                pass
        found: list[dict] = []

        def _cb(hmon, hdc, lprc, data):
            try:
                r = lprc.contents
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                u32.GetMonitorInfoW(ctypes.c_ulong(hmon), ctypes.byref(mi))
                primary = bool(mi.dwFlags & 1)
                found.append({
                    "left": int(r.left), "top": int(r.top),
                    "right": int(r.right), "bottom": int(r.bottom),
                    "w": int(r.right - r.left), "h": int(r.bottom - r.top),
                    "primary": primary,
                })
            except Exception:
                pass
            return 1

        u32.EnumDisplayMonitors(0, 0, _MONITORENUMPROC(_cb), 0)
        if not found:
            return []
        found.sort(key=lambda m: (m["left"], m["top"]))
        # 主屏排到 1 号：Windows 显示设置里主屏不一定是最左那块
        prim = [m for m in found if m["primary"]]
        rest = [m for m in found if not m["primary"]]
        ordered = (prim + rest) if prim else found
        for i, m in enumerate(ordered):
            m["index"] = i
        return ordered
    except Exception:
        return []


def monitor_count() -> int:
    return len(list_monitors())


def monitor_rect(idx: int) -> dict:
    """第 idx 块屏的矩形（虚拟桌面坐标）；越界返回 {}。"""
    ms = list_monitors()
    if 0 <= idx < len(ms):
        return ms[idx]
    return {}


def virtual_origin() -> tuple:
    """虚拟桌面原点（可能是负数）：GDI 全屏图 -> 屏幕坐标的偏移量。"""
    ms = list_monitors()
    if not ms:
        return (0, 0)
    return (min(m["left"] for m in ms), min(m["top"] for m in ms))


if __name__ == "__main__":
    for m in list_monitors():
        print(m)
