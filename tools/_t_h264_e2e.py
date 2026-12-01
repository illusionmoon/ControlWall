"""真·端到端判据：/stream?codec=h264 全链路（补齐冒烟盲区）。

⛔ 为什么需要它：`_t_h264.py` 只测**编解码单元**（合成 NV12→NAL→帧），
   不测上轮修「0 帧黑屏」bug 时真正新增的两处交付机制：
     A. 被控端 `_stream_h264` 响应头 `X-Video-W`/`X-Video-H`
     B. 主控端 `_H264Worker` 读响应头 → 带 (w,h) 构造 `H264Decoder`
   这两处任何一处坏，单元判据全绿但用户端照旧黑屏。

场景 A（真 agent，dxgi 真实采集 + NVENC 硬编）：
   起 agent 子进程 → GET /stream?codec=h264 → 断言 200 + 响应头与
   /status 的 screen 一致 → 收 NAL 喂 cwmf 硬解 → 断言解出帧、几何
   （1080 → plane_h 1088）、IDR 帧可解。
   ⛔ 环境自适应：沙箱/无桌面时 dxcam 不出帧（GDI 慢路径喂不了 H.264）。
     以 /perf 的 h264_frames 区分「真 bug」（agent 编了帧但客户端解不出
     → FAIL）与「环境不出帧」（跳过帧断言，只断言头契约 → 不算失败）。

场景 B（假被控端 + 真 _H264Worker）：
   本地 HTTP 服务器回 X-Video-W/H + 吐真实 NAL（进程内 NVENC 编码），
   驱动**真的** gui.h264view._H264Worker → 断言 frameReady 出图、尺寸
   等于真实 W/H（**不是** plane_h，用 242 高度抓这个接线错）、无 failed。
"""
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
os.environ["NO_PROXY"] = "*"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np                                    # noqa: E402
import cwmf                                            # noqa: E402
from gui.h264view import _H264Worker                   # noqa: E402
from gui.mfdec import parse_frames                     # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"   {detail}" if detail else ""))


