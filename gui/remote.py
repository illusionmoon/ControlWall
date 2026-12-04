# -*- coding: utf-8 -*-
"""RemoteWindow —— 一台被控机一个独立窗口，窗口里完全控制（2026-10-04 新增）。

为什么单独开窗口（而不是在屏幕墙的格子里控制）
---------------------------------------------
在墙里接管要处理一堆边界情况：焦点页搬移、网格占位符、菜单栏要藏、
⛶ 按钮要藏、自动轮换会把人踢出去、右键菜单两端都弹、窗口失活要松键……
用户一句话点破：「不要在墙里控制，太难做了。需要控制其中一个就打开额外的窗口。」

独立窗口的好处：它就是个普通顶层窗口，焦点/全屏/键盘钩子/光标都是它自己的，
不用跟屏幕墙抢。屏幕墙退化成「只看 + 发命令」。

键鼠约定（写死在这里，不跟墙打架）—— **完全控制**
--------------------------------------------------
用户原话：「控制的时候是完全控制，就像 UU 远程控制一样」「按 Esc 应该是给被控端的
命令，怎么就退出来了，这是命令逻辑问题」。

照 LanRemote(`client/ui/video_window.py:84-97`，注释明写"ESC 100% 转发被控端，
退出全屏统一 F11（Parsec/RustDesk 同习惯）") 与 RustDesk（顶部悬浮工具栏收尾一个
红色断开按钮，RemotePage 里根本没有 Esc 处理）的约定：

* **一切键盘归被控端** —— 包括 ``Esc``、``Alt+F4``、``Win``、``Alt+Tab``。
  被控端收到的就是你在本地机器上会按到的那个键，不多不少。
* 主控端本机只留三个，且**全部是组合键/功能键**，不会跟被控端的正常操作撞车：
  - ``F11``        本机全屏切换
  - ``Ctrl+Alt+Q`` **断开控制**（紧急出口）
  - ``Ctrl+Alt+Del`` 安全桌面，SendInput 注入不了，只能留给本机
* 退出控制的三条路（不会占用被控端任何一个键）：
  ① 工具栏「断开」  ② ``Ctrl+Alt+Q``  ③ 窗口右上角 ×
* 鼠标：移动/左键/右键/中键/滚轮/双击全部发给被控端；主控端不弹右键菜单。
* 关闭窗口：先给被控端发 release_all（松掉所有键和鼠标键），再断流、卸钩子。

Win/Alt+Tab 这类系统热键靠 `gui/kbhook.py` 的低级钩子在上桌面前截走，
只在本窗口**处于激活状态**时挂；一失活立刻卸（否则本机打字会被灌进被控端）。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sys
import time
from typing import Optional

from PySide6.QtCore import QEvent, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QKeyEvent
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog,
                               QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem,
                               QMainWindow, QMenu, QMessageBox,
                               QProgressDialog, QPushButton, QSizePolicy,
                               QToolBar, QVBoxLayout, QWidget)

from .input import InputSender, qt_key_name, send_once, client_name
from .view import MjpegView

# 「原画」：H.264 硬编硬解 + QImage 渲染（组件缺失时菜单自动隐藏）
try:
    from .h264view import H264View
    from .mfdec import h264_supported as _h264_supported
    _H264_OK = True
except Exception:                              # pragma: no cover
    H264View = None
    _H264_OK = False

    def _h264_supported() -> bool:
        return False

try:
    if sys.platform != "win32":
        raise ImportError("kbhook: windows only")
    from .kbhook import KeyboardHook, foreground_hwnd
    _KBHOOK_OK = True
except Exception:                                     # pragma: no cover
    KeyboardHook = None                               # type: ignore
    _KBHOOK_OK = False

    def foreground_hwnd() -> int:                     # type: ignore[misc]
        return 0          # 非 Windows：钩子根本不会装，回调不会被调到

# Qt.KeyboardModifier 的位值（PySide6 enum 不能直接 int()，用常量最稳）
_M_SHIFT, _M_CTRL, _M_ALT, _M_META = 0x02000000, 0x04000000, 0x08000000, 0x10000000

# 画质档位：JPEG 质量（采集端每帧编码参数，POST /config 立即生效，不用重连）
_QUALITY_LEVELS = (("流畅", 60), ("均衡", 75), ("高清", 85), ("极清", 95))
_DEFAULT_QUALITY = 85


def _dbg(msg: str) -> None:
    """控制窗面包屑：写墙的崩溃日志（%TEMP%\\CameraWall_wall_crash.log）。

    2026-10-23 用户实测「切画质未响应退出」：日志停在 exec 后一片空白
    （挂死无 faulthandler 事件）。这里记录画质/流畅度/原画切换的进入与
    离开，配合 wall_main 的 UI 卡死看门狗（[hang] 全线程栈转储），
    能看出卡在哪个槽里。
    ⛔ 行缓冲 + 任何异常吞掉：日志失败绝不能影响功能。
    """
    try:
        import os as _os
        p = _os.path.join(_os.environ.get("TEMP", "."),
                          "CameraWall_wall_crash.log")
        with open(p, "a", encoding="utf-8", buffering=1) as f:
            f.write(f"[remote] {msg}\n")
    except Exception:
        pass


def _no_proxy_opener():
    """局域网直连的 urllib opener（系统代理 sing-box 会劫持 192.168.x.x）。"""
    import urllib.request as ureq
    opener = ureq.build_opener(ureq.ProxyHandler({}))
    return opener


# 关窗时还没跑完的工作线程暂存于此：QThread 对象若随窗口销毁而仍在运行会直接
# abort（"QThread: Destroyed while thread is still running"）。摘除父对象并托管
# 引用，让它们各自跑完（不卡 UI），跑完自动从集合移除。
_ORPHAN_THREADS: set = set()


def _release_thread(t: QThread, wait_ms: int = 250) -> None:
    """关窗时释放一个工作线程：先请停 → 给一小段落地时间 → 没退就托管，绝不卡 UI。

    ⛔⛔ 2026-10-09 修「退出更卡」：原来 closeEvent 里对每个线程 wait(1000~5000)
    串行等，被控端失联时这些线程都卡在 socket connect 上（1.5~5s 超时），
    最坏把 UI 冻 11 秒。现在统一「短等 + 托管」，窗口立刻关掉，线程在后台自己
    走完（它们都有超时，不会永久残留）。
    """
    try:
        t.stop()
    except Exception:
        pass
    try:
        if t.isRunning() and not t.wait(wait_ms):
            try:
                t.setParent(None)
            except Exception:
                pass
            _ORPHAN_THREADS.add(t)
            try:
                t.finished.connect(lambda tt=t: _ORPHAN_THREADS.discard(tt))
            except Exception:
                pass
    except RuntimeError:
        pass                     # 线程已被 C++ 侧销毁


class _AudioPlayer(QThread):
    """拉被控端 /audio（PCM16 chunked）并用 PortAudio 播放。

    全程在子线程：网络读 + 扬声器写都是阻塞调用，绝不进 UI 线程。
    被控端无声时也会推静音心跳（20ms 一块），所以 read 不会永久卡死。
    """

    error = Signal(str)

    def __init__(self, url: str, parent=None) -> None:
        super().__init__(parent)
        self._url = url
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:                 # pragma: no cover - 线程体
        try:
            resp = _no_proxy_opener().open(self._url, timeout=5)
        except Exception as e:
            if not self._stop:
                self.error.emit(f"连不上被控端声音流：{e}")
            return
        rate = int(resp.headers.get("X-Sample-Rate", "48000") or 48000)
        ch = int(resp.headers.get("X-Channels", "2") or 2)
        try:
            import pyaudiowpatch as pyaudio
        except Exception as e:
            self.error.emit(f"主控端缺音频库 pyaudiowpatch：{e}")
            return
        pa = pyaudio.PyAudio()
        try:
            out = pa.open(format=pyaudio.paInt16, channels=ch, rate=rate,
                          output=True, frames_per_buffer=960)
            while not self._stop:
                data = resp.read(960 * ch * 2)      # 一个 20ms 块（chunked 自动解码）
                if not data:
                    break
                try:
                    out.write(data)
                except Exception:
                    break
            try:
                out.stop_stream()
                out.close()
            except Exception:
                pass
        except Exception as e:
            if not self._stop:
                self.error.emit(f"声音播放出错：{e}")
        finally:
            pa.terminate()
            try:
                resp.close()
            except Exception:
                pass


def _fmt_size(n: float) -> str:
    """字节数→人类可读（进度条与状态栏共用）。

    ⛔ **只用于字节数**。百分比是 0~100 的无量纲值，走这个函数会
    走零值分支拿到 "12 B" —— 拼进文案就是 `12 B%`。
    0 字节本身也不是"0 B"：0 应显示"0 字节"，"0 B"在中文语境里读着别扭。
    """
    n = float(n)
    if n < 1024:
        return "0 字节" if n == 0 else f"{n:.0f} B"
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} GB"


def _fmt_pct(done: int, total: int) -> str:
    """完成百分比（0~100，整数；total 非法时按 0 算）。"""
    if total <= 0:
        return "0%"
    return f"{min(100, int(done * 100 / total))}%"


class _FileUploader(QThread):
    """把本地文件 POST 到被控端 /file?name=…（存到被控端桌面，同名自动加 (1)）。

    ⛔ `__init__` **必须**设 `self._stop = False`。`run()` 第一句就读它，
    漏掉会 AttributeError → 线程秒退 → 进度回调一次不发、文件只发个
    头就断、用户看到"进度条不动 + 弹发送失败"，
    而被控端还留了个 0 字节文件（它只校验 HTTP 收没收到，不校验内容）。
    这类 bug 不抛到 UI，只在 except 里变成一条错误消息。

    ⛔ 进度信号是**跨线程**的：不能在里面碰任何 Qt 控件，
    只 emit 原始字节数，让 UI 线程自己换算成百分比。
    """

    progress = Signal(int, int)          # (已发字节, 总字节)
    done = Signal(bool, str)             # (成功?, 描述)

    def __init__(self, base: str, token: str, path: str,
                 parent=None) -> None:
        super().__init__(parent)
        self._base, self._token, self._path = base, token, path
        self._stop = False                # 见上方⛔，不能漏

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        from urllib.parse import urlparse
        try:
            size = os.path.getsize(self._path)
            if size <= 0:
                self.done.emit(False, "文件是空的")
                return
            u = urlparse(self._base if "://" in self._base
                         else "http://" + self._base)
            conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                              u.port or 27610, timeout=30)
            try:
                conn.request("POST", f"/file?name={os.path.basename(self._path)}",
                             headers={"Content-Type": "application/octet-stream",
                                      "Content-Length": str(size),
                                      "Connection": "close"})
                sent = 0
                with open(self._path, "rb") as f:
                    while not self._stop and sent < size:
                        b = f.read(262144)        # 256KB：兼顾进度平滑与系统调用开销
                        if not b:
                            break
                        conn.send(b)
                        sent += len(b)
                        self.progress.emit(sent, size)
                if self._stop:
                    # 取消：主动断开，别让被控端干等把 0 字节文件留在桌面
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self.done.emit(False, "已取消")
                    return
                if sent < size:
                    self.done.emit(False, f"只发出 {sent}/{size} 字节，连接中断")
                    return
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", "replace")
                # ⛔ 状态码 200 不等于成功：被控端把异常包成 {"error": ...} 也返回 200
                ok = resp.status < 400
                if ok:
                    try:
                        obj = json.loads(body or "{}")
                        if isinstance(obj, dict) and obj.get("error"):
                            ok = False
                        elif isinstance(obj, dict) and obj.get("size") is not None \
                                and int(obj["size"]) != size:
                            ok = False
                            body = json.dumps(
                                {"error": f"被控端只收到 {obj['size']}/{size} 字节"})
                    except Exception:
                        pass
                self.done.emit(ok, body)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception as e:
            self.done.emit(False, str(e))

    def stop(self) -> None:
        self._stop = True


class _ListWorker(QThread):
    """GET /file/list —— 目录列表在**线程里**拉（⛔ UI 线程绝不发同步 HTTP）。

    被控端失联时这个 GET 要等满 timeout；放 UI 线程，用户每点一层
    目录界面就僵一次 —— 这条铁律在本文件里已经因剪贴板/截图踩过三轮。
    """

    done = Signal(int, str)              # (HTTP 状态, 原始 body)

    def __init__(self, base: str, token: str, path: str, parent=None) -> None:
        super().__init__(parent)
        self._base, self._token, self._path = base, token, path

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        from urllib.parse import quote, urlparse
        try:
            u = urlparse(self._base if "://" in self._base
                         else "http://" + self._base)
            qs = f"path={quote(self._path)}"
            if self._token:
                qs += f"&token={quote(self._token)}"
            conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                              u.port or 27610, timeout=3.0)
            try:
                conn.request("GET", f"/file/list?{qs}",
                             headers={"Connection": "close"})
                resp = conn.getresponse()
                self.done.emit(resp.status, resp.read().decode("utf-8",
                                                               "replace"))
            finally:
                conn.close()
        except Exception as e:
            self.done.emit(0, json.dumps({"error": str(e)}))


class _FileDownloader(QThread):
    """从被控端 GET /file/get 下载一个文件到本机。

    ⛔ 完整性必须自己核：写完后拿 Content-Length 对账，不一致 →
       删掉半截文件 + 报错（与上传方向的端到端校验对称）。不核对的话
       连接中断会静默变成一个"看起来成功"的坏文件，用户拿去打开
       才发现打不开 —— 比报错恶劣得多。
    ⛔ `__init__` 必须设 `self._stop = False`（同 _FileUploader 的坑）。
    """

    progress = Signal(int, int)          # (已收字节, 总字节)
    done = Signal(bool, str)             # (成功?, 描述)

    def __init__(self, base: str, token: str, remote_path: str,
                 local_path: str, parent=None) -> None:
        super().__init__(parent)
        self._base, self._token = base, token
        self._remote, self._local = remote_path, local_path
        self._stop = False                # 见上方⛔，不能漏

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        from urllib.parse import quote, urlparse
        try:
            u = urlparse(self._base if "://" in self._base
                         else "http://" + self._base)
            qs = f"path={quote(self._remote)}"
            if self._token:
                qs += f"&token={quote(self._token)}"
            conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                              u.port or 27610, timeout=15)
            try:
                conn.request("GET", f"/file/get?{qs}",
                             headers={"Connection": "close"})
                resp = conn.getresponse()
                if resp.status != 200:
                    body = resp.read().decode("utf-8", "replace")
                    try:
                        body = json.loads(body or "{}").get("error", body)
                    except Exception:
                        pass
                    self.done.emit(False, body or f"HTTP {resp.status}")
                    return
                total = int(resp.getheader("Content-Length") or 0)
                written = 0
                with open(self._local, "wb") as f:
                    while not self._stop:
                        b = resp.read(262144)
                        if not b:
                            break
                        f.write(b)
                        written += len(b)
                        self.progress.emit(written, total)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            if self._stop:
                self._cleanup()
                self.done.emit(False, "已取消")
                return
            if total > 0 and written != total:
                self._cleanup()
                self.done.emit(False, f"只收到 {written}/{total} 字节，连接中断")
                return
            if total <= 0 and written <= 0:
                self._cleanup()
                self.done.emit(False, "收到 0 字节（被控端文件读不出来？）")
                return
            self.done.emit(True, json.dumps({"path": self._local,
                                             "size": written}))
        except Exception as e:
            self._cleanup()
            self.done.emit(False, str(e))

    def _cleanup(self) -> None:
        """删掉半截文件 —— 宁可报错，也不能留下一个 0 字节假文件。"""
        try:
            os.remove(self._local)
        except OSError:
            pass

    def stop(self) -> None:
        self._stop = True


class _FetchDialog(QDialog):
    """迷你文件浏览器：从被控端挑一个文件下载到本机。

    ⛔ 每次刷新目录都必须走 _ListWorker 线程 —— 见它的类注释。
    ⛔ 模态对话框 + 同步等待 = 自动化死锁：进度/刷新一律异步回调。
    """

    def __init__(self, base: str, token: str, parent=None) -> None:
        super().__init__(parent)
        self._base, self._token = base, token
        self._worker: Optional[_ListWorker] = None
        self.chosen = ""                  # 选中的远端文件（唯一出参）
        self._cwd = ""

        self.setWindowTitle("从被控端取文件")
        self.resize(560, 440)
        v = QVBoxLayout(self)
        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("被控端路径，如 C:\\Users\\xx\\Desktop")
        self.path_edit.returnPressed.connect(self._goto_edit)
        btn_up = QPushButton("上一级")
        btn_up.clicked.connect(self._up)
        btn_go = QPushButton("转到")
        btn_go.clicked.connect(self._goto_edit)
        row.addWidget(self.path_edit, 1)
        row.addWidget(btn_up)
        row.addWidget(btn_go)
        v.addLayout(row)

        self.listw = QListWidget()
        self.listw.itemDoubleClicked.connect(self._open_item)
        self.listw.itemSelectionChanged.connect(self._sel_changed)
        v.addWidget(self.listw, 1)

        row2 = QHBoxLayout()
        self.info = QLabel("选择要下载的文件")
        btn_dl = QPushButton("下载…")
        btn_dl.clicked.connect(self._accept_file)
        self.btn_dl = btn_dl
        btn_dl.setEnabled(False)
        row2.addWidget(self.info, 1)
        row2.addWidget(btn_dl)
        v.addLayout(row2)

        self._goto("")                    # 先列盘符

    # ---- 导航 ----
    def _goto_edit(self) -> None:
        self._goto(self.path_edit.text().strip())

    def _up(self) -> None:
        if not self._cwd:
            return
        p = os.path.dirname(self._cwd.rstrip("\\/"))
        self._goto(p or "")               # 到根了就回盘符列表

    def _goto(self, path: str) -> None:
        if self._worker is not None and self._worker.isRunning():
            return                        # 上一发还没回来：防手抖连点
        self.info.setText("读取中…")
        self.listw.setEnabled(False)
        w = _ListWorker(self._base, self._token, path, self)
        w.done.connect(lambda st, body, ww=w: self._on_list(st, body, ww))
        self._worker = w
        w.start()

    def _on_list(self, status: int, body: str, w: _ListWorker) -> None:
        w.deleteLater()
        if self._worker is w:
            self._worker = None
        self.listw.setEnabled(True)
        if status != 200:
            try:
                err = json.loads(body or "{}").get("error", body)
            except Exception:
                err = body or f"HTTP {status}"
            self.info.setText(f"读不了：{err}" if status else
                              f"连不上被控端：{err}")
            return
        try:
            obj = json.loads(body or "{}")
        except Exception:
            self.info.setText("被控端返回了看不懂的内容")
            return
        if obj.get("file"):
            # 手输了一个文件路径：把它当唯一候选
            self._cwd = os.path.dirname(obj.get("path", "")) or self._cwd
            self.path_edit.setText(self._cwd)
            self.listw.clear()
            it = QListWidgetItem(os.path.basename(obj["path"]))
            it.setData(Qt.UserRole, obj["path"])
            it.setData(Qt.UserRole + 1, int(obj.get("size", 0)))
            self.listw.addItem(it)
            it.setSelected(True)
            self._sel_changed()
            return
        self._cwd = obj.get("path", "") or ""
        self.path_edit.setText(self._cwd)
        self.listw.clear()
        if self._cwd:
            it = QListWidgetItem("..")
            it.setData(Qt.UserRole, "__up__")
            self.listw.addItem(it)
        for e in obj.get("entries", []):
            name = e.get("name", "")
            if e.get("dir"):
                it = QListWidgetItem("📁 " + name)
            else:
                it = QListWidgetItem(
                    f"📄 {_fmt_size(int(e.get('size', 0)))}  {name}")
            it.setData(Qt.UserRole, name)
            it.setData(Qt.UserRole + 1, int(e.get("size", 0)))
            self.listw.addItem(it)
        self.info.setText(self._cwd or "选择盘符")

    def _open_item(self, it: QListWidgetItem) -> None:
        name = it.data(Qt.UserRole)
        if name == "__up__":
            self._up()
            return
        if self._cwd:
            p = self._cwd + name if self._cwd.endswith(":") \
                else os.path.join(self._cwd, name)
        else:
            p = name
        if it.text().startswith("📁"):
            self._goto(p)
        else:
            self.path_edit.setText(p)
            self.chosen = p
            self.accept()

    def _sel_changed(self) -> None:
        its = self.listw.selectedItems()
        ok = bool(its) and not its[0].text().startswith("📁") \
            and its[0].data(Qt.UserRole) != "__up__"
        self.btn_dl.setEnabled(ok)
        if ok:
            role = its[0].data(Qt.UserRole)
            if self._cwd and self._cwd.endswith(":"):
                p = self._cwd + role
            elif self._cwd:
                p = os.path.join(self._cwd, role)
            else:
                p = role
            self.chosen = p
            size = int(its[0].data(Qt.UserRole + 1) or 0)
            self.info.setText(f"已选：{p}（{_fmt_size(size)}）")

    def _accept_file(self) -> None:
        # 「下载…」按钮：优先用列表选中项；列表空（手输路径）就用输入框
        p = self.chosen or self.path_edit.text().strip()
        if p:
            self.chosen = p
            self.accept()


class _ClipWorker(QThread):
    """每 1.5 秒拉一次被控端剪贴板（同步回本机）。

    ⛔ 必须在线程里做：被控端没响应时 GET 会卡满 timeout，放主线程就是界面卡死。

    ⛔ 为什么要带图片：只读 CF_UNICODETEXT 时，被控端复制一张图
    GetClipboardData 返回 NULL → 主控端拿到空串 → 用户看到的现象就是
    "图片永远复制不过来"，且没有任何报错。图片走 CF_DIB / 注册格式 PNG。
    """

    got = Signal(str, str, str)            # (text, image_png_b64, image_sha)
    files = Signal(list)                   # 被控端剪贴板里的文件路径清单

    def __init__(self, base: str, parent=None) -> None:
        super().__init__(parent)
        self._base = base
        self._stop = False
        self._last_files: list = []       # 上次报过的文件清单（变了才再报）

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        from urllib.parse import urlparse
        u = urlparse(self._base if "://" in self._base else "http://" + self._base)
        host, port = u.hostname or "127.0.0.1", u.port or 27610
        while not self._stop:
            text = ""
            img_b64 = ""
            img_sha = ""
            files: list = []
            try:
                conn = http.client.HTTPConnection(host, port, timeout=1.5)
                try:
                    conn.request("GET", "/clipboard")
                    resp = conn.getresponse()
                    if resp.status == 200:
                        obj = json.loads(resp.read().decode("utf-8", "replace"))
                        text = str(obj.get("text", "") or "")
                        img_b64 = str(obj.get("image_png_b64", "") or "")
                        img_sha = str(obj.get("image_sha", "") or "")
                        # ⛔ 老版被控端没有 files 字段：get 默认空列表，
                        #    千万别 .get("files") 当必填（会 KeyError 静默断同步）。
                        files = [str(x) for x in (obj.get("files") or []) if x]
                finally:
                    conn.close()
            except Exception:
                text, img_b64, img_sha, files = "", "", "", []
            if text or img_b64:
                self.got.emit(text, img_b64, img_sha)
            # ⛔ 文件清单**变了才发**：轮询 1.5s 一次，同一批文件反复 emit
            #    会把状态栏刷成一噪音；被控端清了剪贴板（复制了新内容）要清账，
            #    否则复制第二个文件时清单"没变"就永远不提示了。
            if files and files != self._last_files:
                self._last_files = files
                self.files.emit(files)
            elif not files and self._last_files:
                self._last_files = []
            for _ in range(15):            # 1.5s，切成小片便于快速退出
                if self._stop:
                    break
                time.sleep(0.1)


class _ClipPusher(QThread):
    """把本机剪贴板内容异步推给被控端。

    ⛔⛔ 为什么图片必须走线程：`_on_local_clip` 是 Qt 的 dataChanged
    回调，跑在 **UI 线程**。文本只有几 KB，同步 POST 无所谓；图片动辄
    几百 KB（截图 1~3MB），在 UI 线程同步发请求会让整个控制窗口卡住
    3 秒（timeout），表现就是"复制一张图之后界面僵住"。
    而且它还和 agent 侧抢剪贴板锁 —— 被控端正等本机放开剪贴板才能写。
    """

    done = Signal(bool, str)             # (成功, 说明文字)

    def __init__(self, base: str, token: str, payload: dict, parent=None) -> None:
        super().__init__(parent)
        self._base = base
        self._token = str(token or "")
        self._payload = payload

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        from urllib.parse import urlparse
        try:
            obj = dict(self._payload)
            if self._token:
                obj["token"] = self._token
            body = json.dumps(obj).encode("utf-8")
            u = urlparse(self._base if "://" in self._base
                         else "http://" + self._base)
            conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                              u.port or 27610, timeout=5.0)
            try:
                conn.request("POST", "/clipboard", body=body,
                             headers={"Content-Type": "application/json",
                                      "Connection": "close"})
                resp = conn.getresponse()
                raw = resp.read()
            finally:
                conn.close()
            if resp.status >= 400:
                self.done.emit(False, f"被控端拒绝（HTTP {resp.status}）")
                return
            try:
                if json.loads(raw.decode("utf-8", "replace")).get("ok") is False:
                    self.done.emit(False, "被控端拒绝了这次剪贴板写入")
                    return
            except Exception:
                pass
            self.done.emit(True, "")
        except Exception as e:
            self.done.emit(False, str(e))


class _PingWorker(QThread):
    """每 2 秒 GET /status 测一次指令 RTT（HUD 显示用）。"""

    rtt = Signal(float)                  # 毫秒；-1 = 失联
    controlCount = Signal(int)           # 正在控制这台被控端的主控数（含自己）
    controlInfo = Signal(object)         # {"n":.., "names":[..]} 真实控制者（按指令判）

    def __init__(self, base: str, parent=None) -> None:
        super().__init__(parent)
        self._base = base
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        import json as _json
        from urllib.parse import urlparse
        u = urlparse(self._base if "://" in self._base else "http://" + self._base)
        host, port = u.hostname or "127.0.0.1", u.port or 27610
        while not self._stop:
            t0 = time.perf_counter()
            ms = -1.0
            try:
                conn = http.client.HTTPConnection(host, port, timeout=2)
                try:
                    conn.request("GET", "/status")
                    body = conn.getresponse().read()
                    ms = (time.perf_counter() - t0) * 1000
                    # 顺带解析控制者数量（多主控争抢提示用）
                    try:
                        st = _json.loads(body.decode("utf-8") or "{}")
                        # ⛔ 真正的控制者看 controls（按「发过输入指令」判），
                        #    不是 peers.control 那个按帧率猜的标签 —— 后者在
                        #    两个控制窗都被拥塞降档时会掉成 0，提示就消失了。
                        ctl = st.get("controls") or {}
                        n_ctrl = int(ctl.get("n", 0)
                                     or (st.get("peers") or {}).get("control", 0)
                                     or 0)
                        self.controlCount.emit(n_ctrl)
                        # ⛔ 只有新被控端才有 controls 字段。老被控端发不出名单，
                        #    就继续走 controlCount 的老提示；有的就只发这一条，
                        #    免得同一件事被"数量"和"名单"两套 UI 各喊一遍。
                        if "controls" in st:
                            self.controlInfo.emit(
                                {"n": n_ctrl,
                                 "names": list(ctl.get("names") or [])})
                    except Exception:
                        pass
                finally:
                    conn.close()
            except Exception:
                ms = -1.0
            self.rtt.emit(ms)
            for _ in range(20):
                if self._stop:
                    return
                time.sleep(0.1)


class _HttpCall(QThread):
    """单次 HTTP 请求（GET/POST），结果回 UI 线程。

    ⛔ UI 线程里**绝不能**同步发请求：被控端不响应时会卡满 timeout，
    窗口整个冻住。`pull_clipboard` / `save_snapshot` / `set_quality`
    以前都是同步的 —— 被控端忙或失联时点一下就卡 3~5 秒。
    同步的 `_request` 只留给**本来就在后台线程里**的调用方。
    """

    done = Signal(int, bytes)            # (status, body)；status 0 = 网络错误

    def __init__(self, base: str, method: str, path: str, body: bytes = b"",
                 ctype: str = "application/json", timeout: float = 3.0,
                 parent=None) -> None:
        super().__init__(parent)
        self._base = base
        self._method = method
        self._path = path
        self._body = body
        self._ctype = ctype
        self._timeout = timeout

    def run(self) -> None:                 # pragma: no cover - 线程体
        import http.client
        from urllib.parse import urlparse
        try:
            u = urlparse(self._base if "://" in self._base
                         else "http://" + self._base)
            conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                              u.port or 27610,
                                              timeout=self._timeout)
            try:
                conn.request(self._method, self._path,
                             body=self._body or None,
                             headers={"Content-Type": self._ctype,
                                      "Connection": "close"})
                resp = conn.getresponse()
                self.done.emit(resp.status, resp.read())
            finally:
                conn.close()
        except Exception as e:
            self.done.emit(0, str(e).encode("utf-8", "replace"))


def mods_from_qt(mod) -> dict:
    try:
        m = int(mod)
    except TypeError:
        m = int(getattr(mod, "value", 0) or 0)
    return {"ctrl": bool(m & _M_CTRL), "alt": bool(m & _M_ALT),
            "shift": bool(m & _M_SHIFT), "win": bool(m & _M_META)}


# --------------------------------------------------------- 剪贴板图片
#⛔ 判据必须是「剪贴板里到底有没有一张图」，不能只看 text() ——
#   复制一张图时 text() 返回空串，这正是旧实现"图片复制不过来"的根因。
#⛔ 也不能只看 hasImage()：Windows 上部分程序（老 Office、资源管理器）
#   只放 CF_DIB，Qt 有时报告 hasImage=False。所以两条都判，且都取到才算。
def _local_clip_image() -> tuple:
    """读本机剪贴板图片 → (png_base64, sha1[:16])；没有图片返回 ("", "")。

    ⛔ 失败必须**打出来**，不能静默返回空串。空串的语义是"本机剪贴板
    里没有图片"，与"读图时炸了"混同起来就是最难查的那类 bug ——
    用户只会看到"图片就是过不去"，日志里一行都没有。
    """
    import base64 as _b64
    import hashlib as _hashlib
    cb = QApplication.clipboard()
    img = None
    try:
        md = cb.mimeData()
        if md is not None and md.hasImage():
            img = cb.image()
        if (img is None or img.isNull()) and md is not None and md.hasUrls():
            # 某些程序（尤其远程桌面类）把图片塞在 url 里
            from PySide6.QtGui import QPixmap
            for u in md.urls():
                p = u.toLocalFile()
                if p and os.path.isfile(p):
                    pm = QPixmap(p)
                    if not pm.isNull():
                        img = pm.toImage()
                        break
    except Exception as e:
        print(f"[clipboard] 读本机图片失败：{e}", flush=True)
        return "", ""
    if img is None or img.isNull():
        return "", ""
    try:
        from PySide6.QtCore import QBuffer, QByteArray
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QBuffer.WriteOnly)
        if not img.save(buf, "PNG"):
            print("[clipboard] QImage 编码 PNG 失败", flush=True)
            return "", ""
        buf.close()
        raw = bytes(ba)
    except Exception as e:
        print(f"[clipboard] 编码本机图片失败：{e}", flush=True)
        return "", ""
    if not raw:
        return "", ""
    return (_b64.b64encode(raw).decode("ascii"),
            _hashlib.sha1(raw).hexdigest()[:16])


def _png_b64_to_qimage(b64: str):
    """base64 PNG → QImage（失败返回 None，不抛异常）。

    ⛔⛔ QImage 必须在**函数体内** import。早先只写在函数体里却漏了
    模块顶层的 `from .view import` 之外 —— 结果 `QImage` 是未定义名，
    抛 NameError 被 `except Exception` 吞掉，函数**永远返回 None**：
    取回图片静默失效、零报错、界面毫无异常。
    「不抛异常」在这里恰恰是最大的误导 —— 它把一个必现的功能死掉
    伪装成了一条安静的成功路径。
    """
    try:
        import base64 as _b64
        from PySide6.QtGui import QImage
        return QImage.fromData(_b64.b64decode(b64), "PNG")
    except Exception as e:
        print(f"[clipboard] 解码远端图片失败：{e}", flush=True)
        return None


def is_local_key(name: str, mods: dict, local_win: bool = False) -> bool:
    """控制窗口里这个键是否留给主控端本机（是就不转发给被控端）。

    原则：**窗口里的一切键盘归被控端** —— 含 Esc 和 Alt+F4。
    本机只留「组合键/功能键」，因为它们不会被被控端的正常操作用到，
    这样"退出控制"就不需要抢占被控端的任何一个键。

    ⛔ 历史教训（改过两版，别再改回去）：
      1. 最早列系统键黑名单（Win/Alt+Tab 不转发）→ Win+R 只有主控端弹运行框，
         用户原话「所有的 win 命令只在控制端生效，被控端无视」。
      2. 后来拿 Esc 当"退出控制"→ 用户原话「按 esc 应该是给被控端的命令，
         怎么就退出来了，这是命令逻辑问题」。Esc 从此归被控端。
    """
    if not name:
        return True
    ctrl, alt, shift, win = (mods.get("ctrl"), mods.get("alt"),
                             mods.get("shift"), mods.get("win"))
    # 本机功能键：F11 全屏（必须光按这一个键，Ctrl+F11 之类仍归被控端）
    if name == "f11" and not (ctrl or alt or shift or win):
        return True
    # 紧急出口：断开控制。三重组合不会跟被控端的任何快捷键撞车
    if ctrl and alt and not shift and not win and name == "q":
        return True
    if ctrl and alt and name == "delete":        # 安全桌面序列，注入不了
        return True
    if local_win and (win or name == "win"):     # 可选：Win 键留在主控端
        return True
    return False


# 本地命令快捷键：Ctrl+Alt+X 一律在主控端执行，绝不转发被控端。
# 工具栏那排动作以前只能鼠标点 —— 用户原话「其他快捷键似乎只能靠鼠标点击」。
# 统一用 Ctrl+Alt 前缀（跟「断开 Ctrl+Alt+Q」同族），不跟被控端日常操作撞车。
_LOCAL_COMMANDS = {
    "q": "disconnect", "t": "text",
    "c": "clip_push", "v": "clip_pull", "w": "clip_sync",
    "f": "file", "s": "snapshot",
    "a": "audio", "h": "cursor",
    "1": "q60", "2": "q75", "3": "q85", "4": "q95",
    "r": "record", "d": "sas",          # Ctrl+Alt+R 录屏 / Ctrl+Alt+D = Ctrl+Alt+Del
    "g": "fetch",                        # Ctrl+Alt+G 从被控端取文件
}


def local_command(name: str, mods: dict):
    """这个键是不是本地命令？是则返回命令名（主控端执行），否则 None。

    在两处生效：低级钩子回调（钩子先于 Qt 看到键，必须先放行）
    和 RemoteWindow.keyPressEvent（钩子装不上的兜底路径）。
    """
    if not name or mods.get("shift") or mods.get("win"):
        return None
    if not (mods.get("ctrl") and mods.get("alt")):
        return None
    return _LOCAL_COMMANDS.get(name)


class RemoteView(MjpegView):
    """控制窗口里的画面：接管键鼠 + 画合成光标。"""

    errorOccurred = Signal(str)          # 指令被拒 / 发不出去
    requestFullscreen = Signal()         # 双击画面 = 全屏切换
    mouseMoved = Signal(int, int)        # 鼠标位置（全屏工具栏自动收起用）

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, hud=True)
        self._sender: Optional[InputSender] = None
        self._err_connected = False
        self._held: set = set()          # 按下后还没收到松开的鼠标键
        self._last_n = (0.5, 0.5)
        self.setFocusPolicy(Qt.StrongFocus)
        # 右键属于被控端：绝不能再冒出主控端的菜单
        self.setContextMenuPolicy(Qt.NoContextMenu)

    # ---- 接管 ----
    def attach(self, sender: InputSender, cursor_mode: str = "ghost") -> None:
        self._sender = sender
        sig = getattr(sender, "error", None)
        if sig is not None:
            sig.connect(self.errorOccurred.emit)
            self._err_connected = True
        self.set_cursor_mode(cursor_mode)

    def detach(self) -> None:
        if self._sender is not None:
            sig = getattr(self._sender, "error", None)
            if sig is not None and self._err_connected:
                try:
                    sig.disconnect(self.errorOccurred.emit)
                except Exception:
                    pass
            self._err_connected = False
            self._sender.release_all()   # 退出必松键
            self._sender = None
        self._held.clear()
        self.set_cursor_mode("hidden")

    def send(self, op: dict) -> None:
        if self._sender is not None:
            self._sender.send(op)

    def is_controlling(self) -> bool:
        return self._sender is not None

    def send_hotkey(self, keys: list) -> None:
        if self._sender is not None and keys:
            self._sender.send({"op": "hotkey", "keys": list(keys)})

    def release_all(self) -> None:
        if self._sender is not None:
            self._sender.release_all()
        self._held.clear()

    def release_buttons(self) -> None:
        """兜底：在本窗按下左键 → 拖到窗口外松手 → Qt 不给 release
        → 远端左键永远按住（等于一直拖着东西）。"""
        if self._sender is None or not self._held:
            return
        x, y = self._last_n
        for name in list(self._held):
            self._sender.send({"op": "up", "button": name, "x": x, "y": y})
        self._held.clear()

    # ---- 鼠标 ----
    @staticmethod
    def _btn_name(btn) -> str:
        # ⛔ XButton1/2（鼠标侧键=后退/前进）以前掉进 else 被当成左键发出去，
        #    侧键一点等于左键一点 —— 浏览器后退、游戏副攻击全废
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
        # ⛔ 只在按住时才发的话：不按键移动鼠标，远端光标纹丝不动（要点好几下）
        x, y = self.norm_xy(ev.position())
        self._last_n = (x, y)
        self._sender.send({"op": "move", "x": x, "y": y})
        pt = ev.position().toPoint()
        self.mouseMoved.emit(pt.x(), pt.y())
        if self._cursor_mode == "ghost":
            self.update(self._cursor_rect())     # 只重画箭头那块，别整帧重画
            self._cursor_pos = ev.position().toPoint()
            self.update(self._cursor_rect())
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
        # ⛔ 发 dblclick 会让远端收到 down,up,dblclick,up = 单击+双击+多余松开；
        #    双击文件夹会开两个窗口。补一次 down+up，让远端自己按间隔判定。
        x, y = self.norm_xy(ev.position())
        name = self._btn_name(ev.button())
        self._sender.send({"op": "down", "button": name, "x": x, "y": y})
        self._sender.send({"op": "up", "button": name, "x": x, "y": y})
        ev.accept()

    def leaveEvent(self, ev) -> None:
        self.release_buttons()
        if self._cursor_mode == "ghost" and self._cursor_pos is not None:
            self.update(self._cursor_rect())
            self._cursor_pos = None
        super().leaveEvent(ev)

    def contextMenuEvent(self, ev) -> None:
        ev.accept()                      # 右键归被控端，主控端不弹菜单


def probe_h264_endpoint(base: str):
    """问被控端：/stream?codec=h264 在不在。返回 (ok, 原因)。

    模块级：RemoteWindow._probe_h264 与 _H264Gate 后台线程共用（同源）。
    ⛔ 必须只被**后台线程**调用（socket 阻塞，2026-10-23 教训：UI 线程
    不做任何网络/MFT 操作）。
    """
    import http.client
    from urllib.parse import urlparse
    u = urlparse(base if "://" in base else "http://" + base)
    conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                      u.port or 27610, timeout=5)
    path = (u.path or "/stream") + "?codec=h264&fps=30"
    conn.request("GET", path)
    resp = conn.getresponse()
    # 200 = 流已开始（立刻断即可，被控端会自己注销）
    # ⛔ 必须同时校验 Content-Type：旧版被控端的 /stream 无视 codec
    #    参数，直接回 MJPEG（也是 200）。只判状态码会把「旧被控端」
    #    误判成支持，切过去后静默卡死。X-Video-W 头一并验（新 agent
    #    的标志性响应头，缺了它客户端连解码器都初始化不了）。
    ct = (resp.getheader("Content-Type") or "")
    if resp.status == 200 and "x-camerawall-h264" in ct \
            and resp.getheader("X-Video-W"):
        conn.close()
        return True, ""
    try:
        body = resp.read(300).decode("utf-8", "replace")
    except Exception:
        body = ""
    conn.close()
    if resp.status == 501:
        return False, "被控端没有可用的 H.264 编解码组件（可能没显卡或太旧）"
    if resp.status == 503:
        # 采集还没就绪（刚起动/DXGI 恢复中）——明说，别让用户以为坏了
        return False, "被控端采集尚未就绪，请稍后重试"
    if resp.status == 200:
        # 流开了但响应头不符。回 MJPEG = 旧被控端（/stream 无视 codec
        #    参数）；头齐全才放行，缺 X-Video-W/H 说明被控端版本半新不旧。
        if "jpeg" in ct:
            return False, "被控端是旧版（/stream 不支持 H.264 原画），请更新被控端 exe"
        return False, "被控端 H.264 响应不完整（缺 X-Video-W/H），请更新被控端 exe"
    return False, f"被控端返回 HTTP {resp.status} {body[:80]}"


def _h264_supported_isolated() -> bool:
    """MFT 枚举隔离到**一次性子进程**（2026-10-23 双实测）：

    - 在 UI 线程枚举：用户机器上整墙挂死（[remote] enter 无后续）；
    - 挪到工作线程枚举：与 Qt/图形并发时本机 C 级崩（e2e D 段 exit 127）；
    - 子进程里枚举：崩/挂都不伤墙，超时兜底当"不支持"（保守，用户看到
      明确报错）。dev 走 python -c；frozen 走墙 exe 自身的 --probe-h264。
    """
    try:
        import subprocess
        if getattr(sys, "frozen", False):
            args = [sys.executable, "--probe-h264"]
        else:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            args = [sys.executable, "-c",
                    "import sys; sys.path.insert(0, r'%s'); "
                    "from cwmf import h264_supported as _h; "
                    "sys.stdout.write('1' if _h() else '0')" % root]
        r = subprocess.run(args, capture_output=True, text=True, timeout=10)
        _dbg(f"h264 supported isolated: rc={r.returncode} out={r.stdout[:20]!r}")
        return r.stdout.strip().endswith("1")
    except Exception as e:
        _dbg(f"h264 supported isolated EXC {type(e).__name__}: {e}")
        return False


class _H264Gate(QThread):
    """原画开启前的两道慢检查（后台线程）。

    ⛔⛔ `_h264_supported()` 要做 MFT 枚举（COM）——2026-10-23 用户实测
    它在 UI 线程上把整墙挂死（[remote] enter 后无任何后续）。挪进这里
    之后，即使驱动级卡死也只是**一个后台线程僵着**，UI 照常响应；
    再点一次「原画」取消即可。检查结果经 gateDone 信号（queued）回 UI。
    """

    gateDone = Signal(bool, str, str)      # ok, 原因, base

    def __init__(self, base: str, parent=None):
        super().__init__(parent)
        self._base = base

    def run(self) -> None:
        _dbg("H264Gate run: enter")
        try:
            if not _h264_supported_isolated():
                _dbg("H264Gate: supported=False")
                self.gateDone.emit(False, "本机 H.264 组件探测未通过"
                                          "（可能驱动忙或确实没有），请重试",
                                   self._base)
                return
            _dbg("H264Gate: supported=True, probing")
            try:
                ok, why = probe_h264_endpoint(self._base)
            except Exception as e:
                ok, why = False, str(e)
            _dbg(f"H264Gate: probe done ok={ok} why={why[:60]}")
            self.gateDone.emit(ok, why, self._base)
        except Exception as e:             # 兜底：检查线程自己炸也要回话
            _dbg(f"H264Gate EXC {type(e).__name__}: {e}")
            self.gateDone.emit(False, f"{type(e).__name__}: {e}", self._base)


class RemoteWindow(QMainWindow):
    """一台被控机的独立控制窗口。"""

    closed = Signal(object)              # 关窗通知屏幕墙（参数是 cam 下标或 host）
    # 焦点已切出控制窗（由**钩子线程**发出）。钩子回调里绝不能直接改 UI
    # （跨线程碰 Qt widget 会崩），只能发信号，让 Qt 排到 UI 线程再执行。
    hookFocusLost = Signal()

    def __init__(self, cam: dict, cursor_mode: str = "ghost",
                 local_win: bool = False, parent: Optional[QWidget] = None,
                 sync_provider=None, sync_enabled=None,
                 sync_toggle=None) -> None:
        super().__init__(parent)
        self.cam = dict(cam)
        self._local_win = bool(local_win)
        self._cursor_mode = cursor_mode
        # ---- 同步控制（2026-12-04）----
        #   provider：返回其它已打开控制窗的 [(base, token)]
        #   enabled ：读墙上的唯一开关状态（这里**不存状态**，避免两处不一致）
        #   toggle  ：把勾选写回墙上的 QAction
        self._sync_provider = sync_provider
        self._sync_enabled = sync_enabled
        self._sync_toggle = sync_toggle
        self._sync_act = None
        self._kb_hook = None
        self._hook_hwnd = 0              # 装钩那一刻缓存的本窗 HWND（见 _start_hook）
        self._hook_blurred = False       # 焦点已切走（用于只补发一次 release_all）
        self._remote_down: dict = {}     # Qt 键码 -> 转发时用的键名（保证按下/松开配对）
        self._pad_win = None
        self._fitted = False
        self._audio: Optional[_AudioPlayer] = None
        self._ping: Optional[_PingWorker] = None
        self._uploader: Optional[_FileUploader] = None
        self._downloader: Optional[_FileDownloader] = None
        self._calls: list = []           # 在跑的 _HttpCall（必须自己持有引用）
        self._rtt = -1.0
        self._hud_f = 0                  # 上一秒的帧/字节计数（HUD 差值用）
        self._hud_b = 0
        self._rec = None                 # 录屏器（None=没在录）
        self._mon_loaded = False         # 显示器清单拉过一次就别反复拉

        name = str(cam.get("name", "") or cam.get("url", ""))
        self._cam_name = name
        # ⛔ 版本号进控制窗标题（常驻可见，2026-10-23 用户两次抱怨看不到版本号）
        try:
            from version import BUILD_ID as _BID
        except Exception:
            _BID = ""
        self.setWindowTitle(f"控制：{name}" + (f"  [{_BID}]" if _BID else ""))
        self.resize(1280, 760)
        # ⛔ 记住这台被控端控制窗上次关闭时的位置/大小（2026-10-09）：
        #    每台按地址各存一份，下次打开同一台直接回到上次的位置和尺寸。
        try:
            geo = QSettings("ControlWall", "ControlWall").value(
                f"remote_geom/{self._base()}")
            if geo is not None:
                self.restoreGeometry(geo)
        except Exception:
            pass

        try:
            self.hookFocusLost.connect(self._on_hook_focus_lost)
        except Exception:
            pass
        self.view = RemoteView(self)
        self.view.setFocusPolicy(Qt.StrongFocus)
        self.setCentralWidget(self.view)
        self.view.errorOccurred.connect(self._on_error)
        self.view.frameChanged.connect(self._on_frame_size)

        base = self._base()
        self._sender = InputSender(base, str(cam.get("token", "") or ""))
        self.view.attach(self._sender, cursor_mode)
        # ⛔ 带上 ?fps=30：被控端默认是「空闲 8fps / 操作中 30fps」。
        #    控制窗口要求高帧率，被控端采集循环会跟着提到 30fps。
        #    ⛔ 2026-10-09 从 60 降到 30：采集线程每帧要编 JPEG（控制窗 0.67 档
        #    + 墙格子 0.35 档 = 每帧 2 张），60fps 实测整进程吃掉 ~25% CPU
        #    （用户任务管理器实测）。30fps 对键鼠操作仍然跟手（Win11 动画也就
        #    60fps），CPU 直接砍半。嫌卡可以调回 60（ini 里 Agent/active_fps）。
        #    分辨率不写死：view 拿到首帧后会按窗口实际大小自己挑一档。
        self.view.start(base + "/stream?fps=30",
                        str(cam.get("aspect", "") or "fit"))
        self.setFocus()

        self._build_toolbar()
        # 文件拖进窗口 = 直接传到被控端（向日葵/UU 的手感）
        self.setAcceptDrops(True)
        self._init_clip_sync()
        # 全屏时工具栏自动收起（RustDesk 同款）：鼠标移到顶部再展开
        self._tb_timer = QTimer(self)
        self._tb_timer.setSingleShot(True)
        self._tb_timer.timeout.connect(self._auto_hide_toolbar)
        self.view.mouseMoved.connect(self._on_view_mouse)
        # HUD：fps / 码率 / RTT（RustDesk/Parsec 都常显连接质量）
        self._ping = _PingWorker(self._base())
        self._ping.rtt.connect(self._on_rtt)
        self._ping.controlCount.connect(self._on_control_count)
        self._ping.controlInfo.connect(self._on_control_info)
        self._ping.start()
        # 同步控制：每 1.5s 按墙上开关刷新镜像目标（目标随窗口开关变化）
        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(1500)
        self._sync_timer.timeout.connect(self._sync_tick)
        self._sync_timer.start()
        self._hud_timer = QTimer(self)
        self._hud_timer.timeout.connect(self._update_hud)
        self._hud_timer.start(1000)
        self.statusBar().showMessage(
            "完全控制中：所有按键（含 Esc / Alt+F4 / Win）都发给被控端。\n"
            "本机快捷键：F11 全屏 · Ctrl+Alt+Q 断开 · Ctrl+Alt+T 文字 · "
            "Ctrl+Alt+C/V 剪贴板发/取 · Ctrl+Alt+F 传文件 · Ctrl+Alt+S 截图 · "
            "Ctrl+Alt+A 声音 · Ctrl+Alt+1~4 画质", 15000)

    def resizeEvent(self, ev) -> None:
        """窗口大小变了 → 让 view 按新的显示宽度重新挑分辨率档位。"""
        super().resizeEvent(ev)
        try:
            dpr = self.view.devicePixelRatioF() or 1.0
            self.view.set_prefer_width(int(self.view.width() * dpr))
        except Exception:
            pass

    # ---- 工具栏：常用的命令伸手就到 ----
    def _build_toolbar(self) -> None:
        tb = QToolBar("控制", self)
        tb.setMovable(False)
        self._toolbar = tb
        self.addToolBar(tb)
        for label, keys, tip in (
                ("Alt+Tab", ["alt", "tab"], "切被控端的窗口"),
                ("Win", ["win"], "被控端开始菜单"),
                ("Win+D", ["win", "d"], "被控端显示桌面"),
                ("Win+R", ["win", "r"], "被控端运行"),
                ("Alt+F4", ["alt", "f4"], "关被控端当前窗口"),
                ("Esc", ["esc"], "给被控端发 Esc"),
                ("Ctrl+Shift+Esc", ["ctrl", "shift", "esc"], "被控端任务管理器"),
        ):
            a = QAction(label, self)
            a.setToolTip(f"发送 {label} 到被控端（{tip}）")
            a.triggered.connect(lambda _=False, k=keys: self.send_combo(k))
            tb.addAction(a)
        tb.addSeparator()
        # ---- 本地功能：全部带 Ctrl+Alt+X 快捷键（不用再靠鼠标点）----
        # ⛔ 不能用 QAction.setShortcut：键会被本工具栏自己触发 + keyPressEvent
        #    再触发一次 = 双重执行；快捷键统一在 keyPressEvent/hook 里手动匹配
        act_text = QAction("发文字…", self)
        act_text.setToolTip("输入文字直接打到被控端（支持中文）—— 快捷键 Ctrl+Alt+T")
        act_text.triggered.connect(self.send_text)
        tb.addAction(act_text)
        act_rel = QAction("松开所有键", self)
        act_rel.setToolTip("被控端所有按住的键/鼠标键全部松开（卡键急救）")
        act_rel.triggered.connect(self.release_all)
        tb.addAction(act_rel)
        # ---- 画质档位（采集端编码参数，POST /config 下一帧生效，不用重连）----
        qm = QMenu(self)
        self._quality_group = QActionGroup(self)
        self._quality_group.setExclusive(True)
        _q_shortcut = {60: "Ctrl+Alt+1", 75: "Ctrl+Alt+2",
                       85: "Ctrl+Alt+3", 95: "Ctrl+Alt+4"}
        for label, q in _QUALITY_LEVELS:
            a = QAction(f"{label}（JPEG {q}）\t{_q_shortcut[q]}", self, checkable=True)
            a.setChecked(q == _DEFAULT_QUALITY)
            a.triggered.connect(lambda _=False, qq=q: self.set_quality(qq))
            self._quality_group.addAction(a)
            qm.addAction(a)
        # ---- 流畅度（帧率）：?fps= 在 /stream 的 URL 里，改了必须重连才生效。
        #      同时 POST /config active_fps 把被控端采集上限一起抬起来
        #      （base = min(active_fps, max(fps, boost=客户端want))，少一面都不行）。
        qm.addSeparator()
        _fps_head = QAction("流畅度（立即重连生效）：", self)
        _fps_head.setEnabled(False)
        qm.addAction(_fps_head)
        self._fps_group = QActionGroup(self)
        self._fps_group.setExclusive(True)
        self._fps_actions = {}
        for _n, _lbl in ((15, "省电 15"), (30, "标准 30"), (60, "顺滑 60")):
            a = QAction(f"{_lbl} fps", self, checkable=True)
            a.setChecked(_n == 30)
            a.setToolTip("60fps 在高清档可能到顶不了：被控端编码预算(0.3核/s)"
                         "会自动跳帧保 CPU；嫌慢就把画质降到均衡档")
            a.triggered.connect(lambda _=False, nn=_n: self.set_fps(nn))
            self._fps_group.addAction(a)
            qm.addAction(a)
            self._fps_actions[_n] = a
        # ---- 原画：H.264 硬编（RustDesk/Parsec 同级方案）----
        #      JPEG 逐帧全量的画质/帧率上限是 CPU 与带宽双约束下的收敛值；
        #      H.264 硬编走 NVENC + 帧间增量，同样局域网下画质更优。
        #      ⛔ 需要两边都是新 exe（被控端 10-21 起带 /stream?codec=h264）；
        #         本机没显卡硬编时自动隐藏该项（回落就是现有 JPEG 模式）。
        #      ⛔ 帧率 30 不是 60：主控端渲染 CPU 转换限 ~30fps（见 h264view.py），
        #         请求 60 会卡退主控端（2026-12-02 用户报）。
        qm.addSeparator()
        self.act_h264 = QAction("原画 30fps（H.264 硬编）", self,
                                checkable=True)
        self.act_h264.setChecked(False)
        self.act_h264.setToolTip(
            "H.264 硬编 + 帧间增量：色彩无损、带宽只有 JPEG 的 1/3。\n"
            "主控端渲染目前限 ~30fps（1080p），按 30fps 推流以免卡顿。\n"
            "被控端没显卡或程序旧时自动回落")
        self.act_h264.setVisible(bool(_H264_OK))
        self.act_h264.toggled.connect(self.set_h264_mode)
        qm.addAction(self.act_h264)
        act_q = QAction("画质 ▾", self)
        act_q.setToolTip("清晰度=JPEG质量（下一帧生效）；流畅度=帧率（重连推流生效）")
        act_q.setMenu(qm)
        tb.addAction(act_q)
        # ---- 声音 ----
        self.act_audio = QAction("声音", self, checkable=True)
        self.act_audio.setChecked(True)
        self.act_audio.setToolTip("播放被控端的系统声音（WASAPI 环回采集）—— "
                                  "快捷键 Ctrl+Alt+A")
        self.act_audio.toggled.connect(self.toggle_audio)
        tb.addAction(self.act_audio)
        # ---- 剪贴板 / 文件 / 截图 ----
        # 自动同步（向日葵/UU 同款）：这边 Ctrl+C，被控端直接 Ctrl+V，不用点按钮
        self.act_clipsync = QAction("剪贴板同步", self, checkable=True)
        self.act_clipsync.setChecked(True)
        self.act_clipsync.setToolTip(
            "双向自动同步：本机复制 → 自动发到被控端；被控端复制 → 自动拿回本机。\n"
            "关掉就只能用下面两个按钮手动搬。—— 快捷键 Ctrl+Alt+W")
        self.act_clipsync.toggled.connect(self.toggle_clip_sync)
        tb.addAction(self.act_clipsync)
        act_cpush = QAction("发剪贴板", self)
        act_cpush.setToolTip("把本机剪贴板发给被控端 —— 快捷键 Ctrl+Alt+C")
        act_cpush.triggered.connect(self.push_clipboard)
        tb.addAction(act_cpush)
        act_cpull = QAction("取剪贴板", self)
        act_cpull.setToolTip("取回被控端剪贴板 —— 快捷键 Ctrl+Alt+V")
        act_cpull.triggered.connect(self.pull_clipboard)
        tb.addAction(act_cpull)
        act_file = QAction("传文件…", self)
        act_file.setToolTip("也可以直接把文件**拖进这个窗口** —— 拖进来就传，"
                            "落到被控端桌面 —— 快捷键 Ctrl+Alt+F")
        act_file.triggered.connect(self.send_file)
        tb.addAction(act_file)
        act_fetch = QAction("从被控端取文件…", self)
        act_fetch.setToolTip(
            "浏览被控端的文件并下载到本机 —— 快捷键 Ctrl+Alt+G。\n"
            "被控端 Ctrl+C 复制文件后，这里会直接提示文件名")
        act_fetch.triggered.connect(self.fetch_file)
        tb.addAction(act_fetch)
        act_snap = QAction("存被控端截图…", self)
        act_snap.setToolTip("把被控端当前画面存成图片 —— 快捷键 Ctrl+Alt+S")
        act_snap.triggered.connect(self.save_snapshot)
        tb.addAction(act_snap)
        # ---- 2026-10-11 补：录屏 / 多显示器 / 隐私模式 / Ctrl+Alt+Del ----
        self.act_rec = QAction("● 录制", self, checkable=True)
        self.act_rec.setToolTip("把这段操作录成 .avi（MJPEG，播放器直接能看）"
                                "—— 快捷键 Ctrl+Alt+R")
        self.act_rec.triggered.connect(self.toggle_record)
        tb.addAction(self.act_rec)
        self._mon_menu = QMenu(self)
        act_mon = QAction("显示器 ▾", self)
        act_mon.setToolTip("看被控端的哪一块屏（多屏机器可切；连上后自动列出）")
        act_mon.setMenu(self._mon_menu)
        tb.addAction(act_mon)
        self._fill_monitors([], 0)          # 先占位，连上后异步刷新
        self.act_privacy = QAction("隐私模式", self, checkable=True)
        self.act_privacy.setToolTip(
            "被控端只推黑帧：你要输密码/看私事时，看画面的人看不到内容"
            "（被控端的鼠标键盘照常能用）")
        self.act_privacy.triggered.connect(self.toggle_privacy)
        tb.addAction(self.act_privacy)
        act_sas = QAction("Ctrl+Alt+Del", self)
        act_sas.setToolTip("给被控端发安全注意序列（锁定 / 切换用户 / 注销 / "
                           "任务管理器）。\n这个组合键 SendInput 发不出去，"
                           "走的是被控端的专用通道")
        act_sas.triggered.connect(self.send_sas)
        tb.addAction(act_sas)
        # ---- 远程电源（WOL 只能叫醒，关不掉；这里补齐另一半）----
        self._power_menu = QMenu(self)
        act_power = QAction("电源 ▾", self)
        act_power.setToolTip("锁定 / 注销 / 重启 / 关机被控端。\n"
                             "⛔ 注销/重启/关机都会先弹确认框：这类操作一旦发出去，"
                             "对方没保存的东西就找不回来了")
        for _a, _lbl, _tip in (
                ("lock", "锁定屏幕", "只锁屏，不结束任何程序（最安全）"),
                ("logoff", "注销", "结束这位用户的所有程序并退出（未保存的会丢）"),
                ("reboot", "重启…", "重启被控端（可给 0~600 秒缓冲）"),
                ("shutdown", "关机…", "关闭被控端（关掉后只能靠远程唤醒再叫起来）"),
                ("__exit__", "退出被控端程序…",
                 "让被控端程序本体退出（升级/换 exe 前用，不动对方的机器和文件）。\n"
                 "退出后画面离线；重启机器（开机自启）或到机器前运行可恢复"),
        ):
            _act = QAction(_lbl, self)
            _act.setToolTip(_tip)
            # ⛔ 用 lambda 默认参数固化 _a：不固化则四个槽拿到的都是最后一个值
            _act.triggered.connect(
                lambda _=False, aa=_a: (self.agent_exit() if aa == "__exit__"
                                        else self.power(aa)))
            self._power_menu.addAction(_act)
        act_power.setMenu(self._power_menu)
        tb.addAction(act_power)
        tb.addSeparator()
        self.act_cursor = QAction("画跟随箭头", self, checkable=True)
        self.act_cursor.setChecked(self._cursor_mode == "ghost")
        self.act_cursor.setToolTip("接管时在画面里画一个跟随鼠标的箭头（本机光标隐藏）"
                                   "—— 快捷键 Ctrl+Alt+H")
        self.act_cursor.triggered.connect(self.toggle_cursor)
        tb.addAction(self.act_cursor)
        tb.addAction("虚拟手柄…", self.open_pad)
        # 同步控制（2026-12-04）：勾上后这里的键鼠/手柄同时发给其它控制窗的机器。
        # ⛔ 状态源在墙上的 act_sync（这里只读/回写），别在本窗口另存一份布尔值。
        self._sync_act = QAction("同步到其它控制窗", self, checkable=True)
        self._sync_act.setToolTip(
            "勾上后，在这个窗口里的键盘/鼠标/手柄操作会同时发给\n"
            "其它已打开控制窗对应的被控机 —— 多台机器一套操作。\n"
            "关掉：再点一次，或墙菜单 命令 → 同步控制")
        self._sync_act.triggered.connect(self._on_sync_checked)
        self._sync_act.setVisible(bool(self._sync_toggle))
        tb.addAction(self._sync_act)
        tb.addSeparator()
        tb.addAction("全屏 (F11)", self.toggle_fullscreen)
        act_exit = QAction("断开 (Ctrl+Alt+Q)", self)
        act_exit.setToolTip("断开这台被控机（被控端所有键会先松开）")
        act_exit.triggered.connect(self.close)
        tb.addAction(act_exit)
        # 工具栏最右：常显连接质量（fps / 码率 / 延迟）
        spring = QWidget(tb)
        spring.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spring)
        self._hud_lbl = QLabel("… ", tb)
        self._hud_lbl.setStyleSheet(
            "color:#9fb0c0; padding:0 8px; font-size:12px;")
        tb.addWidget(self._hud_lbl)

    # ---- 数据 ----
    def _base(self) -> str:
        u = str(self.cam.get("url", "")).strip().replace("desktop://", "")
        if u and "://" not in u:
            u = "http://" + u
        return u.rstrip("/")

    def base_url(self) -> str:
        return self._base()

    def token(self) -> str:
        """同步控制要把这台的口令一起带给别的窗口（每台口令可能不同）。"""
        return str(self.cam.get("token", "") or "")

    # ---- 同步控制：一个窗口操作 → 其它控制窗的机器也执行 ----
    def _on_sync_checked(self, on: bool) -> None:
        try:
            if self._sync_toggle is not None:
                self._sync_toggle(bool(on))
        except Exception:
            pass
        self._sync_tick()

    def _sync_tick(self) -> None:
        try:
            on = bool(self._sync_enabled and self._sync_enabled())
            bases = list(self._sync_provider() if self._sync_provider else [])
        except Exception:
            on, bases = False, []
        own = self._base().rstrip("/")
        mirrors = [(b, t) for (b, t) in bases
                   if str(b or "").rstrip("/") != own] if on else []
        sender = self._sender
        if sender is not None:
            sender.set_mirrors(mirrors)
        pad = getattr(self, "_pad_win", None)
        if pad is not None:
            try:
                pad.sender.set_mirrors(mirrors)
            except Exception:
                pass
        if self._sync_act is not None:
            try:
                if self._sync_act.isChecked() != on:      # 墙上关掉要同步回勾选框
                    self._sync_act.blockSignals(True)
                    self._sync_act.setChecked(on)
                    self._sync_act.blockSignals(False)
            except RuntimeError:
                self._sync_act = None
        txt = (f"同步：{len(mirrors)} 台" if on else "")
        if txt != getattr(self, "_sync_txt", ""):
            self._sync_txt = txt
            # 常驻在状态栏右侧，不抢临时消息
            if not hasattr(self, "_sync_lbl"):
                self._sync_lbl = QLabel("", self)
                self._sync_lbl.setStyleSheet(
                    "color:#e07b00; padding:0 8px; font-size:12px; font-weight:600;")
                self.statusBar().addPermanentWidget(self._sync_lbl)
            self._sync_lbl.setText(txt)

    def set_cam_name(self, name: str) -> None:
        """墙里改了名字，已开的控制窗标题要跟着变。

        ⛔ 不改的话墙上显示新名、控制窗还是旧名，用户会以为是两台机器。
        """
        self._cam_name = str(name or "")
        self.setWindowTitle(f"控制：{self._cam_name or self._base()}")
        v = getattr(self, "view", None)
        if v is not None:
            try:
                v.setName(self._cam_name or self._base())
            except Exception:
                pass

    # ---- 命令 ----
    def send_combo(self, keys: list) -> None:
        self.view.send_hotkey(keys)
        self.statusBar().showMessage(f"已发送 {'+'.join(keys)} 到被控端", 3000)

    def _run_local_command(self, cmd: str) -> None:
        """执行 Ctrl+Alt+X 本地命令（keyPressEvent 钩子放行后到这里）。"""
        if cmd == "disconnect":
            self.close()
        elif cmd == "text":
            self.send_text()
        elif cmd == "clip_push":
            self.push_clipboard()
        elif cmd == "clip_pull":
            self.pull_clipboard()
        elif cmd == "clip_sync":
            self.act_clipsync.toggle()
        elif cmd == "file":
            self.send_file()
        elif cmd == "fetch":
            self.fetch_file()
        elif cmd == "snapshot":
            self.save_snapshot()
        elif cmd == "audio":
            self.act_audio.toggle()
        elif cmd == "cursor":
            self.act_cursor.toggle()
        elif cmd == "record":
            self.act_rec.toggle()
        elif cmd == "sas":
            self.send_sas()
        elif cmd.startswith("q") and cmd[1:].isdigit():
            q = int(cmd[1:])
            for a in self._quality_group.actions():
                a.setChecked(False)
            for a in self._quality_group.actions():
                if f"JPEG {q}" in a.text():
                    a.setChecked(True)
                    break
            self.set_quality(q)

    def send_text(self) -> None:
        text, ok = QInputDialog.getText(self, "发送文字",
                                        "输入要打到被控端的文字（支持中文）：")
        if not ok or not text:
            return
        self.view.send({"op": "text", "text": text})
        self.statusBar().showMessage("已发送文字", 3000)

    def release_all(self) -> None:
        self.view.release_all()
        self.statusBar().showMessage("已松开被控端所有键和鼠标键", 3000)

    def toggle_cursor(self, on: bool) -> None:
        self._cursor_mode = "ghost" if on else "arrow"
        self.view.set_cursor_mode(self._cursor_mode)

    def open_pad(self) -> None:
        """虚拟手柄：被控机会多出一块 Xbox360 手柄。"""
        # ⛔ 复用已开的窗口：每点一次菜单就叠一个新窗口，用户点 4 次叠 4 个。
        win = getattr(self, "_pad_win", None)
        if win is not None and win.isVisible():
            win.raise_()
            win.activateWindow()
            return
        try:
            from .padwidget import PadWindow
            win = PadWindow(self._base(), str(self.cam.get("name", "")), self,
                            str(self.cam.get("token", "") or ""))
            win.setAttribute(Qt.WA_DeleteOnClose)
            # WA_DeleteOnClose 关窗后对象销毁，_pad_win 会变悬空引用；
            # 用 destroyed 信号清掉，避免下次误判 isVisible 抛异常。
            win.destroyed.connect(lambda: setattr(self, "_pad_win", None))
            self._pad_win = win
            # 同步控制期间开的手柄，也要跟着同步（否则"键鼠同步了、手柄没同步"
            # 是最难查的那种"一半有效"）
            try:
                if self._sync_enabled and self._sync_enabled():
                    own = self._base().rstrip("/")
                    win.sender.set_mirrors(
                        [(b, t) for (b, t) in (self._sync_provider() or [])
                         if str(b or "").rstrip("/") != own])
            except Exception:
                pass
            win.show()
            win.raise_()
        except Exception as e:
            QMessageBox.warning(self, "虚拟手柄", f"打不开：{e}")

    # ---- HTTP 帮手（/config /clipboard /snapshot 这类非指令请求） ----
    def _request(self, method: str, path: str, body: bytes = b"",
                 ctype: str = "application/json",
                 timeout: float = 3.0):
        """返回 (status, body)；网络错误返回 (0, 错误文本)。"""
        import http.client
        from urllib.parse import urlparse
        try:
            u = urlparse(self._base() if "://" in self._base()
                         else "http://" + self._base())
            conn = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                              u.port or 27610, timeout=timeout)
            # ⛔ Nagle 关掉：/clipboard 这类小 POST 跨机会被延迟 ACK 卡 40~70ms
            try:
                conn.connect()
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            try:
                conn.request(method, path, body=body or None,
                             headers={"Content-Type": ctype,
                                      "Connection": "close"})
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()
        except Exception as e:
            return 0, str(e).encode("utf-8", "replace")

    def _post_json(self, path: str, obj: dict) -> str:
        """POST 一个 JSON；返回空串=成功，否则错误文本（状态栏用）。"""
        body = json.dumps(obj).encode("utf-8")
        token = str(self.cam.get("token", "") or "")
        if token:
            try:
                obj = dict(obj)
                obj["token"] = token
                body = json.dumps(obj).encode("utf-8")
            except Exception:
                pass
        status, resp = self._request("POST", path, body)
        if status == 0:
            return resp.decode("utf-8", "replace")
        if status >= 400:
            return f"被控端拒绝（HTTP {status}）—— 可能是旧版程序"
        return ""

    def _http_async(self, method: str, path: str, body: bytes = b"",
                    timeout: float = 3.0, on_done=None) -> None:
        """UI 线程里发一次 HTTP：不阻塞，结果走 `on_done(status, body)`。

        ⛔ 线程对象必须自己持有引用（`self._calls`）：start() 之后立刻被
        GC 会直接 abort（"QThread: Destroyed while thread is still running"）。
        """
        f = _HttpCall(self._base(), method, path, body, "application/json",
                      timeout, self)
        if on_done is not None:
            f.done.connect(on_done)
        self._calls.append(f)
        f.finished.connect(lambda: self._forget_call(f))
        f.start()

    def _forget_call(self, f) -> None:
        try:
            self._calls.remove(f)
        except ValueError:
            pass
        try:
            f.deleteLater()
        except Exception:
            pass

    # ---- 画质 ----
    def set_quality(self, q: int) -> None:
        _dbg(f"set_quality q={q} enter")
        obj = {"quality": int(q)}
        token = str(self.cam.get("token", "") or "")
        if token:
            obj["token"] = token

        def on_done(status: int, body: bytes) -> None:
            if status == 0:
                self.statusBar().showMessage(
                    f"画质没切过去：{body.decode('utf-8', 'replace')}", 6000)
            elif status >= 400:
                self.statusBar().showMessage(
                    "画质没切过去：被控端拒绝（可能是旧版程序）", 6000)
            else:
                # ⛔ HTTP 200 也不等于切成功了：被控端对不认识的键是
                #    **静默忽略**再回 ok —— 主控端若一律报"已切"，
                #    用户看到的和实际生效的就不是一回事。
                try:
                    got = json.loads(body.decode("utf-8", "replace"))
                except Exception:
                    got = {}
                if got and got.get("quality") != int(q):
                    self.statusBar().showMessage(
                        f"画质没切过去：被控端没接受 JPEG {q}", 6000)
                    return
                self.statusBar().showMessage(
                    f"画质已切到 JPEG {q} —— 下一帧生效。画面静止时不推新帧，"
                    "动一下被控端的鼠标就能看到变化", 6000)

        self._http_async("POST", "/config",
                         json.dumps(obj).encode("utf-8"), on_done=on_done)

    def set_fps(self, n: int) -> None:
        """切流畅度：?fps= 在 URL 里必须重连；active_fps 把被控端上限一起抬。"""
        _dbg(f"set_fps n={n} enter")
        n = int(n)
        token = str(self.cam.get("token", "") or "")
        obj = {"active_fps": n}
        if token:
            obj["token"] = token

        def on_done(status: int, body: bytes) -> None:
            if status == 0:
                self.statusBar().showMessage(
                    f"流畅度没切过去：{body.decode('utf-8', 'replace')}", 6000)
            elif status >= 400:
                self.statusBar().showMessage(
                    "流畅度没切过去：被控端拒绝（可能是旧版程序）", 6000)
            else:
                self.statusBar().showMessage(
                    f"流畅度已切到 {n} fps（推流重连中…）。60fps 在高清档可能"
                    "到不了顶：被控端编码预算会自动跳帧保 CPU", 6000)

        self._http_async("POST", "/config",
                         json.dumps(obj).encode("utf-8"), on_done=on_done)
        try:
            _dbg(f"set_fps n={n} set_req_fps")
            self.view.set_req_fps(n)     # URL 里带 ?fps=，立即重连
            _dbg(f"set_fps n={n} set_req_fps done")
        except Exception:
            pass

    # ---- 原画 60fps（H.264 硬编）----
    def set_h264_mode(self, on: bool) -> None:
        """切「原画」：中央视图在 RemoteView(JPEG) 与 H264View 间换。

        ⛔⛔ 2026-10-23 用户实测挂死（[remote] set_h264_mode on=True enter
        之后无任何后续）：旧实现把 `_h264_supported()`（MFT 枚举，COM）
        放在 **UI 线程** —— 驱动异常时无界阻塞，整墙"未响应"。
        现在 on=True 的两道慢检查全部挪进 `_H264Gate` 后台线程；UI 线程
        只保留有界的控件操作（stop 带 2s 超时）。
        """
        _dbg(f"set_h264_mode on={on} enter")
        if getattr(self, "_h264_switching", False):
            _dbg("set_h264_mode re-entry ignored")
            return
        if not on:
            self._h264_wanted = False
            self._h264_off()
            return
        if not _H264_OK or H264View is None:
            self.statusBar().showMessage("原画模式不可用：组件缺失", 6000)
            self.act_h264.setChecked(False)
            return
        if self.cam.get("_h264_view") is not None:
            return
        self._h264_switching = True          # 检查期间也锁重入
        self._h264_wanted = True             # 意图标志：gate 期间可能被取消
        base = self._base()
        _dbg(f"set_h264_mode gate start base={base}")
        g = _H264Gate(base)
        g.gateDone.connect(self._on_h264_gate)
        self._h264_gate = g                  # 持引用防 GC（QThread 铁律）
        g.start()

    def _on_h264_gate(self, ok: bool, why: str, base: str) -> None:
        """后台检查完成（信号 queued 回 UI 线程）。"""
        _dbg(f"set_h264_mode gate done ok={ok} why={why[:80]}")
        self._h264_switching = False
        if not ok:
            self.statusBar().showMessage(f"原画模式不可用：{why}", 6000)
            if self.act_h264.isChecked():
                self.act_h264.setChecked(False)   # 触发 off：_h264_view 为空，无害
            return
        # ⛔ 意图用独立标志判断，别用 act_h264.isChecked()——set_h264_mode
        #    可以不经菜单直接调（e2e 判据就是这么驱动的，2026-10-23 实测）。
        if not getattr(self, "_h264_wanted", False):
            _dbg("set_h264_mode gate ok but wanted=False (cancelled)")
            return
        self._h264_on(base)

    def _h264_on(self, base: str) -> None:
        """检查通过后的视图换装（全部 UI 操作；stop 带 2s 超时）。"""
        if self.cam.get("_h264_view") is not None:
            return
        _dbg("set_h264_mode: stopping jpeg view")
        jpeg_view = self.view
        try:
            jpeg_view.stop()
        except Exception:
            pass
        self._jpeg_view = jpeg_view
        _dbg("set_h264_mode: creating H264View")
        v = H264View(self)
        v.setFocusPolicy(Qt.StrongFocus)
        v.errorOccurred.connect(self._on_h264_error)
        v.frameChanged.connect(self._on_frame_size)
        v.mouseMoved.connect(self._on_view_mouse)
        v.attach(self._sender, self._cursor_mode)
        self.cam["_h264_view"] = v
        self.view = v
        self.setCentralWidget(v)
        _dbg("set_h264_mode: starting h264 stream")
        # ⛔⛔ 帧率 60→30（2026-12-02）：主控端渲染走 CPU 转换 NV12→RGB
        #    （1080p 约 30ms/帧，物理上限 ~30fps），却请求 fps=60 —— 被控端
        #    按 60fps 推全尺寸 H.264，主控端解码跟不上，堆积到 UI 卡死、
        #    甚至把整墙拖到「未响应」（用户报"硬编码 60 帧卡退主控端"）。
        #    30fps 与渲染能力匹配，不卡也不糊。
        v.start(base + "/stream?fps=30&codec=h264", 30)
        v.setFocus()
        self.statusBar().showMessage(
            "原画模式已开启（H.264 硬编，实验性 ~20fps）—— 想回去就再点"
            "一次「画质」菜单里的「原画」", 8000)

    def _h264_off(self) -> None:
        v = self.cam.pop("_h264_view", None)
        if v is None:
            return
        # ⛔ 先松开远端按键/鼠标再停流：拿着鼠标按钮切回 JPEG 会让
        #    被控端永远收到 down 没有 up（项目铁律：视图切走必补
        #    release_all）。release_all 幂等，没按着时是空操作。
        try:
            v.release_all()
        except Exception:
            pass
        try:
            v.stop()
        except Exception:
            pass
        jpeg = getattr(self, "_jpeg_view", None)
        if jpeg is None:
            return
        self.view = jpeg
        self.setCentralWidget(jpeg)
        fps = int(self._fps_actions and self._cur_fps() or 30)
        jpeg.start(self._base() + f"/stream?fps={fps}",
                   str(self.cam.get("aspect", "") or "fit"))
        jpeg.setFocus()
        self.statusBar().showMessage("已回到 JPEG 模式", 4000)

    def _cur_fps(self) -> int:
        for n, a in getattr(self, "_fps_actions", {}).items():
            try:
                if a.isChecked():
                    return int(n)
            except Exception:
                pass
        return 30

    def _probe_h264(self, base: str):
        """问被控端：/stream?codec=h264 在不在。返回 (ok, 原因)。

        ⛔ 只是薄壳：真实现 = 模块级 probe_h264_endpoint（供 _H264Gate
        后台线程调用，两处必须同源）。
        """
        return probe_h264_endpoint(base)

    def _on_h264_error(self, why: str) -> None:
        """原画模式失败：回落 JPEG 并说清原因（不静默）。"""
        try:
            self.act_h264.setChecked(False)      # 触发 set_h264_mode(False)
        except Exception:
            pass
        self.statusBar().showMessage(
            f"原画模式已断开（{why}），已回落 JPEG 模式", 8000)

    # ---- 多显示器 ----
    def _fill_monitors(self, monitors: list, cur: int) -> None:
        """按被控端上报的显示器清单重建「显示器 ▾」菜单。"""
        try:
            self._mon_menu.clear()
            g = QActionGroup(self)
            g.setExclusive(True)
            ms = monitors or []
            if not ms:
                a = self._mon_menu.addAction("（单屏 / 连上后自动列出）")
                a.setEnabled(False)
                return
            for m in ms:
                i = int(m.get("index", 0))
                lbl = (f"显示器 {i + 1}　{m.get('w')}×{m.get('h')}"
                       + ("（主屏）" if m.get("primary") else ""))
                a = QAction(lbl, self, checkable=True)
                a.setChecked(i == int(cur))
                a.triggered.connect(lambda _=False, ii=i: self.set_monitor(ii))
                g.addAction(a)
                self._mon_menu.addAction(a)
            if len(ms) > 1:
                self._mon_menu.addSeparator()
                a = QAction("全部屏（拼成一张）", self, checkable=True)
                a.setChecked(int(cur) < 0)
                a.setToolTip("DXGI 后端一次只能抓一块 output，"
                             "选这项时实际仍按第 1 屏（GDI 后端才真能拼）")
                a.triggered.connect(lambda _=False: self.set_monitor(-1))
                g.addAction(a)
                self._mon_menu.addAction(a)
        except Exception:
            pass

    def refresh_monitors(self) -> None:
        """连上后拉一次 /info 拿显示器清单（失败就保持"单屏"占位，不打扰）。"""
        try:
            if self._closed:
                return
        except Exception:
            pass

        def on_done(status: int, body: bytes) -> None:
            try:
                obj = json.loads(body.decode("utf-8", "replace")) if body else {}
            except Exception:
                obj = {}
            if status and status < 400:
                self._fill_monitors(obj.get("monitors") or [],
                                    obj.get("monitor", 0))
                try:
                    self.act_privacy.setChecked(bool(obj.get("privacy")))
                except Exception:
                    pass
        self._http_async("GET", "/info", b"", on_done=on_done)

    def set_monitor(self, idx: int) -> None:
        obj = {"monitor": int(idx)}
        token = str(self.cam.get("token", "") or "")
        if token:
            obj["token"] = token

        def on_done(status: int, body: bytes) -> None:
            if status == 0:
                self.statusBar().showMessage(f"切显示器失败："
                                             f"{body.decode('utf-8','replace')}", 6000)
                return
            if status >= 400:
                self.statusBar().showMessage(
                    "切显示器被拒绝：被控端可能是旧版程序（换最新 Host.exe）", 7000)
                return
            try:
                got = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                got = {}
            # ⛔ 200 ≠ 生效：越界/后端不支持时对方照样回 ok，必须看回显
            if got.get("monitor_error"):
                self.statusBar().showMessage(
                    f"没切成：{got['monitor_error']}", 8000)
                return
            note = got.get("monitor_note") or ""
            self.statusBar().showMessage(
                f"已切到{'全部屏' if idx < 0 else f'显示器 {idx + 1}'}"
                f"（画面重连中）{('｜' + note) if note else ''}", 7000)
            self.refresh_monitors()

        self._http_async("POST", "/config",
                         json.dumps(obj).encode("utf-8"), on_done=on_done)

    # ---- 隐私模式 ----
    def toggle_privacy(self, on: bool) -> None:
        obj = {"privacy": bool(on)}
        token = str(self.cam.get("token", "") or "")
        if token:
            obj["token"] = token

        def on_done(status: int, body: bytes) -> None:
            if status == 0 or status >= 400:
                self.act_privacy.blockSignals(True)
                self.act_privacy.setChecked(not on)
                self.act_privacy.blockSignals(False)
                self.statusBar().showMessage(
                    "隐私模式没切过去（被控端旧版程序不支持？）", 6000)
                return
            self.statusBar().showMessage(
                "隐私模式已开：被控端只推黑帧（你还能正常操作它）" if on
                else "隐私模式已关", 6000)

        self._http_async("POST", "/config",
                         json.dumps(obj).encode("utf-8"), on_done=on_done)

    # ---- Ctrl+Alt+Del（安全注意序列）----
    def send_sas(self) -> None:
        def on_done(status: int, body: bytes) -> None:
            if status == 0 or status >= 400:
                self.statusBar().showMessage(
                    f"发 Ctrl+Alt+Del 失败：{body.decode('utf-8','replace')}"
                    if status else "发 Ctrl+Alt+Del 失败：连不上被控端", 7000)
                return
            try:
                got = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                got = {}
            self.statusBar().showMessage(
                got.get("msg") or "已发送 Ctrl+Alt+Del", 7000)

        self._http_async("POST", "/sas", b"{}", on_done=on_done)

    # ---- 远程电源（锁屏 / 注销 / 重启 / 关机）----
    def power(self, action: str) -> None:
        """发电源指令。

        ⛔⛔ 这里是**唯一**的发送入口，且必须先过确认框：
        取消/不确认就一个包都不许发 —— 判据（tools/_t_power.py）就是盯着
        「点了关机但没确认 → 被控端绝不能收到任何 /power 请求」这条。
        """
        from PySide6.QtWidgets import QInputDialog, QMessageBox
        label = {"lock": "锁定屏幕", "logoff": "注销",
                 "reboot": "重启", "shutdown": "关机"}.get(action, action)
        force = False
        delay = 0
        if action == "lock":
            # 锁屏不结束任何程序、不丢数据，弹窗反而添乱 —— 直接发。
            ok = True
        else:
            _warn = "对方没保存的工作会丢。"
            _extra = ("关机后这台只能靠「远程唤醒」再叫起来。"
                      if action == "shutdown" else
                      "重启期间画面会断开，恢复后自动重连。"
                      if action == "reboot" else "")
            ok = QMessageBox.question(
                self, f"确认{label}",
                f"确定要{label}「{self.cam.get('name') or self.cam.get('ip', '')}」吗？\n\n"
                f"{_warn}{_extra}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) == QMessageBox.Yes
        if not ok:
            self.statusBar().showMessage(f"已取消{label}", 4000)
            return
        if action in ("reboot", "shutdown"):
            # 给个缓冲时间：默认 30 秒，够对方 Ctrl+S
            sec, ok2 = QInputDialog.getInt(
                self, f"{label}倒计时", "多少秒后执行（0=立刻，最多 600）：",
                30, 0, 600, 5)
            if not ok2:
                self.statusBar().showMessage(f"已取消{label}", 4000)
                return
            delay = int(sec)
            force = QMessageBox.question(
                self, "强制结束程序？",
                "有程序卡着不退出时是否强制结束？（会丢未保存的内容）",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) == QMessageBox.Yes

        def on_done(status: int, body: bytes) -> None:
            if status == 0 or status >= 400:
                why = body.decode("utf-8", "replace")[:120] if status else "连不上被控端"
                self.statusBar().showMessage(f"{label}失败：{why}", 8000)
                return
            try:
                got = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                got = {}
            self.statusBar().showMessage(got.get("msg") or f"已{label}", 8000)

        obj = {"action": action, "force": bool(force), "delay": int(delay)}
        self._http_async("POST", "/power",
                         json.dumps(obj).encode("utf-8"), on_done=on_done)

    def agent_exit(self) -> None:
        """让被控端程序本体退出（升级/换 exe 前用）。

        ⛔ 与 power() 同款纪律：唯一发送入口 + 必须先过确认框，取消就一个包
           都不发。退出后画面离线属预期；开机自启会在下次开机拉起。
        """
        from PySide6.QtWidgets import QMessageBox
        name = self.cam.get("name") or self.cam.get("ip", "")
        ok = QMessageBox.question(
            self, "退出被控端程序",
            f"让「{name}」的被控端程序退出吗？\n\n"
            "只退出程序，不动对方的机器和文件。\n"
            "恢复方式：重启机器（开机自启），或到机器上重新运行被控端程序。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No) == QMessageBox.Yes
        if not ok:
            self.statusBar().showMessage("已取消退出被控端", 4000)
            return

        def on_done(status: int, body: bytes) -> None:
            if status == 0 or status >= 400:
                why = body.decode("utf-8", "replace")[:120] if status \
                    else "连不上被控端"
                self.statusBar().showMessage(f"退出失败：{why}", 8000)
                return
            self.statusBar().showMessage(
                f"已让「{name}」的被控端退出，画面离线后即可换 exe", 8000)

        obj = {"action": "exit"}
        token = str(self.cam.get("token", "") or "")
        if token:
            obj["token"] = token
        self._http_async("POST", "/exit",
                         json.dumps(obj).encode("utf-8"), on_done=on_done)

    # ---- 录屏 ----
    def toggle_record(self, on: bool) -> None:
        if on:
            self._start_record()
        else:
            self._stop_record()

    def _start_record(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        p, _ = QFileDialog.getSaveFileName(
            self, "录到哪个文件", "", "视频 (*.avi)")
        if not p:
            self.act_rec.setChecked(False)
            return
        if not p.lower().endswith(".avi"):
            p += ".avi"
        from .recorder import MjpegAviRecorder
        rec = MjpegAviRecorder(p, fps=float(getattr(self, "_fps", 15) or 15))
        if not rec.open():
            self.act_rec.setChecked(False)
            self.statusBar().showMessage(f"录不了：{rec._err}", 8000)
            return
        self._rec = rec
        # ⛔ 钩子挂在 view 上而不是定时截图：推过来的帧本来就是 JPEG，
        #    直接落盘才是零成本（重新编码一遍 = 每帧多 8ms）。
        self.view.on_frame_bytes = rec.add_frame
        self.statusBar().showMessage(f"● 录制中 → {p}（再点「录制」停止）", 8000)

    def _stop_record(self) -> None:
        rec = getattr(self, "_rec", None)
        self._rec = None
        try:
            self.view.on_frame_bytes = None
        except Exception:
            pass
        self.act_rec.setChecked(False)
        if rec is None:
            return
        r = rec.close()
        mb = (r.get("bytes", 0) / 1024 / 1024)
        self.statusBar().showMessage(
            f"录制完成：{r.get('frames', 0)} 帧 · {r.get('seconds', 0)}s · "
            f"{mb:.1f}MB → {r.get('path','')}", 10000)

    # ---- 声音 ----
    def toggle_audio(self, on: bool) -> None:
        if on:
            self._audio = _AudioPlayer(self._base() + "/audio")
            self._audio.error.connect(
                lambda m: self.statusBar().showMessage(m, 8000))
            self._audio.start()
            self.statusBar().showMessage("被控端系统声音已开启", 3000)
        else:
            p, self._audio = self._audio, None
            if p is not None:
                # ⛔⛔ 绝不能 `p.wait(2000)`：这是 UI 线程，音频线程还卡在
                #    网络 read / 扬声器写缓冲上，等 2 秒 == 界面冻 2 秒
                #    （用户点"关闭声音"后整个窗口失去响应）。
                #    走统一的「短等 + 托管」：250ms 内没退就交给后台自己走完。
                _release_thread(p)
            self.statusBar().showMessage("被控端声音已关闭", 3000)

    # ---- 剪贴板 ----
    def push_clipboard(self) -> None:
        """把本机剪贴板推到被控端。图片优先（见 _on_local_clip 的说明）。"""
        b64, sha = _local_clip_image()
        if b64:
            self._clip_last_sent_img = sha
            self._push_async({"image_png_b64": b64},
                             "已把本机剪贴板图片发给被控端，Ctrl+V 即可粘贴",
                             "图片")
            return
        text = QApplication.clipboard().text()
        if not text:
            self.statusBar().showMessage("本机剪贴板是空的（也没有图片）", 3000)
            return
        self._clip_last_sent = text
        self._push_async({"text": text},
                         f"已把本机剪贴板（{len(text)} 字符）发给被控端，"
                         "被控端 Ctrl+V 即可粘贴", "剪贴板")

    def pull_clipboard(self) -> None:
        """手动把被控端剪贴板搬回本机。

        ⛔ 两个坑（都是"看着能用、实际有暗病"那类）：
        1. **不能同步 GET**：被控端不响应时卡满 3 秒 timeout，UI 线程直接
           冻住 —— 与 `_push_async` 的 wait 是同一个病根。
        2. 拿到内容后必须走 `_on_remote_clip(force=True)` **统一记账**。
           以前这里自己 `setImage/setText`，记账是空的 → 写入触发的
           `dataChanged` 会把刚取回的内容**原样推回被控端**，还把
           `_clip_last_sent_img` 污染成这张旧图；之后用户真复制新内容时，
           去重判据拿这张旧图去比，新内容反而推不过去（10-07 那个
           "第二张复制不上"的变体）。
        """
        self.statusBar().showMessage("正在取被控端剪贴板…", 3000)

        def on_done(status: int, body: bytes) -> None:
            if status != 200:
                self.statusBar().showMessage(
                    "取不到被控端剪贴板" + ("" if status == 0
                                            else f"（HTTP {status}）"), 6000)
                return
            try:
                obj = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                obj = {}
            b64 = str(obj.get("image_png_b64", "") or "")
            sha = str(obj.get("image_sha", "") or "")
            text = str(obj.get("text", "") or "")
            if not b64 and not text:
                self.statusBar().showMessage(
                    "被控端剪贴板没有文本也没有图片", 3000)
                return
            self._on_remote_clip(text, b64, sha, force=True)

        self._http_async("GET", "/clipboard", timeout=3.0, on_done=on_done)

    # ---- 文件 ----
    def send_file(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要发到被控端的文件（可多选）")
        if paths:
            self.drop_files(paths)

    # ---- 拖文件进来 = 直接传（向日葵/UU 同款） ----
    def dragEnterEvent(self, ev) -> None:
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
        else:
            super().dragEnterEvent(ev)

    def dragMoveEvent(self, ev) -> None:
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
        else:
            super().dragMoveEvent(ev)

    def dropEvent(self, ev) -> None:
        paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.isLocalFile()]
        files = [p for p in paths if os.path.isfile(p)]
        if not files:
            super().dropEvent(ev)
            return
        ev.acceptProposedAction()
        self.drop_files(files)

    def drop_files(self, paths: list) -> None:
        """把一个或多个文件传到被控端桌面（拖进来或「传文件…」都走这里）。"""
        self._up_queue = [p for p in paths if os.path.isfile(p)]
        if not self._up_queue:
            return
        self._upload_next()

    def _upload_next(self) -> None:
        q = getattr(self, "_up_queue", None)
        if not q:
            return
        path = q.pop(0)
        left = len(q)
        name = os.path.basename(path)
        try:
            total = os.path.getsize(path)
        except OSError as e:
            QMessageBox.warning(self, "传文件", f"读不了 {name}：{e}")
            self._upload_next()
            return

        #⛔ 用**字节**当进度单位，不要用百分比。
        #   百分比在 QProgressDialog 里是整数：大文件传 30 秒，
        #   前 20 秒都显示同一个数字（0 或 1），用户看着就是"卡住了"。
        dlg = QProgressDialog(f"正在发送 {name}", "取消", 0, total, self)
        dlg.setWindowTitle("传文件到被控端")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(True)
        dlg.setAutoReset(False)
        dlg.setValue(0)
        dlg.setLabelText(
            f"正在发送 {name}（0 / {_fmt_size(total)}"
            + (f"，还剩 {left} 个" if left else "") + "）")

        t0 = time.time()
        last = [0, 0.0]                    # (上次字节, 上次时刻) 算瞬时速度

        def on_prog(done: int, tot: int) -> None:
            now = time.time()
            # 速度：与上次采样比，不用平均速度（平均速度在末尾会突然掉到 0）
            if now - last[1] >= 0.25 and done > last[0]:
                spd = (done - last[0]) / (now - last[1])
                last[0], last[1] = done, now
            elif last[1] == 0.0 and done > 0:
                # 第一次回调：先建立采样基准，否则用它算"平均速度"，
                # 会因为分母几乎是 0 而显示 0 字节/秒（用户以为没在传）
                last[0], last[1] = done, now
                spd = 0.0
            else:
                spd = done / max(0.001, now - t0)
            dlg.setValue(min(done, tot))
            left_txt = ""
            if spd > 1 and done < tot:
                eta = (tot - done) / spd
                left_txt = (f"，剩余 {int(eta) // 60}:{int(eta) % 60:02d}"
                            if eta >= 1 else "，即将完成")
            spd_txt = f"{_fmt_size(int(spd))}/秒" if spd >= 1 else "测速中"
            dlg.setLabelText(
                f"正在发送 {name}（{_fmt_size(done)} / {_fmt_size(tot)}"
                f"，{_fmt_pct(done, tot)}，{spd_txt}{left_txt}）")

        def on_done(ok: bool, msg: str) -> None:
            dlg.close()
            dlg.deleteLater()
            secs = time.time() - t0
            if ok:
                try:
                    info = json.loads(msg)
                    where = info.get("path", "?")
                except Exception:
                    where = "被控端桌面"
                self.statusBar().showMessage(
                    f"已发送 {name}（{_fmt_size(total)}，{secs:.1f} 秒），"
                    f"位置：{where}", 10000)
            else:
                #⛔ 失败要说明白"没发出去"，并清掉半截文件。
                #   只说"发送失败"用户会反复重试，留下一堆 0 字节文件。
                try:
                    detail = json.loads(msg).get("error", msg)
                except Exception:
                    detail = msg
                QMessageBox.warning(
                    self, "传文件",
                    f"{name} 发送失败（{secs:.1f} 秒后中断）\n\n{detail}\n\n"
                    "文件没有完整传到被控端。")
            self._upload_next()            # 队列里还有就接着发

        up = _FileUploader(self._base(), str(self.cam.get("token", "") or ""),
                           path)
        up.progress.connect(on_prog)
        up.done.connect(on_done)
        dlg.canceled.connect(up.stop)
        self._uploader = up
        up.start()

    # ---- 剪贴板双向同步 ----
    def _init_clip_sync(self) -> None:
        """本机复制 → 自动发到被控端；被控端复制 → 自动拿回本机。

        回环防护：从被控端取回后写本机剪贴板，会触发 dataChanged，
        若不记一笔就会又发回去 —— 两边内容一样倒也无害，但会一直刷请求。
        """
        self._clip_sync = True
        self._clip_last_sent = ""
        self._clip_last_got = ""
        self._clip_ignore = ""           # 这个文本是刚取回的，别当成本机复制
        self._clip_last_sent_img = ""    # 已发出的图片 sha（本机侧，防重复推）
        self._clip_last_got_img = ""     # 已取回图片的**本机侧** sha（防回环）
        # ⛔⛔ 已取回图片的 **agent 侧** sha，必须与上面那个分开存：
        #    agent 的 PNG 由 PIL 编码，本机的是 Qt 编码，同一张图两个 sha
        #    永不相等（实测 800×600 渐变图：agent 侧 0016bb6b…/8700B，
        #    本机侧 4b1768d3…/2951B）。拿"本机侧 sha"去和 agent 传来的
        #    sha 比 → 判据恒为假 → 轮询线程每 1.5 秒就把同一张图重写
        #    一遍本机剪贴板；用户复制第二张图时剪贴板被系统抢回第一张，
        #    第二张永远传不过去（dataChanged 还会被反复触发）。
        self._clip_got_agent_sha = ""
        self._clip_pusher = None         # 图片推送线程（绝不占用 UI 线程）
        self._clip_pending = None        # 待发内容（只留最新一张，见 _push_async）
        self._clip_writing = False       # 正在写回本机剪贴板（见 _write_local_clip）
        # ⛔⛔ 切换被控端 = 关旧窗 + 开新窗，新窗记账是全新空值，而本机
        #   剪贴板内容**没变** → dataChanged 不会触发 → 新被控端收不到
        #   主控端已有的剪贴板（用户报"新的被控端被控制时传不到"）。
        #   修：首帧到达（真连上）后主动推一次，且只推这一次（force=True
        #   跳过去重记账，但要防回环——见 _push_initial_clip 里单独处理）。
        self._clip_initial_pushed = False
        try:
            QApplication.clipboard().dataChanged.connect(self._on_local_clip)
        except Exception:
            pass
        self._clip_worker = _ClipWorker(self._base())
        self._clip_worker.got.connect(self._on_remote_clip)
        self._clip_worker.files.connect(self._on_remote_files)
        self._clip_worker.start()

    def toggle_clip_sync(self, on: bool) -> None:
        self._clip_sync = bool(on)
        try:
            if self._clip_worker is not None:
                if on:
                    self._clip_worker.start()
                else:
                    self._clip_worker.stop()
        except Exception:
            pass
        self.statusBar().showMessage(
            "剪贴板双向同步已开：本机 Ctrl+C → 被控端直接 Ctrl+V" if on
            else "剪贴板同步已关（可用「发剪贴板 / 取剪贴板」手动搬）", 4000)

    def _push_initial_clip(self) -> None:
        """首帧到达（真连上新被控端）后，主动把本机剪贴板推一次。

        解决"切换被控端后剪贴板传不到新机器"：新窗口记账为空 + 本机
        剪贴板没变 → dataChanged 不触发。这里在连接建立后补推一次。

        ⛔ 回环防护必须保留：只推**当前剪贴板真实内容**，且推完记进
        `_clip_last_sent/_clip_last_sent_img`，这样之后本机再复制新内容
        仍能正常去重推送，不会因为初始这次推送漏记而重复刷。
        """
        if self._clip_initial_pushed:
            return
        self._clip_initial_pushed = True
        if not self._clip_sync:
            return
        # 延迟一点，确保 /clipboard 端点已就绪（agent 侧 HTTP 已监听）
        try:
            from PySide6.QtCore import QTimer as _QT
            _QT.singleShot(600, self._do_initial_clip_push)
        except Exception:
            pass

    def _do_initial_clip_push(self) -> None:
        """真正执行初始推送（图片优先，与 push_clipboard 同口径）。"""
        if not self._clip_sync:
            return
        try:
            b64, sha = _local_clip_image()
        except Exception:
            b64, sha = "", ""
        if b64:
            if sha == self._clip_last_sent_img or sha == self._clip_last_got_img:
                return
            self._clip_last_sent_img = sha
            self._clip_last_sent = ""
            self._push_async({"image_png_b64": b64},
                             "剪贴板图片已同步到被控端，直接 Ctrl+V 粘贴", "图片")
            return
        try:
            text = QApplication.clipboard().text()
        except Exception:
            return
        if not text or text == self._clip_ignore or text == self._clip_last_sent:
            return
        self._clip_last_sent = text
        self._push_async({"text": text},
                         f"剪贴板已同步到被控端（{len(text)} 字）", "剪贴板")

    def _push_async(self, payload: dict, ok_msg: str, tag: str) -> None:
        """把剪贴板内容排进推送队列（图片绝不能同步发，见 _ClipPusher）。

        ⛔⛔ **这里绝不能 wait()**。调用方 `_on_local_clip` 是 Qt 的
        `dataChanged` 回调，跑在 **UI 线程**。上一张 1~3MB 的截图还在
        传（局域网 1~3 秒，慢被控端更久）时，`wait(5000)` 会把整个控制
        窗口冻住 —— 用户复制第二张的瞬间界面就假死，鼠标键盘全无响应。
        实测：假被控端慢 2 秒时，第二次调用阻塞 **2006ms**（见
        `tools/_clip_push_ui_block_test.py`）。

        ✅ 正确做法：**只留最新一张** + 上一个跑完再发下一张。
        剪贴板的语义本来就是"用户最后一次复制的内容"，中间的旧图
        推过去也没意义，所以队列深度为 1，不做堆积。
        """
        self._clip_pending = (payload, ok_msg, tag)
        self._clip_flush()

    def _clip_flush(self) -> None:
        """队列里还有待发内容且当前没有线程在跑 → 发出去。"""
        p = getattr(self, "_clip_pusher", None)
        if p is not None:
            try:
                if p.isRunning():
                    return          # 上一个还没发完，等它的 done 回调再来叫
            except Exception:
                pass
            self._clip_pusher = None
        item = getattr(self, "_clip_pending", None)
        if not item:
            return
        self._clip_pending = None
        payload, ok_msg, tag = item

        def on_done(ok: bool, err: str) -> None:
            if ok:
                self.statusBar().showMessage(ok_msg, 3000)
            else:
                # 失败要把记账退回去，否则这一张内容永远不会再推第二次
                if "image_png_b64" in payload:
                    self._clip_last_sent_img = ""
                else:
                    self._clip_last_sent = ""
                self.statusBar().showMessage(f"{tag}没同步过去：{err}", 6000)
            # ⛔ 必须先清引用再 flush：done 是在 run() **内部** emit 的，
            #    此刻线程可能还没真正结束，isRunning() 仍是 True；
            #    不清引用就 flush 会永远卡在"上一个还在跑"。
            if self._clip_pusher is p:
                self._clip_pusher = None
            self._clip_flush()      # 排队的那张接着发

        p = _ClipPusher(self._base(), str(self.cam.get("token", "") or ""),
                        payload, self)
        p.done.connect(on_done)
        p.finished.connect(p.deleteLater)   # 线程真正结束后才安全析构
        self._clip_pusher = p
        p.start()

    def _write_local_clip(self, put) -> bool:
        """写本机剪贴板，并**压住**这次写入触发的 dataChanged。

        ⛔⛔ 为什么要这个标志：`QClipboard` 的 `dataChanged` 在**同一线程**
        里是 **direct 连接**（同步调用），也就是说 `setImage()` 还没返回，
        `_on_local_clip` 就已经跑完了 —— 而"这次是刚从被控端取回的"那笔
        记账是在 setImage **之后**才写的。结果：回环判据读到的还是上一张
        的账 → 恒为假 → 刚取回的图被立刻原样推回被控端（实测：手动取一次
        剪贴板，服务端紧接着就收到一次 POST /clipboard）。
        这跟 10-07 那个"第二张复制不上"是同一个病根的第三条分支：
        sha 记账再怎么对齐，也堵不住"回调比记账先跑"。

        ✅ 用"正在写回"标志显式压掉，比依赖 sha 相等可靠得多。
        ⛔ 置位必须配 finally 复位（MEMORY：漏了会让剪贴板同步永久失灵）。
        """
        self._clip_writing = True
        try:
            put()
            return True
        except Exception as e:
            # ⛔ 不能静默 return：写不进剪贴板时用户只会看到
            #    "点了取剪贴板却没反应"，日志里一行都没有。
            self.statusBar().showMessage(f"写本机剪贴板失败：{e}", 6000)
            return False
        finally:
            self._clip_writing = False

    def _on_local_clip(self) -> None:
        """本机剪贴板变了 → 推给被控端（文本与图片二选一）。

        ⛔ 顺序：**图片优先**。从网页/截图工具复制时，剪贴板里常常
        文本和图片同时存在（比如 Office 单元格里"文字+图片"、浏览器
        富文本）。若先发文本，EmptyClipboard 就把图片清掉了，被控端
        粘出来只有字 —— 用户要的图片永远过不去。
        """
        if not self._clip_sync:
            return
        if getattr(self, "_clip_writing", False):
            return          # 是我们自己刚写进去的，不是用户复制的
        try:
            b64, sha = _local_clip_image()
        except Exception:
            b64, sha = "", ""
        if b64:
            if sha == self._clip_last_sent_img or sha == self._clip_last_got_img:
                #  后者：从被控端取回来的图，本机剪贴板也变了，别再推回去
                return
            self._clip_last_sent_img = sha
            self._clip_last_sent = ""
            self._push_async({"image_png_b64": b64},
                             "剪贴板图片已同步到被控端，直接 Ctrl+V 粘贴", "图片")
            return
        try:
            text = QApplication.clipboard().text()
        except Exception:
            return
        if not text or text == self._clip_ignore or text == self._clip_last_sent:
            return
        self._clip_last_sent = text
        self._push_async({"text": text},
                         f"剪贴板已同步到被控端（{len(text)} 字）", "剪贴板")

    def _on_remote_clip(self, text: str, img_b64: str = "",
                        img_sha: str = "", force: bool = False) -> None:
        """被控端剪贴板变了 → 写回本机。

        `force=True` 给**手动「取剪贴板」**用：那时不能走去重（用户就是要
        再取一次），也不能看同步开关（工具栏按钮在同步关闭时也要能用）。
        ⛔ 但记账必须照做 —— 手动拉取若绕过这里自己 setImage/setText，
        记账是空的，dataChanged 会把刚取回的内容原样推回被控端。
        """
        if not force and not self._clip_sync:
            return
        if img_b64:
            # ⛔⛔ 去重判据必须用 **agent 侧** 的 sha（就是随包送来的
            #    img_sha），拿本机侧 sha 比是恒假的 —— 两个 sha 空间
            #    不同（Qt 编码 vs PIL 编码）。判据恒假的后果不是"多写
            #    一次 clipboard"这么轻：每 1.5 秒一轮轮询都会把同一张图
            #    重新 setImage 一次，用户复制第二张图时剪贴板被系统抢回
            #    第一张，第二张永远过不去。
            if not force and (not img_sha
                              or img_sha == self._clip_got_agent_sha):
                return
            img = _png_b64_to_qimage(img_b64)
            if img is None or img.isNull():
                self.statusBar().showMessage("被控端图片解不开（数据异常）", 5000)
                return
            if not self._write_local_clip(
                    lambda: QApplication.clipboard().setImage(img)):
                return
            self._clip_got_agent_sha = img_sha
            #⛔⛔ 回环记账必须用**本机侧**的 sha，不能直接存 agent 的
            #   img_sha。Qt 把图写进剪贴板时会用自己的编码器重新压一遍，
            #   两边 sha 永不相等 → 记了也等于没记 → setImage 触发的
            #   dataChanged 会把这张刚取回的图再推回去，两台机器对着推。
            #   Qt 在本进程内读回是稳定的（同一编码器），这里现读一次。
            self._clip_last_got_img = _local_clip_image()[1] or img_sha
            self.statusBar().showMessage(
                f"已取回被控端剪贴板图片（{img.width()}×{img.height()}），"
                "本机可直接 Ctrl+V", 3000)
            return
        if not force and (not text or text == self._clip_last_got):
            return
        self._clip_last_got = text
        def _put_text() -> None:
            if QApplication.clipboard().text() == text:
                return
            self._clip_ignore = text        # 抑制回环
            QApplication.clipboard().setText(text)
        if not self._write_local_clip(_put_text):
            return
        self.statusBar().showMessage(
            f"已取回被控端剪贴板（{len(text)} 字），本机可直接 Ctrl+V", 3000)

    # ---- 被控端复制了文件（CF_HDROP）→ 提示走下载通道 ----
    def _on_remote_files(self, files: list) -> None:
        """被控端剪贴板里出现了文件 —— 只报路径，内容走「取文件」下载。

        ⛔ 为什么不自动下载：自动把别人机器上的文件拉到本机是越权动作
        （万一人家剪贴板里是一个私密文件夹）。提示 + 用户手动选，和
        RustDesk 的「文件传输」页同思路。
        """
        if not files:
            return
        n = len(files)
        first = os.path.basename(files[0].rstrip("\\/")) or files[0]
        more = f" 等 {n} 个文件" if n > 1 else ""
        self.statusBar().showMessage(
            f"被控端复制了：{first}{more} —— 用「从被控端取文件…」"
            "(Ctrl+Alt+G) 可下载到本机", 8000)

    def fetch_file(self) -> None:
        """「从被控端取文件…」：浏览被控端文件系统，挑一个下载到本机。"""
        dlg = _FetchDialog(self._base(),
                           str(self.cam.get("token", "") or ""), self)
        if dlg.exec() != QDialog.Accepted or not dlg.chosen:
            return
        remote = dlg.chosen
        default_dir = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.isdir(default_dir):
            default_dir = os.path.expanduser("~")
        default = os.path.join(default_dir, os.path.basename(remote))
        target, _ = QFileDialog.getSaveFileName(self, "保存到本机", default)
        if not target:
            return

        total = [0]                        # Content-Length 到手前先显示"测速中"
        t0 = time.time()
        last = [0, 0.0]
        pdlg = QProgressDialog(f"正在接收 {os.path.basename(remote)}",
                               "取消", 0, 1, self)
        pdlg.setWindowTitle("从被控端取文件")
        pdlg.setWindowModality(Qt.WindowModal)
        pdlg.setMinimumDuration(0)
        pdlg.setAutoClose(True)
        pdlg.setAutoReset(False)
        pdlg.setValue(1)                   # 忙态（总量未知时进度条来回扫）

        def on_prog(done: int, tot: int) -> None:
            if tot > 0:
                total[0] = tot
                if pdlg.maximum() != tot:
                    pdlg.setRange(0, tot)
                now = time.time()
                if now - last[1] >= 0.25 and done > last[0]:
                    spd = (done - last[0]) / (now - last[1])
                    last[0], last[1] = done, now
                elif last[1] == 0.0 and done > 0:
                    last[0], last[1] = done, now
                    spd = 0.0
                else:
                    spd = done / max(0.001, now - t0)
                pdlg.setValue(min(done, tot))
                spd_txt = f"{_fmt_size(int(spd))}/秒" if spd >= 1 else "测速中"
                pdlg.setLabelText(
                    f"正在接收 {os.path.basename(remote)}"
                    f"（{_fmt_size(done)} / {_fmt_size(tot)}，{spd_txt}）")

        def on_done(ok: bool, msg: str) -> None:
            pdlg.close()
            pdlg.deleteLater()
            secs = time.time() - t0
            if ok:
                try:
                    size = json.loads(msg).get("size", 0)
                except Exception:
                    size = 0
                self.statusBar().showMessage(
                    f"已取回 {os.path.basename(remote)}"
                    f"（{_fmt_size(int(size))}，{secs:.1f} 秒）→ {target}", 10000)
            else:
                try:
                    detail = json.loads(msg).get("error", msg)
                except Exception:
                    detail = msg
                QMessageBox.warning(
                    self, "从被控端取文件",
                    f"{os.path.basename(remote)} 下载失败"
                    f"（{secs:.1f} 秒后中断）\n\n{detail}\n\n"
                    "本机的半截文件已删除。")

        dl = _FileDownloader(self._base(),
                             str(self.cam.get("token", "") or ""),
                             remote, target)
        dl.progress.connect(on_prog)
        dl.done.connect(on_done)
        pdlg.canceled.connect(dl.stop)
        self._downloader = dl              # 防 GC（QThread 被回收时 running 会 abort）
        dl.start()

    # ---- 被控端截图 ----
    def save_snapshot(self) -> None:
        """保存被控端截图。

        ⛔ GET /snapshot 是 5 秒 timeout，同步发会把 UI 冻住 5 秒
        （被控端正在忙/失联时必现）→ 走后台线程，拿到 JPEG 再弹保存框。
        ⛔ 保存失败用状态栏说，不用 QMessageBox：模态框在自动化环境里
        没人点确定会永久阻塞（10-07 踩过）。
        """
        def on_done(status: int, body: bytes) -> None:
            if status != 200 or not body[:3] == b"\xff\xd8\xff":
                self.statusBar().showMessage("拿不到被控端截图", 6000)
                return
            default = time.strftime("被控端截图_%Y%m%d_%H%M%S.jpg")
            path, _ = QFileDialog.getSaveFileName(self, "保存被控端截图",
                                                  default, "JPEG (*.jpg)")
            if not path:
                return
            try:
                with open(path, "wb") as f:
                    f.write(body)
                self.statusBar().showMessage(f"截图已保存：{path}", 6000)
            except Exception as e:
                self.statusBar().showMessage(f"截图保存失败：{e}", 6000)

        self._http_async("GET", "/snapshot", timeout=5.0, on_done=on_done)

    # ---- HUD ----
    def _on_rtt(self, ms: float) -> None:
        self._rtt = ms

    def _on_control_info(self, info: dict) -> None:
        """把「还有谁在控制这台」常驻显示在 HUD 里（不刷弹窗）。

        ⛔ 以前只有一条 8 秒就消失的状态栏消息，用户一低头就错过了；
           而且用 peers.control（按帧率猜）会在降档时误消失。
        """
        try:
            n = int((info or {}).get("n", 0) or 0)
            names = [str(x) for x in ((info or {}).get("names") or [])]
        except Exception:
            return
        # 收到过名单 = 被控端能说清"是谁"了，_on_control_count 的老提示就别再插嘴
        self._ctrl_info_live = True
        me = client_name()
        others = [x for x in names if x.lower() != me.lower()]
        txt = ""
        col = "#9fb0c0"
        if others:
            txt = f"⚠ {len(others)} 个主控端也在控制：{ '、'.join(others[:2]) }"
            col = "#e53935"
        elif n <= 0:
            # 自己还没发过指令（刚打开窗口）＝ 暂时没人控制，不必提示
            txt = ""
        if txt == getattr(self, "_ctrl_txt", ""):
            return
        self._ctrl_txt = txt
        if not hasattr(self, "_ctrl_lbl"):
            self._ctrl_lbl = QLabel("", self)
            self._ctrl_lbl.setStyleSheet("padding:0 8px; font-size:12px;")
            self.statusBar().addPermanentWidget(self._ctrl_lbl)
        self._ctrl_lbl.setText(txt)
        self._ctrl_lbl.setStyleSheet(
            f"color:{col}; padding:0 8px; font-size:12px;"
            + (" font-weight:600;" if others else ""))

    def _on_control_count(self, n: int) -> None:
        """多主控争抢感知：control>1 说明除自己外还有别人在控制这台被控。

        只在数量**变化**时提示一次（每 2 秒轮询，不刷屏）。不阻止操作——
        多主控同时控制时输入是叠加的（谁发谁生效），但必须让用户知道
        有另一双"手"也在动这台机器，避免互相拆台还不自知。
        """
        prev = int(getattr(self, "_ctrl_seen", 0) or 0)
        self._ctrl_seen = n
        if getattr(self, "_ctrl_info_live", False):
            # 新被控端已能用 controls 说清"是谁在控制"，常驻标签是唯一出口。
            # ⛔ 这里再来一条 8 秒消息 = 同一事实两套 UI（用户已反馈 UI 混乱）。
            return
        if n > 1 and n != prev:
            self.statusBar().showMessage(
                f"⚠ 已有 {n} 个主控端正在控制这台被控端（含本机）——"
                "多人同时操作会互相干扰", 8000)
            self.statusBar().setStyleSheet(
                "QStatusBar{color:#e53935;font-weight:600;}")
        elif n <= 1 and prev > 1:
            # 其他控制者退出了，恢复正常样式
            try:
                self.statusBar().setStyleSheet("")
            except Exception:
                pass

    def _update_hud(self) -> None:
        v = self.view
        df = v._frames_in - self._hud_f
        db = v._bytes_in - self._hud_b
        self._hud_f, self._hud_b = v._frames_in, v._bytes_in
        if self._rtt >= 0:
            txt = f"{self._rtt:.1f}ms"
            # ⛔ 局域网有线基准实测 1.7ms（回环 0.7ms）。RTT 是"输入链路"的体温计：
            #    >10ms 的几种真因都与被控端无关——① 主控端是旧版 exe（没关 Nagle，
            #    每个 /input 被延迟 ACK 扣 40~70ms，手感就是"慢半拍"）；② 主控端
            #    走 WiFi；③ 主控端装了 VPN/TUN 把局域网劫持了。给出可执行的下一步，
            #    别只写个数字让用户猜。
            if self._rtt > 10.0:
                col, tip = "#e53935", (
                    f"输入延迟 {self._rtt:.1f}ms（局域网有线正常应 ≈1~3ms）——多半是：\n"
                    "① 这台主控端还是旧版 exe（旧版没关 Nagle，指令要等 40~70ms）→ 换最新 ControlWallWall.exe\n"
                    "② 这台机器连的是 WiFi\n"
                    "③ 这台机器开了 VPN / 代理（TUN 会劫持局域网）")
            elif self._rtt > 3.0:
                col, tip = "#f0a020", (
                    f"输入延迟 {self._rtt:.1f}ms，略高于有线基准(≈1~3ms)。\n"
                    "若手感发飘：检查主控端是否 WiFi，或是否装了 VPN/代理。")
            else:
                col, tip = "#9fb0c0", f"输入延迟 {self._rtt:.1f}ms（正常）"
            rtt = txt
        else:
            rtt, col = "失联", "#e53935"
            tip = "收不到被控端应答：检查被控端是否在运行、防火墙是否放行 TCP 27610"
        self._hud_lbl.setText(f"{df} fps · {db / 1024:.0f} KB/s · {rtt}")
        self._hud_lbl.setStyleSheet(
            f"color:{col}; padding:0 8px; font-size:12px;"
            + (" font-weight:600;" if col == "#e53935" else ""))
        # 画面帧率低是"慢半拍"的另半边：直接告诉用户去哪儿调。
        if df > 0 and df < 12:
            tip += (f"\n\n画面 {df} fps 偏低：点工具栏「画质 ▾ → 流畅度」选 30/60 fps"
                    "（画面完全静止时不推帧属正常，动一下再看）")
        self._hud_lbl.setToolTip(tip)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            self._toolbar.show()
            self._tb_timer.stop()
        else:
            self.showFullScreen()
            self._toolbar.hide()      # 全屏=完全控制：工具栏收起，鼠标到顶边再出来

    # ---- 全屏时工具栏自动收起/展开（照 RustDesk 顶部悬浮工具栏） ----
    def _auto_hide_toolbar(self) -> None:
        if self.isFullScreen():
            self._toolbar.hide()

    def _on_view_mouse(self, x: int, y: int) -> None:
        if not self.isFullScreen():
            return
        if y <= 48:
            if self._toolbar.isHidden():
                self._toolbar.show()
            self._tb_timer.start(2500)     # 2.5s 没再碰顶边就收回去
        elif y > 96 and not self._toolbar.isHidden() and not self._tb_timer.isActive():
            self._toolbar.hide()

    # ---- 画面自适应（首帧按画面比例开窗，别一上来就变形） ----
    def _on_frame_size(self, w: int, h: int) -> None:
        self.statusBar().showMessage(f"被控端画面 {w}×{h}", 3000)
        # 首帧到 = 真连上了：这时才去问显示器清单（连不上问了也白问）
        if not self._mon_loaded:
            self._mon_loaded = True
            try:
                from PySide6.QtCore import QTimer as _QT
                _QT.singleShot(400, self.refresh_monitors)
            except Exception:
                pass
        # 首帧到 = 真连上了：主动把本机剪贴板推一次给这个新被控端
        #（切换被控端后，新窗口收不到"没变化"的剪贴板，必须补推一次）
        try:
            if not self._clip_initial_pushed:
                self._push_initial_clip()
        except Exception:
            pass
        if self._fitted or w <= 0 or h <= 0 or self.isFullScreen():
            return
        self._fitted = True
        try:
            from PySide6.QtWidgets import QApplication
            scr = QApplication.primaryScreen().availableGeometry()
            scale = min((scr.width() - 120) / w, (scr.height() - 160) / h, 1.0)
            self.resize(max(640, int(w * scale)), max(360, int(h * scale)))
        except Exception:
            pass

    def _on_error(self, msg: str) -> None:
        self.statusBar().showMessage(msg, 8000)
        self.statusBar().setStyleSheet("QStatusBar{color:#e53935;font-weight:600;}")

    # ---- 键盘：一切归被控端（含 Esc / Alt+F4），本机只留 F11 与 Ctrl+Alt+Q ----
    def keyPressEvent(self, ev) -> None:
        k = ev.key()
        mod = ev.modifiers()
        if k == Qt.Key_F11:
            self.toggle_fullscreen()
            return
        # 断开控制：Ctrl+Alt+Q（不占用被控端任何单键）
        if k == Qt.Key_Q and (mod & Qt.ControlModifier) and (mod & Qt.AltModifier):
            self.close()
            return
        # ⛔ 下面这两个曾经是"退出控制"的快捷键，现在都归被控端：
        #    Esc     -> 被控端（退出全屏/关对话框，跟本地机器上按 Esc 一样）
        #    Alt+F4  -> 被控端（关被控端当前窗口；关本窗口请用 × 或 Ctrl+Alt+Q）
        name = self._key_name(ev)
        if not name:
            super().keyPressEvent(ev)
            return
        if is_local_key(name, mods_from_qt(ev.modifiers()), self._local_win):
            super().keyPressEvent(ev)
            return
        # 本地命令（Ctrl+Alt+X）：主控端自己执行，不转发（钩子装不上的兜底路径）
        cmd = local_command(name, mods_from_qt(ev.modifiers()))
        if cmd is not None:
            if not ev.isAutoRepeat():
                self._run_local_command(cmd)
            ev.accept()
            return
        if ev.isAutoRepeat():
            # 远端注入的 down 不会被系统重复：发 N 次 down + 1 次 up 会让
            # 远端按住状态错乱、打字连出一片
            ev.accept()
            return
        self._remote_down[k] = name     # 记住按下用的名字，保证松的是同一个键
        self.view.send({"op": "key", "key": name, "down": True})
        ev.accept()

    def keyReleaseEvent(self, ev) -> None:
        k = ev.key()
        if k == Qt.Key_F11:
            super().keyReleaseEvent(ev)
            return
        name = self._remote_down.pop(k, None) or self._key_name(ev)
        if not name:
            super().keyReleaseEvent(ev)
            return
        if is_local_key(name, mods_from_qt(ev.modifiers()), self._local_win):
            super().keyReleaseEvent(ev)
            return
        # 本地命令的松开：不转发（按下就没发，发个孤儿 up 没意义还污染远端）
        if local_command(name, mods_from_qt(ev.modifiers())) is not None:
            super().keyReleaseEvent(ev)
            return
        self.view.send({"op": "key", "key": name, "down": False})
        ev.accept()

    @staticmethod
    def _capslock_on() -> bool:
        try:
            import ctypes
            return bool(ctypes.WinDLL("user32").GetKeyState(0x14) & 1)
        except Exception:
            return False

    @classmethod
    def _key_name(cls, ev) -> str:
        """Qt 事件 -> agent 键名。

        ⛔ 两个坑（真机实测抓出来的）：
        1. Qt 的键码**不带大小写信息**：Key_H 永远翻译成 "h"。不补回大写的话，
           被控端收到的全是小写（打 'Hello' 出来 'hello'）。按 Shift / CapsLock
           决定大小写 —— 大写/上档字符由 agent 侧的 _SHIFTED 表补 Shift 发出。
        2. 以前只收 ord<128 的可打印字符，中文直接被丢（打 '世界' 出来是空格）。
           被控端 agent 走 pynput unicode 路径是支持中文的，放行所有可打印字符。
           Ctrl/Alt 组合时 text 是控制字符（\x01…），那种必须挡掉。
        """
        name = qt_key_name(ev.key())
        if name and len(name) == 1 and name.isalpha():
            shift = bool(ev.modifiers() & Qt.ShiftModifier)
            if shift ^ cls._capslock_on():
                name = name.upper()
            return name
        if name:
            return name
        mod = ev.modifiers()
        if mod & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            return ""            # 组合键时 text 是控制字符，发出去就是乱码
        t = ev.text()
        if t and len(t) == 1 and t.isprintable():
            return t
        return ""

    # ---- 低级键盘钩子（Win / Alt+Tab 归被控端的关键） ----
    def _start_hook(self) -> None:
        if not _KBHOOK_OK or self._kb_hook is not None:
            return
        try:
            hook = KeyboardHook(self._on_hook_key)
            if hook.start():
                # ⛔ 缓存本窗 HWND：钩子回调拿它判断「焦点还在不在这扇窗」。
                #    必须在这里、UI 线程上取一次 —— 回调跑在钩子线程里，
                #    那边再调 winId() / isActiveWindow() 是跨线程碰 Qt，会崩。
                try:
                    self._hook_hwnd = int(self.winId() or 0)
                except Exception:
                    self._hook_hwnd = 0
                if not self._hook_hwnd:
                    # ⛔ 静默失败必须打日志：取不到 HWND 时钩子会一直"放行"，
                    #    表现为 Win/Alt+Tab 又跑回本机了 —— 不记一笔的话，
                    #    以后查"钩子怎么不生效"会查到天上去。
                    logging.warning("控制窗装了钩子但取不到本窗 HWND，"
                                    "键盘接管将失效（按键会落回本机）")
                self._kb_hook = hook
                # ⛔ 接管状态必须让用户看得见：钩子装上后本机所有窗口的键盘
                #    都归被控端，用户不告知就是"莫名其妙复制粘贴不了"。
                self._set_hook_indicator(True)
        except Exception:
            self._kb_hook = None

    def _set_hook_indicator(self, on: bool) -> None:
        """窗口标题上的接管提示（UI 线程专用，钩子线程请发 hookFocusLost）。

        2026-10-13：用户反馈「其他的软件就复制粘贴不了」却不知道为什么 ——
        全局钩子装上后键盘全归被控端，这是设计，但**没有任何可见提示**，
        用户只能靠"别的软件突然不听使唤"来推断。这里把状态写进标题，
        顺便写上怎么解除（焦点离开本窗 / Ctrl+Alt+Q）。
        """
        try:
            base = f"控制：{self._cam_name}"
            self.setWindowTitle(
                base + ("  ·  键盘已接管（焦点离开本窗即释放，断开 Ctrl+Alt+Q）"
                        if on else ""))
        except Exception:
            pass

    def _on_hook_focus_lost(self) -> None:
        """兜底路径：焦点切走了但 WindowDeactivate 没到，钩子还在。

        这时候钩子其实已经不吞键了（回调自查会放行），所以要把标题上的
        「已接管」去掉，否则用户看到的状态跟实际不符。
        """
        self._set_hook_indicator(False)
        try:
            self.statusBar().showMessage(
                "焦点已离开控制窗 —— 本机键盘已释放（窗口仍连着被控端）", 3000)
        except Exception:
            pass

    def _stop_hook(self) -> None:
        hook, self._kb_hook = self._kb_hook, None
        self._hook_hwnd = 0
        self._hook_blurred = False
        try:
            self._set_hook_indicator(False)
        except Exception:
            pass
        if hook is None:
            return
        try:
            for name in hook.held():     # 补发松开，别让远端卡住修饰键
                self.view.send({"op": "key", "key": name, "down": False})
        except Exception:
            pass
        try:
            hook.stop()
        except Exception:
            pass

    def _on_hook_key(self, name: str, down: bool, mods: dict,
                     repeat: bool = False) -> bool:
        """钩子回调：True = 吞掉（已转给被控端），False = 放行给本机。

        ⛔⛔ 2026-10-13 焦点自查（本函数最重要的一段）
        ---------------------------------------------
        现象（用户原话）：「打开了主控端，其他的软件就复制粘贴不了」。
        全局低级钩子装上以后，**任何窗口**的按键都会先经过它；卸钩原本只靠
        `WindowDeactivate` 一个 Qt 事件 —— 单点依赖。这个事件在模态框、
        跨屏切换、系统锁屏/解锁、远程桌面断连、别的程序抢焦点等场景下并不
        保证送达，**漏一次，钩子就装上卸不掉，本机所有软件的 Ctrl+C / Ctrl+V
        全被吞给被控端**，表现出来就是"键盘被劫持"。

        所以这里在**回调内部**自查前台窗口：只要焦点不在这扇窗，一个键都不吞。
        Qt 事件那条路保留（它是"及时卸钩、省一个全局钩子"的正路），
        这一条是兜底 —— 两条路独立，任何一条单独失效都不会劫持用户键盘。

        ⚠ 只能用 Win32 GetForegroundWindow（见 kbhook.foreground_hwnd 的注释）：
          回调运行在钩子线程，跨线程调 Qt 会直接崩。
        ⚠ 绝不能在回调里调 self._stop_hook()：stop() 会 join 钩子线程，
          而这里就是钩子线程 —— 自己 join 自己 = 死锁。放行即可，
          真正的卸钩交给 WindowDeactivate 或关窗。
        """
        if self._sender is None:
            return False
        # ⛔ 这里**不能**写成 `if self._hook_hwnd and foreground_hwnd() != ...`：
        #    `_hook_hwnd` 取不到（winId() 返回 0，比如窗口还没建好、offscreen）
        #    时那个短路会让整个自查失效，钩子退化成"装上就永远吞" —— 正是
        #    要防的那个 bug。无条件比较，取不到 HWND 就一律放行（宁可钩子
        #    白装，也绝不劫持用户键盘 —— 失败要落在安全侧）。
        if foreground_hwnd() != self._hook_hwnd:
            # 焦点已经不在控制窗：本机键盘一律放行（别的软件该怎么用怎么用）。
            # ⛔ 切走那一刻必须把还按着的键补发**松开**给被控端：
            #    按下是在焦点还在时发的（被控端认为 Ctrl 还按着），
            #    而焦点在外面的情况下松开的 up 走的是这条放行分支、
            #    不会转发 —— 不补发，被控端的 Ctrl 就永久卡住。
            #    ⛔ 绝不能反过来调 hook.clear_held()：那只清本地记录，
            #       被控端那边的按下状态没人管，正是「卡键」的成因。
            #    只补发一次（_hook_blurred），否则外面每按一个键都刷一包。
            if not self._hook_blurred:
                self._hook_blurred = True
                try:
                    self._sender.release_all()
                except Exception:
                    pass
                # ⛔ 只能发信号：这里是钩子线程，直接改标题/状态栏会崩
                try:
                    self.hookFocusLost.emit()
                except Exception:
                    pass
            return False
        self._hook_blurred = False
        if is_local_key(name, mods, self._local_win):
            return False
        # 本地命令（Ctrl+Alt+X）：放行给 Qt，keyPressEvent 里执行 ——
        # ⛔ 钩子先于 Qt 看到键，不放行的话命令永远轮不到 Qt 处理
        if not repeat and local_command(name, mods):
            return False
        if down and repeat:
            return True                  # 吞掉系统重复，但不重复转发
        self.view.send({"op": "key", "key": name, "down": down})
        return True

    def changeEvent(self, ev) -> None:
        """最小化 → 暂停解码；恢复 → 立刻继续。

        之前最小化后仍在全速收流+JPEG 解码（1080p 每帧 5~15ms），
        白烧主控端 CPU，且用户以为"已经收了窗口"其实后台一直在跑。
        这里用 set_suspended：不断流不重连，恢复即可立刻出图。
        """
        try:
            if ev.type() == QEvent.Type.WindowStateChange:
                now_min = self.isMinimized()
                if now_min != getattr(self, "_was_min", False):
                    self._was_min = now_min
                    self.view.set_suspended(now_min)
                    if now_min:
                        self.statusBar().showMessage(
                            "已最小化 —— 已暂停解码（恢复即继续，控制未断开）", 4000)
                    else:
                        self.statusBar().showMessage("已恢复显示", 3000)
        except Exception:
            pass
        super().changeEvent(ev)

    def event(self, ev) -> bool:
        if ev.type() == QEvent.Type.WindowDeactivate:
            # 切走了：卸全局钩子 + 松开远端所有键和鼠标键
            self._stop_hook()
            self.view.release_all()
        elif ev.type() == QEvent.Type.WindowActivate:
            self._start_hook()
            self.view.setFocus()
        return super().event(ev)

    def closeEvent(self, ev) -> None:
        # ⛔ 关闭要依次等解码/音频/上传/剪贴板线程落地，最长可达数秒。
        #   原来一声不吭地卡住，用户看到"点了 X 没反应"就会连点几下、
        #   或者以为程序崩了 —— 这正是"不知道是否退出"的另一半。
        #   先立刻回执一句，让等待可见（不 hide 窗口，避免把"关闭"变成"最小化"）。
        try:
            self.statusBar().showMessage("正在断开并释放本机按键…", 3000)
            self._hud_timer.stop()          # 顺带停 HUD 刷新，减少无谓重绘
        except Exception:
            pass
        # ⛔ 录屏必须收尾：不 close() 的话 AVI 头里的帧数/索引是空的，
        #    文件打不开 —— 用户只看到"录了但没文件/文件坏"。
        rec = getattr(self, "_rec", None)
        if rec is not None:
            self._rec = None
            try:
                self.view.on_frame_bytes = None
            except Exception:
                pass
            try:
                r = rec.close()
                self.statusBar().showMessage(
                    f"关窗前已收尾录制：{r.get('frames', 0)} 帧 → {r.get('path','')}",
                    5000)
            except Exception:
                pass
        self._stop_hook()                # 全局钩子必须卸：不卸本机打字也被吞
        self.view.detach()               # 发 release_all 再断（release_all 已异步）
        # 同步控制：关窗必须先把**镜像目标**的键松开并断开，否则那些机器
        # 会卡着最后按住的键（它们收不到本窗的 release_all 就没人松了）。
        try:
            self._sync_timer.stop()
            if self._sender is not None:
                self._sender._shutdown()
        except Exception:
            pass
        self.view.shutdown()             # 停解码线程（stop 只断流）
        self._hud_timer.stop()
        # ⛔ 记住关闭时的位置/大小（全屏时别存：不然下次一开就是全屏）。
        try:
            if not self.isFullScreen():
                QSettings("ControlWall", "ControlWall").setValue(
                    f"remote_geom/{self._base()}", self.saveGeometry())
        except Exception:
            pass
        # ⛔⛔ 2026-10-09 修「退出更卡」：原来逐个 wait(1000~5000) 串行等，
        #    被控端失联时这些线程都卡在 socket connect 上，最坏把 UI 冻 11s。
        #    现在「短等 + 托管」：窗口立刻关，线程在后台各自走完（都有超时）。
        for t in (self._ping, self._audio, self._uploader,
                  self._clip_worker, self._clip_pusher):
            if t is not None:
                _release_thread(t)
        try:
            self.act_clipsync.setChecked(False)   # 关窗后别再往本机剪贴板写
        except Exception:
            pass
        if self._pad_win is not None:
            try:
                self._pad_win.close()
            except Exception:
                pass
        self.closed.emit(self.cam)
        super().closeEvent(ev)
