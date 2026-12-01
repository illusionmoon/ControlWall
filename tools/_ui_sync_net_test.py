# -*- coding: utf-8 -*-
"""UI 线程同步网络：pull_clipboard / save_snapshot / set_quality 会冻住窗口。

与 `_push_async` 的 wait() 是**同一个病根**：这三个方法都在 UI 线程里直接
发 HTTP，`_request` 的 timeout 是 3~5 秒。被控端忙/失联时点一下按钮，
整个控制窗就冻住 3~5 秒（鼠标键盘全无响应）。

判据（外部可观测、且能失败）：
- 假被控端的 GET/POST **故意睡 2 秒**
- 直接测这三个方法调用的**墙钟耗时**
    · 修复前 ≈ 2000ms（同步等满）→ FAIL
    · 修复后 < 200ms（走后台线程）→ OK

另外单独守一条**记账**判据（10-07「第二张复制不上」的变体）：
手动「取剪贴板」以前自己 setImage/setText，不走 `_on_remote_clip`，
记账是空的 → 写入触发的 dataChanged 会把刚取回的内容原样推回被控端。
判据：手动取回后 `win._clip_got_agent_sha` 必须记上被控端那个 sha。
（offscreen 的剪贴板是空壳，判据只能落在记账字段上 —— 那是外部可观测的。）

⛔ 不测 QFileDialog：它是模态的，自动化环境没人点确定会永久阻塞（10-07 踩过）。
   所以 /snapshot 故意返回非 JPEG，让流程在弹框之前就结束。
"""
import os
import sys
import time
import json
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication          # noqa: E402
import gui.remote as R                              # noqa: E402
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler  # noqa: E402

# ⛔ 素材必须是**真能解开的 PNG**：随便塞个 base64 会在 `_png_b64_to_qimage`
#    那里解不开 → 流程提前 return → 记账根本没走到，测的是"没取回"不是"没记账"。
from PIL import Image                                # noqa: E402
import io as _io                                     # noqa: E402
import base64 as _b64                                # noqa: E402
_buf = _io.BytesIO()
Image.new("RGB", (16, 16), (200, 30, 40)).save(_buf, "PNG")
PNG_B64 = _b64.b64encode(_buf.getvalue()).decode("ascii")

OK = [0, 0]
SLOW = [2.0]
ECHO_Q = [True]      # 被控端是否回显真正生效的 quality（测"200 不等于成功"）
LOG = []            # 服务端收到的 (method, path, 片段)


def check(name, cond, extra=""):
    OK[1] += 1
    if cond:
        OK[0] += 1
        print(f"  [OK] {name}  {extra}")
    else:
        print(f"  [!!] {name}   {extra}")


def section(t):
    print(f"\n=== {t} ===", flush=True)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj=None, code=200, ctype="application/json", raw=None):
        b = raw if raw is not None else json.dumps(obj or {}).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if SLOW[0]:
            time.sleep(SLOW[0])          # 模拟慢/失联的被控端
        LOG.append(("GET", p, ""))
        if p == "/clipboard":
            # 一段文本 + 一张图都不给，只给图片，专测图片记账
            return self._send({"text": "", "image_png_b64": PNG_B64,
                               "image_sha": "SHA-OF-REMOTE"})
        if p == "/snapshot":
            # ⛔ 故意不是 JPEG：让 save_snapshot 在弹 QFileDialog **之前**就结束
            return self._send(raw=b"not-a-jpeg", ctype="application/octet-stream")
        if p == "/status":
            return self._send({"fps": 0, "ok": True})
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(n) if n else b""
        if SLOW[0]:
            time.sleep(SLOW[0])
        LOG.append(("POST", self.path.split("?")[0],
                    raw.decode("utf-8", "replace")[:60]))
        obj = {"ok": True}
        try:                       # 真实 agent 会**回显**真正生效的键
            d = json.loads(raw.decode("utf-8", "replace"))
            if ECHO_Q[0] and "quality" in d:
                obj["quality"] = d["quality"]
        except Exception:
            pass
        self._send(obj)


class P(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


srv = P(("127.0.0.1", 0), H)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.3)

app = QApplication.instance() or QApplication(sys.argv)

section("0. 前提守卫：假被控端确实慢 2 秒（否则后面的判据没有测力）")
import http.client                                   # noqa: E402
t0 = time.time()
c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
c.request("GET", "/status", headers={"Connection": "close"})
r = c.getresponse()
r.read()
c.close()
dt = time.time() - t0
check("被控端慢 2 秒", dt >= 1.5, f"实测 {dt:.2f}s")
LOG.clear()

win = R.RemoteWindow({"url": f"127.0.0.1:{PORT}", "token": "", "name": "t"})


def pump(cond, limit=12.0):
    """转事件循环等条件成立（跨线程信号是 queued，不转就永远收不到）。"""
    end = time.time() + limit
    while time.time() < end and not cond():
        app.processEvents()
        time.sleep(0.02)
    return cond()


section("1. ⛔ pull_clipboard 不能冻住 UI（修复前应 ≈2000ms）")
LOG.clear()
t0 = time.time()
win.pull_clipboard()
d1 = time.time() - t0
check("点击「取剪贴板」不阻塞 UI（< 200ms）", d1 < 0.2, f"实测 {d1*1000:.0f}ms")
ok = pump(lambda: any(m == "GET" and p == "/clipboard" for m, p, _ in LOG))
check("请求真的发出去了", ok, str(LOG[:3]))

