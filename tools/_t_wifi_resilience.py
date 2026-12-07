# -*- coding: utf-8 -*-
"""WiFi 抖动韧性判据。

用户原话（2026-12-07）：
  「无线网网络非常容易中断重连 这不对 连UU在同样环境都没问题
    很多时候直连有限都卡顿」

先说清楚：这不是"信号差"。同一台机器、同一个 WiFi，UU/ToDesk 没感觉，
是因为它们走 UDP + 自适应码率（2~8Mbps），丢包不阻塞、抖一下补一帧过去。
我们走 TCP + MJPEG，于是同一条链路上出现三个连锁问题：

 ① **带宽需求根本超标**（实测，不是估）：
      全尺寸 144KB/帧 × 30fps = 34.6Mbps（一个控制窗）
      0.5 档   42KB/帧 × 30fps = 10.1Mbps
      0.25 档  12KB/帧 × 30fps =  2.9Mbps
    2.4G WiFi 实际可用 40~80Mbps 且是共享的 —— 开两个控制窗就饱和；
    百兆有线加上开销也顶不住。所以"有线也卡"不是玄学，是算术。

 ② **饱和 → TCP 背压 → write() 阻塞 → 主控端 3s 收不到帧 → 判"对端冻住"
    → 主动断流**。原本 STALL_SEC=3.0 是照"服务端静止心跳 2s"定的，在有线
    回环上半点余量都够；在 WiFi 上一次射频抖动/漫游就吃掉 3 秒，于是
    **每一次抖动都被当成故障**。这就是"非常容易中断重连"的直接来源。

 ③ **断流后重连又慢又蠢**：5→10→15s 退避（断一次黑 5.4s），而且服务端
    新连接**从客户端请求的最高档重新灌** → 必然再灌爆 → 再断。死循环。

修法（本次）：
  · 客户端 STALL_SEC 3.0 → 8.0（4 个心跳周期，抗抖动；真死 8s 也能发现）
  · 客户端区分「抖动」和「死地址」：出过画面 → 300ms 快速重连（封顶 2.5s），
    连续失败 4 次才转保守退避；从没连上过的地址仍走 5→10→15s（防 SYN 风暴）
  · 服务端写超时 10s → 20s（Windows TCP 重传能撑过去，别自己制造断流）
  · 服务端 `last_io` 记**写完**时刻而不是写之前（否则一次长写会把自己判成孤儿）
  · 服务端 /stream 补 TCP_NODELAY（一直漏了，每帧白等一个 RTT）
  · 降档判据从「write 耗时」改成「窗口内实际发出去几帧」——写耗时会被本机
    发送缓冲骗（帧小于缓冲时 write 立即返回），实测导致 1 秒级吞吐振荡
  · **跨连接链路记忆**（(peer, 请求档) → 上次稳定档，TTL 120s）：重连直接从
    那一档起，循环断掉
  · 冷启动从 0.67 档起（TCP slow start），别一上来灌满

判据设计：
  A 静态同源锁 —— 每一条修复都必须能在源码里指到具体那一行；
  B 客户端重连延迟 —— 直接调真的 `_retry_delay_ms`（不复制逻辑），
    验证"出过画面 = 300ms"、"没连过 = 5s"、"连续失败转保守"；
  C 服务端跨连接记档 —— 真起 agent：慢读把它压到低档，断开，再连，
    新连接的**初始档必须就是那一档**（而不是 1.0）。这是"不再反复断"的核心；
  D 降档/升档闭环见 tools/_congestion_ladder_test.py（11 项）。
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
PORT = 27640
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name
          + ("  " + detail if detail else ""))


def src(rel):
    return open(os.path.join(ROOT, rel), encoding="utf-8").read()


def const(rel, name):
    m = re.search(rf"^{name}\s*=\s*(?:float\(os\.environ\.get\([^,]+,\s*)?"
                  rf"[\"']?([0-9.]+)", src(rel), re.M)
    return float(m.group(1)) if m else None


print("\n=== A. 静态同源锁（每条修复都要能指到具体那一行）===")

VIEW = src("gui/view.py")
AGENT = src("agent/agent.py")

stall = const("gui/view.py", "STALL_SEC")
keepalive = const("agent/agent.py", "STREAM_KEEPALIVE_SEC")
check("A0 先证明两个常量都读到了（否则下面全是假绿）",
      stall is not None and keepalive is not None,
      f"STALL_SEC={stall} KEEPALIVE={keepalive}")
check(f"A1 STALL_SEC 已放宽（{stall} >= 6s，且 >= 3 个心跳周期）",
      stall is not None and stall >= 6.0 and stall >= 3 * (keepalive or 2.0),
      f"stall={stall} keepalive={keepalive}")

fast_retry = const("gui/view.py", "FAST_RETRY_MS")
check("A2 有「快速重连」常量且 < 1s（抖动不应等 5 秒）",
      fast_retry is not None and fast_retry <= 1000, f"FAST_RETRY_MS={fast_retry}")
check("A3 慢/快两套重连逻辑都在 _retry_delay_ms 里（不是只改常量不用）",
      "_ever_frame" in VIEW and "FAST_RETRY_MS" in VIEW
      and VIEW.count("_ever_frame") >= 4)
check("A4 收到帧会置 _ever_frame=True（否则永远是保守退避）",
      re.search(r"_retry_count\s*=\s*0\s*\n\s*[^\n]*\n\s*self\._ever_frame\s*=\s*True",
                VIEW) is not None
      or "self._ever_frame = True" in VIEW)
check("A5 stop() 会复位 _ever_frame（换机器不能沿用旧链路知识）",
      re.search(r"self\._ever_frame\s*=\s*False", VIEW) is not None)

idle = const("agent/agent.py", "STREAM_IDLE_SEC")
check("A6 服务端写超时已放宽（>=15s，抗 TCP 重传）",
      idle is not None and idle >= 15.0, f"STREAM_IDLE_SEC={idle}")
check("A7 last_io 记的是**写完**时刻（不是写之前，否则长写会被自己判成孤儿）",
      re.search(r"self\.wfile\.write\(head \+ frame[^\n]*\n(?:\s*#[^\n]*\n)*\s*"
                r"last_io = time\.time\(\)", AGENT) is not None)
nodelay = AGENT.count("socket.TCP_NODELAY")
check("A8 MJPEG 与 H.264 两条流都关了 Nagle（>=2 处）",
      nodelay >= 2, f"出现 {nodelay} 次")
check("A9 有跨连接链路记忆（_scale_memo_get/_set）",
      "_scale_memo_get" in AGENT and "_scale_memo_set" in AGENT)
check("A10 记忆的键含请求档（控制窗的降档结论不能污染墙格子）",
      re.search(r"k = \(p, round\(float\(scale0\), 2\)\)", AGENT) is not None)
check("A11 新连接会读记忆（_stream 里 _scale_memo_get(peer, scale0)）",
      "_scale_memo_get(peer, scale0)" in AGENT)
check("A12 降档判据基于**实际发出去的帧数**（不是 write 耗时）",
      'cs["n"] += 1' in AGENT and "fps_now = cs[\"n\"] / dt" in AGENT
      and "slow_ms" not in AGENT)
cold = const("agent/agent.py", "COLD_START_SCALE")
check("A13 冷启动低于满档（TCP slow start，别一上来灌满）",
      cold is not None and 0 < cold < 1.0, f"COLD_START_SCALE={cold}")
check("A14 判据关闭时完全不干预档位（回退自证能成立）",
      re.search(r"if STREAM_SLOW_MBPS <= 0:\s*\n\s*eff = scale0", AGENT) is not None)
check("A15 降档后不会再 3 秒内升回去（冷却，防吞吐振荡）",
      "STREAM_DOWN_COOLDOWN" in AGENT and 'cs["cool"]' in AGENT)
check("A16 合成帧源默认关闭（判据钩子不能影响生产）",
      'CW_SYNTH_FRAMES", "") not in ("", "0")' in AGENT)


print("\n=== B. 客户端重连延迟（直接调真的 _retry_delay_ms）===")
import gui.view as V   # noqa: E402


class Fake:
    """只提供 _retry_delay_ms 需要的两个属性，其余一律不需要。"""

    def __init__(self, ever, n):
        self._ever_frame = ever
        self._retry_count = n

    _retry_delay_ms = V.MjpegView._retry_delay_ms


d_never = Fake(False, 0)._retry_delay_ms()
d_jitter = Fake(True, 0)._retry_delay_ms()
d_j2 = Fake(True, 2)._retry_delay_ms()
d_j4 = Fake(True, 4)._retry_delay_ms()
d_j9 = Fake(True, 9)._retry_delay_ms()

check("B1 从没连上过 → 保守 5s（不能对死地址疯狂重连）",
      d_never >= 4000, f"{d_never}ms")
check("B2 出过画面、刚断 → 300ms 快速重连（抖动语义）",
      d_jitter <= 500, f"{d_jitter}ms")
check("B3 快速档是递增的但不是指数爆炸（2 次失败 <= 2.5s）",
      d_j2 > d_jitter and d_j2 <= 2600, f"{d_j2}ms")
check("B4 连续失败 4 次 → 认命转保守退避（>=5s）",
      d_j4 >= 4000, f"{d_j4}ms")
check("B5 保守档有封顶（不会无限增长）", d_j9 <= V.RETRY_MAX_MS,
      f"{d_j9}ms vs max={V.RETRY_MAX_MS}")
check("B6 抖动档比死地址档快至少 10 倍", d_never / max(1, d_jitter) >= 10,
      f"{d_never}/{d_jitter}")


print("\n=== C. 服务端跨连接记档（真 agent：重连必须从上次的档开始）===")


def env():
    e = dict(os.environ)
    e["CW_SYNTH_FRAMES"] = "1"          # 合成帧：不依赖"桌面恰好在动"
    e["CW_COLD_START_SCALE"] = "1.0"    # 从满档起，才能看出"降过档"这件事
    e["CW_STREAM_SLOW_MBPS"] = "2.5"
    return e


def start():
    return subprocess.Popen(
        [PY, "-c",
         "import sys; sys.path.insert(0,'.'); "
         f"sys.argv=['agent','--port','{PORT}','--no-discovery','--no-pad',"
         "'--fps','30','--active-fps','60']; "
         "from agent.agent import main; main()"],
        cwd=ROOT, env=env(), stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)


def status():
    return json.loads(OPENER.open(f"{BASE}/status", timeout=3).read())


def scales():
    return status().get("stream_client_scales") or []


def slow_reader(port, kb_per_sec, seconds, out):
    """限速读，制造真实的窄链路背压（RCVBUF 压小让背压抵达 write）。"""
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
    except OSError:
        pass
    s.settimeout(10)
    try:
        s.connect(("127.0.0.1", port))
        s.sendall(f"GET /stream?fps=60 HTTP/1.1\r\nHost:x\r\n\r\n".encode())
        end = time.time() + seconds
        while time.time() < end:
            b = s.recv(min(65536, max(1, int(kb_per_sec * 1024 * 0.05))))
            if not b:
                break
            out["bytes"] = out.get("bytes", 0) + len(b)
            time.sleep(len(b) / (kb_per_sec * 1024.0))
    except OSError:
        pass
    finally:
        try:
            s.close()
        except Exception:
            pass


ag = start()
try:
    ok = False
    for _ in range(40):
        try:
            OPENER.open(f"{BASE}/status", timeout=1).read()
            ok = True
            break
        except Exception:
            time.sleep(0.5)
    check("C0 agent 起来了", ok)

    # 阶段 1：慢读 14s，把它压到低档
    out1 = {}
    t1 = threading.Thread(target=slow_reader,
                          args=(PORT, 280.0, 14.0, out1), daemon=True)
    t1.start()
    time.sleep(12.0)
    down = scales()
    t1.join(timeout=5)
    bad = bool(down) and max(down) < 0.9
    check("C1 慢读把档位压下去了（证明链路记忆有东西可记）", bad, f"scales={down}")

    # 等旧连接彻底注销，别把两个连接的值混在一起看
    for _ in range(20):
        if not scales():
            break
        time.sleep(0.3)
    check("C2 旧连接已注销（下面看到的档只属于新连接）", not scales(),
          f"scales={scales()}")

    # 阶段 2：新连接（同样慢读）—— 初始档必须 ≈ 上次压下来的档
    out2 = {}
    t2 = threading.Thread(target=slow_reader,
                          args=(PORT, 280.0, 8.0, out2), daemon=True)
    t2.start()
    time.sleep(1.6)
    fresh = scales()
    t2.join(timeout=5)

    target = max(down) if down else 1.0
    # 新连接若从 1.0 重新灌，1.6s 内最多降 1 档（0.8）；要它 <= 上次的档。
    check("C3 重连直接从上一次的档起（不从 1.0 重新灌 —— 这是死循环的解药）",
          bool(fresh) and max(fresh) <= target + 0.02,
          f"新连接={fresh} 上次={down}")
finally:
    try:
        ag.terminate()
        ag.wait(timeout=6)
    except Exception:
        try:
            ag.kill()
        except Exception:
            pass

print(f"\n结果：{len(PASS)}/{len(PASS) + len(FAIL)}")
if FAIL:
    print("失败项：", FAIL)

with open(os.path.join(ROOT, "build", "_wifi_verdict.json"), "w",
          encoding="utf-8") as f:
    json.dump({"pass": len(PASS), "fail": len(FAIL), "failed": FAIL},
              f, ensure_ascii=False, indent=1)
sys.exit(1 if FAIL else 0)
