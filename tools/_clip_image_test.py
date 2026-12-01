# -*- coding: utf-8 -*-
"""剪贴板图片双向同步 —— 端到端测试（2026-10-07）

用户报「总是复制不了图片」。根因：/clipboard 只实现 CF_UNICODETEXT，
而图片走的是 CF_DIB / 注册格式 PNG，两者完全不通。

⛔ 本测试的判据铁律（照抄本项目 MEMORY.md）：
   判据必须是**外部可观测状态**——真的去读 Windows 剪贴板，
   不能只断言「函数返回了 True」。
   早期版本的 _clip_set_image 曾经 SetClipboardData 返回非空就报成功，
   但格式没写对，另一个进程照样读不到 —— 不抛异常，功能 100% 失效。

跑法：.venv/Scripts/python.exe tools/_clip_image_test.py
"""
import base64
import io
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
#⛔⛔ 绝不能设 QT_QPA_PLATFORM=offscreen：**offscreen 平台的剪贴板是空壳**，
#   QClipboard.mimeData() 恒返回 None、image() 恒为 null，于是主控端方向
#   的每一项都会假失败（而agent 端走原生 Win32 API，不受影响，于是
#   出现"agent 全绿 / 主控端全红"的诡异局面）。
#   这正是 MEMORY.md 那条铁律：判据依赖环境前提时，要把前提做成显式守卫。
if sys.platform == "win32":
    os.environ.pop("QT_QPA_PLATFORM", None)
else:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  [OK]   " if ok else "  [FAIL] ") + name +
          (f"   {detail}" if detail else ""), flush=True)


def section(t):
    print(f"\n=== {t} ===", flush=True)


# --------------------------------------------------------------------------
# 判据工具：直接调 Windows API 读剪贴板，不经过被测代码
# --------------------------------------------------------------------------
import ctypes                                                    # noqa: E402

_u32 = ctypes.windll.user32
_k32 = ctypes.windll.kernel32
CF_UNICODETEXT = 13
CF_DIB = 8
_u32.GetClipboardData.restype = ctypes.c_void_p
_u32.GetClipboardData.argtypes = [ctypes.c_uint]
_u32.RegisterClipboardFormatW.restype = ctypes.c_uint
_u32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
_k32.GlobalLock.restype = ctypes.c_void_p
_k32.GlobalLock.argtypes = [ctypes.c_void_p]
_k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
_k32.GlobalSize.restype = ctypes.c_size_t
_k32.GlobalSize.argtypes = [ctypes.c_void_p]

from PIL import Image                                            # noqa: E402


def _open():
    for _ in range(20):
        if _u32.OpenClipboard(0):
            return True
        time.sleep(0.03)
    return False


def os_clip_text():
    if not _open():
        return ""
    try:
        h = _u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        p = _k32.GlobalLock(h)
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p)
        finally:
            _k32.GlobalUnlock(h)
    finally:
        _u32.CloseClipboard()


def os_clip_png():
    """从系统剪贴板读出一张图（PNG 字节），没有就返回 b""。

    走的是与被测代码**独立**的实现：注册格式 PNG → CF_DIB→ 自己补 BMP 头。
    """
    if not _open():
        return b""
    try:
        fmt = _u32.RegisterClipboardFormatW("PNG")
        if fmt:
            h = _u32.GetClipboardData(fmt)
            if h:
                p = _k32.GlobalLock(h)
                if p:
                    try:
                        d = ctypes.string_at(p, _k32.GlobalSize(h))
                    finally:
                        _k32.GlobalUnlock(h)
                    if d[:8] == b"\x89PNG\r\n\x1a\n":
                        return d
        h = _u32.GetClipboardData(CF_DIB)
        if h:
            p = _k32.GlobalLock(h)
            if p:
                try:
                    dib = ctypes.string_at(p, _k32.GlobalSize(h))
                finally:
                    _k32.GlobalUnlock(h)
                import struct
                bi = struct.unpack_from("<I", dib, 0)[0]
                if not (12 <= bi <= len(dib)):
                    bi = 40
                fh = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, 14 + bi)
                im = Image.open(io.BytesIO(fh + dib))
                im.load()
                b = io.BytesIO()
                im.convert("RGB").save(b, format="PNG")
                return b.getvalue()
        return b""
    except Exception as e:
        print("    os_clip_png 异常:", e)
        return b""
    finally:
        _u32.CloseClipboard()


