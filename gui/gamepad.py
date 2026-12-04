# -*- coding: utf-8 -*-
"""主控端「真手柄」——插在 1 号机上的物理手柄，同时驱动所有被控机的虚拟手柄。

为什么用 ctypes 直调 XInput 而不是装 pygame/inputs
------------------------------------------------
* XInput 是 Windows 系统自带（xinput1_4.dll），打包进 exe 不需要额外依赖，
  装了也不会有 DLL 找不到的打包事故。
* 轮询延迟可控（默认 120Hz），不像 SDL 那样要先 pump 事件队列。
* 覆盖 Xbox 360 / Xbox One / Xbox Series 以及绝大多数国产手柄的 XInput 模式。

数据流
------
  GamepadPoller(线程)  --stateChanged-->  PadBroadcaster  --HTTP /input-->  各被控机
  每帧发的是**整包状态** {"op":"pad", buttons:[...], lt,rt,lx,ly,rx,ry}，
  被控端 agent 的 _pad_apply 会先 neutral() 再全量写入，丢包也能自愈。

防卡原则（与虚拟手柄端一致）
----------------------------
* 松手/停止/断连/关窗 —— 一律补发 pad_reset（被控端回中，角色不会一直跑）
* 状态没变化也每 500ms 重发一次（续命被控端 10s 看门狗 + 修复被丢弃的包）
"""
from __future__ import annotations

import ctypes
import time
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QPushButton,
                               QRadioButton, QVBoxLayout)

from .input import InputSender
from .padwidget import QSS_HINT, QSS_STATUS, QSS_TARGET

# ---------------------------------------------------------------- XInput
_DLL_NAMES = ("xinput1_4", "xinput1_3", "xinput9_1_0", "xinput1_2")


class _XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_ushort),
        ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte),
        ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short),
        ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class _XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong),
                ("Gamepad", _XINPUT_GAMEPAD)]


# XInput 位掩码 -> agent/pad.py 认识的键名（norm_btn 能直接吃下）
_BTN_BITS = [
    (0x0001, "dpad_up"), (0x0002, "dpad_down"),
    (0x0004, "dpad_left"), (0x0008, "dpad_right"),
    (0x0010, "start"), (0x0020, "back"), (0x0400, "guide"),
    (0x0040, "ls"), (0x0080, "rs"),
    (0x0100, "lb"), (0x0200, "rb"),
    (0x1000, "a"), (0x2000, "b"), (0x4000, "x"), (0x8000, "y"),
]

_THUMB_DZ = 7849        # XINPUT_GAMEPAD_LEFT_THUMB_DEADZONE（右摇杆同值）
_TRIGGER_DZ = 30        # 扳机轻触死区


def _norm_thumb(v: int) -> float:
    v = max(-32768, min(32767, int(v)))
    if abs(v) < _THUMB_DZ:
        return 0.0
    sign = 1 if v > 0 else -1
    span = 32767 - _THUMB_DZ
    return max(-1.0, min(1.0, sign * (abs(v) - _THUMB_DZ) / span))


class XInput:
    """XInput 薄封装；取不到 DLL 时 available=False，界面给出明确提示。"""

    def __init__(self) -> None:
        self.dll = None
        self.name = ""
        self.error = ""
        for n in _DLL_NAMES:
            try:
                d = ctypes.WinDLL(n)          # type: ignore[attr-defined]
                d.XInputGetState.restype = ctypes.c_uint
                d.XInputGetState.argtypes = [ctypes.c_uint,
                                             ctypes.POINTER(_XINPUT_STATE)]
                self.dll, self.name = d, n
                break
            except Exception as e:
                self.error = f"{n}: {e}"
        self._st = _XINPUT_STATE()

    @property
    def available(self) -> bool:
        return self.dll is not None

    def read(self, index: int) -> Optional[dict]:
        """读一个玩家号（0~3）的状态；未连接返回 None。"""
        if not self.available:
            return None
        if self.dll.XInputGetState(index, ctypes.byref(self._st)) != 0:
            return None
        g = self._st.Gamepad
        btns = [name for bit, name in _BTN_BITS if g.wButtons & bit]
        lt = 0 if g.bLeftTrigger < _TRIGGER_DZ else g.bLeftTrigger / 255.0
        rt = 0 if g.bRightTrigger < _TRIGGER_DZ else g.bRightTrigger / 255.0
        return {
            "buttons": btns,
            "lt": round(min(1.0, lt), 3), "rt": round(min(1.0, rt), 3),
            "lx": round(_norm_thumb(g.sThumbLX), 3),
            "ly": round(_norm_thumb(g.sThumbLY), 3),
            "rx": round(_norm_thumb(g.sThumbRX), 3),
            "ry": round(_norm_thumb(g.sThumbRY), 3),
        }


