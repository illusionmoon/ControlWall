# -*- coding: utf-8 -*-
"""裸 socket 直连 /stream：绕开 urllib/Qt，直接看服务端到底推不推流。

分两段：前 3 秒不动鼠标（屏幕静止），后 3 秒持续 SendInput 移动光标。
打印每段收到的字节数 / JPEG 帧数 / 响应头。
"""
import ctypes
import socket
import sys
import threading
import time

HOST, PORT = ("127.0.0.1", 27610)
if len(sys.argv) > 1 and ":" in sys.argv[1]:
    HOST, PORT = sys.argv[1].split(":")
    PORT = int(PORT)

_stop_at = [0.0]


def poke_mouse():
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("mi", MOUSEINPUT)]

    i = 0
    while time.time() < _stop_at[0]:
        i += 1
        x = int(10000 + 40000 * ((i % 40) / 40.0))
        inp = INPUT(0, MOUSEINPUT(x, 30000, 0, 0x0001 | 0x8000, 0, None))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
        time.sleep(0.02)


s = socket.create_connection((HOST, PORT), timeout=5)
s.sendall(f"GET /stream?fps=60 HTTP/1.1\r\nHost: {HOST}\r\n\r\n".encode())
s.settimeout(1.0)

buf = b""
head = b""
t0 = time.time()
while len(head) < 4 and time.time() - t0 < 5:
    try:
        chunk = s.recv(65536)
    except socket.timeout:
        break
    if not chunk:
        break
    head += chunk
    if b"\r\n\r\n" in head:
        break
print("响应头:", head[:200].decode("utf-8", "replace").replace("\r\n", " | "))
buf = head.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in head else b""


def count(sec, label, poke=False):
    global buf
    if poke:
        _stop_at[0] = time.time() + sec + 0.5
        threading.Thread(target=poke_mouse, daemon=True).start()
    end = time.time() + sec
    nbytes = len(buf)
    while time.time() < end:
        try:
            d = s.recv(262144)
        except socket.timeout:
            continue
        if not d:
            print(f"  {label}: 连接被对端关闭")
            break
        buf += d
        if len(buf) > 40 * 1024 * 1024:      # 别把内存吃光
            nbytes_keep = buf[-1_000_000:]
            buf = nbytes_keep
    got = len(buf) - nbytes
    frames = buf.count(b"\xff\xd8\xff")
    print(f"  {label}: 收到 {got} 字节 / {frames} 个 JPEG 起始标记 "
          f"=> 约 {frames / sec:.1f} fps")


print("[1] 屏幕静止 3s（不动鼠标）")
count(3.0, "静止")
print("[2] 持续移动光标 3s")
count(3.0, "操作中", poke=True)
try:
    s.close()
except Exception:
    pass
print("done")
