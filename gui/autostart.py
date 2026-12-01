# -*- coding: utf-8 -*-
"""主控端开机自启动（Windows「登录即运行」）。

和 agent/autostart.py 同一套做法（HKCU\\...\\Run），但**刻意不共用文件**：
主控端 exe 里不能 import agent 包 —— 那会把 numpy / cv2 / dxcam 这条被控端
依赖链一起拖进 ControlWallWall.exe（87MB 的路不能再走一次，见打包瘦身记录）。
所以这里是一份主控端专用的精简实现，两处注释互相指向对方，改一处要想到另一处。

为什么是 Run 而不是计划任务 / 服务：
    屏幕墙要显示在**用户桌面**上，服务会话（Session 0）没有桌面。
    HKCU Run = 当前用户登录后自动拉起，且**不需要管理员权限**。
"""
from __future__ import annotations

import os
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 任务管理器「禁用」启动项时不会删 Run 值，只是在这里打个标记
APPROVE_KEY = (r"Software\Microsoft\Windows\CurrentVersion"
               r"\Explorer\StartupApproved\Run")
VALUE_NAME = "ControlWallWall"


def _winreg():
    try:
        import winreg
        return winreg
    except Exception:
        return None


def command_line() -> str:
    """自启动命令行。"""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    from pathlib import Path
    script = str(Path(__file__).resolve().parent.parent / "wall_main.py")
    return f'"{sys.executable}" "{script}"'


def _exe_of(cmd: str) -> str:
    cmd = (cmd or "").strip()
    if cmd.startswith('"'):
        return cmd[1:].split('"')[0]
    return cmd.split(" ")[0]


def is_enabled() -> tuple:
    """返回 (是否已启用, 细节说明)。"""
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows"
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as k:
            val, _ = reg.QueryValueEx(k, VALUE_NAME)
    except OSError:
        return False, ""
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, APPROVE_KEY, 0,
                         reg.KEY_READ) as k:
            data, _ = reg.QueryValueEx(k, VALUE_NAME)
        if isinstance(data, bytes) and len(data) >= 1 and data[0] in (0x03, 0x06):
            return False, "已在「任务管理器 → 启动」里被禁用"
    except OSError:
        pass
    return True, str(val)


def enable() -> tuple:
    """写入自启动项。返回 (是否成功, 命令行或错误信息)。"""
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows"
    cmd = command_line()
    try:
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY, 0,
                             reg.KEY_WRITE) as k:
            reg.SetValueEx(k, VALUE_NAME, 0, reg.REG_SZ, cmd)
    except Exception as e:
        return False, f"写注册表失败：{e}"
    # 清掉「已禁用」标记：用户以前禁过的话，刚写完仍然不会启动
    try:
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, APPROVE_KEY, 0,
                             reg.KEY_WRITE) as k:
            reg.SetValueEx(k, VALUE_NAME, 0, reg.REG_BINARY,
                           b"\x02\x00\x00\x00" + b"\x00" * 8)
    except OSError:
        pass
    return True, cmd


def disable() -> tuple:
    """删除自启动项。返回 (是否成功, 说明)。"""
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows"
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_WRITE) as k:
            reg.DeleteValue(k, VALUE_NAME)
    except FileNotFoundError:
        return True, "本来就没开"
    except Exception as e:
        return False, f"删注册表失败：{e}"
    return True, "已关闭"


def ensure_current_path() -> bool:
    """exe 被挪过位置时把注册表里的路径修回来（否则开机静默失败查不到原因）。"""
    if not getattr(sys, "frozen", False):
        return False
    ok, val = is_enabled()
    if not ok or not val or val.startswith("已"):
        return False
    exe = _exe_of(val)
    cur = os.path.abspath(sys.executable)
    try:
        if os.path.exists(exe) and os.path.abspath(exe).lower() == cur.lower():
            return False
    except Exception:
        return False
    return enable()[0]