def connected_indices(x: XInput) -> list:
    return [i for i in range(4) if x.read(i) is not None]


# ---------------------------------------------------------------- 轮询线程
class GamepadPoller(QThread):
    """固定频率轮询物理手柄，状态变化立刻上报，静止时 500ms 续命一包。"""

    stateChanged = Signal(dict)     # 完整状态包
    lostConnection = Signal()       # 手柄掉了（必须让远端回中）

    def __init__(self, index: int = 0, hz: int = 120, parent=None) -> None:
        super().__init__(parent)
        self.index = index
        self.hz = max(30, min(240, int(hz)))
        self._x = XInput()
        self._stop = False

    def xinput(self) -> XInput:
        return self._x

    def stop(self) -> None:
        self._stop = True
        self.wait(1500)

    def run(self) -> None:
        if not self._x.available:
            return
        last: Optional[dict] = None
        last_beat = 0.0
        missed = 0
        interval = 1.0 / self.hz
        while not self._stop:
            st = self._x.read(self.index)
            if st is None:
                missed += 1
                if missed >= 30 and last is not None:
                    self.lostConnection.emit()
                    last = None
                time.sleep(0.05)
                continue
            missed = 0
            now = time.time()
            if st != last or now - last_beat > 0.5:
                last, last_beat = st, now
                self.stateChanged.emit(st)
            time.sleep(interval)


# ---------------------------------------------------------------- 广播器
class PadBroadcaster(QObject):
    """把一包手柄状态同时发给若干台被控机（每台一条 keep-alive 连接）。"""

    error = Signal(str)     # "http://ip:port → 失败原因"（2026-12-02：以前完全静默，
                            # 403/连不上用户什么都看不到，排查手柄失效全靠猜）

    def __init__(self, token: str = "", parent=None) -> None:
        super().__init__(parent)
        self.token = token or ""
        self._senders: dict = {}

    def set_token(self, token: str) -> None:
        self.token = token or ""

    def _sender(self, base: str) -> InputSender:
        s = self._senders.get(base)
        if s is None:
            s = InputSender(base, self.token)
            # ⛔ InputSender.error 必须接到有人听的地方：手柄路径以前没人连这个
            #    信号，被控端 403（口令不对）或连不上时主控端毫无表现，
            #    表面就是"键鼠好好的、手柄就是没反应"。
            s.error.connect(lambda msg, b=base: self.error.emit(f"{b} → {msg}"))
            self._senders[base] = s
        return s

    def dispatch(self, bases: list, st: dict) -> None:
        op = {"op": "pad"}
        if self.token:
            op["token"] = self.token
        op.update(st)
        for b in bases:
            try:
                self._sender(b).send(op)
            except Exception:
                pass

    def reset(self, bases: Optional[list] = None) -> None:
        """回中：停止控制/切换目标/关窗都必须调，否则远端角色会一直跑。"""
        targets = bases if bases is not None else list(self._senders.keys())
        for b in targets:
            try:
                s = self._senders.get(b) or InputSender(b, self.token)
                s.send({"op": "pad_reset"})
            except Exception:
                pass

    def drop(self, keep: list) -> None:
        """目标列表变了：给不再控制的机器补发回中，再回收连接。"""
        keep = set(keep)
        for b in list(self._senders.keys()):
            if b not in keep:
                self.reset([b])
                self._senders.pop(b, None)

    def close(self) -> None:
        self.reset()
        self._senders.clear()


