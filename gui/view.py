# -*- coding: utf-8 -*-
"""MjpegView —— 只管「看」的控件：连 /stream、切帧、缩放绘制、HUD。

2026-10-04 重构：屏幕墙与控制窗口彻底分家（用户原话：
「屏幕墙就只当屏幕墙和发命令的工具，需要控制其中一个就打开额外的窗口」）。
以前 CameraTile 一个控件身兼显示 + 键鼠接管 + 合成光标 + 键盘转发，
墙里那一堆焦点/占位符/菜单隐藏/钩子装卸的边界情况全压在一起，难做也难改。

现在分工：
  MjpegView     —— 只显示（本文件）。墙上的格子 RemoteView 都继承它。
  CameraTile    —— 格子：选中框 + 名字 + ⛶ 按钮（点开独立控制窗）
  RemoteView    —— 控制窗里的画面：键鼠捕获、合成光标（gui/remote.py）

绘制/取流逻辑抄自原 videotile.cpp：Fit(contain)/Stretch/Fill(cover) 三模式、
SOI(FFD8)/EOI(FFD9) 切帧、5s 单发重试、连续失败重建连接、400ms teardown。
"""
from __future__ import annotations

import atexit
import queue
import socket
import subprocess
import time
import weakref
from typing import Optional

from PySide6.QtCore import (QPoint, QPointF, QRect, QRectF, Qt, QThread,
                            QTimer, QUrl, Signal)
from PySide6.QtGui import (QBrush, QColor, QImage, QPainter, QPen, QPolygonF)
from PySide6.QtNetwork import (QNetworkAccessManager, QNetworkProxy,
                               QNetworkProxyFactory, QNetworkReply,
                               QNetworkRequest)
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

# ⛔⛔ 进程级线程兜底（2026-10-10 真 BUG：构造了窗口但没走 closeEvent 就退出，
#    进程以 0xC0000409 fast-fail 崩溃）。
#    根因：项目里有一堆 QThread（_DecodeWorker / _AudioPlayer / _PingWorker /
#    _FileUploader / _ClipWorker / _ClipPusher / _HttpCall / ScanThread /
#    GamepadPoller ...）。进程退出时若没人停，Qt 会在 QThread 仍运行时销毁它
#    → qFatal → abort（退出码 0xC0000409）。正常用户路径（关窗 → closeEvent
#    → 逐个 stop()）没事，但**任何不经关窗的退出路径**（测试脚本、菜单退出、
#    系统注销、异常退出）都会崩 —— 全绿却"退出码非 0"，冒烟等自动化门禁
#    因此形同虚设（MEMORY「退出语义单一真相源」）。
#    这里不做逐个类改造，而是**统一登记所有被 start() 的 QThread**（包一层
#    QThread.start），进程退出（aboutToQuit / atexit）时统一 stop()+wait()。
#    只需一处，新增线程自动被覆盖。
_LIVE_VIEWS: "weakref.WeakSet" = weakref.WeakSet()
_LIVE_THREADS: "weakref.WeakSet" = weakref.WeakSet()
_teardown_registered = False
_abouttoquit_done = False
_start_patched = False


def shutdown_all_views() -> None:
    """停掉所有还活着的视图解码线程与所有已启动的 QThread（幂等）。

    任何退出路径都可调用：关窗、app.quit()、atexit。做了两件事：
      1) 视图层面 shutdown()（顺带断流、停定时器，行为最完整）；
      2) 线程层面兜底：对仍然 isRunning() 的 QThread 调 stop()/shutdown()
         并 wait()。这一层保证**新加的线程类**（哪怕忘了在 closeEvent 里收）
         也不会把进程退出带崩。
    """
    for v in list(_LIVE_VIEWS):
        try:
            v.shutdown()
        except Exception:
            pass
    for th in list(_LIVE_THREADS):
        try:
            if not th.isRunning():
                continue
            for name in ("stop", "shutdown", "stop_worker"):
                m = getattr(th, name, None)
                if callable(m):
                    try:
                        m()
                    except Exception:
                        pass
                    break
            th.wait(1500)
        except Exception:
            pass


def _patch_qthread_tracking() -> None:
    """包一层 QThread.start，把所有被启动的线程登记进 WeakSet。

    失败不影响功能（只是少一层兜底），因此整体 try/except。
    """
    global _start_patched
    if _start_patched:
        return
    _start_patched = True
    try:
        _orig_start = QThread.start

        def _tracked_start(self, *a, **k):
            try:
                _LIVE_THREADS.add(self)
            except Exception:
                pass
            return _orig_start(self, *a, **k)

        QThread.start = _tracked_start
    except Exception:
        pass


def _register_teardown(view) -> None:
    global _teardown_registered, _abouttoquit_done
    if view is not None:
        _LIVE_VIEWS.add(view)
    if not _teardown_registered:
        _teardown_registered = True
        atexit.register(shutdown_all_views)
    # aboutToQuit 要等 QApplication 建好才能连（本模块常被 import 在 QApplication
    # 之前），所以每次有新视图构造时再试一次，直到连上为止。
    if not _abouttoquit_done:
        try:
            from PySide6.QtCore import QCoreApplication
            app = QCoreApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(shutdown_all_views)
                _abouttoquit_done = True
        except Exception:
            pass

# 装线程跟踪 + 退出收尾（import 本模块即生效：墙/控制窗/被控端面板都走这里）
_patch_qthread_tracking()
_register_teardown(None)

# ⛔ 进程级禁用「跟随系统代理」（2026-10-09）：某台机器常开 v2ray/sing-box/Clash
#    时，就算每个 QNAM 都 setProxy(NoProxy)，仍可能有漏网的新建 QNAM 或其它
#    Qt 网络入口走系统代理 → 局域网 IP 被送去代理 → 画面黑/连不上。这一句把
#    默认值直接钉死，比逐处 setProxy 更兜底（TUN 模式另说，见墙端排障）。
QNetworkProxyFactory.setUseSystemConfiguration(False)

ASPECTS = ("fit", "stretch", "fill")
# 取流缩放档位（相对源分辨率）：按显示宽度挑「够用」的最小档。
# 档位刻意少 —— 每多一种档位，被控端每帧就要多编码一次。
SCALE_STEPS = (0.25, 0.35, 0.5, 0.67, 0.8, 1.0)

