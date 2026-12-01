# -*- coding: utf-8 -*-
"""连发第二张图时 UI 线程被 wait() 冻住 —— 与 10-07「图片推送绝不能放 UI 线程」同源。

现场：`_on_local_clip` 是 Qt 的 `dataChanged` 回调，跑在 **UI 线程**。
用户复制第一张（1~3MB 截图，局域网/慢被控端要 1~3 秒）后马上复制第二张，
`_push_async` 会执行 `self._clip_pusher.wait(5000)` —— 在 UI 线程里等上一个
线程发完。于是"复制第二张"这个动作把整个控制窗冻住最多 5 秒：
鼠标键盘全无响应，看起来就是"复制一张图之后程序卡死"。

判据（外部可观测、且能失败）：
- 假被控端的 `POST /clipboard` **故意睡 2 秒**（真实链路：大截图 + 慢被控端）
- 连续两次调 `_push_async`，测**第二次调用的墙钟耗时**
    · 修复前 ≈ 2.0s（UI 被 wait 卡住）→ FAIL
    · 修复后 < 0.1s（只入队，不等）→ OK
- 同时必须证明"没为了快而丢内容"：两次 POST 都得真的到达，且**最后到的是第二张**

⛔ 判据不能落在"有没有调 processEvents"上（MEMORY：那种测法测不出同步阻塞）。
⛔ 也不能只测一次调用（异步那次本来就快，测了等于没测）。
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

OK = [0, 0]
GOT = []          # 服务端按到达顺序记录的 (tag, 到达时刻)
SLOW = [2.0]      # 假被控端每次处理睡多久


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

    def _send(self, obj, code=200, ctype="application/json"):
        b = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/clipboard":
            return self._send({"text": "", "image_png_b64": "", "image_sha": ""})
        if p == "/status":
            return self._send({"fps": 0, "ok": True})
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(n) if n else b""
        if SLOW[0]:
            time.sleep(SLOW[0])          # 模拟大图 + 慢被控端
        try:
            tag = json.loads(raw.decode("utf-8")).get("image_png_b64", "")
        except Exception:
            tag = "?"
        GOT.append((tag, time.time()))
        self._send({"ok": True, "image_sha": "x"})


class P(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


srv = P(("127.0.0.1", 0), H)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.3)

app = QApplication.instance() or QApplication(sys.argv)

section("0. 前提守卫：假被控端真的会慢 2 秒")
t0 = time.time()
import http.client                                   # noqa: E402
c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
c.request("POST", "/clipboard", b'{"image_png_b64":"__probe__"}',
          headers={"Content-Type": "application/json", "Connection": "close"})
r = c.getresponse()
r.read()
c.close()
dt = time.time() - t0
check("假被控端确实慢（否则后面的判据没有测力）", dt >= 1.5, f"实测 {dt:.2f}s")
GOT.clear()

section("1. 构造真实 RemoteWindow（剪贴板同步已开）")
win = R.RemoteWindow({"url": f"127.0.0.1:{PORT}", "token": "", "name": "t"})
check("_push_async 在路径上", hasattr(win, "_push_async"))
check("_clip_pusher 字段已初始化", hasattr(win, "_clip_pusher"))

section("2. 第一张：异步发出（本来就快，测它是为了确认不是整体都慢）")
t0 = time.time()
win._push_async({"image_png_b64": "IMG-1"}, "第一张", "图片")
d1 = time.time() - t0
check("第一张入队/发出不阻塞 UI", d1 < 0.5, f"实测 {d1*1000:.0f}ms")

section("3. ⛔ 主判据：紧接着复制第二张，UI 不能被卡住")
t0 = time.time()
win._push_async({"image_png_b64": "IMG-2"}, "第二张", "图片")
d2 = time.time() - t0
check("第二张不再等上一张（UI 线程阻塞 < 200ms）", d2 < 0.2,
      f"实测 {d2*1000:.0f}ms")
print(f"      （修复前这一项应约等于 2000ms —— 用户看到的就是窗口冻住 2 秒）")

section("4. 内容不能为了快而丢：两张都得真的推到被控端")
deadline = time.time() + 12.0
while time.time() < deadline and len(GOT) < 2:
    app.processEvents()
    time.sleep(0.02)
tags = [t for t, _ in GOT]
check("两张图都到达被控端", len(GOT) >= 2, f"到达 {len(GOT)} 张：{tags}")
check("顺序正确：先 IMG-1 后 IMG-2", tags[:2] == ["IMG-1", "IMG-2"], str(tags))
check("最后生效的是第二张（用户复制的最新一张）",
      bool(tags) and tags[-1] == "IMG-2", str(tags))

section("5. 极端：连发四张，UI 全程不卡，且最后一张必须落到被控端")
# ⛔ 断言不能写成"四张都得发到"：队列深度是 **1**（只留最新一张），
#    中间三张被丢弃是**设计如此** —— 剪贴板的语义就是"最后一次复制"，
#    把三张过期图依次推过去既慢又会把被控端剪贴板刷成旧内容。
#    真正要守住的是：**最新那一张必须生效**，不能因为丢弃而丢掉最新的。
GOT.clear()
worst = 0.0
for i in range(3, 7):
    t0 = time.time()
    win._push_async({"image_png_b64": f"IMG-{i}"}, f"第{i}张", "图片")
    worst = max(worst, time.time() - t0)
check("连发四张单次最长阻塞 < 200ms", worst < 0.2, f"最长 {worst*1000:.0f}ms")
deadline = time.time() + 15.0
while time.time() < deadline and len(GOT) < 2:
    app.processEvents()
    time.sleep(0.02)
tags = [t for t, _ in GOT]
check("至少两张真正发出（没有因为不等而全部卡死）", len(tags) >= 2, str(tags))
check("最后一张是最新复制的 IMG-6（旧图不许反过来盖掉新图）",
      bool(tags) and tags[-1] == "IMG-6", str(tags))

print(f"\n结果：{OK[0]}/{OK[1]}")
sys.exit(0 if OK[0] == OK[1] else 1)
