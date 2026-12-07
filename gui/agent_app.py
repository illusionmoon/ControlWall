# -*- coding: utf-8 -*-
"""被控端 GUI —— 打开就是一个「带宏的被控程序」。

进程内直接启动 agent（采集/注入/虚拟手柄/本机宏 + HTTP 服务），
无需 Node 服务、无需网页。宏录制/回放全部在本机完成：
  * 本机真实键鼠录制  —— pynput 本地挂钩，与主控无关（最像真人）
  * 主控触发录制      —— 录下主控发来的指令流（远程也能编排连招）
  * 列表 / 播放 / 停止 / 删除 / 本地热键 —— 完全脱离主控

窗口失活/关闭时自动 release_all（松键、手柄回中），杜绝卡键。
"""
from __future__ import annotations

import os
import sys
import threading
import time

# ⛔ 单实例守卫必须放在**所有重依赖 import 之前**（2026-12-02 事故：
#    import agent.agent 拖入 dxcam/cv2/numpy/comtypes 首次初始化要 5~15s，
#    用户双击后没反应又双击一次 → 两个进程都卡在 import 阶段 → 一个变两个。
#    互斥量只在 import 完成后的 main() 里才抢，晚了，拦不住竞态。）
# ⛔⛔ 但必须用 `if __name__ == "__main__"` 包住：本文件既是 Host 的入口
#    脚本（__name__=="__main__"），又被 agent_quiet.py 顶层 `from gui.agent_app
#    import build_argv/load_cfg/save_cfg` 当普通模块 import（__name__=="gui.agent_app"）。
#    若无条件抢互斥量，agent_quiet 入口先抢到 → 再 import 本模块时本模块
#    再抢一次 → 误判"已有实例"→ sys.exit(0)，把 agent_quiet 自己杀掉
#    （2026-12-02 "HostQuiet 单独冷启动必退" 真凶）。
from gui.single_instance import acquire_or_exit as _acquire_or_exit

if __name__ == "__main__" and not _acquire_or_exit("ControlWall 被控端"):
    sys.exit(0)

from PySide6.QtCore import QEvent, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QIcon, QKeySequence, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                               QDialog, QDialogButtonBox, QFormLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QInputDialog,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMainWindow, QMenu, QMessageBox, QPushButton,
                               QRadioButton, QKeySequenceEdit, QScrollArea,
                               QSpinBox, QSystemTrayIcon, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

import agent.agent as A
from agent import autostart as AUTOSTART

_SRV = None          # 当前 HTTP server（None = 已停止）


def _app_icon() -> QIcon:
    """没有 .ico 就自绘一个（青底 CW），托盘和窗口共用。"""
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#0f766e"))
    p.drawRoundedRect(0, 0, 64, 64, 14, 14)
    f = QFont()
    f.setPixelSize(26)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("white"))
    p.drawText(pm.rect(), Qt.AlignCenter, "CW")
    p.end()
    return QIcon(pm)


def _ini_path() -> str:
    if getattr(sys, "frozen", False):
        from pathlib import Path
        return str(Path(sys.executable).resolve().parent / "ControlWall-agent.ini")
    from pathlib import Path
    return str(Path(__file__).resolve().parent.parent / "ControlWall-agent.ini")


# ============================================================ 热键格式互转
# pynput GlobalHotKeys 用 '<ctrl>+<alt>+<f8>' 记法，QKeySequenceEdit 给的是
# QKeySequence。面板上两个格式都要显示/保存，下面一对函数负责互转。
_HOTKEY_NAMED = {
    "space": "Space", "tab": "Tab", "enter": "Return", "return": "Return",
    "esc": "Esc", "escape": "Esc", "backspace": "Backspace",
    "delete": "Del", "ins": "Ins", "insert": "Ins",
    "home": "Home", "end": "End", "page_up": "PgUp", "pgup": "PgUp",
    "page_down": "PgDown", "pgdown": "PgDown",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "caps_lock": "CapsLock", "print_screen": "Print",
    "num_lock": "NumLock", "scroll_lock": "ScrollLock",
    "pause": "Pause", "menu": "Menu",
}


def _qtseq_to_pynput(seq) -> str:
    """QKeySequence -> pynput 组合格式（'<ctrl>+<alt>+<f8>'）。空=未设置。

    ⛔ 不能用 toString()+split('+')：键位本身是 '+' 时拆开会错位。
       逐段读 modifiers/key 再手工拼，才稳。
    """
    if seq is None or seq.isEmpty():
        return ""
    parts = []
    try:
        comb = seq[0]
        m = comb.keyboardModifiers()
        key = comb.key()
    except Exception:
        return ""
    if key == Qt.Key_unknown or key is None:
        return ""
    if m & Qt.ControlModifier:
        parts.append("<ctrl>")
    if m & Qt.AltModifier:
        parts.append("<alt>")
    if m & Qt.ShiftModifier:
        parts.append("<shift>")
    if m & Qt.MetaModifier:
        parts.append("<cmd>")
    name = (QKeySequence(key).toString() or "").strip().lower()
    if not name:
        return ""
    if len(name) > 1 and name[0] == "f" and name[1:].isdigit():
        parts.append(f"<{name}>")          # F1..F24 -> <f1>..<f24>
    elif name in _HOTKEY_NAMED:
        parts.append("<%s>" % {v: k for k, v in _HOTKEY_NAMED.items()}.get(name, name))
    else:
        parts.append(name)                 # 字母/数字等单字符
    return "+".join(parts)


def _pynput_to_qtseq(combo: str) -> QKeySequence:
    """pynput 组合格式 -> QKeySequence（回填 QKeySequenceEdit）。
    解析不了的组合返回空序列（面板显示为空，用户重设即可，绝不硬崩）。"""
    s = (combo or "").strip()
    if not s:
        return QKeySequence()
    out = []
    for tok in [t.strip() for t in s.split("+") if t.strip()]:
        t = tok.lower()
        if t.startswith("<") and t.endswith(">"):
            t = t[1:-1]
        if t in ("ctrl", "control"):
            out.append("Ctrl")
        elif t in ("alt", "alt_l", "alt_r"):
            out.append("Alt")
        elif t in ("shift", "shift_l", "shift_r"):
            out.append("Shift")
        elif t in ("cmd", "cmd_l", "cmd_r", "win", "windows", "meta"):
            out.append("Meta")
        elif len(t) > 1 and t[0] == "f" and t[1:].isdigit():
            out.append(t.upper())          # <f8> -> F8
        elif t in _HOTKEY_NAMED:
            out.append(_HOTKEY_NAMED[t])
        elif len(t) == 1:
            out.append(t.upper())
        else:
            return QKeySequence()          # 认不出的键：宁可显示为空
    if not out:
        return QKeySequence()
    try:
        return QKeySequence("+".join(out))
    except Exception:
        return QKeySequence()


def _merge_cli_into_cfg(cfg: dict) -> dict:
    """把命令行里的 agent 旗标覆盖到 cfg（CLI 优先于 ini）。

    ⛔⛔ 为什么必须有这步（2026-10-13 自测抓到的真 bug）：
        ControlWallHost / ControlWallHostQuiet 的 exe 入口是 agent_app，
        而 start_agent_proc 只调 `A.parse_args(build_argv(cfg))` —— argv 永远
        来自 ini/GUI 的 cfg，**从不读 sys.argv**。结果 standalone exe 的命令行
        参数（--allow-exec / --port / --token / --allow-ips …）被整个忽略，
        且无任何报错：用户跑 `ControlWallHost.exe --allow-exec --token x` 会拿到
        一个"看着起了、实际没开"的被控端（违反"静默失败必须可见"）。
        这里在 load_cfg 里把"用户显式传了的 agent 旗标"overlay 上去，让 CLI 成为
        最高优先级的配置来源，同时保留 ini 里其余项（GUI 面板路径不受影响）。

    只覆盖"值 != argparse 默认值"的旗标 = 确实传了的；ini 值原样保留。
    --startup 等非 agent 旗标交给 parse_known_args 忽略（不报错）。
    """
    try:
        cli, _unknown = A.AP.parse_known_args(sys.argv[1:])
    except SystemExit:
        # 已知 agent 旗标若值非法（如 --port abc），argparse 会 SystemExit(2)。
        # 让它照常报错退出，别吞成"静默起一个错配的 agent"。
        raise
    _MAP = {
        "port": "port", "fps": "fps", "active_fps": "active_fps",
        "quality": "quality", "scale": "scale",
        "no_pad": "no_pad", "no_discovery": "no_discovery",
        "token": "token", "macro_hotkey": "macro_hotkey", "name": "name",
        "macro_backend": "macro_backend", "inject_backend": "inject_backend",
        "allow_exec": "allow_exec", "allow_ips": "allow_ips", "no_audit": "no_audit",
    }
    for dest, key in _MAP.items():
        val = getattr(cli, dest, None)
        if val is None:
            continue
        if val == A.AP.get_default(dest):
            continue                        # 没显式传：保留 ini 值
        cfg[key] = val
    return cfg