# 超过这么久没收到新帧 = 对端采集侧冻住了（DXGI 失效等）。
# ⛔ 缺了这条：画面会永远停在最后一帧，状态灯却还是绿的，
#    用户只能对着一个"活着其实已经死了"的窗口 —— 就是用户报的"画面卡住"。
#
# ⛔⛔ 2026-12-07 用户报「无线网非常容易中断重连，UU 在同样环境都没问题」。
#    原来 3.0s 是照「被控端静止心跳 2s」的 1.5 倍定的 —— 在有线回环上半点
#    余量都够，但在 WiFi 上就是灾难：一次正常的射频抖动/漫游/重传就能吃掉
#    3 秒，于是**每一次抖动都被判成"对端冻住了"→ 主动断流 → 重连**。
#    用户看到的就是"反复中断重连"，而链路其实根本没死。
#    8.0s 的依据：① 真死（DXGI 崩/进程退出）8 秒必然能发现，用户完全可接受；
#    ② 静止心跳 2s，8s = 4 个心跳周期，连续丢 4 个才判死，抗抖动；
#    ③ 必须 > 服务端 STREAM_KEEPALIVE_SEC(2s) 的 3 倍以上（留 2 个周期余量）。
#    ⛔ 改这个值必须同步 tools/_stream_keepalive_test.py（它从本模块读真值）。
STALL_SEC = 8.0

# ⛔ 曾连上过之后的快速重连间隔。链路是活的、断多半是抖动 → 尽快接回去。
#    原来的退避（5→10→15s）本意是防"对死地址疯狂重连"，但它把**抖动**
#    也一起惩罚了：断一次黑 5.4 秒，用户体感就是"网络很差"。
#    实测 UU/ToDesk 这类是几百毫秒内重连（它们压根不掉连接，但我们至少要接近）。
#    仍然保留退避：连续失败 4 次说明对方可能真没了，再退回保守节奏。
FAST_RETRY_MS = 300
FAST_RETRY_MAX_MS = 2500          # 快速档的封顶（约 2.5s）
FAST_RETRY_TRIES = 4              # 快速重试几次后就当"真死了"，转保守退避

# ⛔⛔ 握手超时（2026-10-09）：连上之后多久还没拿到**首帧**就算死连接。
#    场景：TUN / 系统代理劫持时 TCP 三次握手**成功**（gvisor 先 accept 再代理），
#    但数据永远不来 → QNetworkReply 既不 errorOccurred 也不 finished →
#    _on_stream_error() 永远不被调 → 格子**永久停在 connecting，既不重连也不报错**
#    （用户看到的就是"那个格子一直在连接中"，而 sing-box 日志刷满僵死连接）。
#    "进入 connecting 后多久还没首帧"是这种沉默故障**唯一可观测**的判据。
#    正常链路首帧 <0.5s（本机实测 0.02s），被控端 DXGI 重建最多 1~2s，8s 留足余量。
CONNECT_TIMEOUT_SEC = 8.0

# 重连退避：失败越多等越久（5→10→15s 封顶）。避免对死地址疯狂重连，
# 也避免每 5 秒给 sing-box 灌一轮僵死连接（用户那边就是日志被刷爆）。
# ⛔ 这套只用于**从来没连上过**的地址（新建的格子/对端没开）。曾经出过画面的
#    连接走 FAST_RETRY_MS（见上）—— 那是抖动，不是死地址，别混为一谈。
RETRY_BASE_MS = 5000
RETRY_MAX_MS = 15000

# 合成箭头（尖端在 0,0；白填充 + 黑描边，任何底色上都看得见）
_GHOST_ARROW = QPolygonF([QPointF(0, 0), QPointF(0, 17), QPointF(4.6, 13.2),
                          QPointF(7.6, 19), QPointF(10.4, 17.8), QPointF(7.2, 12),
                          QPointF(13.2, 12)])


class _DecodeWorker(QThread):
    """JPEG 解码挪出 UI 线程。

    ⛔ 1080p 的 JPEG 解码要 5~15ms，放在 `_on_data`（UI 线程）里等于每来一帧
       卡一次界面；控制窗口里表现为"鼠标拖着拖着就一顿"。
    队列 maxsize=1：解码跟不上时只保留最新的一帧，旧的直接丢
    （远控看的是"现在"，不是"每一帧"—— 这跟 Sunshine/nakdesk 的做法一致）。
    """

    imageReady = Signal(QImage)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._q: queue.Queue = queue.Queue(maxsize=1)
        self._stop = False
        self._suspend = False

    def submit(self, data: bytes) -> None:
        try:
            if self._q.full():
                self._q.get_nowait()      # 丢旧帧
            self._q.put_nowait(data)
        except Exception:
            pass

    def suspend(self, on: bool) -> None:
        """最小化时暂停解码（可逆）。

        ⛔ 暂停期间**仍然把队列排空、仍然 emit 一个丢弃用的标记**是错的：
        不排空 → socket 缓冲塞满 → 被控端写超时（STREAM_IDLE_SEC=10）→ 恢复时
        已经被判死要重连。这里暂停只是**不做 QImage 解码**（省 CPU 的那一大块），
        队列照常丢旧帧保持流动。
        """
        self._suspend = bool(on)

    def resume(self) -> None:
        self._suspend = False
        # 立刻丢一帧残留，恢复后第一帧就是最新的
        try:
            while not self._q.empty():
                self._q.get_nowait()
        except Exception:
            pass

    def run(self) -> None:                 # pragma: no cover - 线程体
        while not self._stop:
            try:
                data = self._q.get(timeout=0.5)
            except Exception:
                continue
            if self._suspend:
                continue        # 丢帧但保持流动：不耗 CPU 解码，也不堵住链路
            try:
                img = QImage.fromData(data)
                if not img.isNull():
                    self.imageReady.emit(
                        img.convertToFormat(QImage.Format_RGB32))
            except Exception:
                pass

    def stop(self) -> None:
        self._stop = True
        try:
            self.wait(800)
        except Exception:
            pass


