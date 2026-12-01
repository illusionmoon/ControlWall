# -*- coding: utf-8 -*-
"""对话框 —— 只有「被控机」一类：直连 agent 的 IP:端口。

（RTSP/ONVIF 摄像头那套 AddCameraDialog + REST Api 已随 Node 服务一起删除：
本项目现在是纯 PC 双 GUI，被控机即画面源。）
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox,
                               QFormLayout, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QListWidget, QMessageBox, QPushButton,
                               QSpinBox, QTableWidget, QTableWidgetItem,
                               QVBoxLayout)

# 关对话框时还没跑完的扫描线程托管在这里（摘掉父对象 + 自持引用），
# 避免 "QThread: Destroyed while thread is still running"，同时不卡 UI。
_ORPHAN_SCAN_THREADS: set = set()


class AddHostDialog(QDialog):
    """添加/编辑一台被控机（直连 agent 的 IP:端口，不依赖 Node 服务）。"""

    def __init__(self, host: Optional[dict] = None, parent=None,
                 taken_names: Optional[set] = None,
                 self_name: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑被控机" if host else "添加被控机")
        self.setMinimumWidth(360)
        # ⛔⛔ 2026-10-07 用户要求「不能有同名」。校验必须做在**对话框里**
        #    （最内层，堵住所有调用方），而不是靠每个调用方自己记得检查。
        #    taken_names = 规范化后的已占用名字集合；self_name = 本机自己的名字
        #    （编辑时要把自己也排除掉，否则改个名也报重名）。
        self._taken = set(taken_names or ())
        self._self_name = str(self_name or "").strip().lower()
        self._dup_name = ""            # 被拒的重名（自动化测试据此断言）
        self._bad_mac = ""             # 被拒的非法 MAC（同上，判据此断言）

        f = QFormLayout(self)
        self.ed_name = QLineEdit(host.get("name", "") if host else "")
        self.ed_name.setPlaceholderText("例如：2 号机")
        self.ed_ip = QLineEdit(host.get("ip", "") if host else "")
        self.ed_ip.setPlaceholderText("192.168.1.50")
        self.sp_port = QSpinBox()
        self.sp_port.setRange(1, 65535)
        self.sp_port.setValue(int(host.get("port", 27610)) if host else 27610)
        self.ed_token = QLineEdit(host.get("token", "") if host else "")
        self.ed_token.setPlaceholderText("（可空=被控端未设口令）")
        # MAC：远程唤醒（WOL）必需。自动扫描时由被控端上报，手动添加的机器
        # 这里补填；空着不影响正常控制，只是"唤醒"不能用（UI 会置灰并说明）。
        self.ed_mac = QLineEdit(host.get("mac", "") if host else "")
        self.ed_mac.setPlaceholderText("例如 A4-BB-6D-11-22-33（可空）")
        tip = QLabel("被控机上先运行「ControlWall 被控端」(默认端口 27610)。\n"
                     "添加后双击格子即可键鼠接管，Esc 返回墙。\n"
                     "若被控端设置了控制口令，这里填同一个，否则指令会被拒。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#9fb2c8; font-size:11px")
        f.addRow("名称：", self.ed_name)
        f.addRow("IP 地址：", self.ed_ip)
        f.addRow("端口：", self.sp_port)
        f.addRow("控制口令：", self.ed_token)
        f.addRow("MAC（唤醒用）：", self.ed_mac)
        self.ed_group = QLineEdit(host.get("group", "") if host else "")
        self.ed_group.setPlaceholderText("（可空=不分组；填了就能在墙上按分组筛选）")
        f.addRow("分组：", self.ed_group)
        f.addRow(tip)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)
        self._result: Optional[dict] = None

    def _accept(self) -> None:
        ip = self.ed_ip.text().strip()
        if not ip:
            self.ed_ip.setFocus()
            return
        # ⛔ 同名校验：空名回落到IP，然后判重。大小写不敏感。
        name = self.ed_name.text().strip() or ("桌面 " + ip)
        key = name.strip().lower().replace("　", " ")
        if key in self._taken and key != self._self_name:
            # ⛔ 用QMessageBox 提示，但**先记下原因**：自动化测试里模态框会
            #    永久阻塞（没人点确定），所以判据只能落在 self._dup_name 上。
            self._dup_name = name
            QMessageBox.warning(self, "名字重复",
                                f"已经有叫「{name}」的机器了。\n"
                                f"屏幕墙上分不清同名机器，请换个名字。")
            self.ed_name.setFocus()
            self.ed_name.selectAll()
            return
        mac = self.ed_mac.text().strip()
        if mac:
            from .wol import normalize_mac
            norm = normalize_mac(mac)
            if not norm:
                # ⛔ 同"重名"教训：判据必须可观测（自动化测试里弹框会阻塞），
                #    所以先记字段再提示。
                self._bad_mac = mac
                QMessageBox.warning(
                    self, "MAC 地址不对",
                    f"「{mac}」不像一个 MAC 地址。\n"
                    "正确写法如 A4-BB-6D-11-22-33（或 A4:BB:6D:11:22:33）。\n"
                    "不清楚就留空：不影响控制，只是不能远程唤醒。")
                self.ed_mac.setFocus()
                self.ed_mac.selectAll()
                return
            mac = norm
        self._result = {
            "name": name,
            "ip": ip,
            "port": self.sp_port.value(),
            "token": self.ed_token.text().strip(),
            "mac": mac,
            "group": self.ed_group.text().strip(),
        }
        self.accept()

    def host_result(self) -> Optional[dict]:
        return self._result


class ScanThread(QThread):
    """后台扫描：UDP 广播 + TCP 并发探测（不放主线程，否则界面卡死）。"""

    prog = Signal(int, int)
    done = Signal(list)

    def __init__(self, ports: list, token: str, parent=None) -> None:
        super().__init__(parent)
        self._ports = ports
        self._token = token

    def run(self) -> None:
        from .scan import scan
        try:
            res = scan(ports=self._ports, token=self._token,
                       progress=lambda d, t: self.prog.emit(d, t))
        except Exception:
            res = []
        self.done.emit(res)


class ScanDialog(QDialog):
    """扫描局域网里的被控端（打开即扫）。勾选后「添加选中」写回被控机列表。"""

    def __init__(self, known: Optional[list] = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("扫描局域网")
        self.resize(560, 380)
        self._known = {(str(h.get("ip", "")).strip(), int(h.get("port", 27610)))
                       for h in (known or [])}
        self._rows: list[dict] = []
        self._thread: Optional[ScanThread] = None

        v = QVBoxLayout(self)

        f = QFormLayout()
        self.ed_ports = QLineEdit("27610")
        self.ed_ports.setToolTip("多个端口用逗号分隔，例如 27610,27612")
        self.ed_token = QLineEdit("")
        self.ed_token.setPlaceholderText("（可空=被控端未设口令）")
        f.addRow("端口：", self.ed_ports)
        f.addRow("控制口令：", self.ed_token)
        v.addLayout(f)

        self.lbl = QLabel("正在扫描…")
        self.lbl.setStyleSheet("color:#9fb2c8; font-size:11px")
        v.addWidget(self.lbl)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["添加", "名称", "地址", "来源"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        v.addWidget(self.table, 1)

        h = QHBoxLayout()
        self.btn_rescan = QPushButton("重新扫描")
        self.btn_all = QPushButton("全选")
        self.btn_none = QPushButton("全不选")
        h.addWidget(self.btn_rescan)
        h.addWidget(self.btn_all)
        h.addWidget(self.btn_none)
        h.addStretch(1)
        v.addLayout(h)

        self.bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.bb.button(QDialogButtonBox.Ok).setText("添加选中")
        self.bb.accepted.connect(self._accept)
        self.bb.rejected.connect(self.reject)
        v.addWidget(self.bb)

        self.btn_rescan.clicked.connect(self._start)
        self.btn_all.clicked.connect(lambda: self._set_all(True))
        self.btn_none.clicked.connect(lambda: self._set_all(False))

        QTimer.singleShot(120, self._start)

    # ------------------------------------------------------------ 扫描
    def _start(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        self.table.setRowCount(0)
        self._rows = []
        self.btn_rescan.setEnabled(False)
        self.lbl.setText("正在扫描…（UDP 广播 + 端口探测，约 3~6 秒）")
        ports = []
        for p in self.ed_ports.text().replace("，", ",").split(","):
            p = p.strip()
            if p.isdigit():
                ports.append(int(p))
        if not ports:
            ports = [27610]
        self._thread = ScanThread(ports, self.ed_token.text().strip(), self)
        self._thread.prog.connect(self._on_prog)
        self._thread.done.connect(self._on_done)
        self._thread.start()

    def _on_prog(self, done: int, total: int) -> None:
        self.lbl.setText(f"正在扫描… {done}/{total}")

    def _on_done(self, rows: list) -> None:
        self._rows = rows or []
        self.btn_rescan.setEnabled(True)
        self.table.setRowCount(len(self._rows))
        for i, r in enumerate(self._rows):
            known = (r["ip"], int(r.get("port") or 27610)) in self._known
            is_self = bool(r.get("self"))
            cb = QTableWidgetItem("")
            cb.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            # 已添加过 / 本机自己：默认不勾（接管自己 = 键鼠注入自我循环）
            cb.setCheckState(Qt.Unchecked if (known or is_self) else Qt.Checked)
            name = r.get("name") or r["ip"]
            if known:
                name += "（已添加）"
            if is_self:
                name += "（本机，不建议接管）"
            scr = r.get("screen") or [0, 0]
            extra = f"{scr[0]}x{scr[1]}" if scr and scr[0] else ""
            self.table.setItem(i, 0, cb)
            self.table.setItem(i, 1, QTableWidgetItem(name))
            self.table.setItem(i, 2, QTableWidgetItem(f"{r['ip']}:{r.get('port')}  {extra}"))
            self.table.setItem(i, 3, QTableWidgetItem(
                "广播" if r.get("via") == "udp" else "端口探测"))
        if not self._rows:
            self.lbl.setText(
                "一台都没扫到。检查：① 被控端已启动 ② 同一局域网 "
                "③ 被控机防火墙放行 27610（被控端点「放行防火墙」按钮）"
                "④ 也可「添加被控机」手填 IP。")
        else:
            self.lbl.setText(f"扫到 {len(self._rows)} 台 —— 勾选后点「添加选中」。")

    def _set_all(self, on: bool) -> None:
        st = Qt.Checked if on else Qt.Unchecked
        for i in range(self.table.rowCount()):
            it = self.table.item(i, 0)
            if it is not None:
                it.setCheckState(st)

    def closeEvent(self, ev) -> None:
        t = self._thread
        if t is not None and t.isRunning():
            t.quit()
            # ⛔ 绝不能 `wait(1500)`：这是 UI 线程，扫描线程可能正卡在 socket
            #    探测上，等 1.5 秒 == 关对话框时界面僵住 1.5 秒。
            #    短等 200ms 让它落地；没退就摘掉父对象交给后台跑完
            #    （摘父对象是为了避免 "QThread: Destroyed while running"）。
            if not t.wait(200):
                try:
                    t.setParent(None)
                except Exception:
                    pass
                _ORPHAN_SCAN_THREADS.add(t)
                try:
                    t.finished.connect(lambda tt=t: _ORPHAN_SCAN_THREADS.discard(tt))
                except Exception:
                    pass
        super().closeEvent(ev)

    # ------------------------------------------------------------ 结果
    def _accept(self) -> None:
        self.accept()

    def selected_hosts(self) -> list:
        token = self.ed_token.text().strip()
        out = []
        for i, r in enumerate(self._rows):
            it = self.table.item(i, 0)
            if it is None or it.checkState() != Qt.Checked:
                continue
            out.append({
                "name": r.get("name") or r["ip"],
                "ip": r["ip"],
                "port": int(r.get("port") or 27610),
                "token": token,
            })
        return out


class ReorderDialog(QDialog):
    """上下移调整顺序 —— 抄 LanRemote reorder.py（源自 reorderdialog.cpp）。"""

    def __init__(self, names: list[str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("调整顺序")
        self.setMinimumWidth(320)
        self._order = list(range(len(names)))

        v = QVBoxLayout(self)
        self.listw = QListWidget(self)
        for n in names:
            self.listw.addItem(n)
        v.addWidget(self.listw)

        h = QHBoxLayout()
        b_up = QPushButton("↑ 上移")
        b_down = QPushButton("↓ 下移")
        h.addWidget(b_up)
        h.addWidget(b_down)
        v.addLayout(h)

        bb = QHBoxLayout()
        b_ok = QPushButton("确定")
        b_cancel = QPushButton("取消")
        bb.addWidget(b_ok)
        bb.addWidget(b_cancel)
        v.addLayout(bb)

        def move(delta: int) -> None:
            row = self.listw.currentRow()
            if row < 0:
                return
            new = row + delta
            if new < 0 or new >= self.listw.count():
                return
            self._order[row], self._order[new] = self._order[new], self._order[row]
            item = self.listw.takeItem(row)
            self.listw.insertItem(new, item)
            self.listw.setCurrentRow(new)

        b_up.clicked.connect(lambda: move(-1))
        b_down.clicked.connect(lambda: move(1))
        b_ok.clicked.connect(self.accept)
        b_cancel.clicked.connect(self.reject)

    def order(self) -> list[int]:
        return self._order