def load_cfg() -> dict:
    s = QSettings(_ini_path(), QSettings.IniFormat)
    # 画质默认（2026-10-05 升级）：原生分辨率 + q85。旧默认 0.6/60 就是
    # 用户抱怨的"画质太差"。ini 里已经存了旧值的话，靠 cfg_ver 迁移一次。
    cfg = {
        "port": int(s.value("Agent/port", 27610)),
        "fps": int(s.value("Agent/fps", 8)),
        "active_fps": int(s.value("Agent/active_fps", 30)),
        "scale": float(s.value("Agent/scale", 1.0)),
        "quality": int(s.value("Agent/quality", 85)),
        # ⛔ 虚拟手柄默认**关**（2026-10-29 用户要求）：开着的话每次开软件
        #    系统里就凭空多出一个"已接入的 Xbox360 手柄"，用户根本没在用。
        #    需要手柄宏的机器在面板上勾选「启用虚拟手柄」保存即可（按机记住）。
        "no_pad": bool(s.value("Agent/no_pad", True) in (True, "true", "1")),
        "token": str(s.value("Agent/token", "")),
        "macro_hotkey": str(s.value("Agent/macro_hotkey", "")),
        # 局域网发现：开着主控端才能「扫描局域网」自动找到这台机器
        "no_discovery": bool(s.value("Agent/no_discovery", False) in (True, "true", "1")),
        # 设备名：主控端列表/墙格子上显示的名字；留空=用计算机名
        "name": str(s.value("Agent/name", "") or ""),
        # 宏注入通道：auto / interception / sendinput。
        # ⚠️ 必须在这里过滤成白名单值：ini 是纯文本、可以被手改坏，
        #    而这个值最终会喂给 argparse 的 choices —— 非法值会让
        #    parse_args 直接 SystemExit(2)，被控端**整个起不来**，
        #    症状（双击无反应）离病因非常远。
        "macro_backend": (
            str(s.value("Agent/macro_backend", "auto") or "auto").strip().lower()
            if str(s.value("Agent/macro_backend", "auto") or "auto").strip().lower()
            in ("auto", "interception", "sendinput") else "auto"),
        "inject_backend": (
            str(s.value("Agent/inject_backend", "sendinput") or "sendinput").strip().lower()
            if str(s.value("Agent/inject_backend", "sendinput") or "sendinput").strip().lower()
            in ("auto", "interception", "sendinput") else "sendinput"),
        # ---------------------------------------------------------------- 安全三件套
        # 2026-10-12 补（对照 RustDesk）：远程命令行 / 来源白名单 / 连接审计。
        # ⛔ 全部默认「关」：被控端是要装到别人机器上的，能在上面跑任意命令的
        #    口子绝不能默认开。要用人自己在面板上勾一次。
        "allow_exec": bool(s.value("Agent/allow_exec", False) in (True, "true", "1")),
        "no_audit": bool(s.value("Agent/no_audit", False) in (True, "true", "1")),
        "allow_ips": str(s.value("Agent/allow_ips", "") or "").strip(),
    }
    ver = int(s.value("Agent/cfg_ver", 1))
    dirty = False
    if ver < 2:
        # 一次性迁移：旧 ini 存着 0.6/60/30，会把上面的新默认全部盖回去
        cfg["scale"], cfg["quality"] = 1.0, 85
        dirty = True
    # ⛔ 2026-10-09：active_fps 默认 60 → 30。采集线程每帧编 JPEG（控制窗 0.67
    #    档 + 墙格子 0.35 档 = 每帧 2 张），60fps 实测整进程 ~25% CPU（用户实测）。
    #    幂等下调：只把「>=60」的旧默认降下来，用户手动设得更低的值不动。
    if cfg["active_fps"] >= 60:
        cfg["active_fps"] = 30
        dirty = True
    if dirty or ver < 3:
        s.setValue("Agent/cfg_ver", 3)
        s.setValue("Agent/scale", cfg["scale"])
        s.setValue("Agent/quality", cfg["quality"])
        s.setValue("Agent/active_fps", cfg["active_fps"])
        s.sync()
    return _merge_cli_into_cfg(cfg)


def save_cfg(cfg: dict) -> None:
    s = QSettings(_ini_path(), QSettings.IniFormat)
    s.beginGroup("Agent")
    for k, v in cfg.items():
        s.setValue(k, v)
    s.endGroup()
    s.sync()


def build_argv(cfg: dict) -> list:
    """配置 -> agent 命令行参数。**这是唯一的拼装入口**。

    ⛔⛔ 2026-10-12 的现场教训：静默版 `gui/agent_quiet.py` 里曾经自己抄了一份
       argv 拼装（少了 inject-backend，更没有后来加的安全三件套），结果
       「面板勾了允许远程命令行」在普通版生效、在静默版永远不生效 ——
       而静默版恰恰是开机自启、长期在跑的那个形态。
       同一份逻辑两处实现，加字段只改一处，是这个项目反复踩的坑
       （/status 与 status_dict、/backend 与 _backend_state 都栽过）。
       现在两版都走这里：GUI 版 start_agent_proc、静默版 _start_agent。
    """
    argv = ["--port", str(cfg["port"]), "--fps", str(cfg["fps"]),
            "--active-fps", str(cfg["active_fps"]), "--scale", str(cfg["scale"]),
            "--quality", str(cfg["quality"])]
    if cfg["no_pad"]:
        argv.append("--no-pad")
    if cfg.get("no_discovery"):
        argv.append("--no-discovery")
    if cfg["token"]:
        argv += ["--token", cfg["token"]]
    if cfg["macro_hotkey"]:
        argv += ["--macro-hotkey", cfg["macro_hotkey"]]
    if cfg.get("name"):
        argv += ["--name", cfg["name"]]
    if cfg.get("allow_exec"):
        argv.append("--allow-exec")          # ⛔ 默认不开（见 load_cfg 里的说明）
    if cfg.get("no_audit"):
        argv.append("--no-audit")
    if cfg.get("allow_ips"):
        argv += ["--allow-ips", str(cfg["allow_ips"])]
    # 注入通道选择必须在 argv 里，否则 _init_* 会用默认值覆盖面板上的选择
    argv += ["--macro-backend", str(cfg.get("macro_backend", "auto")),
             "--inject-backend", str(cfg.get("inject_backend", "sendinput"))]
    return argv


def start_agent_proc(cfg: dict) -> None:
    """按配置启动（或重启）进程内 agent。"""
    global _SRV
    stop_agent_proc()
    A.parse_args(build_argv(cfg))
    _SRV = A.start_agent()


def stop_agent_proc() -> None:
    global _SRV
    if _SRV is not None:
        try:
            _SRV.shutdown()      # 停止 serve_forever 循环
        except Exception:
            pass
        try:
            _SRV.server_close()  # ⛔ 少了这步端口仍被占用，「停止→启动」会 bind 失败
        except Exception:
            pass
        _SRV = None
    try:
        A.stop_agent()           # 让采集/看门狗线程退出 + 回收虚拟手柄
    except Exception:
        pass


def restart_agent_proc(cfg: dict) -> None:
    """热重启后台（不动 HTTP server），主控端连接不断。

    纯远程场景下点「重启服务」绝不能把主控墙到本机的 TCP 连接打断，
    否则人不在机器前就再也连不回来。所以这里走 A.restart_agent()：
    只停/起采集+手柄，HTTP server 对象与监听 socket 原样保留。

    ⛔ 端口例外：端口变了没法在已绑定 socket 上原地换，必须回退到全量
    重启（stop+start）。on_restart 会在调这里前先判断，若端口未变才走热重启。
    """
    global _SRV
    argv = build_argv(cfg)
    try:
        A.restart_agent(argv)     # 热重启：采集/手柄用新配置，HTTP 不动
    except Exception:
        # 热重启失败（理论上不该发生）：回退到全量重启兜底
        start_agent_proc(cfg)


