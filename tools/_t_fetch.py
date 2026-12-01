# -*- coding: utf-8 -*-
"""「从被控端取文件」专项判据（2026-10-12 补的反向通道）。

背景：链路里原来只有「主控→被控」上传，用户要"复制被控端的文件到控制端"
根本没有通道。本轮补了：
  被控端  GET /file/list?path=…  /file/get?path=…（Content-Length 流式回传）
          剪贴板快照带 files（CF_HDROP 路径清单）
  主控端  _ListWorker/_FileDownloader/_FetchDialog + 工具栏「从被控端取文件…」
          Ctrl+Alt+G + 剪贴板文件提示

⛔ 铁律照旧：判据必须外部可观测；会改系统的调用一律不碰；
   子判据 print 必须 flush=True；固定 sleep 换"等条件成立+超时上限"。
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("CW_NO_AUTOSTART_ASK", "1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT", "1")
#   开发虚拟环境的 PySide6 不带 fonts 目录，用到字体的窗口会往 stderr 打两行
#   "QFontDatabase: Cannot find font directory …" —— 单独跑本脚本时也会被
#   "stderr 必须干净"判红。指到系统字体目录，从源头不告警（2026-10-11）。
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def ck(name: str, ok: bool, detail: str = "") -> None:
    PASS.append(name) if ok else FAIL.append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

import agent.agent as A
from agent.agent import _parse_hdrop

# ============================================================
# 1. CF_HDROP 解析（被控端剪贴板"文件"检测的核心）
# ============================================================
import struct


def make_hdrop(names, wide=True):
    names = [n for n in names]
    if wide:
        blob = ("\x00".join(names) + "\x00\x00").encode("utf-16-le")
    else:
        blob = ("\x00".join(names) + "\x00\x00").encode("gbk")
    header = struct.pack("<IIiiI", 20, 0, 0, 0, 1 if wide else 0)
    # DROPFILES 固定 20 字节：pFiles(4) + POINT(8) + fNC(4) + fWide(4)
    # DROPFILES: pFiles=20, pt(2*LONG)=0, fNC=0, fWide
    return header + blob


ck("HDROP wide：单个文件",
   _parse_hdrop(make_hdrop([r"C:\a.txt"])) == [r"C:\a.txt"])
ck("HDROP wide：多个文件（含中文）",
   _parse_hdrop(make_hdrop([r"C:\a.txt", r"D:\报表.xlsx", r"E:\新建 文件夹"]))
   == [r"C:\a.txt", r"D:\报表.xlsx", r"E:\新建 文件夹"])
ck("HDROP ansi（fWide=0 走 ACP 兜底）",
   _parse_hdrop(make_hdrop([r"C:\a.txt"], wide=False)) == [r"C:\a.txt"])
ck("HDROP 垃圾输入不抛异常：空",
   _parse_hdrop(b"") == [])
ck("HDROP 垃圾输入不抛异常：短",
   _parse_hdrop(b"\x01\x02") == [])
ck("HDROP 垃圾输入不抛异常：pFiles 越界",
   _parse_hdrop(struct.pack("<IIiiII", 999, 0, 0, 0, 0, 1) + b"x" * 4) == [])

# ============================================================
# 2. /file/list 判据（真 Handler 逻辑 + 桩掉的 socket 部分）
# ============================================================
_orig_args = A.ARGS
import argparse
A.ARGS = argparse.Namespace(token="")


class _StubHandler:
    """__new__ 造 Handler 的判据套路：把 socket 侧全桩掉，只跑真逻辑。

    ⛔ 必须桩 `_file_query`（真身读 self.path），记录器换 `_json`。
    """
    pass


def make_stub(query, token=""):
    h = A.Handler.__new__(A.Handler)
    h._fq = query
    h._file_query = lambda: h._fq
    A.ARGS = argparse.Namespace(token=token)
    out = {}
    h._json = lambda obj, code=200: out.update(body=obj, code=code)
    return h, out


tmp = tempfile.mkdtemp(prefix="cw_fetch_")
sub = os.path.join(tmp, "子目录")
os.makedirs(sub, exist_ok=True)
f1 = os.path.join(tmp, "hello.txt")
with open(f1, "wb") as f:
    f.write(b"hello CameraWall")
f2 = os.path.join(tmp, "inner.bin")
with open(f2, "wb") as f:
    f.write(b"\x00" * 1234)

# 2a. 空路径 = 列盘符
h, out = make_stub({"path": [""]})
A.Handler._file_list(h)
ck("list：空路径列出盘符（全是目录）",
   out["code"] == 200 and out["body"]["ok"]
   and out["body"]["entries"]
   and all(e["dir"] for e in out["body"]["entries"]))

# 2b. 真目录：目录在前、文件大小对
h, out = make_stub({"path": [tmp]})
A.Handler._file_list(h)
es = out["body"].get("entries", [])
names = [e["name"] for e in es]
sizes = {e["name"]: e["size"] for e in es}
ck("list：目录列在文件前面",
   out["code"] == 200 and names[:1] == ["子目录"], str(names))
ck("list：文件大小如实（16B / 1234B）",
   sizes.get("hello.txt") == 16 and sizes.get("inner.bin") == 1234, str(sizes))

# 2c. 不存在的路径 → 404 + 明确错误（绝不假成功）
h, out = make_stub({"path": [os.path.join(tmp, "不存在xyz")]})
A.Handler._file_list(h)
ck("list：路径不存在 → 404",
   out["code"] == 404 and "error" in out["body"])

# 2d. 指向文件本身 → 返回 file 元数据（手输完整路径的场景）
h, out = make_stub({"path": [f1]})
A.Handler._file_list(h)
ck("list：指向文件 → file 元数据",
   out["code"] == 200 and out["body"].get("file") and out["body"]["size"] == 16)

# 2e. 设了口令：不带 token 403，带对 token 放行；⛔ 不认 OTP 的原因在注释里
h, out = make_stub({"path": [tmp]}, token="pw123")
A.Handler._file_list(h)
ck("list：设口令后无 token → 403", out["code"] == 403)
h, out = make_stub({"path": [tmp], "token": ["pw123"]}, token="pw123")
A.Handler._file_list(h)
ck("list：token 正确 → 放行", out["code"] == 200)
A.ARGS = argparse.Namespace(token="")

# ============================================================
# 3. /file/get 判据（流式回传 + Content-Length）
# ============================================================
class _W:
    def __init__(self):
        self.buf = bytearray()

    def write(self, b):
        self.buf.extend(b)


def make_send_stub(query):
    h = A.Handler.__new__(A.Handler)
    h._fq = query
    h._file_query = lambda: h._fq
    h.wfile = _W()
    h._hdrs = []
    h.send_response = lambda code: h._hdrs.append(("status", code))
    h.send_header = lambda k, v: h._hdrs.append((k, v))
    h.end_headers = lambda: None
    out = {}
    h._json = lambda obj, code=200: out.update(body=obj, code=code)
    return h, out, h.wfile


payload = bytes(range(256)) * 40          # 10240 字节，跨多个 1MB 块不至于、但足够验证
big = os.path.join(tmp, "payload.bin")
with open(big, "wb") as f:
    f.write(payload)

h, out, w = make_send_stub({"path": [big]})
A.Handler._file_send(h)
hdr = dict(h._hdrs)
ck("get：200 + Content-Length 如实",
   hdr.get("status") == 200 and hdr.get("Content-Length") == str(len(payload)),
   str(h._hdrs))
ck("get：字节逐位一致",
   bytes(w.buf) == payload)

h, out, w = make_send_stub({"path": [os.path.join(tmp, "无.xyz")]})
A.Handler._file_send(h)
ck("get：文件不存在 → 404", out["code"] == 404)

h, out, w = make_send_stub({"path": [big], "token": ["WRONG"]})
A.ARGS = argparse.Namespace(token="pw123")
A.Handler._file_send(h)
ck("get：设口令后 token 不对 → 403", out["code"] == 403)
A.ARGS = argparse.Namespace(token="")

# ============================================================
# 4. _FileDownloader 端到端（真 socket：本地 HTTP 假被控端）
# ============================================================
from gui.remote import _FileDownloader, _FetchDialog, _LOCAL_COMMANDS


class _FakeAgent(BaseHTTPRequestHandler):
    mode = "ok"                        # ok | truncated

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/file/get"):
            if "nope" in self.path:      # 模拟被控端"文件不存在"
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "21")
                self.end_headers()
                self.wfile.write('{"error": "文件不存在"}'.encode("utf-8"))
                return
            data = b"DOWNLOAD-CONTENT-" * 100     # 1800 字节
            self.send_response(200)
            # truncated：谎报更大的 Content-Length，模拟连接中断
            self.send_header("Content-Length",
                             str(len(data) + 500) if self.mode == "truncated"
                             else str(len(data)))
            self.end_headers()
            if self.mode == "truncated":
                self.wfile.write(data[:300])
            else:
                self.wfile.write(data)
        else:
            self.send_response(404)
            self.end_headers()


srv = HTTPServer(("127.0.0.1", 0), _FakeAgent)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()


def wait_signal(sig, connect, ms=8000):
    loop = QEventLoop()
    box = []
    sig.connect(lambda *a: (box.append(a), loop.quit()))
    connect()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()
    try:
        sig.disconnect()
    except Exception:
        pass
    return box


out_local = os.path.join(tmp, "down.bin")
dl = _FileDownloader(f"127.0.0.1:{port}", "", r"C:\fake\src.bin", out_local)
got = wait_signal(dl.done, dl.start)
ck("下载端到端：成功 + 内容逐位一致",
   got and got[0][0] is True and open(out_local, "rb").read()
   == b"DOWNLOAD-CONTENT-" * 100, str(got[:1]))

# 4b. 中断：Content-Length 对不上 → 报错 + 删半截文件（绝不留假成功）
_FakeAgent.mode = "truncated"
bad_local = os.path.join(tmp, "bad.bin")
dl2 = _FileDownloader(f"127.0.0.1:{port}", "", r"C:\fake\src.bin", bad_local)
got2 = wait_signal(dl2.done, dl2.start)
ck("下载中断：报错且不留半截文件",
   got2 and got2[0][0] is False and not os.path.exists(bad_local),
   str(got2[:1]) if got2 else "无回调")

# 4c. 404：错误信息原样透传
_FakeAgent.mode = "ok"
miss = os.path.join(tmp, "miss.bin")
dl3 = _FileDownloader(f"127.0.0.1:{port}", "", r"C:\nope", miss)
got3 = wait_signal(dl3.done, dl3.start)
ck("下载 404：失败 + 本机没建文件",
   got3 and got3[0][0] is False and not os.path.exists(miss))

srv.shutdown()

# ============================================================
# 5. GUI 侧接线（不真开窗口：判据看"接没接上"，不是看像素）
# ============================================================
ck("快捷键 Ctrl+Alt+G → fetch 已登记",
   _LOCAL_COMMANDS.get("g") == "fetch")
ck("RemoteWindow.fetch_file / _on_remote_files 已挂",
   hasattr(__import__("gui.remote", fromlist=["x"]).RemoteWindow, "fetch_file")
   and hasattr(__import__("gui.remote", fromlist=["x"]).RemoteWindow,
               "_on_remote_files"))

# 迷你浏览器：offscreen 实例化，看部件与出参字段（列表加载走线程，不阻塞）
dlg = _FetchDialog("10.255.255.1:27610", "")   # 不可达地址：只验部件不验数据
ck("取文件对话框：有路径框/列表/下载钮/出参",
   all(hasattr(dlg, a) for a in ("path_edit", "listw", "btn_dl", "chosen")))
dlg.close()
dlg.deleteLater()

# ============================================================
# 6. 剪贴板快照带 files（老主控端兼容：多字段无害）
# ============================================================
snap_keys = set(A._clip_snapshot().keys())
ck("剪贴板快照含 files 字段", "files" in snap_keys, str(snap_keys))

# 收尾
A.ARGS = _orig_args
print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
sys.exit(0 if not FAIL else 1)
