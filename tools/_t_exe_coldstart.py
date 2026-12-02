# -*- coding: utf-8 -*-
"""真 exe 冷启动判据（2026-10-29 固化）。

背景：改了哪个入口就冷启动哪个真 exe（tools/_t_entry_smoke.py 只验源码层）。
本脚本启动真打包 exe，金判据 = agent HTTP /status 的 TCP 27610 真实可连。

⚠️ 必须用 Python 启动：本机工具 shell 的父环境里同时存在 HTTP_PROXY 与
   http_proxy（大小写成对），PowerShell 的 Start-Process 构造环境块时直接
   抛「已添加项」异常 —— exe 根本没启动，症状伪装成"冷启动失败"。
   os.environ.pop 合并大小写后 subprocess.Popen 才是干净路径。

用法：python tools/_t_exe_coldstart.py dist/ControlWallHost.exe [dist/ControlWallHostQuiet.exe]
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

for k in list(os.environ):
    if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        os.environ.pop(k, None)
os.environ["CW_NO_AUTOSTART_ASK"] = "1"     # 别让模态框卡住无人值守判据
os.environ["CW_SINGLEINSTANCE_SILENT"] = "1"
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

PORT = 27610
PASS, FAIL = [], []


def check(name, ok, extra=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {extra}", flush=True)


def kill_all():
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            if (p.info.get("name") or "").lower().startswith("controlwall"):
                try:
                    p.kill()
                except Exception:
                    pass
    except ImportError:
        subprocess.run(["cmd", "/c", "taskkill /F /IM ControlWallHost.exe",
                        "/IM ControlWallHostQuiet.exe"], capture_output=True)


def cold_start(exe: str) -> bool:
    exe = os.path.abspath(exe)
    if not os.path.isfile(exe):
        check(f"{os.path.basename(exe)} 文件存在", False, exe)
        return False
    kill_all()
    # ⛔ 单实例互斥量（Global\\ControlWallAgentSingle）在强杀进程后由内核
    #    异步清理句柄，不是瞬时的。等待不足 → 新进程 CreateMutexW 误判
    #    ERROR_ALREADY_EXISTS → 顶层守卫 sys.exit(0) 提前退出（2026-12-02）。
    #    多等几秒确保互斥量归还，否则判据把"真 bug 修复"误报成"冷启动失败"。
    time.sleep(3.0)
    p = subprocess.Popen([exe], cwd=os.path.dirname(exe))
    ok = False
    waited = 0
    for i in range(30):
        time.sleep(1)
        waited = i + 1
        if p.poll() is not None:
            break
        try:
            s = socket.create_connection(("127.0.0.1", PORT), timeout=1)
            s.close()
            ok = True
            break
        except OSError:
            pass
    name = os.path.basename(exe)
    if not ok and p.poll() is not None:
        check(f"{name} 冷启动（存活+端口应答）", False,
              f"提前退出 code={p.returncode} at {waited}s")
    else:
        check(f"{name} 冷启动（存活+端口应答）", ok,
              f"waited={waited}s exited={p.poll() is not None}")
    # ⛔ 虚拟手柄默认必须关（2026-10-29 用户要求）：开着的话每次开软件
    #    系统里就凭空多出一个"已接入的 Xbox360 手柄"。
    if ok:
        pad_off = False
        pad_desc = ""
        cmb = -1
        cwarn = None
        try:
            time.sleep(1.5)
            st = json.loads(urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}/status", timeout=5).read().decode())
            pad = st.get("pad", {})
            pad_off = pad.get("available") is not True
            pad_desc = f"available={pad.get('available')} reason={pad.get('reason', '')}"
            cmb = st.get("commit_mb", -1)
            cwarn = st.get("commit_warn")
        except Exception as e:
            pad_desc = f"probe_err={e}"
        check(f"{name} 虚拟手柄默认不接入（/status pad）", pad_off, pad_desc)
        # ⛔ 2026-11-12「假开关」实证：commit_mb 依赖函数内 import psutil，
        #   spec 里漏了 hiddenimports 的话 frozen 下恒为 -1，字段看着有、
        #   实际永远测不到泄漏。必须真 exe 回一个正数才算数。
        check(f"{name} 提交内存可观测（/status commit_mb > 0，Windows API 生效）",
              isinstance(cmb, (int, float)) and cmb > 0,
              f"commit_mb={cmb} commit_warn={cwarn}")
    kill_all()
    time.sleep(1.2)
    left = 0
    try:
        import psutil
        for q in psutil.process_iter(["name"]):
            if (q.info.get("name") or "").lower().startswith("controlwall"):
                left += 1
    except ImportError:
        pass
    check(f"{name} 退出后无残留进程", left == 0, f"left={left}")
    return ok


if __name__ == "__main__":
    exes = sys.argv[1:] or [os.path.join("dist", "ControlWallHost.exe")]
    print("== 真 exe 冷启动判据 ==", flush=True)
    for e in exes:
        cold_start(e)
    print(f"== 结果: {len(PASS)} pass / {len(FAIL)} fail ==", flush=True)
    sys.exit(1 if FAIL else 0)
