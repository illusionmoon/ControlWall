# -*- coding: utf-8 -*-
"""CameraWallWindow —— 屏幕墙：**只负责看和发命令**（2026-10-04 重构）。

以前这一个类身兼两职：既要铺格子显示，又要在格子里接管键鼠（焦点页搬移、
网格占位符、藏菜单栏、藏 ⛶、停轮换、装/卸全局键盘钩子、合成光标……）。
边界情况越堆越多，改动一处碰三处。用户一句话定了方向：

    「屏幕墙就只当屏幕墙和发命令的工具，需要控制其中一个就打开额外的窗口，
      不要在墙里控制，太难做了。」

于是现在：
* **看**：网格铺画面 + 自动轮换 + 局域网发现 + 增删改排序（保留原样）
* **命令**：选中一台（或全部）→ 发文字 / 发组合键 / 松开所有键 / 截图 /
  打开**独立控制窗口**（gui/remote.py，真正的键鼠接管在那边）
* 双击格子或点 ⛶ = 打开该机的独立控制窗口

删掉的：焦点页 page_focus、enterFocus/exitFocus、Qt 键鼠转发、低级键盘钩子、
合成光标、Alt+F4 两段确认 —— 全部搬到 RemoteWindow，各管各的窗口。
"""
from __future__ import annotations

import datetime
import os
import sys
import threading
import time
import webbrowser
from typing import Optional

from PySide6.QtCore import QEvent, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog,
                               QDialogButtonBox, QFileDialog, QGridLayout,
                               QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMainWindow,
                               QMenu, QMessageBox, QPushButton, QVBoxLayout,
                               QWidget)

from .dialogs import AddHostDialog, ReorderDialog, ScanDialog, ScanThread
from .i18n import _, current_lang, detect_lang, set_lang
from .input import send_once, client_name
from .remote import RemoteWindow
from .scan import local_ips, is_virtual_only_addr
from .store import load_hosts, load_view, save_hosts, save_view
from .tile import CameraTile
from . import autostart as AUTOSTART
from . import wol as WOL
from ._ordering import reorder_hosts, find_index_by_url

_GRIDS = (("22", "网格 2×2"), ("32", "网格 3×2"), ("33", "网格 3×3"),
          ("42", "网格 4×2"), ("43", "网格 4×3"))

# 墙格子的取流档位：帧率适中、分辨率按格子大小自适应。
# ⛔ 以前 WALL_FPS=8 —— 用户看到的"FPS 很低"就是这个：光看墙不动手时只有 8fps，
#    画面一格一格地跳。局域网带宽够，提到 15fps 观感就顺了（自适应后每帧只有
#    几十 KB，8 台一起也就 ~25Mbps）。分辨率不写死：view 拿到首帧后按格子
#    实际宽度挑档（SCALE_STEPS），这里只是首帧前的起步值。
WALL_FPS = 15
WALL_SCALE = 0.35

# 墙画面帧率档位（视图菜单里可选）。以前写死 WALL_FPS —— 机器一多（十几台）
# 主控端解码跟不上，用户却没有任何办法降负载。给三档，存 ini 里记住。
_WALL_FPS_LEVELS = (("省流 8 fps（机器多/主控端弱）", 8),
                    ("标准 15 fps（推荐）", 15),
                    ("流畅 25 fps（机器少/要跟手）", 25))

# 状态栏在线数统计的刷新周期（只数灯，不解码，2s 足够了）
STATS_PERIOD_SEC = 2.0


def _build_stamp() -> str:
    """状态栏显示「build MM-DD HH:MM」——这个 exe 是什么时候打包的。

    为什么加（2026-10-22 真事故）：用户在 192.168.1.109 跑了一个月前的旧
    Wall exe，点「原画」整进程猝退（旧 cwmf.drain 双释放，见 memory
    2026-10-22.md），而界面没有任何版本信息，第一轮排查完全找错方向。
    取 **exe 自身 mtime**：PyInstaller onefile 打包出来后没人改它，mtime
    就是打包时间，零构建改动。
    ⛔ 只对打包产物显示（sys.frozen）：源码跑时显示的是 python.exe 的
       时间，那是解释器的构建时间，会误导。
    """
    try:
        if not getattr(sys, "frozen", False):
            return ""
        # 优先 version.py 的 BUILD_ID（tools/build.py 打包时写，与崩溃日志
        # 会话横幅同源）；拿不到再退回 exe mtime（手动裸跑 pyinstaller 时）。
        try:
            from version import BUILD_ID
            if BUILD_ID and BUILD_ID != "unknown":
                return f"build {BUILD_ID}"
        except Exception:
            pass
        exe = str(getattr(sys, "executable", "") or "")
        if not exe or not os.path.exists(exe):
            return ""
        ts = os.path.getmtime(exe)
        return datetime.datetime.fromtimestamp(ts).strftime("build %m-%d %H:%M")
    except Exception:
        return ""

# ⛔ 周期自动发现：以前只在开墙时扫一次 —— 被控端后上线（或临时掉线又回来）
#    就永远不出现，用户体感"墙对已经上线的被控端反应非常慢"，只能手动扫。
#    一轮 UDP+TCP 扫描实测 1.9s、后台线程，15s 一轮毫无压力。
SCAN_PERIOD_SEC = 15.0

# 离线自动唤醒的检查周期（默认不开这个开关，见 toggle_auto_wake）。
# 5 分钟而不是 15 秒：唤醒包是广播，扫太勤会给整个网段添噪声；而机器开机
# 本身要几十秒，几分钟粒度足够。
AUTO_WAKE_SEC = 300.0

# 常用组合键（主控端本机截走的键，只能显式发给被控端）
_COMBOS = (
    ("Alt+Tab（切窗口）", ["alt", "tab"]),
    ("Alt+Shift+Tab（反向切）", ["alt", "shift", "tab"]),
    ("Alt+F4（关窗口）", ["alt", "f4"]),
    ("Esc", ["esc"]),
    ("Win（开始菜单）", ["win"]),
    ("Win+L（锁屏）", ["win", "l"]),
    ("Win+D（显示桌面）", ["win", "d"]),
    ("Win+R（运行）", ["win", "r"]),
    ("Win+E（此电脑）", ["win", "e"]),
    ("Ctrl+Shift+Esc（任务管理器）", ["ctrl", "shift", "esc"]),
    ("Ctrl+Esc（开始菜单）", ["ctrl", "esc"]),
    ("PrintScreen（截图）", ["printscreen"]),
)


def _tunnel_addr(ip: str) -> bool:
    """隧道/无效地址的特征判断（不看 ipconfig，网卡不在也能认出来）。

    为什么要有第二套判据：`is_virtual_only_addr()` 依赖**当前**那张虚拟网卡
    存在。v2ray 关掉时 sing-box 的 TUN 就没了，判据直接失效 —— 判据脚本里
    造了个"没有 TUN 也在导入脏数据"的场景，一跑就红（2026-10-11）。

    这里只挑**永远不会是局域网被控端**的地址段，宁可窄也别误伤：
      * 100.64.0.0/10  CGNAT（Tailscale / ZeroTier 专用段）
      * 169.254.0.0/16 APIPA（没拿到 DHCP 时的假地址）
      * 回环 / 组播 / 0.0.0.0 / 255.255.255.255
    """
    try:
        import ipaddress as _ipa
        a = _ipa.IPv4Address(str(ip).strip())
        # ⛔ 别用 is_private 做前置过滤：Python 3.12+ 把 CGNAT(100.64/10)
        #    从私有段里挪出去了，is_private=False → 前置短路直接放行，
        #    Tailscale 地址照样进得来（判据脚本当场抓到）。只按具体网段判。
        n = int(a)
        if 0x64400000 <= n <= 0x647FFFFF:          # 100.64.0.0/10
            return True
        if 0xA9FE0000 <= n <= 0xA9FEFFFF:          # 169.254.0.0/16
            return True
        return a.is_loopback or a.is_multicast or a.is_unspecified
    except Exception:
        return False


def occ_text(names, me: str) -> str:
    """「谁在控制」角标文案（纯函数，便于断言；UI 只负责画）。

    ⛔ 自己的名字要从"别人"里排掉：本机另开一个控制窗时，用户看到
       "你 + 0 人" 会以为有鬼；显示"你正在控制"才是实话。
    """
    names = [str(x) for x in (names or [])]
    if not names:
        return ""
    others = [x for x in names if x.lower() != str(me or "").lower()]
    mine = len(names) - len(others)
    if not others:
        if mine <= 0:
            return ""
        # 同一台机器开多个控制窗（测试/双屏）时名字都等于本机名：
        # 说"你正在控制"会漏掉"有两个窗口"这个事实。
        return "● 你正在控制" if mine == 1 else f"● 你有 {mine} 个窗口在控制"
    head = "、".join(others[:2]) + ("…" if len(others) > 2 else "")
    if mine == 0:
        return f"● {head} 控制中"
    return f"● 你 + {len(others)} 人控制中"


class _OccProbe(QThread):
    """轮询各被控端「谁在控制我」（/status 的 controls 字段）。

    ⛔ 为什么在墙这一层统一查，而不是每个格子各查一次：格子 × 台数 = N 条
       连接 N 个线程，全在 UI 进程里，机器一多就先把自己拖慢。这里一个
       后台线程串行查完一次性回主线程分发。
    ⛔ 绝不发在 UI 线程（哪怕 /status 只要 3ms，失联时是 2s）。
    """

    result = Signal(dict)        # {base: {"n":.., "names":[..], "items":[..]}}

    def __init__(self, targets, parent=None):
        super().__init__(parent)
        self._targets = targets          # [(base, token)]
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        import http.client
        import json as _json
        from urllib.parse import urlparse as _urlparse
        out: dict = {}
        for base, token in self._targets:
            if self._stop:
                return
            try:
                u = _urlparse(base if "://" in base else "http://" + base)
                conn = http.client.HTTPConnection(
                    u.hostname or "127.0.0.1", u.port or 27610, timeout=1.5)
                try:
                    headers = {"X-Client-Name": client_name()}
                    if token:
                        headers["X-Token"] = token
                    conn.request("GET", "/status", headers=headers)
                    body = conn.getresponse().read()
                finally:
                    conn.close()
                st = _json.loads(body.decode("utf-8", "replace") or "{}")
                ctl = st.get("controls") or {}
                out[base] = {"n": int(ctl.get("n", 0) or 0),
                             "names": list(ctl.get("names") or []),
                             "items": list(ctl.get("items") or [])}
            except Exception:
                # 连不上的机器不写进结果：上层据此清掉旧角标（不能留着假"有人在控制"）
                out[base] = {"n": 0, "names": [], "items": []}
        if not self._stop:
            self.result.emit(out)


class _ExitAllWorker(QThread):
    """批量退出被控端的后台线程（⛔ UI 线程绝不 wait/同步 HTTP）。"""

    done = Signal(int, int, str)          # 成功数, 失败数, 明细

    def __init__(self, targets, parent=None):
        super().__init__(parent)
        self._targets = targets           # [(name, base, token)]
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        ok, fail, detail = 0, 0, []
        for name, base, token in self._targets:
            if self._stop:
                break
            good, why = _post_exit_agent(base, token)
            if good:
                ok += 1
            else:
                fail += 1
                detail.append(f"{name}：{why or '失败'}")
        self.done.emit(ok, fail, "\n".join(detail))


def _post_exit_agent(base: str, token: str, timeout: float = 3.0):
    """POST /exit（wall 侧专用，不带任何界面）。返回 (是否成功, 失败原因)。"""
    import http.client
    import json as _json
    from urllib.parse import urlparse as _urlparse
    try:
        u = _urlparse(base if "://" in base else "http://" + base)
        conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                          u.port or 27610, timeout=timeout)
        obj = {"action": "exit"}
        if token:
            obj["token"] = token
        conn.request("POST", "/exit", _json.dumps(obj).encode("utf-8"),
                     {"Content-Type": "application/json"})
        r = conn.getresponse()
        r.read(200)
        conn.close()
        return (r.status == 200, "" if r.status == 200 else f"HTTP {r.status}")
    except Exception as e:
        return False, str(e)


class _UpdateWorker(QThread):
    """远程更新被控端：/status 识别程序名与版本 → 匹配新包 → POST /update。

    ⛔ UI 线程绝不发 HTTP；上传大文件（~87MB/台）必须在此后台线程。
    """

    progress = Signal(str)
    done = Signal(list)                  # [(name, ok, detail)]

    def __init__(self, targets, files, parent=None):
        super().__init__(parent)
        self._targets = targets          # [(name, base, token)]
        self._files = files              # {exe 名小写: (path, size, sha256)}

    def _http(self, base, token, method, path, body=None, headers=None,
              timeout=5.0):
        import http.client
        from urllib.parse import urlparse as _u
        u = _u(base if "://" in base else "http://" + base)
        c = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                       u.port or 27610, timeout=timeout)
        hd = dict(headers or {})
        if token:
            hd.setdefault("X-Token", token)
        c.request(method, path, body=body, headers=hd)
        r = c.getresponse()
        b = r.read(65536)
        c.close()
        return r.status, b

    def run(self) -> None:
        results = []
        for name, base, token in self._targets:
            if self.isInterruptionRequested():
                break
            self.progress.emit(f"{name}：查询当前版本…")
            try:
                st, b = self._http(base, token, "GET", "/status")
                info = (__import__("json").loads(
                    b.decode("utf-8", "replace")) if st == 200 else {})
            except Exception:
                info = {}
            exe_name = str(info.get("exe", "")).lower()
            cur = str(info.get("build", "?"))
            hit = self._files.get(exe_name)
            if hit is None:
                results.append((name, False,
                                f"运行的是 {exe_name or '未知程序'}"
                                f"（build {cur}），未提供对应新包，已跳过"))
                continue
            path_, _size, sha = hit
            self.progress.emit(f"{name}（build {cur}）：上传 "
                               f"{os.path.basename(path_)}…")
            try:
                with open(path_, "rb") as f:
                    data = f.read()
            except Exception as e:
                results.append((name, False, f"读新包失败：{e}"))
                continue
            try:
                rc, body = self._http(
                    base, token, "POST", "/update", body=data,
                    headers={"Content-Type": "application/octet-stream",
                             "X-SHA256": sha}, timeout=300.0)
                ok = rc == 200
                why = "" if ok else f"HTTP {rc} {body[:100]}"
            except Exception as e:
                ok, why = False, str(e)
            results.append((name, ok,
                            "已推送，将自动替换重启" if ok else why))
        self.done.emit(results)


