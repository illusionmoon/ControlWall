# -*- coding: utf-8 -*-
"""桌面控制：把控制端的键鼠事件回传给被控端 agent（HTTP /input）。

要点（低延迟版）：
  * 独立后台线程发指令，绝不能阻塞 UI 线程（否则墙自己先掉帧）
  * 走 HTTP keep-alive 长连接（实测：短连接 RTT p50 4.4ms / p95 54ms；
    复用连接后 p50 0.7ms —— 每次新建 TCP 连接的握手才是最大的延迟来源）
  * 移动事件合并只留最新坐标、发送限流 ~125Hz（不按键也会发 —— 悬浮靠它）
  * 退出焦点/窗口失活必发 release_all，杜绝远端卡键（agent 侧另有 6s 看门狗）
  * 坐标一律归一化 0..1，控制端不关心被控端分辨率与 DPI 缩放
"""
from __future__ import annotations

import http.client
import json
import queue
import socket
import threading
import time
from urllib.parse import urlparse

from PySide6.QtCore import QObject, Qt, Signal


# 按住键/钮时的续命间隔（秒）。
# ⛔ 必须远小于被控端的 SILENCE=6.0（agent/agent.py）：被控端 6 秒完全收不到
#    指令就认为控制端崩溃了，会把所有按住的键/钮松开（防卡键的正确设计）。
#    取 2.0 留 3 倍余量 —— 与 /stream 的 STREAM_KEEPALIVE_SEC 同一个道理：
#    凡是"没事就不发数据"的一侧，都必须定期证明自己活着。
PING_SEC = 2.0


def client_name() -> str:
    """本机标识名（随指令发给被控端，用于「谁在控制我」）。

    ⛔ 只是展示文本：被控端拿它显示「谁在控制」，绝不做任何权限判断。
       取机器名即可（用户认得出是哪台），失败就空串。
    """
    global _CLIENT_NAME
    if _CLIENT_NAME is None:
        try:
            import socket as _s
            raw = (_s.gethostname() or "").strip()
            # ⛔⛔ HTTP 头只允许 latin-1：中文计算机名（「客厅电脑」这类极常见）
            #    会让 http.client.putheader 抛 UnicodeEncodeError —— 而这条
            #    异常发生在发送线程里，表现是**所有键鼠指令静默发不出去**，
            #    被控端还显示"没人控制"。非 ASCII 一律剔掉，剔空了就退回 PC。
            ascii_only = "".join(ch for ch in raw if ord(ch) < 128).strip()
            _CLIENT_NAME = (ascii_only or "PC")[:64]
        except Exception:
            _CLIENT_NAME = "PC"
    return _CLIENT_NAME


_CLIENT_NAME = None


_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def _addr_key(host: str, port: int):
    """把「地址」归一成可比较的键（只做回环别名，不做 DNS）。

    ⛔ 不做 DNS：这函数在 UI 线程（set_mirrors）里跑，解析慢名字会卡界面。
       真实局域网地址在 hosts.json 里是同一份字符串，直接相等即可。
    """
    h = str(host or "").lower()
    if h in _LOOPBACK_NAMES:
        h = "127.0.0.1"
    return (h, int(port or 27610))


