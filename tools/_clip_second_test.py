# -*- coding: utf-8 -*-
"""剪贴板图片「第一张能复制、第二张复制不上」复现探针（2026-10-07）

用户报：主控端复制第一张图 OK，复制第二张就过不去了。

本探针只做一件事：用**真实的** _ClipWorker 轮询线程 + 真实的
_on_local_clip / _on_remote_clip / _push_async，复现"连续复制两张不同图"，
然后从**外部可观测状态**（真读 Windows 剪贴板）判断第二张有没有到被控端。

⛔ 判据铁律（照抄 MEMORY.md）：
   - 不看函数返回值，看系统剪贴板里到底躺着哪张图；
   - 不自己写假的 _push_async / _on_remote_clip，必须用被测代码本体；
   - 计时期间要转 Qt 事件循环，否则跨线程 Signal 一个都收不到。
"""
import base64
import io
import os
import sys
import threading
import time
import json as _json
import http.client
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
#⛔ 绝不能 offscreen：那个平台的剪贴板是空壳（mimeData 恒 None）。
if sys.platform == "win32":
    os.environ.pop("QT_QPA_PLATFORM", None)
else:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ctypes                                                     # noqa: E402
import socket as _sock_mod                                       # noqa: E402
from PIL import Image                                             # noqa: E402
from PySide6.QtWidgets import QApplication                       # noqa: E402
from PySide6.QtCore import QObject                                # noqa: E402

import agent.agent as A                                           # noqa: E402
import gui.remote as R                                            # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  [OK]   " if ok else "  [FAIL] ") + name +
          (f"   {detail}" if detail else ""), flush=True)


def section(t):
    print(f"\n=== {t} ===", flush=True)


# --------------------------------------------------------------------------
# 独立于被测代码的剪贴板读取（判据的唯一事实来源）
# --------------------------------------------------------------------------
_u32 = ctypes.windll.user32
_k32 = ctypes.windll.kernel32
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


def _open():
    for _ in range(30):
        if _u32.OpenClipboard(0):
            return True
        time.sleep(0.03)
    return False


def _handle(h):
    if not h:
        return b""
    p = _k32.GlobalLock(h)
    if not p:
        return b""
    try:
        return ctypes.string_at(p, _k32.GlobalSize(h))
    finally:
        _k32.GlobalUnlock(h)


def os_clip_png():
    """从系统剪贴板读回 PNG（注册格式优先，其次 CF_DIB→PNG）。"""
    if not _open():
        return b""
    try:
        fmt = _u32.RegisterClipboardFormatW("PNG")
        if fmt:
            d = _handle(_u32.GetClipboardData(fmt))
            if d[:8] == b"\x89PNG\r\n\x1a\n":
                return d
        return A._dib_to_png(_handle(_u32.GetClipboardData(CF_DIB)))
    finally:
        _u32.CloseClipboard()


