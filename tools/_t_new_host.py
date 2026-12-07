# -*- coding: utf-8 -*-
"""打包后验证新 Host/Quiet：真跑 + /status 回读 build + 首帧必达。

⛔ 铁律 4「诊断字段必须真 exe 回读」：不 import 源码、不猜版本，只看打包
   出来的二进制自己报什么、自己能不能出首帧。
⛔ 两个已踩的坑，别再犯：
   1. stdout 绝不能接 PIPE —— PyInstaller onefile 的孙进程会持住句柄，
      read() 永久阻塞。这里写临时文件。
   2. /stream 绝不能 r.read() —— MJPEG 是**无限流**，会一直读到你超时；
      只 read(n) 固定字节数，再去里面找 JPEG SOI。
   3. terminate() 只杀 bootloader，真进程是它的子进程 → 必须 taskkill /T。

用法：
  .venv/Scripts/python.exe tools/_t_new_host.py            # 验 Host
  .venv/Scripts/python.exe tools/_t_new_host.py quiet      # 验 Quiet
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _want_build() -> str:
    """期望的 BUILD_ID 从 version.py 读，不在这里写死。

    ⛔ 2026-12-07 踩过：这里原来写死 "20261206-1146"，于是**每打一次包这条
       判据就失败一次** —— 判据没坏，是真相有两份。version.py 是打包脚本
       生成的唯一真相，判据必须读它，否则每次交付都要顺手改判据。
    """
    import re as _re
    src = (ROOT / "version.py").read_text(encoding="utf-8")
    m = _re.search(r'^BUILD_ID\s*=\s*"([^"]+)"', src, _re.M)
    return m.group(1) if m else ""


WANT_BUILD = _want_build()
JPEG_SOI = b"\xff\xd8"


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def probe(host: str, port: int, path: str, timeout: float = 3.0, n: int = 0):
    """n>0 时只读 n 字节（无限流必须这样）；n=0 读完整响应（/status）。"""
    c = http.client.HTTPConnection(host, port, timeout=timeout)
    c.request("GET", path)
    r = c.getresponse()
    body = r.read(n) if n else r.read()
    c.close()
    return r.status, body


def run_one(exe: Path, port: int) -> bool:
    env = dict(os.environ)
    env["CW_ALLOW_MULTI_AGENT"] = "1"       # 本机已有多实例（单实例会挡）
    env["NO_PROXY"] = "*"
    log = tempfile.NamedTemporaryFile("w+", suffix=".log", delete=False,
                                      encoding="utf-8")
    p = subprocess.Popen([str(exe), "--port", str(port), "--fps", "10"],
                         env=env, stdout=log, stderr=subprocess.STDOUT)
    ok = True
    try:
        st, tgt = None, None
        for _ in range(60):                  # 最多 30s（onefile 解压 + dxgi 初始化）
            if p.poll() is not None:
                print(f"FAIL {exe.name} 提前退出 rc={p.returncode}")
                return False
            time.sleep(0.5)
            for h in ("127.0.0.1", "192.168.1.109"):
                try:
                    code, body = probe(h, port, "/status", 1.2)
                    if code == 200:
                        st, tgt = json.loads(body.decode("utf-8", "replace")), h
                        break
                except Exception:
                    continue
            if st:
                break
        if not st:
            print(f"FAIL {exe.name} 30s 内 /status 无响应")
            return False
        print(f"PASS {exe.name} 真 exe 回读 build={st.get('build')} "
              f"{tgt}:{port}")
        if str(st.get("build")) != WANT_BUILD:
            print(f"FAIL build 期望 {WANT_BUILD}，实得 {st.get('build')}")
            ok = False
        if "controls" not in st:
            print("FAIL /status 缺 controls（控制者账本没进包）")
            ok = False
        else:
            print(f"PASS 控制者账本 controls={st.get('controls')}")

        # ⛔ 阈值按**真实语义**定：客户端的握手超时是 view.CONNECT_TIMEOUT_SEC=8s，
        #    只要首帧在 5s 内到就不会被判定超时而重连（重连=闪屏）。
        #    最初写 3s，结果冷启动第一次请求 3029ms 假红 —— 那不是缺陷，
        #    是 dxgi 首帧采集+编码的冷启动成本，用 8s 的语义衡量才是对的。
        for sc in ("0.25", "0.35", "0.61"):
            t0 = time.time()
            try:
                code, buf = probe(tgt, port, f"/stream?fps=15&scale={sc}",
                                  timeout=8.0, n=131072)
                dt = (time.time() - t0) * 1000
                i = buf.find(JPEG_SOI)
                if code == 200 and i >= 0 and dt < 5000:
                    print(f"PASS scale={sc} 首帧 {dt:.0f}ms JPEG@{i}")
                else:
                    print(f"FAIL scale={sc} {dt:.0f}ms jpeg@{i}")
                    ok = False
            except Exception as e:
                print(f"FAIL scale={sc} 首帧异常 {type(e).__name__}: {e}")
                ok = False
    finally:
        kill_tree(p.pid)                     # ⛔ /T：连 onefile 的子进程一起收
        try:
            p.wait(timeout=8)
        except Exception:
            p.kill()
        log.flush()
        try:
            lines = Path(log.name).read_text(encoding="utf-8",
                                             errors="replace").splitlines()
        except Exception:
            lines = []
        print("--- 进程启动横幅 ---")
        # 只取开头几行：收尾时 taskkill 必然让 server 抛 ConnectionResetError，
        # 那是我们自己掐断的，不是缺陷，打出来只会误导。
        for ln in [x for x in lines if x.strip()][:6]:
            print("   ", ln)
    return ok


def main() -> int:
    which = (sys.argv[1] if len(sys.argv) > 1 else "host").lower()
    exe = ROOT / "dist" / ("ControlWallHostQuiet.exe" if which == "quiet"
                           else "ControlWallHost.exe")
    port = 27698 if which == "quiet" else 27699
    if not exe.exists():
        print(f"FAIL 找不到 {exe}")
        return 2
    ok = run_one(exe, port)
    print("✅ 通过" if ok else "❌ 有失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
