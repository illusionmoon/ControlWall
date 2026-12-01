"""判据：握手成功但永不来数据（TUN/代理劫持的"假连接"）必须能被超时兜底。

⛔ 这不是"改过代码"就算数 —— 判据是**外部可观测状态**：
   1. 状态必须离开 connecting（转 error），而不是永久挂着
   2. _fail_kind 必须是 handshake（区分"连上又断"）
   3. _retry_count 必须真的涨（证明**真的重连了**，不是只改了个灯）
   4. 正常来帧的链路**绝不能**被这条规则误伤

复现手法：本地起一个 TCP 服务，accept 之后**一个字节都不发** —— 这正是
gvisor/TUN 劫持时的表现（先 accept 再代理，数据永远不来）。
对照组：起一个真的 MJPEG 服务持续吐 JPEG 帧，断言状态 = ok。
"""
import os
import socket
import struct
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
#   开发虚拟环境的 PySide6 不带 fonts 目录，用到字体的窗口会往 stderr 打两行
#   "QFontDatabase: Cannot find font directory ..." —— 单独跑本脚本时也会被
#   "stderr 必须干净"这条判据判红。指到系统字体目录，从源头不告警（2026-10-11）。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication          # noqa: E402

import gui.view as V                                # noqa: E402

# 把等待窗口压到测试能承受的量级（真实值 8s / 5s，见 view.py 常量）
V.CONNECT_TIMEOUT_SEC = 1.0
V.RETRY_BASE_MS = 150
V.RETRY_MAX_MS = 400


# ---------- 假连接服务器：accept 后永不发数据 ----------
def _fake_server(sock):
    conns = []
    sock.settimeout(0.3)
    while not getattr(_fake_server, "stop", False):
        try:
            c, _ = sock.accept()
            conns.append(c)          # 握住不放，但一个字节都不发
        except socket.timeout:
            continue
        except OSError:
            break
    for c in conns:
        try:
            c.close()
        except Exception:
            pass


# ---------- 对照：真 MJPEG 服务器（持续吐帧）----------
def _jpeg(w=64, h=48) -> bytes:
    """最小可解码 JPEG（用 Qt 编码，避免引入 PIL 依赖）。"""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImage
    img = QImage(w, h, QImage.Format_RGB888)
    img.fill(0x334455)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "JPEG", 60)
    buf.close()
    return bytes(ba.data())


def _mjpeg_server(sock):
    """accept 后持续推 JPEG 帧 —— 模拟健康的被控端。"""
    conns = []
    sock.settimeout(0.3)
    jpg = _jpeg()
    while not getattr(_mjpeg_server, "stop", False):
        try:
            c, _ = sock.accept()
            # 只要一个合法响应头 + 裸 JPEG 流即可：view._on_data 直接按
            # SOI(ff d8 ff)/EOI(ff d9) 切包，不依赖 multipart boundary。
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n\r\n")
            conns.append(c)
        except socket.timeout:
            pass
        except OSError:
            break
        for c in list(conns):
            try:
                c.sendall(jpg)
            except Exception:
                try:
                    conns.remove(c)
                except ValueError:
                    pass
        time.sleep(0.03)
    for c in conns:
        try:
            c.close()
        except Exception:
            pass


def _listen():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(16)
    return s, s.getsockname()[1]


def pump(app, seconds):
    """推进 Qt 事件循环指定秒数（边跑边计时，不能只 sleep）。"""
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