def img_sig(png):
    """图片签名：尺寸 + 中心像素。用来判断"是不是同一张图"，而不是比字节。"""
    if not png:
        return None
    try:
        im = Image.open(io.BytesIO(png))
        im.load()
        return (im.size, im.convert("RGB").getpixel(
            (im.width // 2, im.height // 2)))
    except Exception:
        return None


def _mk(w, h, rgb):
    b = io.BytesIO()
    Image.new("RGB", (w, h), rgb).save(b, format="PNG")
    return b.getvalue()


# --------------------------------------------------------------------------
# 「用户在本机复制」= 写真实 Windows 剪贴板。
# ⛔ 不能用 A._clip_set_image：上面已把它换成 agent 的内存实现。
#    这里照抄一份**未经改动的真实 Win32 写入**，模拟"从别的程序复制"。
# --------------------------------------------------------------------------
def user_copy_png(png):
    """模拟用户在本机复制了一张图（外部程序写剪贴板）。"""
    if not _open():
        return False
    try:
        img = Image.open(io.BytesIO(png))
        img.load()
        bmp = io.BytesIO()
        img.convert("RGB").save(bmp, format="BMP")
        dib = bmp.getvalue()[14:]
        _u32.EmptyClipboard()

        def _put(fmt, data):
            h = _k32.GlobalAlloc(0x0002, len(data))     # GMEM_MOVEABLE
            if not h:
                return False
            p = _k32.GlobalLock(h)
            if not p:
                _k32.GlobalFree(h)
                return False
            try:
                ctypes.memmove(p, data, len(data))
            finally:
                _k32.GlobalUnlock(h)
            return bool(_u32.SetClipboardData(fmt, h))
        ok = _put(CF_DIB, dib)
        fmt = _u32.RegisterClipboardFormatW("PNG")
        if fmt:
            ok = _put(fmt, png) or ok
        return bool(ok)
    finally:
        _u32.CloseClipboard()


# --------------------------------------------------------------------------
# ⛔⛔ agent 的剪贴板必须换成**独立的内存实现**。
#
#   本探针里 agent 和主控端跑在**同一个进程**，默认共用同一份 Windows
#   剪贴板 —— 那不是"两台机器"：Qt 的 setImage 持锁期间 agent 读不到，
#   实测 agent_clip_sig() 间歇返回 None，四个判据全假失败。
#   两端共用一份剪贴板时，"本机复制的图"和"被控端的图"是同一份数据，
#   回环与覆盖都测不出来。
#
#   所以：agent 用内存剪贴板（模拟远端机器），主控端用真实 Windows 剪贴板。
#   判据依然是外部可观测状态（agent 那侧到底躺着什么），
#   只是把"观察 agent 的剪贴板"改成读它的内存账本。
# --------------------------------------------------------------------------
REMOTE = {"text": "", "png": b""}


def _rem_set(text):
    REMOTE["text"] = str(text)
    REMOTE["png"] = b""


def _rem_get():
    return REMOTE["text"]


def _rem_set_image(png):
    if not png:
        return False
    REMOTE["png"] = bytes(png)
    REMOTE["text"] = ""
    return True


def _rem_get_image():
    return REMOTE["png"]


A._clip_set = _rem_set
A._clip_get = _rem_get
A._clip_set_image = _rem_set_image
A._clip_get_image = _rem_get_image


# 起一个真实的 agent HTTP 服务（handler 内部逻辑全真，只换剪贴板后端）
# --------------------------------------------------------------------------
received = []


class _Srv(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


srv = _Srv(("127.0.0.1", 0), A.Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.4)
print(f"  测试 agent: 127.0.0.1:{PORT}", flush=True)

app = QApplication.instance() or QApplication(sys.argv)


def _agent_get():
    """走真实 HTTP GET /clipboard，返回 (status, obj)。"""
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    try:
        c.request("GET", "/clipboard")
        r = c.getresponse()
        return r.status, _json.loads(r.read().decode("utf-8", "replace"))
    finally:
        c.close()


def agent_clip_sig():
    """agent 侧剪贴板里那张图的签名。"""
    try:
        _st, o = _agent_get()
        return img_sig(base64.b64decode(o.get("image_png_b64", "")))
    except Exception:
        return None


# --------------------------------------------------------------------------
# 借真实方法的窗口替身（不建真窗口，免得开流）
# --------------------------------------------------------------------------
class Win(QObject):
    _on_local_clip = R.RemoteWindow._on_local_clip
    _on_remote_clip = R.RemoteWindow._on_remote_clip
    _push_async = R.RemoteWindow._push_async
    # ⛔ 同上：2026-10-08 `_push_async` 拆成"入队 + _clip_flush"，
    #    借真实方法就必须连新方法一起借。
    _clip_flush = R.RemoteWindow._clip_flush
    _write_local_clip = R.RemoteWindow._write_local_clip
    statusBar = lambda self: _StatusBar()

    def __init__(self):
        super().__init__()
        self._clip_sync = True
        self._clip_last_sent = ""
        self._clip_last_got = ""
        self._clip_ignore = ""
        self._clip_last_sent_img = ""
        self._clip_last_got_img = ""
        #⛔⛔ 这个字段是本轮修复新增的。漏了它不会让测试"跑不起来"——
        #   Qt 的槽包装会把 AttributeError 吞掉，探针照样全绿，
        #   而被测代码其实一次都没执行（正是 MEMORY.md 说的
        #   "不抛异常是最弱的判据"）。凡是借真实方法的替身，
        #   **必须与真实类同步新增字段**，否则判据是假的。
        self._clip_got_agent_sha = ""
        self._clip_pusher = None
        # ⛔ 同上：2026-10-08 新增的入队字段与"正在写回"标志，必须同步。
        self._clip_pending = None
        self._clip_writing = False
        self.cam = {"url": f"127.0.0.1:{PORT}", "token": ""}

    def _base(self):
        return f"http://127.0.0.1:{PORT}"


class _StatusBar:
    def __init__(self):
        self.msgs = []

    def showMessage(self, m, t=0):
        self.msgs.append(m)


# --------------------------------------------------------------------------
# 记录 setImage 被调了几次、每次写的是什么图
# --------------------------------------------------------------------------
set_calls = []


def _qimage_png(img):
    from PySide6.QtCore import QBuffer, QByteArray
    if img is None or img.isNull():
        return b""
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QBuffer.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


# QClipboard.setImage 是实例方法，替换类属性即可全局拦截
from PySide6.QtGui import QClipboard                                # noqa: E402

_real_clip_setImage = QClipboard.setImage


def spy_setImage(self, img):
    try:
        set_calls.append(img_sig(_qimage_png(img)))
    except Exception:
        set_calls.append(("ERR", None))
    return _real_clip_setImage(self, img)


QClipboard.setImage = spy_setImage


def pump(sec):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()


# --------------------------------------------------------------------------
section("0. 前提守卫")
# --------------------------------------------------------------------------
png1 = _mk(300, 200, (200, 40, 40))
png2 = _mk(120, 90, (40, 90, 220))
sig1, sig2 = img_sig(png1), img_sig(png2)
check("两张测试图内容不同", sig1 != sig2, f"{sig1} vs {sig2}")

user_copy_png(png1)          # 先放一张图，确认本机剪贴板可读
time.sleep(0.2)
probe_sig = img_sig(os_clip_png())
check("前提：本机剪贴板可读（offscreen 环境会在这里失败）",
      probe_sig is not None, str(probe_sig))
if probe_sig is None:
    print("\n环境无剪贴板实现，跳过（环境原因，非功能结论）")
    srv.shutdown()
    sys.exit(1)
REMOTE["text"] = ""
REMOTE["png"] = b""

# --------------------------------------------------------------------------
section("1. 真实轮询线程常驻（复现产品的真实时序）")
win = Win()
worker = R._ClipWorker(f"http://127.0.0.1:{PORT}", win)
worker.got.connect(win._on_remote_clip)
worker.start()
time.sleep(0.3)
check("轮询线程已启动", worker.isRunning())

# --------------------------------------------------------------------------
section("2. 复制第一张图")
user_copy_png(png1)
pump(0.2)
win._on_local_clip()          # 模拟 QClipboard.dataChanged
pump(2.5)                     # 等推送线程 + 至少一轮轮询
got1 = agent_clip_sig()
check("第一张图到了被控端", got1 == sig1, f"被控端={got1} 期望={sig1}")
local_after1 = img_sig(os_clip_png())
print(f"  第一张推完后本机剪贴板: {local_after1}", flush=True)

# --------------------------------------------------------------------------
section("3. ⛔ 核心判据：被控端那张图不动时，轮询不得重写本机剪贴板")
#⛔⛔ 这条判据的**素材必须是 PIL 编码的图**（外部程序复制的真实形态）。
#   我最初用"主控端自己推上去的图"当素材，结果两侧 sha 恰好相等
#   （都是 Qt 编码的），修复前后都是 0 次重写 → 判据毫无测力，
#   却显示"通过"。这正是 MEMORY.md 反复强调的：判据必须先自证有效。
#   真实用户从微信/浏览器/截图工具复制过来的图，走的是 agent 的
#   CF_DIB→PIL 重建路径，与本机 Qt 编码不同 —— 那才是 bug 现场。
# ⛔ 这条必须真的能失败：修复前 4 秒被重写 3 次（1.5 秒一轮），
#   修复后 0 次。
#⛔ 必须先换一张**不同的**图：第 2 节已经把 png1 推上去了，
#   同值不算"变化"，第 1 轮的 setImage 断言就不成立。
png_ext = _mk(333, 222, (30, 160, 90))     # 模拟"用户在被控端复制了别的图"
REMOTE["png"] = png_ext
set_calls.clear()
pump(2.5)                     # 第 1 轮：应当被正常取回一次
check("agent 换图后被取回一次（有且仅有一次）",
      len(set_calls) == 1, f"setImage {len(set_calls)} 次")
# 关键：agent 侧内容**不变**，继续静置，不该再有任何写入
set_calls.clear()
pump(5.0)                     # ≈ 3 轮轮询
check("⛔ agent 内容不变时，轮询不再重写本机剪贴板",
      len(set_calls) == 0,
      f"5 秒内被重写 {len(set_calls)} 次（修复前应约 3 次）")
for s in set_calls:
    print(f"    setImage <- {s}", flush=True)

# --------------------------------------------------------------------------
section("3b. ⛔⛔ 前提自证：agent 侧 sha 与本机侧 sha 确实是两个空间")
#   这条不是装饰。整轮修复的前提就是"两个 sha 永不相等"。
#   若哪天 Qt 改成和 PIL 一样编码，这条会失败 —— 那时判据要重新设计。
#   按 MEMORY.md：判据依赖的前提必须做成显式可观测守卫。
_st, obj = _agent_get()
agent_sha1 = str(obj.get("image_sha", ""))
b64_local, sha_local = R._local_clip_image()
check("agent 侧 sha 非空", bool(agent_sha1), agent_sha1)
check("本机侧 sha 非空", bool(sha_local), sha_local)
check("⛔ 两个 sha 空间确实不同（这正是 bug 的根因）",
      agent_sha1 != sha_local, f"agent={agent_sha1} local={sha_local}")
check("去重判据用的是 agent 侧 sha（_clip_got_agent_sha 已记住这张）",
      win._clip_got_agent_sha == agent_sha1,
      f"记账={win._clip_got_agent_sha} agent={agent_sha1}")

# --------------------------------------------------------------------------
section("4. 复制第二张图（用户报失败的那一步）")
#⛔⛔ 这里是用户报的现象本身，也是本轮修复的**主判据**。
#   真实时序：被控端剪贴板上还留着上一张图 → 用户在本机复制第二张 →
#   推送是异步的（几百 KB ~ 几 MB）→ 在推送完成之前，轮询线程又跑一轮，
#   把 agent 侧那张旧图**重新 setImage 回本机剪贴板** → 用户刚复制的第二张
#   被系统抢掉 → 推出去的是哪张图全看赛跑结果。
# ⛔ 判据必须落在"**推送进行中**本机剪贴板里是什么"，事后看最终状态会
#   漏掉竞态（推送完成后本机又被写回第二张，看起来一切正常）。
pump(0.3)
user_copy_png(png2)       # 用户复制第二张
pump(0.05)
#⛔⛔ 必须给推送**限速**，否则本机到本机 0.05 秒就传完，中间态只取到
#   1 次，判据毫无测力（实测取样 1 次）。真实场景是 1~3MB 截图走
#   局域网，秒级 —— 那个时间窗里轮询线程必然插进来抢剪贴板。
#   限速打在 socket.sendall 上（socket 层），与 HTTP/TCP 真实路径一致。
_rate = [0]
_real_sendall = _sock_mod.socket.sendall


def _slow_sendall(self, data, *a, **kw):
    if _rate[0]:
        n = len(data)
        step = max(1, n // 6)
        for i in range(0, n, step):
            _real_sendall(self, data[i:i + step])
            time.sleep(0.25)
        return None
    return _real_sendall(self, data, *a, **kw)


_sock_mod.socket.sendall = _slow_sendall
_rate[0] = 1

win._on_local_clip()
#⛔ 推送还在跑的时候就开始采样
mid_states = []
t0 = time.time()
while time.time() - t0 < 6.0:
    app.processEvents()
    p = win._clip_pusher
    if p is not None and p.isRunning():
        mid_states.append(img_sig(os_clip_png()))
    time.sleep(0.02)
check("⛔ 取到了推送过程中的中间态（判据前提成立）",
      len(mid_states) >= 5, f"只取到 {len(mid_states)} 次 —— 判据无测力")
check("⛔ 推送过程中本机剪贴板没被 agent 的旧图抢回",
      bool(mid_states) and all(s == sig2 for s in mid_states),
      f"推送期间取样 {len(mid_states)} 次，被抢回 "
      f"{sum(1 for s in mid_states if s != sig2)} 次")
for s in mid_states[:5]:
    print(f"    推送中取样 -> {s}", flush=True)
_rate[0] = 0
_sock_mod.socket.sendall = _real_sendall

pump(4.0)
got2 = agent_clip_sig()
check("第二张图到了被控端", got2 == sig2, f"被控端={got2} 期望={sig2}")
local_after2 = img_sig(os_clip_png())
print(f"  第二张推完后本机剪贴板: {local_after2}", flush=True)
check("第二张推完后本机剪贴板就是第二张（没被旧图抢回）",
      local_after2 == sig2, f"本机={local_after2}")

# --------------------------------------------------------------------------
section("5. 记账状态（诊断用）")
print(f"  _clip_last_sent_img = {win._clip_last_sent_img}", flush=True)
print(f"  _clip_last_got_img  = {win._clip_last_got_img}", flush=True)
print(f"  agent 侧 image_sha  = "
      f"{agent_clip_sig()}", flush=True)

# --------------------------------------------------------------------------
section("6. 连发第三、第四张（连续性）")
for i, (w, h, c) in enumerate([(64, 48, (10, 200, 10)),
                               (200, 150, (250, 200, 10))], start=3):
    p = _mk(w, h, c)
    s = img_sig(p)
    user_copy_png(p)
    pump(0.05)
    win._on_local_clip()
    pump(5.0)
    g = agent_clip_sig()
    check(f"第 {i} 张图到了被控端", g == s, f"被控端={g} 期望={s}")

# --------------------------------------------------------------------------
worker.stop()
worker.wait(3000)
QClipboard.setImage = _real_clip_setImage
srv.shutdown()
srv.server_close()

print(f"\n{'=' * 56}")
print(f"通过 {len(PASS)}  失败 {len(FAIL)}")
if FAIL:
    for f in FAIL:
        print(f"  FAIL: {f}")
sys.exit(1 if FAIL else 0)
