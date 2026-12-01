# -*- coding: utf-8 -*-
"""进度条 UI 验证：真建 RemoteWindow，走真 drop_files，看进度条是否出现并推进。

判据：进度条的 label 文本（用户眼睛真正看到的东西）里，
字节数在**多次变化**，而不是从头到尾一个数字。
"""
import os
import sys
import time
import random
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QProgressDialog
import agent.agent as A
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


app = QApplication.instance() or QApplication(sys.argv)

_tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_ui_desk")
os.makedirs(_tmp, exist_ok=True)
A._desktop_dir = lambda: _tmp
for f in os.listdir(_tmp):
    os.remove(os.path.join(_tmp, f))

src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_ui_src")
os.makedirs(src, exist_ok=True)
target = os.path.join(src, "report.bin")
random.seed(3)
with open(target, "wb") as f:
    f.write(bytes(bytearray(random.getrandbits(8) for _ in range(2 << 20))))

from http.server import ThreadingHTTPServer


class P(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


srv = P(("127.0.0.1", 0), A.Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.3)

# ⛔ RemoteWindow 构造会去拉 /stream 与 /status，那里要读 ARGS。
#    探针里 ARGS 是 None（agent 还没 main()），必须补一个最小 Namespace，
#    否则报 'NoneType' has no attribute 'fps' —— 那是探针环境问题。
import argparse
if A.ARGS is None:
    A.ARGS = argparse.Namespace(fps=5, active_fps=5, scale=1.0, quality=60,
                                token="", backend="auto", port=port)
A.ARGS.token = ""

section("1. 限速下观察 QProgressDialog 的 label 文本变化")
#⛔ 不限速的话 2MB 本机瞬间传完，label 只会有一行 —— 测不到"进度在动"。
import socket as _sock
_real = _sock.socket.sendall
_rate = [0]


def _slow(self, data, *a, **kw):
    if _rate[0]:
        for i in range(0, len(data), 32768):
            _real(self, data[i:i + 32768])
            time.sleep(32768 / float(_rate[0]))
    else:
        _real(self, data, *a, **kw)


_sock.socket.sendall = _slow

win = R.RemoteWindow({"url": f"127.0.0.1:{port}", "token": "", "name": "t"})
labels = []
_dialogs = []
_real_init = QProgressDialog.__init__


def _spy_init(self, *a, **kw):
    _real_init(self, *a, **kw)
    _dialogs.append(self)
    print(f"  [spy] QProgressDialog 被建，label={self.labelText()!r} "
          f"max={self.maximum()}", flush=True)


QProgressDialog.__init__ = _spy_init
try:
    _rate[0] = 1 * 1024 * 1024        # 2MB @1MB/s ≈ 2 秒，够采样
    # ⛔ 必须监听**真实的 progress 信号**。若信号数就是 0，
    #    说明瓶颈不在采样而在链路，不能靠多转几次事件循环蒙过去。
    _sig = []
    _prog_calls = []
    _orig_run = R._FileUploader.run

    def _spy_run(self):
        self.progress.connect(lambda d, t: _sig.append((d, t)))
        return _orig_run(self)

    R._FileUploader.run = _spy_run
    # ⛔ 直接钩 on_prog 所在的 label 更新路径：包住
    #    QProgressDialog.setLabelText，看它到底被调了几次、传入什么。
    _label_calls = []
    _real_setlabel = QProgressDialog.setLabelText

    def _spy_setlabel(self, txt):
        _label_calls.append(txt)
        return _real_setlabel(self, txt)

    QProgressDialog.setLabelText = _spy_setlabel
    win.drop_files([target])
    t0 = time.time()
    seen = []
    _cursor = [0]        # ⛔ 增量游标。上一版每轮都从头扫全量 _label_calls，
                         #    同一批 label 被重复收 N 次 → 拼出的序列
                         #    变成 [12,12,25,12,25,...] 假"倒退"。
                         #    判据错在采样，不在产品。
    while time.time() - t0 < 8:
        app.processEvents()
        while _cursor[0] < len(_label_calls):
            t = _label_calls[_cursor[0]]
            _cursor[0] += 1
            if t and (not seen or seen[-1] != t):
                seen.append(t)
        time.sleep(0.03)
    app.processEvents()
    seen = seen[:40]      # 打印别刷屏
finally:
    R._FileUploader.run = _orig_run
    QProgressDialog.setLabelText = _real_setlabel
    QProgressDialog.__init__ = _real_init
    _sock.socket.sendall = _real
    _rate[0] = 0

print(f"  真实 progress 信号 {len(_sig)} 条："
      f"{[f'{d}/{t}' for d, t in _sig[:8]]}", flush=True)
print(f"  setLabelText 被调 {len(_label_calls)} 次，"
      f"去重后 {len(set(_label_calls))} 种文案：", flush=True)
for t in list(dict.fromkeys(_label_calls))[:8]:
    print(f"    {t}", flush=True)

check("进度条对话框确实被创建", len(_dialogs) > 0, f"{len(_dialogs)} 个")
check("进度条 label 至少出现 3 次不同内容（用户在看得到变化）",
      len(set(_label_calls)) >= 3, f"只有 {len(set(_label_calls))} 种")
check("label 里含已发/总量字节（不只是百分比）",
      any("/" in t for t in _label_calls), str(_label_calls[:2]))
check("label 里含速度信息",
      any("/秒" in t or "测速中" in t for t in _label_calls),
      str(_label_calls[:2]))
check("label 里含文件名", any("report.bin" in t for t in _label_calls),
      str(_label_calls[:2]))
# ⛔ 这条是本轮真抓到的 bug：百分比也套了 _fmt_size()，
#    零值分支返回 "12 B" → 文案变成 `12 B%`。
#    不抛异常、不闪退，只是**显示错了** —— 只有断言渲染文本才抓得到。
import re as _re
_bad_pct = [t for t in _label_calls if _re.search(r"\d\s*(B|KB|MB|GB)\s*%", t)]
check("百分比不带体积单位（不能出现 '12 B%' 这种）",
      not _bad_pct, str(_bad_pct[:2]))
_pcts = []
for s in _label_calls:
    m = _re.search(r"，(\d+)%", s)
    if m:
        _pcts.append(int(m.group(1)))
check("百分比是纯数字且在 0~100", _pcts and all(0 <= p <= 100 for p in _pcts),
      str(_pcts))
if len(_pcts) >= 3:
    check("百分比单调不减", all(_pcts[i] <= _pcts[i + 1]
                              for i in range(len(_pcts) - 1)), str(_pcts))
if len(_label_calls) >= 2:
    # ⛔ 必须解析成**字节数**再比大小 —— 直接比字符串会被
    #    "1.0 MB" → "1.1 MB" 这种四舍五入骗过去，
    #    也比不出"是否倒退"。上一版写成 `_fmt_size(0) or True`，
    #    恒为真，等于没断言。
    import re

    def _to_bytes(txt: str) -> int:
        # ⛔ 单位分支顺序必须长前缀在前（KB|MB|GB|B），
        #    否则 "1.0 MB" 会先撞上 B 解析成 1 字节，结果全错。
        m = re.search(r"（([\d.]+)\s*(KB|MB|GB|B)(?![KMGB])\s*/", txt)
        if not m:
            return -1
        mul = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}
        return int(float(m.group(1)) * mul[m.group(2)])

    vals = [v for v in (_to_bytes(s) for s in _label_calls) if v >= 0]
    check("能从 label 解析出已发字节数", len(vals) >= 3, f"解析到 {len(vals)}")
    if len(vals) >= 3:
        check("已发字节在 label 里单调不减（进度条不会倒退）",
              all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1)),
              str(vals[:8]))
        check("label 里的字节数确实在增长（不是同一个数字）",
              vals[-1] > vals[0], f"{vals[0]} -> {vals[-1]}")
        check("字节数从未超过总大小（不能显示 3.0 MB / 2.0 MB）",
              vals[-1] <= os.path.getsize(target),
              f"{vals[-1]} vs {os.path.getsize(target)}")
