# -*- coding: utf-8 -*-
"""推流线程的沉默兜底：主控端不读（休眠/断网没发 FIN）时必须被回收。

2026-10-08 全面审核发现的同类问题（沉默侧的另一面）：
   · 视频/输入修的是「沉默侧要主动证明活着」（心跳）
   · 这里修的是「对端沉默时本端不能无限等」（超时兜底）
主控端笔记本合盖休眠/拔网线时不会发 FIN，被控端 write() 会**永久阻塞** →
推流线程不走 finally → /stream 客户端永不注销 → 采集循环一直按它请求的
60fps 白烧 CPU（用户体感"被控端变卡"，而 /perf 其它字段全绿）。

判据（外部可观测 = /perf 的 stream_clients，可失败）：
  ① 连上流但不读 → stream_clients 变 1（证明注册生效）
  ② 持续不读 25s → stream_clients 必须回到 0（超时回收）
     修复前会一直是 1 —— 那一半就是"故障真存在"的自证。
"""
import json
import socket
import subprocess
import sys
import time
import urllib.request

PY = "./.venv/Scripts/python.exe"
PORT = "27619"
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STREAM_IDLE_SEC = 10.0           # 必须与 agent.agent.STREAM_IDLE_SEC 一致
OBSERVE = 25.0                   # 观测窗口（> 超时 + 缓冲填满时间）

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✔ " if cond else "  ✘ ") + name + ("  " + detail if detail else ""))


def perf():
    try:
        return json.loads(OPENER.open(BASE + "/perf", timeout=6)
                          .read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"_err": str(e)}


# 用法：`...py [off]` —— off = 回退自证（把写超时关掉 = 修复前，判据②必须失败）
OFF = "off" in sys.argv[1:]
agent = subprocess.Popen(
    [PY, "-c",
     "import sys; sys.path.insert(0,'.'); "
     f"sys.argv=['agent','--port','{PORT}','--no-discovery',"
     "'--fps','30','--active-fps','60']; "
     + ("import agent.agent as _a; _a.STREAM_IDLE_SEC = 1e9; " if OFF else "")
     + "from agent.agent import main; main()"],
    stdout=open("build/_stream_idle_agent.log", "w", encoding="utf-8"),
    stderr=subprocess.STDOUT, cwd=".")
dead = None
try:
    for _ in range(30):
        if "backend" in perf():
            break
        time.sleep(1)
    time.sleep(2)

    p0 = perf()
    check("基线：还没有流客户端", p0.get("stream_clients") == 0,
          f"clients={p0.get('stream_clients')}")

    # 连上流但**一个字节都不读**（模拟主控端休眠/断网）
    s = socket.create_connection(("127.0.0.1", int(PORT)), timeout=15)
    s.sendall(b"GET /stream?fps=60 HTTP/1.1\r\nHost: x\r\n\r\n")
    time.sleep(3)
    p1 = perf()
    check("① 连上流后客户端被注册（fps=60）",
          p1.get("stream_clients") == 1 and p1.get("stream_client_fps") == 60,
          f"clients={p1.get('stream_clients')} "
          f"fps={p1.get('stream_client_fps')}")

    print(f"  持续不读 {OBSERVE:.0f}s（写超时 {STREAM_IDLE_SEC}s）…")
    t0 = time.time()
    while time.time() - t0 < OBSERVE:
        time.sleep(2)
        p = perf()
        print(f"    t+{int(time.time()-t0):>2}s  "
              f"clients={p.get('stream_clients')}")
        if p.get("stream_clients") == 0:
            break
    p2 = perf()
    check("② ② 主控端不读时必须被回收（否则采集一直白烧 60fps）",
          p2.get("stream_clients") == 0,
          f"clients={p2.get('stream_clients')}")

    # 回收后仍能正常服务：新连一个流应该能注册
    s2 = socket.create_connection(("127.0.0.1", int(PORT)), timeout=15)
    s2.sendall(b"GET /stream?fps=30 HTTP/1.1\r\nHost: x\r\n\r\n")
    time.sleep(2)
    got = s2.recv(65536)
    check("③ 回收后服务正常（新连接仍拿得到帧）",
          b"\xff\xd8\xff" in got, f"{len(got)}B")
    s2.close()
    try:
        s.close()
    except Exception:
        pass
finally:
    agent.terminate()

print("\n" + "=" * 72)
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for f in FAIL:
    print("  失败：" + f)
print("=" * 72)