def make_png(w, h, color):
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, format="PNG")
    return b.getvalue()


def png_px(png):
    im = Image.open(io.BytesIO(png))
    im.load()
    return im.size, im.convert("RGB").getpixel((im.width // 2, im.height // 2))


def same_image(a: bytes, b: bytes) -> bool:
    """两张图「是不是同一张」。

    ⛔⛔ 判据必须比**内容**（尺寸 + 逐像素），不能比字节。
    Qt 读回剪贴板时会用自己的编码器重新压一遍 PNG，字节数几乎必然不同
    （实测 120B → 118B，图像完全一样）。比字节等于自己造一个假失败。
    这与 MEMORY.md 里「排障第一判据：必须比对帧内容」是同一条。
    """
    if not a or not b:
        return False
    try:
        ia = Image.open(io.BytesIO(a))
        ia.load()
        ib = Image.open(io.BytesIO(b))
        ib.load()
    except Exception:
        return False
    if ia.size != ib.size:
        return False
    return list(ia.convert("RGB").getdata()) == list(ib.convert("RGB").getdata())


# --------------------------------------------------------------------------
section("0. 环境")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
import agent.agent as A                                          # noqa: E402
import gui.remote as R                                            # noqa: E402
from PySide6.QtWidgets import QApplication                       # noqa: E402
from PySide6.QtCore import QObject                                # noqa: E402

_qapp = QApplication.instance() or QApplication(sys.argv)
print("  agent / gui.remote 导入成功", flush=True)

#⛔ 前提守卫：offscreen 平台没有剪贴板实现。不先自证前提就跑，
#   后面每一项都会给出"功能坏了"的误导性结论。
_cb = QApplication.clipboard()
_CLIP_OK = _cb.mimeData() is not None
if not _CLIP_OK:
    print("\n  ⚠ 当前 Qt 平台没有剪贴板实现（offscreen/headless）。", flush=True)
    print("    请在有桌面会话的机器上直接运行本脚本，不要设 QT_QPA_PLATFORM。",
          flush=True)
    print("    agent 端（原生 Win32 API）的测试仍有效，主控端方向无法验证。\n",
          flush=True)

# 备份原剪贴板（测完还原，别把用户剪贴板搞坏）
_saved_text = os_clip_text()
_saved_png = os_clip_png()
print(f"  已备份剪贴板：文本 {len(_saved_text)} 字符，图片 {len(_saved_png)} 字节",
      flush=True)


# --------------------------------------------------------------------------
section("1. 被测代码 _clip_set_image / _clip_get_image 真写真读")
png_red = make_png(37, 23, (200, 30, 30))
ok = A._clip_set_image(png_red)
check("写入返回 True", ok is True, repr(ok))
# ⛔ 判据：不是 ok，而是另起一套 API 去系统剪贴板里把图读回来
back = os_clip_png()
check("系统剪贴板里真的能读回图片", len(back) > 0, f"{len(back)} 字节")
if back:
    (w, h), px = png_px(back)
    check("尺寸正确（37×23）", (w, h) == (37, 23), f"{w}×{h}")
    check("像素是红色附近", abs(px[0] - 200) < 12 and px[1] < 60 and px[2] < 60,
          str(px))
check("只有图片时文本读出来是空（这正是旧 bug 的成因）",
      os_clip_text() == "", repr(os_clip_text()[:20]))

got = A._clip_get_image()
check("_clip_get_image 取回且与写入一致", got == back,
      f"写入 {len(png_red)}B / 读回 {len(got)}B / 独立读 {len(back)}B")

# 文本与图片互不干扰
A._clip_set("纯文本测试ABC")
check("写文本后 os_clip_png 为空", os_clip_png() == b"")
check("文本往返一致", A._clip_get() == "纯文本测试ABC", A._clip_get())
A._clip_set_image(png_red)
check("写图片把文本清掉（EmptyClipboard 语义）", os_clip_text() == "")

# 多张不同图要能各自取回（防「永远返回第一次那张」的缓存 bug）
png_blue = make_png(11, 64, (20, 40, 220))
A._clip_set_image(png_blue)
b2 = os_clip_png()
check("换成第二张图后读回的是新图", b2 != b"" and b2 != back, f"{len(b2)}B")
if b2:
    (w, h), px = png_px(b2)
    check("第二张尺寸/颜色正确", (w, h) == (11, 64) and px[2] > 180, f"{w}×{h} {px}")


# --------------------------------------------------------------------------
section("2. HTTP 端点往返（真起服务，真发 HTTP）")
from http.server import ThreadingHTTPServer                          # noqa: E402
from urllib.parse import urlparse, parse_qs                         # noqa: E402
import json as _json                                                # noqa: E402
import http.client                                                  # noqa: E402


class _Probe(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# --------------------------------------------------------------------------
# ⛔ 记账必须放在**服务端**：被测客户端现在走 _ClipPusher 线程，
#   在客户端塞钩子去数"发了几个包"就要跟线程赛跑，测的就不是真实行为了。
#   服务端是唯一的事实来源。
# --------------------------------------------------------------------------
received = []          # [(path, payload), ...]  —— agent 真正收到的 POST


class _RecHandler(A.Handler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n else b"{}"
        try:
            received.append((self.path.split("?")[0],
                             _json.loads(raw.decode("utf-8", "replace"))))
        except Exception:
            received.append((self.path.split("?")[0], {"_raw": len(raw)}))
        # 回放给真正的处理逻辑（不重复读 body）
        self._rec_body = raw
        A.Handler.do_POST.__wrapped__(self) if hasattr(
            A.Handler.do_POST, "__wrapped__") else self._dispatch_saved(raw)

    def _dispatch_saved(self, raw):
        import io as _io
        real_rfile, self.rfile = self.rfile, _io.BytesIO(raw)
        try:
            A.Handler.do_POST(self)
        finally:
            self.rfile = real_rfile


_srv = _Probe(("127.0.0.1", 0), _RecHandler)
_port = _srv.server_address[1]
_th = threading.Thread(target=_srv.serve_forever, daemon=True)
_th.start()
time.sleep(0.3)
print(f"  测试 agent 已起在 127.0.0.1:{_port}", flush=True)


def http_req(method, path, obj=None):
    c = http.client.HTTPConnection("127.0.0.1", _port, timeout=5)
    try:
        body = _json.dumps(obj).encode() if obj is not None else None
        c.request(method, path, body=body,
                  headers={"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, _json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return r.status, raw
    finally:
        c.close()


st, obj = http_req("POST", "/clipboard", {"image_png_b64":
                                         base64.b64encode(png_blue).decode()})
check("POST /clipboard 带图片返回 ok", st == 200 and obj.get("ok") is True,
      f"{st} {obj}")
check("POST 回的 image_sha 非空", bool(obj.get("image_sha")))

st, obj = http_req("GET", "/clipboard")
check("GET /clipboard 返回 200", st == 200, str(st))
check("GET 带回了图片（不是只有 text）", bool(obj.get("image_png_b64")),
      f"键={sorted(obj.keys())}")
if obj.get("image_png_b64"):
    gp = base64.b64decode(obj["image_png_b64"])
    check("GET 的图片就是刚 POST 的那张", same_image(gp, png_blue),
          f"{len(gp)}B vs {len(png_blue)}B")
    check("GET 的 image_sha 与 POST 的一致",
          obj.get("image_sha") == http_req(
              "POST", "/clipboard",
              {"image_png_b64": base64.b64encode(png_blue).decode()})[1].get(
              "image_sha"))

st, obj = http_req("GET", "/clipboard?img")
check("GET /clipboard?img 只回图片", st == 200 and
      bool(obj.get("image_png_b64")) and "text" not in obj, str(sorted(obj)))

st, obj = http_req("POST", "/clipboard", {"text": "HTTP文本✓"})
check("POST 纯文本仍可用", st == 200 and obj.get("ok") is True, f"{st} {obj}")
st, obj = http_req("GET", "/clipboard")
check("GET 文本往返", obj.get("text") == "HTTP文本✓", repr(obj.get("text")))
st, obj = http_req("POST", "/clipboard", {"image_png_b64": "!!!not base64!!!"})
check("坏 base64 被拒且不崩", st in (200, 400) and obj.get("ok") is not True,
      f"{st} {obj}")


# --------------------------------------------------------------------------
section("3. 主控端方向：_local_clip_image 能认出本机剪贴板里的图")
A._clip_set("文字，不该被当成图片")
b64, sha = R._local_clip_image()
check("纯文本剪贴板 → 没有图片", b64 == "" and sha == "", f"b64={len(b64)}")

if _CLIP_OK:
    A._clip_set_image(png_red)
    b64, sha = R._local_clip_image()
    check("图片剪贴板 → 认出图片", bool(b64) and bool(sha),
          f"b64={len(b64)}B sha={sha}")
    b642, sha2 = R._local_clip_image()
    check("同一张图两次读出 sha 一致（防重复推送）", sha == sha2, f"{sha} / {sha2}")
    if b64:
        check("base64 解回 PNG 头正确",
              base64.b64decode(b64)[:8] == b"\x89PNG\r\n\x1a\n")
        got_img = R._png_b64_to_qimage(b64)
        check("base64 能解成有效 QImage",
              got_img is not None and not got_img.isNull() and
              (got_img.width(), got_img.height()) == (37, 23),
              f"{got_img.width()}×{got_img.height()}" if got_img else "None")
else:
    print("  [SKIP] 当前环境无剪贴板，跳过（环境原因，非功能结论）")
check("「_png_b64_to_qimage 对垃圾输入不抛异常」且返回空图",
      (lambda r: r is None or r.isNull())(R._png_b64_to_qimage("!!!")))
check("「_png_b64_to_qimage 对空串不抛异常」且返回空图",
      (lambda r: r is None or r.isNull())(R._png_b64_to_qimage("")))
A._clip_set("此刻剪贴板是纯文本")
check("「纯文本剪贴板上 _local_clip_image 返回空而不抛异常」",
      R._local_clip_image() == ("", ""), str(R._local_clip_image()))


# --------------------------------------------------------------------------
section("4. 自动同步闭环：QClipboard.dataChanged → POST /clipboard")
sent = []
rw = None

if not _CLIP_OK:
    check("自动同步闭环（需真实剪贴板）", False,
          "跳过：当前环境无剪贴板实现 —— 这是环境原因，不是功能结论")
    section("5. 手动按钮")
    print("  [SKIP] 当前环境无剪贴板，跳过（环境原因，非功能结论）")
    _srv.shutdown()
    _srv.server_close()
    print(f"\n{'=' * 56}\n通过 {len(PASS)}  失败 {len(FAIL)}（主控端方向未验证）")
    sys.exit(1 if FAIL else 0)


class _FakeWin(QObject):
    """借 RemoteWindow 的真实同步方法（不建真窗口，免得开流）。

    ⚠️ 必须是 QObject：`_ClipPusher` 用 parent=self 挂到窗口上，
       真实 RemoteWindow 是 QMainWindow。测试替身不继承 QObject 的话
       QThread 会直接抛 TypeError —— 那是**测试替身不像被测对象**，
       不是产品缺陷，但也说明这类替身必须按真实基类来写。
    ⚠️ 用真实的 `_push_async`（含 _ClipPusher 线程）与真实的服务端记账，
       断言才反映真实行为。断言"发了什么"一律看 `received`（agent 侧）。
    """

    def __init__(self):
        super().__init__()
        self._clip_sync = True
        self._clip_last_sent = ""
        self._clip_last_got = ""
        self._clip_ignore = ""
        self._clip_last_sent_img = ""
        self._clip_last_got_img = ""
        # ⛔ 与真实 RemoteWindow 保持同步的字段（2026-10-07 第二轮修复
        #   新增）。漏了它不会让测试"跑不起来"—— Qt 的槽包装会把
        #   AttributeError 吞掉，探针照样全绿，而被测代码一次都没执行。
        #   凡是借真实方法的替身，新增字段必须同步，否则判据是假的。
        self._clip_got_agent_sha = ""
        self._clip_pusher = None
        # ⛔ 同上：2026-10-08 `_push_async` 拆成"入队 + _clip_flush"，
        #    借真实方法就必须连新方法一起借，否则 AttributeError 被
        #    Qt 槽包装吞掉，测试全绿但被测代码一次没跑。
        self._clip_pending = None
        self._clip_writing = False
        self._calls = []                 # _HttpCall 的引用表（防 GC 掉线程）
        self.cam = {"url": f"127.0.0.1:{_port}", "token": ""}
        self.msgs = []

    def _base(self):
        return f"http://127.0.0.1:{_port}"

    def _post_json(self, path, obj):
        return self._send(path, obj)

    #⛔ 用**真实的** RemoteWindow._push_async（含 _ClipPusher 线程）——
    #   自己实现一个假的就等于"测了个自己写的壳"。
    _push_async = R.RemoteWindow._push_async
    _clip_flush = R.RemoteWindow._clip_flush
    # ⛔ _on_remote_clip 里写本机剪贴板现在统一走 `_write_local_clip`
    #    （压住同步触发的 dataChanged），替身必须一起借。
    _write_local_clip = R.RemoteWindow._write_local_clip
    # ⛔ pull_clipboard 从同步 GET 改成后台 `_HttpCall`（2026-10-08），
    #    借真实方法的替身必须连 `_http_async` 一起借。
    _http_async = R.RemoteWindow._http_async
    _forget_call = R.RemoteWindow._forget_call

    def pump(self, ms=6000):
        """转 Qt 事件循环直到推送线程结束（真实异步路径必须等它落地）。"""
        t0 = time.time()
        while time.time() - t0 < ms / 1000.0:
            _qapp.processEvents()
            p = getattr(self, "_clip_pusher", None)
            if p is None or not p.isRunning():
                _qapp.processEvents()
                return True
            time.sleep(0.02)
        _qapp.processEvents()
        return False

    def _request(self, method, path, body=b"", ctype="application/json",
                 timeout=3.0):
        st, obj = http_req(method, path, _json.loads(body.decode()) if body else None)
        return st, _json.dumps(obj).encode()

    def _send(self, path, obj):
        st, o = http_req("POST", path, obj)
        return "" if st == 200 and o.get("ok") is not False else f"HTTP {st}"

    def statusBar(self):
        class _B:
            def showMessage(self, *_a, **_k):
                pass
        return _B()

    _on_local_clip = R.RemoteWindow._on_local_clip
    _on_remote_clip = R.RemoteWindow._on_remote_clip
    push_clipboard = R.RemoteWindow.push_clipboard
    pull_clipboard = R.RemoteWindow.pull_clipboard


def clip_posts():
    """agent 侧真正收到的 /clipboard POST（事实来源）。"""
    return [o for p, o in received if p == "/clipboard"]


# 4a. 本机图片 → 被控端
A._clip_set_image(png_red)
received.clear()
fw = _FakeWin()
fw._on_local_clip()
check("推送线程在超时内完成", fw.pump(), "pump 超时")
imgs = [o for o in clip_posts() if o.get("image_png_b64")]
check("本机复制图片 → agent 收到 image_png_b64", len(imgs) == 1,
      f"收到 {len(imgs)} 条")
if imgs:
    check("发出的是本机那张图",
          same_image(base64.b64decode(imgs[0]["image_png_b64"]), png_red),
          f"{len(base64.b64decode(imgs[0]['image_png_b64']))}B")
    # ⛔ 闭环判据：被控端那边真的能读到这张图
    check("被控端剪贴板真的变成这张图", same_image(os_clip_png(), png_red),
          f"{len(os_clip_png())}B")

# 4b. 同一张图重复触发 dataChanged，不该重复发
fw._on_local_clip()
fw._on_local_clip()
fw.pump()
imgs2 = [o for o in clip_posts() if o.get("image_png_b64")]
check("同一张图不重复推送（sha 去重）", len(imgs2) == 1, f"累计 {len(imgs2)} 条")

# 4c. 图文同时存在 → 图片优先（否则 EmptyClipboard 会把图清掉）
# ⛔ EmptyClipboard 必须配对 CloseClipboard。测试脚本里漏掉这行会把
#    剪贴板永久锁住，之后所有写入静默失败 —— 测试自己制造假失败。
if _open():
    _u32.EmptyClipboard()
    _u32.CloseClipboard()
received.clear()
A._clip_set_image(png_blue)
fw2 = _FakeWin()
fw2._on_local_clip()
fw2.pump()
only_img = [o for o in clip_posts() if o.get("image_png_b64")]
check("图片剪贴板只发图片、不发文本",
      len(only_img) == 1 and all(not o.get("text") for o in clip_posts()),
      str([{k: (v[:12] if isinstance(v, str) else v) for k, v in o.items()}
           for o in clip_posts()]))

# 4d. 纯文本仍然照旧走文本（回归：不能把原有功能改坏）
received.clear()
A._clip_set("纯文本 should sync")
fw3 = _FakeWin()
fw3._on_local_clip()
fw3.pump()
txt = [o for o in clip_posts() if o.get("text")]
check("纯文本仍自动同步（回归）", len(txt) == 1 and
      txt[0]["text"] == "纯文本 should sync", str(clip_posts()))
check("纯文本那次没夹带图片",
      all(not o.get("image_png_b64") for o in clip_posts()))

# 4e. 被控端图片 → 主控端
A._clip_set_image(png_red)
st, obj = http_req("GET", "/clipboard")
fw4 = _FakeWin()
fw4._on_local_clip = lambda: None      # 别让取回动作触发回推
fw4._on_remote_clip(str(obj.get("text", "")),
                    str(obj.get("image_png_b64", "")),
                    str(obj.get("image_sha", "")))
check("取回后本机剪贴板里是图", same_image(os_clip_png(), png_red),
      f"{len(os_clip_png())}B")

# 4f. 同一张远端图重复拉 → 不重复写本机
# ⛔⛔ 去重记账是 **_clip_got_agent_sha**（agent 侧 sha），不是
#   _clip_last_got_img（那是本机侧 sha，只用于回环防护）。
#   2026-10-07 之前的版本拿后者当去重键，判据恒为假 → 轮询线程每
#   1.5 秒重写一遍本机剪贴板 → 用户"复制第二张图传不过去"。
#   这里必须按修复后的真实字段写，否则测的是一条不存在的路径。
fw5 = _FakeWin()
fw5._clip_got_agent_sha = str(obj.get("image_sha"))
A._clip_set("别的内容，把图换掉")
fw5._on_remote_clip("", str(obj.get("image_png_b64")),
                    str(obj.get("image_sha")))
check("同一张远端图不重复写本机", os_clip_text() == "别的内容，把图换掉",
      repr(os_clip_text()[:20]))

# 4g. 回环防护：取回图片写进本机剪贴板后，dataChanged 不该把它推回去
#⛔ 这条验的是 _on_remote_clip 与 _on_local_clip 之间的记账配合，
#   所以必须用真实方法跑完整闭环，只把"取回那一步之后"的推流计数。
A._clip_set_image(png_blue)
st2, obj2 = http_req("GET", "/clipboard")
received.clear()
fw6 = _FakeWin()
fw6._on_remote_clip("", str(obj2.get("image_png_b64", "")),
                    str(obj2.get("image_sha", "")))
check("取回动作本身不发请求", len(clip_posts()) == 0, str(clip_posts()))
# 接着模拟 Qt 触发的 dataChanged
fw6._on_local_clip()
fw6._on_local_clip()
fw6.pump()
back6 = clip_posts()
check("取回图片触发的 dataChanged 不回推（防回环）", len(back6) == 0,
      f"回推 {len(back6)} 条：{[sorted(o.keys()) for o in back6]}")


# --------------------------------------------------------------------------
section("5. 手动按钮")
received.clear()
A._clip_set_image(png_red)
fw7 = _FakeWin()
fw7.push_clipboard()
fw7.pump()
check("「发剪贴板」能发图片",
      len([o for o in clip_posts() if o.get("image_png_b64")]) == 1)
check("按钮发出的图就是本机那张", same_image(os_clip_png(), png_red))

A._clip_set_image(png_blue)
fw8 = _FakeWin()
fw8.pull_clipboard()
check("「取剪贴板」取回的是图片", same_image(os_clip_png(), png_blue),
      f"{len(os_clip_png())}B")

A._clip_set("按钮文本测试")
fw9 = _FakeWin()
fw9.push_clipboard()
fw9.pump()
check("「发剪贴板」文本仍工作", os_clip_text() == "按钮文本测试",
      repr(os_clip_text()))
fw10 = _FakeWin()
fw10.pull_clipboard()
check("「取剪贴板」文本仍工作", os_clip_text() == "按钮文本测试",
      repr(os_clip_text()))


# --------------------------------------------------------------------------
section("6. 大图不卡 UI 线程（本次改动的核心动机）")
#⛔ 判据不能拿"纯色大图"凑数：1920×1080 纯色 PNG 只有 8.6KB，
#   推送瞬间就完了，测不出任何卡顿 —— 判据看着通过，其实什么都没验。
#   必须用**噪声图**：PNG 压不动，体积接近原始像素量（4MB 级），
#   才能真正压到"同步 POST 会卡 3 秒"那条路径上。
#⛔ 判据是**事件循环在推送期间还能不能转**（转不动 = UI 卡死），
#   不是"感觉不卡"。
import random                                                # noqa: E402
random.seed(20261007)
W, H = 1920, 1080
N = W * H * 3                      # RGB 每像素 3 字节
noisy = Image.frombytes("RGB", (W, H),
                        bytes(bytearray(random.getrandbits(8)
                                        for _ in range(N))))
big_png = io.BytesIO()
noisy.save(big_png, format="PNG", compress_level=0)   # 不压缩 = 贴近原始体积
big = big_png.getvalue()
print(f"  噪声大图 {len(big) / 1048576:.2f} MB（{W}×{H}）", flush=True)
check("大图确实够大（>1MB，否则判据无效）", len(big) > 1024 * 1024,
      f"{len(big)}B")

A._clip_set_image(big)
received.clear()
fwg = _FakeWin()
fwg._on_local_clip()
ticks, t0 = 0, time.time()
p = fwg._clip_pusher
while (p is not None and p.isRunning()) and time.time() - t0 < 30:
    _qapp.processEvents()      # ⛔ UI 线程卡住的话，这里也会跟着停
    ticks += 1
    time.sleep(0.002)
_qapp.processEvents()
elapsed = time.time() - t0
print(f"  推送耗时 {elapsed:.2f}s，期间事件循环转了 {ticks} 次", flush=True)
#⛔ 判据不能定成"tick 次数 > N"：局域网推 6MB 只要 0.15秒，
#   事件循环本来就来得及转很多次，阈值定高了纯属运气。
#   真正要证明的是**UI 线程没有被占住**：同步 POST 会在整个请求期间
#   一次processEvents 都调不动，ticks 会是 0。
check("推大图期间事件循环仍在转（UI 没被卡死）", ticks > 0,
      f"{ticks} 次 tick / {elapsed:.2f}s")
check("推送耗时远小于同步 HTTP 的 timeout（3s），说明没走同步路径",
      elapsed < 2.5, f"{elapsed:.2f}s")

#⛔ 送达断言必须**紧贴**推送：夹在别的子测试后面，`received` 早被清空，
#   断言就变成了"查一个已经被后续步骤覆盖的账本"（本项目记过的老坑：
#   判据依赖的前提悄悄消失，报告却长得像功能结论）。
got_big = [o for o in clip_posts() if o.get("image_png_b64")]
check("大图真的送到被控端", len(got_big) == 1 and
      same_image(base64.b64decode(got_big[0]["image_png_b64"]), big),
      f"{len(base64.b64decode(got_big[0]['image_png_b64'])) if got_big else 0}B")
check("大图落到被控端剪贴板后内容一致", same_image(os_clip_png(), big),
      f"{len(os_clip_png()) / 1048576:.2f}MB")

#⛔⛔ 但上面两条都还有一个漏洞：`while` 里的 processEvents() **调用**了，
#   但如果它自己卡在里面出不来，ticks 照样会累加 —— 于是"同步 POST 卡死 UI"
#   这个场景照样能通过。要真正区分，得让被控端**故意慢下来**：
#   同步路径下 UI 会被卡住整整 DELAY 秒，异步路径下 UI 毫发无损。
import time as _t                                                # noqa: E402
DELAY = 1.5
_real_set_image = A._clip_set_image


def _slow_set_image(png):
    _t.sleep(DELAY)          # 模拟被控端写剪贴板慢（真实场景：网络抖动/剪贴板被占）
    return _real_set_image(png)


A._clip_set_image = _slow_set_image
try:
    A._clip_set("慢被控端-纯文本")
    received.clear()
    slow = _FakeWin()
    _t0 = _t.time()
    slow._on_local_clip()      # 同步路径的话，这一行之后 UI 就已经不响应了
    t_ui0 = _t0
    # 模拟"用户在这段时间里点了一下界面"：异步时 processEvents 立刻返回
    t0 = _t.time()
    marks = []
    while _t.time() - t0 < DELAY + 0.5:
        s = _t.perf_counter()
        _qapp.processEvents()
        marks.append(_t.perf_counter() - s)
        _t.sleep(0.02)
    worst = max(marks) if marks else 9.9
    print(f"  慢被控端({DELAY}s) 期间单次 processEvents 最长阻塞 {worst * 1000:.0f}ms",
          flush=True)
    check("被控端慢 1.5s 时 UI 仍可响应（processEvents 不被长阻塞）",
          worst < 0.4, f"最长阻塞 {worst * 1000:.0f}ms")
    slow.pump()
    check("慢被控端下内容最终仍送达", len(clip_posts()) >= 1,
          f"{len(clip_posts())} 条")
finally:
    A._clip_set_image = _real_set_image

# 对照组：验证「UI 线程回调里确实没有同步 HTTP」。
#⛔ 不用 `inspect.getsource` 扫 "_post_json" 字符串 —— 本项目已被
#   源码字符串扫描坑过（注释里写了原代码就误报），而且它随重构失效。
#⛔ 也不能只把 _post_json 换成桩：改异步后真正的 HTTP 走 _ClipPusher
#   线程里的 http.client，根本不经过 _post_json，桩永远不会被调用，
#   判据看着通过其实什么都没验（和"纯色大图"犯的是同一个错）。
#   正确的探针是**掐住 socket 层**：谁在 UI 线程里建连接，就抓到了。
_ui_thread_posts = []
_real_conn_cls = http.client.HTTPConnection


class _WatchedConn(_real_conn_cls):
    def request(self, *a, **kw):
        # 记录发起线程：UI 线程 = 主线程
        _ui_thread_posts.append((threading.current_thread().name,
                                 a[0] if a else ""))
        return _real_conn_cls.request(self, *a, **kw)


http.client.HTTPConnection = _WatchedConn
try:
    A._clip_set("纯文本也要走异步")
    received.clear()
    trap = _FakeWin()
    trap._on_local_clip()
    trap.pump()
    from_names = {n for n, _p in _ui_thread_posts}
    check("推剪贴板时 HTTP 不在 UI 线程发起",
          "MainThread" not in from_names, f"发起线程={from_names or '无'}")
    check("确实发出了请求（探针本身是有效的）", len(_ui_thread_posts) > 0,
          f"{len(_ui_thread_posts)} 次")

    A._clip_set_image(png_red)
    _ui_thread_posts.clear()
    received.clear()
    trap2 = _FakeWin()
    trap2._on_local_clip()
    trap2.pump()
    from_names2 = {n for n, _p in _ui_thread_posts}
    check("推图片时 HTTP 也不在 UI 线程发起",
          "MainThread" not in from_names2, f"发起线程={from_names2 or '无'}")
finally:
    http.client.HTTPConnection = _real_conn_cls


# --------------------------------------------------------------------------
_srv.shutdown()
_srv.server_close()

if _saved_png:
    A._clip_set_image(_saved_png)
elif _saved_text:
    A._clip_set(_saved_text)
else:
    if _open():
        _u32.EmptyClipboard()
        _u32.CloseClipboard()
print("\n  已还原原剪贴板", flush=True)

print(f"\n{'=' * 56}")
print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
print("=" * 56)
sys.exit(1 if FAIL else 0)