check("最终落盘大小正确",
      os.path.isfile(os.path.join(_tmp, "report.bin")) and
      os.path.getsize(os.path.join(_tmp, "report.bin")) == os.path.getsize(target),
      "落盘缺失或大小不符")

section("2. 多文件排队：第 2 个文件也要有独立进度条")
for f in os.listdir(_tmp):
    os.remove(os.path.join(_tmp, f))
_dialogs.clear()
small2 = os.path.join(src, "b2.txt")
with open(small2, "wb") as f:
    f.write(b"second file\n" * 50)
win.drop_files([target, small2])
t0 = time.time()
while time.time() - t0 < 15:
    app.processEvents()
    if win._uploader is None or not win._uploader.isRunning():
        if time.time() - t0 > 2:
            break
    time.sleep(0.02)
app.processEvents()
time.sleep(0.5)
app.processEvents()
des = sorted(os.listdir(_tmp))
print(f"  桌面得到：{des}", flush=True)
check("两个文件都送达", len(des) == 2, str(des))

win.close()
srv.shutdown()
srv.server_close()
import shutil
shutil.rmtree(_tmp, ignore_errors=True)
shutil.rmtree(src, ignore_errors=True)

print(f"\n{'=' * 60}\n结果：{OK[0]}/{OK[1]}")
sys.exit(0 if OK[0] == OK[1] else 1)