class MacroEditorDialog(QDialog):
    """宏编辑器（对标罗技）：逐事件查看/改间隔/插按键/删事件，保存回 JSON。

    数据模型与 agent/macro.py 一致：events = [{"t": 距宏开始的毫秒, "op": {指令}}]。
    界面上展示的是**相邻两步的间隔（ms）**——和罗技宏一样按步编辑，
    保存时重新累计成绝对时间戳。间隔是 QSpinBox，1ms 步进，就是"ms 级"。
    原始 op dict 存在内容列 item 的 Qt.UserRole 里，保存时原样取回，
    只改时间不改动作，杜绝"编辑器把 op 字段写丢"这类静默损坏。
    """

    def __init__(self, name: str, meta: dict, parent=None) -> None:
        super().__init__(parent)
        self.name = name
        self.source = str(meta.get("source", "local"))
        self.setWindowTitle(f"编辑宏：{name}")
        self.resize(640, 560)
        v = QVBoxLayout(self)

        tip = QLabel("间隔 = 这一步距上一步的毫秒数（ms 级，直接改数字）。"
                     "回放时还有 ±20% 随机抖动（拟人化），这里的值是基准。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#6b7f99; font-size:11px")
        v.addWidget(tip)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["#", "间隔", "动作", "内容"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Fixed)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 96)
        v.addWidget(self.table, 1)

        prev = 0.0
        for ev in (meta.get("events") or []):
            try:
                t = float(ev.get("t", prev))
            except (TypeError, ValueError):
                t = prev
            self._add_row(max(0.0, t - prev), ev.get("op"))
            prev = t

        # ---- 插入按键 ----
        ins = QHBoxLayout()
        self.ks_capture = QKeySequenceEdit()
        self.ks_capture.setToolTip("点进去按下要插入的键（可带 Ctrl/Alt/Shift 组合），"
                                   "再点「插入按键」——会生成按下+抬起两个事件。")
        self.sp_hold = QSpinBox()
        self.sp_hold.setRange(1, 10000)
        self.sp_hold.setValue(60)
        self.sp_hold.setSuffix(" ms")
        self.sp_hold.setToolTip("插入按键的按下→抬起时长")
        b_ins = QPushButton("➕ 插入按键")
        b_ins.clicked.connect(self._insert_key)
        b_del = QPushButton("🗑 删除选中行")
        b_del.clicked.connect(self._del_rows)
        ins.addWidget(QLabel("新按键："))
        ins.addWidget(self.ks_capture, 1)
        ins.addWidget(self.sp_hold)
        ins.addWidget(b_ins)
        ins.addWidget(b_del)
        v.addLayout(ins)

        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Save).setText("保存")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    # -------------------------------------------------- 行操作
    @staticmethod
    def _describe(op: dict) -> str:
        k = str(op.get("op", ""))
        btn = {"left": "左键", "right": "右键", "middle": "中键"}.get(
            str(op.get("button", "")), str(op.get("button", "")))
        if k == "move":
            return f"鼠标移动到 ({op.get('x', 0):.1%}, {op.get('y', 0):.1%})"
        if k in ("down", "up"):
            return f"{btn} {'按下' if k == 'down' else '抬起'} @({op.get('x', 0):.1%}, {op.get('y', 0):.1%})"
        if k == "scroll":
            return f"滚动 垂直{int(op.get('dy', 0) or 0)} 水平{int(op.get('dx', 0) or 0)}"
        if k == "key":
            return f"「{op.get('key', '?')}」{'按下' if op.get('down', True) else '抬起'}"
        try:
            import json as _json
            return _json.dumps(op, ensure_ascii=False)
        except Exception:
            return str(op)

    @staticmethod
    def _op_kind(op: dict) -> str:
        k = str(op.get("op", ""))
        return {"move": "移动", "down": "按下", "up": "抬起", "scroll": "滚动",
                "key": "按键"}.get(k, k or "?")

    def _add_row(self, delay: float, op) -> None:
        if not isinstance(op, dict):
            return
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.table.setItem(r, 0, QTableWidgetItem(str(r + 1)))
        self.table.setItem(r, 2, QTableWidgetItem(self._op_kind(op)))
        it = QTableWidgetItem(self._describe(op))
        it.setData(Qt.UserRole, dict(op))
        self.table.setItem(r, 3, it)
        sp = QSpinBox()
        sp.setRange(0, 600000)
        sp.setValue(int(round(delay)))
        sp.setSuffix(" ms")
        sp.setToolTip("距上一步的毫秒数")
        self.table.setCellWidget(r, 1, sp)

    def _renumber(self) -> None:
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None:
                it.setText(str(r + 1))

    def _del_rows(self) -> None:
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.table.removeRow(r)
        self._renumber()

    def _insert_key(self) -> None:
        combo = _qtseq_to_pynput(self.ks_capture.keySequence())
        if not combo:
            QMessageBox.information(self, "插入按键",
                                    "先在上面的框里按下要插入的键（点进去再按键）")
            return
        hold = self.sp_hold.value()
        # 组合键拆成事件序列：修饰符先按下，主键按下→抬起，修饰符逆序抬起。
        # 间隔全部进表格里，用户随后可逐格改到 ms。
        mods, mains = [], []
        for tok in [t for t in combo.split("+") if t]:
            inner = tok[1:-1] if (tok.startswith("<") and tok.endswith(">")) else tok
            if inner in ("ctrl", "alt", "shift", "cmd"):
                mods.append(inner)
            else:
                mains.append(inner)
        main_key = mains[0] if mains else ""     # ⛔ 别叫 main：与模块入口函数同名
        if not main_key:                         #    会被 tools/_scan_global_bug 判隐患
            QMessageBox.information(self, "插入按键", "没认出主键，重新按一次")
            return
        sel = self.table.currentRow()
        at = sel + 1 if 0 <= sel < self.table.rowCount() else self.table.rowCount()

        def key_op(name: str, down: bool) -> dict:
            return {"op": "key", "key": name, "down": down}

        seq = []
        for m in mods:
            seq.append((20, key_op(m, True)))
        seq.append((40, key_op(main_key, True)))
        seq.append((hold, key_op(main_key, False)))
        for m in reversed(mods):
            seq.append((20, key_op(m, False)))
        for delay, op in seq:
            self.table.insertRow(at)
            self.table.setItem(at, 0, QTableWidgetItem(str(at + 1)))
            self.table.setItem(at, 2, QTableWidgetItem(self._op_kind(op)))
            it = QTableWidgetItem(self._describe(op))
            it.setData(Qt.UserRole, op)
            self.table.setItem(at, 3, it)
            sp = QSpinBox()
            sp.setRange(0, 600000)
            sp.setValue(int(delay))
            sp.setSuffix(" ms")
            self.table.setCellWidget(at, 1, sp)
            at += 1
        self._renumber()
        self.ks_capture.clear()

    # -------------------------------------------------- 保存
    def _collect_events(self) -> list:
        events = []
        t = 0.0
        for r in range(self.table.rowCount()):
            sp = self.table.cellWidget(r, 1)
            it = self.table.item(r, 3)
            if sp is None or it is None:
                continue
            op = it.data(Qt.UserRole)
            if not isinstance(op, dict):
                continue
            t += float(sp.value())
            events.append({"t": round(t, 2), "op": dict(op)})
        return events

    def _save(self) -> None:
        events = self._collect_events()
        try:
            import agent.agent as A
            A.MACRO.save(self.name, events, self.source)
        except Exception as e:
            QMessageBox.warning(self, "宏编辑", f"保存失败：{e}")
            return
        self.accept()