class _DiagWorker(QThread):
    """判断「连不上」的**真实原因**（后台线程，绝不能进 UI 线程）。

    ⛔ 2026-10-10：用户报「一边能控制、一边显示连不上」，查下来那两台是真的
    没开被控端，程序没错 —— 但提示语把「主机关机」「被控端没运行」「被代理劫持」
    三种完全不同的情况一律说成"连不上"，用户根本不知道该去做什么。

    判据顺序（局域网里 ping 比 TCP 可信）：
      1. ping 不通            → host_down   主机未开机 / 不在网络
      2. ping 通 + 发现协议无回包 → no_agent  主机在线但被控端未运行（或防火墙）
      3. ping 通 + 发现协议有回包 → agent_online 被控端在，是链路/代理的问题
    ⛔ 不能用 TCP 握手判"主机在不在"：TUN/代理的 gvisor 栈会先 accept 再代理，
      对关机的机器也返回握手成功（实测 .13 关机却 TCP 握手 OK）。
    """

    done = Signal(str)

    # 与 gui/scan.py 的 MAGIC 保持一致（不 import 是为了避免模块循环依赖）
    MAGIC = b"CW-DISCOVER1\n"

    def __init__(self, host: str, parent=None) -> None:
        super().__init__(parent)
        self._host = host
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        reason = ""
        try:
            alive = False
            try:
                out = subprocess.run(
                    ["ping", "-n", "1", "-w", "800", self._host],
                    capture_output=True, timeout=3,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                alive = b"TTL" in (out.stdout or b"")
            except Exception:
                alive = False
            if not alive:
                reason = "host_down"
            else:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(1.5)
                try:
                    s.sendto(self.MAGIC, (self._host, 27611))
                    data, _addr = s.recvfrom(2048)
                    reason = ("agent_online" if b"CONTROLWALL" in data
                              else "no_agent")
                except Exception:
                    reason = "no_agent"
                finally:
                    s.close()
        except Exception:
            reason = ""
        if not self._stop:
            self.done.emit(reason)


class MjpegView(QWidget):
    """一路 MJPEG 画面的显示控件（不含任何控制逻辑）。"""

    frameChanged = Signal(int, int)     # 首帧/尺寸变化时发出（控制窗据此自适应窗口）

    def __init__(self, parent: Optional[QWidget] = None,
                 hud: bool = True) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setMouseTracking(True)     # 不按键也要收 mouseMove（LanRemote 的坑）
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self._frame: Optional[QImage] = None
        self._has_frame = False
        self._frame_id = 0               # 帧序号：缩放缓存靠它判断"是不是新帧"
        self._scaled: Optional[QImage] = None
        self._scaled_key = None          # (frame_id, w, h, aspect)
        self._scaled_top = QPoint(0, 0)
        self._want_play = False
        self._suspended = False         # 最小化中（暂停解码，见 set_suspended）
        self._aspect = "fit"
        # 录屏钩子：给一帧原始 JPEG 的回调，默认 None（没人接就零开销）。
        # ⛔ 必须在 __init__ 里显式声明：调用方用 hasattr/getattr 判断能不能挂，
        #    不声明的话老代码 getattr 兜底能用，但"默认确实是 None"这条就没法断言了。
        self.on_frame_bytes = None
        # 流量统计（HUD 用）：主控端显示 fps / 码率
        self._frames_in = 0
        self._bytes_in = 0

        self._worker = _DecodeWorker(self)
        self._worker.imageReady.connect(self._on_decoded)
        self._worker.start()
        _register_teardown(self)        # ⛔ 进程退出兜底：别让 QThread 带崩退出
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._retry_once)
        self._retry_count = 0
        # ⛔ 曾经出过画面 = 这条链路是活的。断流按"抖动"处理（300ms 快速重连），
        #    而不是按"死地址"处理（5s 退避）。两者体感差 20 倍。
        #    只在这里初始化，收到帧时置 True，stop() 时复位。
        self._ever_frame = False
        self._recreate_every = 3
        self._teardown_delay = QTimer(self)
        self._teardown_delay.setSingleShot(True)
        self._teardown_delay.timeout.connect(self._do_connect)
        # 卡住自检：每秒看一次「多久没新帧」，超时就主动重连
        self._last_frame_ts = 0.0
        self._stalled = False
        self._stall_timer = QTimer(self)
        self._stall_timer.setInterval(1000)
        self._stall_timer.timeout.connect(self._check_stall)
        self._stall_timer.start()

        self._nam = QNetworkAccessManager(self)
        # ⛔ Qt 默认跟随系统代理。装了 sing-box / v2rayN / Clash 之类常开代理的机器，
        #    访问 192.168.x.x 会被送去代理 → 502 Bad Gateway，画面永远黑着，
        #    看起来就像"被控端没开"。局域网必须直连。
        self._nam.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self._reply: Optional[QNetworkReply] = None
        self._buf = bytearray()
        self._url = ""
        self._name = ""
        # 状态灯语义（2026-10-07）：ok / connecting / error / stale
        #   stale = 断流后仍显示旧画面 —— 画面会压暗并打角标，绝不假装正常。
        self._status = "error"
        self._connecting_since = 0.0     # 进入 connecting 的时刻（握手超时判据用）
        # 占用角标（「谁在控制这台」）：空串=不显示。由墙定时轮询 /status 后写入。
        # ⛔ 与状态灯是**两件事**：状态灯说"画面通不通"，角标说"有没有别人在动它"。
        #    以前没有这个，第二台主控端看到的就是一句"未连接"，完全看不出
        #    是被另一台机器占着（2026-12-04 用户反馈）。
        self._occ = ""
        self._occ_tip = ""
        self._fail_kind = ""             # 最近一次失败的性质：handshake / stream / ""
        self._diag = None                # 后台诊断线程（判"连不上"的真实原因）
        self._diag_reason = ""           # host_down / no_agent / agent_online
        self._diag_at = 0.0              # 上次诊断时刻（避免反复 ping）

        # ---- 自适应分辨率 ----
        # 实测：1920×1080 的 JPEG 解码 ~29ms/帧，主控端单路物理上限只有 ~33fps，
        # 而一个 480px 宽的格子根本用不着全尺寸。按「实际显示宽度」向被控端
        # 要刚好够用的分辨率，解码成本按面积降到 1/4~1/16（向日葵/RustDesk 同款）。
        self._prefer_w = 0           # 实际显示宽度（像素，含 DPR）
        self._src_w = 0              # **源画面**宽度（被控端真实分辨率，不是收到的小图）
        self._req_fps = 0
        self._req_scale = 1.0
        self._url_base = ""
        self._rescale_timer = QTimer(self)
        self._rescale_timer.setSingleShot(True)
        self._rescale_timer.timeout.connect(self._apply_rescale)
        # ⛔ 换档冷却：自适应档位是**离散**的，换一次后必须等它跑一段才能再判。
        #    以前没有这道闸门，src_w 被当成"收到的小图宽"，need 来回反向跳，
        #    0.35 ↔ 0.67 每 0.66 秒横跳一次 —— 画面永远停在最后一帧（用户报"画面卡住"），
        #    而命令走另一条线程所以照常生效。重连也救不了，因为照旧循环。
        self._last_rescale_at = 0.0
        self._rescale_locked = False     # 已经收敛到够用档，别再自作主张
        self._src_pending = 0            # 待确认的 src_w 推断值
        self._src_hits = 0               # 该推断连续出现的帧数
        self._src_w_true = 0             # /info 报的权威源宽（拿到就以它为准）

        # 合成光标（ghost 模式）：默认关，只有控制窗口打开它
        self._cursor_mode = "hidden"
        self._cursor_pos = None
        self._last_size = (0, 0)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._overlay = QWidget(self)
        self._overlay.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._overlay.setStyleSheet("background:transparent;")
        self._status_dot = QLabel(self._overlay)
        self._status_dot.setFixedSize(10, 10)
        self._name_lbl = QLabel(self._overlay)
        self._name_lbl.setStyleSheet(
            "color:white; font-weight:600; background-color:rgba(0,0,0,110); padding:2px 6px;")
        if not hud:
            self._status_dot.hide()
            self._name_lbl.hide()
        self._hud = hud
        self._set_status_error()

    # ---- HUD ----
    def _update_hud(self) -> None:
        self._overlay.setGeometry(self.rect())
        if not self._hud:
            return
        pad = 8
        ns = self._name_lbl.sizeHint()
        dot = self._status_dot.height()
        self._status_dot.move(pad, pad + (ns.height() - dot) // 2)
        self._name_lbl.move(pad + dot + 6, pad)
        self._name_lbl.resize(ns)

    def setName(self, n: str) -> None:
        self._name = n
        self._name_lbl.setText(n)
        self._name_lbl.adjustSize()
        self._update_hud()

    def name(self) -> str:
        return self._name

    def setAspect(self, a: str) -> None:
        if a in ASPECTS and a != self._aspect:
            self._aspect = a
            self.update()

    def aspect(self) -> str:
        return self._aspect

    def _set_status_ok(self) -> None:
        self._status = "ok"
        self._status_dot.setStyleSheet("background:#4caf50; border-radius:5px;")

    def _set_status_connecting(self) -> None:
        # ⛔ 2026-10-09 用户报「格子卡在连接中很久」：TUN 代理劫持时 TCP 能
        #    握手成功（代理先应答）但数据永远不来，也不触发 error —— 状态机
        #    会一直停在 connecting。这里记下进入时刻，paintEvent 超 10s 就
        #    明说"连不上"，不再无限期"连接中…"糊弄用户（重试机制不受影响）。
        if self._status != "connecting":
            self._connecting_since = time.time()
        self._status = "connecting"
        self._status_dot.setStyleSheet("background:#ffca28; border-radius:5px;")

    def _start_diag(self) -> None:
        """连不上时异步查一次真实原因（后台线程，不卡 UI）。

        节流：同一轮故障只查一次；超过 30 秒还没连上就重查（机器可能刚开机）。
        """
        if not getattr(self, "_want_play", False):
            return                   # stop() 收尾时设的 error 不该去 ping 谁
        d = getattr(self, "_diag", None)
        if d is not None and d.isRunning():
            return
        now = time.time()
        if self._diag_reason and now - self._diag_at < 30.0:
            return
        host = self._host_from_url()
        if not host:
            return
        self._diag_at = now
        w = _DiagWorker(host, self)
        w.done.connect(self._on_diag)
        # 线程对象必须自己持有引用，否则会被 GC → "Destroyed while running"
        self._diag = w
        w.start()

    def _on_diag(self, reason: str) -> None:
        self._diag_reason = reason or ""
        self._apply_error_tooltip()
        self.update()                  # 把原因画到格子上

    def _host_from_url(self) -> str:
        try:
            from urllib.parse import urlparse
            u = urlparse(self._url or self._url_base)
            return u.hostname or ""
        except Exception:
            return ""

    def _apply_error_tooltip(self) -> None:
        name = self._name or self._host_from_url()
        tip = {
            "host_down": f"{name}：这台主机没开机 / 不在网络中（ping 不通）",
            # ⛔ 2026-10-25 实测：新机器首次运行的安全弹窗被点掉 → 入站全丢，
            #    agent 进程明明在跑，主控端看到的却是 no_agent（UDP 发现也被挡）。
            #    所以「没运行」不能再当成第一嫌疑人——防火墙才是。
            "no_agent": (f"{name}：主机开着，但连不上被控端\n"
                         "→ 先确认那台机器的被控端在运行；在运行还连不上 = "
                         "Windows 防火墙挡了入站\n"
                         "→ 去那台机器：右键托盘图标 →「放行防火墙…」"),
            "agent_online": (f"{name}：被控端在运行，但画面数据过不来\n"
                             "→ 大概率被代理/TUN 劫持，或网络不通"),
        }.get(self._diag_reason, "")
        self.setToolTip(tip)

    def _error_text(self) -> str:
        """error 状态下格子上要写的字 —— 必须说清**该去做什么**。"""
        short = {
            "host_down": "主机未开机",
            # 同上：进程在跑却被防火墙挡是 2026-10-25 的实测首因，
            # 别一上来就冤枉用户"没开被控端"。
            "no_agent": "被控端未响应",
            "agent_online": "被控端无画面响应",
        }.get(self._diag_reason)
        if short:
            return short
        return ("连接超时 · 对端无响应，自动重试中…"
                if self._fail_kind == "handshake"
                else "未连接 · 检查被控端是否在运行/防火墙/代理")

    def _set_status_error(self) -> None:
        self._status = "error"
        self._status_dot.setStyleSheet("background:#f44336; border-radius:5px;")
        self._start_diag()            # 顺便查清"为什么连不上"

    def _set_status_stale(self) -> None:
        """画面是**旧**的（连接断了但还留着上一帧）。

        ⛔ 2026-10-07 用户报「没有被控端也显示画面」。根因：`_has_frame` /
        `_frame` 只在 `stop()` 里清，而断流走的是 `_schedule_retry` ——
        旧画面就一直留在 `_frame` 上被 `paintEvent` 继续画，看着跟正常一模一样。
        → 断流后必须切到这个状态：画面**画但压暗**，状态灯转红/黄，
          角标写明「连接已断开 · 显示的是最后一帧」。
          绝不能让"死掉的连接"看起来像"正常的画面"—— 那是在骗人。
        """
        self._status = "stale"
        self._status_dot.setStyleSheet("background:#ff7043; border-radius:5px;")

    def is_stale(self) -> bool:
        """True = 正在显示陈旧画面（当前没有数据流）。"""
        return self._status == "stale"

    # ---- 占用角标（谁在控制这台） ----
    def set_occupancy(self, text: str, tip: str = "") -> None:
        """显示/清除「这台正被谁控制」角标。空串 = 没人控制。

        ⛔ 不参与状态机：画面绿色 + 有人控制 是完全正常的状态，
           绝不能因为它去改 _status（否则又把"有人在用"误报成"连不上"）。
        """
        text = str(text or "")
        if text == self._occ and str(tip or "") == self._occ_tip:
            return
        self._occ = text
        self._occ_tip = str(tip or "")
        self.update()

    def occupancy(self) -> str:
        return self._occ

    def _paint_occupancy(self, p: QPainter) -> None:
        if not self._occ:
            return
        f = p.font()
        f.setBold(True)
        f.setPointSize(max(7, f.pointSize() - 1))
        p.setFont(f)
        fm = p.fontMetrics()
        text = fm.elidedText(self._occ, Qt.ElideRight,
                             max(60, self.width() - 28))
        tw = fm.horizontalAdvance(text)
        h = fm.height() + 6
        r = QRectF(8.0, float(self.height() - h - 8), float(tw + 16), float(h))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(230, 120, 0, 205))     # 橙：有人在操作，但不是故障
        p.drawRoundedRect(r, 4.0, 4.0)
        p.setPen(QColor("#ffffff"))
        p.drawText(r, Qt.AlignCenter, text)

    # ---- 生命周期 ----
    def start(self, url: str, aspect: str = "fit") -> None:
        self._url = url
        self._parse_url(url)
        self._aspect = aspect if aspect in ASPECTS else "fit"
        self._want_play = True
        self._has_frame = False
        self._frame = None
        self._retry_count = 0
        self._last_frame_ts = 0.0
        self._stalled = False
        self._src_w = 0              # 新连接：源宽重新学，别用上一条流的
        self._src_pending = 0
        self._src_hits = 0
        self._src_w_true = 0         # 重新问一次 /info
        self._rescale_locked = False
        self._last_rescale_at = 0.0
        self._set_status_connecting()
        self.update()
        self._do_connect()
        # 首帧解码出 src_w（反推）后再问一次 /info 校正，
        # 延后 1.2 秒是为了不跟首帧抢网络；这次校正只做一次。
        QTimer.singleShot(1200, self._correct_src_width_async)

    # -------------------------------------------------- 自适应分辨率
    def _parse_url(self, url: str) -> None:
        """拆出 base 与 fps/scale 参数 —— 换档重连时要照原样拼回去。"""
        try:
            from urllib.parse import parse_qs, urlparse
            u = urlparse(url)
            self._url_base = u._replace(query="", fragment="").geturl()
            q = parse_qs(u.query)
            self._req_fps = int((q.get("fps") or ["0"])[0] or 0)
            self._req_scale = float((q.get("scale") or ["1"])[0] or 1)
        except Exception:
            self._url_base = str(url).split("?")[0]
            self._req_fps = 0
            self._req_scale = 1.0

    def set_prefer_width(self, px: int) -> None:
        """告诉控件「你会显示多宽」，它据此向被控端要刚好够用的分辨率。

        窗口拖动/格子重排时调用；小幅变化忽略（重连会闪一帧，别折腾）。
        """
        px = int(px or 0)
        if px <= 0:
            return
        if self._prefer_w and abs(px - self._prefer_w) < 48:
            return
        # 尺寸真的变了就重新评估（放大要升档、缩小要降档，两个方向都得走）。
        # ⛔ 以前只认「变大」，窗口缩小后档位卡在 1.0 不降 —— 墙格缩到巴掌大
        #    还在传全分辨率，白烧带宽也白占被控端编码 CPU。
        self._prefer_w = px
        self._rescale_locked = False
        self._maybe_rescale()

    def set_req_fps(self, fps: int) -> None:
        """换帧率档：改 URL 里的 ?fps= 并立即重连。

        ⛔ 帧率在 /stream 的 URL 参数里，被控端按「连接时登记的 want」限速，
           不重连永远不生效 —— 这是 2026-10-10 用户报「画质点来点去没用」
           的另一半根因（JPEG 质量那一半是「静止画面不推新帧，切了也看不到」）。
        """
        fps = int(fps or 0)
        if fps <= 0 or fps == self._req_fps:
            return
        self._req_fps = fps
        self._apply_rescale()      # URL 变了才真重连；同 URL 自动跳过

    def _correct_src_width_async(self) -> None:
        """异步问被控端真实分辨率（/info），覆盖反推值。

        反推（img_w / scale）实测已准确，但换档瞬间可能读到错值。
        /info 是被控端自报的屏幕尺寸，没有歧义 —— 拿到就当权威值。
        走已有的 QNetworkAccessManager（已设 NoProxy），不新建连接池，
        失败就算了 —— 反推值已经够用。
        """
        if not self._url_base or self._src_w_true:
            return
        try:
            from urllib.parse import urlparse
            u = urlparse(self._url_base)
            base = f"{u.scheme}://{u.netloc}"
            req = QNetworkRequest(QUrl(base + "/info"))
            req.setTransferTimeout(2000)
            r = self._nam.get(req)
        except Exception:
            return

        def on_done(rep=None) -> None:
            rep = rep or r
            try:
                if rep.error() == QNetworkReply.NoError:
                    import json as _json
                    d = _json.loads(bytes(rep.readAll()).decode("utf-8", "ignore"))
                    sc = d.get("screen") or []
                    if len(sc) == 2 and int(sc[0]) > 0:
                        self._src_w_true = int(sc[0])
                        if self._src_w != self._src_w_true:
                            self._src_w = self._src_w_true
                            self._rescale_locked = False   # 拿到真值后允许重判一次档
                            self._last_rescale_at = 0.0
                            self._maybe_rescale()
            except Exception:
                pass
            finally:
                try:
                    rep.deleteLater()
                except Exception:
                    pass

        r.finished.connect(on_done)
        r.errorOccurred.connect(lambda *_: on_done())

    def _note_src_width(self, img_w: int) -> None:
        """从收到的帧反推**源画面**宽度。

        ⛔ 以前直接把收到的小图宽度当源宽：scale=0.35 时 src_w=672，
           need=400/672=0.595 → 换 0.67 档；换完 src_w=1286 → need=0.311
           → 又换回 0.35。档位在两个值之间无限横跳，画面每 0.66 秒被 abort 一次。
        小图宽 / 本帧 scale 才是真实分辨率。

        ⚠️ 换档那一帧会拿到「上一次的 scale 配新连接」或反之，算出的 src_w 是错的
        （实测 672/0.25=2688，而真值 1920）。两道保险：
          ① 同一个反推值**连续出现 2 次**才认（错值只出现一帧就被否掉）
          ② 落在「常见分辨率的合理范围」内才认（4K~640 宽都算正常）
        """
        if img_w <= 0:
            return
        if self._src_w_true:
            return                      # 已有 /info 的权威值，不必再推断
        s = float(self._req_scale or 1.0)
        if s <= 0:
            s = 1.0
        real = int(round(img_w / s))
        if real < 320 or real > 16384:
            return                      # 明显不合常识，丢弃这一帧的推断
        if real == self._src_w:
            self._src_pending = 0
            return
        if real == self._src_pending:
            self._src_pending = real
            self._src_hits += 1
        else:
            self._src_pending = real
            self._src_hits = 1
        if self._src_hits >= 2:         # 同一推断连续两帧 -> 认定
            self._src_w = real
            self._src_hits = 0

    def _maybe_rescale(self) -> None:
        if not self._src_w or not self._prefer_w or self._rescale_locked:
            return
        need = self._prefer_w / float(self._src_w)
        pick = SCALE_STEPS[-1]
        for s in SCALE_STEPS:
            if s >= need - 1e-6:          # 选「够用」的最小档，别白要像素
                pick = s
                break
        if abs(pick - self._req_scale) < 0.01:
            return
        # 换档冷却：刚换过 3 秒内不再换档，杜绝任何形式的抖动死循环
        if time.time() - self._last_rescale_at < 3.0:
            return
        self._req_scale = pick
        self._last_rescale_at = time.time()
        self._rescale_locked = True       # 换一次即锁定，除非窗口变大
        self._rescale_timer.start(600)    # debounce：拖窗口时不要一直重连

    def _apply_rescale(self) -> None:
        if not self._url_base or not self._want_play:
            return
        q = ([f"fps={self._req_fps}"] if self._req_fps > 0 else []) + \
            [f"scale={self._req_scale:g}"]
        url = self._url_base + "?" + "&".join(q)
        if url == self._url:
            return
        self._abort_reply()               # 断旧流立刻重连（卡住自愈也是这个套路)
        self._url = url
        self._do_connect()

    def _handshake_timeout(self) -> None:
        """握手成功但迟迟等不到**首帧**（典型：TUN / 代理劫持的假连接）→ 断线重连。

        ⛔ 缺了这一步，格子会**永久停在 connecting**：QNetworkReply 既不报错也不结束，
        就没有任何东西能把它推出 connecting 状态 —— 上一版界面上还写着"自动重试中"，
        其实一次都没重试过。这是"沉默的一侧必须有对侧超时兜底"的经典缺口。
        """
        self._stalled = True
        self._fail_kind = "handshake"
        if self._has_frame:
            self._set_status_stale()
        else:
            self._set_status_error()
        self.update()
        # 立刻断掉假连接：否则这条僵死连接会一直挂在 sing-box / 系统代理上
        self._abort_reply()
        self._schedule_retry()

    def _check_stall(self) -> None:
        """长时间没有新帧 -> 判定对端采集冻结，主动断线重连。

        被控端现在也会自愈（重建 dxcam / 降级 GDI），但重连这一步能让主控端
        在最短时间内接上新流；更重要的是：不重连的话，就算对端恢复了，
        这条 HTTP 流也可能已经是死连接。
        """
        if not self._want_play:
            return
        # ⛔⛔ 最小化期间本端主动不解码 → 必然"收不到新帧"。这时判对端冻结
        #   是彻头彻尾的误判：恢复瞬间会触发一轮重连风暴，且状态灯闪 error，
        #   用户看到的就是"最小化一次，回来就掉线"。
        #   同时把观察窗推到当下，退出暂停时给足 STALL_SEC / CONNECT_TIMEOUT_SEC。
        if self._suspended:
            self._last_frame_ts = time.time()
            self._connecting_since = time.time()
            return
        now = time.time()
        # ⛔⛔ **还没拿到首帧**（_last_frame_ts<=0）原先是直接 return 的 —— 那正是
        #    "假连接永久卡 connecting"的漏洞：连上都还没数据，靠"多久没新帧"根本
        #    判不出来（它压根没有"旧帧时间戳"可比）。握手阶段必须单独立判据。
        if self._last_frame_ts <= 0:
            if (self._status == "connecting" and self._connecting_since
                    and now - self._connecting_since >= CONNECT_TIMEOUT_SEC):
                self._handshake_timeout()
            return
        if now - self._last_frame_ts < STALL_SEC:
            return
        self._stalled = True
        if self._has_frame:
            # 有画面但收不到新帧：对端采集侧冻住了。这张是旧帧，
            # 必须走 stale（压暗+角标），绝不能留着绿灯装作正常。
            self._set_status_stale()
        else:
            self._set_status_error()
        self.update()
        self._abort_reply()
        # ⛔ 抖动恢复要快：出过画面的链路 100ms 就重连（原来 400ms 是为
        #    "每 3 次失败彻底重建底层连接"留的余量，快速档不需要等这么久）。
        self._teardown_delay.start(100 if self._ever_frame else 400)
        self._last_frame_ts = time.time()      # 别每秒都重连一次

    def stop(self) -> None:
        self._want_play = False
        self._retry_timer.stop()
        self._rescale_timer.stop()
        self._teardown_delay.stop()
        self._abort_reply()
        self._has_frame = False
        self._frame = None
        self._scaled = None
        self._scaled_key = None
        self._stalled = False
        self._last_frame_ts = 0.0
        # ⛔ stop() 是真停（关格子/换机器），链路知识作废：下次重连按"没连过"
        #    处理。注意 start()（换档重连）**不**清这个标志 —— 那是同一台机器。
        self._ever_frame = False
        self._set_status_error()
        self.update()

    def stop_worker(self) -> None:
        """只停解码线程（可重复调用）。"""
        try:
            self._worker.stop()
        except Exception:
            pass

    def shutdown(self) -> None:
        """彻底结束（关窗/销毁时调）：停解码线程，否则 PySide6 会警告线程还在跑。"""
        self.stop()
        self.stop_worker()

    # ------------------------------------------------- 最小化降载（可逆）
    def set_suspended(self, on: bool) -> None:
        """最小化时暂停解码绘制，恢复时继续。**不断流、不重连**。

        ⛔ 不能用 stop() 代替：stop() 会置 _want_play=False 并走重连计时器，
        恢复时要重新建流（会有黑屏 + 首帧延迟），且 /status 会误报掉线。
        这里只切解码线程的开关，URL 与连接保持原样，恢复即可立刻出图。
        """
        if bool(on) == bool(getattr(self, "_suspended", False)):
            return
        self._suspended = bool(on)
        try:
            if on:
                self._worker.suspend()
            else:
                self._worker.resume()
        except Exception:
            pass
        # 恢复时强制重绘一次（暂停期间可能积压了 resize/缩放事件）
        if not on:
            try:
                self.update()
            except Exception:
                pass

    def is_suspended(self) -> bool:
        return bool(getattr(self, "_suspended", False))

    def is_online(self) -> bool:
        return self._has_frame

    def is_connected(self) -> bool:
        """当前是否正在正常收流（状态灯 == 绿）。

        ⛔ 用于「未连接禁止开控制窗」的闸门判据。必须看 _status 而不是
        _has_frame：断流后 _has_frame 可能还留着最后一帧，而 _status 会
        立刻变 stale/error —— 状态灯才是单一真相源。
        """
        return self._status == "ok"

    def frame_size(self) -> tuple:
        if self._frame is None:
            return (0, 0)
        return (self._frame.width(), self._frame.height())

    def _abort_reply(self) -> None:
        if self._reply is not None:
            try:
                self._reply.readyRead.disconnect()
                self._reply.errorOccurred.disconnect()
                self._reply.finished.disconnect()
                self._reply.abort()
                self._reply.deleteLater()
            except Exception:
                pass
            self._reply = None
        self._buf = bytearray()

    def _do_connect(self) -> None:
        if not self._want_play or not self._url:
            return
        self._set_status_connecting()
        self._abort_reply()
        req = QNetworkRequest(QUrl(self._url))
        req.setTransferTimeout(0)      # MJPEG 长连接，不限时
        self._reply = self._nam.get(req)
        self._reply.readyRead.connect(self._on_data)
        self._reply.finished.connect(self._on_finished)
        self._reply.errorOccurred.connect(lambda *_: self._on_stream_error())

    def _on_data(self) -> None:
        if self._reply is None:
            return
        chunk = bytes(self._reply.readAll())
        self._bytes_in += len(chunk)
        self._buf += chunk
        while True:
            soi = self._buf.find(b"\xff\xd8\xff")
            if soi < 0:
                self._buf.clear()
                return
            if soi > 0:
                del self._buf[:soi]
            eoi = self._buf.find(b"\xff\xd9", 2)
            if eoi < 0:
                if len(self._buf) > 20 * 1024 * 1024:
                    self._buf.clear()
                return
            jpeg = bytes(self._buf[:eoi + 2])
            del self._buf[:eoi + 2]
            # 录屏钩子：直接把原始 JPEG 交给调用方（默认没人接，零开销）。
            # ⛔ 不能用 QImage 再编码一遍：那要多花一次 JPEG 编码（~8ms/帧），
            #    录屏时等于把主控端 CPU 翻倍。原始帧本来就是 JPEG，直接落盘。
            cb = getattr(self, "on_frame_bytes", None)
            if cb is not None:
                try:
                    cb(jpeg)
                except Exception:
                    pass
            self._worker.submit(jpeg)     # 解码交给后台线程，UI 线程只切包

    def _on_decoded(self, img: QImage) -> None:
        if img.isNull():
            return
        self._frame = img
        self._frame_id += 1
        self._frames_in += 1
        self._has_frame = True
        self._stalled = False
        self._last_frame_ts = time.time()        # 首帧拿到后才能算「该要多大」——自适应分辨率靠这个。
        # ⛔ 必须反推真实源宽（_note_src_width），直接用 img.width() 会和 scale
        #    打架形成换档死循环，见 _note_src_width 的注释。
        #    推断要连续两帧才认定，所以每帧都调一次（_maybe_rescale 自带
        #    冷却 + 锁定保护，不会抖）。
        self._note_src_width(img.width())
        self._maybe_rescale()
        self._set_status_ok()
        self._retry_count = 0
        # ⛔ 出过画面 = 这条链路活着。之后再断就走 300ms 快速重连（抖动语义），
        #    而不是 5s 退避（死地址语义）。这一行是"无线不反复黑屏"的关键。
        self._ever_frame = True
        self._fail_kind = ""          # 连上了就翻篇，别让旧失败原因影响文案
        self._diag_reason = ""        # 同理，诊断结论作废（下次真断了再查）
        self.setToolTip("")
        size = (img.width(), img.height())
        if size != self._last_size:
            self._last_size = size
            self.frameChanged.emit(size[0], size[1])
        self.update()

    def _on_finished(self) -> None:
        self._on_stream_error()

    def _on_stream_error(self) -> None:
        if not self._want_play:
            return
        self._fail_kind = "stream"
        # ⛔ 有旧画面就切「陈旧」而不是纯错误：画面还在，但必须压暗+打角标。
        #    没有画面（首连就没通）才用纯红 —— 那种情况显示的是 No Image。
        if self._has_frame:
            self._set_status_stale()
        else:
            self._set_status_error()
        self.update()
        self._schedule_retry()

    def _schedule_retry(self) -> None:
        if not self._want_play or self._retry_timer.isActive():
            return
        if not self._has_frame:
            self._set_status_error()
        self._retry_timer.start(self._retry_delay_ms())

    def _retry_delay_ms(self) -> int:
        """重连等待：**区分抖动和真死**（2026-12-07）。

        ⛔ 原来只有一套 5→10→15s 退避。它防住了"对死地址疯狂重连"（原本的目的，
           sing-box 日志被刷爆），但把**链路抖动**也一起惩罚了：WiFi 抖一下 →
           断流 → 黑 5.4 秒 → 再抖一下 → 又黑 5.4 秒。用户体感就是"网络非常差"，
           而同一台机器上 UU/ToDesk 毫无感觉（它们丢包不重连，自然不黑）。
        拆成两套：
          · 从来没出过画面（新格子 / 对端没开 / 真死了）→ 原退避，防地址风暴；
          · 出过画面（链路是活的，断 = 抖动）→ 300ms 起，最多 2.5s；
            连续失败 FAST_RETRY_TRIES 次才认命、转保守退避。
        注意 `_retry_count` 在收到帧时归零，所以恢复正常后立刻回到 300ms 档。
        """
        n = max(0, int(self._retry_count))
        if self._ever_frame and n < FAST_RETRY_TRIES:
            if n <= 0:
                return FAST_RETRY_MS
            return min(FAST_RETRY_MS * (2 ** n), FAST_RETRY_MAX_MS)
        # 连续失败太多次（或从没连上过）→ 当死地址，保守退避
        m = n - FAST_RETRY_TRIES if self._ever_frame else n
        return min(RETRY_BASE_MS * (2 ** min(max(0, m), 2)), RETRY_MAX_MS)

    def _retry_once(self) -> None:
        if not self._want_play:
            return
        self._retry_count += 1
        self._set_status_connecting()
        if self._reply is not None:
            self._abort_reply()        # 每 3 次失败彻底重建底层连接
        # ⛔ 抖动恢复要快：出过画面的链路 100ms 就重连（原来 400ms 是为
        #    "每 3 次失败彻底重建底层连接"留的余量，快速档不需要等这么久）。
        self._teardown_delay.start(100 if self._ever_frame else 400)

    # ---- 坐标换算：控件坐标 -> 归一化 0..1（letterbox 也要扣掉） ----
    def norm_xy(self, pos) -> tuple:
        W, H = self.width(), self.height()
        if W <= 0 or H <= 0:
            return (0.0, 0.0)
        u, v = pos.x() / W, pos.y() / H
        if self._aspect == "stretch" or self._frame is None:
            return (self._clamp(u), self._clamp(v))
        iw, ih = float(self._frame.width()), float(self._frame.height())
        if self._aspect == "fill":      # cover：反算被裁掉的源区域
            s_a, d_a = iw / ih, W / H
            if s_a > d_a:
                new_w = ih * d_a
                sx, sy, sw, sh = (iw - new_w) / 2.0, 0.0, new_w, ih
            else:
                new_h = iw / d_a
                sx, sy, sw, sh = 0.0, (ih - new_h) / 2.0, iw, new_h
            return (self._clamp((sx + u * sw) / iw),
                    self._clamp((sy + v * sh) / ih))
        s = min(W / iw, H / ih)         # fit：letterbox 居中区域
        cw, ch = iw * s, ih * s
        if cw <= 0 or ch <= 0:
            return (0.0, 0.0)
        return (self._clamp((pos.x() - (W - cw) / 2.0) / cw),
                self._clamp((pos.y() - (H - ch) / 2.0) / ch))

    @staticmethod
    def _clamp(v: float) -> float:
        return 0.0 if v < 0 else (1.0 if v > 1 else v)

    # ---- 合成光标（只有控制窗口用；墙上的格子不画） ----
    def set_cursor_mode(self, mode: str) -> None:
        mode = mode if mode in ("ghost", "arrow", "hidden") else "ghost"
        if mode == self._cursor_mode:
            return
        old = self._cursor_rect()
        self._cursor_mode = mode
        if mode == "arrow":
            self.unsetCursor()
            self._cursor_pos = None
        else:
            # 本机箭头藏掉：画面里看到的就是被控端自己的箭头；
            # ghost 再额外画一个跟随鼠标的合成箭头，否则一根指针都没有没法瞄准
            self.setCursor(Qt.BlankCursor)
            if self._cursor_pos is None:
                self._cursor_pos = self.rect().center()
        self.update(old)
        self.update(self._cursor_rect())

    def cursor_mode(self) -> str:
        return self._cursor_mode

    def _cursor_rect(self) -> QRect:
        if self._cursor_mode != "ghost" or self._cursor_pos is None:
            return QRect()
        return QRect(self._cursor_pos.x() - 2, self._cursor_pos.y() - 2, 22, 26)

    def _draw_ghost_cursor(self, p: QPainter) -> None:
        if self._cursor_mode != "ghost" or self._cursor_pos is None:
            return
        if not self._has_frame:
            return
        p.save()
        p.translate(QPointF(self._cursor_pos.x(), self._cursor_pos.y()))
        p.setPen(QPen(QColor(0, 0, 0, 210), 1.4))
        p.setBrush(QBrush(QColor(255, 255, 255, 235)))
        p.drawPolygon(_GHOST_ARROW)
        p.restore()

    # ---- 绘制 ----
    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if not self._has_frame or self._frame is None:
            p.fillRect(self.rect(), QColor("#0a0c14"))
            p.setPen(QColor("#5e6a7a"))
            msg = "No Image…"
            if self._want_play and self._status == "connecting":
                msg = "连接中…"
                # 握手超时的兜底提示（正常情况 CONNECT_TIMEOUT_SEC 就会转 error，
                # 这里只是防止状态机被别处改坏时又挂成"永远连接中"）。
                if (getattr(self, "_connecting_since", 0)
                        and time.time() - self._connecting_since > CONNECT_TIMEOUT_SEC):
                    p.setPen(QColor("#e57373"))
                    msg = "连不上 · 被控端没响应，自动重试中…"
            elif self._want_play and self._status == "error":
                p.setPen(QColor("#e57373"))
                # ⛔ 必须说清**该去做什么**：主机关机 / 被控端没运行 / 被代理劫持
                #    三种情况的处理方式完全不同，一律写"连不上"等于没说。
                msg = self._error_text()
            p.drawText(self.rect(), Qt.AlignCenter, msg)
            self._draw_ghost_cursor(p)
            self._paint_extra(p)
            self._paint_occupancy(p)
            return
        target = self.rect()
        p.fillRect(target, Qt.black)
        img = self._scaled_for(target)
        if img is not None:
            p.drawImage(self._scaled_top, img)
        # ⛔⛔ 陈旧画面：拿不到新帧了，这张只是最后一帧。
        #    压暗 + 角标，让"死连接"一眼可辨 —— 用户报过
        #    「没有被控端却还显示画面还显示绿色」。这里就是那个修复的落点。
        #    两种陈旧要分开说：断流(stale) vs 收不到新帧但连接还在(stalled)。
        if self._status == "stale" or self._stalled:
            p.fillRect(target, QColor(0, 0, 0, 150))
            p.setPen(QColor("#ff7043"))
            f = p.font()
            f.setBold(True)
            p.setFont(f)
            top = "画面已停止更新" if self._stalled else "连接已断开"
            p.drawText(target.adjusted(0, 0, 0, -26), Qt.AlignCenter, top)
            f.setBold(False)
            f.setPointSize(max(7, f.pointSize() - 2))
            p.setFont(f)
            p.setPen(QColor("#ffab91"))
            p.drawText(target.adjusted(0, 26, 0, 0), Qt.AlignCenter,
                       "显示的是最后一帧 · 正在重连…")
        self._draw_ghost_cursor(p)
        self._paint_extra(p)
        self._paint_occupancy(p)

    def _scaled_for(self, target: QRect) -> Optional[QImage]:
        """缩放结果缓存。

        ⛔ 不缓存的话：合成光标每动一下就 repaint 一次，每次 repaint 都要把
           1152×648 的帧重新 SmoothTransformation 缩放一遍（几 ms）。
           控制窗口里鼠标一动就重算，"拖动发飘"有一半是这个造成的。
        缓存键 = (帧序号, 目标宽高, 缩放模式)：新帧或窗口尺寸变化时才重算。
        """
        if self._frame is None:
            return None
        key = (self._frame_id, target.width(), target.height(), self._aspect)
        if self._scaled_key == key and self._scaled is not None:
            return self._scaled
        if self._aspect == "stretch":
            img = self._frame.scaled(target.size(), Qt.IgnoreAspectRatio,
                                     Qt.SmoothTransformation)
        elif self._aspect == "fill":        # cover：先裁再缩放，结果同样可缓存
            sw, sh = float(self._frame.width()), float(self._frame.height())
            dw, dh = float(target.width()), float(target.height())
            s_a, d_a = sw / sh, dw / dh
            if s_a > d_a:
                new_w = sh * d_a
                src = QRect(int((sw - new_w) / 2.0), 0, int(new_w), int(sh))
            else:
                new_h = sw / d_a
                src = QRect(0, int((sh - new_h) / 2.0), int(sw), int(new_h))
            img = self._frame.copy(src).scaled(
                target.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        else:                               # fit：contain，letterbox
            img = self._frame.scaled(target.size(), Qt.KeepAspectRatio,
                                     Qt.SmoothTransformation)
        c = target.center()
        self._scaled_top = type(c)(c.x() - img.width() // 2,
                                   c.y() - img.height() // 2)
        self._scaled, self._scaled_key = img, key
        return img

    def _paint_extra(self, p: QPainter) -> None:
        """子类叠加自己的东西（选中框等）。"""
        return

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self._update_hud()
        self.update()
