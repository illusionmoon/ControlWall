# -*- coding: utf-8 -*-
"""静默版被控端 GUI —— 表面上只是一台「本机宏播放器」。

与普通版（gui/agent_app.py）的区别，也是这个版本存在的全部目的：

  普通版被控端面板会**主动告诉使用者"你在被远控"**：
    运行状态（端口/IP）、采集后端、注入层级、虚拟手柄、防火墙、
    "主控机填这个：192.168.x.x:27610"、开机自启、托盘气泡……
  静默版把这些**全部移除**。面板上只留下宏：录制、列表、播放、停止、删除。
  使用者看到的就是一个自用小工具，不存在任何"远程/被控"的字样与迹象。

  但 agent 服务在**进程内照常运行**：主控端照常能连、能看画面、能发键鼠指令。
  也就是说 —— 可控性一点没减，观测面被收干净了。

⚠ 行为边界（刻意保持，不要"顺手加回去"）：
  1. 不显示 IP/端口/防火墙/扫描等**远控相关的一切信息**。
  2. 不显示"当前按住键数""活动连接"之类能反映有人在操作的指标。
  3. 关闭窗口**不停止服务**（普通版在自启模式下也是这个行为）。
     停止服务只走托盘右键「退出」—— 否则误关窗口就把可控性弄没了。
  4. 所有配置（端口/口令等）仍在 ControlWall-agent.ini 里，
     与普通版共用同一个配置文件，方便两版切换使用。

宏注入通道：走 Interception 内核驱动（无注入标记），详见 agent/icp.py。
驱动缺失时自动回落 SendInput，功能不受影响，只是宏可能被游戏识别为注入。
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading

# ⛔ 单实例守卫必须放在**所有重依赖 import 之前**（2026-12-02 事故：
#    import agent.agent 拖入 dxcam/cv2/numpy/comtypes 首次初始化要 5~15s，
#    用户双击后没反应又双击一次 → 两个进程都卡在 import 阶段 → 一个变两个。
#    互斥量只在 import 完成后的 main() 里才抢，晚了，拦不住竞态。
#    这里提前到顶层：进程一启动就抢，慢 import 之前就把门关死。）
# ⛔ 用 `if __name__ == "__main__"` 包住：作为入口脚本时才抢。静默版
#    通常不被别人 import，但保持与 agent_app.py 同口径，避免将来被
#    当模块 import 时误杀（见 agent_app.py 顶层注释 2026-12-02）。
from gui.single_instance import acquire_or_exit as _acquire_or_exit

if __name__ == "__main__" and not _acquire_or_exit("ControlWall 被控端（静默）"):
    sys.exit(0)

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QGroupBox, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QMainWindow,
                               QMenu, QMessageBox, QPushButton, QRadioButton,
                               QSystemTrayIcon, QVBoxLayout, QWidget)

import agent.agent as A
from agent import autostart as AUTOSTART

# 复用普通版的配置读写（同一个 ini 文件，两版切换不丢配置）。
# 只取 load_cfg：静默版不提供配置界面（配服务参数会暴露远控存在），
# 但读同一份 ini 才能和普通版无缝换用。
# ⛔ build_argv 也一起取：静默版**必须**和普通版走同一份 argv 拼装。
#   以前这里自己抄了一份（少了 inject-backend 和安全三件套），"面板勾了允许远程
#   命令行"在普通版生效、在静默版永远不生效 —— 见 build_argv 里的说明。
from gui.agent_app import build_argv, load_cfg, save_cfg   # noqa: E402

_shell32 = ctypes.windll.shell32


def _app_icon() -> QIcon:
    """自绘图标（不外链资源，打包后也不会丢）。"""
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#4f46e5"))
    p.drawRoundedRect(0, 0, 64, 64, 14, 14)
    f = QFont()
    f.setPixelSize(28)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("white"))
    p.drawText(pm.rect(), Qt.AlignCenter, "▶")
    p.end()
    return QIcon(pm)


class QuietWindow(QMainWindow):
    """面板上只有宏。刻意不引入任何服务/连接/状态控件。"""

    def __init__(self) -> None:
        super().__init__()
        self._tray = None
        # 标题也不带"被控/远程/服务"字样
        self.setWindowTitle("按键序列工具")
        self.setWindowIcon(_app_icon())
        self.resize(560, 620)
        self.cfg = load_cfg()

        root = QVBoxLayout()
        cw = QWidget(self)
        cw.setLayout(root)
        self.setCentralWidget(cw)

        root.addWidget(self._build_macro_box(), 1)
        root.addWidget(self._build_note())
        root.addWidget(self._build_state_line())

        self.timer = QTimer(self)          # 只刷宏列表与宏后端状态
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1200)

        # 启动失败要能被 UI 线程读到：后台线程写、UI 线程读
        self._start_err = ""
        self._err_lock = threading.Lock()
        # ⛔ 服务句柄必须留住：原来 `A.start_agent()` 的返回值直接丢掉，
        #   于是关窗/退出时无法 server_close()，端口 27610 被本进程自己占住，
        #   「关掉重开」必然 bind 失败 —— 而现象是"看着起来了其实没服务"。
        #   这就是"不知道是否退出"的底层原因之一。
        self._SRV = None
        self._running = False
        self._ctrl_count = 0             # 上次轮询到的控制连接数（被控提示用）

        self._start_agent()
        self._build_tray()
        self.refresh_autostart()      # 回填托盘「开机自启动」复选状态
        self.refresh()
        self._check_fw_once()      # 没放行就气泡提醒（2026-10-25 防火墙事故）

    # ------------------------------------------------------------ 后台起服务
    def _start_agent(self) -> None:
        """进程内启动 agent（含采集/注入/宏/HTTP）。

        静默版不改配置：端口/口令/设备名全部读普通版那份 ini，
        这样同一台机器上两版可以来回换，不用重设。
        """
        def run():
            try:
                # ⛔ 走 agent_app.build_argv（唯一拼装入口），别在这里自己拼一份
                A.parse_args(build_argv(self.cfg))
                self._SRV = A.start_agent()
                self._running = True
            except Exception as e:
                # ⛔⛔ 原来这里是 `except Exception: pass` —— 什么都吞掉。
                #   「静默版」该静默的是**界面**（宏面板），不是**故障**。
                #   实测最典型的后果：同机双开被控端（普通版+ 静默版）时，
                #   端口冲突的 OSError 被这里吞掉，用户界面一切正常、
                #   托盘正常，但服务根本没起 —— 表现为「在控制 A 机，
                #   实际是先前那个实例在控制」，且没有任何提示可查。
                #   这类"环境前提不成立"必须显式可见。
                with self._err_lock:
                    self._start_err = f"{type(e).__name__}: {e}"
                try:
                    print(f"[agent] 启动失败：{self._start_err}", flush=True)
                except Exception:
                    pass
        threading.Thread(target=run, daemon=True).start()

    def _show_start_error(self, err: str) -> None:
        """启动失败时给一个明确提示（托盘气泡 + 状态栏，静默版无控制台）。

        静默版没有 stdout 可看（打包成 exe 后连控制台都没有），
        所以这是用户唯一能知道"服务压根没起来"的地方。
        """
        msg = ("被控服务启动失败。\n\n" + err +
               "\n\n提示：同一台机器只能开一个被控端，"
               "请先关掉已开着的那个（或改一个端口）。")
        try:
            self.lb_backend.setText("⚠ 服务未启动")
            self.statusBar().showMessage(msg.replace("\n", " ")[:200], 15000)
        except Exception:
            pass
        try:
            if self._tray is not None:
                self._tray.showMessage("被控服务启动失败", err, QSystemTrayIcon.Warning, 15000)
        except Exception:
            pass

    # ------------------------------------------------------------ 托盘
    def _build_tray(self) -> None:
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                self._tray = None
                return
            tray = QSystemTrayIcon(_app_icon(), self)
            tray.setToolTip("按键序列工具")
            menu = QMenu(self)
            act = menu.addAction("打开")
            act.triggered.connect(self._show)
            menu.addSeparator()
            # 开机自启（静默版独立值名 ControlWallHostQuiet，不与普通版互盖）
            self.act_tray_auto = menu.addAction("开机自启动")
            self.act_tray_auto.setCheckable(True)
            self.act_tray_auto.triggered.connect(self._on_tray_autostart)
            menu.addSeparator()
            # ⛔ 2026-10-25 事故专用入口：新机器首次运行的安全弹窗被点掉 →
            #    入站全丢，agent 活着但主控端永远「连接中」。静默版没有
            #    面板按钮，托盘菜单是它唯一的人工修复入口。
            fw_act = menu.addAction("放行防火墙…")
            fw_act.triggered.connect(self._fix_firewall)
            menu.addSeparator()
            quit_act = menu.addAction("退出")
            quit_act.triggered.connect(self._quit)
            tray.setContextMenu(menu)
            tray.activated.connect(
                lambda r: self._show()
                if r in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger)
                else None)
            tray.show()
            self._tray = tray
        except Exception:
            self._tray = None

    # ------------------------------------------------------------ 开机自启
    def _on_tray_autostart(self, on: bool) -> None:
        """托盘「开机自启动」：写/删注册表 Run（静默版独立值名）。"""
        try:
            ok, msg = AUTOSTART.enable("quiet") if on else AUTOSTART.disable("quiet")
        except Exception as e:
            ok, msg = False, str(e)
        self.refresh_autostart()
        if self._tray is not None:
            try:
                self._tray.showMessage(
                    "按键序列工具",
                    ("已开启开机自启（下次登录自动运行）" if on
                     else "已关闭开机自启") if ok else f"设置失败：{msg}",
                    QSystemTrayIcon.Information if ok else QSystemTrayIcon.Warning,
                    4000)
            except Exception:
                pass

    def refresh_autostart(self) -> None:
        """回填托盘复选状态（以注册表为准，用户可能在系统设置里改过）。"""
        try:
            on, _detail = AUTOSTART.is_enabled("quiet")
        except Exception:
            on = False
        act = getattr(self, "act_tray_auto", None)
        if act is not None:
            act.blockSignals(True)
            act.setChecked(on)
            act.blockSignals(False)

    # ------------------------------------------------------------ 虚拟手柄
    def _on_pad_toggle(self, on: bool) -> None:
        """面板「启用虚拟手柄」勾选：写 ini 的 no_pad（与普通版同一份配置）。

        ⚠️ no_pad 是 agent 启动参数（--no-pad 在 start 时 parse），
        改完只落盘、当前进程不生效 —— 必须重启进程才接入虚拟手柄。
        这里把这一层说清，绝不让人以为"勾上就立刻能用了"。
        """
        try:
            self.cfg["no_pad"] = not on
            save_cfg(self.cfg)
        except Exception as e:
            self.statusBar().showMessage(f"设置失败：{e}", 6000)
            # 保存失败就把勾选状态回滚回 ini 原值
            try:
                self.cb_pad.blockSignals(True)
                self.cb_pad.setChecked(not bool(self.cfg.get("no_pad", True)))
                self.cb_pad.blockSignals(False)
            except Exception:
                pass
            return
        self.statusBar().showMessage(
            "已启用虚拟手柄，重启本程序后生效（需装好 ViGEmBus 驱动）"
            if on else "已停用虚拟手柄，重启本程序后生效", 6000)

    # ------------------------------------------------------------ 防火墙自愈
    def _fw_port(self) -> int:
        try:
            return int(self.cfg.get("port") or 27610)
        except Exception:
            return 27610

    def _fix_firewall(self) -> None:
        """托盘「放行防火墙…」：提权跑 netsh 放行入站（UAC 会弹一次）。

        非管理员时只能走 ShellExecuteW(runas) 提权；提权失败就把命令
        原文摆出来让用户自己跑（不假装修好了）。
        """
        try:
            import ctypes
            from agent import fwrule
            cmds = " && ".join(fwrule.netsh_commands(self._fw_port()))
            if fwrule.is_admin():
                ok = fwrule.ensure_fw_rules(self._fw_port())
                self.statusBar().showMessage(
                    "防火墙已放行（TCP %d / UDP 27611）" % self._fw_port()
                    if ok else "放行失败，请手动执行：" + cmds, 10000)
            else:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", "cmd.exe", f'/c "{cmds}"', None, 1)
                self.statusBar().showMessage(
                    "已弹出管理员窗口，等它执行完即可" if rc > 32
                    else f"提权失败（{rc}），请手动以管理员运行：{cmds}", 12000)
        except Exception as e:
            self.statusBar().showMessage(f"放行失败：{e}", 10000)

    def _check_fw_once(self) -> None:
        """启动后查一次防火墙；没放行就用托盘气泡大声说（静默版的唯一嗓子）。

        ⛔ 只查不修：开机自启走注册表 Run = 非提权，静默修不了；
           UAC 不能不问就弹（每次开机骚扰一次），必须等用户点托盘菜单。
        """
        def run():
            import time
            time.sleep(4)                    # 等 agent 真起来再查，别抢启动
            try:
                from agent import fwrule
                if fwrule.rules_present(self._fw_port()):
                    return
                if self._tray is None:
                    return
                self._tray.showMessage(
                    "主控端可能连不上本机",
                    "Windows 防火墙未放行入站（TCP %d / UDP 27611）。\n"
                    "右键托盘图标 →「放行防火墙…」一键修复。"
                    % self._fw_port(),
                    QSystemTrayIcon.Warning, 20000)
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()

    def _show(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _stop_service(self) -> None:
        """真正停服务：先 shutdown 循环，再 server_close 放端口，最后停采集线程。

        ⛔ 少 server_close() 端口一直被本进程占着，下次启动必 bind 失败；
        ⛔ 少 A.stop_agent() 采集/看门狗线程仍在跑，进程退不干净（CPU 仍被吃掉）。
        """
        srv, self._SRV = self._SRV, None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        try:
            A.stop_agent()
        except Exception:
            pass
        self._running = False

    def _quit(self) -> None:
        """托盘「退出」：真停服务并退出进程。这是唯一的完全退出入口。"""
        try:
            A.release_all()
        except Exception:
            pass
        self._stop_service()
        if self._tray is not None:
            self._tray.hide()
        from PySide6.QtWidgets import QApplication
        QApplication.quit()

    # ------------------------------------------------------------ 宏
    def _build_macro_box(self) -> QWidget:
        g = QGroupBox("宏")
        v = QVBoxLayout(g)

        src = QHBoxLayout()
        self.rb_local = QRadioButton("录本机键鼠")
        self.rb_remote = QRadioButton("录外部指令")
        self.rb_local.setChecked(True)
        self._rec_source = "local"
        self.rb_local.toggled.connect(
            lambda _: setattr(self, "_rec_source",
                              "local" if self.rb_local.isChecked() else "remote"))
        src.addWidget(self.rb_local)
        src.addWidget(self.rb_remote)
        src.addStretch(1)
        # 虚拟手柄开关：与「录本机键鼠/录外部指令」同一行，放最右侧。
        # ⚠ 改的是启动参数（--no-pad 启动时 parse），勾选只落盘、重启生效。
        self.cb_pad = QCheckBox("启用虚拟手柄")
        self.cb_pad.setToolTip(
            "让本机多出一块 Xbox360 虚拟手柄，接收主控端发来的手柄操作\n"
            "（玩 Steam 等支持手柄的游戏用）。需装好 ViGEmBus 驱动。\n"
            "勾选后需重启本程序才生效。")
        self.cb_pad.setChecked(not self.cfg["no_pad"])
        self.cb_pad.toggled.connect(self._on_pad_toggle)
        src.addWidget(self.cb_pad)
        v.addLayout(src)

        btns = QHBoxLayout()
        self.b_rec = QPushButton("● 录制")
        self.b_stop_rec = QPushButton("■ 停止")
        self.b_play = QPushButton("▶ 播放")
        self.b_stop_play = QPushButton("⏹ 停止播放")
        self.b_del = QPushButton("🗑 删除")
        self.b_rec.clicked.connect(self.on_rec)
        self.b_stop_rec.clicked.connect(self.on_stop_rec)
        self.b_play.clicked.connect(self.on_play)
        self.b_stop_play.clicked.connect(self.on_stop_play)
        self.b_del.clicked.connect(self.on_del)
        for b in (self.b_rec, self.b_stop_rec, self.b_play,
                  self.b_stop_play, self.b_del):
            btns.addWidget(b)
        v.addLayout(btns)

        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("停止录制时填写名称（留空=自动命名）")
        v.addWidget(self.ed_name)

        self.lst = QListWidget()
        self.lst.itemDoubleClicked.connect(lambda _: self.on_play())
        v.addWidget(self.lst, 1)

        # 宏注入后端（这一行是唯一的技术性显示：它属于"宏"而不是"远控"）
        self.lb_backend = QLabel("-")
        self.lb_backend.setStyleSheet("color:#6b7f99; font-size:11px")
        self.lb_backend.setWordWrap(True)
        v.addWidget(self.lb_backend)

        # ---- 注入通道选择（三种可选驱动/接口）----
        v.addWidget(self._build_channel_box())

        drv = QHBoxLayout()
        self.b_drv = QPushButton("安装内核注入组件…")
        self.b_drv.setToolTip(
            "内核级输入组件（需要管理员权限，装完需重启电脑）。\n"
            "装上之后宏回放走内核通道，事件不带注入标记。\n"
            "不装也能用 —— 会自动回落到系统自带注入，宏功能不受影响。")
        self.b_drv.clicked.connect(self.on_driver)
        drv.addWidget(self.b_drv)
        drv.addStretch(1)
        v.addLayout(drv)
        return g

    def _build_channel_box(self) -> QWidget:
        """注入通道下拉框。

        ⚠️ 三档的语义差别必须让人看得懂，否则会踩"以为在防检测其实没有"：
          自动       —— 驱动可用就走内核，否则系统接口（推荐）
          仅内核驱动 —— 强制；驱动不可用时**拒绝播放**并说明原因，不静默降级
          仅系统接口 —— 强制 SendInput，不需要驱动，兼容性最好
        """
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        row.addWidget(QLabel("宏注入通道"))
        self.cb_channel = QComboBox()
        for value, label, needs_driver, detail in A.BACKEND_CHOICES:
            # ⚠️⛔ 通道值必须存在 **UserRole** —— 而 UserRole 正是 QComboBox
            #    currentData() 默认读的那个 role。原来额外用 UserRole 存了
            #    "需要内核组件"，直接把通道值**覆盖**掉了：
            #    currentData() 返回 "需要内核组件"，于是 findData("sendinput")
            #    返回 -1、切档毫无反应、下拉框看着能选却什么都不发生。
            #    这类"控件有数据但取错 role"的错不会有任何报错。
            #    → 附加信息一律放 Qt.ToolTipRole / Qt.UserRole+1。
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
        # 回填当前选择，并**务必把标志复位**。
        # ⛔ 原来这里置 True 却从不置回 False —— on_channel 于是永远早退，
        #    下拉框怎么点都没反应、也不报错（看着像控件坏了）。
        #    凡是"置位同步标志"的地方，都必须有对应的复位，且放在 finally。
        self._syncing_channel = True
        try:
            i = self.cb_channel.findData(str(self.cfg.get("macro_backend", "auto")))
            if i >= 0:
                self.cb_channel.setCurrentIndex(i)
        finally:
            self._syncing_channel = False
        return w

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
        """下拉框的可用性标注 + 当前实际生效通道。

        ⚠️ 不可用的选项**不置灰**：用户需要能选中它才能看到"为什么不行"
        （比如"需要装驱动并重启"）。灰掉一项而不给理由，只会被当成界面坏了。
        """
        cur = str(self.cb_channel.currentData() or "auto")
        rows = []
        for value, label, needs_driver, _detail in A.BACKEND_CHOICES:
            ok = A.macro_backend_available(value)
            mark = "" if ok else "（当前不可用）"
            if value == cur:
                rows.append(f"▶ {label}{mark}")
            else:
                rows.append(f"　{label}{mark}")
        gate = A.macro_play_gate()
        txt = "　".join(rows) + f"\n实际生效：{A.macro_backend_name()}"
        if gate:
            txt += "\n⚠ " + gate
        self.lb_channel.setText(txt)

    def _build_note(self) -> QWidget:
        w = QLabel("用法：点「录制」后在窗口里做一遍操作，回到这里点「停止」保存；"
                   "以后点「播放」即可重复执行。双击列表项可直接播放。")
        w.setWordWrap(True)
        w.setStyleSheet("color:#6b7f99; font-size:11px")
        return w

    def _build_state_line(self) -> QWidget:
        """运行状态指示 —— 解决"不知道程序是否还在跑"。

        只说"运行中/未运行"，不提远控，符合静默版口径。
        """
        self.lb_state = QLabel()
        self.lb_state.setStyleSheet("font-size:11px")
        self.lb_state.setToolTip("关闭本窗口不会停止运行；要退出请用托盘图标右键「退出」")
        self.lb_state.setAlignment(Qt.AlignCenter)
        return self.lb_state

    def _auto_notify_on_control(self) -> None:
        """有主控端开始「控制」本机时，托盘气泡提醒（不抢前台）。

        静默版面板是宏面板，不该因别人连一下就蹦出来打断本机使用；
        但「有人在控制我」必须让本机使用者知道（这是最基本的安全感知）。
        判据：control 连接数从 0 → >0。
        """
        try:
            snap = A.peers_snapshot() if self._running else {}
            n_ctrl = int((snap or {}).get("control", 0) or 0)
        except Exception:
            return
        prev = int(getattr(self, "_ctrl_count", 0) or 0)
        self._ctrl_count = n_ctrl
        if n_ctrl <= prev:
            return
        if self._tray is not None:
            try:
                self._tray.showMessage(
                    "按键序列工具",
                    f"有主控端开始控制本机（{n_ctrl} 路）。",
                    QSystemTrayIcon.Warning, 8000)
            except Exception:
                pass

    def _update_state_line(self) -> None:
        try:
            if self._running and self._SRV is not None:
                txt, color = "● 运行中 —— 关闭窗口不会停止", "#2e7d32"
            else:
                txt, color = "○ 未运行", "#b26a00"
            self.lb_state.setText(txt)
            self.lb_state.setStyleSheet(f"color:{color}; font-size:11px")
            # 标题也带一份：不看正文也能确认状态（任务栏/Alt+Tab 里最常看的就是标题）
            # ⛔ 最小化后多个被控端都堆在任务栏，标题全一样（"按键序列工具"）
            #   分不清谁是谁。这里把「设备名@IP」写进标题，最小化也能一眼辨认。
            base = "按键序列工具"
            try:
                who = A.device_name() if self._running else ""
                ip = A._lan_ip() if self._running else ""
                who = f"{who}@{ip}" if (who and ip) else (who or ip)
            except Exception:
                who = ""
            state = "运行中" if self._running else "未运行"
            self.setWindowTitle(f"{base} — {who} — {state}" if who
                                else f"{base} —— {state}")
            if self._tray is not None:
                tip = "按键序列工具"
                if who:
                    tip += f"（{who}）"
                tip += "（运行中）" if self._running else "（未运行）"
                self._tray.setToolTip(tip)
        except Exception:
            pass

    def refresh(self) -> None:
        # ⛔ 服务启动失败必须可见（_start_agent 里不再吞异常了）。
        #   这是后台线程写的，这里是 UI 线程读 —— 用锁串起来，
        #   且只显示一次（清空标记），免得每 1.2s 刷一遍刷屏。
        try:
            with self._err_lock:
                err = self._start_err
                self._start_err = ""
            if err:
                self._show_start_error(err)
        except Exception:
            pass
        self._update_state_line()
        # 有主控端开始控制本机 → 自动把最小化的面板还原弹出
        #（静默版只弹托盘气泡，不抢前台——静默版面板是宏面板，不该因
        #  别人连一下就蹦出来打断本机使用；但至少要让人知道被控制了）
        try:
            self._auto_notify_on_control()
        except Exception:
            pass
        cur = self.lst.currentRow()
        self.lst.clear()
        try:
            snaps = A.MACRO.list() if A.MACRO else []
        except Exception:
            snaps = []
        for m in snaps:
            self.lst.addItem(
                f"{m['name']}  |  {m['events']} 事件 / {m['ms']}ms / "
                f"{'本机' if m['source'] == 'local' else '外部'} / {m['created']}")
        if 0 <= cur < self.lst.count():
            self.lst.setCurrentRow(cur)
        playing = A.MACRO.playing if A.MACRO else None
        recording = A.MACRO.recording if A.MACRO else False
        self.b_stop_play.setEnabled(bool(playing))
        self.b_rec.setEnabled(not recording)
        self.b_stop_rec.setEnabled(recording)
        # 只说宏后端，不提"远控"两个字
        try:
            self.lb_backend.setText(
                f"宏注入通道：{A.macro_backend_name()} —— {A.macro_backend_note()}")
        except Exception:
            self.lb_backend.setText("宏注入通道：-")
        # 下拉框回填当前选择（服务启动后才准，所以只在首次之后同步）
        try:
            want = str(A.macro_mode())
            if str(self.cb_channel.currentData() or "") != want:
                self._syncing_channel = True
                try:
                    i = self.cb_channel.findData(want)
                    if i >= 0:
                        self.cb_channel.setCurrentIndex(i)
                finally:
                    self._syncing_channel = False
            self._refresh_channel_text()
        except Exception:
            pass

    # ------------------------------------------------------------ 动作
    def _sel(self) -> str:
        item = self.lst.currentItem()
        return item.text().split("  |")[0].strip() if item is not None else ""

    def on_rec(self) -> None:
        if A.MACRO is None:
            return
        self.ed_name.clear()
        self.statusBar().showMessage(A.MACRO.record_start(self._rec_source), 4000)
        self.refresh()

    def on_stop_rec(self) -> None:
        if A.MACRO is None:
            return
        self.statusBar().showMessage(
            A.MACRO.record_stop(self.ed_name.text().strip()), 4000)
        self.refresh()

    def on_play(self) -> None:
        if A.MACRO is None:
            return
        name = self._sel()
        if not name:
            self.statusBar().showMessage("先在列表里选一个宏", 3000)
            return
        # 走 A.macro_play 而不是 MACRO.play：前者带"仅内核驱动"通道自检，
        # 驱动没生效时会明确拒绝播放，而不是悄悄用带注入标记的通道跑完。
        self.statusBar().showMessage(A.macro_play(name), 6000)
        self.refresh()

    def on_stop_play(self) -> None:
        if A.MACRO is None:
            return
        self.statusBar().showMessage(A.MACRO.stop(), 4000)
        self.refresh()

    def on_del(self) -> None:
        if A.MACRO is None:
            return
        name = self._sel()
        if not name:
            return
        if QMessageBox.question(
                self, "删除", f"删除宏「{name}」？") != QMessageBox.Yes:
            return
        self.statusBar().showMessage(A.MACRO.delete(name), 4000)
        self.refresh()

    # ------------------------------------------------------------ 内核注入组件
    def on_driver(self) -> None:
        """安装/查询内核注入组件（Interception 驱动）。

        三种状态要分别说清 —— 混成一句"未安装"会让人按错步骤：
          ready                   已生效，宏已走内核通道
          installed_needs_reboot 装好了，但驱动 Start=3 需重启才加载
          not_installed           没装
        """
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

        # 未安装
        ans = QMessageBox.question(
            self, "内核组件",
            "安装内核注入组件？\n\n"
            "· 需要管理员权限\n"
            "· 装完需要重启电脑才生效\n"
            "· Secure Boot 开启的机器装不上（组件未签名）\n\n"
            "不装也能正常用宏，只是走系统自带注入。")
        if ans != QMessageBox.Yes:
            return
        # ⛔ 必须走 ShellExecuteW(runas) 提权：DS.install() 内部只做 subprocess，
        #    程序本身不是管理员的话会直接被拒（"需要管理员权限"）。
        #    这里弹 UAC 让用户点是，然后**如实告知结果**而不是假装装好了。
        exe = DS._installer_path()
        if not exe:
            QMessageBox.warning(self, "内核组件",
                                "找不到内置安装器（缺少 driver/install-interception.exe）")
            return
        try:
            rc = _shell32.ShellExecuteW(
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

    # ------------------------------------------------------------ 关窗
    def closeEvent(self, ev) -> None:
        # ⚠ 关窗口只隐藏，**不停服务**：否则误点关闭就把可控性弄没了。
        #   停止服务只能走托盘右键「退出」。
        try:
            A.release_all()
        except Exception:
            pass
        # ⛔⛔ 原来这里是**无条件** ev.ignore()+hide()，只在托盘存在时才弹气泡。
        #   托盘不可用时（开机自启早期 / explorer 没起来 / 部分精简系统 /
        #   远程桌面会话断开）窗口一关就彻底消失：既没有托盘可右键退出，
        #   又 setQuitOnLastWindowClosed(False) 撑着进程 —— 用户就是
        #   "不知道程序还在跑，更不知道怎么退出"。这条路径必须真退出。
        if self._tray is None:
            if self._confirm_exit_on_close():
                self._stop_service()
                ev.accept()
            else:
                ev.ignore()
            return
        ev.ignore()
        self.hide()
        if self._tray is not None:
            self._tray.showMessage(
                "按键序列工具", "已最小化到托盘（服务仍在运行）\n"
                "要彻底退出：右键托盘图标 → 退出",
                QSystemTrayIcon.Information, 4000)

    def _confirm_exit_on_close(self) -> bool:
        """没有托盘可兜底时，关窗=退出，必须问一次（否则误关就丢服务）。"""
        from PySide6.QtWidgets import QMessageBox
        try:
            r = QMessageBox.question(
                self, "退出确认",
                "本机没有可用的系统托盘，关闭这个窗口会**彻底退出**"
                "（远程控制服务将停止）。\n\n确定要退出吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            return r == QMessageBox.Yes
        except Exception:
            # 问不出来（无控制台等）时保守处理：不退，避免误杀服务
            return False

    # ---------------------------------------------------- 最小化 / 恢复
    def changeEvent(self, ev) -> None:
        # 最小化要有明确回执：否则"点了最小化 == 不知道程序还活着"。
        # 只提示一次状态变化，不刷屏。
        try:
            if ev.type() == QEvent.Type.WindowStateChange:
                now_min = self.isMinimized()
                if now_min != getattr(self, "_was_min", False):
                    self._was_min = now_min
                    if now_min:
                        self.tray_balloon(
                            "已最小化，服务仍在运行（右键托盘图标可退出）")
                    else:
                        self.statusBar().showMessage("已从最小化恢复", 3000)
        except Exception:
            pass
        super().changeEvent(ev)

    def tray_balloon(self, text: str) -> None:
        try:
            if self._tray is not None:
                self._tray.showMessage("按键序列工具", text,
                                       QSystemTrayIcon.Information, 3000)
        except Exception:
            pass


def main() -> int:
    # ⛔ 单实例守卫已提前到模块顶层（import agent.agent 之前），
    #    这里不再重复抢互斥量 —— 否则第二次 CreateMutexW 会误判为
    #    "已有实例"而把自己退出。见文件顶部注释（2026-12-02 事故）。
    from PySide6.QtWidgets import QApplication
    app = QApplication(sys.argv)
    app.setApplicationName("按键序列工具")
    startup = "--startup" in sys.argv[1:]   # 开机自启拉起来的：静默托盘
    # exe 被挪过位置就把注册表里的老路径修回（静默版独立值名）
    if startup:
        try:
            AUTOSTART.ensure_current_path("quiet")
        except Exception:
            pass
    # 关窗只是隐藏，必须靠托盘退出 —— 与普通版自启模式同一口径
    app.setQuitOnLastWindowClosed(False)
    win = QuietWindow()
    # 自启且托盘可用 → 静默（不弹窗）；否则必须有窗口（托盘不可用时
    # 进程在后台没法管，与普通版同一处理）
    if (not startup) or win._tray is None:
        win.show()
    else:
        try:
            win._tray.showMessage(
                "按键序列工具", "已随开机自动运行（服务已启动）\n"
                "双击托盘图标打开面板，右键可退出",
                QSystemTrayIcon.Information, 4000)
        except Exception:
            pass
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())