# ---------------------------------------------------------------- 面板
class GamepadPanel(QDialog):
    """主控手柄面板：选玩家号、选目标（全部/仅焦点）、看实时状态。

    ⛔ 两套手柄的命名刻意区分开（2026-12-04 用户反馈"手柄 UI 混乱"）：
       本类 = **插在主控机上的物理手柄**，广播给多台被控机；
       gui/padwidget.PadWindow = **用鼠标点出来的虚拟手柄**，只对一台。
       标题、第一行(目标)、第二行(状态)、提示文案、配色都对齐，避免看起来
       像两个不相干的功能。真正的手柄状态（被控端可用性）只在被控端看得到，
       所以这里显示的是**发送侧**状态：目标哪几台、按下了什么。
    """

    def __init__(self,
                 hosts_provider: Callable[[], list],
                 focus_provider: Callable[[], Optional[str]],
                 token: str = "",
                 parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("主控手柄（物理手柄 → 被控机的虚拟手柄）")
        self.setWindowFlags(self.windowFlags() | Qt.Tool)
        self.resize(440, 380)

        self._hosts_provider = hosts_provider
        self._focus_provider = focus_provider
        self._bases: list = []
        self._running = False
        self.poller: Optional[GamepadPoller] = None
        self.bcast = PadBroadcaster(token, self)
        self.bcast.error.connect(self._on_send_error)
        self._last_state: Optional[dict] = None

        v = QVBoxLayout(self)

        self.lb_target = QLabel("目标：未启用")
        self.lb_target.setStyleSheet(QSS_TARGET)
        self.lb_target.setWordWrap(True)
        v.addWidget(self.lb_target)
        self.lb_state = QLabel("主控手柄：（未启用）")
        self.lb_state.setStyleSheet(QSS_STATUS)
        self.lb_state.setWordWrap(True)
        v.addWidget(self.lb_state)

        row = QHBoxLayout()
        row.addWidget(QLabel("玩家号："))
        self.cb_index = QComboBox()
        self.cb_index.addItems(["玩家 1", "玩家 2", "玩家 3", "玩家 4"])
        row.addWidget(self.cb_index)
        self.b_scan = QPushButton("检测")
        self.b_scan.clicked.connect(self._scan)
        row.addWidget(self.b_scan)
        row.addStretch(1)
        v.addLayout(row)

        self.rb_all = QRadioButton("广播到勾选的被控机")
        self.rb_focus = QRadioButton("只控制当前焦点机")
        self.rb_all.setChecked(True)
        self.rb_all.toggled.connect(self._retarget)
        v.addWidget(self.rb_all)
        v.addWidget(self.rb_focus)

        # 2026-12-03：逐台勾选。没勾的机器既不发指令，也不弹"发不出去"提示。
        # 以前全播模式无脑发给列表里每一台，没开被控端的 IP 也会刷错误提示。
        v.addWidget(QLabel("手柄目标（勾选才发送）："))
        self.lw_targets = QListWidget()
        self.lw_targets.setMaximumHeight(120)
        self.lw_targets.itemChanged.connect(self._retarget)
        v.addWidget(self.lw_targets)

        self.b_toggle = QPushButton("▶ 启用手柄控制")
        self.b_toggle.clicked.connect(self.toggle)
        v.addWidget(self.b_toggle)

        # 实时状态（按键/摇杆）—— 和上面 lb_state 分开：一个是"发到哪几台"，
        # 一个是"现在按了什么"，混在一行里以前根本看不清。
        self.lb_live = QLabel("（未启用）")
        self.lb_live.setStyleSheet(
            "color:#9fb2c8; font-family:Consolas,monospace; font-size:12px")
        self.lb_live.setWordWrap(True)
        v.addWidget(self.lb_live, 1)

        # ⛔ 发送失败必须有地方看得见：以前 403/连不上全静默，
        #    "键鼠好好的、手柄就是没反应" 根本无从查起。
        self.lb_err = QLabel("")
        self.lb_err.setStyleSheet("color:#c0392b; font-family:Consolas,monospace; font-size:11px")
        self.lb_err.setWordWrap(True)
        self.lb_err.hide()
        v.addWidget(self.lb_err)

        tip = QLabel("手柄插在**主控机**上；被控机上不需要插任何东西。\n"
                     "停止/关窗/手柄脱落都会自动给全部被控机发回中，不会卡摇杆。\n"
                     "（想用鼠标点着当手柄：控制窗工具栏「虚拟手柄…」）")
        tip.setStyleSheet(QSS_HINT)
        tip.setWordWrap(True)
        v.addWidget(tip)

        self._refresh_targets()
        self._scan()
        self._bases = self._current_bases()
        self._set_target_text()

    # ------------------------------------------------------------ 目标
    def _refresh_targets(self) -> None:
        """重建勾选列表；已勾过的地址保持勾选，新机器默认勾上。"""
        checked = {str(self.lw_targets.item(i).data(Qt.ItemDataRole.UserRole))
                   for i in range(self.lw_targets.count())
                   if self.lw_targets.item(i).checkState() == Qt.CheckState.Checked}
        self.lw_targets.blockSignals(True)
        self.lw_targets.clear()
        for h in self._hosts_provider() or []:
            url = str(h.get("url", "") or "").strip()
            if not url:
                continue
            name = str(h.get("name", "") or "").strip()
            ip = str(h.get("ip", "") or "").strip()
            label = f"{name}  {ip}" if ip else name or url
            item = QListWidgetItem(label)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if url in checked or not checked
                               else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, url)
            item.setToolTip(url)
            self.lw_targets.addItem(item)
        self.lw_targets.blockSignals(False)

    def _current_bases(self) -> list:
        if self.rb_focus.isChecked():
            f = self._focus_provider()
            return [f] if f else []
        return [str(self.lw_targets.item(i).data(Qt.ItemDataRole.UserRole))
                for i in range(self.lw_targets.count())
                if self.lw_targets.item(i).checkState() == Qt.CheckState.Checked]

    def _set_target_text(self) -> None:
        """第一行永远是「目标：…」—— 与虚拟手柄窗口同一版式。"""
        # 显示机器名而不是 http://ip:port（排查"发给谁了"时名字才认得出）
        label = {}
        try:
            for h in (self._hosts_provider() or []):
                u = str(h.get("url", "") or "").strip()
                if u:
                    label[u.rstrip("/")] = (str(h.get("name", "") or "").strip()
                                            or u)
        except Exception:
            pass

        def _n(b: str) -> str:
            return label.get(str(b).rstrip("/"), str(b))

        if not self._bases:
            self.lb_target.setText("目标：无（先勾选被控机，或先双击进入某一台）")
        elif len(self._bases) == 1:
            self.lb_target.setText(f"目标：{_n(self._bases[0])}")
        else:
            self.lb_target.setText(f"目标：{len(self._bases)} 台 —— "
                                   + "、".join(_n(b) for b in self._bases[:3])
                                   + ("…" if len(self._bases) > 3 else ""))

    def _retarget(self) -> None:
        # 目标文案随时跟着勾选变（没启用也要变，否则界面上写着"未启用"、
        # 勾选列表却已经勾了两台，用户照样不知道会发给谁）
        if not self._running:
            self._bases = self._current_bases()
            self._set_target_text()
            return
        new = self._current_bases()
        self.bcast.drop(new)          # 不再控制的机器先回中
        self._bases = new
        self._set_target_text()
        if not new:
            self.lb_state.setText("主控手柄：没有可用目标（全播要先添加被控机；"
                                  "焦点模式要先双击进入某一台）")

    # ------------------------------------------------------------ 启停
    def _scan(self) -> None:
        x = XInput()
        if not x.available:
            self.lb_state.setText(f"主控手柄：读不到 XInput（{x.error}）。\n"
                                  f"请把手柄插好，并确认它是 XInput 模式。")
            self.b_toggle.setEnabled(False)
            return
        idxs = connected_indices(x)
        if not idxs:
            self.lb_state.setText("主控手柄：未检测到手柄。插上 Xbox/国产手柄后再点「检测」。")
        else:
            self.cb_index.setCurrentIndex(idxs[0])
            self.lb_state.setText(f"主控手柄：已就绪（玩家号 {[i + 1 for i in idxs]}）")
        self.b_toggle.setEnabled(True)

    def toggle(self) -> None:
        self.stop() if self._running else self.start()

    def _on_send_error(self, msg: str) -> None:
        self.lb_err.setText("⛔ 发送失败：" + msg)
        self.lb_err.show()

    def start(self) -> None:
        if self._running:
            return
        self._bases = self._current_bases()
        if not self._bases:
            self.lb_state.setText("主控手柄：没有可用目标 —— 先添加被控机，"
                                  "或先双击进入焦点机。")
            return
        self.lb_err.hide()          # 新一轮启用，旧错误清掉
        self.poller = GamepadPoller(self.cb_index.currentIndex(), 120, self)
        if not self.poller.xinput().available:
            self.lb_state.setText("主控手柄：XInput 不可用，无法读取手柄。")
            self.poller = None
            return
        self.poller.stateChanged.connect(self._on_state)
        self.poller.lostConnection.connect(self._on_lost)
        self.poller.start()
        self._running = True
        self.b_toggle.setText("■ 停止手柄控制")
        # ⛔ 把实际目标列出来：排查"手柄没反应"时第一件事就是确认发到了哪台。
        #    焦点模式下目标选错/没选中，这里一眼就能看出来。
        self._set_target_text()
        self.lb_state.setText(f"主控手柄：已启用，等待手柄输入…"
                              f"（{len(self._bases)} 台）")

    def stop(self) -> None:
        if self.poller is not None:
            self.poller.stop()
            self.poller = None
        self.bcast.reset(self._bases)
        self._running = False
        self.b_toggle.setText("▶ 启用手柄控制")
        self.lb_state.setText("主控手柄：已停止（已给所有目标发回中）")

    # ------------------------------------------------------------ 状态
    def _on_state(self, st: dict) -> None:
        self._last_state = st
        prev = self._bases
        self._bases = self._current_bases()
        if self._bases != prev:
            # 运行中目标被改了（删机/取消勾选）也要刷第一行，否则界面一直
            # 停在"目标：3 台"，而实际只发给 2 台 —— 排查时最误导人。
            self._set_target_text()
        if not self._bases:
            self.lb_state.setText("主控手柄：目标列表为空（被控机被删了？）")
            return
        self.bcast.dispatch(self._bases, st)
        btn = ",".join(st["buttons"]) or "—"
        self.lb_live.setText(
            f"按键：{btn}\n"
            f"LT {st['lt']:.2f}  RT {st['rt']:.2f}\n"
            f"左摇杆 ({st['lx']:.2f}, {st['ly']:.2f})   "
            f"右摇杆 ({st['rx']:.2f}, {st['ry']:.2f})")

    def _on_lost(self) -> None:
        self.bcast.reset(self._bases)
        self.lb_state.setText("主控手柄：手柄已断开 —— 已给所有被控机发回中。\n"
                              "重新插好后点「检测」再启用。")
        self._running = False
        self.b_toggle.setText("▶ 启用手柄控制")

    # ------------------------------------------------------------ 生命周期
    def closeEvent(self, ev) -> None:
        self.stop()
        self.bcast.close()
        super().closeEvent(ev)

    def reject(self) -> None:
        self.close()