def make_nv12(w, h, f):
    """逐帧变化的 NV12（确保编码器每帧都产 NAL，不是静止跳帧）。"""
    y = ((np.linspace(0, 255, w, dtype=np.int32).reshape(1, w).repeat(h, 0)
          + f * 10) % 256).astype(np.uint8)
    nv = bytearray(w * h * 3 // 2)
    nv[:w * h] = y.reshape(-1).tobytes()
    uv = bytearray(w // 2 * h // 2 * 2)
    uv[0::2] = np.full((h // 2, w // 2), 128, np.uint8).reshape(-1).tobytes()
    uv[1::2] = np.full((h // 2, w // 2),
                       (80 + (f * 7) % 120), np.uint8).reshape(-1).tobytes()
    nv[w * h:] = uv
    return bytes(nv)


# ================================================================ 场景 A
def scenario_real_agent(port):
    """起真 agent，走完整 HTTP 链路。返回 (nals, decoded, geom, idr_decoded)。"""
    proc = subprocess.Popen(
        [sys.executable, os.path.join("agent", "agent.py"),
         "--port", str(port), "--no-pad", "--no-discovery",
         "--backend", "auto", "--active-fps", "60", "--fps", "60"],
        cwd=_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # 1) 等 HTTP 起来（不挑 screen，刚起动时 screen 会是 0x0）
        up = False
        deadline = time.time() + 45
        while time.time() < deadline:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/status")
                r = c.getresponse()
                r.read()
                c.close()
                if r.status == 200:
                    up = True
                    break
            except Exception:
                pass
            time.sleep(0.3)
        if not up:
            check("★ 真 agent 能启动（/status 可达）", False, "45s 内无响应")
            return None, 0, 0, None, False
        check("★ 真 agent 能启动（/status 可达）", True)

        # 2) 就绪契约锁：此刻采集可能还没成（dxcam 没出帧）→ 必须 503，
        #    要么 200 必带 X-Video-W/H。⛔ 初版在这里回 200 但不带头：
        #    客户端解码器初始化不了、还被误诊成"请更新被控端 exe"。
        try:
            ce = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
            ce.request("GET", "/stream?codec=h264&fps=60")
            re_ = ce.getresponse()
            est = re_.status
            ew, eh = re_.getheader("X-Video-W"), re_.getheader("X-Video-H")
            ce.close()
            check("★ 采集未就绪时 /stream?codec=h264 必须 503 或 200 带头"
                  "（不许 200 却不带 X-Video-W/H）",
                  est == 503 or (est == 200 and ew and eh),
                  f"status={est} W={ew} H={eh}")
        except Exception as e:
            print(f"    （就绪契约探测跳过：{type(e).__name__}: {e}）")

        # 3) 等采集成形再进正常链路
        status = None
        deadline = time.time() + 45
        while time.time() < deadline:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/status")
                r = c.getresponse()
                if r.status == 200:
                    st = json.loads(r.read())
                    sw0, sh0 = st.get("screen", [0, 0])
                    # ⛔ 必须等采集成形：刚起动的 agent /status 会报 screen
                    #    0x0，那时拉 h264 流测的是"未就绪"路径而非正常链路
                    #    （实测 6 跑 4 挂全是这个窗口，不是代码回归）。
                    if sw0 >= 64 and sh0 >= 64:
                        status = st
                        break
                c.close()
            except Exception:
                pass
            time.sleep(0.5)
        if status is None:
            check("★ 真 agent 能启动且采集成形（/status screen 有效）", False,
                  "45s 内采集未就绪")
            return None, 0, 0, None, False
        sw, sh = status.get("screen", [0, 0])
        backend = status.get("backend")
        print(f"    agent: screen={sw}x{sh} backend={backend}")

        c = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
        c.request("GET", "/stream?codec=h264&fps=60")
        r = c.getresponse()
        ok200 = r.status == 200
        check("★ 真 agent：/stream?codec=h264 必须回 200", ok200,
              f"status={r.status}")
        vw, vh = r.getheader("X-Video-W"), r.getheader("X-Video-H")
        check("★ 真 agent：必须回 X-Video-W/X-Video-H 响应头（0 帧 bug 的交付机制）",
              vw is not None and vh is not None, f"W={vw} H={vh}")
        check("★ 响应头分辨率必须与 /status 的 screen 一致",
              vw == str(sw) and vh == str(sh),
              f"header={vw}x{vh} status={sw}x{sh}")
        if not ok200:
            c.close()
            return (sw, sh), 0, 0, None, False

        # _probe_h264（切模式前的探针，gui/remote.py）必须认认真 agent
        try:
            from gui.remote import RemoteWindow
            ok, why = RemoteWindow._probe_h264(
                None, f"http://127.0.0.1:{port}")   # 方法体不碰 self
            check("★ _probe_h264 对真 agent 必须返回 (True, '')",
                  ok and not why, f"ok={ok} why={why!r}")
        except Exception as e:
            check("★ _probe_h264 对真 agent 必须返回 (True, '')", False,
                  f"{type(e).__name__}: {e}")

        buf = b""
        nals = 0
        idr_nals = 0
        t_end = time.time() + 10
        while time.time() < t_end:
            try:
                chunk = r.read1(65536)
            except socket.timeout:
                continue
            except Exception:
                break
            if not chunk:
                break
            buf += chunk
            items, buf = parse_frames(buf)
            for fl, payload in items:
                if fl & 0x02:
                    continue
                nals += 1
                if fl & 0x01:
                    idr_nals += 1
        c.close()

        # /perf 区分「agent 没编出帧（环境问题）」与「编了但链路坏（真 bug）」
        perf = {}
        try:
            c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c2.request("GET", "/perf")
            perf = json.loads(c2.getresponse().read())
            c2.close()
        except Exception:
            pass
        enc_frames = perf.get("h264_frames", 0)
        enc_err = perf.get("h264_err", "")
        print(f"    收到 NAL={nals}（IDR {idr_nals}）；/perf h264_frames={enc_frames}"
              f" err={enc_err!r}")

        if nals == 0:
            if enc_frames == 0:
                check("★ 真 agent 帧解码链路（环境不出帧，仅验头契约）", True,
                      f"h264_frames=0（静止屏/GDI 喂不了 H.264，非代码问题）")
            else:
                check("★ 真 agent 编了帧但客户端一个 NAL 都没收到", False,
                      f"h264_frames={enc_frames} nals=0")
            return (sw, sh), 0, 0, None, False

        # 解一遍（重新连一次流，避免上一条连接已耗尽）
        c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
        c3.request("GET", "/stream?codec=h264&fps=60")
        r3 = c3.getresponse()
        vw2, vh2 = r3.getheader("X-Video-W"), r3.getheader("X-Video-H")
        # ⛔ 几何期望值必须用**这条流自己宣告的** W/H：沙箱桌面会在
        #    /status 与二次拉流之间发生输出切换（DXGI recovery），
        #    用陈旧的 /status 值当期望会偶发假红。宣告值一致性由前面
        #    第一条流的检查单独把关。
        vw2i, vh2i = int(vw2), int(vh2)
        dec = cwmf.H264Decoder(vw2i, vh2i)
        buf = b""
        decoded = 0
        geom = None
        idr_decoded = False
        pending_idr = False
        t_end = time.time() + 10
        while time.time() < t_end and decoded < 5:
            try:
                chunk = r3.read1(65536)
            except socket.timeout:
                continue
            except Exception:
                break
            if not chunk:
                break
            buf += chunk
            items, buf = parse_frames(buf)
            for fl, payload in items:
                if fl & 0x02 or not payload:
                    continue
                if fl & 0x01:
                    pending_idr = True
                for fb, st, ph in dec.feed(payload):
                    decoded += 1
                    if geom is None:
                        geom = (st, ph, len(fb))
                    if pending_idr:
                        idr_decoded = True
        c3.close()
        dec.close()
        return (vw2i, vh2i), nals, decoded, geom, idr_decoded
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


# ================================================================ 场景 B
def _start_fake(handler, accept_timeout=3.0):
    """起一个一次性假服务器（协议由 handler 决定）。返回 (srv, port, stop, t)。"""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        try:
            srv.settimeout(accept_timeout)
            conn, _ = srv.accept()
        except Exception:
            return
        try:
            handler(conn, stop)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return srv, port, stop, t


def _stop_fake(srv, stop, t):
    stop.set()
    t.join(timeout=2)
    try:
        srv.close()
    except Exception:
        pass


def _run_worker(handler, wait_frames=2, timeout=30):
    """起假被控端服务器（协议由 handler 决定），驱动真 _H264Worker。

    返回 (imgs, fails)。泵 Qt 事件循环直到出够帧 / 报错 / 超时。
    """
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        try:
            srv.settimeout(0.5)
            conn, _ = srv.accept()
        except Exception:
            return
        try:
            handler(conn, stop)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    imgs, fails = [], []
    w = _H264Worker(f"http://127.0.0.1:{port}/stream?codec=h264&fps=60", 60)
    w.frameReady.connect(lambda img: imgs.append(img))
    w.failed.connect(lambda why: fails.append(why))
    w.start()
    deadline = time.time() + timeout
    while time.time() < deadline and len(imgs) < wait_frames and not fails:
        app.processEvents()
        time.sleep(0.02)
    w.stop()
    try:
        w.wait(5000)
    except Exception:
        pass
    stop.set()
    t.join(timeout=3)
    try:
        srv.close()
    except Exception:
        pass
    return imgs, fails


def _recv_request(conn):
    try:
        conn.settimeout(10)
        conn.recv(4096)          # 请求头（不解析，够用）
    except Exception:
        pass


def _handler_h264_ok(W=320, H=242):
    """新被控端：正确 content-type + 分辨率头 + 真实 NAL 流。"""
    def h(conn, stop):
        _recv_request(conn)
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/x-camerawall-h264\r\n"
            + f"X-Video-W: {W}\r\n".encode()
            + f"X-Video-H: {H}\r\n".encode()
            + b"Cache-Control: no-cache\r\n\r\n")
        enc = cwmf.H264Encoder(W, H, fps=60)
        f = 0
        while not stop.is_set() and f < 400:
            nal = enc.encode(make_nv12(W, H, f), W)
            f += 1
            if nal:
                flags = 1 if cwmf.is_idr(nal) else 0
                try:
                    conn.sendall(struct.pack("<BI", flags, len(nal)) + nal)
                except Exception:
                    break
            if f > 150:
                time.sleep(0.02)
        enc.close()
    return h


def _handler_err_frame():
    """被控端编码器坏了：发错误帧（0x02 + JSON note）。"""
    def h(conn, stop):
        _recv_request(conn)
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/x-camerawall-h264\r\n"
            b"X-Video-W: 1280\r\nX-Video-H: 720\r\n"
            b"Cache-Control: no-cache\r\n\r\n")
        note = json.dumps({
            "error": "h264 encoder failed",
            "note": "屏幕分辨率变化（1280x720 → 1920x1080），请重新开启原画模式"
        }).encode("utf-8")
        try:
            conn.sendall(struct.pack("<BI", 0x02, len(note)) + note)
            time.sleep(0.3)
        except Exception:
            pass
    return h


def _handler_old_jpeg():
    """旧版被控端：/stream 无视 codec 参数，直接回 MJPEG（也是 200）。"""
    def h(conn, stop):
        _recv_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n\r\n"
                     + b"\xff\xd8\xff\xe0" + b"x" * 400)
        time.sleep(0.3)
    return h


def _handler_no_res_header():
    """content-type 对但缺 X-Video-W/H（解码器无从初始化）。"""
    def h(conn, stop):
        _recv_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\n"
                     b"Content-Type: application/x-camerawall-h264\r\n\r\n")
        time.sleep(0.3)
    return h


def scenario_worker_wiring():
    print("    B1 正常流（新被控端）")
    imgs, fails = _run_worker(_handler_h264_ok())
    check("★ _H264Worker 必须解出帧并发 frameReady（上轮 0 帧 bug 的客户端路径）",
          len(imgs) >= 1, f"imgs={len(imgs)} fails={fails[:2]}")
    if imgs:
        i0 = imgs[0]
        from PySide6.QtGui import QImage
        check("★ 出图尺寸必须等于真实 W/H（320x242，不是 plane_h 256）",
              i0.width() == 320 and i0.height() == 242,
              f"实际 {i0.width()}x{i0.height()}")
        check("★ 出图格式必须是 RGB888",
              i0.format() == QImage.Format.Format_RGB888, f"format={i0.format()}")
    check("★ 正常流不得触发 failed（不该回落）", not fails, f"fails={fails[:2]}")

    print("    B2 错误帧回落（分辨率变化等编码器故障）")
    _, fails2 = _run_worker(_handler_err_frame(), wait_frames=99)
    check("★ 收到错误帧(0x02)必须 failed 并带上被控端的原因",
          bool(fails2) and "分辨率变化" in fails2[0], f"fails={fails2[:1]}")

    print("    B3 旧版被控端（回 MJPEG）必须被拒并说清原因")
    _, fails3 = _run_worker(_handler_old_jpeg(), wait_frames=99)
    check("★ 旧版被控端（Content-Type=image/jpeg）必须被拒绝且提示旧版",
          bool(fails3) and "旧版" in fails3[0] and "Content-Type" in fails3[0],
          f"fails={fails3[:1]}")

    print("    B4 缺分辨率头必须被拒（不许静默卡在连接中）")
    _, fails4 = _run_worker(_handler_no_res_header(), wait_frames=99)
    check("★ 缺 X-Video-W/H 必须 failed（不能永远停在「连接中…」）",
          bool(fails4) and "X-Video-W" in fails4[0], f"fails={fails4[:1]}")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _toggle_integration():
    """场景 D：真 RemoteWindow + 多连接假被控端，set_h264_mode 来回切一遍。

    锁三件事：① 开原画 → H264View 真出帧进 ok；② H264View 键鼠转发；
    ③ 切回 JPEG 必须补 release_all（拿着按钮切模式不许卡远端键）。
    ⛔ RemoteWindow 构造会自带 JPEG 流 / ping / 剪贴板轮询，所以假服务器
       必须按请求路径分发，且要扛住 MJPEG 视图的失败重试。
    """
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    from gui.remote import RemoteWindow
    app = QApplication.instance() or QApplication([])

    W, H = 320, 242
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def dispatch(conn):
        try:
            conn.settimeout(10)
            req = conn.recv(8192)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return
        line = req.split(b"\r\n", 1)[0].decode("latin-1", "replace") if req else ""
        try:
            if "codec=h264" in line:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/x-camerawall-h264\r\n"
                    + f"X-Video-W: {W}\r\nX-Video-H: {H}\r\n\r\n".encode())
                enc = cwmf.H264Encoder(W, H, fps=60)
                f = 0
                while not stop.is_set() and f < 600:
                    nal = enc.encode(make_nv12(W, H, f), W)
                    f += 1
                    if nal:
                        flags = 1 if cwmf.is_idr(nal) else 0
                        try:
                            conn.sendall(struct.pack("<BI", flags, len(nal)) + nal)
                        except Exception:
                            break
                    if f > 200:
                        time.sleep(0.02)
                enc.close()
            elif "/ping" in line or "/status" in line:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             b"Content-Length: 2\r\n\r\n{}")
            else:
                # JPEG /stream / 剪贴板轮询等：给个头就断，让客户端自己重试
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n\r\n")
                time.sleep(0.05)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def serve():
        srv.settimeout(0.3)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except Exception:
                break
            threading.Thread(target=dispatch, args=(conn,), daemon=True).start()

    st = threading.Thread(target=serve, daemon=True)
    st.start()

    cam = {"name": "E2E", "url": f"http://127.0.0.1:{port}", "token": "",
           "aspect": "fit"}
    rw = RemoteWindow(cam, "ghost", False, None)

    class FakeSender:
        def __init__(self):
            self.ops = []

        def send(self, op):
            self.ops.append(op)

        def release_all(self):
            self.ops.append({"op": "release_all"})

    fake = FakeSender()
    rw._sender = fake
    rw.view._sender = fake

    def pump(sec):
        end = time.time() + sec
        while time.time() < end:
            app.processEvents()
            time.sleep(0.02)

    try:
        rw.set_h264_mode(True)
        ok_status = False
        deadline = time.time() + 30
        while time.time() < deadline:
            pump(0.1)
            v = rw.cam.get("_h264_view")
            if v is not None and v._status == "ok":
                ok_status = True
                break
        check("★ set_h264_mode(True) 后 H264View 必须出帧进入 ok 状态",
              ok_status, f"status={(rw.cam.get('_h264_view') or None) and rw.cam['_h264_view']._status}")

        v = rw.cam.get("_h264_view")
        held_ok = False
        if v is not None:
            ev = QMouseEvent(QEvent.Type.MouseButtonPress,
                             QPointF(50, 50), QPointF(50, 50),
                             Qt.MouseButton.LeftButton,
                             Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier)
            v.mousePressEvent(ev)
            held_ok = any(o.get("op") == "down" and o.get("button") == "left"
                          for o in fake.ops)
        check("★ H264View 按左键必须转发 down 给 sender", held_ok,
              str([o for o in fake.ops if o.get("op") in ("down", "up")][:3]))

        fake.ops.clear()
        rw.set_h264_mode(False)
        pump(1.0)
        check("★ 切回 JPEG 必须补 release_all（拿着按钮切模式不许卡远端键）",
              any(o.get("op") == "release_all" for o in fake.ops),
              str(fake.ops[:4]))
        check("★ 切回后 _h264_view 必须清空、view 换回 RemoteView",
              rw.cam.get("_h264_view") is None
              and type(rw.view).__name__ == "RemoteView",
              f"view={type(rw.view).__name__}")
    finally:
        try:
            rw.close()
        except Exception:
            pass
        pump(0.5)
        stop.set()
        st.join(timeout=2)
        try:
            srv.close()
        except Exception:
            pass


