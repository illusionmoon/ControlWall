# -*- coding: utf-8 -*-
"""文件传输探针：真的起一个 agent，看 _FileUploader 到底能不能把文件送过去。

判据必须是**外部可观测状态**：被控端桌面上真的出现了这个文件、
字节数与内容哈希一致。而不是"函数返回了 True"。
"""
import io
import json
import os
import sys
import threading
import time
import hashlib
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import agent.agent as A
from PySide6.QtWidgets import QApplication
import gui.remote as R

OK = [0, 0]


def check(name, cond, extra=""):
    OK[1] += 1
    if cond:
        OK[0] += 1
        print(f"  [OK] {name}")
    else:
        print(f"  [!!] {name}   {extra}")


def section(t):
    print(f"\n=== {t} ===", flush=True)


def http_req_probe(method, hostport, path, body=b"", timeout=20):
    """裸 HTTP 请求（不经 _FileUploader），用来构造异常服务端场景。"""
    import http.client
    h, _, p = hostport.partition(":")
    c = http.client.HTTPConnection(h, int(p), timeout=timeout)
    try:
        c.request(method, path, body=body,
                  headers={"Content-Type": "application/octet-stream",
                           "Content-Length": str(len(body))})
        r = c.getresponse()
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw)
        except Exception:
            return r.status, raw
    finally:
        try:
            c.close()
        except Exception:
            pass


app = QApplication.instance() or QApplication(sys.argv)

# 让 agent 收到上传后写到临时"桌面"
_tmp_desk = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "_desk_probe")
os.makedirs(_tmp_desk, exist_ok=True)
A._desktop_dir = lambda: _tmp_desk


class _Probe(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


received = []
_orig_do_POST = A.Handler.do_POST


def _spy(self):
    if self.path.split("?")[0] == "/file":
        received.append(self.path)
    return _orig_do_POST(self)


A.Handler.do_POST = _spy

srv = _Probe(("127.0.0.1", 0), A.Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.3)
base = f"127.0.0.1:{port}"
print(f"agent 探针在 {base}", flush=True)

# 造两个文件：小文件 + 大文件（1.5MB，够慢到能看见进度）
src_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "_fileprobe")
os.makedirs(src_dir, exist_ok=True)
small = os.path.join(src_dir, "small.txt")
with open(small, "wb") as f:
    f.write(b"hello camera wall\n" * 10)
big = os.path.join(src_dir, "big.bin")
import random
random.seed(7)
with open(big, "wb") as f:
    f.write(random.getrandbits(8) and
            bytes(bytearray(random.getrandbits(8) for _ in range(1 << 20)))
            + bytes(bytearray(random.getrandbits(8) for _ in range(1 << 20)))
            + bytes(bytearray(random.getrandbits(8) for _ in range(512 * 1024))))
for p in os.listdir(_tmp_desk):
    os.remove(os.path.join(_tmp_desk, p))


def run_up(path, tag):
    """真跑 _FileUploader（真线程、真 HTTP），记录 progress 信号。"""
    prog = []
    res = {}

    up = R._FileUploader(base, "", path)
    up.progress.connect(lambda d, t: prog.append((d, t)))

    def on_done(ok, msg):
        res["ok"] = ok
        res["msg"] = msg

    up.done.connect(on_done)
    up.start()
    t0 = time.time()
    while up.isRunning() and time.time() - t0 < 60:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    up.wait(3000)
    return prog, res


section("1. 小文件上传")
prog, res = run_up(small, "small")
print(f"  结果 ok={res.get('ok')} msg={res.get('msg')!r} "
      f"progress 次数={len(prog)}", flush=True)
check("小文件上传返回成功", res.get("ok") is True, str(res.get("msg")))
check("小文件有进度回调（进度条能动）", len(prog) > 0, f"{len(prog)} 次")
des = os.path.join(_tmp_desk, "small.txt")
check("被控端桌面真的出现该文件", os.path.isfile(des), des)
if os.path.isfile(des):
    a = open(small, "rb").read()
    b = open(des, "rb").read()
    check("落盘内容与源文件一致（哈希比对）",
          hashlib.sha1(a).hexdigest() == hashlib.sha1(b).hexdigest(),
          f"{len(b)}B vs {len(a)}B")

