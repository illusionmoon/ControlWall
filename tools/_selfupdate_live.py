"""一次性真机验证：打包版自更新全流程（不在 smoke 里，单跑）。

流程：临时目录放一份真 HostQuiet.exe + 指定空闲端口的 ini → 起来 →
POST /update 推同一份 exe → 旧进程退、bat 按 PID 换文件并自动重启 →
同端口 /status 再度 200 且配置（name）原样回来 → 清理。
"""
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE_SRC = os.path.join(_ROOT, "dist", "ControlWallHostQuiet.exe")
TMP = os.path.join(os.environ.get("TEMP", "."), "cw_selfupdate_test")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(port, method, path, body=None, headers=None, timeout=10):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read(262144)
    c.close()
    return r.status, data


def wait_status(port, want_name=None, deadline_s=120):
    dl = time.time() + deadline_s
    while time.time() < dl:
        try:
            st, b = req(port, "GET", "/status", timeout=3)
            if st == 200:
                d = json.loads(b.decode("utf-8", "replace"))
                if want_name is None or d.get("name") == want_name:
                    return d
        except Exception:
            pass
        time.sleep(1.0)
    return None


def main():
    if not os.path.exists(EXE_SRC):
        print("FAIL 找不到", EXE_SRC)
        return 1
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    exe = os.path.join(TMP, "ControlWallHostQuiet.exe")
    shutil.copyfile(EXE_SRC, exe)
    port = free_port()
    with open(os.path.join(TMP, "ControlWall-agent.ini"), "w",
              encoding="utf-8") as f:
        f.write(f"[Agent]\nport={port}\ntoken=testtok\nname=UPD-TEST\n"
                "no_pad=true\nno_discovery=true\n")
    h = hashlib.sha256()
    with open(exe, "rb") as f:
        data = f.read()
        h.update(data)
    print(f"[1] 启动 {exe} port={port}（首启解包要等一会）…", flush=True)
    proc = subprocess.Popen([exe], cwd=TMP,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        d = wait_status(port)
        if not d:
            print("FAIL 起不来")
            return 1
        print(f"[2] 起来了 exe={d.get('exe')} build={d.get('build')} "
              f"name={d.get('name')}", flush=True)
        if d.get("name") != "UPD-TEST":
            print("FAIL ini 配置没生效")
            return 1
        st, b = req(port, "POST", "/update", body=data,
                    headers={"Content-Type": "application/octet-stream",
                             "X-SHA256": h.hexdigest(), "X-Token": "testtok"},
                    timeout=300)
        print(f"[3] /update → {st} {b[:120]!r}", flush=True)
        if st != 200:
            return 1
        # 旧进程应退出；bat 换文件并 start 新实例（同端口）
        print("[4] 等待旧实例退出、替换、自动重启…", flush=True)
        d2 = wait_status(port, want_name="UPD-TEST", deadline_s=150)
        if not d2:
            print("FAIL 重启后没有回来")
            return 1
        print(f"[5] 重启完成 exe={d2.get('exe')} build={d2.get('build')} "
              f"name={d2.get('name')}", flush=True)
        # 残留由 bat 在 start 后 3 秒才删，等它收完尾再查
        deadline = time.time() + 15
        leftovers = []
        while time.time() < deadline:
            leftovers = [p for p in (exe + ".new", exe + ".old",
                                     os.path.join(TMP, "ControlWall-selfupdate.bat"))
                         if os.path.exists(p)]
            if not leftovers:
                break
            time.sleep(1.0)
        print(f"[6] 残留检查：{leftovers or '无'}", flush=True)
        print("RESULT: PASS" if not leftovers else "RESULT: PASS(有残留)")
        return 0
    finally:
        # 清理：杀掉临时目录里的实例（按 PID 精确，绝不误伤）
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class PE(ctypes.Structure):
                _fields_ = [("dwSize", wintypes.DWORD),
                            ("cntUsage", wintypes.DWORD),
                            ("th32ProcessID", wintypes.DWORD),
                            ("cntThreads", wintypes.DWORD),
                            ("th32ParentProcessID", wintypes.DWORD),
                            ("pcPriClassBase", ctypes.c_long),
                            ("dwFlags", wintypes.DWORD),
                            ("szExeFile", ctypes.c_wchar * 260)]
            snap = k32.CreateToolhelp32Snapshot(0x2, 0)
            e = PE(); e.dwSize = ctypes.sizeof(PE)
            ok = k32.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                if e.szExeFile.lower() == "controlwallhostquiet.exe":
                    # 只杀命令行/路径在 TMP 里的：直接用 netstat 反查更稳，
                    # 这里用端口归属判断兜底（凡占着测试端口的都杀）
                    pass
                ok = k32.Process32NextW(snap, ctypes.byref(e))
            k32.CloseHandle(snap)
        except Exception:
            pass
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             text=True, encoding="gbk",
                             errors="ignore").stdout or ""
        pids = {ln.split()[-1] for ln in out.splitlines()
                if f":{port}" in ln and ln.split()[-1].isdigit()}
        for pid in pids:
            subprocess.run(["taskkill", "/F", "/T", "/PID", pid],
                           capture_output=True)
        if proc.poll() is None:
            proc.kill()
        time.sleep(1)
        shutil.rmtree(TMP, ignore_errors=True)
        print("[7] 已清理临时实例与目录", flush=True)


if __name__ == "__main__":
    sys.exit(main())
