"""h264view —— 主控端「原画」视图：H.264 硬解 + QImage 渲染。

职责单一：连 /stream?codec=h264、解 NAL、NV12→RGB（worker 线程）、
QImage 绘制；键鼠事件按 RemoteView 同款语义转发给 InputSender。

⛔⛔ 为什么渲染不用 QOpenGLWidget：同进程「MF 解码线程 + GL 渲染」
   并发会整进程段错误（隔离复现：独立窗口 setData 大纹理正常、
   解码线程活跃即崩，崩溃点在 GL 数据上传/解码 drain，两边都出现）。
   MFSTARTUP_LITE 试图避开图形挂接，但 LITE 下解码器 drain 出的样本
   release 直接 access violation（0xc0000002）。综合结论：Qt GL 与
   MF 同进程当前不可并发 —— 渲染改走 CPU 转换 + QImage（成熟路径，
   JPEG 模式同款）。代价：NV12→RGB int16 优化版 ~30ms/帧（1080p），
   原画模式约 30fps。60fps 渲染待解（候选：D3D11 交换链 / PyAV /
   Qt 升级后再评）。
⛔ 解码器输出几何：stride=宽、**平面高度 16 对齐**（1080→1088）。
⛔ 线程绑定：解码器在 worker 线程创建与 feed（COM 户型一致性），
   UI 线程只收 frameReady 信号。
⛔ 本模块不 import agent/*；cwmf 在项目根（gui/mfdec.py 负责 path）。
"""

import http.client
import os
import sys
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse

import numpy as np
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from gui.mfdec import H264Decoder, parse_frames        # noqa: F401（H264Decoder 现由子进程用）

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _dbg(msg: str) -> None:
    """原画模式面包屑：写墙的崩溃日志（%TEMP%\\CameraWall_wall_crash.log）。

    2026-10-22 用户实测「选原画就闪退」但双端都复现不了（只在他们机器上崩），
    加这行是为了下次崩时能看出**走到哪一步**：连上没、头验没验、解码器建没建、
    出没出首帧。只记关键转折，不记每帧（IO 开销）。
    ⛔ 任何异常都必须吞掉：日志失败绝不能影响功能。
    """
    try:
        import os as _os
        p = _os.path.join(_os.environ.get("TEMP", "."),
                          "CameraWall_wall_crash.log")
        # ⛔ buffering=1（行缓冲）：默认全缓冲时进程被段错误打死，最后几条
        #    面包屑卡在用户态缓冲里全丢，崩溃点会被误判到更早的位置。
        with open(p, "a", encoding="utf-8", buffering=1) as f:
            f.write(f"[h264] {msg}\n")
    except Exception:
        pass


_MT_POOL = __import__("concurrent.futures", fromlist=["ThreadPoolExecutor"]).ThreadPoolExecutor(6)


