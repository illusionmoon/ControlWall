# -*- coding: utf-8 -*-
"""开机自启动（Windows「登录即运行」）。

为什么用注册表 Run 而不是计划任务 / 系统服务：
    远控必须跑在**有桌面的用户会话**里 —— 服务会话（Session 0）抓不到屏幕、
    也注入不了键鼠。HKCU\\...\\Run 是「当前用户登录后自动拉起」的标准做法，
    且**不需要管理员权限**（写 HKLM 或建计划任务都要 UAC）。

自启动时带 `--startup` 参数：不弹主窗口，只留托盘图标（RustDesk/ToDesk 同款），
免得每次开机一个大窗口怼在脸上。
"""
from __future__ import annotations

import os
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 任务管理器「禁用」启动项时不会删 Run 里的值，而是在这里打个禁用标记
APPROVE_KEY = (r"Software\Microsoft\Windows\CurrentVersion"
               r"\Explorer\StartupApproved\Run")
VALUE_NAME = "ControlWallHost"
# 静默版用独立的值名，避免和普通版（VALUE_NAME）互相覆盖自启项：
# 两版是独立 exe，用户可能只装其中一版，也可能两版都装、各开各的自启。
QUIET_VALUE_NAME = "ControlWallHostQuiet"


def _value_name(name: str = "") -> str:
    """自启项的值名。空 = 默认（普通版）；'quiet' = 静默版独立值名。"""
    if name == "quiet":
        return QUIET_VALUE_NAME
    return VALUE_NAME


def _winreg():
    try:
        import winreg
        return winreg
    except Exception:
        return None


def command_line() -> str:
    """自启动命令行（带 --startup：开机静默，只出托盘图标）。"""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --startup'
    # 源码模式：用当前解释器跑被控端 GUI
    from pathlib import Path
    script = str(Path(__file__).resolve().parent.parent / "gui" / "agent_app.py")
    return f'"{sys.executable}" "{script}" --startup'


def _exe_of(cmd: str) -> str:
    """从命令行串里抠出可执行文件路径。"""
    cmd = (cmd or "").strip()
    if cmd.startswith('"'):
        return cmd[1:].split('"')[0]
    return cmd.split(" ")[0]


def is_enabled(name: str = "") -> tuple:
    """返回 (是否已启用, 细节说明)。

    细节说明可能是：注册表里的命令行、或"被任务管理器禁用"。
    name='quiet' 时查静默版独立值名。
    """
    vname = _value_name(name)
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows"
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as k:
            val, _ = reg.QueryValueEx(k, vname)
    except OSError:
        return False, ""
    # Run 里有值 ≠ 真会启动：用户在任务管理器里禁用的话，这里会标 03/06
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, APPROVE_KEY, 0, reg.KEY_READ) as k:
            data, _ = reg.QueryValueEx(k, vname)
        if isinstance(data, bytes) and len(data) >= 1 and data[0] in (0x03, 0x06):
            return False, "已在「任务管理器 → 启动」里被禁用"
    except OSError:
        pass
    return True, str(val)


def enable(name: str = "") -> tuple:
    """写入自启动项。返回 (是否成功, 命令行或错误信息)。"""
    vname = _value_name(name)
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows"
    cmd = command_line()
    try:
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY, 0,
                             reg.KEY_WRITE) as k:
            reg.SetValueEx(k, vname, 0, reg.REG_SZ, cmd)
    except Exception as e:
        return False, f"写注册表失败：{e}"
    # 顺手清掉「已禁用」标记，否则刚写完仍不启动（用户之前禁过就会这样）
    try:
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, APPROVE_KEY, 0,
                             reg.KEY_WRITE) as k:
            reg.SetValueEx(k, vname, 0, reg.REG_BINARY,
                           b"\x02\x00\x00\x00" + b"\x00" * 8)
    except OSError:
        pass                                  # 这个键不是必须存在的
    return True, cmd


def disable(name: str = "") -> tuple:
    """删除自启动项。返回 (是否成功, 说明)。"""
    vname = _value_name(name)
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows"
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_WRITE) as k:
            reg.DeleteValue(k, vname)
    except FileNotFoundError:
        return True, "本来就没开"
    except Exception as e:
        return False, f"删注册表失败：{e}"
    return True, "已关闭"


def ensure_current_path(name: str = "") -> bool:
    """exe 被挪过位置/改过名时，把注册表里的路径修回当前位置。

    典型场景：用户把 ControlWallHost.exe 从下载目录搬到 D:\\Tools\\，
    注册表里还是老路径 —— 开机静默失败，还查不到原因。
    返回是否做了修正。
    """
    if not getattr(sys, "frozen", False):
        return False                          # 源码模式路径天天变，不修
    ok, val = is_enabled(name)
    if not ok or not val or val.startswith("已"):
        return False
    exe = _exe_of(val)
    cur = os.path.abspath(sys.executable)
    try:
        if os.path.exists(exe) and os.path.abspath(exe).lower() == cur.lower():
            return False
    except Exception:
        return False
    return enable(name)[0]
