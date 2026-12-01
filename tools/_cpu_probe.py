# -*- coding: utf-8 -*-
"""对**正在运行**的被控端进程做分阶段 CPU 实测（不重启它、不双开采集器）。

阶段：
  A 空闲        —— 基线
  B 挂两个观众  —— 墙格子(?scale=0.35) + 控制窗(?fps=30 全尺寸)，无人操作
  C 挂观众+操作 —— B 基础上每 0.3s 发一个 move（busy -> active_fps 生效）
  D 断开        —— 回到空闲

判据（外部可观测）：psutil 进程 CPU。两个口径都打印：
  *单核%（psutil cpu_percent，等于任务管理器"详细信息"里的 CPU 列语义）
  *全机%（除以逻辑核数，等于任务管理器"进程"页显示的口径）
"""
import socket
import sys
import threading
import time

import psutil

HOST = "127.0.0.1"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 27610
PID = int(sys.argv[1]) if len(sys.argv) > 1 else 10680

proc = psutil.Process(PID)
NCORE = psutil.cpu_count(logical=True)
print(f"target pid={PID} cores={NCORE} name={proc.name()}")

_readers = []          # (sock, thread, stop)


def _drain(sock: socket.socket):
    try:
        while True:
            b = sock.recv(1 << 16)
            if not b:
                break
    except OSError:
        pass


def add_client(name: str, query: str) -> socket.socket:
    s = socket.create_connection((HOST, PORT), timeout=5)
    s.sendall(f"GET /stream?{query} HTTP/1.1\r\nHost: {HOST}\r\n\r\n".encode())
    t = threading.Thread(target=_drain, args=(s,), daemon=True)
    t.start()
    _readers.append((s, t, name))
    return s


def drop_clients():
    for s, t, name in _readers:
        try:
            s.close()
        except OSError:
            pass
    _readers.clear()
    time.sleep(1.0)            # 给服务端 finally 注销的时间


def move_noise(seconds: float, period: float = 0.3):
    """模拟有人在动鼠标：POST /input move（busy 判据 _last_input_at 靠它刷新）。"""
    end = time.time() + seconds
    i = 0
    while time.time() < end:
        try:
            s = socket.create_connection((HOST, PORT), timeout=3)
            body = '{"op":"move","x":%.4f,"y":%.4f}' % (
                0.3 + (i % 40) / 100.0, 0.3 + (i % 25) / 100.0)
            data = body.encode()
            s.sendall(b"POST /input HTTP/1.1\r\nHost: h\r\nContent-Type: "
                      b"application/json\r\nContent-Length: "
                      + str(len(data)).encode() + b"\r\n\r\n" + data)
            s.recv(4096)
            s.close()
        except OSError:
            pass
        i += 1
        time.sleep(period)


def sample(seconds: float, label: str) -> float:
    """采样进程 CPU，返回全机口径平均值。"""
    proc.cpu_percent(None)          # 复位基准
    t_end = time.time() + seconds
    vals = []
    while time.time() < t_end:
        v = proc.cpu_percent(0.5)   # 阻塞 0.5s 的单核口径
        vals.append(v)
    core_avg = sum(vals) / len(vals)
    machine = core_avg / NCORE            # 单核口径(100%=1核) ÷ 核数 = 全机%
    print(f"[{label:<14}] 单核 {core_avg:6.1f}%   全机 {machine:6.1f}%"
          f"   (采样 {len(vals)} 次)")
    return machine


print("== A 空闲基线 ==")
sample(8, "A idle")

print("== B 两个观众（墙 0.35 + 控制窗全尺寸30fps），不操作 ==")
add_client("wall", "scale=0.35")
add_client("ctrl", "fps=30")
time.sleep(1.0)
sample(12, "B viewers")

print("== C 观众 + 持续操作（busy -> active_fps=60） ==")
th = threading.Thread(target=move_noise, args=(20,), daemon=True)
th.start()
sample(18, "C busy")
th.join()

print("== D 断开观众，回到空闲 ==")
drop_clients()
sample(8, "D idle")
drop_clients()
print("done")