class CameraWallWindow(QMainWindow):
    """屏幕墙：显示 + 发命令。"""

    _scanDone = Signal(object)     # 后台扫描结果 -> 主线程合并
    _wakeDone = Signal(str, bool)  # 唤醒结果 -> 主线程提示（消息, 是否成功）

    def __init__(self) -> None:
        super().__init__()
        # ⛔ 配置必须第一行就读：下面网格尺寸/开关都要用它。
        #    曾经把 load_view() 写在中间，结果上面引用 view 直接 UnboundLocalError
        #    —— 窗口构造就崩，exe 起来一片黑什么都没有（冒烟测试专门盯这里）。
        view = load_view()
        self._view = view
        self._title = "ControlWall — 屏幕墙"
        # ⛔ 版本号进标题栏（2026-10-23：用户两次抱怨"看不到版本号"——
        #   只在底部统计标签里会被临时消息和视觉忽略挤掉，标题栏常驻）。
        _st = _build_stamp()
        if _st:
            self._title += f"  [{_st}]"
        self.setWindowTitle(self._title)
        self.resize(1280, 800)

        self._scan_thread = None
        # Win 类快捷键是否留在主控端本机（传给新开的 RemoteWindow，默认否）
        self._local_win = bool(view.get("localWinKeys", False))
        self._cursor_mode = self._read_cursor_mode(view)
        self._remote_windows: list = []   # 已打开的独立控制窗口
        self._pad_panel = None
        self._pad_bcast = None
        self._pad_poller = None
        self._pad_windows: list = []

        # ---- 数据 ----
        self.hosts: list[dict] = []
        self.cams: list[dict] = []
        self.tiles: list[CameraTile] = []
        self.tile_index_map: dict = {}
        self.selected_index = -1
        self.current_page = 0

        self.grid_cols = max(1, view["gridN"] // 10)
        self.grid_rows = max(1, view["gridN"] % 10)
        self.auto_rotate = bool(view["autoRotate"])
        self._rotate_sec = int(view["rotateSec"])
        # 2026-10-11 补的一批视图开关（借鉴源有而我们一直缺）
        self._wall_fps = int(view.get("wallFps", WALL_FPS) or WALL_FPS)
        self._keepalive_min = bool(view.get("keepAliveWhenMin", False))
        self._confirm_quit = bool(view.get("confirmQuit", True))
        self._filter_text = ""
        self._group_filter = str(view.get("group", "") or "")

        central = QWidget(self)
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        self._build_filter_bar()
        lay.addWidget(self.filter_bar)
        self.page_grid = QWidget(central)
        self.grid = QGridLayout(self.page_grid)
        self.grid.setSpacing(4)
        lay.addWidget(self.page_grid)
        self.filter_bar.setVisible(bool(view.get("showFilter", False)))

        # 状态栏右端常驻「共 N · 在线 X · 离线 Y」——以前只有翻页时一闪而过的
        # 一行提示，机器一多根本看不出哪几台掉了。
        self._stats_lbl = QLabel("")
        self._stats_lbl.setStyleSheet("color:#9fb0c0; padding:0 6px;")
        self.statusBar().addPermanentWidget(self._stats_lbl)
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(int(STATS_PERIOD_SEC * 1000))
        self._stats_timer.timeout.connect(self._update_stats)
        self._stats_timer.start()
        # 「谁在控制这台」角标：每 3s 统一查一遍所有被控端的 /status.controls。
        # ⛔ 只是显示，绝不参与"能不能开控制窗"的判断 —— 两台主控端同时控制
        #    同一台是**允许**的（输入叠加），占用只用于"让你知道还有别人"。
        self._occ_thread = None
        self._occ_timer = QTimer(self)
        self._occ_timer.setInterval(3000)
        self._occ_timer.timeout.connect(self._poll_occupancy)
        self._occ_timer.start()
        self.statusBar().setVisible(bool(view.get("showStatusBar", True)))
        self._apply_bg()
        # 记住的启动屏（--screen 或菜单选过）：show() 之后才挪得动，延后一拍
        _ss = int(view.get("startScreen", 0) or 0)
        if _ss > 0:
            QTimer.singleShot(400, lambda: self.apply_start_screen(_ss, remember=False))

        self.rotate_timer = QTimer(self)
        self.rotate_timer.timeout.connect(self.next_page)
        if self.auto_rotate:
            self.rotate_timer.start(self._rotate_sec * 1000)

        self._build_menu()
        self.reload_cams()
        self._scanDone.connect(self._on_auto_scan)
        QTimer.singleShot(600, self._auto_scan)   # 开墙就后台找一遍，不阻塞界面
        # ⛔ 周期自动发现（SCAN_PERIOD_SEC 一轮）：以前只扫这一次 —— 被控端
        #    后上线（或临时掉线又回来）就永远不出现，用户只能手动扫。
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(int(SCAN_PERIOD_SEC * 1000))
        self._scan_timer.timeout.connect(lambda: self._auto_scan(quiet=True))
        if bool(self._view.get("autoScan", True)):
            self._scan_timer.start()

        # 远程唤醒（WOL）：结果回执 + 可选的对离线机器周期性自动唤醒
        self._wakeDone.connect(self._on_wake_done)
        self._last_wake_at = {}                    # "ip:mac" -> 上次唤醒时刻
        self._autowake = bool(self._view.get("autoWake", False))
        self._autowake_timer = QTimer(self)
        self._autowake_timer.setInterval(int(AUTO_WAKE_SEC * 1000))
        self._autowake_timer.timeout.connect(self._autowake_tick)
        if self._autowake:
            self._autowake_timer.start()

    # ---------------------------------------------------- 过滤栏（Ctrl+F）
    def _build_filter_bar(self) -> None:
        """顶部一行：关键字过滤 + 分组下拉。机器一多（十几台）没有这个是真找不到。

        默认隐藏（showFilter 关），Ctrl+F 随时呼出 —— 借鉴源的墙一直挂着搜索框，
        但那会永久占掉一行画面高度，我们按 Ctrl+F 弹出更划算。
        """
        bar = QWidget(self)
        h = QHBoxLayout(bar)
        h.setContentsMargins(6, 4, 6, 2)
        h.setSpacing(6)
        self.filter_bar = bar
        self.ed_filter = QLineEdit(bar)
        self.ed_filter.setPlaceholderText(
            "按名字 / IP / 分组 过滤（Esc 清空并关闭，Ctrl+F 呼出）")
        self.ed_filter.setClearButtonEnabled(True)
        self.ed_filter.textChanged.connect(self._on_filter_changed)
        h.addWidget(QLabel(_("查找："), bar))
        h.addWidget(self.ed_filter, 1)
        self.btn_group = QPushButton(_("分组：全部"), bar)
        self.btn_group.setFixedWidth(150)
        h.addWidget(self.btn_group)
        self.lb_filter_cnt = QLabel("", bar)
        self.lb_filter_cnt.setStyleSheet("color:#9fb0c0;")
        h.addWidget(self.lb_filter_cnt)
        btn_x = QPushButton("×", bar)
        btn_x.setFixedWidth(28)
        btn_x.setToolTip("关闭过滤栏并清除过滤")
        btn_x.clicked.connect(self._close_filter_bar)
        h.addWidget(btn_x)
        self._refresh_group_menu()

    def show_find(self) -> None:
        """Ctrl+F：呼出过滤栏并把光标放进输入框。"""
        self.filter_bar.setVisible(True)
        self.ed_filter.setFocus()
        self.ed_filter.selectAll()

    def _close_filter_bar(self) -> None:
        self.ed_filter.blockSignals(True)
        self.ed_filter.clear()
        self.ed_filter.blockSignals(False)
        self._filter_text = ""
        self.filter_bar.setVisible(False)
        self.rebuild_tiles()

    def _on_filter_changed(self, text: str) -> None:
        self._filter_text = str(text or "").strip().lower()
        self.rebuild_tiles()

    def _groups(self) -> list:
        """hosts.json 里出现过的所有分组名（按出现顺序，去重）。"""
        out: list = []
        for h in self.hosts:
            g = str(h.get("group", "") or "").strip()
            if g and g not in out:
                out.append(g)
        return out

    def _refresh_group_menu(self) -> None:
        """分组按钮的菜单每次重建：分组会随 hosts 增删而变，缓存会变脏。"""
        try:
            m = QMenu(self.btn_group)
            a_all = m.addAction(_("全部"))
            a_all.setCheckable(True)
            a_all.setChecked(not self._group_filter)
            a_all.triggered.connect(lambda _=False: self.set_group_filter(""))
            for g in self._groups():
                a = m.addAction(g)
                a.setCheckable(True)
                a.setChecked(g == self._group_filter)
                a.triggered.connect(lambda _=False, gg=g: self.set_group_filter(gg))
            m.addSeparator()
            m.addAction(_("把选中机器移入分组…"), self.on_move_to_group)
            self.btn_group.setMenu(m)
        except Exception:
            pass
        self.btn_group.setText(_("分组：") + (self._group_filter or _("全部")))

    def set_group_filter(self, name: str) -> None:
        self._group_filter = str(name or "")
        self._view["group"] = self._group_filter
        try:
            save_view(self._view)
        except Exception:
            pass
        self._refresh_group_menu()
        self.rebuild_tiles()

    def on_move_to_group(self) -> None:
        """把当前选中的机器挪到某个分组（顺手建新组）。"""
        idx = self.selected_index
        if not (0 <= idx < len(self.cams)):
            QMessageBox.information(self, _("分组"), _("先单击一个格子选中它。"))
            return
        cam = self.cams[idx]
        host_i = int(cam["id"]) if str(cam["id"]).isdigit() else -1
        if not (0 <= host_i < len(self.hosts)):
            return
        cur = str(self.hosts[host_i].get("group", "") or "")
        name, ok = QInputDialog.getText(
            self, _("分组"), f"把「{cam.get('name','')}」放进哪个分组？"
                             f"（留空=不分组，填新名字=新建组）",
            text=cur)
        if not ok:
            return
        self.hosts[host_i]["group"] = str(name or "").strip()
        self._save_hosts()
        self.reload_cams()
        self.statusBar().showMessage(
            f"「{cam.get('name','')}」已归入「{self.hosts[host_i]['group'] or '未分组'}」", 4000)

    def _visible_cams(self) -> list:
        """过滤 + 分组之后真正要铺的机器（原始下标保存在 cam["id"] 里）。"""
        out = []
        for c in self.cams:
            if self._group_filter:
                i = int(c["id"]) if str(c["id"]).isdigit() else -1
                g = str(self.hosts[i].get("group", "") or "") if 0 <= i < len(self.hosts) else ""
                if g != self._group_filter:
                    continue
            if self._filter_text:
                i = int(c["id"]) if str(c["id"]).isdigit() else -1
                g = str(self.hosts[i].get("group", "") or "") if 0 <= i < len(self.hosts) else ""
                hay = " ".join([str(c.get("name", "")), str(c.get("url", "")), g]).lower()
                if self._filter_text not in hay:
                    continue
            out.append(c)
        return out

    # ---------------------------------------------------- 统计 / 背景图
    def _update_stats(self) -> None:
        """状态栏常驻「共 N · 在线 X · 离线 Y · build 时间」。

        ⛔ 只数格子状态灯，不去连、不发请求 —— 每 2s 跑一次的东西必须是免费的。
        ⛔ build 时间戳是 2026-10-22 加的：用户机器上跑了一个月前的旧 exe，
           界面却完全看不出版本，「选原画就闪退」查了半天才发现是旧 build 的
           cwmf.drain 双释放（见 memory 2026-10-22.md）。时间戳取 **exe 自身
           mtime**（PyInstaller onefile 打包后不再改动它=打包时间），零构建
           改动；源码跑（sys.frozen 不存在）时不显示，免得显示 python.exe 的
           时间造成误解。
        """
        try:
            total = len(self.cams)
            if total == 0:
                self._stats_lbl.setText("")
                return
            online = 0
            for t in self.tiles:
                try:
                    if t.is_connected():
                        online += 1
                except Exception:
                    pass
            # 只统计"当前页可见"的格子不够（翻页后会跳变），所以用灯的总数：
            # 不可见的格子没建 widget，这里按总数减去在线数得到"掉线或未显示"。
            shown = len(self.tiles)
            offline = total - online if shown else total
            stamp = _build_stamp()
            self._stats_lbl.setText(
                f"共 {total} 台 · 在线 {online} · 掉线 {offline}"
                + (f" · {stamp}" if stamp else ""))
        except Exception:
            pass

    # ------------------------------------------------- 谁在控制（占用角标）
    def _poll_occupancy(self) -> None:
        """每 3s 一次：后台查所有被控端的「当前控制者」。"""
        t = self._occ_thread
        if t is not None:
            # ⛔ 必须 try：上一轮结束后 deleteLater 已经把 C++ 对象删了，
            #    再调 t.isRunning() 会抛 "Internal C++ object already deleted"，
            #    3s 一次的定时器就会开始刷异常栈。删掉就当没有。
            try:
                if t.isRunning():
                    return           # 上一轮还没回来（有机器失联时最多 1.5s/台）
            except RuntimeError:
                t = None
                self._occ_thread = None
        targets = [(self._base(c), self._token(c)) for c in self.cams
                   if self._base(c)]
        if not targets:
            return
        w = _OccProbe(targets, self)
        w.result.connect(self._apply_occupancy)
        w.finished.connect(lambda w=w: self._on_occ_done(w))
        self._occ_thread = w
        w.start()

    def _on_occ_done(self, w) -> None:
        """线程收尾：先把引用清掉，再交给 Qt 删（顺序反了会留下悬空引用）。"""
        if self._occ_thread is w:
            self._occ_thread = None
        try:
            w.deleteLater()
        except RuntimeError:
            pass

    def _apply_occupancy(self, info: dict) -> None:
        """把「谁在控制」写到对应格子上。

        ⛔ 自己控制的要标出来（"你 + 1 人"）：否则用户会以为是别人在抢，
           实际是自己另一个窗口。本机身份 = 本机名（和发出去的 X-Client-Name 同源）。
        """
        me = client_name()
        for tile, idx in list(self.tile_index_map.items()):
            if not (0 <= idx < len(self.cams)):
                continue
            base = self._base(self.cams[idx])
            d = info.get(base) or {}
            n = int(d.get("n", 0) or 0)
            names = [str(x) for x in (d.get("names") or [])]
            if n <= 0:
                try:
                    tile.set_occupancy("")
                    # ⛔ 不能简单 setToolTip("")：会把「连不上该怎么修」
                    #    （防火墙/代理那套提示）一起擦掉，那才是用户最需要的。
                    tile._apply_error_tooltip()
                except (RuntimeError, AttributeError):
                    continue
                continue
            txt = occ_text(names, me)
            if not txt:
                continue
            tip = "正在控制这台被控端的机器：\n" + "\n".join(
                f"· {x}（本机）" if x.lower() == me.lower() else f"· {x}"
                for x in names)
            tip += "\n\n多台同时控制是允许的（输入叠加），但会互相干扰。"
            try:
                tile.set_occupancy(txt)
                tile.setToolTip(tip)
            except RuntimeError:
                continue

    # ------------------------------------------------- 同步控制（多窗口同操作）
    def _sync_enabled(self) -> bool:
        return bool(getattr(self, "act_sync", None) and self.act_sync.isChecked())

    def _set_sync_from_remote(self, on: bool) -> None:
        """控制窗里的「同步」勾选 → 唯一的状态源仍是墙上的 act_sync。"""
        if getattr(self, "act_sync", None) is not None:
            self.act_sync.setChecked(bool(on))
        self._on_sync_toggled(bool(on))

    def _sync_targets(self) -> list:
        """同步目标 = 其它已打开控制窗的机器 [(base, token)]。

        ⛔ 只同步「已经开着控制窗」的那几台：把指令发给没在看画面的机器
           是纯粹的误操作（用户根本不知道它被执行了）。
        """
        if not self._sync_enabled():
            return []
        out = []
        for w in list(self._remote_windows):
            try:
                out.append((w.base_url(), w.token()))
            except RuntimeError:
                continue
        return out

    def _apply_bg(self) -> None:
        """墙背景图（借鉴源有 wallpaper）。空=原来的深色底。"""
        self.page_grid.setObjectName("page_grid")
        # ⛔ 这行曾经被误删过：p 未定义 → NameError → 被下面的 except 吞掉，
        #    表现是"选了图但完全没变化"，一句日志都没有（判据脚本当场抓到）。
        p = str(self._view.get("bgImage", "") or "")
        try:
            import os as _os
            if p and _os.path.isfile(p):
                # 路径必须加引号：Windows 用户名带空格/中文时裸路径会被 CSS 截断，
                # 表现为"选了图但没变化"，而代码一句错都没报。
                url = p.replace("\\", "/")
                self.setStyleSheet(
                    '#page_grid { background-image: url("%s");'
                    ' background-position: center;'
                    ' background-repeat: no-repeat; }' % url)
            else:
                self.setStyleSheet("")
        except Exception as _e:
            # ⛔ 绝不静默：背景图这块以前就是"选了没反应也没报错"，
            #    排查全靠猜。出错就把原因说出来（状态栏 + 打印）。
            print(f"[wall] 背景图设置失败：{_e}", flush=True)
            try:
                self.statusBar().showMessage(f"背景图没设上：{_e}", 6000)
            except Exception:
                pass

    def on_bg_image(self) -> None:
        p, _sel_filter = QFileDialog.getOpenFileName(
            self, _("选择墙背景图"), "", "图片 (*.png *.jpg *.jpeg *.bmp)")
        if not p:
            return
        self._view["bgImage"] = p
        save_view(self._view)
        self._apply_bg()
        self.statusBar().showMessage(f"墙背景图已设为 {p}", 5000)

    def clear_bg_image(self) -> None:
        self._view["bgImage"] = ""
        save_view(self._view)
        self._apply_bg()
        self.statusBar().showMessage("已清除墙背景图", 4000)

    # ---------------------------------------------------- 新增视图开关的落点
    def set_wall_fps(self, n: int) -> None:
        """切换墙格子帧率档位并重连（URL 里的 fps 只在建砖时生效，必须重建）。

        机器多的时候这是唯一能把主控端 CPU 压下来的旋钮 —— 以前写死 15。
        """
        n = int(n or 15)
        self._wall_fps = n
        self._view["wallFps"] = n
        save_view(self._view)
        for k, a in getattr(self, "_fps_actions", {}).items():
            a.setChecked(k == n)
        self.rebuild_tiles()
        self.statusBar().showMessage(
            f"墙画面帧率已设为 {n} fps（下次新建格子生效，已重连）", 5000)

    def toggle_keepalive(self, on: bool) -> None:
        self._keepalive_min = bool(on)
        self._view["keepAliveWhenMin"] = bool(on)
        save_view(self._view)
        self.statusBar().showMessage(
            "最小化时继续收流：开" if on else "最小化时暂停解码：开（省 CPU，连接不断）",
            4000)

    def toggle_statusbar(self, on: bool) -> None:
        self._view["showStatusBar"] = bool(on)
        save_view(self._view)
        self.statusBar().setVisible(bool(on))

    def toggle_confirm_quit(self, on: bool) -> None:
        self._confirm_quit = bool(on)
        self._view["confirmQuit"] = bool(on)
        save_view(self._view)

    def set_language(self, code: str) -> None:
        """切语言。菜单是窗口构造时建的，改完要重开窗口才全量生效。

        ⛔ 不搞"运行时逐项刷新"：那要给每个 QAction 存原文再回译，漏一个就是
           中英混排，比"提示重启"难看得多。
        """
        self._view["lang"] = code
        save_view(self._view)
        set_lang(code)
        QMessageBox.information(
            self, _("语言(&L)").replace("(&L)", ""),
            "已切换为 English，重启屏幕墙后完整生效。" if code == "en"
            else "已切换为简体中文，重启屏幕墙后完整生效。")

    def apply_start_screen(self, n: int, remember: bool = True) -> bool:
        """把墙挪到第 n 块屏（1 起数），并记住（下次开机自己就在那儿）。

        借鉴源有 --screen 且会记忆 —— 值班机常年插在固定的某块屏上，
        每次开机都要手动拖过去属于白做工。
        """
        try:
            from PySide6.QtWidgets import QApplication
            scrs = QApplication.screens()
            n = int(n)
            if not (1 <= n <= len(scrs)):
                try:
                    self.statusBar().showMessage(
                        f"没有第 {n} 块屏（本机共 {len(scrs)} 块）", 6000)
                except Exception:
                    pass
                return False
            g = scrs[n - 1].availableGeometry()
            self.move(g.topLeft())
            self.resize(g.size())
            self._view["startScreen"] = n
            if remember:
                save_view(self._view)
            self.statusBar().showMessage(
                f"已放到第 {n} 块屏（{g.width()}×{g.height()}），已记住", 5000)
            return True
        except Exception as e:
            try:
                self.statusBar().showMessage(f"放到第 {n} 块屏失败：{e}", 6000)
            except Exception:
                pass
            return False

    def _fill_screen_menu(self) -> None:
        """「放到哪块屏」菜单：列出本机所有屏幕。"""
        try:
            m = getattr(self, "_screen_menu", None)
            if m is None:
                return
            m.clear()
            from PySide6.QtWidgets import QApplication
            scrs = QApplication.screens()
            cur = int(self._view.get("startScreen", 0) or 0)
            g = QActionGroup(self)
            for i, s in enumerate(scrs):
                gg = s.geometry()
                a = QAction(f"第 {i + 1} 块屏　{gg.width()}×{gg.height()}",
                            self, checkable=True)
                a.setChecked((i + 1) == cur)
                a.triggered.connect(lambda _=False, k=i + 1: self.apply_start_screen(k))
                g.addAction(a)
                m.addAction(a)
            if not scrs:
                a = m.addAction("（没检测到屏幕）")
                a.setEnabled(False)
        except Exception:
            pass

    def on_about(self) -> None:
        QMessageBox.about(
            self, _("关于 ControlWall"),
            "<b>ControlWall</b> — 局域网屏幕墙 / 远程控制<br><br>"
            "主控端（本程序）：显示墙、发命令、开独立控制窗<br>"
            "被控端：ControlWallHost.exe / ControlWallHostQuiet.exe"
            "（控制端口 27610，发现端口 27611）<br><br>"
            "画面只在内容变化时推送，静止时不占带宽；"
            "输入链路已关闭 Nagle，鼠标移动只保留最新坐标。<br><br>"
            "快捷键：<br>"
            "F11 全屏 · F2 改名 · Ctrl+F 查找 · Ctrl+B 批量管理 · "
            "Ctrl+O 开控制窗 · Ctrl+W 唤醒<br><br>"
            "<small>借鉴：CameraWall-src（Qt6 摄像头墙）的墙形态与交互；"
            "采集与恢复策略参考 RustDesk。</small>")

    # ---------------------------------------------------- 批量管理 / 地址簿
    def on_batch_manage(self) -> None:
        """一次勾选多台：删除 / 移入分组。以前只能一台一台删，机器一多是灾难。"""
        if not self.hosts:
            QMessageBox.information(self, _("批量管理…").replace("…", ""),
                                    "还没有被控机。")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"批量管理（{len(self.hosts)} 台）")
        dlg.resize(600, 440)
        v = QVBoxLayout(dlg)
        v.addWidget(QLabel("按住 Ctrl / Shift 多选（或点「全选」）："))
        lst = QListWidget(dlg)
        lst.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for h in self.hosts:
            g = str(h.get("group", "") or "").strip()
            txt = (f"{h.get('name','')}    {h.get('ip','')}:{h.get('port',27610)}"
                   + (f"    [{g}]" if g else ""))
            lst.addItem(txt)
        v.addWidget(lst, 1)
        row = QHBoxLayout()
        btn_all = QPushButton("全选", dlg)
        btn_grp = QPushButton(_("移入分组…"), dlg)
        btn_del = QPushButton(_("删除选中"), dlg)
        for b in (btn_all, btn_grp, btn_del):
            row.addWidget(b)
        v.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Close, dlg)
        bb.rejected.connect(dlg.reject)
        v.addWidget(bb)

        def _rows() -> list:
            return sorted({i.row() for i in lst.selectedIndexes()})

        def do_all() -> None:
            lst.selectAll()

        def do_group() -> None:
            rows = _rows()
            if not rows:
                return
            name, ok = QInputDialog.getText(
                dlg, _("分组"), f"把这 {len(rows)} 台放进哪个分组？（留空=不分组）")
            if not ok:
                return
            for i in rows:
                self.hosts[i]["group"] = str(name or "").strip()
            self._save_hosts()
            self.reload_cams()
            self.statusBar().showMessage(
                f"已把 {len(rows)} 台归入「{str(name or '').strip() or '未分组'}」", 5000)

        def do_del() -> None:
            rows = _rows()
            if not rows:
                return
            if QMessageBox.question(dlg, "删除", f"确定删除这 {len(rows)} 台？"
                                    ) != QMessageBox.Yes:
                return
            kill = set(rows)
            for i in rows:
                if 0 <= i < len(self.hosts):
                    self._forget(self.hosts[i])      # 抹掉"永久忽略"标记
            self.hosts = [h for k, h in enumerate(self.hosts) if k not in kill]
            self._save_hosts()
            self.reload_cams()
            dlg.accept()

        btn_all.clicked.connect(do_all)
        btn_grp.clicked.connect(do_group)
        btn_del.clicked.connect(do_del)
        dlg.exec()

    def on_export_hosts(self) -> None:
        """导出地址簿（JSON 原样 / CSV 表格），换主控机、备份、发给同事。"""
        if not self.hosts:
            QMessageBox.information(self, "导出", "还没有被控机可导出。")
            return
        p, _sel_filter = QFileDialog.getSaveFileName(
            self, _("导出地址簿…").replace("…", ""), "CameraWall-hosts.json",
            "JSON（原样，可再导入） (*.json);;CSV 表格 (*.csv)")
        if not p:
            return
        try:
            if p.lower().endswith(".csv"):
                import csv
                with open(p, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(["name", "ip", "port", "group", "mac", "token"])
                    for h in self.hosts:
                        w.writerow([h.get("name", ""), h.get("ip", ""),
                                    h.get("port", 27610), h.get("group", ""),
                                    h.get("mac", ""), h.get("token", "")])
            else:
                with open(p, "w", encoding="utf-8") as f:
                    f.write(__import__("json").dumps(
                        self.hosts, ensure_ascii=False, indent=2))
            self.statusBar().showMessage(f"已导出 {len(self.hosts)} 台到 {p}", 6000)
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def on_import_hosts(self) -> None:
        """导入地址簿。按 ip:port 去重：已存在的补空字段（比如旧条目没有 mac），
        不覆盖你改过的名字 —— 覆盖名字是最招人烦的行为。"""
        p, _sel_filter = QFileDialog.getOpenFileName(
            self, _("导入地址簿…").replace("…", ""), "",
            "地址簿 (*.json *.csv);;JSON (*.json);;CSV (*.csv);;所有文件 (*.*)")
        if not p:
            return
        try:
            rows: list = []
            if p.lower().endswith(".csv"):
                import csv
                with open(p, "r", encoding="utf-8-sig") as f:
                    for r in csv.DictReader(f):
                        rows.append({
                            "name": (r.get("name") or "").strip(),
                            "ip": (r.get("ip") or "").strip(),
                            "port": int(str(r.get("port") or 27610).strip() or 27610),
                            "group": (r.get("group") or "").strip(),
                            "mac": (r.get("mac") or "").strip(),
                            "token": (r.get("token") or "").strip(),
                        })
            else:
                obj = __import__("json").loads(open(p, encoding="utf-8").read())
                rows = obj if isinstance(obj, list) else [obj]
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return

        have = {(str(h.get("ip", "")).strip(), int(h.get("port", 27610) or 27610))
                for h in self.hosts}
        added, merged = 0, 0
        for r in rows:
            ip = str(r.get("ip", "")).strip()
            # ⛔ 脏数据别进来。两层判据，缺一层都会漏：
            #   is_virtual_only_addr  —— 按**当前** ipconfig 里的虚拟网卡判
            #     （v2ray/WSL 正跑着时准，没跑时它一无所知）
            #   _tunnel_addr          —— 按地址特征判，跟网卡在不在无关
            if is_virtual_only_addr(ip) or _tunnel_addr(ip):
                continue
            port = int(r.get("port") or 27610)
            key = (ip, port)
            if key in have:
                for h in self.hosts:
                    if (str(h.get("ip", "")).strip(), int(h.get("port", 27610) or 27610)) == key:
                        changed = False
                        for k in ("mac", "group", "token"):
                            if not h.get(k) and r.get(k):
                                h[k] = r[k]
                                changed = True
                        if changed:
                            merged += 1
                continue
            name = str(r.get("name") or "").strip() or ip
            taken = {self._name_key(str(h.get("name", ""))) for h in self.hosts}
            if self._name_key(name) in taken:      # 重名就加后缀，绝不静默覆盖
                name = f"{name}（导入）"
                n = 2
                while self._name_key(name) in taken:
                    name = f"{r.get('name') or ip}（导入{n}）"
                    n += 1
            self.hosts.append({"name": name, "ip": ip, "port": port,
                               "token": str(r.get("token", "") or ""),
                               "mac": str(r.get("mac", "") or ""),
                               "group": str(r.get("group", "") or "")})
            have.add(key)
            added += 1
        self._save_hosts()
        self.reload_cams()
        self.statusBar().showMessage(
            f"导入完成：新增 {added} 台，补齐 {merged} 台已有条目（名字未被改动）",
            8000)

    # ---------------------------------------------------------------- 菜单
    def _build_menu(self) -> None:
        mb = self.menuBar()
        m_cam = mb.addMenu("被控机(&H)")
        act_scan = QAction("扫描局域网…", self)
        act_scan.triggered.connect(self.on_scan)
        act_add = QAction("添加被控机…", self)
        act_add.triggered.connect(self.on_add)
        self.act_autoscan = QAction("启动时自动扫描", self, checkable=True)
        self.act_autoscan.setChecked(bool(self._view.get("autoScan", True)))
        self.act_autoscan.triggered.connect(self.toggle_auto_scan)
        act_edit = QAction("编辑选中…", self)
        act_edit.triggered.connect(self.on_edit_selected)
        self.act_rename = QAction("重命名选中…", self)
        self.act_rename.setShortcut("F2")
        self.act_rename.setToolTip("改这台机器在屏幕上显示的名字（不能重名）")
        self.act_rename.triggered.connect(self.on_rename_selected)
        act_del = QAction("删除选中", self)
        act_del.triggered.connect(self.on_remove_selected)
        act_clear = QAction("清空全部", self)
        act_clear.triggered.connect(self.on_clear_all)
        act_reorder = QAction(_("调整顺序…"), self)
        act_reorder.triggered.connect(self.on_reorder)
        # ---- 机器一多就绕不开的三件事：批量删、搬配置、分组 ----
        act_batch = QAction(_("批量管理…"), self)
        act_batch.setShortcut("Ctrl+B")
        act_batch.setToolTip("一次勾选多台：删除 / 移入分组（以前只能一台一台删）")
        act_batch.triggered.connect(self.on_batch_manage)
        act_import = QAction(_("导入地址簿…"), self)
        act_import.setToolTip("从 JSON / CSV 导入被控机列表（换机、给别人装时不用重扫）")
        act_import.triggered.connect(self.on_import_hosts)
        act_export = QAction(_("导出地址簿…"), self)
        act_export.setToolTip("把当前被控机列表存成 JSON / CSV（备份、拷到另一台主控端）")
        act_export.triggered.connect(self.on_export_hosts)
        act_group = QAction(_("把选中机器移入分组…"), self)
        act_group.triggered.connect(self.on_move_to_group)
        # ---- 远程唤醒：机器关机/睡眠时，唯一能叫醒它的办法 ----
        self.act_wake = QAction("唤醒选中（远程开机）", self)
        self.act_wake.setShortcut("Ctrl+W")
        self.act_wake.setToolTip("发 Wake-on-LAN 魔术包叫醒这台机器（需要它的 MAC，"
                                 "且网卡/BIOS 已开启 WoL）")
        self.act_wake.triggered.connect(self.wake_selected)
        self.act_wake_all = QAction("唤醒所有离线的机器", self)
        self.act_wake_all.triggered.connect(self.wake_offline_all)
        self.act_autowake = QAction("离线自动唤醒（每 5 分钟）", self, checkable=True)
        self.act_autowake.setChecked(bool(self._view.get("autoWake", False)))
        self.act_autowake.setToolTip("默认关闭：定时把机器开机是有副作用的动作，"
                                     "需要你明确打开")
        self.act_autowake.triggered.connect(self.toggle_auto_wake)
        self.act_exit_agents = QAction("退出所有被控端程序…", self)
        self.act_exit_agents.setToolTip(
            "统一让所有被控端的程序本体退出（升级/换 exe 前用，不动对方的机器）。\n"
            "退出后这些机器会离线；重启机器（开机自启）或到机器前运行可恢复。\n"
            "⛔ 会先弹确认框列出名单，取消就一个包都不发")
        self.act_exit_agents.triggered.connect(self.agent_exit_all)
        self.act_update_agents = QAction("更新被控端程序…", self)
        self.act_update_agents.setToolTip(
            "把新的被控端 exe 推给各机器：按各自运行中的程序名自动匹配文件，\n"
            "被控端收包后自动退出、替换并重启（读同一份 ini，配置原样回来）。\n"
            "⛔ 被控端必须设置过控制口令，否则拒绝远程更新；会先弹确认框")
        self.act_update_agents.triggered.connect(self.agent_update_all)
        # ⛔ addAction 必须在 act_wake 系列定义之后：这些是实例属性，
        #    在定义它们的那行之前引用会直接 AttributeError（窗口构造即崩）。
        for a in (act_scan, act_add, self.act_autoscan, self.act_rename,
                  act_edit, act_del, act_clear, act_reorder, act_group,
                  act_batch, act_import, act_export,
                  self.act_wake, self.act_wake_all, self.act_autowake,
                  self.act_exit_agents, self.act_update_agents):
            m_cam.addAction(a)
        m_cam.insertSeparator(act_edit)
        m_cam.insertSeparator(act_group)
        m_cam.insertSeparator(self.act_wake)

        # ---- 命令：屏幕墙的存在意义之二 ----
        m_cmd = mb.addMenu("命令(&C)")
        self.act_open = QAction("打开控制窗口…", self)
        self.act_open.setShortcut("Ctrl+O")
        self.act_open.setToolTip("开一个独立窗口完全控制这台机器（键鼠全接管）")
        self.act_open.triggered.connect(self.open_selected)
        m_cmd.addAction(self.act_open)
        m_cmd.addSeparator()
        act_text = QAction("发送文字…", self)
        act_text.triggered.connect(self.send_text)
        m_cmd.addAction(act_text)
        act_release = QAction("松开所有键", self)
        act_release.triggered.connect(self.release_all)
        m_cmd.addAction(act_release)
        m_cmd.addSeparator()
        m_combo = m_cmd.addMenu("发送组合键")
        for label, keys in _COMBOS:
            m_combo.addAction(label, lambda _=False, k=keys: self.send_combo(k))
        m_cmd.addSeparator()
        self.act_cmd_all = QAction("命令发给所有机器（群发）", self, checkable=True)
        self.act_cmd_all.setToolTip(
            "默认只发给选中的那一台；勾上后上面这些命令同时发给列表里所有机器")
        m_cmd.addAction(self.act_cmd_all)
        m_cmd.addSeparator()
        # ---- 同步控制（2026-12-04）：三台机器一个窗口同时操作 ----
        self.act_sync = QAction("同步控制：一个窗口操作，所有控制窗同步", self,
                                checkable=True)
        self.act_sync.setToolTip(
            "勾上后，在任意一个控制窗口里的键盘/鼠标/手柄操作会同时发给\n"
            "**其它已打开的控制窗**对应的被控机（输入叠加，不是回放）。\n"
            "用途：三台机器要做同一套操作（装同款软件、填同一张表）。\n"
            "⛔ 只发给「已经开着控制窗」的机器；关掉的窗口不参与。")
        self.act_sync.triggered.connect(self._on_sync_toggled)
        m_cmd.addAction(self.act_sync)
        self.act_local_win = QAction("Win 类快捷键留给主控端本机", self, checkable=True)
        self.act_local_win.setChecked(self._local_win)
        self.act_local_win.setToolTip(
            "默认关：控制窗口里 Win+R / Win+D / Alt+Tab 一律发给被控端")
        self.act_local_win.triggered.connect(self.toggle_local_win)
        m_cmd.addAction(self.act_local_win)

        # ---- 视图 ----
        m_view = mb.addMenu("视图(&V)")
        self._grid_actions: dict[str, QAction] = {}
        group = QActionGroup(self)
        for key, label in _GRIDS:
            a = QAction(label, self, checkable=True)
            group.addAction(a)
            a.triggered.connect(lambda _=False, k=int(key): self.set_grid_n(k))
            m_view.addAction(a)
            self._grid_actions[key] = a
        act_rot = QAction("自动轮换页面", self, checkable=True)
        act_rot.setChecked(self.auto_rotate)
        act_rot.triggered.connect(self.toggle_auto_rotate)
        m_view.addAction(act_rot)
        m_view.addAction("全部重连", self.reload_all)
        act_full = QAction("全屏窗口 (F11)", self)
        act_full.triggered.connect(self.toggle_fullscreen)
        m_view.addAction(act_full)
        m_cur = m_view.addMenu("控制窗口里的光标")
        g_cur = QActionGroup(self)
        self._cur_actions: dict[str, QAction] = {}
        for key, label in (("ghost", "画面里画跟随箭头（推荐）"),
                           ("arrow", "用本机系统箭头"),
                           ("hidden", "完全隐藏")):
            a = QAction(label, self, checkable=True)
            g_cur.addAction(a)
            a.triggered.connect(lambda _=False, k=key: self.set_cursor_mode(k))
            m_cur.addAction(a)
            self._cur_actions[key] = a
        self._update_cursor_checks()
        m_view.addSeparator()
        # ---- 本机（主控端）开机自启 ----
        # 被控端早就有了（agent/autostart.py，托盘里可勾）；主控端一直没有 ——
        # 而屏幕墙本来就常驻在一台"值班机"上，每次开机都要人去点一次才出画面，
        # 属于典型"应该有却没人发现缺"的功能。
        self.act_autostart = QAction("开机自动启动本程序（主控端）", self,
                                     checkable=True)
        self.act_autostart.setToolTip(
            "登录 Windows 后自动打开这个屏幕墙（写 HKCU\\...\\Run，"
            "不需要管理员权限）")
        self.act_autostart.triggered.connect(self.toggle_autostart)
        m_view.addAction(self.act_autostart)
        self._refresh_autostart()
        # ---- 2026-10-11 补：借鉴源有、我们一直缺的视图开关 ----
        m_view.addSeparator()
        m_fps = m_view.addMenu(_("墙画面帧率"))
        g_fps = QActionGroup(self)
        self._fps_actions: dict[int, QAction] = {}
        for label, n in _WALL_FPS_LEVELS:
            a = QAction(label, self, checkable=True)
            a.setChecked(n == self._wall_fps)
            a.triggered.connect(lambda _=False, v=n: self.set_wall_fps(v))
            g_fps.addAction(a)
            m_fps.addAction(a)
            self._fps_actions[n] = a
        self.act_keepalive = QAction(_("最小化时继续接收画面"), self, checkable=True)
        self.act_keepalive.setChecked(self._keepalive_min)
        self.act_keepalive.setToolTip(
            "默认关：最小化时暂停解码省 CPU（连接不断）。勾上则后台继续收流，"
            "适合让墙在后台「值班」、恢复窗口时画面立刻是新的")
        self.act_keepalive.triggered.connect(self.toggle_keepalive)
        m_view.addAction(self.act_keepalive)
        self.act_statusbar = QAction(_("显示状态栏"), self, checkable=True)
        self.act_statusbar.setChecked(bool(self._view.get("showStatusBar", True)))
        self.act_statusbar.triggered.connect(self.toggle_statusbar)
        m_view.addAction(self.act_statusbar)
        self.act_confirm_quit = QAction(_("退出时确认"), self, checkable=True)
        self.act_confirm_quit.setChecked(self._confirm_quit)
        self.act_confirm_quit.setToolTip(
            "墙常驻在值班机上，误点 X 会让整屏消失 —— 默认开二次确认")
        self.act_confirm_quit.triggered.connect(self.toggle_confirm_quit)
        m_view.addAction(self.act_confirm_quit)
        act_bg = QAction(_("背景图…"), self)
        act_bg.triggered.connect(self.on_bg_image)
        m_view.addAction(act_bg)
        act_bgclear = QAction(_("清除背景图"), self)
        act_bgclear.triggered.connect(self.clear_bg_image)
        m_view.addAction(act_bgclear)
        act_find = QAction(_("查找被控机 (Ctrl+F)"), self)
        act_find.triggered.connect(self.show_find)
        m_view.addAction(act_find)
        # ---- 多显示器：墙固定停在哪块屏（借鉴源的 --screen，会记忆）----
        self._screen_menu = m_view.addMenu("放到哪块屏")
        self._fill_screen_menu()

        # ---- 手柄（两套界面刻意分开命名，别再让人以为是同一个东西）----
        #   ①主控手柄 = 插在**主控机**上的物理手柄，广播给被控机；
        #   ②虚拟手柄 = 用鼠标点出来的手柄，只对**一台**被控机生效（控制窗里开）。
        m_pad = mb.addMenu("手柄(&G)")
        a_gp = QAction("主控手柄（物理手柄 → 被控机）…", self)
        a_gp.setToolTip("插在这台主控机上的 Xbox/国产手柄，状态广播给被控机的虚拟手柄")
        a_gp.triggered.connect(self.open_pad_panel)
        m_pad.addAction(a_gp)
        self.act_pad_all = QAction("手柄广播到全部被控机", self, checkable=True)
        self.act_pad_all.triggered.connect(self.toggle_pad_broadcast)
        m_pad.addAction(self.act_pad_all)
        m_pad.addSeparator()
        a_vp = QAction("虚拟手柄（鼠标操作，选中机）…", self)
        a_vp.setToolTip("不开控制窗也能直接点：用鼠标按下/拖摇杆，目标是选中的那台被控机")
        a_vp.triggered.connect(self.open_vpad_selected)
        m_pad.addAction(a_vp)
        m_pad.addSeparator()
        m_pad.addAction(_("停止并全部回中"), self.stop_pad_all)

        # ---- 帮助 / 语言（借鉴源有 About 与多语言，我们以前都没有）----
        m_help = mb.addMenu(_("帮助(&E)"))
        m_help.addAction(_("关于 ControlWall"), self.on_about)
        m_lang = m_help.addMenu(_("语言(&L)"))
        g_lang = QActionGroup(self)
        cur = str(self._view.get("lang", "") or "").strip().lower() or detect_lang()
        for code, label in (("zh", "简体中文"), ("en", "English")):
            a = QAction(label, self, checkable=True)
            a.setChecked(code == cur)
            a.triggered.connect(lambda _=False, c=code: self.set_language(c))
            g_lang.addAction(a)
            m_lang.addAction(a)

        self._update_grid_checks()

    # ------------------------------------------------------------ 被控机列表
    def reload_cams(self) -> None:
        self.hosts = load_hosts()
        # ⛔ 清历史脏数据：旧版被控端会把 VPN/TUN 的虚拟地址（如 172.18.0.1）
        # 当自己地址报过来并存进 hosts.json。换新 exe 只阻止「再产生新的」，
        # 旧条目还在、会永远卡「连接中」。这里启动时自动剔除并提示一次。
        dropped = [h for h in self.hosts
                   if is_virtual_only_addr(str(h.get("ip", "")).strip())]
        if dropped:
            drop = {str(h.get("ip", "")).strip() for h in dropped}
            self.hosts = [h for h in self.hosts
                          if str(h.get("ip", "")).strip() not in drop]
            try:
                save_hosts(self.hosts)          # 落盘，别让用户下次还看到
            except Exception:
                pass
            names = "、".join(sorted(drop))
            QTimer.singleShot(1200, lambda n=len(drop), s=names: (
                self.statusBar().showMessage(
                    f"已移除 {n} 条不可达的被控机（虚拟网卡地址 {s}，"
                    f"旧版被控端误报导致）", 12000)))
        self.cams = []
        for i, h in enumerate(self.hosts):
            ip = str(h.get("ip", "")).strip()
            port = int(h.get("port", 27610) or 27610)
            if not ip:
                continue
            self.cams.append({
                "mode": "desktop",
                "name": h.get("name", ip) or ip,
                "url": f"http://{ip}:{port}",
                "token": str(h.get("token", "") or ""),
                "id": str(i),
                "aspect": "fit",
                "group": str(h.get("group", "") or ""),
            })
        if self.selected_index >= len(self.cams):
            self.selected_index = -1     # 删过机器后旧下标会指到别的机器上
        self._refresh_group_menu()       # 分组可能随增删变了，菜单重建一次
        self.rebuild_tiles()

    def _save_hosts(self) -> None:
        save_hosts(self.hosts)

    @staticmethod
    def _base(cam: dict) -> str:
        """被控端 HTTP 根地址。

        ⛔ 早年写成 `"http://" + cam["url"]`，而 url 自带 http:// 前缀
        → http://http://1.2.3.4:27610，控制链路静默全废。统一在这里收敛。
        """
        u = str(cam.get("url", "")).strip().replace("desktop://", "")
        if u and "://" not in u:
            u = "http://" + u
        return u.rstrip("/")

    @staticmethod
    def _is_self_cam(cam: dict) -> bool:
        """这个被控机是不是本机自己。

        ⛔ 判据必须覆盖所有写法，因为 hosts.json 里的地址来源太多
           （手填、扫描、别的机器拷过来、老版本存的 hostname 形式）：
           127.0.0.1、::1、本机任一局域网 IP、本机 hostname、localhost。
        漏判一种 = 自我注入回环，所以宁可多判：
           localhost 与 127.x 在任何配置下都只可能是自己。
        """
        import socket as _sk
        u = CameraWallWindow._base(cam).strip()
        host = ""
        if "://" in u:
            host = u.split("://", 1)[1]
        host = host.split("/")[0].split("?")[0]
        if host.startswith("["):                    # [::1]:27610
            host = host[1:].split("]")[0]
        elif ":" in host:
            host = host.rsplit(":", 1)[0]             # 1.2.3.4:27610
        host = host.strip().lower()
        if not host:
            return False
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            return True
        try:
            if host in _sk.gethostbyname_ex(_sk.gethostname())[2]:
                return True
        except Exception:
            pass
        try:
            ip = _sk.inet_ntoa(_sk.inet_aton(host))    # 规范化 1.2.3.004 之类
        except Exception:
            ip = host
        return ip in {h.lower() for h in local_ips()}

    @staticmethod
    def _token(cam: dict) -> str:
        return str(cam.get("token", "") or "")

    # ------------------------------------------------------------ 网格
    def _per_page(self) -> int:
        return self.grid_rows * self.grid_cols

    def set_grid_n(self, rc: int) -> None:
        cols, rows = rc // 10, rc % 10
        if rows <= 0 or cols <= 0 or rows > 9 or cols > 9:
            return
        self.grid_cols, self.grid_rows = cols, rows
        self._view["gridN"] = rc
        save_view(self._view)
        self._update_grid_checks()
        self.rebuild_tiles()

    def _update_grid_checks(self) -> None:
        key = f"{self.grid_cols}{self.grid_rows}"
        for k, a in self._grid_actions.items():
            a.setChecked(k == key)

    def _apply_grid_stretch(self) -> None:
        for r in range(9):
            self.grid.setRowStretch(r, 0)
        for c in range(9):
            self.grid.setColumnStretch(c, 0)
        for r in range(self.grid_rows):
            self.grid.setRowStretch(r, 1)
        for c in range(self.grid_cols):
            self.grid.setColumnStretch(c, 1)

    def rebuild_tiles(self) -> None:
        self._apply_grid_stretch()
        while self.grid.count():
            item = self.grid.takeAt(0)
            w = item.widget()
            if w is not None:
                if isinstance(w, CameraTile):
                    w.stop()
                w.deleteLater()
        self.tiles.clear()
        self.tile_index_map.clear()

        vis = self._visible_cams()
        self._update_filter_cnt(len(vis), len(self.cams))
        if not vis:
            if self.cams:
                lbl = QLabel(
                    f"没有符合当前条件的被控机（共 {len(self.cams)} 台）。\n\n"
                    "清空上面的查找框，或把分组切回「全部」。")
                lbl.setAlignment(Qt.AlignCenter)
                lbl.setStyleSheet("color:#9fb2c8; font-size:16px")
                self.grid.addWidget(lbl, 0, 0, 1, 1)
                self.statusBar().showMessage(
                    f"过滤后 0 台 / 共 {len(self.cams)} 台 —— 清空查找框可恢复")
            else:
                lbl = QLabel("还没有被控机。\n\n"
                             "菜单「被控机 → 扫描局域网」可自动发现（被控端需先启动）\n"
                             "也可「添加被控机」手填 IP:端口（默认 27610）")
                lbl.setAlignment(Qt.AlignCenter)
                lbl.setStyleSheet("color:#9fb2c8; font-size:16px")
                self.grid.addWidget(lbl, 0, 0, 1, 1)
                self.statusBar().showMessage(
                    "0 台被控机（可「被控机 → 扫描局域网」自动发现）")
            self.rotate_timer.stop()
            return

        pages = max(1, (len(vis) + self._per_page() - 1) // self._per_page())
        if self.current_page >= pages:
            self.current_page = 0
        if self.auto_rotate and len(vis) > self._per_page():
            self.rotate_timer.start(self._rotate_sec * 1000)
        else:
            self.rotate_timer.stop()

        start = self.current_page * self._per_page()
        end = min(start + self._per_page(), len(vis))
        shown = 0
        for i in range(start, end):
            tile = CameraTile(self.page_grid)
            self.tiles.append(tile)
            r, c = shown // self.grid_cols, shown % self.grid_cols
            self.grid.addWidget(tile, r, c)
            cam = vis[i]
            # ⛔ 下标必须用「原始下标」而不是过滤后的位置：dropRequested、
            #    右键菜单、选中框全都按 hosts 下标找机器，过滤后位置会错位
            #    （表现为"右键删掉的是另一台"——这种错最伤）。
            gi = int(cam["id"]) if str(cam["id"]).isdigit() else i
            # 2026-12-03：IP 必须肉眼可见，不能只藏在 hover tooltip 里。
            # 同名机器（比如两台 PC-A）靠 IP 才能分辨，右键报错也才知道是哪台。
            _name = str(cam.get("name", "") or "").strip()
            _ip = str(cam.get("ip", "") or "").strip()
            tile.setName(f"{_name}  {_ip}" if _ip else _name)
            tile.setToolTip(str(cam.get("url", "")))
            tile.setAspect(cam.get("aspect", "fit"))
            # ⛔ 墙格子必须自己压低「帧率 + 分辨率」：
            #    以前不带参数，被控端就按全局最高帧率（有人开控制窗时是 60fps）
            #    把全尺寸帧灌给每个格子 —— 实测 8 路时主控端每路只剩 9fps，
            #    _on_data 吃掉主线程 14.5%，定时器抖动到 94ms，整个墙都卡。
            #    格子就巴掌大，8fps + 半分辨率完全够看，把 CPU 留给控制窗口。
            tile.start(f'{cam["url"]}/stream?fps={self._wall_fps}&scale={WALL_SCALE}',
                       cam.get("aspect", "fit"))
            tile.clicked.connect(self._on_tile_clicked)
            tile.openRequested.connect(self._on_tile_open)
            tile.dropRequested.connect(self._on_tile_dropped)
            tile.dragStarted.connect(self._on_tile_drag_started)
            tile.dragEnded.connect(self._on_tile_drag_ended)
            self.tile_index_map[tile] = gi
            tile.cam_index = gi
            tile.set_selected(gi == self.selected_index)
            shown += 1

        tag = ""
        if self._filter_text or self._group_filter:
            tag = f" • 过滤中（{len(vis)}/{len(self.cams)}）"
        self.statusBar().showMessage(
            f"被控机 {len(vis)}/{len(self.cams)} 台 • 页 {self.current_page + 1}/{pages} • "
            f"{'轮换中' if len(vis) > self._per_page() else '全部可见'} • "
            f"网格 {self.grid_cols}×{self.grid_rows} • "
            f"墙帧率 {self._wall_fps}fps{tag} • 双击开控制窗，命令看「命令」菜单")
        self._update_stats()

    def _update_filter_cnt(self, shown: int, total: int) -> None:
        try:
            self.lb_filter_cnt.setText(
                f"显示 {shown}/{total}" if shown != total else f"共 {total}")
        except Exception:
            pass

    def next_page(self) -> None:
        if not self.auto_rotate:
            return
        pages = max(1, (len(self.cams) + self._per_page() - 1) // self._per_page())
        if pages <= 1:
            return
        self.current_page = (self.current_page + 1) % pages
        self.rebuild_tiles()

    def reload_all(self) -> None:
        for t in self.tiles:
            t.stop()
        self.rebuild_tiles()

    # ------------------------------------------------- 远程唤醒（Wake-on-LAN）
    # ⛔ 为什么必须这个功能：被控端关机/睡眠后，主控端拿不到任何应答，扫描也
    #    扫不到它 —— 除了广播魔术包，没有第二条路能把它叫起来（这也是 RustDesk
    #    等远控的标配：地址簿里存 MAC，右键「唤醒」）。
    # ⛔ 为什么必须在后台线程发：sendto 广播通常很快，但网卡驱动/防火墙拦截时
    #    可能挂住；UI 线程里做网络调用是这个项目反复踩过的坑（实测阻塞 2~5s）。
    def _wake_cams(self, cams: list, auto: bool = False) -> int:
        """给一批机器发唤醒包。返回真正发了包的台数（0 = 一台都发不出）。"""
        targets = []
        for c in (cams or []):
            mac = str(c.get("mac") or "").strip()
            # 统一成 A4-BB-6D-11-22-33：存进 hosts.json 的写法可能带冒号、
            # 小写、甚至没分隔，原样往下传会让"唤醒了没反应"无从查起
            # （日志里看到的 MAC 和机器上的对不上）。
            mac = WOL.normalize_mac(mac)
            if not mac:
                continue
            # 顺手把规范化后的值写回，下次就不用再算一遍
            try:
                c["mac"] = mac
            except Exception:
                pass
            targets.append((str(c.get("name") or c.get("ip") or "?"), mac))
        if not targets:
            self._wakeDone.emit(
                "没有可唤醒的机器：这些机器没有 MAC 地址。"
                "被控端升级到最新版后会自动上报；也可以「编辑」里手填 MAC。", False)
            return 0

        def work() -> None:
            ok_names, bad = [], []
            for name, mac in targets:
                try:
                    r = WOL.wake(mac)
                except Exception as e:
                    r = {"ok": False, "error": str(e)}
                (ok_names if r.get("ok") else bad).append(name)
            # 只发一次汇总，别每台弹一次（N 台机器 = N 条刷屏提示）
            if ok_names:
                head = "已自动唤醒：" if auto else "已发送唤醒包："
                msg = head + "、".join(ok_names[:6]) + \
                    (f" 等 {len(ok_names)} 台" if len(ok_names) > 6 else "")
                msg += "。开机需要 20~60 秒，之后会自动重连。"
                if bad:
                    msg += f"（{len(bad)} 台发送失败：网卡可能禁用了广播）"
            else:
                msg = "唤醒包一个都没发出去：网卡不允许广播（VPN/虚拟网卡环境常见）"
            self._wakeDone.emit(msg, bool(ok_names))

        threading.Thread(target=work, daemon=True).start()
        return len(targets)

    def _on_wake_done(self, msg: str, ok: bool) -> None:
        try:
            self.statusBar().showMessage(msg, 10000 if ok else 8000)
        except Exception:
            pass
        if ok:
            # 唤醒后目标要几十秒才起来：立刻重连没用，但可以让墙重新开始
            # 尝试（退避重连本来就 5→10→15s，正好覆盖开机过程）。
            QTimer.singleShot(1500, self.reload_all)

    def wake_selected(self) -> None:
        """右键 / 菜单：唤醒选中的这台。"""
        cams = self._targets() or []
        if not cams:
            self.statusBar().showMessage("先选中一台机器再唤醒", 5000)
            return
        self._wake_cams(cams)

    def wake_offline_all(self) -> None:
        """菜单：唤醒所有当前离线的机器（有 MAC 的）。"""
        offline = []
        for i, c in enumerate(self.cams):
            t = self.tiles[i] if i < len(self.tiles) else None
            if t is not None and not t.is_connected():
                offline.append(c)
        if not offline:
            self.statusBar().showMessage("没有离线的机器", 5000)
            return
        self._wake_cams(offline)

    # ---- 统一退出所有被控端程序（升级/换 exe 前用）----
    def agent_exit_all(self) -> None:
        """统一让所有被控端的程序本体退出（POST /exit）。

        ⛔ 必须先弹确认框列出名单，取消就一个包都不发；
        ⛔ HTTP 在后台线程（UI 线程绝不同步等）；
        ⛔ 线程对象必须挂在 self 上，否则 start() 后被 GC 直接 abort。
        """
        from PySide6.QtWidgets import QMessageBox
        targets = []
        for cam in self.cams:
            base = self._base(cam)
            if not base:
                continue
            targets.append((cam.get("name") or cam.get("ip", "?"),
                            base, self._token(cam)))
        if not targets:
            self.statusBar().showMessage("没有可退出的被控机（先添加）", 5000)
            return
        names = "\n".join(f"  · {n}" for n, _, _ in targets)
        ok = QMessageBox.question(
            self, "退出所有被控端程序",
            f"将让以下 {len(targets)} 台的被控端程序全部退出：\n\n{names}\n\n"
            "只退出程序，不动对方的机器和文件。退出后这些机器会离线，\n"
            "恢复：重启机器（开机自启）或到机器上重新运行被控端程序。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No) == QMessageBox.Yes
        if not ok:
            self.statusBar().showMessage("已取消退出被控端", 4000)
            return
        self._exit_worker = _ExitAllWorker(targets, self)
        self._exit_worker.done.connect(self._on_exit_all_done)
        self._exit_worker.start()
        self.statusBar().showMessage("正在让各被控端程序退出…", 5000)

    def _on_exit_all_done(self, ok: int, fail: int, detail: str) -> None:
        msg = f"退出完成：成功 {ok} 台" + (f"，失败 {fail} 台" if fail else "")
        if detail:
            msg += "\n" + detail
        self.statusBar().showMessage(msg, 10000)

    # ---- 远程更新被控端程序（配合 agent /update 端点）----
    def agent_update_all(self) -> None:
        """把新被控端 exe 推给各机器，对端自替换重启。

        ⛔ 必须 confirm；⛔ 上传在 _UpdateWorker 后台线程（UI 线程绝不发
           大 HTTP）；匹配键 = 各机 /status 的 exe 字段 vs 所选文件名。
        """
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择新的被控端程序（可同时多选 Host / HostQuiet）",
            "", "被控端程序 (*.exe)")
        if not files:
            return
        import hashlib
        fmap = {}
        for p in files:
            try:
                with open(p, "rb") as f:
                    if f.read(2) != b"MZ":
                        self.statusBar().showMessage(
                            f"{os.path.basename(p)} 不是 Windows 程序", 8000)
                        return
                    f.seek(0, 2)
                    size = f.tell()
                if size <= 10 * 1024 * 1024:
                    self.statusBar().showMessage(
                        f"{os.path.basename(p)} 体积不像被控端完整程序"
                        "（须是打包 exe）", 8000)
                    return
                h = hashlib.sha256()
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                # 键 = 文件名：与被控端 /status 的 exe 字段同名才匹配
                fmap[os.path.basename(p).lower()] = (p, size, h.hexdigest())
            except Exception as e:
                self.statusBar().showMessage(f"读不了 {p}：{e}", 8000)
                return
        targets = [(cam.get("name") or cam.get("ip", "?"), self._base(cam),
                    self._token(cam)) for cam in self.cams if self._base(cam)]
        if not targets:
            self.statusBar().showMessage("没有可更新的被控机（先添加）", 5000)
            return
        pkg = "\n".join(f"  · {os.path.basename(p)}（约 {size // (1024 * 1024)} MB）"
                        for p, size, _ in fmap.values())
        names = "\n".join(f"  · {n}" for n, _, _ in targets)
        ok = QMessageBox.question(
            self, "更新被控端程序",
            f"新包：\n{pkg}\n\n"
            f"将推给以下 {len(targets)} 台（按各自运行中的程序名自动匹配，"
            f"匹配不上的跳过）：\n{names}\n\n"
            "更新中这些机器的画面会断开；被控端收包后自动退出、替换并重启"
            "（端口/口令/名字按原配置回来）。\n"
            "⛔ 被控端必须设置过控制口令，否则会拒绝远程更新。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No) == QMessageBox.Yes
        if not ok:
            self.statusBar().showMessage("已取消更新", 4000)
            return
        self._update_worker = _UpdateWorker(targets, fmap, self)
        self._update_worker.progress.connect(
            lambda m: self.statusBar().showMessage(m, 8000))
        self._update_worker.done.connect(self._on_update_done)
        self._update_worker.start()

    def _on_update_done(self, results: list) -> None:
        from PySide6.QtWidgets import QMessageBox
        good = sum(1 for _, g, _ in results if g)
        lines = "\n".join(
            f"  · {n}：{'✓ ' + d if g else '✗ ' + d}" for n, g, d in results)
        QMessageBox.information(
            self, "更新完成",
            f"成功 {good} / 共 {len(results)} 台：\n\n{lines}\n\n"
            "提示：被控端重启后画面会自动恢复；再开此菜单可复核新 build。")

    def _maybe_autowake(self, cam: dict) -> bool:
        """打开控制窗时目标离线 → 顺手发一次唤醒包（"自动唤醒"）。

        返回是否发了。用户双击一台关机的机器时，光说"未连接"没有下文，
        而**本来就知道它的 MAC**——这时替他发一包是唯一有意义的动作。
        """
        if not str(cam.get("mac") or "").strip():
            return False
        return self._wake_cams([cam], auto=True) > 0

    def _refresh_autostart(self) -> None:
        """把菜单勾选同步成注册表里的真实状态（不猜、不缓存）。"""
        try:
            on, _detail = AUTOSTART.is_enabled()
            self.act_autostart.blockSignals(True)
            self.act_autostart.setChecked(bool(on))
            self.act_autostart.blockSignals(False)
            # exe 被挪过位置就把注册表的老路径修回来，否则开机静默失败没处查
            AUTOSTART.ensure_current_path()
        except Exception:
            pass

    def toggle_autostart(self, on: bool) -> None:
        ok, msg = AUTOSTART.enable() if on else AUTOSTART.disable()
        if not ok:
            # 失败要把勾退回真实状态，否则界面在撒谎（"已开启"其实没开）
            self._refresh_autostart()
            try:
                self.statusBar().showMessage(f"开机自启设置失败：{msg}", 8000)
            except Exception:
                pass
            return
        self._refresh_autostart()
        try:
            self.statusBar().showMessage(
                f"主控端开机自启已{'开启' if on else '关闭'}（{msg}）", 6000)
        except Exception:
            pass

    def toggle_auto_wake(self, on: bool) -> None:
        """全局「离线自动唤醒」开关（默认关：把别人的机器定时开机是有副作用
        的动作，必须显式打开，不能自作主张）。"""
        """全局「离线自动唤醒」开关（默认关：把别人的机器定时开机是有副作用
        的动作，必须显式打开，不能自作主张）。"""
        self._autowake = bool(on)
        self._view["autoWake"] = self._autowake
        save_view(self._view)
        if self._autowake:
            self._autowake_timer.start(AUTO_WAKE_SEC * 1000)
        else:
            self._autowake_timer.stop()
        try:
            self.statusBar().showMessage(
                f"离线自动唤醒已{'开启' if on else '关闭'}"
                + (f"（每 {AUTO_WAKE_SEC // 60} 分钟检查一次离线的机器）" if on else ""),
                6000)
        except Exception:
            pass

    def _autowake_tick(self) -> None:
        """只对「离线 + 有 MAC」的机器发，且距上次唤醒要有间隔（防广播风暴）。"""
        if not getattr(self, "_autowake", False):
            return
        now = time.time()
        todo = []
        for i, c in enumerate(self.cams):
            mac = str(c.get("mac") or "").strip()
            if not mac:
                continue
            key = str(c.get("ip") or "") + ":" + mac
            if now - self._last_wake_at.get(key, 0.0) < AUTO_WAKE_SEC:
                continue
            t = self.tiles[i] if i < len(self.tiles) else None
            if t is not None and t.is_connected():
                continue
            self._last_wake_at[key] = now
            todo.append(c)
        if todo:
            self._wake_cams(todo, auto=True)

    def toggle_auto_rotate(self) -> None:
        self.auto_rotate = not self.auto_rotate
        self._view["autoRotate"] = self.auto_rotate
        save_view(self._view)
        if self.auto_rotate:
            self.rotate_timer.start(self._rotate_sec * 1000)
        else:
            self.rotate_timer.stop()

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    # ------------------------------------------------------------ 命令
    def _targets(self) -> list:
        """命令发给谁：默认选中的那台，勾了群发就是全部。"""
        if self.act_cmd_all.isChecked():
            return list(self.cams)
        if 0 <= self.selected_index < len(self.cams):
            return [self.cams[self.selected_index]]
        return []

    def _require_target(self) -> bool:
        if not self._targets():
            self.statusBar().showMessage(
                "先单击一个格子选中它（或勾上「命令发给所有机器」）", 5000)
            return False
        return True

    def send_combo(self, keys: list) -> None:
        if not self._require_target():
            return
        errs = []
        for cam in self._targets():
            err = send_once(self._base(cam), self._token(cam),
                            {"op": "hotkey", "keys": list(keys)})
            if err:
                errs.append(f"{cam.get('name','')}：{err}")
        self._report(f"已发送 {'+'.join(keys)}", errs)

    def send_text(self) -> None:
        if not self._require_target():
            return
        text, ok = QInputDialog.getText(self, "发送文字",
                                        "输入要打到被控端的文字（支持中文）：")
        if not ok or not text:
            return
        errs = []
        for cam in self._targets():
            err = send_once(self._base(cam), self._token(cam),
                            {"op": "text", "text": text})
            if err:
                errs.append(f"{cam.get('name','')}：{err}")
        self._report("已发送文字", errs)

    def release_all(self) -> None:
        if not self._require_target():
            return
        errs = []
        for cam in self._targets():
            err = send_once(self._base(cam), self._token(cam), {"op": "release_all"})
            if err:
                errs.append(f"{cam.get('name','')}：{err}")
        self._report("已松开被控端所有键", errs)

    def _report(self, ok_msg: str, errs: list) -> None:
        if errs:
            self.statusBar().showMessage("；".join(errs), 8000)
            self.statusBar().setStyleSheet(
                "QStatusBar{color:#e53935;font-weight:600;}")
            QTimer.singleShot(8000, lambda: self.statusBar().setStyleSheet(""))
        else:
            n = len(self._targets())
            self.statusBar().showMessage(f"{ok_msg}（{n} 台）", 4000)

    def open_selected(self) -> None:
        if not self._require_target():
            return
        for cam in self._targets()[:1]:
            self.open_remote(cam)

    def open_remote(self, cam: dict, force: bool = False) -> RemoteWindow:
        """打开一个独立控制窗口（同一台机器不会重复开）。

        force=True：用户明确双击/点菜单要打开，即使格子当前未连接也照开，
        并立刻 showNormal + raise + activate 置前（2026-12-03 要求）。
        """
        base = self._base(cam)
        # ⛔⛔⛔ 最后一道闸：绝不控制自己。
        #   前两道闸（自动/手动扫描跳自己）都可能被绕过：
        #     - hosts.json 是从别的机器拷来的，里面就有本机 IP
        #     - 手动「添加被控机」直接填 127.0.0.1 或自己的局域网 IP
        #   一旦漏过去，后果不是"多一个格子"：
        #     注入的按键会被自己的 hook 抓到（实测 3/3，tools/_selfloop_test.py）
        #     → 再发给自己的 agent → 再注入 → 跨机器互开时无限回环，
        #     两边的 agent 都被打满，键鼠和画面一起卡死。
        #   所以这里不信任任何上游判断，直接拒绝并说明原因。
        if self._is_self_cam(cam):
            try:
                self.statusBar().showMessage(
                    "拒绝：这是本机自己。控制自己会造成注入回环，"
                    "同机互控无意义且会把两边 agent 打满。", 8000)
            except Exception:
                pass
            return None
        # ⛔⛔ 未连接禁止开控制窗（2026-10-09 用户报「打开没连接的编辑框非常卡、
        #    退出更卡」）。墙格子上这台还是灰的/红的（connecting / error / stale），
        #    说明流根本没通 —— 这时开控制窗，里面 /stream /status /audio /剪贴板
        #    轮询会一堆线程去连一个死地址，打开卡、关闭更卡（closeEvent 逐个等
        #    线程，最坏 11s）。直接拦在门外：状态灯必须是绿(ok)才放行。
        idx = next((i for i, c in enumerate(self.cams)
                    if self._base(c) == base), -1)
        tile = self.tiles[idx] if 0 <= idx < len(self.tiles) else None
        if (tile is None or not tile.is_connected()) and not force:
            # ⛔ 光说"未连接"等于把球踢回给用户：我们知道它的 MAC，而机器很可能
            #    只是关机/睡了 —— 这时唯一有意义的动作就是替他发一包唤醒。
            woke = self._maybe_autowake(cam)
            try:
                self.statusBar().showMessage(
                    ("已自动发唤醒包 —— 等它开机（20~60 秒）后会自动连上。\n"
                     if woke else "")
                    + "这台被控端当前未连接（格子状态灯非绿色）："
                      "被控端没运行、机器关机，或被防火墙/代理挡住。", 9000)
            except Exception:
                pass
            return None
        if force and (tile is None or not tile.is_connected()):
            woke = self._maybe_autowake(cam)
            try:
                self.statusBar().showMessage(
                    ("已自动发唤醒包。\n" if woke else "")
                    + "已按你的要求强制打开控制窗；被控端未连接时画面会稍后出现或保持黑屏。",
                    8000)
            except Exception:
                pass
        for w in list(self._remote_windows):
            try:
                if w.base_url() == base:
                    # 2026-12-03：双击列表里的被控端必须立刻看到窗口。
                    # 最小化时 raise_() 不会还原窗口，必须 showNormal()；
                    # 只 raise_ 不 activateWindow 时窗口会藏在别的窗口后面。
                    w.showNormal()
                    w.raise_()
                    w.activateWindow()
                    return w
            except RuntimeError:      # 已被 C++ 侧销毁
                self._remote_windows.remove(w)
        win = RemoteWindow(cam, self._cursor_mode, self._local_win, self,
                           sync_provider=self._sync_targets,
                           sync_enabled=self._sync_enabled,
                           sync_toggle=self._set_sync_from_remote)
        win.setAttribute(Qt.WA_DeleteOnClose)
        win.closed.connect(self._on_remote_closed)
        self._remote_windows.append(win)
        win.show()
        win.showNormal()
        win.raise_()
        win.activateWindow()
        # 同步控制的可发现性（2026-12-04 用户："不知道怎么同时控制这 3 个窗"）：
        # 开到第 2 个控制窗时提示一次，别让人去翻菜单才发现。
        try:
            if (len(self._remote_windows) == 2
                    and not self.act_sync.isChecked()):
                self.statusBar().showMessage(
                    "要「一个操作同时控制多个窗口」？勾上 命令 → "
                    "同步控制（或控制窗工具栏「同步到其它控制窗」）", 12000)
        except Exception:
            pass
        return win

    def _on_remote_closed(self, cam) -> None:
        try:
            win = self.sender()
            if win in self._remote_windows:
                self._remote_windows.remove(win)
        except Exception:
            pass
        self.statusBar().showMessage(
            f"已断开 {str(cam.get('name',''))}（被控端键鼠已全部松开）", 4000)

    def _snapshot(self, cam: dict) -> None:
        try:
            webbrowser.open(f"{self._base(cam)}/snapshot")
        except Exception:
            pass

    # ------------------------------------------------------------ 局域网发现
    def on_scan(self) -> None:
        dlg = ScanDialog(self.hosts, self)
        if dlg.exec():
            # ⛔⛔ 手动扫描同样必须跳自己。自动扫描走 skip_self=True，
            #    这里原来漏了 —— 于是「手动扫一次」就把主控机自己
            #    加进屏幕墙，点进去 = 往自己机器注入键鼠。
            #    实测注入事件会被自己的 hook 抓到（tools/_selfloop_test.py），
            #    所以这条路径不只是"看着别扭"，是真能把两台机器打成死循环。
            # ⛔ honor_ignored=False：用户明确勾选 = 撤销「删掉就别再加回来」
            #    （2026-12-05 现场：删掉 8803 → 重装 → 扫到 → 勾了添加不上）。
            # ⛔ update_name=True：重装后机器名变了，手动勾选才有权改旧名，
            #    自动扫描绝不做（会冲掉用户的别名）。
            rep: dict = {}
            self._merge_hosts(dlg.selected_hosts(), skip_self=True,
                              honor_ignored=False, update_name=True,
                              report=rep)
            self._report_merge(rep)      # 含"为什么一台都没加"的说明

    def toggle_auto_scan(self, on: bool) -> None:
        self._view["autoScan"] = bool(on)
        save_view(self._view)
        self.act_autoscan.setChecked(bool(on))
        if on:
            self._auto_scan()
            self._scan_timer.start()      # ⛔ 以前漏了：关掉再开，周期扫描回不来
        else:
            self._scan_timer.stop()

    def _auto_scan(self, quiet: bool = False) -> None:
        if not self._view.get("autoScan", True):
            return
        if self._scan_thread is not None and self._scan_thread.isRunning():
            return
        if not quiet:      # ⛔ 周期扫描别刷状态栏："正在扫描" 15 秒来一次就是噪声
            self.statusBar().showMessage("正在扫描局域网…", 3000)
        ports = sorted({int(h.get("port", 27610) or 27610) for h in self.hosts} | {27610})
        self._scan_thread = ScanThread(ports, "", self)
        self._scan_thread.done.connect(self._scanDone.emit)
        self._scan_thread.start()

    def _on_auto_scan(self, rows) -> None:
        try:
            added = self._merge_hosts(rows or [], skip_self=True)
        except Exception:
            return
        if added:
            self.statusBar().showMessage(
                f"局域网发现 {added} 台新被控机，已加入屏幕墙", 6000)
        # ⛔ 周期扫描没扫到新机器时**保持安静**：SCAN_PERIOD_SEC=15s 一轮，
        #    每轮都报"没有新机器"就是状态栏刷屏，用户反而看不见真正重要的提示。

    def _merge_hosts(self, rows: list, skip_self: bool = False,
                     honor_ignored: bool = True,
                     update_name: bool = False,
                     report: Optional[dict] = None) -> int:
        """把扫描结果合进被控机列表，返回**新增**台数。

        honor_ignored=True：尊重「手动删掉就别再自动加回来」的忽略名单（周期扫描用）。
        honor_ignored=False：用户刚在扫描对话框里**明确勾选**了它 —— 那就是撤销
            忽略，必须加回来。⛔ 2026-12-05 现场：用户删掉 8803、重装被控端、
            扫描又扫到、勾了却「添加不上」，因为被 ignoring 静默挡掉。
        update_name=True：同 IP 同端口已在列表里时，用扫到的新名字更新旧名。
            重装/刷机后机器名会变（HOST-EXAMPLE2 → HOST-EXAMPLE9），不更新就
            永远显示旧名，用户以为「扫到了却加不上」。⛔ 自动扫描绝不传 True：
            那会把用户自己起的别名（「客厅电脑」）冲掉。
        report：可选，回填 {"added","dup","ignored","self","renamed","filled"}。
            以前 added=0 就彻底静默，用户只能看到「点了没反应」。
        """
        report = report if report is not None else {}
        report.update({"added": 0, "dup": 0, "ignored": 0, "self": 0,
                       "renamed": 0, "filled": 0})
        if not rows:
            return 0
        have = {(str(h.get("ip", "")).strip(), int(h.get("port", 27610) or 27610))
                for h in self.hosts}
        ignored = set(self._view.get("ignored", []) or [])
        ignored0 = set(ignored)
        # ⛔ 两条独立的自我识别，缺一不可：
        #    1) scan.py 已经算好的 r["self"]（UDP/TCP 两条腿都标了）
        #    2) 现算的 local_ips()（覆盖「手动加进来」的 ip，不经过扫描）
        #    只靠 1) 的话，手动填自己的 IP 绕得过去；只靠 2) 的话，
        #    网卡识别失败（ipconfig 解析不出）就漏了。
        me = set(local_ips()) if skip_self else set()
        added = 0
        filled = 0            # 给已在列表里的旧条目补齐 MAC 的数量
        renamed = 0           # 给已在列表里的旧条目更新名字的数量
        by_key = {(str(h.get("ip", "")).strip(),
                   int(h.get("port", 27610) or 27610)): h for h in self.hosts}
        idx_by_key = {(str(h.get("ip", "")).strip(),
                       int(h.get("port", 27610) or 27610)): i
                      for i, h in enumerate(self.hosts)}
        for r in rows:
            ip = str(r.get("ip", "")).strip()
            if not ip:
                continue
            port = int(r.get("port") or 27610)
            key = (ip, port)
            if r.get("self") and skip_self:
                report["self"] += 1
                continue               # 扫描腿已确认这是本机
            # ⛔ 自己绝不能被「撤销忽略」放进来：那等于往自己机器注入键鼠，
            #    会被自己的 hook 抓到，两台机器打成死循环。走单独一条判断。
            if ip in me:
                report["self"] += 1
                continue
            if f"{ip}:{port}" in ignored:
                if honor_ignored:
                    report["ignored"] += 1
                    continue
                ignored.discard(f"{ip}:{port}")   # 明确勾选 = 撤销忽略
            if key in have:
                # ⛔ 已经认识这台，但 MAC 可能是空的（hosts.json 是旧版存的 /
                #    手动添加的）→ 顺手补齐，否则它永远显示"无法唤醒"。
                #    换 exe 只能阻止**新的**漏字段，老数据必须主动回填。
                old = by_key.get(key)
                if old is not None and not str(old.get("mac") or "").strip() \
                        and str(r.get("mac") or "").strip():
                    old["mac"] = str(r.get("mac")).strip()
                    filled += 1
                # 名字更新（只在用户手动勾选时；自动扫描保护用户起的别名）
                if update_name and old is not None:
                    want = str(r.get("name") or "").strip()
                    cur = str(old.get("name") or "").strip()
                    if want and want != cur and want != ip:
                        taken = self._existing_names(
                            exclude_idx=idx_by_key.get(key, -1))
                        if self._name_key(want) not in taken:
                            old["name"] = want
                            renamed += 1
                report["dup"] += 1
                continue               # 别把自己当被控机：接管自己 = 注入自我循环
            # ⛔⛔ 2026-10-07 自动扫描也必须去重：扫回来的 name 是机器名，
            #    同名机器（克隆镜像 /批量部署）非常常见。放任重名会让
            #    屏幕墙彻底分不清哪台是哪台 —— 用户明确要求「不能有同名」。
            #    这里就地加后缀（2、3…），保证新增这一台就有唯一名字。
            base = str(r.get("name") or ip).strip() or ip
            name = base
            n = 2
            while self._name_key(name) in self._existing_names():
                name = f"{base} {n}"
                n += 1
                if n > 99:                # 极端兜底，别死循环
                    name = f"{base} {ip}"
                    break
            self.hosts.append({"name": name, "ip": ip,
                               "port": port, "token": r.get("token", "") or "",
                               # 远程唤醒（WOL）用：本机要能在关机时被叫醒，
                               # 主控端就得先记住它的 MAC（关机后 IP 无人应答，
                               # 只能靠广播魔术包，包里必须带 MAC）。
                               "mac": str(r.get("mac") or "").strip()})
            have.add((ip, port))
            added += 1
        report.update({"added": added, "filled": filled, "renamed": renamed})
        if ignored != ignored0:      # 撤销过忽略要落盘，否则下轮又当它是被删的
            self._view["ignored"] = sorted(ignored)
            save_view(self._view)
        if added or filled or renamed:
            self._save_hosts()
            self.reload_cams()
        return added

    def _report_merge(self, rep: dict) -> None:
        """「添加选中」必须说出结果 —— 以前 added=0 就彻底静默。

        ⛔ 静默是这次现场的第二个坑：用户点了没反应，既不知道是"已在列表"
           还是"被忽略名单挡了"还是"被当成主控机自己"，只能反复重试。
        """
        added = int(rep.get("added", 0) or 0)
        renamed = int(rep.get("renamed", 0) or 0)
        filled = int(rep.get("filled", 0) or 0)
        dup = int(rep.get("dup", 0) or 0)
        ign = int(rep.get("ignored", 0) or 0)
        me = int(rep.get("self", 0) or 0)
        if added or renamed or filled:
            bits = []
            if added:
                bits.append(f"新增 {added} 台")
            if renamed:
                bits.append(f"更新名字 {renamed} 台")
            if filled:
                bits.append(f"补全 MAC {filled} 台")
            msg = "已添加：" + "、".join(bits)
            # ⛔ 只说"补全 MAC"仍然会让用户以为"机器没加上"：必须点明
            #    "另外这几台本来就在墙上"，否则他还是在反复重试同一个动作。
            # ⛔ 要减掉 renamed：被改名的那台本身就计入 dup，不去掉会变成
            #    "更新名字 1 台（另有 1 台本来就在墙上）"——明明是同一台，
            #    用户读起来自相矛盾。
            rest = max(0, dup - renamed)
            if rest:
                msg += f"（另有 {rest} 台本来就在墙上，未重复添加）"
            self.statusBar().showMessage(msg, 9000)
            return
        if not (dup or ign or me):
            self.statusBar().showMessage("没有选中任何机器（勾第一列再点添加）", 6000)
            return
        why = []
        if dup:
            why.append(f"{dup} 台已经在墙上（IP 和端口都一样）")
        if me:
            why.append(f"{me} 台是主控机自己（接管自己会让键鼠回环，已跳过）")
        if ign:
            why.append(f"{ign} 台在忽略名单里（手动扫描本应恢复，若是自动扫描请手动勾一次）")
        self.statusBar().showMessage("没有新增：" + "；".join(why), 12000)

    def _forget(self, host: dict) -> None:
        """手动删掉的机器记进 ignored，免得下次自动扫描又加回来。"""
        ip = str(host.get("ip", "")).strip()
        port = int(host.get("port", 27610) or 27610)
        if not ip:
            return
        ign = self._view.get("ignored") or []
        key = f"{ip}:{port}"
        if key not in ign:
            ign.append(key)
            self._view["ignored"] = ign
            save_view(self._view)

    # ------------------------------------------------------------ 改名
    # ⛔⛔ 2026-07 用户要求：右键每个窗口能改名，且**不能有同名**。
    #    同名会让屏幕墙彻底没法用 —— 状态栏报错、群发报错时只显示名字，
    #    两台同名就分不清是哪台了。所以校验放在**所有**写名字的入口上
    #    （右键改名 / 编辑对话框 / 局域网自动发现），不只改一处。
    @staticmethod
    def _name_key(name: str) -> str:
        """同名判定的规范化键：忽略大小写、首尾空白、全/半角空格。

        刻意**不**去掉内部空格：「2 号机」和「2号机」在界面上是两个不同的
        名字，用户能分辨，不该被判成同名。
        """
        s = str(name or "").strip().lower()
        return s.replace("　", " ")            # 全角空格 -> 半角

    def _existing_names(self, exclude_idx: int = -1) -> set:
        """除 exclude_idx 之外，已被占用的名字键集合。"""
        out = set()
        for i, h in enumerate(self.hosts):
            if i == exclude_idx:
                continue
            nm = str(h.get("name", "") or "").strip()
            if nm:
                out.add(self._name_key(nm))
        return out

    def _validate_name(self, raw: str, exclude_idx: int = -1) -> tuple:
        """校验新名字。返回 (是否可用, 规范化后的名字, 错误原因)。"""
        name = str(raw or "").strip()
        if not name:
            return False, "", "名字不能为空"
        if len(name) > 40:
            return False, "", "名字太长了（最多 40 个字）"
        used = self._existing_names(exclude_idx)
        if self._name_key(name) in used:
            return False, "", f"已经有叫「{name}」的机器了，不能重名"
        return True, name, ""

    def on_rename_at(self, idx: int) -> None:
        """右键 → 重命名。校验非空 + 不重名，通过后写回 hosts.json。"""
        if not (0 <= idx < len(self.cams)):
            return
        cam = self.cams[idx]
        hidx = int(cam["id"]) if str(cam["id"]).isdigit() else -1
        if not (0 <= hidx < len(self.hosts)):
            QMessageBox.warning(self, "重命名", "找不到对应的被控机记录。")
            return
        old = str(self.hosts[hidx].get("name", "") or "")
        self._rename_err = ""
        # ⛔ 循环必须有次数上限：用户可以一直点「确定」却始终不改名，
        #    没有上限就是死循环（而且每次都弹一次框）。3 次不成就走人。
        #    ⛔ name 必须在循环外初始化：全部 3 次都被拒时下面要用它，
        #    原来在循环内赋值，走到那里就是 UnboundLocalError。
        name = old
        for _try in range(3):
            new, ok = QInputDialog.getText(
                self, "重命名", f"给这台机器起个名字：\n（{self._base(cam)}）",
                QLineEdit.Normal, old)
            if not ok:
                return
            good, cand, err = self._validate_name(new, exclude_idx=hidx)
            if good:
                name = cand
                break
            # ⛔ 同名/空名要在**这里**挡住：一旦写进 hosts.json，
            #    后面 statusBar 报错、群发报错都只显示名字，两台同名就废了。
            #    ⛔ 记下原因再弹框：自动化测试里模态框没人点，会永久阻塞。
            self._rename_err = err
            QMessageBox.warning(self, "重命名", err)
            old = str(new or "").strip() or old   # 把他刚填的留给他继续改
        else:
            self.statusBar().showMessage("已取消改名（名字未修改）", 4000)
            return
        if name == str(self.hosts[hidx].get("name", "") or ""):
            return
        self.hosts[hidx]["name"] = name
        self._save_hosts()
        self.reload_cams()
        #已打开的控制窗口标题也一起改，否则墙上是新名、控制窗还是旧名
        base = self._base(cam)
        for w in list(self._remote_windows):
            try:
                if w.base_url() == base:
                    w.set_cam_name(name)
            except Exception:
                pass
        self.statusBar().showMessage(f"已重命名为「{name}」", 4000)

    # ------------------------------------------------------------ 增删改
    def on_add(self) -> None:
        dlg = AddHostDialog(None, self, taken_names=self._existing_names())
        if dlg.exec() and dlg.host_result():
            self.hosts.append(dlg.host_result())
            self._save_hosts()
            self.reload_cams()

    def on_rename_selected(self) -> None:
        if self.selected_index < 0 or self.selected_index >= len(self.cams):
            QMessageBox.information(self, "重命名", "先单击一个格子选中它。")
            return
        self.on_rename_at(self.selected_index)

    def on_edit_selected(self) -> None:
        if self.selected_index < 0 or self.selected_index >= len(self.cams):
            QMessageBox.information(self, "编辑", "先单击一个格子选中它。")
            return
        cam = self.cams[self.selected_index]
        idx = int(cam["id"]) if str(cam["id"]).isdigit() else -1
        if idx < 0 or idx >= len(self.hosts):
            QMessageBox.warning(self, "编辑", "找不到对应的被控机记录。")
            return
        dlg = AddHostDialog(self.hosts[idx], self,
                            taken_names=self._existing_names(idx),
                            self_name=str(self.hosts[idx].get("name", "") or ""))
        if dlg.exec() and dlg.host_result():
            new = dlg.host_result()
            # 名字没改但IP 改了，也要过一遍重名（例如把 B 改成A 的名字）
            if self._name_key(new.get("name", "")) in self._existing_names(idx):
                QMessageBox.warning(
                    self, "名字重复",
                    f"已经有叫「{new.get('name','')}」的机器了，请换个名字。")
                return
            self.hosts[idx] = new
            self._save_hosts()
            self.reload_cams()

    def on_remove_selected(self) -> None:
        if self.selected_index < 0 or self.selected_index >= len(self.cams):
            return
        cam = self.cams[self.selected_index]
        if QMessageBox.question(self, "删除",
                                f"确定删除「{cam.get('name', '')}」？") == QMessageBox.Yes:
            idx = int(cam["id"]) if str(cam["id"]).isdigit() else -1
            if 0 <= idx < len(self.hosts):
                self._forget(self.hosts[idx])
                self.hosts.pop(idx)
                self._save_hosts()
                self.reload_cams()

    def on_clear_all(self) -> None:
        if not self.hosts:
            return
        if QMessageBox.question(self, "清空", "确定删除全部被控机？") == QMessageBox.Yes:
            self.hosts = []
            self._view["ignored"] = []
            save_view(self._view)
            self._save_hosts()
            self.reload_cams()

    def on_reorder(self) -> None:
        dlg = ReorderDialog([c.get("name", "") for c in self.hosts], self)
        if dlg.exec():
            order = dlg.order()
            self.hosts = [self.hosts[i] for i in order if 0 <= i < len(self.hosts)]
            self._save_hosts()
            self.reload_cams()

    # ------------------------------------------------------------ 手柄
    def _all_bases(self) -> list:
        return [self._base(c) for c in self.cams if self._base(c)]

    def _pad_tokens(self) -> str:
        for c in self.cams:
            t = self._token(c)
            if t:
                return t
        return ""

    def open_pad_panel(self) -> None:
        from .gamepad import GamepadPanel
        if self._pad_panel is not None:
            try:
                self._pad_panel.raise_()
                self._pad_panel.show()
                return
            except RuntimeError:
                self._pad_panel = None
        def _focus_base() -> Optional[str]:
            # 焦点机 = 当前选中格子那台被控机（无选中返回 None → 面板提示先选）
            if 0 <= self.selected_index < len(self.cams):
                return self._base(self.cams[self.selected_index])
            return None
        panel = GamepadPanel(lambda: self.cams, _focus_base, self._pad_tokens(), self)
        panel.setAttribute(Qt.WA_DeleteOnClose)
        panel.destroyed.connect(lambda _=None: setattr(self, "_pad_panel", None))
        self._pad_panel = panel
        panel.show()
        panel.raise_()

    def open_vpad_selected(self) -> None:
        """从墙直接给「选中的那台」开虚拟手柄窗口（不必先开控制窗）。"""
        if not (0 <= self.selected_index < len(self.cams)):
            self.statusBar().showMessage(
                "先点一下要操作的那台机器（选中一个格子）再开虚拟手柄", 5000)
            return
        cam = self.cams[self.selected_index]
        base = self._base(cam)
        for w in list(self._pad_windows):
            try:
                if w.property("cw_base") == base:
                    w.showNormal()
                    w.raise_()
                    w.activateWindow()
                    return
            except RuntimeError:
                self._pad_windows.remove(w)
        from .padwidget import PadWindow
        win = PadWindow(base, str(cam.get("name", "")), self, self._token(cam))
        win.setProperty("cw_base", base)
        win.setAttribute(Qt.WA_DeleteOnClose)
        win.destroyed.connect(
            lambda _=None, w=win: (self._pad_windows.remove(w)
                                   if w in self._pad_windows else None))
        self._pad_windows.append(win)
        win.show()

    def _on_sync_toggled(self, on: bool) -> None:
        n = max(0, len(self._remote_windows))
        if on:
            self.statusBar().showMessage(
                f"同步控制已开：在这些控制窗（{n} 个）之间的键鼠/手柄操作会互相叠加。"
                "关掉：命令 → 取消勾选「同步控制」", 9000)
        else:
            self.statusBar().showMessage("同步控制已关（各窗口独立操作）", 5000)

    def toggle_pad_broadcast(self) -> None:
        if self.act_pad_all.isChecked():
            bases = self._all_bases()
            if not bases:
                self.act_pad_all.setChecked(False)
                self.statusBar().showMessage("还没有被控机，先「被控机 → 添加被控机」", 5000)
                return
            from .gamepad import PadBroadcaster, GamepadPoller
            self._pad_bcast = PadBroadcaster(self._pad_tokens(), self)
            # 发送失败（403 口令不对/连不上）以前全静默，只能在状态栏喊出来
            self._pad_bcast.error.connect(
                lambda m: self.statusBar().showMessage("手柄发送失败：" + m, 8000))
            self._pad_poller = GamepadPoller(0, 120, self)
            if not self._pad_poller.xinput().available:
                self.statusBar().showMessage("读不到 XInput（手柄没插好？）", 5000)
                self.act_pad_all.setChecked(False)
                self._pad_poller = None
                self._pad_bcast = None
                return
            self._pad_poller.stateChanged.connect(self._on_pad_state)
            self._pad_poller.lostConnection.connect(self._on_pad_lost)
            self._pad_poller.start()
            self.statusBar().showMessage(
                f"手柄已广播到 {len(bases)} 台被控机（关掉：手柄 → 取消勾选）", 8000)
        else:
            self._stop_pad_broadcast()

    def _stop_pad_broadcast(self) -> None:
        p = getattr(self, "_pad_poller", None)
        if p is not None:
            try:
                p.stop()
            except Exception:
                pass
            self._pad_poller = None
        b = getattr(self, "_pad_bcast", None)
        if b is not None:
            try:
                b.reset(self._all_bases())
                b.close()
            except Exception:
                pass
            self._pad_bcast = None
        self.act_pad_all.setChecked(False)

    def stop_pad_all(self) -> None:
        if self._pad_panel is not None:
            try:
                self._pad_panel.stop()
            except Exception:
                pass
        bases = self._all_bases()
        b = getattr(self, "_pad_bcast", None)
        if b is None:
            from .gamepad import PadBroadcaster
            b = PadBroadcaster(self._pad_tokens(), self)
        b.reset(bases)
        b.close()
        self._pad_bcast = None
        self._stop_pad_broadcast()
        self.statusBar().showMessage(f"已给 {len(bases)} 台被控机发手柄回中", 5000)

    def _on_pad_state(self, st: dict) -> None:
        if self._pad_bcast is not None:
            self._pad_bcast.dispatch(self._all_bases(), st)

    def _on_pad_lost(self) -> None:
        if self._pad_bcast is not None:
            self._pad_bcast.reset(self._all_bases())
        self.act_pad_all.setChecked(False)
        self.statusBar().showMessage("手柄已断开 —— 已给所有被控机发回中", 6000)

    # ------------------------------------------------------------ 配置/事件
    def _read_cursor_mode(self, view: dict) -> str:
        m = str(view.get("cursorMode", "") or "").lower()
        if m in ("ghost", "arrow", "hidden"):
            return m
        return "ghost" if view.get("hideLocalCursor", True) else "arrow"

    def _update_cursor_checks(self) -> None:
        for k, a in getattr(self, "_cur_actions", {}).items():
            a.setChecked(k == self._cursor_mode)

    def set_cursor_mode(self, mode: str) -> None:
        self._cursor_mode = mode
        self._view["cursorMode"] = mode
        self._view["hideLocalCursor"] = (mode != "arrow")
        save_view(self._view)
        self._update_cursor_checks()
        for w in self._remote_windows:      # 已开的控制窗口立即生效
            try:
                w._cursor_mode = mode
                w.view.set_cursor_mode(mode)
                w.act_cursor.setChecked(mode == "ghost")
            except Exception:
                pass

    def toggle_local_win(self, on: bool) -> None:
        self._local_win = bool(on)
        self._view["localWinKeys"] = bool(on)
        save_view(self._view)
        for w in self._remote_windows:
            try:
                w._local_win = bool(on)
            except Exception:
                pass
        self.statusBar().showMessage(
            "Win 类快捷键：" + ("留在主控端本机" if on else "发给被控端"), 4000)

    def _on_tile_clicked(self) -> None:
        tile = self.sender()
        if not isinstance(tile, CameraTile):
            return
        idx = self.tile_index_map.get(tile, -1)
        self.selected_index = idx
        for t, i in self.tile_index_map.items():
            t.set_selected(i == idx)

    def _on_tile_open(self) -> None:
        tile = self.sender()
        if not isinstance(tile, CameraTile):
            return
        idx = self.tile_index_map.get(tile, -1)
        if 0 <= idx < len(self.cams):
            self.selected_index = idx
            for t, i in self.tile_index_map.items():
                t.set_selected(i == idx)
            self.open_remote(self.cams[idx], force=True)

    # ------------------------------------------------------------ 拖拽排序
    def _on_tile_drag_started(self) -> None:
        # 拖拽进行中：停掉自动轮换，免得网格在拖到一半时被重建，把正在拖的格子弄丢。
        self._drag_active = True
        self.rotate_timer.stop()

    def _on_tile_drag_ended(self) -> None:
        self._drag_active = False
        self._maybe_start_rotate()

    def _maybe_start_rotate(self) -> None:
        if self.auto_rotate and len(self.cams) > self._per_page():
            self.rotate_timer.start(self._rotate_sec * 1000)
        else:
            self.rotate_timer.stop()

    def _on_tile_dropped(self, src: int, tgt: int) -> None:
        """把第 src 台插到第 tgt 台的位置，重排 hosts.json 并刷新。"""
        if not (0 <= src < len(self.hosts)) or not (0 <= tgt < len(self.hosts)):
            return
        if src == tgt:
            return
        # 记住当前选中的是哪台（按 url 认，重排后下标会变）
        sel_url = None
        if 0 <= self.selected_index < len(self.cams):
            sel_url = self.cams[self.selected_index].get("url")
        self.hosts = reorder_hosts(self.hosts, src, tgt)
        self._save_hosts()
        # 重排后重新定位选中下标
        self.selected_index = find_index_by_url(self.hosts, sel_url)
        self.reload_cams()
        # 刷新后重新点亮选中框（reload_cams 已经按 selected_index 点了，这里兜底）
        for t, i in self.tile_index_map.items():
            t.set_selected(i == self.selected_index)
        name = str(self.hosts[tgt].get("name", "") or "")
        self.statusBar().showMessage(f"已把「{name}」移到第 {tgt + 1} 位", 4000)

    def mousePressEvent(self, ev) -> None:
        # 点空白处取消选中。
        # ⛔ 不能无条件清：tile 刚 emit clicked 设好下标，事件还会冒泡到这里。
        w = self.childAt(ev.position().toPoint())
        on_tile = False
        while w is not None:
            if isinstance(w, CameraTile):
                on_tile = True
                break
            w = w.parentWidget()
        if not on_tile:
            self.selected_index = -1
            for t in self.tile_index_map:
                t.set_selected(False)
        super().mousePressEvent(ev)

    def contextMenuEvent(self, ev) -> None:
        hit = self.childAt(ev.pos())
        ctx_idx = -1
        w = hit
        while w is not None:
            if isinstance(w, CameraTile):
                ctx_idx = self.tile_index_map.get(w, -1)
                break
            w = w.parentWidget()

        menu = QMenu(self)
        menu.addAction("扫描局域网…", self.on_scan)
        menu.addAction("添加被控机…", self.on_add)
        menu.addAction("主控手柄…", self.open_pad_panel)
        if ctx_idx >= 0:
            cam = self.cams[ctx_idx]
            menu.addSeparator()
            menu.addAction("打开控制窗口（完全控制）",
                           lambda _=False, c=cam: self.open_remote(c, force=True))
            menu.addAction("发送文字到这台…", lambda _=False, i=ctx_idx: self._send_text_at(i))
            m_combo = menu.addMenu("发送组合键")
            for label, keys in _COMBOS:
                m_combo.addAction(label, lambda _=False, i=ctx_idx,
                                  k=keys: self._send_combo_at(i, k))
            menu.addAction("松开它的所有键",
                           lambda _=False, c=cam: send_once(
                               self._base(c), self._token(c), {"op": "release_all"}))
            menu.addSeparator()
            menu.addAction(f"重命名这台…（{cam.get('name','')}）",
                           lambda _=False, i=ctx_idx: self.on_rename_at(i))
            menu.addAction("编辑这一台…", lambda _=False, i=ctx_idx: self._edit_at(i))
            menu.addAction(f"移入分组…（{cam.get('group') or '未分组'}）",
                           lambda _=False, i=ctx_idx: self._move_at_to_group(i))
            # 唤醒：没有 MAC 也要列出来（置灰 + 说明为什么不能用），
            # 否则用户只会以为"这功能不存在"。
            has_mac = bool(str(cam.get("mac") or "").strip())
            act_w = menu.addAction(
                "唤醒这台（远程开机）" if has_mac else
                "唤醒这台（缺 MAC，请「编辑」里补填）",
                lambda _=False, c=cam: self._wake_cams([c]))
            act_w.setEnabled(has_mac)
            menu.addAction("截图", lambda _=False, c=cam: self._snapshot(c))
            menu.addAction("删除这一台", lambda _=False, i=ctx_idx: self._remove_at(i))
        menu.addSeparator()
        for key, label in _GRIDS:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == f"{self.grid_cols}{self.grid_rows}")
            act.triggered.connect(lambda _=False, k=int(key): self.set_grid_n(k))
        menu.addSeparator()
        menu.addAction("调整顺序…", self.on_reorder)
        menu.addAction("全部重连", self.reload_all)
        menu.exec(ev.globalPos())

    def _move_at_to_group(self, idx: int) -> None:
        self.selected_index = idx
        self.on_move_to_group()

    def _send_text_at(self, idx: int) -> None:
        self.selected_index = idx
        self.send_text()

    def _send_combo_at(self, idx: int, keys: list) -> None:
        if 0 <= idx < len(self.cams):
            cam = self.cams[idx]
            err = send_once(self._base(cam), self._token(cam),
                            {"op": "hotkey", "keys": list(keys)})
            self.statusBar().showMessage(
                err or f"已发送 {'+'.join(keys)} 到 {cam.get('name','')}", 5000)

    def _edit_at(self, idx: int) -> None:
        self.selected_index = idx
        self.on_edit_selected()

    def _remove_at(self, idx: int) -> None:
        self.selected_index = idx
        self.on_remove_selected()

    def keyPressEvent(self, ev) -> None:
        # 墙里只留全屏、换页、改名、查找；键鼠接管不在这里（独立控制窗口的事）
        if ev.key() == Qt.Key_F11:
            self.toggle_fullscreen()
            return
        if ev.key() == Qt.Key_F2:
            self.on_rename_selected()
            return
        mods = ev.modifiers()
        if mods & Qt.ControlModifier and ev.key() == Qt.Key_F:
            self.show_find()
            return
        if mods & Qt.ControlModifier and ev.key() == Qt.Key_B:
            self.on_batch_manage()
            return
        # Esc：过滤栏开着就先把它收掉（连搜两次再关窗口，符合直觉）
        if ev.key() == Qt.Key_Escape and self.filter_bar.isVisible():
            self._close_filter_bar()
            return
        super().keyPressEvent(ev)

    def changeEvent(self, ev) -> None:
        """最小化 → 墙内所有格子暂停解码；恢复 → 全部继续。

        同控制窗的道理：最小化不是退出，但此前最小化后 N 路画面仍在全速解码，
        白烧 CPU，且用户分不清"收起来"和"关掉"。
        """
        try:
            if ev.type() == QEvent.Type.WindowStateChange:
                now_min = self.isMinimized()
                if now_min != getattr(self, "_was_min", False):
                    self._was_min = now_min
                    # 「最小化时继续接收画面」打开时就不暂停：让墙在后台值班，
                    # 恢复窗口时画面立刻是新的（代价是后台继续吃解码 CPU）。
                    pause = now_min and not self._keepalive_min
                    for t in list(self.tiles):
                        try:
                            t.set_suspended(pause)
                        except Exception:
                            pass
                    if now_min:
                        self.statusBar().showMessage(
                            "已最小化 —— 画面暂停解码（恢复即继续，连接未断开）", 4000)
                    else:
                        self.statusBar().showMessage("已恢复显示", 3000)
                    if now_min and self._keepalive_min:
                        self.statusBar().showMessage(
                            "已最小化 —— 按设置继续收流（画面不暂停，CPU 照常）", 4000)
        except Exception:
            pass
        super().changeEvent(ev)

    def closeEvent(self, ev) -> None:
        # 取证：是谁发起的关闭？spontaneous=True 表示用户/系统（点 X、Alt+F4），
        # False 表示代码里调了 close()。之前排查"窗口莫名消失"全靠这个区分。
        try:
            import os as _os, traceback as _tb
            _p = _os.path.join(_os.environ.get("TEMP", "."), "CameraWall_wall_crash.log")
            with open(_p, "a", encoding="utf-8") as f:
                f.write("[closeEvent] spontaneous=%s\n%s\n"
                        % (ev.spontaneous(), "".join(_tb.format_stack()[-6:])))
        except Exception:
            pass
        # ⛔ 定时器必须先停：不停的话 closeEvent 里挨个收尾的工夫，
        #   周期扫描又会触发一轮 UDP 探测（可能还弹"发现新机器"），看着像没退出。
        #   注意属性名是 rotate_timer（无下划线前缀），别写错成收不到。
        for tmr in (getattr(self, "_scan_timer", None),
                    getattr(self, "rotate_timer", None)):
            try:
                if tmr is not None:
                    tmr.stop()
            except Exception:
                pass
        self._stop_pad_broadcast()
        if self._pad_panel is not None:
            try:
                self._pad_panel.close()
            except Exception:
                pass
        for w in list(self._pad_windows):
            try:
                w.close()
            except Exception:
                pass
        # 每个控制窗口自己会 release_all + 断流 + 卸钩子
        for w in list(self._remote_windows):
            try:
                w.close()
            except Exception:
                pass
        # 退出二次确认（默认开）：墙常驻在值班机上，误点 X 的代价是整屏消失。
        # ⛔ 只在"用户主动关"时弹（ev.spontaneous()）—— 代码里调 close() 的
        #    （自动化脚本、退出流程）一律不弹，否则无人值守会被模态框卡死。
        #    这个坑在"首次询问开机自启"时已经踩过一次。
        import os as _os_q                    # 局部导入：不依赖上面取证那段是否成功
        if (self._confirm_quit and ev.spontaneous()
                and not _os_q.environ.get("CW_NO_CONFIRM_QUIT")):
            n = len(self._remote_windows)
            extra = f"\n\n还有 {n} 个控制窗口会一起关闭。" if n else ""
            try:
                if QMessageBox.question(
                        self, "退出屏幕墙",
                        f"确定退出屏幕墙？（共 {len(self.cams)} 台被控机）{extra}"
                ) != QMessageBox.Yes:
                    ev.ignore()
                    return
            except Exception:
                pass
        for t in self.tiles:
            t.stop()
        try:
            self._stats_timer.stop()
        except Exception:
            pass
        # 占用轮询也要停：线程还在跑时窗口销毁 → QThread destroyed while running
        # ⛔ wait 必须比单台 /status 超时（1.5s）宽：stop 只能让它在
        #    "当前这一台"回来后退出，等待太短等于没等，退出码就变 0xC0000409。
        try:
            self._occ_timer.stop()
            t = self._occ_thread
            if t is not None:
                t.stop()
                t.wait(3000)
        except Exception:
            pass
        super().closeEvent(ev)
