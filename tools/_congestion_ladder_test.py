# -*- coding: utf-8 -*-
"""推流拥塞降档梯子的判据测试（2026-10-08 用户报 WiFi 下 4fps·1781KB/s）。

根因：控制窗要 60fps 全尺寸（541KB/帧 → 213Mbps），WiFi 只给得动
~15Mbps，TCP 背压把 fps 压死在 4。修法：agent 推送循环按**实测写耗时**
沿 SCALE_LADDER 降档（帧变小 → 同带宽跑更多帧），恢复了再升回去。

⛔ 判据铁律：不看"没抛异常"，看**外部可观测状态**：
  · 慢读客户端连着 → /status 的 stream_client_scales 必须降到 < 原档
  · 恢复快读 → 档位必须升回去（不超过 scale0）
  · 回退自证：把慢写阈值拉上天（CW_STREAM_SLOW_MBPS=1e9）→ 不降档
  · 纯函数 _ladder_next 的边界（触底/封顶/步进）单独判
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
# ⛔ 每个用例独占一个端口。2026-12-07 实测：所有用例共用一个端口时，上一个
#    用例的慢读客户端 socket 会接到下一个用例的 agent 上（端口 TIME_WAIT 复用），
#    把"快读"用例测成"慢读"—— 判据自己制造了假失败。
PORT_BASE = 27620

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name
          + ("  " + detail if detail else ""))


# ============================================================ 1. 纯函数梯子
print("\n=== 1. _ladder_next 步进边界 ===")
import agent.agent as A   # noqa: E402

check("1.0 降一档 → 0.8", A._ladder_next(1.0, down=True, cap=1.0) == 0.8)
check("0.8 降一档 → 0.67", abs(A._ladder_next(0.8, down=True, cap=1.0) - 0.67) < 1e-9)
check("0.25 已触底 → 0.25", A._ladder_next(0.25, down=True, cap=1.0) == 0.25)
check("0.5 升一档 → 0.67", abs(A._ladder_next(0.5, down=False, cap=1.0) - 0.67) < 1e-9)
check("0.35 升档但 cap=0.5 → 0.5", A._ladder_next(0.35, down=False, cap=0.5) == 0.5)
check("1.0 升档封顶 → 1.0", A._ladder_next(1.0, down=False, cap=1.0) == 1.0)
check("梯子必须有序（大到小）",
      list(A.SCALE_LADDER) == sorted(A.SCALE_LADDER, reverse=True))


# ============================================================ 工具
def agent_env(slow_mbps="2.5", cold="1.0"):
    """判据专用环境。

    · cold="1.0"：从客户端请求档直接起（不测冷启动），专测**升降档判据本身**；
    · CW_SYNTH_FRAMES=1：产出每次都不一样的合成噪声帧。必需 —— 真实桌面上
      "屏幕有没有在动"决定了 seq 会不会递增（静止时判据压根不跑），
      那是环境依赖，会让同一条判据时红时绿。
      冷启动/升档的单独验证见第 5 段。
    """
    e = dict(os.environ)
    e["CW_STREAM_SLOW_MBPS"] = slow_mbps
    e["CW_COLD_START_SCALE"] = cold
    e["CW_SYNTH_FRAMES"] = "1"
    return e


def start_agent(env, port):
    return subprocess.Popen(
        [PY, "-c",
         "import sys; sys.path.insert(0,'.'); "
         f"sys.argv=['agent','--port','{port}','--no-discovery',"
         "'--fps','30','--active-fps','60']; "
         "from agent.agent import main; main()"],
        cwd=ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_ready(port, timeout=20.0):
    base = f"http://127.0.0.1:{port}"
    dl = time.time() + timeout
    while time.time() < dl:
        try:
            urllib.request.urlopen(f"{base}/status", timeout=1).read()
            return True
        except Exception:
            time.sleep(0.3)
    return False


def status(port):
    base = f"http://127.0.0.1:{port}"
    return json.loads(urllib.request.urlopen(f"{base}/status", timeout=3).read())


def stream_client(port: int, slow_kb_per_sec: float | None, seconds: float,
                  out: dict):
    """拉 /stream?fps=60（scale0=1.0）。slow_kb_per_sec=None = 全速读。

    ⛔ 必须把 RCVBUF 压小（16KB）：回环的内核缓冲默认能吞下一整帧 541KB，
       写方永远不阻塞、测不到慢写 —— 判据会假失败。压小之后帧远大于
       内核缓冲，背压才真正抵达 agent 的 write()。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
    except OSError:
        pass
    s.settimeout(10)
    s.connect(("127.0.0.1", port))
    s.sendall(f"GET /stream?fps=60 HTTP/1.1\r\n"
              f"Host: 127.0.0.1:{port}\r\n\r\n".encode())
    start = time.time()
    total = 0
    try:
        while time.time() - start < seconds:
            n = min(65536, max(1, int(slow_kb_per_sec * 1024 * 0.05))) \
                if slow_kb_per_sec else 65536
            b = s.recv(n)
            if not b:
                break
            total += len(b)
            if slow_kb_per_sec:
                # 限速读：模拟 ~WiFi 级别的窄链路
                time.sleep(len(b) / (slow_kb_per_sec * 1024.0))
    except OSError:
        pass
    finally:
        try:
            s.close()
        except Exception:
            pass
    out["bytes"] = total
    out["elapsed"] = time.time() - start


