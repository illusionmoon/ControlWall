# -*- coding: utf-8 -*-
"""对**打包后的 exe** 做真实验收（源码跑通 ≠ 打包后跑通）。

专治"我这儿好好的"类事故：PyInstaller 少收一个 cffi 扩展 / 一个数据目录，
源码模式下完全看不出来，只有打成 exe 才暴露。本项目已经中过一次：
interception 是 cffi 的 .pyd，漏收就静默降级回 SendInput（宏还能用，但
丢掉了内核级注入 —— 功能不断，所以肉眼很难发现）。
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "ControlWallHostQuiet.exe")

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f"  {extra}" if extra else ""))


def free_port(preferred=27610):
    for p in (preferred, 27612, 27620, 27630):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    return 0


def query(url, timeout=6):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return op.open(url, timeout=timeout).read().decode("utf-8", "ignore")


print("=== 1. 产物存在 ===")
check("dist/ControlWallHostQuiet.exe 存在", os.path.isfile(EXE))
if not os.path.isfile(EXE):
    print("没有产物，终止")
    sys.exit(1)
size = os.path.getsize(EXE)
check("体积合理（>50MB 说明 PySide6/dxcam 收进去了）", size > 50 * 1024 * 1024,
      f"{round(size / 1048576, 1)}MB")

print("\n=== 2. 静默 exe 能否真实启动并提供服务 ===")
port = free_port()
env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        creationflags=0x08000000)   # CREATE_NO_WINDOW
ok = False
status = {}
t0 = time.time()
while time.time() - t0 < 45:
    if proc.poll() is not None:
        break
    try:
        status = json.loads(query(f"http://127.0.0.1:{port}/status", 4))
        ok = True
        break
    except Exception:
        time.sleep(1.0)
check(f"打包后的 exe 起服务并响应 /status（{port}）", ok)
if not ok:
    out = b""
    try:
        proc.terminate()
        out = proc.stdout.read() or b""
    except Exception:
        pass
    print("  启动输出：", (out.decode("utf-8", "ignore") or "(空)")[:900])

if ok:
    print("\n=== 3. 主控端依赖的字段齐全（决定能不能连/能不能看）===")
    for k in ("screen", "name", "host", "input_backend", "macro_backend",
              "macro_backend_note", "keys", "buttons"):
        check(f"/status 含 {k}", k in status)

    print("\n=== 4. ★ 打包后宏仍走 Interception（cffi 扩展有没有收进去）===")
    mb = str(status.get("macro_backend", ""))
    note = str(status.get("macro_backend_note", ""))
    print(f"     macro_backend = {mb}")
    print(f"     note          = {note}")
    # 本机此刻驱动未生效（装完待重启），所以期望是"回落但给出准确原因"。
    # 关键是**不能**是"模块不可用 / No module named interception" ——
    # 那说明 cffi 扩展漏收了，属于打包事故。
    check("★ 不是「模块不可用」（cffi 扩展已打包）",
          "模块不可用" not in note and "No module named" not in note, note)
    # ⚠️ 这条断言要同时接受两种**都算正确**的状态，别写死：
    #   A) mb == "interception" —— 驱动已生效，宏真走内核驱动（最好）
    #   B) mb == "sendinput" + note 指向"驱动/重启" —— 驱动没生效时的正确降级
    # 原来只判B（写于驱动未生效时），驱动一生效就误报失败。
    if mb == "interception":
        check("★ 宏后端已切到 Interception（驱动生效）", True, note)
    else:
        check("★ 回落时给出了准确原因（驱动未生效而非打包缺失）",
              mb == "sendinput" and ("驱动" in note or "重启" in note), note)

    print("\n=== 5. 画面流可用（主控端真正要看的东西）===")
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    got = 0
    try:
        r = op.open(f"http://127.0.0.1:{port}/stream?fps=10&scale=0.2", timeout=12)
        buf = b""
        t_end = time.time() + 6
        while time.time() < t_end:
            c = r.read(65536)
            if not c:
                break
            buf += c
            while True:
                i = buf.find(b"\xff\xd8\xff")
                if i < 0:
                    break
                j = buf.find(b"\xff\xd9", i)
                if j < 0:
                    break
                got += 1
                buf = buf[j + 2:]
            if got >= 3:
                break
    except Exception as e:
        print("  拉流异常:", e)
    check("MJPEG 流能出帧（主控端可看画面）", got >= 1, f"6 秒内收到 {got} 帧")

    print("\n=== 6. 注入通道可用（主控端可发键鼠）===")
    try:
        s = op.open(f"http://127.0.0.1:{port}/status", timeout=5).read().decode(
            "utf-8", "ignore")
        s2 = json.loads(s)
        before = s2.get("cursorN")
        # ⛔ 目标坐标必须**避开 before 当前所在位置**。原来固定发 (0.35,0.45)，
        #    而上一轮测试刚把光标送到那里 —— 于是"没动"被判成注入链路不通，
        #    实测却是坐标选重了造成的假阴性（目标点==起点，当然不动）。
        #    做法：按 before 反着选一个目标，保证一定需要移动。
        tx, ty = (0.80, 0.75) if not before or before[0] < 0.5 else (0.20, 0.25)
        body = json.dumps({"op": "move", "x": tx, "y": ty}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/input", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        op.open(req, timeout=6).read()
        time.sleep(0.6)
        after = json.loads(op.open(f"http://127.0.0.1:{port}/status",
                                   timeout=5).read().decode("utf-8", "ignore")).get("cursorN")
        # 判据：既要看"动了"，也要看"动到了附近"（绝对定位应精确命中）
        moved = bool(before and after and
                     (abs(before[0] - after[0]) > 0.02 or abs(before[1] - after[1]) > 0.02))
        near = bool(after and abs(after[0] - tx) < 0.03 and abs(after[1] - ty) < 0.03)
        check("发 move 后光标真的动了（注入链路通）", moved,
              f"{before} -> {after}（目标 {tx},{ty}）")
        check("★ 落点精确命中目标（绝对定位而非相对漂移）", near,
              f"实际={after} 目标=({tx}, {ty})")
    except Exception as e:
        check("发 move 后光标真的动了（注入链路通）", False, str(e))

print("\n=== 7. 打包后的 driver/ 目录可用（一键安装不落空）===")
base = os.path.dirname(EXE)
# PyInstaller 单文件会把 datas 解到 _MEIPASS，运行时 driver_setup 用
# sys.executable 旁的路径找 —— 两种位置都查一遍。
found = []
for cand in (os.path.join(base, "driver", "install-interception.exe"),
             os.path.join(getattr(sys, "_MEIPASS", "") or "", "driver",
                          "install-interception.exe")):
    if cand and os.path.isfile(cand):
        found.append(cand)
check("driver/install-interception.exe 随包可见", bool(found),
      "; ".join(found) if found else "两处都没找到（安装引导会落空）")

print("\n=== 清理 ===")
try:
    proc.terminate()
    proc.wait(timeout=10)
except Exception:
    try:
        proc.kill()
    except Exception:
        pass

print(f"\n===== {len(PASS)}/{len(PASS) + len(FAIL)} =====")
if FAIL:
    print("失败：")
    for f in FAIL:
        print("  -", f)
sys.exit(1 if FAIL else 0)