section("2. 手动取回必须记账（不记账就会把内容原样推回被控端）")
ok = pump(lambda: bool(getattr(win, "_clip_got_agent_sha", "")))
check("已记下被控端侧的 sha（_clip_got_agent_sha）", ok,
      f"实测 {getattr(win, '_clip_got_agent_sha', '')!r}")
check("记的就是被控端给的那个 sha",
      getattr(win, "_clip_got_agent_sha", "") == "SHA-OF-REMOTE",
      f"实测 {getattr(win, '_clip_got_agent_sha', '')!r}")
check("本机侧回环账也建了（_clip_last_got_img 非空）",
      bool(getattr(win, "_clip_last_got_img", "")),
      f"实测 {getattr(win, '_clip_last_got_img', '')!r}")

section("2b. ⛔ 取回的内容不许被立刻推回被控端（回环）")
# ⛔ dataChanged 在同一线程是**同步**触发的：setImage() 还没返回，
#    _on_local_clip 就跑完了，而"这是刚取回的"那笔账还没记 → 判据恒假
#    → 刚取回的图被原样推回去（实测修复前：手动取一次，服务端紧跟着
#    收到一次 POST /clipboard；局域网里就是凭空多传 1~3MB）。
LOG.clear()
win.pull_clipboard()
pump(lambda: any(m == "GET" and p == "/clipboard" for m, p, _ in LOG), limit=8.0)
end = time.time() + 3.0
while time.time() < end:        # 再给回环 3 秒的作案时间
    app.processEvents()
    time.sleep(0.02)
posts = [b for m, p, b in LOG if m == "POST" and "image_png_b64" in b]
check("取回后没有把同一张图推回被控端", not posts,
      f"回环推送 {len(posts)} 次" + (f"，第一次前 40 字符：{posts[0][:40]}" if posts else ""))

section("3. ⛔ save_snapshot 不能冻住 UI（5 秒 timeout，最狠的一个）")
LOG.clear()
t0 = time.time()
win.save_snapshot()
d2 = time.time() - t0
check("点击「截图」不阻塞 UI（< 200ms）", d2 < 0.2, f"实测 {d2*1000:.0f}ms")
ok = pump(lambda: any(m == "GET" and p == "/snapshot" for m, p, _ in LOG))
check("截图请求真的发出去了（且没弹模态框）", ok, str(LOG[:3]))

section("4. ⛔ set_quality 不能冻住 UI")
LOG.clear()
t0 = time.time()
win.set_quality(70)
d3 = time.time() - t0
check("切画质不阻塞 UI（< 200ms）", d3 < 0.2, f"实测 {d3*1000:.0f}ms")
ok = pump(lambda: any(m == "POST" and p == "/config" and "70" in b
                      for m, p, b in LOG))
check("画质真的发到被控端了", ok, str(LOG[:3]))

section("4b. ⛔ HTTP 200 不等于切成功了：被控端不回显时不能报'已切'")
msgs = []
_real = win.statusBar().showMessage
win.statusBar().showMessage = lambda m, *a, **kw: (msgs.append(str(m)),
                                                   _real(m, *a, **kw))[1]
ECHO_Q[0] = False
win.set_quality(80)
ok = pump(lambda: any("JPEG 80" in m for m in msgs))
check("被控端没接受时会明说，而不是假装切成功",
      ok and any("没切过去" in m for m in msgs), f"{msgs[-2:]}")
ECHO_Q[0] = True
msgs.clear()
win.set_quality(70)
ok = pump(lambda: any("JPEG 70" in m for m in msgs))
check("被控端回显生效值时才报'已切'",
      ok and any("已切到" in m for m in msgs), f"{msgs[-2:]}")
win.statusBar().showMessage = _real

section("5. 结果真的回到 UI 线程：状态栏收到了提示")
msgs = []
_real = win.statusBar().showMessage


def _spy(msg, *a, **kw):
    msgs.append(str(msg))
    return _real(msg, *a, **kw)


win.statusBar().showMessage = _spy
LOG.clear()
win.pull_clipboard()
ok = pump(lambda: len(msgs) >= 2)
check("取剪贴板后状态栏有反馈（不是点了没反应）", ok, f"{msgs[:3]}")
check("反馈里没有把取回的内容当成'已发出'",
      not any("已同步到被控端" in m for m in msgs), f"{msgs[:3]}")

section("6. ⛔ 自证：拿掉回环标志，回环必须复现（否则 2b 是假通过）")
# MEMORY 铁律：判据必须能失败。这里把 `_write_local_clip` 换成"不压标志"
# 的旧行为，并把记账清空到第一次取回的状态，验证 2b 那条判据真的会红。
_orig_w = R.RemoteWindow._write_local_clip
R.RemoteWindow._write_local_clip = lambda self, put: (put(), True)[1]
win._clip_got_agent_sha = ""
win._clip_last_got_img = ""
win._clip_last_sent_img = ""
LOG.clear()
win.pull_clipboard()
pump(lambda: any(m == "GET" and p == "/clipboard" for m, p, _ in LOG), limit=8.0)
end = time.time() + 3.0
while time.time() < end:
    app.processEvents()
    time.sleep(0.02)
posts = [b for m, p, b in LOG if m == "POST" and "image_png_b64" in b]
R.RemoteWindow._write_local_clip = _orig_w
check("拿掉标志后回环复现 → 2b 的判据确实有测力", len(posts) >= 1,
      f"复现 {len(posts)} 次" + (f"，内容前 40 字符：{posts[0][:40]}" if posts else ""))

print(f"\n结果：{OK[0]}/{OK[1]}")
sys.exit(0 if OK[0] == OK[1] else 1)
