# -*- coding: utf-8 -*-
"""聚焦复现：ringbuf 注入期间，流上到底推了什么（带时间戳与 seq 对照）。"""
import hashlib
import json
import subprocess
import sys
import time
import urllib.request

PY = "./.venv/Scripts/python.exe"
PORT = "27617"
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def perf():
    try:
        return json.loads(OPENER.open(f"{BASE}/perf", timeout=6)
                          .read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"_err": str(e)}


agent = subprocess.Popen(
    [PY, "-c",
     "import sys; sys.path.insert(0,'.'); "
     f"sys.argv=['agent','--port','{PORT}','--no-discovery',"
     "'--fps','30','--active-fps','60']; "
     "from agent.agent import main; main()"],
    stdout=open("build/_diag_rb_agent.log", "w", encoding="utf-8"),
    stderr=subprocess.STDOUT, cwd=".")
try:
    for _ in range(30):
        if "backend" in perf():
            break
        time.sleep(1)
    time.sleep(2)          # 等采集稳定

    t0 = time.time()
    r = OPENER.open(f"{BASE}/fault?kind=ringbuf&sec=10", timeout=8).read()
    print(f"inject @+{time.time()-t0:.2f}s -> {r.decode()[:60]}")

    import socket
    s = socket.create_connection(("127.0.0.1", int(PORT)), timeout=5)
    s.settimeout(0.5)
    s.sendall(b"GET /stream?fps=30&scale=0.35 HTTP/1.1\r\nHost: x\r\n\r\n")
    buf = b""
    seq0 = perf().get("seq")
    frames = []
    while time.time() - t0 < 12:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
        while True:
            i = buf.find(b"\xff\xd8\xff")
            if i < 0:
                break
            j = buf.find(b"\xff\xd9", i + 2)
            if j < 0:
                buf = buf[i:]
                break
            j += 2
            frames.append((time.time() - t0,
                           hashlib.md5(buf[i:j]).hexdigest()[:8],
                           len(buf[i:j])))
            buf = buf[j:]
    s.close()
    seq1 = perf().get("seq")
    print(f"seq: {seq0} -> {seq1} (delta={int(seq1 or 0)-int(seq0 or 0)})")
    for t, h, n in frames:
        print(f"  t=+{t:5.2f}s  {h}  {n}B")
    print(f"共 {len(frames)} 帧, 唯一 {len({h for _, h, _ in frames})}")
finally:
    agent.terminate()