def nv12_to_rgb(nv12: bytes, w: int, h: int) -> np.ndarray:
    """NV12 → RGB24（BT.601 全量程，int16 整数运算）。

    ⛔ 多线程分块：这台机器 numpy 大数组逐元素操作实测 ~100ms/帧
       （单线程），GIL 在大数组 ufunc 上释放、6 线程分块实测 ~53ms。
       块边界必须按**色度行**对齐（2 行 y 共享 1 行 uv）。
    ⛔ 系数与被控端 mfenc.HLSL 着色器逐个一致（BT.601 全量程）：
       int16 定点 dr=v*359>>8（1.402），db=u*454>>8（1.772），
       dg=-(u*88+v*183)>>8。
    """
    buf = np.frombuffer(nv12, np.uint8)
    ph = ((h + 15) // 16) * 16
    out = np.empty((h, w, 3), np.uint8)
    y = buf[:ph * w].reshape(ph, w)
    uv = buf[ph * w:ph * w * 3 // 2].reshape(ph // 2, w)
    nworkers = 6
    rows = max(2, (h // 2 // nworkers) * 2)     # 每块 y 行数（偶数对齐）
    nblocks = (h + rows - 1) // rows

    def work(i: int) -> None:
        r0 = i * rows
        r1 = min(h, r0 + rows)
        if r0 >= r1:
            return
        ys = y[r0:r1].astype(np.int16)
        uvs = uv[r0 // 2:(r1 + 1) // 2]
        u = np.repeat(np.repeat(uvs[:, 0::2], 2, 0), 2, 1)[:r1 - r0] \
            .astype(np.int16) - 128
        v = np.repeat(np.repeat(uvs[:, 1::2], 2, 0), 2, 1)[:r1 - r0] \
            .astype(np.int16) - 128
        o = out[r0:r1]
        o[..., 0] = np.clip(ys + ((v * 359) >> 8), 0, 255)
        o[..., 2] = np.clip(ys + ((u * 454) >> 8), 0, 255)
        o[..., 1] = np.clip(ys - ((u * 88 + v * 183) >> 8), 0, 255)

    for f in [_MT_POOL.submit(work, i) for i in range(nblocks)]:
        f.result()
    return out


class _H264Worker(QThread):
    """拉流 + 色彩转换线程；**解码在隔离子进程**（2026-10-23）。

    ⛔⛔ 为什么解码要拆出去：MF 解码 MFT 与墙进程的 Qt/其它线程并发不稳定
       —— UI 线程枚举 MFT 会整墙挂死（用户机器），工作线程建/喂解码器会
       C 级崩（本机 e2e + 用户 1918 会话）。子进程里崩/挂只杀自己，父进程
       收到 EOF → failed 信号 → 上层优雅回落 JPEG 模式。
    ⛔ run() 覆盖了 QThread 的事件循环，quit() 停不了阻塞中的
       resp.read() —— stop() 必须**主动关闭底层连接**让 read 抛异常
       自然退出（否则 wait() 挂满超时、线程泄漏）。
    """

    frameReady = Signal(QImage)                 # RGB24 已转换
    failed = Signal(str)

    def __init__(self, base: str, fps: int = 60, parent=None) -> None:
        super().__init__(parent)
        u = urlparse(base if "://" in base else "http://" + base)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 27610
        self.path = (u.path or "/stream") + f"?codec=h264&fps={fps}"
        self.token = ""
        try:
            q = parse_qs(u.query)
            if q.get("token"):
                self.token = q["token"][0]
        except Exception:
            pass
        self._stop = False
        self._conn: Optional[http.client.HTTPConnection] = None
        self._child = None                       # 解码子进程

    def stop(self) -> None:
        self._stop = True
        conn = self._conn
        if conn is not None:
            try:
                conn.close()          # 让阻塞中的 read 立刻抛异常
            except Exception:
                pass
        child = self._child
        if child is not None:
            try:
                child.kill()          # 解码子进程随停随杀，不留孤儿
            except Exception:
                pass

    # ---------------------------------------------------------- 子进程
    def _spawn_child(self, w: int, h: int):
        """起隔离子进程解码器。返回 (proc, ok, 握手行)。"""
        import struct as _struct
        import subprocess as _sp
        if getattr(sys, "frozen", False):
            args = [sys.executable, "--h264-decoder"]
        else:
            args = [sys.executable,
                    os.path.join(_ROOT, "gui", "h264dec_child.py")]
        p = _sp.Popen(args, stdin=_sp.PIPE, stdout=_sp.PIPE,
                      stderr=_sp.DEVNULL, bufsize=0)
        p.stdin.write(_struct.pack("<II", w, h))
        p.stdin.flush()
        line = p.stdout.readline().decode("utf-8", "replace")
        ok = '"ok": true' in line or '"ok":true' in line
        return p, ok, line.strip()

    @staticmethod
    def _read_exact(f, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            c = f.read(n - len(buf))
            if not c:
                return b""
            buf += c
        return buf

    def _child_feed(self, p, payload: bytes):
        """喂一个 NAL，读回 [(nv12, stride, plane_h, w, h)]。

        子进程死/管道断 → ConnectionError（父进程据此报"解码进程退出"）。
        """
        import struct as _struct
        p.stdin.write(_struct.pack("<I", len(payload)))
        p.stdin.write(payload)
        p.stdin.flush()
        cnt_b = self._read_exact(p.stdout, 4)
        if len(cnt_b) != 4:
            raise ConnectionError("解码进程退出")
        (cnt,) = _struct.unpack("<I", cnt_b)
        frames = []
        for _ in range(cnt):
            ln_b = self._read_exact(p.stdout, 4)
            if len(ln_b) != 4:
                raise ConnectionError("解码进程退出")
            (n,) = _struct.unpack("<I", ln_b)
            fb = self._read_exact(p.stdout, n)
            g = self._read_exact(p.stdout, 16)
            if len(fb) != n or len(g) != 16:
                raise ConnectionError("解码进程退出")
            st, ph, cw, ch = _struct.unpack("<IIII", g)
            frames.append((fb, st, ph, cw, ch))
        return frames

    def run(self) -> None:
        p = None
        buf = b""
        try:
            _dbg(f"worker run: connect {self.host}:{self.port} "
                 f"path={self.path} token={'Y' if self.token else 'N'}")
            conn = http.client.HTTPConnection(self.host, self.port,
                                              timeout=10)
            self._conn = conn
            headers = {}
            if self.token:
                headers["X-Token"] = self.token
            _dbg("worker run: sending request")
            conn.request("GET", self.path, headers=headers)
            _dbg("worker run: waiting response")
            resp = conn.getresponse()
            _dbg(f"worker 已连上 {self.host}:{self.port} status={resp.status}")
            if resp.status != 200:
                try:
                    body = resp.read(400).decode("utf-8", "replace")
                except Exception:
                    body = ""
                self.failed.emit(f"被控端拒绝 H.264（HTTP {resp.status}）"
                                 f"{body}")
                return
            # ⛔ 校验 Content-Type：旧版被控端的 /stream 无视 codec 参数
            #    直接回 MJPEG，不校验就会把 JPEG 字节当 H.264 解 → 0 帧
            #    → 永远停在「连接中…」且不报原因（静默卡死）。
            ct = (resp.getheader("Content-Type") or "")
            if "x-camerawall-h264" not in ct:
                hint = ("，疑似旧版被控端 exe，请更新" if "jpeg" in ct else "")
                self.failed.emit(
                    f"被控端不支持 H.264 原画（Content-Type={ct or '空'}）{hint}")
                return
            # ⛔ 从响应头拿被控端真实采集分辨率：解码子进程必须知道 W/H。
            vw = resp.getheader("X-Video-W")
            vh = resp.getheader("X-Video-H")
            try:
                w = int(vw) if vw else 0
                h = int(vh) if vh else 0
            except Exception:
                w = h = 0
            if not (w and h):
                self.failed.emit(
                    "被控端未返回视频分辨率（X-Video-W/H）——采集未就绪"
                    "或版本过旧，请稍后重试/更新被控端 exe")
                return
            _dbg(f"准备起解码子进程 w={w} h={h}")
            p, ok, info = self._spawn_child(w, h)
            self._child = p
            if not ok:
                self.failed.emit(f"解码进程启动失败：{info[:120]}")
                return
            _dbg(f"解码子进程就绪：{info[:80]}")
            while not self._stop:
                chunk = resp.read(65536)
                if not chunk:
                    if not self._stop:
                        self.failed.emit("流断开（被控端关闭了连接）")
                    return
                buf += chunk
                items, buf = parse_frames(buf)
                for flags, payload in items:
                    if flags & 0x02:
                        try:
                            import json
                            note = json.loads(payload.decode(
                                "utf-8", "replace")).get("note", "")
                        except Exception:
                            note = ""
                        self.failed.emit(f"被控端 H.264 编码器不可用{note}")
                        return
                    if not payload:
                        continue
                    for fb, st, ph, cw, ch in self._child_feed(p, payload):
                        # ⛔ 用子进程回传的 stride/真实高读 NV12
                        #    （stride==宽，无横向填充；高≠plane_h）。
                        rgb = nv12_to_rgb(fb, st, ch)
                        img = QImage(rgb.data, st, ch,
                                     st * 3, QImage.Format_RGB888)
                        self.frameReady.emit(img.copy())
        except ConnectionError:
            if not self._stop:
                self.failed.emit("解码进程意外退出（已回落，可重试）")
        except Exception as e:
            if not self._stop:
                self.failed.emit(f"{type(e).__name__}: {e}")
        finally:
            if p is not None:
                try:
                    p.kill()
                except Exception:
                    pass


class H264View(QWidget):
    """H.264 硬解画面 + 键鼠转发（RemoteView 的原画质孪生版）。

    ⛔ 必须提供 shutdown()：closeEvent 对 self.view 无差别调用，
       没有这个方法会在退出路径抛 AttributeError。
    """

    errorOccurred = Signal(str)
    frameChanged = Signal(int, int)
    mouseMoved = Signal(int, int)
    requestFullscreen = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setContextMenuPolicy(Qt.NoContextMenu)

        self._sender = None
        self._held: set = set()
        self._last_n = (0.5, 0.5)
        self._cursor_mode = "hidden"

        self._worker: Optional[_H264Worker] = None
        self._img: Optional[QImage] = None
        self._frames_in = 0
        self._bytes_in = 0
        self._status = "connecting"
        self._status_text = "连接中…"

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._status_lbl = QLabel(self)
        self._status_lbl.setStyleSheet(
            "color:white; background-color:rgba(0,0,0,150);"
            "padding:6px 10px; border-radius:4px;")
        lay.addWidget(self._status_lbl)
        self._set_status("connecting", "连接中…")

    # ---------------------------------------------------------- 状态
    def _set_status(self, kind: str, text: str) -> None:
        self._status = kind
        self._status_text = text
        if kind == "ok":
            self._status_lbl.hide()
        else:
            self._status_lbl.setText(text)
            self._status_lbl.show()
            self._status_lbl.adjustSize()

    # ---------------------------------------------------------- 连接
    def start(self, base: str, fps: int = 60) -> None:
        self.stop()
        self._set_status("connecting", "连接中…")
        self._worker = _H264Worker(base, fps, self)
        self._worker.frameReady.connect(self._on_frame)
        self._worker.failed.connect(self._on_fail)
        self._worker.start()

    def stop(self) -> None:
        w, self._worker = self._worker, None
        if w is not None:
            w.stop()
            try:
                w.wait(2000)
            except Exception:
                pass

    def shutdown(self) -> None:
        """closeEvent 与 shutdown_all_views 的销毁接口（与 MjpegView 同名）。"""
        self.stop()

    def _on_frame(self, img: QImage) -> None:
        self._img = img
        if self._frames_in == 0:
            _dbg("首帧渲染成功：%dx%d" % (img.width(), img.height()))
        self._frames_in += 1
        self._bytes_in += img.sizeInBytes()
        if self._status != "ok":
            self._set_status("ok", "")
            self.frameChanged.emit(img.width(), img.height())
        self.update()

    def _on_fail(self, why: str) -> None:
        self._set_status("error", f"原画模式不可用：{why}")
        self.errorOccurred.emit(why)

    # ---------------------------------------------------------- 绘制
    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.black)
        if self._img is not None:
            p.drawImage(self.rect(), self._img)
        p.end()

    # ---------------------------------------------------------- 输入转发
    def attach(self, sender, cursor_mode: str = "ghost") -> None:
        self._sender = sender
        sig = getattr(sender, "error", None)
        if sig is not None:
            sig.connect(self.errorOccurred.emit)
        self.set_cursor_mode(cursor_mode)

    def detach(self) -> None:
        if self._sender is not None:
            self._sender.release_all()
            self._sender = None
        self._held.clear()

    def send(self, op: dict) -> None:
        if self._sender is not None:
            self._sender.send(op)

    def send_hotkey(self, keys: list) -> None:
        if self._sender is not None and keys:
            self._sender.send({"op": "hotkey", "keys": list(keys)})

    def release_all(self) -> None:
        if self._sender is not None:
            self._sender.release_all()
        self._held.clear()

    def release_buttons(self) -> None:
        if self._sender is None or not self._held:
            return
        x, y = self._last_n
        for name in list(self._held):
            self._sender.send({"op": "up", "button": name, "x": x, "y": y})
        self._held.clear()

    def set_cursor_mode(self, mode: str) -> None:
        self._cursor_mode = mode
        if mode == "hidden":
            self.setCursor(Qt.BlankCursor)
        else:
            self.unsetCursor()

    def norm_xy(self, pos) -> tuple:
        w = max(1, self.width())
        h = max(1, self.height())
        return (min(1.0, max(0.0, pos.x() / w)),
                min(1.0, max(0.0, pos.y() / h)))

    @staticmethod
    def _btn_name(btn) -> str:
        if btn == Qt.MouseButton.RightButton:
            return "right"
        if btn == Qt.MouseButton.MiddleButton:
            return "middle"
        if btn == Qt.MouseButton.XButton1:
            return "x1"
        if btn == Qt.MouseButton.XButton2:
            return "x2"
        return "left"

    def mousePressEvent(self, ev) -> None:
        if self._sender is None:
            super().mousePressEvent(ev)
            return
        x, y = self.norm_xy(ev.position())
        self._last_n = (x, y)
        name = self._btn_name(ev.button())
        self._held.add(name)
        self._sender.send({"op": "down", "button": name, "x": x, "y": y})
        ev.accept()

    def mouseReleaseEvent(self, ev) -> None:
        if self._sender is None:
            super().mouseReleaseEvent(ev)
            return
        x, y = self.norm_xy(ev.position())
        self._last_n = (x, y)
        name = self._btn_name(ev.button())
        self._held.discard(name)
        self._sender.send({"op": "up", "button": name, "x": x, "y": y})
        ev.accept()

    def mouseMoveEvent(self, ev) -> None:
        if self._sender is None:
            super().mouseMoveEvent(ev)
            return
        x, y = self.norm_xy(ev.position())
        self._last_n = (x, y)
        self._sender.send({"op": "move", "x": x, "y": y})
        pt = ev.position().toPoint()
        self.mouseMoved.emit(pt.x(), pt.y())
        ev.accept()

    def wheelEvent(self, ev) -> None:
        if self._sender is None:
            super().wheelEvent(ev)
            return
        x, y = self.norm_xy(ev.position())
        d = ev.angleDelta()
        dy = max(-5, min(5, round(d.y() / 120.0))) if d.y() else 0
        dx = max(-5, min(5, round(d.x() / 120.0))) if d.x() else 0
        if not dy and not dx:
            dy = 1 if d.y() > 0 else -1
        self._sender.send({"op": "scroll", "dy": dy, "dx": dx, "x": x, "y": y})
        ev.accept()

    def mouseDoubleClickEvent(self, ev) -> None:
        if self._sender is None:
            super().mouseDoubleClickEvent(ev)
            return
        x, y = self.norm_xy(ev.position())
        name = self._btn_name(ev.button())
        self._sender.send({"op": "down", "button": name, "x": x, "y": y})
        self._sender.send({"op": "up", "button": name, "x": x, "y": y})
        ev.accept()

    def leaveEvent(self, ev) -> None:
        self.release_buttons()
        super().leaveEvent(ev)

    def contextMenuEvent(self, ev) -> None:
        ev.accept()                      # 右键归被控端