# ============================================================ 2. 拥塞降档 e2e
print("\n=== 2. 慢读客户端 → 档位必须降下去（修复后行为）===")

_case_no = [0]


def run_agent_case(env, slow_kb, obs_at, total, expect_down=False):
    """起 agent → 慢/快读 → 在 obs_at 秒时读 /status 档位。返回 scales。

    ⛔ 每个用例独立端口 + 进程死透再起下一个：共用端口时上一个用例的客户端
       socket 会挂到下一个 agent 上（见 PORT_BASE 处说明）。
    """
    _case_no[0] += 1
    port = PORT_BASE + _case_no[0]
    ag = start_agent(env, port)
    sc = None
    th = None
    try:
        if not wait_ready(port):
            return None
        out = {}
        th = threading.Thread(target=stream_client,
                              args=(port, slow_kb, total, out), daemon=True)
        th.start()
        time.sleep(obs_at)
        sc = status(port).get("stream_client_scales")
    finally:
        try:
            ag.terminate()
            ag.wait(timeout=6)
        except Exception:
            try:
                ag.kill()
            except Exception:
                pass
        if th is not None:
            th.join(timeout=3)
        time.sleep(1.0)
    return sc


sc = run_agent_case(agent_env(), 250.0, 11.0, 14.0, True)
check("慢读 11s 后档位已降（<1.0）", bool(sc) and max(sc) < 1.0, f"scales={sc}")

print("\n=== 3. 恢复快读 → 不降档且保持原始档 ===")
sc2 = run_agent_case(agent_env(), None, 9.0, 12.0, False)
check("快读 9s 档位仍是原始档 1.0", bool(sc2) and min(sc2) >= 1.0, f"scales={sc2}")

print("\n=== 4. 回退自证：判据显式关闭（CW_STREAM_SLOW_MBPS=0）→ 不降档 ===")
sc3 = run_agent_case(agent_env(slow_mbps="0"), 250.0, 10.0, 12.0, False)
check("阈值失效时档位保持 1.0（判据有效）", bool(sc3) and min(sc3) >= 1.0,
      f"scales={sc3}")

print("\n=== 5. 从低档起步 → 快链路必须升回去（防「降了就永不恢复」）")
# ⛔ 这条是 2026-12-07 新增的核心判据：跨连接链路记忆 + 冷启动低档的意义
#    全在「能升回去」上。如果升档坏了，用户一旦掉过一次档就永久糊着。
sc4 = run_agent_case(agent_env(cold="0.5"), None, 10.0, 13.0, False)
check("冷启动 0.5 档、快读 10s → 已升到 ≥0.8（升档链路活着）",
      bool(sc4) and min(sc4) >= 0.8, f"scales={sc4}")

print(f"\n结果：{len(PASS)}/{len(PASS) + len(FAIL)}")
if FAIL:
    print("失败项：", FAIL)

# ⛔ 本会话终端回显不可靠：判定必须落成 JSON 文件供人工复核
with open(os.path.join(ROOT, "build", "_ladder_verdict.json"), "w",
          encoding="utf-8") as f:
    json.dump({"pass": len(PASS), "fail": len(FAIL), "failed": FAIL},
              f, ensure_ascii=False, indent=1)
sys.exit(1 if FAIL else 0)