class InputSender(QObject):
    """异步、限速地把输入事件 POST 到被控端（keep-alive 复用连接）。

    error(str) 信号：指令被拒/发不出去时在状态栏说清楚。
    以前这两类失败都是静默的 —— 被控端设了口令、或者旧版 agent 直接把连接掐了，
    主控端的表现就是「点了没反应、敲了没反应」，根本查不出为什么。
    """

    error = Signal(str)

    def __init__(self, base_url: str, token: str = "") -> None:
        super().__init__()
        u = urlparse(base_url if "://" in base_url else "http://" + base_url)
        self._host = u.hostname or "127.0.0.1"
        # 端口缺省必须落回 agent 的 27610：写 80 会让整条控制链路静默失效
        self._port = u.port or (27610 if (u.scheme or "http") == "http" else 80)
        self._token = token or ""
        self._own_base = f"{(u.scheme or 'http')}://{self._host}:{self._port}"
        self._own_key = _addr_key(self._host, self._port)
        self._conn: http.client.HTTPConnection | None = None
        self._q: queue.Queue = queue.Queue(maxsize=64)
        self._pending_move = None        # 最新一条 move（每次被覆盖）
        self._m_lock = threading.Lock()
        self._last_move = 0.0            # 发送侧限流用（不再是"丢弃"）
        self._last_send = 0.0            # 上次真实发出指令的时刻（续命判定用）
        self._hold = False               # 当前是否有键/钮处于按住状态
        self._last_err = ""          # 上一条报错内容（去重用）
        self._last_err_at = 0.0      # 上一条报错时间（限频用）
        self._stop = False           # 发送线程退出标志（镜像 sender 会动态增删）
        # ---- 同步控制（2026-12-04）：一个窗口操作 → 多台被控机同时生效 ----
        #   ⛔ 镜像本身绝不再带镜像（否则 A→B→A 成环，一条 move 无限放大）。
        self._mirror_spec: list = []          # [(base, token)] 当前镜像目标
        self._mirror_senders: dict = {}       # base -> InputSender
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    # ---- 同步控制 ----
    def set_mirrors(self, mirrors) -> None:
        """设置镜像目标 [(base_url, token)]；空列表 = 关掉同步。

        ⛔ 只增删差异项：每次调用都重建 sender 会白掉一堆 TCP 连接，
           输入延迟也就跟着抖（同机多台时尤其明显）。
        """
        want: list = []
        for it in (mirrors or []):
            try:
                b, t = it
            except Exception:
                continue
            b = str(b or "").rstrip("/")
            if not b:
                continue
            # ⛔ 判「是不是自己」必须按 host:port 比，不能比字符串：
            #    同一个被控端可能写成 127.0.0.1 / localhost / 不带 http://
            #    三种形式，比字符串会漏判 → 指令发给自己 → 自我注入回环。
            try:
                uu = urlparse(b if "://" in b else "http://" + b)
                key = _addr_key(uu.hostname or "", uu.port or 27610)
            except Exception:
                key = None
            if key is not None and key == getattr(self, "_own_key", None):
                continue
            want.append((b, str(t or "")))
        if want == self._mirror_spec:
            return
        self._mirror_spec = want
        keep = {b for b, _ in want}
        for b in list(self._mirror_senders):
            if b not in keep:
                s = self._mirror_senders.pop(b)
                try:
                    s._shutdown()
                except Exception:
                    pass
        for b, t in want:
            s = self._mirror_senders.get(b)
            if s is not None and s._token != t:
                self._mirror_senders.pop(b, None)
                try:
                    s._shutdown()
                except Exception:
                    pass
                s = None
            if s is None:
                self._mirror_senders[b] = InputSender(b, t)

    def mirror_count(self) -> int:
        return len(self._mirror_senders)

    def _shutdown(self) -> None:
        self.release_all()
        self._stop = True
        try:
            self._q.put_nowait({"op": "__stop__"})
        except Exception:
            pass
        for s in list(self._mirror_senders.values()):
            try:
                s._shutdown()
            except Exception:
                pass
        self._mirror_senders.clear()

    def _fail(self, msg: str) -> None:
        """报错：同样的话 5 秒内只说一次，免得刷屏。"""
        now = time.time()
        if msg == self._last_err and now - self._last_err_at < 5.0:
            return
        self._last_err, self._last_err_at = msg, now
        try:
            self.error.emit(msg)
        except Exception:
            pass

    def send(self, op: dict) -> None:
        # 同步控制：先转给镜像目标（它们各自限速/重连/续命），再发本机这条链。
        # ⛔ 内部哨兵（__stop__）绝不外发。
        if self._mirror_senders and op.get("op") != "__stop__":
            for s in list(self._mirror_senders.values()):
                try:
                    s.send(dict(op))
                except Exception:
                    pass
        self._send_local(op)

    def _send_local(self, op: dict) -> None:
        kind = op.get("op")
        # ⛔ 按住状态记账（2026-10-08 同类 BUG #2 的另一半）：
        #    被控端看门狗 SILENCE=6s「完全失声 → 松开一切」是防卡键的正确设计；
        #    而按住不动时主控端本来就不发指令（鼠标没有自动重复），
        #    于是"故意按住"被当成"控制端死了"，拖放/长按走路被中途松开。
        #    → 沉默侧必须主动证明活着：按住期间每 PING_SEC 发一条 ping。
        if kind == "down":
            self._hold = True
        elif kind == "key":
            self._hold = bool(op.get("down", True))
        elif kind in ("up", "release_all", "pad_reset"):
            self._hold = False
        if kind == "move":
            # 移动指令**合并，不丢**（Sunshine input.cpp batch() 同款）。
            # 以前是「10ms 内直接丢弃」：慢网/高负载时最后一次位置永远发不出去，
            # 表现为远端光标总是差一截、停在窗口边缘时干脆不动。
            # 改成「只保留最新坐标」：既压住发送频率，又保证终点一定送到。
            if self._token and "token" not in op:
                op = dict(op)
                op["token"] = self._token
            with self._m_lock:
                self._pending_move = op
            return
        # “松开类”指令一旦被队列丢弃，远端就会永久卡住键/钮 —— 关键指令不可丢。
        # 按键的 down 也算：队列满时丢一个 down，用户看到的就是“敲了没反应”，
        # 而且 down 丢了、up 还在，远端会漏一次按键。
        # ⛔ pad（手柄状态包）刻意**不进** critical：它是高频、可丢弃的
        #   （丢了下一包 8ms 内就到，被控端另有 6s 失声回中看门狗兜底）。
        #   2026-12-02 现场：手柄广播时 _on_pad_state 在 UI 线程 dispatch，
        #   若把中性 pad 也当 critical 走 put(timeout=0.3)，被控端一旦连不上
        #   （双实例抢端口/防火墙）队列很快满，UI 线程每次 dispatch 都在
        #   put(timeout) 上阻塞 → 整个主控端「点开手柄广播就卡死」。
        #   手柄状态丢了无所谓，下一包马上续上 —— 绝不能为它堵死 UI 线程。
        critical = kind in ("up", "release_all", "pad_reset", "key")
        if self._token and "token" not in op:
            op = dict(op)
            op["token"] = self._token
        try:
            if critical:
                self._q.put(op, timeout=0.3)      # 宁可多等 0.3s，也不能丢
            else:
                self._q.put_nowait(op)
        except queue.Full:
            pass

    def _post(self, op: dict) -> None:
        """keep-alive POST；连接断了自动重连一次。"""
        data = json.dumps(op).encode("utf-8")
        for attempt in (0, 1):
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPConnection(
                        self._host, self._port, timeout=1.5)
                    # ⛔ Nagle 必须关：小 POST 被 Nagle 扣住等 ACK，Windows
                    #    延迟 ACK 再等 40~70ms —— 实测跨机输入 RTT 69.4ms
                    #    （回环 4.6ms），就是这一对。鼠标拖动会一路橡皮筋。
                    try:
                        self._conn.connect()
                        self._conn.sock.setsockopt(
                            socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except Exception:
                        pass
                self._conn.request("POST", "/input", body=data,
                                   headers={"Content-Type": "application/json",
                                            "Connection": "keep-alive",
                                            # 被控端用它显示「谁在控制」；纯展示文本
                                            "X-Client-Name": client_name()})
                resp = self._conn.getresponse()
                status = resp.status
                resp.read()
                if status != 200:
                    # 401/403/500：被控端拒了。最常见的两个原因：
                    # ① 被控端设了控制口令，主控端这条机器没填 token
                    # ② 被控端是旧版程序，/input 直接把连接掐了
                    hint = "（被控端口令不对？检查这台机器的 token）" \
                        if status in (401, 403) else ""
                    self._fail(f"被控端拒绝指令：HTTP {status}{hint}")
                return
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                if attempt:
                    self._fail(
                        f"发不出指令：连不上 {self._host}:{self._port}"
                        "（被控端程序没开？防火墙没放行 TCP 27610？）")
                    raise

    def _run(self) -> None:
        while not self._stop:
            # ① 关键指令（up / key / release_all）优先：它们被延迟会卡键、漏键
            try:
                op = self._q.get_nowait()
            except queue.Empty:
                # ② 队列空了才发移动：鼠标再快也不会把关键指令挤到后面
                with self._m_lock:
                    op, self._pending_move = self._pending_move, None
                if op is None:
                    # ⛔ 续命：按住键/钮时即使一动不动也要定期证明"控制端还活着"
                    #    （被控端 6s 完全失声就松键；这里 2s 一发，留 3 倍余量）。
                    if self._hold and time.time() - self._last_send > PING_SEC:
                        op = {"op": "ping"}
                    else:
                        try:
                            op = self._q.get(timeout=0.2)
                        except queue.Empty:
                            continue
            if op is not None and op.get("op") == "__stop__":
                return
            if op is not None and op.get("op") == "move":
                dt = time.time() - self._last_move
                if dt < 0.008:            # 发送侧 125Hz 上限，别把 CPU 烧在空转上
                    time.sleep(0.008 - dt)
                self._last_move = time.time()
            try:
                self._post(op)
                self._last_send = time.time()
            except Exception:
                pass

    def release_all(self) -> None:
        """把「全松」放进关键队列，由发送线程尽快发出（不阻塞 UI）。

        ⛔⛔ 2026-10-09 修「退出更卡」：原来这里同步 `_post`，被控端失联时
        connect(timeout=1.5) + 重试一次，把 closeEvent 冻 3 秒。现在走队列
        （release_all 是 critical，不会被丢），发送线程在后台发；被控端另有
        6s 失声看门狗兜底，绝不会漏松键。
        """
        self.send({"op": "release_all"})


# ---------------------------------------------------------------- Qt 键名映射
_SPECIAL = {
    Qt.Key_Return: "enter", Qt.Key_Enter: "enter", Qt.Key_Escape: "esc",
    Qt.Key_Backspace: "backspace", Qt.Key_Tab: "tab", Qt.Key_Space: "space",
    Qt.Key_Delete: "delete", Qt.Key_Insert: "insert", Qt.Key_Home: "home",
    Qt.Key_End: "end", Qt.Key_PageUp: "pageup", Qt.Key_PageDown: "pagedown",
    Qt.Key_Up: "up", Qt.Key_Down: "down", Qt.Key_Left: "left", Qt.Key_Right: "right",
    Qt.Key_Control: "ctrl", Qt.Key_Alt: "alt", Qt.Key_Shift: "shift",
    Qt.Key_Meta: "win", Qt.Key_CapsLock: "capslock", Qt.Key_Menu: "menu",
    Qt.Key_Print: "printscreen", Qt.Key_Pause: None,
    Qt.Key_ScrollLock: None, Qt.Key_NumLock: None,
}


def qt_key_name(k: int) -> str | None:
    """Qt 按键 -> agent 认识的键名；返回 None 表示不转发。"""
    if k in _SPECIAL:
        return _SPECIAL[k]
    if Qt.Key_F1 <= k <= Qt.Key_F12:
        return f"f{k - Qt.Key_F1 + 1}"
    if Qt.Key_A <= k <= Qt.Key_Z:
        return chr(ord("a") + k - Qt.Key_A)
    if Qt.Key_0 <= k <= Qt.Key_9:
        return chr(ord("0") + k - Qt.Key_0)
    return None


def send_once(base_url: str, token: str, op: dict, timeout: float = 2.0) -> str:
    """一次性指令（发文字 / 组合键 / 松开所有键）——同步 POST，不开线程。

    屏幕墙只"发命令"不再接管键鼠，命令都是一次性的。用 InputSender 会为
    每条命令起一个常驻发送线程，发十次就留十个线程。
    返回空串表示成功，否则返回错误原因（给状态栏用）。
    """
    try:
        u = urlparse(base_url if "://" in base_url else "http://" + base_url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 27610
        body = json.dumps(op).encode("utf-8")
        if token:
            try:
                d = json.loads(body.decode("utf-8"))
                d["token"] = token
                body = json.dumps(d).encode("utf-8")
            except Exception:
                pass
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("POST", "/input", body=body,
                         headers={"Content-Type": "application/json",
                                  "Connection": "close",
                                  # 群发文字/组合键也要能被认成"谁在控制"
                                  "X-Client-Name": client_name()})
            resp = conn.getresponse()
            resp.read()
            if resp.status == 401 or resp.status == 403:
                return "被控端口令不对（本机填的口令和它不一致）"
            if resp.status >= 400:
                return f"被控端拒了指令（HTTP {resp.status}）—— 可能是旧版程序"
            return ""
        finally:
            conn.close()
    except Exception as e:
        return f"发不出去（{type(e).__name__}）—— 被控端没开 / 防火墙挡了 / IP 不对"