class AgentWindow(QMainWindow):
    def __init__(self, startup: bool = False) -> None:
        super().__init__()
        self._startup = startup          # True = 开机自启拉起来的（静默托盘）
        self._tray = None
        self._ctrl_count = 0             # 上次轮询到的控制连接数（自动唤起用）
        self.setWindowTitle("ControlWall 被控端（带宏）")
        self.setWindowIcon(_app_icon())
        # ⛔ 2026-10-29：原单列堆叠（服务+状态+连接+宏+提示）在 1080p 下
        #    纵向超出屏幕，下面的宏区根本摸不到。改成左右双列：
        #    左 = 配置/状态/连接（QScrollArea 兜底，小屏可滚），
        #    右 = 宏（录入/编辑/回放一整列，操作宏不再需要滚到看不见的地方）。
        self.resize(1020, 680)
        self.cfg = load_cfg()

        root = QVBoxLayout()
        root.setContentsMargins(8, 8, 8, 8)
        cw = QWidget(self)
        cw.setLayout(root)
        self.setCentralWidget(cw)

        left = QVBoxLayout()
        left.addWidget(self._build_service_box())
        left.addWidget(self._build_status_box())
        left.addWidget(self._build_peers_box())
        left.addStretch(1)
        leftw = QWidget()
        leftw.setLayout(left)
        scroll = QScrollArea()
        scroll.setWidget(leftw)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(470)
        scroll.setFrameShape(QScrollArea.NoFrame)

        right = QVBoxLayout()
        right.addWidget(self._build_macro_box(), 1)
        right.addWidget(self._build_note())
        rightw = QWidget()
        rightw.setLayout(right)

        body = QHBoxLayout()
        body.addWidget(scroll)
        body.addWidget(rightw, 1)
        root.addLayout(body, 1)

        # 状态轮询
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_status)
        self.timer.start(1500)

        # 启动 agent
        threading.Thread(target=start_agent_proc, args=(self.cfg,), daemon=True).start()
        self._rec_source = "local"

        # 开机自启：exe 被挪过位置就把注册表里的老路径修回来（否则开机静默失败）
        try:
            if startup:
                AUTOSTART.ensure_current_path()
        except Exception:
            pass
        self._build_tray()
        self.refresh_autostart()
        self.refresh_status()
        from PySide6.QtCore import QTimer as _QT
        _QT.singleShot(1500, self._check_fw)     # 防火墙放行状态查一次
        # ⛔ 开机自启不该等用户来提：被控端的价值就是"人在不在都在线"，
        #    而它默认是不开的 —— 第一次打开面板时主动问一次（只问一次，
        #    答过就记进配置，绝不再烦人）。自动化测试用 CW_NO_AUTOSTART_ASK=1 绕过
        #    （模态框会让无人值守的测试永久卡住，这个坑踩过）。
        if not startup:
            _QT.singleShot(1200, self._offer_autostart_once)

    # ------------------------------------------------------ 开机自启动 / 托盘
    def _build_tray(self) -> None:
        """托盘图标：自启静默模式下这是唯一入口（开面板 / 退出）。"""
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                self._tray = None
                return
            tray = QSystemTrayIcon(_app_icon(), self)
            tray.setToolTip("ControlWall 被控端")
            menu = QMenu(self)
            act_open = menu.addAction("打开面板")
            act_open.triggered.connect(self._show_panel)
            self.act_tray_auto = menu.addAction("开机自动启动")
            self.act_tray_auto.setCheckable(True)
            self.act_tray_auto.triggered.connect(self._on_tray_autostart)
            menu.addSeparator()
            act_quit = menu.addAction("退出（停止服务）")
            act_quit.triggered.connect(self._quit)
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self._tray = tray
        except Exception:
            self._tray = None

    def _show_panel(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger):
            self._show_panel()

    def _on_tray_autostart(self, on: bool) -> None:
        self.cb_autostart.blockSignals(True)
        self.cb_autostart.setChecked(on)
        self.cb_autostart.blockSignals(False)
        self.on_autostart(on)

    def on_autostart(self, on: bool) -> None:
        """勾选即写注册表（立即生效，不用重启程序，也不用管理员权限）。"""
        from PySide6.QtWidgets import QMessageBox
        try:
            ok, msg = AUTOSTART.enable() if on else AUTOSTART.disable()
        except Exception as e:
            ok, msg = False, str(e)
        if not ok:
            self.cb_autostart.blockSignals(True)
            self.cb_autostart.setChecked(not on)
            self.cb_autostart.blockSignals(False)
            QMessageBox.warning(self, "开机自启动", f"设置失败：{msg}")
        self.refresh_autostart()
        if ok and self._tray is not None:
            self._tray.showMessage(
                "ControlWall 被控端",
                "已开启开机自启（下次登录自动运行，静默无窗口）" if on
                else "已关闭开机自启",
                QSystemTrayIcon.Information, 3000)

    def _offer_autostart_once(self) -> None:
        """首次运行主动问一次要不要开机自启（只问一次）。"""
        try:
            import os
            if os.environ.get("CW_NO_AUTOSTART_ASK", "").strip() in (
                    "1", "true", "yes", "on"):
                return
            from PySide6.QtCore import QSettings
            s = QSettings("ControlWall", "Agent")
            if s.value("Agent/askedAutostart", False, type=bool):
                return
            try:
                on, detail = AUTOSTART.is_enabled()
            except Exception:
                on, detail = False, ""
            if on or detail.startswith("已在"):
                s.setValue("Agent/askedAutostart", True)
                return
            from PySide6.QtWidgets import QMessageBox
            r = QMessageBox.question(
                self, "开机自动启动被控端？",
                "要开机/登录后自动运行被控端吗？\n\n"
                "开了以后这台机器重启也能被屏幕墙直接看到并控制，"
                "不用每次人工点开（开机后只在右下角托盘留个图标，不弹窗口）。\n\n"
                "之后可以在这里随时关掉。")
            s.setValue("Agent/askedAutostart", True)
            if r == QMessageBox.Yes:
                self.on_autostart(True)
        except Exception:
            pass

    def refresh_autostart(self) -> None:
        """状态行 + 复选框都以**注册表**为准（用户可能在系统设置里改过）。"""
        try:
            on, detail = AUTOSTART.is_enabled()
        except Exception:
            on, detail = False, ""
        if getattr(self, "cb_autostart", None) is not None:
            self.cb_autostart.blockSignals(True)
            self.cb_autostart.setChecked(on)
            self.cb_autostart.blockSignals(False)
        if getattr(self, "act_tray_auto", None) is not None:
            self.act_tray_auto.setChecked(on)
        lb = getattr(self, "lb_autostart", None)
        if lb is None:
            return
        if on:
            lb.setStyleSheet("")
            lb.setText("已开启 —— 登录后自动运行（无窗口，看右下角托盘）")
        elif detail.startswith("已在"):
            lb.setStyleSheet("color:#e53935; font-weight:600;")
            lb.setText(detail + " —— 到「任务管理器 → 启动应用」重新启用")
        else:
            lb.setStyleSheet("")
            lb.setText("未开启")

    def _quit(self) -> None:
        """托盘「退出」：真停服务并退出（关窗在自启模式下只是收回托盘）。"""
        if not self._confirm_real_exit():
            return
        try:
            A.release_all()
        except Exception:
            pass
        stop_agent_proc()
        if self._tray is not None:
            self._tray.hide()
        from PySide6.QtWidgets import QApplication
        QApplication.quit()

    # ------------------------------------------------------ 服务配置
    def _build_service_box(self) -> QWidget:
        g = QGroupBox("服务（重启程序后生效）")
        f = QFormLayout(g)
        self.ed_port = QLineEdit(str(self.cfg["port"]))
        self.ed_fps = QLineEdit(str(self.cfg["fps"]))
        self.ed_afps = QLineEdit(str(self.cfg["active_fps"]))
        self.ed_scale = QLineEdit(str(self.cfg["scale"]))
        self.ed_qual = QLineEdit(str(self.cfg.get("quality", 60)))
        self.ed_qual.setToolTip("1~95，越大越清晰也越吃带宽；30fps 下建议 55~70")
        self.ed_token = QLineEdit(self.cfg["token"])
        self.ed_token.setPlaceholderText("（可空=局域网免验证）")
        self.cb_pad = QCheckBox("启用虚拟手柄（ViGEmBus Xbox360）")
        self.cb_pad.setChecked(not self.cfg["no_pad"])
        # ⛔ 2026-10-29：热键从一行裸文本框（要手敲 <ctrl>+<alt>+<f9> 这种格式）
        #    换成两个捕获框 —— 点进去按组合键就行。改动即时生效，不用重启。
        self._syncing_hk = True
        self.ks_rec = QKeySequenceEdit()
        self.ks_play = QKeySequenceEdit()
        _hk = str(self.cfg.get("macro_hotkey", "") or "")
        _hk_parts = [x.strip() for x in _hk.split(",")] if _hk else []
        self.ks_rec.setKeySequence(_pynput_to_qtseq(_hk_parts[0] if _hk_parts else ""))
        self.ks_play.setKeySequence(_pynput_to_qtseq(_hk_parts[1] if len(_hk_parts) > 1 else ""))
        self._syncing_hk = False
        self.ks_rec.setToolTip(
            "点进框里按下想要的组合键（如 Ctrl+Alt+F9）。\n"
            "录制开始后窗口会自动最小化 —— 就靠这个热键停止录制并恢复窗口。\n"
            "立即生效；留空 = 不启用录制热键。")
        self.ks_play.setToolTip(
            "点进框里按下想要的组合键（如 Ctrl+Alt+F10）。\n"
            "按一次播放上一个宏，再按一次停止。立即生效。")
        self.ks_rec.keySequenceChanged.connect(self.on_hotkey_changed)
        self.ks_play.keySequenceChanged.connect(self.on_hotkey_changed)
        self.ed_name = QLineEdit(self.cfg.get("name", ""))
        self.ed_name.setPlaceholderText("留空 = 用计算机名")
        self.ed_name.setToolTip(
            "主控端「扫描局域网」列表和屏幕墙格子上显示的名字。\n"
            "计算机名常是 DESKTOP-XXXX 这种认不出是谁的串，自己起一个更好认。\n"
            "改完点「保存配置」即刻生效，不用重启服务。")
        self.cb_disc = QCheckBox("允许被局域网发现（主控端可「扫描局域网」自动找到本机）")
        self.cb_disc.setChecked(not self.cfg.get("no_discovery", False))
        self.cb_disc.setToolTip("UDP 27611 广播应答；关掉后主控端只能手填 IP")
        self.cb_autostart = QCheckBox("开机自动启动（登录后自动运行本服务）")
        self.cb_autostart.setToolTip(
            "写进 HKCU\\...\\Run（当前用户，不需要管理员）。\n"
            "自启时不弹窗口，只在右下角托盘留图标 —— 双击图标开面板，右键退出。\n"
            "exe 换位置/改名后，下次启动会自动把注册表路径修回来。")
        self.cb_autostart.toggled.connect(self.on_autostart)
        b_apply = QPushButton("保存配置")
        b_apply.clicked.connect(self.on_apply)
        b_stop = QPushButton("停止服务")
        b_stop.clicked.connect(self.on_stop)
        b_start = QPushButton("启动服务")
        b_start.clicked.connect(self.on_start)
        b_restart = QPushButton("重启服务")
        b_restart.setToolTip(
            "一步完成「保存配置 + 停止服务 + 启动服务」。\n"
            "改端口/帧率/画质/虚拟手柄等设置后点它，立刻用新配置重启 agent，\n"
            "不会退出面板、不会断开你自己的远程连接（进程本身一直在跑）。")
        b_restart.clicked.connect(self.on_restart)
        b_fw = QPushButton("放行防火墙…")
        b_fw.setToolTip("管理员放行 TCP27610（画面/控制）+ UDP27611（被发现）；"
                        "不放行的话主控端扫得到/连不上。")
        b_fw.clicked.connect(self.on_firewall)
        row = QHBoxLayout()
        row.addWidget(b_apply)
        row.addWidget(b_stop)
        row.addWidget(b_start)
        row.addWidget(b_restart)
        row.addWidget(b_fw)
        f.addRow("端口：", self.ed_port)
        f.addRow("空闲/活跃帧率：", self.ed_fps)
        f.addRow("缩放比例：", self.ed_scale)
        f.addRow("JPEG 画质：", self.ed_qual)
        f.addRow("控制口令：", self.ed_token)
        f.addRow(self.cb_pad)
        f.addRow("本机名称：", self.ed_name)
        f.addRow("录制热键：", self.ks_rec)
        f.addRow("播放热键：", self.ks_play)
        f.addRow(self.cb_disc)
        f.addRow(self.cb_autostart)
        f.addRow(row)
        return g

    def _current_hotkey_cfg(self) -> str:
        """两个捕获框 -> ini 里存的 'rec,play'（pynput 格式）。都空 = ''。"""
        rec = _qtseq_to_pynput(self.ks_rec.keySequence())
        play = _qtseq_to_pynput(self.ks_play.keySequence())
        if not (rec or play):
            return ""
        return f"{rec},{play}"

    def on_hotkey_changed(self, *_a) -> None:
        """热键改动即时生效（不用重启、不用点「保存配置」）。

        ⛔ _syncing_hk 必须挡住启动回填 setKeySequence 触发的 keySequenceChanged，
           否则打开面板瞬间就触发一次"清空热键"，把 ini 里配好的热键冲掉。
        """
        if getattr(self, "_syncing_hk", False):
            return
        val = self._current_hotkey_cfg()
        self.cfg["macro_hotkey"] = val
        try:
            save_cfg(self.cfg)
        except Exception:
            pass
        try:
            parts = [x.strip() for x in val.split(",")] if val else []
            msg = A.set_macro_hotkeys(parts[0] if parts else "",
                                      parts[1] if len(parts) > 1 else "")
            self.statusBar().showMessage(msg, 5000)
        except Exception as e:
            self.statusBar().showMessage(f"热键生效失败：{e}", 5000)

    def _collect_cfg(self) -> dict:
        """从界面控件读当前值，组装成完整配置 dict（单一来源）。

        ⛔ 同源铁律：所有「读界面→配置」都必须走这里，别在 on_apply/on_restart
        里再各抄一份字段清单 —— 加字段只改这一处。
        """
        return {
            "port": int(self.ed_port.text() or 27610),
            "fps": int(self.ed_fps.text() or 8),
            "active_fps": int(self.ed_afps.text() or 30),
            "scale": float(self.ed_scale.text() or 0.6),
            "quality": int(self.ed_qual.text() or 60),
            "no_pad": not self.cb_pad.isChecked(),
            "token": self.ed_token.text().strip(),
            # 热键由 QKeySequenceEdit 即时维护（on_hotkey_changed），这里只取现值
            "macro_hotkey": self._current_hotkey_cfg(),
            "no_discovery": not self.cb_disc.isChecked(),
            # ⛔ 以前这里把 name 落下了：改名永远不会被保存/生效
            "name": self.ed_name.text().strip(),
            # 安全三件套：改动要重启服务才生效（它们进的是 argv，不是运行时状态）
            "allow_exec": self.cb_exec.isChecked(),
            "no_audit": not self.cb_audit.isChecked(),
            "allow_ips": self.ed_ips.text().strip(),
        }

    def on_apply(self) -> None:
        try:
            self.cfg = self._collect_cfg()
        except ValueError:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "配置", "端口/帧率/缩放必须是数字")
            return
        save_cfg(self.cfg)
        # 设备名即时生效：发现广播的 info 每次现算，改 ARGS.name 就够，
        # 主控端下次扫描（或重新连）立刻看到新名字，不用重启服务
        try:
            if _SRV is not None:
                A.set_device_name(self.cfg["name"])
        except Exception:
            pass
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(
            self, "配置",
            "已保存。本机名称即时生效（主控端下次扫描可见）；"
            "端口等改动重启本程序后生效。")

    def on_stop(self) -> None:
        stop_agent_proc()
        self.refresh_status()

    def on_start(self) -> None:
        threading.Thread(target=start_agent_proc, args=(self.cfg,), daemon=True).start()
        self.refresh_status()

    def on_restart(self) -> None:
        """一步重启服务：先按界面现值保存配置，再重启 agent。

        与手动「保存配置→停止服务→启动服务」等价，但做了两件关键改进：
        - 把「读界面→写 self.cfg→save_cfg」收敛到 _collect_cfg()（同源铁律）。
        - **端口没变时走热重启**（A.restart_agent，不关 HTTP server），
          主控端正在进行的连接**不断**——纯远程场景不会再出现「点重启就
          连不上、只能到机器前手动恢复」的窘境。
        - 端口变了才回退到全量重启（必须重新 bind 端口，连接会断一次），
          这种情形弹窗明确告知。
        """
        from PySide6.QtWidgets import QMessageBox
        # 1) 收集并保存当前界面配置（含 no_pad / 端口 / 画质等）
        try:
            new_cfg = self._collect_cfg()
        except ValueError:
            QMessageBox.warning(self, "配置", "端口/帧率/缩放必须是数字")
            return
        # 2) 端口是否变化：变了必须全量重启（重新 bind），连接会断一次
        port_changed = (new_cfg["port"] != self.cfg.get("port"))
        self.cfg = new_cfg
        save_cfg(self.cfg)
        # 3) 重启
        if port_changed:
            QMessageBox.information(
                self, "重启服务",
                "端口已改动，需要全量重启（会短暂断开主控端连接，约 1~2 秒后自动恢复）。\n"
                "其余设置（虚拟手柄/画质/帧率等）走热重启，不影响连接。")
            threading.Thread(target=start_agent_proc, args=(self.cfg,), daemon=True).start()
        else:
            threading.Thread(target=restart_agent_proc, args=(self.cfg,), daemon=True).start()
        self.refresh_status()
        self.statusBar().showMessage(
            "服务已用新配置重启（端口未变，主控端连接保持不断）。", 8000)

    def on_firewall(self) -> None:
        """提权放行入站端口：TCP 端口（画面+控制）、UDP 27611（被发现）。

        不放行时典型症状：主控端「扫描局域网」扫不到这台，或手填 IP 后
        画面一直「连接中…」（2026-10-25 实测：新机器安全弹窗被点掉后
        就是这现象，agent 进程活着但谁都连不上）。
        ⛔ 命令文本取自 agent/fwrule.py（托盘「放行防火墙…」共用一份，
        别处再抄一遍改端口时会漏）。
        """
        from PySide6.QtWidgets import QMessageBox
        from agent import fwrule
        cmds = " && ".join(fwrule.netsh_commands(self._fw_port()))
        try:
            import ctypes
            if fwrule.is_admin():
                ok = fwrule.ensure_fw_rules(self._fw_port())
                if ok:
                    self.statusBar().showMessage(
                        "防火墙已放行（TCP %d / UDP 27611）" % self._fw_port(),
                        8000)
                    self._check_fw()
                    return
            else:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", "cmd.exe", f'/c "{cmds}"', None, 1)
                if rc > 32:
                    self.statusBar().showMessage(
                        "已弹出管理员命令行窗口 —— 等它执行完即可"
                        "（放行 TCP %d / UDP 27611）" % self._fw_port(), 8000)
                    from PySide6.QtCore import QTimer as _QT
                    _QT.singleShot(6000, self._check_fw)   # 放行完再查一次
                    return
            QMessageBox.warning(
                self, "防火墙",
                f"放行未完成（未提权或被拒）。可手动以管理员运行：\n{cmds}")
        except Exception as e:
            QMessageBox.warning(self, "防火墙", f"调用失败：{e}")

    def _fw_port(self) -> int:
        try:
            return int(self.ed_port.text() or self.cfg["port"])
        except Exception:
            return self.cfg["port"]

    # ------------------------------------------------------ 状态
    def _build_status_box(self) -> QWidget:
        g = QGroupBox("运行状态")
        f = QFormLayout(g)
        self.lb_state = QLabel("启动中…")
        self.lb_screen = QLabel("-")
        self.lb_backend = QLabel("-")
        self.lb_input = QLabel("-")
        self.lb_pad = QLabel("-")
        self.lb_keys = QLabel("-")
        self.lb_lan = QLabel("-")
        # 手机网页控制端（2026-12-07）：用户问「手机上想控制被控端，是用网页吗」——
        # 答案是这个地址，但**必须由面板说出来**，否则他得记住 /m 这种路径。
        # 可选中复制：手机浏览器手打 IP 很容易打错一位。
        self.lb_mobile = QLabel("-")
        self.lb_mobile.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lb_mobile.setToolTip(
            "手机/平板连同一个局域网，用浏览器打开这个地址就能看画面并操作。\n"
            "点在哪就点在哪（也可切「触摸板」模式：滑动移光标、轻点=左键、双指滚动、长按=右键）。\n"
            "⚠ 没设控制口令时，局域网内任何设备都能打开它。")
        self.lb_fw = QLabel("-")
        self.lb_autostart = QLabel("-")
        self.lb_mac = QLabel("-")
        self.lb_otp = QLabel("-")
        # 一次性授权码：被控端设了控制口令时，把这个 6 位数当面报给主控端的人，
        # 他用一次就作废（不用把长期口令透漏出去）。
        self.btn_otp = QPushButton("换一个")
        self.btn_otp.setFixedWidth(72)
        self.btn_otp.setToolTip("旧码当场作废，重新生成一个")
        self.btn_otp.clicked.connect(self._renew_otp)
        row_otp = QHBoxLayout()
        row_otp.setContentsMargins(0, 0, 0, 0)
        row_otp.addWidget(self.lb_otp, 1)
        row_otp.addWidget(self.btn_otp)
        for k, v in (("服务：", self.lb_state), ("本机屏幕：", self.lb_screen),
                     ("采集后端：", self.lb_backend), ("注入层级：", self.lb_input),
                     ("被控端手柄：", self.lb_pad), ("当前按住：", self.lb_keys),
                     ("主控机填这个：", self.lb_lan),
                     ("手机网页控制：", self.lb_mobile), ("防火墙：", self.lb_fw),
                     ("开机自启：", self.lb_autostart),
                     ("远程唤醒：", self.lb_mac)):
            f.addRow(k, v)
        f.addRow("一次性授权码：", row_otp)
        return g

    def _build_peers_box(self) -> QWidget:
        """连接与安全：谁在连这台机器 + 远程命令行/白名单/审计三个开关。

        2026-10-12 补（对照 RustDesk）。以前坐在被控机前的人对「有几路在看我」
        一无所知 —— 只有 /perf 里一个计数，还是给自己排障用的。
        """
        g = QGroupBox("连接与安全（谁在连这台机器）")
        f = QFormLayout(g)
        self.lb_peers = QLabel("暂无连接")
        self.lst_peers = QListWidget()
        self.lst_peers.setMaximumHeight(84)
        self.lst_peers.setToolTip("每一行是一路连接；选中后点「踢掉选中」就掐断它")
        b_kick = QPushButton("踢掉选中")
        b_kick.setToolTip("掐断选中的这一路（对方画面会断开，可以立刻重连）")
        b_kick.clicked.connect(self._kick_sel)
        b_kickall = QPushButton("全部踢掉")
        b_kickall.setToolTip("把所有正在看 / 正在控制的连接全部掐断")
        b_kickall.clicked.connect(self._kick_all)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(b_kick)
        row.addWidget(b_kickall)
        row.addStretch(1)

        self.cb_exec = QCheckBox("允许远程命令行（主控端可跑 /exec）")
        self.cb_exec.setToolTip(
            "默认关闭：这是能让别人在你机器上跑程序的功能。\n"
            "勾上并**重启服务**后主控端才能用（且仍需控制口令）。\n"
            "默认 exec 模式不经 shell，没有 & | > 的注入面。")
        self.cb_exec.setChecked(bool(self.cfg.get("allow_exec", False)))
        self.cb_audit = QCheckBox("记录连接审计日志（谁在什么时候连过）")
        self.cb_audit.setToolTip("追加写到 logs/connections.log（JSONL，可回溯）")
        self.cb_audit.setChecked(not bool(self.cfg.get("no_audit", False)))
        self.ed_ips = QLineEdit(str(self.cfg.get("allow_ips", "") or ""))
        self.ed_ips.setPlaceholderText("如 192.168.1.0/24, 192.168.1.107（留空=不限制）")
        self.ed_ips.setToolTip(
            "只放行名单里的主控机 IP。\n"
            "⛔ 写错的那一项（比如 192.168.1.0/33）会被忽略，启动时控制台有提示 —— "
            "别让「我明明限制了」变成假的。")

        f.addRow("当前连接：", self.lb_peers)
        f.addRow(self.lst_peers)
        f.addRow(row)
        f.addRow(self.cb_exec)
        f.addRow(self.cb_audit)
        f.addRow("来源白名单：", self.ed_ips)
        return g

    # ------------------------------------------------------ 踢连接
    def _peers_cur_id(self) -> int:
        it = self.lst_peers.currentItem()
        try:
            return int(it.data(Qt.UserRole)) if it is not None else -1
        except Exception:
            return -1

    def _kick_sel(self) -> None:
        it = self.lst_peers.currentItem()
        if it is None:
            self.statusBar().showMessage("先在列表里选中一路连接", 3000)
            return
        try:
            cid = int(it.data(Qt.UserRole))
            ok = A.kick_peer(cid)          # 进程内直接调，不走 HTTP（UI 线程铁律）
        except Exception as e:
            self.statusBar().showMessage(f"踢掉失败：{e}", 5000)
            return
        self.statusBar().showMessage(
            f"已掐断 #{cid}" if ok else "这一路已经断了", 4000)
        self.refresh_status()

    def _kick_all(self) -> None:
        try:
            n = A.kick_all_peers()
        except Exception as e:
            self.statusBar().showMessage(f"踢掉失败：{e}", 5000)
            return
        self.statusBar().showMessage(f"已掐断 {n} 路连接", 4000)
        self.refresh_status()

    def _refresh_peers(self, st: dict) -> None:
        """刷新连接列表。

        ⛔ 只在内容真的变了才重建：定时器 1.5s 一次，无脑 clear()+add 会把用户
           刚选中的行冲掉、滚动条弹回顶部 —— 想踢人时点不动就是这个原因。
        ⛔ 行文本里**不放"已连多少秒"**：那会让签名每秒都变，等于没有上面这条保护。
        """
        p = st.get("peers") or {}
        items = p.get("peers") or []
        n = int(p.get("n", 0) or 0)
        # ⛔ 「控制」人数用 controls（按真实发过输入指令判），不用 peers.control
        #    —— 后者是按 fps/尺寸猜的标签，控制窗刚开还没操作时会误显示。
        ctl = st.get("controls") or {}
        ctrl = int(ctl.get("n", 0) or 0)
        names = [str(x) for x in (ctl.get("names") or [])]
        if n:
            who = ("：" + "、".join(names[:3])) if names else ""
            self.lb_peers.setText(
                f"{n} 路（控制 {ctrl} 人 · 观看 {max(0, n - ctrl)} 路）{who}")
        else:
            self.lb_peers.setText("暂无连接")
        sig = "|".join(f"{d.get('id')}:{d.get('kind')}:{d.get('peer')}:"
                       f"{d.get('fps')}:{d.get('scale')}" for d in items)
        if sig == getattr(self, "_peers_sig", None):
            return
        self._peers_sig = sig
        cur = self._peers_cur_id()
        self.lst_peers.clear()
        for d in items:
            kind = "控制" if d.get("kind") == "control" else "观看"
            it = QListWidgetItem(
                f"#{d.get('id')} {kind} · {d.get('peer') or '?'} · "
                f"{d.get('fps', 0)}fps · 缩放 {d.get('scale', 0)}")
            it.setData(Qt.UserRole, int(d.get("id", 0)))
            self.lst_peers.addItem(it)
            if int(d.get("id", 0)) == cur:
                self.lst_peers.setCurrentItem(it)

    def _renew_otp(self) -> None:
        try:
            A._new_otp()
            self.refresh_status()
            self.statusBar().showMessage("已生成新的一次性授权码（旧码作废）", 5000)
        except Exception as e:
            self.lb_otp.setText(f"生成失败：{e}")

    def refresh_status(self) -> None:
        try:
            st = A.status_dict()
        except Exception:
            self.lb_state.setText("未启动")
            return
        self.lb_state.setText(f"运行中（端口 {A.ARGS.port}）" if _SRV is not None
                              else "已停止")
        # ⛔ 最小化后多个被控端面板都堆在任务栏，标题全一样分不清谁是谁。
        #   把「设备名@IP」写进标题（最小化时任务栏一眼可辨），正常显示也无害。
        try:
            who = str(st.get("name") or "").strip()
            ip = A._lan_ip() if (_SRV is not None) else ""
            who = f"{who}@{ip}" if (who and ip) else (who or ip)
            title = "ControlWall 被控端（带宏）"
            self.setWindowTitle(f"{title} — {who}" if who else title)
            if self._tray is not None:
                self._tray.setToolTip(f"ControlWall 被控端（{who}）" if who
                                      else "ControlWall 被控端")
        except Exception:
            pass
        sw, sh = st.get("screen", [0, 0])
        ms = st.get("monitors") or []
        if len(ms) > 1:
            cur = st.get("monitor", 0)
            self.lb_screen.setText(
                f"{sw}×{sh}（第 {(cur + 1) if cur >= 0 else 1} 屏 / 共 {len(ms)} 块，"
                f"主控端「显示器 ▾」可切）")
        else:
            self.lb_screen.setText(f"{sw}×{sh}")
        self.lb_backend.setText(st.get("backend", "-"))
        self.lb_input.setText(st.get("input_backend", "-"))
        pad = st.get("pad", {})
        # 文案与主控端两个手柄窗口对齐（"被控端手柄：…"），否则用户看到
        # 「Xbox360 玩家 1」和「已就绪（虚拟手柄 60Hz）」会以为是两件事。
        if pad.get("available"):
            self.lb_pad.setText(
                f"已就绪（Xbox360 玩家 {pad.get('player')} · {pad.get('hz', '?')}Hz）"
                if pad.get("player") else "已就绪（未被主控端占用）")
        else:
            self.lb_pad.setText("不可用（" + str(pad.get("reason", "")) + "）")
        self.lb_keys.setText(f"键 {st.get('keys',0)} / 钮 {st.get('buttons',0)}"
                             f"（静默 {st.get('silence',0)}s）")
        # 主控端要连的地址 + 是否可被扫描发现
        try:
            ip = A._lan_ip()
            port = int(A.ARGS.port) if A.ARGS else self.cfg["port"]
            bc = getattr(A, "_BEACON", None)
            disc = "可被扫描发现" if (bc is not None and bc.running) else "不可被发现"
            self.lb_lan.setText(f"{ip}:{port}（{disc}）")
            # 手机地址只在服务真跑着时给：服务停了还显示个链接，
            # 用户手机上打开就是"无法访问"，反而以为功能坏了。
            self.lb_mobile.setText(
                f"http://{ip}:{port}/m　（手机浏览器打开，点哪控哪）"
                if _SRV is not None else "（服务未启动）")
        except Exception:
            self.lb_lan.setText("-")
            self.lb_mobile.setText("-")
        # 远程唤醒：主控端靠 MAC 发魔术包叫醒这台机器。这里显示 MAC，
        # 同时把"还得在网卡/BIOS 里开 WoL"这个前提写在 tooltip 里 ——
        # 否则用户点了唤醒没反应，就会以为功能坏了（实际是机器没开 WoL）。
        try:
            mac = st.get("mac") or ""
        except Exception:
            mac = ""
        if mac:
            self.lb_mac.setText(mac)
            self.lb_mac.setStyleSheet("")
        else:
            self.lb_mac.setText("未取到 MAC（不影响控制，仅无法远程唤醒）")
            self.lb_mac.setStyleSheet("color:#e53935;")
        try:
            from agent.wol import wol_enabled_hint
            self.lb_mac.setToolTip(wol_enabled_hint())
        except Exception:
            pass
        # 一次性授权码（只在设了控制口令时才有意义）
        try:
            ot = st.get("otp") or {}
            if ot.get("otp"):
                self.lb_otp.setText(f"{ot['otp']}　（{int(ot.get('left', 0))}s 内有效，"
                                    f"用一次即作废）")
                self.lb_otp.setStyleSheet("font-weight:600; font-size:14px;")
                self.btn_otp.setVisible(True)
            else:
                self.lb_otp.setText("未启用：这台没设控制口令，主控端可直接连")
                self.lb_otp.setStyleSheet("color:#9fb0c0;")
                self.btn_otp.setVisible(False)
        except Exception:
            pass
        # 连接可见性（谁在连我）—— 单独 try：这一块出错绝不许把上面整片状态
        # 一起带走（一次 AttributeError 让面板停止刷新，症状是"面板不更新"）。
        try:
            self._refresh_peers(st)
        except Exception:
            pass
        # 录制结束（热键②/主控③触发）→ 恢复被最小化的面板（1.5s 内必然轮到）
        try:
            if getattr(self, "_was_rec", False) and \
                    not (A.MACRO.recording if A.MACRO else False):
                self._restore_after_rec()
        except Exception:
            pass
        # 有主控端开始控制本机 → 自动把最小化的面板还原弹出
        #（用户报：被控端最小化后，主控端双击格子，被控端窗口不自动弹出，
        #   被控端使用者根本不知道有人在控制）。检测 control 数从 0 → >0。
        try:
            self._auto_restore_on_control(st)
        except Exception:
            pass

    def _auto_restore_on_control(self, st: dict) -> None:
        """有主控端开始「控制」本机时，把最小化的面板还原到前台。

        判据：peers 里的 control 连接数从 0 变成 >0（观看不算，只看控制）。
        ⛔ 只在「确实被最小化/隐藏」时才还原，否则每次轮询都抢前台、
        打断用户正在做的事。还原一次后记下当前 control 数，避免同一路
        控制反复触发（等它断开归零后，下一次控制还能再次唤起）。
        """
        try:
            peers = st.get("peers") or {}
            n_ctrl = int(peers.get("control", 0) or 0)
        except Exception:
            return
        prev = int(getattr(self, "_ctrl_count", 0) or 0)
        self._ctrl_count = n_ctrl
        if n_ctrl <= prev:
            return                       # 没有新增控制者（或已处理过）
        # 面板不可见（最小化/收回托盘）才需要还原；正常显示时别抢前台
        try:
            if self.isMinimized() or not self.isVisible():
                self.showNormal()
                self.raise_()
                self.activateWindow()
                self.statusBar().showMessage(
                    f"有主控端正在控制本机（{n_ctrl} 路）—— 已自动弹出面板", 6000)
                if self._tray is not None:
                    self._tray.showMessage(
                        "ControlWall 被控端",
                        f"有主控端开始控制本机（{n_ctrl} 路）。\n"
                        "要中断：在「连接」列表里踢掉它。",
                        QSystemTrayIcon.Warning, 8000)
        except Exception:
            pass

    def _restore_after_rec(self) -> None:
        """录制结束后把窗口从最小化恢复回来。

        恢复路径有三条，②③不经过本面板，只能靠 refresh_status 轮询兜住：
          ① 面板「停止并保存」按钮
          ② 录制热键（窗口最小化时唯一的停止入口）
          ③ 主控端发 macro stop（走 HTTP，record_stop 在另一个线程）
        """
        if not getattr(self, "_was_rec", False):
            return
        self._was_rec = False
        try:
            self.showNormal()
            self.raise_()
            self.activateWindow()
            self.statusBar().showMessage("录制已结束，窗口已恢复", 4000)
        except Exception:
            pass

    def _check_fw(self) -> None:
        """查一次入站放行规则在不在。

        典型事故：被控端程序明明开着，主控端却「扫描局域网」扫不到、手填 IP
        画面一直「连接中…」—— 八成是 Windows 防火墙把入站 TCP 27610 /
        UDP 27611 挡了（2026-10-25 新机器实测：进程活着、RDP 通、
        27610 丢包）。这里开机就查一次，没放行就把提示顶到状态区
        （放行要管理员，不能偷偷弹 UAC）。
        ⛔ 判定逻辑取自 agent/fwrule.py（与静默版托盘提示同源）。
        """
        from agent import fwrule
        has = fwrule.rules_present(self._fw_port())
        if has:
            self.lb_fw.setStyleSheet("")
            self.lb_fw.setText("已放行 TCP/UDP（主控端可扫到本机）")
        else:
            self.lb_fw.setStyleSheet("color:#e53935; font-weight:600;")
            self.lb_fw.setText("未放行 —— 主控端可能扫不到/连不上本机，"
                               "点上面的「放行防火墙…」")

    # ------------------------------------------------------ 宏管理
    def _build_macro_box(self) -> QWidget:
        g = QGroupBox("本机宏（录制/回放全在本机，脱离主控）")
        v = QVBoxLayout(g)

        src = QHBoxLayout()
        self.rb_local = QRadioButton("录本机真实键鼠")
        self.rb_remote = QRadioButton("录主控发来的指令")
        self.rb_local.setChecked(True)
        self.rb_local.toggled.connect(
            lambda _: setattr(self, "_rec_source", "local" if self.rb_local.isChecked() else "remote"))
        src.addWidget(self.rb_local)
        src.addWidget(self.rb_remote)
        v.addLayout(src)

        btns = QHBoxLayout()
        self.b_rec = QPushButton("● 开始录制")
        self.b_stop_rec = QPushButton("■ 停止并保存")
        self.b_play = QPushButton("▶ 播放")
        self.b_stop_play = QPushButton("⏹ 停止播放")
        self.b_edit = QPushButton("✎ 编辑")
        self.b_edit.setToolTip("逐事件编辑选中的宏：改每步间隔（ms 级）、插按键、删事件")
        self.b_del = QPushButton("🗑 删除")
        self.b_rec.clicked.connect(self.on_rec)
        self.b_stop_rec.clicked.connect(self.on_stop_rec)
        self.b_play.clicked.connect(self.on_play)
        self.b_stop_play.clicked.connect(self.on_stop_play)
        self.b_edit.clicked.connect(self.on_edit)
        self.b_del.clicked.connect(self.on_del)
        for b in (self.b_rec, self.b_stop_rec, self.b_play,
                  self.b_stop_play, self.b_edit, self.b_del):
            btns.addWidget(b)
        v.addLayout(btns)

        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("停止录制时填写宏名称（留空=自动命名）")
        v.addWidget(self.ed_name)

        self.lst = QListWidget()
        self.lst.itemDoubleClicked.connect(lambda _: self.on_play())
        v.addWidget(self.lst)

        # ---- 注入通道选择 ----
        row = QHBoxLayout()
        row.addWidget(QLabel("宏注入通道"))
        self.cb_channel = QComboBox()
        for value, label, needs_driver, detail in A.BACKEND_CHOICES:
            # ⚠️⛔ 通道值存在 UserRole（currentData() 默认读它）。
            #    附加信息绝不能也写 UserRole —— 会把通道值覆盖掉，
            #    症状是下拉框能点、切档却毫无反应且零报错。
            self.cb_channel.addItem(label, value)
            idx = self.cb_channel.count() - 1
            self.cb_channel.setItemData(idx, detail, Qt.ToolTipRole)
            if needs_driver:
                self.cb_channel.setItemData(idx, "需要内核组件", Qt.UserRole + 1)
        self.cb_channel.currentIndexChanged.connect(self.on_channel)
        row.addWidget(self.cb_channel, 1)
        v.addLayout(row)

        self.lb_channel = QLabel("")
        self.lb_channel.setStyleSheet("color:#6b7f99; font-size:11px")
        self.lb_channel.setWordWrap(True)
        v.addWidget(self.lb_channel)

        drv = QHBoxLayout()
        self.b_drv = QPushButton("安装内核注入组件…")
        self.b_drv.setToolTip(
            "内核级输入组件（需要管理员权限，装完需重启电脑）。\n"
            "装上之后宏回放走内核通道，事件不带注入标记。\n"
            "不装也能用 —— 会自动回落到系统自带注入。")
        self.b_drv.clicked.connect(self.on_driver)
        drv.addWidget(self.b_drv)
        drv.addStretch(1)
        v.addLayout(drv)

        self._syncing_channel = True
        try:
            i = self.cb_channel.findData(str(self.cfg.get("macro_backend", "auto")))
            if i >= 0:
                self.cb_channel.setCurrentIndex(i)
        finally:
            # ⛔ 必须复位：置了不还，on_channel 就永远早退，下拉框点了没反应
            #    且不报错（静默版踩过这个坑）。
            self._syncing_channel = False

        self.refresh_macros()
        return g

    def on_channel(self, _idx=None) -> None:
        """切换宏注入通道并写回配置（下次启动沿用）。"""
        if getattr(self, "_syncing_channel", False):
            return
        val = str(self.cb_channel.currentData() or "auto")
        try:
            msg = A.set_macro_mode(val)
        except Exception as e:
            msg = f"切换失败：{e}"
        self.cfg["macro_backend"] = val
        try:
            save_cfg(self.cfg)
        except Exception:
            pass
        self.statusBar().showMessage(msg, 6000)
        self._refresh_channel_text()

    def _refresh_channel_text(self) -> None:
        """可用性标注 + 实际生效通道。不可用项**不置灰**（要能选中才看得到原因）。"""
        cur = str(self.cb_channel.currentData() or "auto")
        rows = []
        for value, label, _nd, _detail in A.BACKEND_CHOICES:
            ok = A.macro_backend_available(value)
            mark = "" if ok else "（当前不可用）"
            rows.append(("▶ " if value == cur else "　") + label + mark)
        gate = A.macro_play_gate()
        txt = "　".join(rows) + f"\n实际生效：{A.macro_backend_name()}"
        if gate:
            txt += "\n⚠ " + gate
        self.lb_channel.setText(txt)

    def on_driver(self) -> None:
        """安装/查询内核注入组件（与静默版同一逻辑，文案一致）。"""
        try:
            from agent import driver_setup as DS
        except Exception as e:
            QMessageBox.warning(self, "内核组件", f"模块不可用：{e}")
            return
        st = DS.status()
        if st["state"] == "ready":
            QMessageBox.information(self, "内核组件",
                                    "已安装并生效，宏正在走内核通道。")
            return
        if st["state"] == "installed_needs_reboot":
            box = QMessageBox(self)
            box.setWindowTitle("内核组件")
            box.setText("内核组件已安装，需要重启电脑才生效。\n\n"
                        "现在宏仍在用系统自带注入，重启后会自动切换。")
            box.setInformativeText("要现在重启吗？")
            box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            if box.exec() == QMessageBox.Yes:
                import subprocess
                subprocess.run(["shutdown", "/r", "/t", "0"])
            return
        ans = QMessageBox.question(
            self, "内核组件",
            "安装内核注入组件？\n\n"
            "· 需要管理员权限\n"
            "· 装完需要重启电脑才生效\n"
            "· Secure Boot 开启的机器装不上（组件未签名）\n\n"
            "不装也能正常用宏，只是走系统自带注入。")
        if ans != QMessageBox.Yes:
            return
        import os
        import ctypes
        exe = DS._installer_path()
        if not exe:
            QMessageBox.warning(self, "内核组件",
                                "找不到内置安装器（缺少 driver/install-interception.exe）")
            return
        try:
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, "/install", os.path.dirname(exe), 1)
        except Exception as e:
            QMessageBox.warning(self, "内核组件", f"提权失败：{e}")
            return
        if rc > 32:
            self.statusBar().showMessage(
                "安装器已启动 —— 等它跑完，然后重启电脑生效", 8000)
            QMessageBox.information(
                self, "内核组件",
                "安装器已启动（可能弹了管理员确认）。\n\n"
                "完成后请重启电脑。现在宏仍走系统自带注入，重启后自动切换。")
        else:
            QMessageBox.warning(
                self, "内核组件",
                f"未能提权启动安装器（代码 {rc}）。\n\n"
                f"可手动以管理员身份运行：\n{exe} /install")

    def refresh_macros(self) -> None:
        cur = self.lst.currentRow()
        self.lst.clear()
        try:
            snaps = A.MACRO.list() if A.MACRO else []
        except Exception:
            snaps = []
        for m in snaps:
            self.lst.addItem(
                f"{m['name']}  | {m['events']} 事件 / {m['ms']}ms / "
                f"{'本机' if m['source']=='local' else '远程'} / {m['created']}")
        if 0 <= cur < self.lst.count():
            self.lst.setCurrentRow(cur)
        playing = A.MACRO.playing if A.MACRO else None
        self.b_stop_play.setEnabled(bool(playing))
        self.b_rec.setEnabled(not (A.MACRO.recording if A.MACRO else False))
        try:
            self._refresh_channel_text()
        except Exception:
            pass

    def on_rec(self) -> None:
        if A.MACRO is None:
            return
        self.ed_name.clear()
        msg = A.MACRO.record_start(self._rec_source)
        self.statusBar().showMessage(msg, 4000)
        self.refresh_macros()
        # ⛔ 本机录制 = 录的是真实键鼠，本面板自己留在前台就会被录进去
        #    （点"开始录制"那一下、切出去的每一次点击全成宏事件）。
        #    所以源=local 且真的开始录了：立即最小化，录完由 refresh_status 轮询恢复。
        #    恢复入口是「录制热键」（录本机时窗口已最小化，只能靠热键停止）。
        if A.MACRO.recording and self._rec_source == "local":
            self._was_rec = True
            self.showMinimized()

    def on_stop_rec(self) -> None:
        if A.MACRO is None:
            return
        name = self.ed_name.text().strip()
        self.statusBar().showMessage(A.MACRO.record_stop(name), 4000)
        self.refresh_macros()
        self._restore_after_rec()

    def on_play(self) -> None:
        if A.MACRO is None:
            return
        item = self.lst.currentItem()
        if item is None:
            return
        name = item.text().split("  |")[0].strip()
        # 走 A.macro_play（带通道自检），不直接调 MACRO.play
        self.statusBar().showMessage(A.macro_play(name), 6000)
        self.refresh_macros()

    def on_stop_play(self) -> None:
        if A.MACRO is None:
            return
        self.statusBar().showMessage(A.MACRO.stop(), 4000)
        self.refresh_macros()

    def on_del(self) -> None:
        if A.MACRO is None:
            return
        item = self.lst.currentItem()
        if item is None:
            return
        name = item.text().split("  |")[0].strip()
        self.statusBar().showMessage(A.MACRO.delete(name), 4000)
        self.refresh_macros()

    def on_edit(self) -> None:
        """打开宏编辑器（罗技式：逐事件改间隔 / 插按键 / 删事件）。"""
        if A.MACRO is None:
            return
        item = self.lst.currentItem()
        if item is None:
            self.statusBar().showMessage("先在列表里选中一个宏再点「编辑」", 3000)
            return
        name = item.text().split("  |")[0].strip()
        try:
            meta = A.MACRO.load_meta(name)
        except Exception as e:
            QMessageBox.warning(self, "宏编辑", f"读取宏失败：{e}")
            return
        dlg = MacroEditorDialog(name, meta, self)
        if dlg.exec() == QDialog.Accepted:
            self.refresh_macros()
            self.statusBar().showMessage(f"宏 {name} 已更新", 4000)

    def _build_note(self) -> QWidget:
        w = QLabel("提示：主控端（屏幕墙）填本机 IP + 端口 27610 即可接管这台电脑；"
                   "双击格子键鼠接管，右键🎮打开虚拟手柄。\n"
                   "勾了「开机自动启动」后，下次登录会自动静默运行（无窗口），"
                   "右下角托盘图标可开面板 / 退出。")
        w.setWordWrap(True)
        w.setStyleSheet("color:#6b7f99; font-size:11px")
        return w

    def closeEvent(self, ev) -> None:
        # 关窗前先松开本机所有被注入的键/钮：否则关掉程序的瞬间，
        # 主控端刚按下还没松开的键会一直卡在本机（要等 6s 看门狗兜底）。
        try:
            A.release_all()
        except Exception:
            pass
        # ⛔⛔ 退出语义必须分清三态，不能只看 self._startup：
        #   ① 有托盘（自启静默 或 托盘可用）→ 关窗只是收回托盘，服务继续跑
        #   ② 无托盘                        → 窗口是唯一入口，关窗必须真退出
        #      （原来②被归到"自启才收回托盘"，于是无托盘环境下关窗 = 服务被静默杀掉，
        #        而 setQuitOnLastWindowClosed(True) 又让进程留下，用户两头都懵）
        #   ③ 手动启动 + 有托盘 → 关窗应当**确认后再真退出**，不能一声不响把服务停了
        if self._tray is not None and self._startup:
            ev.ignore()
            self.hide()
            self._tray.showMessage(
                "ControlWall 被控端", "已收回托盘，服务仍在运行"
                "（要停止：右键托盘图标 → 退出）",
                QSystemTrayIcon.Information, 2500)
            return
        if not self._confirm_real_exit():
            ev.ignore()
            return
        stop_agent_proc()
        if self._tray is not None:
            self._tray.hide()
        super().closeEvent(ev)

    def _confirm_real_exit(self) -> bool:
        """真退出的二次确认：停服务 = 别人再也连不上这台机器，误点代价太大。"""
        if os.environ.get("CW_NO_EXIT_CONFIRM") == "1":
            return True
        from PySide6.QtWidgets import QMessageBox
        try:
            r = QMessageBox.question(
                self, "退出确认",
                "退出会停止被控服务，这台机器将**无法再被远程接管**。\n\n"
                "确定要退出吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            return r == QMessageBox.Yes
        except Exception:
            return True

    # ------------------------------------------------------ 最小化 / 恢复
    def changeEvent(self, ev) -> None:
        """最小化必须给回执。

        原因：被控端点"最小化"后窗口还在任务栏，服务照跑。用户此前无法判断
        "我关掉的是窗口还是程序"——这正是"不知道是否退出"的另一半。
        """
        try:
            if ev.type() == QEvent.Type.WindowStateChange:
                now_min = self.isMinimized()
                if now_min != getattr(self, "_was_min", False):
                    self._was_min = now_min
                    if now_min:
                        self._announce_alive("已最小化到后台，被控服务仍在运行"
                                             "（要停止：托盘图标右键 → 退出）")
                    else:
                        self.statusBar().showMessage("已从最小化恢复", 3000)
        except Exception:
            pass
        super().changeEvent(ev)

    def _announce_alive(self, text: str) -> None:
        """状态广播：托盘气泡 + 状态栏（无托盘时至少还有状态栏）。"""
        try:
            self.statusBar().showMessage(text, 5000)
        except Exception:
            pass
        try:
            if self._tray is not None:
                self._tray.showMessage("ControlWall 被控端", text,
                                       QSystemTrayIcon.Information, 4000)
        except Exception:
            pass


def main() -> int:
    # ⛔ 单实例守卫已提前到模块顶层（import agent.agent 之前），
    #    这里不再重复抢互斥量 —— 否则第二次 CreateMutexW 会误判为
    #    "已有实例"而把自己退出。见文件顶部注释（2026-12-02 事故）。
    from PySide6.QtWidgets import QApplication
    startup = "--startup" in sys.argv[1:]      # 开机自启拉起来的：静默托盘
    app = QApplication(sys.argv)
    app.setApplicationName("ControlWall 被控端")
    # 自启模式关窗只是收回托盘，不能因此退出进程
    app.setQuitOnLastWindowClosed(not startup)
    win = AgentWindow(startup=startup)
    if (not startup) or win._tray is None:
        win.show()          # 托盘不可用时必须有窗口，否则进程在后台没法管
    else:
        win._tray.showMessage(
            "ControlWall 被控端", "已随开机自动运行（服务已启动）\n"
            "双击托盘图标打开面板，右键可退出",
            QSystemTrayIcon.Information, 4000)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