def main():
    app = QApplication.instance() or QApplication([])
    PASS, FAIL = [], []

    def check(name, ok, detail=""):
        (PASS if ok else FAIL).append(name)
        print(("  [PASS] " if ok else "  [FAIL] ") + name + (f"   {detail}" if detail else ""))

    # ============ 场景 1：假连接（握手成功、永无数据）============
    s1, p1 = _listen()
    _fake_server.stop = False
    t1 = threading.Thread(target=_fake_server, args=(s1,), daemon=True)
    t1.start()

    v = V.MjpegView()
    v.resize(320, 200)
    v.start(f"http://127.0.0.1:{p1}/stream")
    check("起点：状态应为 connecting", v._status == "connecting", v._status)
    check("起点：还没有帧", not v._has_frame)

    pump(app, 4.0)   # 覆盖 1s 超时 + 若干轮退避重连
    # ⛔ 机器忙时（冒烟并行跑好几个子判据 + 后台还挂着旧进程）4 秒不一定够
    #    定时器跑完一轮：2026-10-11 冒烟里这条偶发红过一次，单独重跑又绿。
    #    判据的本意是"必须离开 connecting"，不是"必须在 4 秒内"，所以这里
    #    改成**等条件成立、最多再等 8 秒**——慢了不算过，永远挂着才算失败。
    _deadline = time.time() + 8.0
    while v._status == "connecting" and time.time() < _deadline:
        pump(app, 0.2)

    check("★ 假连接必须离开 connecting（不得永久挂住）",
          v._status != "connecting", f"实际={v._status}")
    check("★ 无帧时状态应为 error", v._status == "error", v._status)
    check("★ 失败性质应标记为 handshake（区别于连上又断）",
          v._fail_kind == "handshake", f"_fail_kind={v._fail_kind!r}")
    check("★ _retry_count 必须 > 0（证明真的重连了，不只是改了个灯）",
          v._retry_count > 0, f"_retry_count={v._retry_count}")
    check("★ 重连退避生效：延迟随失败次数增长",
          v._retry_delay_ms() > V.RETRY_BASE_MS or v._retry_count == 0,
          f"delay={v._retry_delay_ms()}ms count={v._retry_count}")

    v.stop()
    after_stop = v._retry_count
    pump(app, 1.5)
    check("★ stop() 后不再继续重连", v._retry_count == after_stop,
          f"{after_stop} -> {v._retry_count}")
    check("★ stop() 后 _want_play=False", v._want_play is False)

    _fake_server.stop = True
    t1.join(timeout=3)
    s1.close()
    v.stop_worker()
    v.shutdown()

    # ============ 场景 2：对照 —— 健康链路绝不能被误伤 ============
    s2, p2 = _listen()
    _mjpeg_server.stop = False
    t2 = threading.Thread(target=_mjpeg_server, args=(s2,), daemon=True)
    t2.start()

    v2 = V.MjpegView()
    v2.resize(320, 200)
    v2.start(f"http://127.0.0.1:{p2}/stream")
    pump(app, 3.0)          # 远大于超时阈值 1.0s：有帧就不该超时
    check("★ 对照：持续来帧时状态必须是 ok（不得被超时规则误杀）",
          v2._status == "ok", f"status={v2._status}")
    check("★ 对照：持续来帧时 _last_frame_ts 已更新",
          v2._last_frame_ts > 0, f"ts={v2._last_frame_ts:.2f}")
    check("★ 对照：持续来帧时不得触发任何重连",
          v2._retry_count == 0, f"_retry_count={v2._retry_count}")
    check("★ 对照：成功后再无失败性质残留",
          v2._fail_kind == "", f"_fail_kind={v2._fail_kind!r}")
    v2.stop()
    _mjpeg_server.stop = True
    t2.join(timeout=3)
    s2.close()
    v2.stop_worker()
    v2.shutdown()

    # ============ 场景 3：最小化豁免（暂停期间不得误判超时）============
    s3, p3 = _listen()
    _fake_server.stop = False
    t3 = threading.Thread(target=_fake_server, args=(s3,), daemon=True)
    t3.start()
    v3 = V.MjpegView()
    v3.resize(320, 200)
    v3.start(f"http://127.0.0.1:{p3}/stream")
    v3.set_suspended(True)          # 模拟最小化
    pump(app, 3.0)
    check("★ 最小化期间不得被判超时重连（豁免生效）",
          v3._retry_count == 0, f"_retry_count={v3._retry_count}")
    v3.stop()
    _fake_server.stop = True
    t3.join(timeout=3)
    s3.close()
    v3.stop_worker()
    v3.shutdown()

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
