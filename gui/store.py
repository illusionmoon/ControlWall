# -*- coding: utf-8 -*-
"""QSettings(INI) 持久化 —— 抄 LanRemote desktop/store.py（源自 CameraWall loadFromIni）。

只存两块，都在 exe 旁边：
  [View]  gridN / autoRotate / rotateSec     —— 纯本地视图偏好
  CameraWall-hosts.json                      —— 被控机列表（[{name,ip,port,token}]）

（Node 服务地址那套 [Server] 已删除：屏幕墙现在直连各被控端 agent，
不再有中间服务器。）
"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSettings


def ini_path() -> str:
    """配置文件路径：打包 exe 旁；源码时项目根。（同 LanRemote store.ini_path）"""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent.parent
    return str(base / "CameraWall-gui.ini")


def load_view() -> dict:
    s = QSettings(ini_path(), QSettings.IniFormat)
    s.beginGroup("View")
    rc = int(s.value("gridN", 22))  # 22=2×2, 32=3×2, 33=3×3, 42=4×2, 43=4×3（列×10+行）
    d = {
        "gridN": rc,
        "autoRotate": s.value("autoRotate", True) in (True, "true", "1"),
        "rotateSec": int(s.value("rotateSec", 10)),
        # 启动就后台扫一遍局域网，扫到的被控机自动进墙（被手动删过的不再回来）
        "autoScan": s.value("autoScan", True) in (True, "true", "1"),
        # 接管时藏掉本机光标：画面里看到的就是被控端自己的箭头
        "hideLocalCursor": s.value("hideLocalCursor", True) in (True, "true", "1"),
        # 接管时的光标：ghost=画面里画跟随箭头（默认）/ arrow=本机系统箭头 / hidden
        "cursorMode": str(s.value("cursorMode", "") or "").lower(),
        # 接管时 Win/任务管理器类快捷键留给主控端本机（默认 False = 全发给被控端）
        "localWinKeys": s.value("localWinKeys", False) in (True, "true", "1"),
        "ignored": _csv(s.value("ignored", "")),
        # ---- 下面这批是 2026-10-11 补的「借鉴源有而我们没有」的开关 ----
        # 墙格子的帧率上限：省流 8 / 标准 15 / 流畅 25。以前写死 15，
        # 机器一多（>10 台）用户没得降，只能眼看着主控端 CPU 飙。
        "wallFps": int(s.value("wallFps", 15)),
        # 最小化/切后台时继续收流（默认关 = 暂停解码省 CPU；打开则保持连接活跃）
        "keepAliveWhenMin": s.value("keepAliveWhenMin", False) in (True, "true", "1"),
        # 状态栏显隐（借鉴源有；全屏看墙时有人想把它藏干净）
        "showStatusBar": s.value("showStatusBar", True) in (True, "true", "1"),
        # 退出前二次确认（默认开：墙常驻值班机，误点 X 的代价是整屏消失）
        "confirmQuit": s.value("confirmQuit", True) in (True, "true", "1"),
        # 墙背景图（绝对路径；空=默认深色底）。借鉴源有 wallpaper。
        "bgImage": str(s.value("bgImage", "") or ""),
        # 顶部搜索栏是否常显（Ctrl+F 可随时呼出）
        "showFilter": s.value("showFilter", False) in (True, "true", "1"),
        # 分组筛选：空=全部
        "group": str(s.value("group", "") or ""),
        # 界面语言：zh / en（GuiStrings 表里没有的条目自动回落中文）
        "lang": str(s.value("lang", "") or "").lower(),
        # 启动时停在第几块屏（1 起数，0=不指定）。借鉴源的 --screen 会记住，
        # 值班机固定插在某块屏上时不用每次手动拖。
        "startScreen": int(s.value("startScreen", 0) or 0),
    }
    s.endGroup()
    return d


def _csv(v) -> list:
    """INI 里存 'ip:port,ip:port' 字符串，读回来成列表。"""
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    s = str(v or "").strip()
    return [x.strip() for x in s.split(",") if x.strip()]


def save_view(view: dict) -> None:
    s = QSettings(ini_path(), QSettings.IniFormat)
    s.beginGroup("View")
    for k, v in view.items():
        s.setValue(k, ",".join(v) if k == "ignored" and isinstance(v, (list, tuple)) else v)
    s.endGroup()
    s.sync()


# ---------------------------------------------------------------- 被控机列表
# 主控端屏幕墙不再依赖 Node 服务；被控机直接以「IP:端口」连 agent。
# 列表存本地 JSON（与 View 偏好同一目录），结构：[{name, ip, port}, ...]。
import json as _json
from pathlib import Path as _Path


def hosts_path() -> str:
    if getattr(sys, "frozen", False):
        base = _Path(sys.executable).resolve().parent
    else:
        base = _Path(__file__).resolve().parent.parent
    return str(base / "CameraWall-hosts.json")


def load_hosts() -> list:
    try:
        p = _Path(hosts_path())
        if p.exists():
            return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return []


def save_hosts(hosts: list) -> None:
    p = _Path(hosts_path())
    p.write_text(_json.dumps(hosts, ensure_ascii=False, indent=2), encoding="utf-8")