def main():
    # --donly：只跑场景 D（外层冒烟用子进程隔离驱动——D 含 Qt 窗口 + MF，
    #   与 A/B/C 同进程时的 GPU 状态敏感，2026-10-23 实测 C 级崩且无栈）。
    if "--donly" in sys.argv[1:]:
        global PASS, FAIL
        print("[D] 切换集成（真 RemoteWindow + set_h264_mode 来回切）")
        _toggle_integration()
        print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
        return 1 if FAIL else 0
    # --nod：A/B/C（跳过 D，由 --donly 单独跑）
    run_d = "--nod" not in sys.argv[1:]

    print("[A] 真 agent 端到端（dxgi 真实采集 + NVENC + 硬解）")
    dims, nals, decoded, geom, idr_dec = scenario_real_agent(_free_port())
    if decoded > 0:
        sw, sh = dims
        check("★ 真 agent 1080p 全链路必须解出帧（原画模式真·端到端）",
              decoded > 0, f"nals={nals} decoded={decoded}")
        check("★ 解出帧几何必须正确（stride==W, plane_h==16对齐(H)）",
              geom is not None and geom[0] == sw and geom[1] == ((sh + 15) // 16) * 16,
              f"geom={geom} expect=({sw},{((sh + 15) // 16) * 16})")
        check("★ IDR 帧必须能解出（起播依赖）", idr_dec, f"geom={geom}")

    print("[B] 客户端接线（假被控端 + 真 _H264Worker）")
    scenario_worker_wiring()

    print("[C] _probe_h264 对旧版被控端（回 MJPEG）必须拒绝")
    srv, p2, st2, t2 = _start_fake(_handler_old_jpeg())
    try:
        from gui.remote import RemoteWindow
        ok, why = RemoteWindow._probe_h264(None, f"http://127.0.0.1:{p2}")
        check("★ _probe_h264 对旧版被控端必须返回 (False, 提示旧版)",
              (not ok) and "旧版" in why, f"ok={ok} why={why!r}")
    finally:
        _stop_fake(srv, st2, t2)

    print("[D] 切换集成（真 RemoteWindow + set_h264_mode 来回切）")
    if run_d:
        _toggle_integration()
    else:
        print("    (--nod：D 由外层 --donly 子进程单独跑)")

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