section("2. 大文件上传（1.5MB，进度应单调递增到 100%）")
prog, res = run_up(big, "big")
print(f"  结果 ok={res.get('ok')} progress 次数={len(prog)}", flush=True)
check("大文件上传成功", res.get("ok") is True, str(res.get("msg")))
if prog:
    totals = {t for _, t in prog}
    check("progress 的 total 正确 = 文件大小",
          totals == {os.path.getsize(big)}, str(totals))
    ds = [d for d, _ in prog]
    check("progress 单调不减（进度条不会倒退）",
          all(ds[i] <= ds[i + 1] for i in range(len(ds) - 1)), "有回退")
    check("progress 最终达到 total",
          ds and ds[-1] == os.path.getsize(big),
          f"{ds[-1] if ds else '无'} vs {os.path.getsize(big)}")
    # ⛔ 次数阈值不能定死。本机↔本机 1.5MB 一瞬传完，只有 10 个 256KB 块，
    #   这不代表慢网上也只有 10 次 —— 真实卡顿要看**下面 2b** 的限速场景。
    print(f"  （progress 次数={len(prog)}，本机回环属正常）", flush=True)
des2 = os.path.join(_tmp_desk, "big.bin")
check("大文件落盘大小正确",
      os.path.isfile(des2) and
      os.path.getsize(des2) == os.path.getsize(big),
      f"{os.path.getsize(des2) if os.path.isfile(des2) else '无'}B")

section("2b. 限速传输：进度条必须持续推进（这才是用户看到的画面）")
#⛔ 本机回环太快，测不出"进度条不动"。这里在 socket 上加代理，
#   把发送速率压到 ~2MB/s，模拟真实慢网，看进度是否**平滑递增**。
import socket as _sock_mod
_real_send = _sock_mod.socket.sendall
_state = {"rate": 0}


def _slow_sendall(self, data, *a, **kw):
    if _state["rate"]:
        n = len(data)
        step = 32768
        for i in range(0, n, step):
            _real_send(self, data[i:i + step])
            time.sleep(step / float(_state["rate"]))
    else:
        _real_send(self, data, *a, **kw)


_sock_mod.socket.sendall = _slow_sendall
try:
    for p in os.listdir(_tmp_desk):
        os.remove(os.path.join(_tmp_desk, p))
    _state["rate"] = 2 * 1024 * 1024
    prog_s, res_s = run_up(big, "slow")
finally:
    _sock_mod.socket.sendall = _real_send
    _state["rate"] = 0
print(f"  限速 2MB/s，结果 ok={res_s.get('ok')} progress 次数={len(prog_s)}",
      flush=True)
check("限速下上传仍成功", res_s.get("ok") is True, str(res_s.get("msg")))
check("限速下进度条有多次推进（用户看得见在动）", len(prog_s) >= 5,
      f"只有 {len(prog_s)} 次")
if len(prog_s) >= 3:
    ds2 = [d for d, _ in prog_s]
    steps = [ds2[i + 1] - ds2[i] for i in range(len(ds2) - 1)]
    check("限速下进度仍单调不减", all(s >= 0 for s in steps), f"steps={steps}")
    check("限速下进度分布覆盖整个文件（不是挤在开头跳完）",
          len(set(ds2)) >= 3 and ds2[-1] == os.path.getsize(big),
          f"唯一值 {len(set(ds2))} 个")

section("3. 取消（必须先限速，否则传输瞬间完成，stop() 赶不上）")
# ⛔ 上一版这条是**假失败**：本机回环 1.5MB 只需 0.05 秒，
#    `up.stop()` 到来时文件早已发完 → 返回成功是**正确行为**。
#    要真测取消，就必须先把传输拖慢到"取消指令来得及生效"。
for p in os.listdir(_tmp_desk):
    os.remove(os.path.join(_tmp_desk, p))
_sock_mod.socket.sendall = _slow_sendall
_state["rate"] = 512 * 1024          # 512KB/s，2.5MB 要 ~5 秒
try:
    up = R._FileUploader(base, "", big)
    cancelled = []
    prog_c = []
    up.progress.connect(lambda d, t: prog_c.append(d))
    up.done.connect(lambda ok, m: cancelled.append((ok, m)))
    up.start()
    # ⛔ 必须**边转事件循环边计时**。跨线程 Signal 是 queued 连接，
    #    `time.sleep()` 期间没人处理 Qt 队列，progress 一个都收不到 ——
    #    实测 sleep(1.0) 后 prog_c 为空，会误判成"进度条不动"。
    t_wait = time.time()
    while time.time() - t_wait < 1.0 and up.isRunning():
        app.processEvents()
        time.sleep(0.01)
    mid = prog_c[-1] if prog_c else 0
    up.stop()
    t0 = time.time()
    while up.isRunning() and time.time() - t0 < 10:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
finally:
    _sock_mod.socket.sendall = _real_send
    _state["rate"] = 0
print(f"  取消前已发约 {mid} 字节 / {os.path.getsize(big)}", flush=True)
check("取消时确实只发了一部分（前提成立）",
      mid and mid < os.path.getsize(big), f"{mid}")
