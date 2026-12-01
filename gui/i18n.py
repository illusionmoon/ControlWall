# -*- coding: utf-8 -*-
"""极简界面语言表（2026-10-11 补）。

借鉴源 CameraWall-src 带多语言（lang/*.json）。我们以前完全没有，
中文被硬编码进每一行。全量抽取成 msgid 是个体力活且容易翻漏，
所以这里用**回落式**方案：

    from .i18n import _
    self.setWindowTitle(_("屏幕墙"))

- 代码里照写中文，可读性不变；
- `_()` 在当前语言表里查这条中文，有译文就返回译文，没有就原样返回中文；
- 语言表是「中文 -> 英文」字典，漏翻的条目不会变成空字符串或 KeyError，
  只是继续显示中文 —— 永远不炸，这是选这个方案的唯一理由。

语言存在 ini 的 [View] lang。切换语言需要重启窗口（菜单里会说明）。
"""
from __future__ import annotations

import json as _json
import os as _os

from .store import ini_path

_LANG = {"code": ""}          # 进程内生效的语言码


# 中文 -> English。只覆盖菜单/按钮/主要提示这类"门面"文案；
# 长句诊断信息故意不翻（那些是给用户排查用的，翻译反而添乱）。
_EN = {
    "屏幕墙": "Wall",
    "被控机(&H)": "Hosts(&H)",
    "扫描局域网…": "Scan LAN…",
    "添加被控机…": "Add host…",
    "启动时自动扫描": "Auto scan on start",
    "编辑选中…": "Edit selected…",
    "重命名选中…": "Rename selected…",
    "删除选中": "Delete selected",
    "批量管理…": "Batch manage…",
    "导入地址簿…": "Import address book…",
    "导出地址簿…": "Export address book…",
    "清空全部": "Clear all",
    "调整顺序…": "Reorder…",
    "唤醒选中（远程开机）": "Wake selected (WOL)",
    "唤醒所有离线的机器": "Wake all offline hosts",
    "离线自动唤醒（每 5 分钟）": "Auto wake offline (every 5 min)",
    "命令(&C)": "Commands(&C)",
    "打开控制窗口…": "Open control window…",
    "发送文字…": "Send text…",
    "发送组合键": "Send hotkey",
    "松开所有键": "Release all keys",
    "命令发给所有机器（群发）": "Broadcast to all hosts",
    "Win 类快捷键留给主控端本机": "Keep Win keys on this machine",
    "视图(&V)": "View(&V)",
    "自动轮换页面": "Auto rotate pages",
    "全部重连": "Reconnect all",
    "全屏窗口 (F11)": "Fullscreen (F11)",
    "控制窗口里的光标": "Cursor in control window",
    "开机自动启动本程序（主控端）": "Launch at Windows startup",
    "墙画面帧率": "Wall frame rate",
    "最小化时继续接收画面": "Keep receiving when minimized",
    "显示状态栏": "Show status bar",
    "退出时确认": "Confirm before quitting",
    "背景图…": "Background image…",
    "清除背景图": "Clear background",
    "查找被控机 (Ctrl+F)": "Find host (Ctrl+F)",
    "手柄(&G)": "Gamepad(&G)",
    "主控手柄…": "Gamepad panel…",
    "手柄广播到全部被控机": "Broadcast gamepad to all",
    "停止并全部回中": "Stop and center all",
    "帮助(&E)": "Help(&E)",
    "关于 ControlWall": "About ControlWall",
    "语言(&L)": "Language(&L)",
    "网格 2×2": "Grid 2x2",
    "网格 3×2": "Grid 3x2",
    "网格 3×3": "Grid 3x3",
    "网格 4×2": "Grid 4x2",
    "网格 4×3": "Grid 4x3",
}

_TABLES = {"zh": {}, "en": _EN}


def set_lang(code: str) -> None:
    """切换语言（空串=自动：按系统区域判断）。"""
    _LANG["code"] = (code or "").strip().lower()


def current_lang() -> str:
    return _LANG["code"] or detect_lang()


def detect_lang() -> str:
    """没显式设置过时，按 ini + 系统区域推断。"""
    try:
        from PySide6.QtCore import QSettings
        s = QSettings(ini_path(), QSettings.IniFormat)
        s.beginGroup("View")
        v = str(s.value("lang", "") or "").strip().lower()
        s.endGroup()
        if v in ("zh", "en"):
            return v
    except Exception:
        pass
    # 系统区域不是中文就用英文
    try:
        import locale
        loc = (locale.getdefaultlocale()[0] or "").lower()
        if loc.startswith("zh"):
            return "zh"
        if loc:
            return "en"
    except Exception:
        pass
    return "zh"


def _(zh: str) -> str:
    """翻译一条中文文案；没有译文就原样返回（永远不抛、永不返回空串）。"""
    try:
        code = current_lang()
        if code == "zh":
            return zh
        t = _TABLES.get(code) or {}
        return t.get(zh) or zh
    except Exception:
        return zh


# ---------------------------------------------------------------- 给测试用
def dump_en_keys() -> list:
    return sorted(_EN.keys())


if _os.environ.get("CW_LANG"):
    set_lang(_os.environ["CW_LANG"])
