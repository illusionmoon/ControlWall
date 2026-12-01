# -*- coding: utf-8 -*-
"""瘦身后 exe 端到端验证：启动 + /perf + /snapshot + 推流 + 三态 CPU。"""
import io
import os
import socket
import subprocess
import threading
import time

import psutil

DIST = r"C:\Users\Public\WorkBuddy\CameraWall\dist"
PORT = 27610
NCORE = 12


def http_get(path, timeout=4):
    s = socket.create_connection(("127.0.0.1", PORT), timeout=timeout)
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: h\r\n\r\n".encode())
    s.settimeout(timeout)
    data = b""
    try:
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    except Exception:
        pass
    s.close()
    return data


def main():
    os.chdir(DIST)
    proc = subprocess.Popen(["ControlWallHostQuiet.exe"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(14)
    ps = [p for p in psutil.process_iter(["name"])
          if p.info["name"] == "ControlWallHostQuiet.exe"]
    real = max(ps, key=lambda p: p.memory_info().rss)
    print(f"[启动] exe pids={[p.pid for p in ps]} 真身={real.pid} "
          f"rss={real.memory_info().rss/1048576:.0f}MB")
    real.cpu_percent(None)

    # /perf
    perf = http_get("/perf")
    print(f"[perf] {perf.decode('utf-8','replace')[:260]}")

    # /status
    st = http_get("/status")
    print(f"[status] {st.decode('utf-8','replace')[:180]}")

    # /snapshot 校验 JPEG
    snap = http_get("/snapshot")
    body = snap.split(b"\r\n\r\n", 1)[-1]
    ok_jpeg = body[:2] == b"\xff\xd8" and body[-2:] == b"\xff\xd9"
    print(f"[snapshot] {len(body)} 字节, JPEG 合法={ok_jpeg}")

    def sample(sec, label):
        vals = []
        end = time.time() + sec
        while time.time() < end:
            vals.append(real.cpu_percent(0.5))
        core = sum(vals) / len(vals)
        print(f"[CPU {label}] {core:.1f}% 单核 => {core/NCORE:.1f}% 全机")

    sample(6, "A 空闲")

    # 挂 1 个墙格子观众，读流
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    s.sendall(b"GET /stream?scale=0.35&fps=15 HTTP/1.1\r\nHost: h\r\n\r\n")
    s.settimeout(4)
    buf = b""
    t_end = time.time() + 4
    while time.time() < t_end:
        try:
            buf += s.recv(65536)
        except Exception:
            break
    s.close()
    n_jpeg = buf.count(b"\xff\xd8")
    n_boundary = buf.count(b"--camerawall")
    print(f"[stream] 4s 收到 {len(buf)} 字节, JPEG 帧={n_jpeg}, "
          f"boundary={n_boundary}")
    sample(6, "B 1墙格子观众")

    try:
        proc.terminate()
    except Exception:
        pass
    print("done")


if __name__ == "__main__":
    main()