check("stop() 不会让线程崩掉（收到 done 信号）",
      len(cancelled) == 1, str(cancelled))
check("取消后明确报的是「已取消」而不是「成功」",
      cancelled and cancelled[0][0] is False and "取消" in cancelled[0][1],
      str(cancelled))
# ⛔ 闭环判据：取消不能在桌面留下半截文件当"已发送"。
#    ⛔ 但**必须给清理留时间**：被控端要等 read() 返回空才知道断了，
#    实测约 0.6 秒才删掉。取消瞬间就断言"目录必须空"= 测清理速度，
#    不是测功能 —— 那是我第一版的错判。
import glob
t_cl = time.time()
left = []
while time.time() - t_cl < 3.0:
    app.processEvents()
    left = glob.glob(os.path.join(_tmp_desk, "*"))
    if not left:
        break
    time.sleep(0.05)
check("取消后桌面最终没有留下半截文件（等 3 秒内）", not left,
      f"{time.time() - t_cl:.1f}s 后仍在："
      f"{[(os.path.basename(f), os.path.getsize(f)) for f in left]}")

section("4. 被控端自校验：收到的字节数必须等于声明的 Content-Length")


section("4. 被控端自校验：实收字节必须等于 Content-Length")
# ⛔ 上一版我写了个"假被控端"（自己 recv/send/shutdown，绕开 Handler），
#    结果连 `_file_upload` 都进不去，测了个空气。必须走**真 Handler**，
#    客户端才是"发一半就断"的那一方。
import http.client
for p in os.listdir(_tmp_desk):
    os.remove(os.path.join(_tmp_desk, p))
conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
conn.putrequest("POST", "/file?name=short.bin")
conn.putheader("Content-Type", "application/octet-stream")
conn.putheader("Content-Length", "1000000")   # 声明 1MB
conn.endheaders()
try:
    conn.sock.sendall(b"x" * 262144)           # 只发 256KB
except Exception as e:
    print(f"  发送时断开（预期）：{e}", flush=True)
conn.close()                                     # 立刻断，模拟崩溃/取消

# 收结果：Handler 会因客户端已走而写回失败；读不到就等它删文件
t4 = time.time()
verdict = None
while time.time() - t4 < 5.0:
    app.processEvents()
    left4 = os.listdir(_tmp_desk)
    if not left4:
        break
    time.sleep(0.05)
left4 = glob.glob(os.path.join(_tmp_desk, "*"))
print(f"  声明 1MB 实发 256KB，{time.time() - t4:.1f}s 后桌面剩："
      f"{[(os.path.basename(f), os.path.getsize(f)) for f in left4]}", flush=True)
check("半截上传不会在桌面留下 256KB 的残file（判据：要么补齐要么删掉）",
      not left4 or all(os.path.getsize(f) == 1000000 for f in left4),
      f"残留 {[(os.path.basename(f), os.path.getsize(f)) for f in left4]}")

# 直接单测 agent 的判据本身：done != total 时必须走删除分支
section("5. agent 侧判据单测：实收 != 声明 时必须删文件并报错")
import shutil as _sh
_probe_dir = os.path.join(_tmp_desk, "_probe")
os.makedirs(_probe_dir, exist_ok=True)


class _FakeRFile:
    def __init__(self, data):
        self._d = data
        self._i = 0

    def read(self, n):
        b = self._d[self._i:self._i + n]
        self._i += len(b)
        return b


class _FakeH(A.Handler):
    """直接调 _file_upload，只喂一半数据。"""

    def __init__(self):                       # 绕过 BaseHTTPRequestHandler 初始化
        self.path = "/file?name=trunc.bin"
        self.headers = {"Content-Length": "999999"}
        self.rfile = _FakeRFile(b"z" * 1234)
        self._sent = []

    def _json(self, obj, code=200):
        self._sent.append((code, obj))


_fh = _FakeH()
_fh._file_upload(999999)
code, obj = _fh._sent[-1]
print(f"  返回 code={code} obj={str(obj)[:100]}", flush=True)
check("实收 1234 / 声明 999999 → 不是 200 成功", code != 200 or
      not obj.get("ok"), f"{code} {obj}")
check("返回里带上了实际收到的字节数（便于排查）",
      obj.get("size") == 1234, str(obj))
left5 = glob.glob(os.path.join(_tmp_desk, "trunc.bin"))
check("被控端没把残file留在桌面", not left5, str(left5))

srv.shutdown()
srv.server_close()
import shutil
shutil.rmtree(_tmp_desk, ignore_errors=True)
shutil.rmtree(src_dir, ignore_errors=True)

print(f"\n{'=' * 60}\n结果：{OK[0]}/{OK[1]}")
sys.exit(0 if OK[0] == OK[1] else 1)
