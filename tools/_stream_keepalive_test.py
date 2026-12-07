# -*- coding: utf-8 -*-
"""静止心跳端到端测试：屏幕静止时 /stream 必须保持活跃。

2026-10-08 用户报「太不稳定了」（截图：0 fps · 0 KB/s · 命令 RTT 正常 ·
画面压暗 +「画面已停止更新 / 正在重连」）。

根因：两个正确设计打架 ——
  ① agent 采集循环「内容没变就不递增 seq」= 静止时合法不推帧（省带宽）；
  ② 主控端 STALL_SEC=3s 没新帧就判卡死 → 断流重连（防死连接）。
静止桌面上 ② 每 3 秒误报一次并无限重连。
修法：agent 静止时每 STREAM_KEEPALIVE_SEC=2s 重发当前帧（照抄 _audio
无声补静音心跳的先例）。

双向判据（缺一不可）：
  ① 注入 /fault?kind=none（强制 seq 冻结 = 确定性的"静止桌面"，与真实
     桌面是否在动无关）期间：流上必须持续有帧到达，帧间隔 < STALL_SEC(3s)，
     且窗口内内容唯一（= 重发同一帧，不是伪造变化）。
  ② 回退自证：把 STREAM_KEEPALIVE_SEC 调成 1e9（等于修复前的行为），
     判据 ① 必须失败 —— 否则测的是"本来就好"。
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request

PY = "./.venv/Scripts/python.exe"
PORT = 27615                       # 避开真被控端（27610）+ 发现口 27611
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _const(name: str, path: str) -> float:
    """从源码读常量真值，不在这里抄一份。

    ⛔ 2026-12-07 踩过：本文件把 STALL_SEC 写死 3.0，而 gui/view.py 因为
       "WiFi 抖动误判"把它改成了 8.0 —— 判据还在按 3.0 判，等于在测一个
       早已不存在的设计。抄常量就是第二个真相，早晚会不同步。
    """
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), path), encoding="utf-8").read()
    m = re.search(rf"^{name}\s*=\s*([0-9.]+)", src, re.M)
    if not m:
        raise SystemExit(f"读不到 {path} 里的 {name}")
    return float(m.group(1))


STALL_SEC = _const("STALL_SEC", "gui/view.py")
KEEPALIVE_SEC = _const("STREAM_KEEPALIVE_SEC", "agent/agent.py")
WINDOW = KEEPALIVE_SEC * 3 + 1     # 注入观测窗（覆盖 3 个心跳周期 + 1s 余量）

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✔ " if cond else "  ✘ ") + name + ("  " + detail if detail else ""))


def perf():
    try:
        return json.loads(OPENER.open(f"{BASE}/perf", timeout=6)
                          .read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"_err": str(e)}


def inject(kind, sec):
    try:
        return OPENER.open(f"{BASE}/fault?kind={kind}&sec={sec}", timeout=8) \
                     .read().decode("utf-8", "ignore").strip()
    except Exception as e:
        return f"FAIL {type(e).__name__}: {e}"


def read_stream(seconds):
    """拉流 seconds 秒，返回 [(完成时刻, 内容md5短哈希), ...]（按时间序）。"""
    frames = []
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    s.settimeout(0.5)
    s.sendall(f"GET /stream?fps=30 HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    buf = b""
    t_end = time.time() + seconds
    while time.time() < t_end:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        except Exception:
            break
        if not chunk:
            break
        buf += chunk
        while True:
            i = buf.find(b"\xff\xd8\xff")
            if i < 0:
                # 别把半截 boundary 垃圾越积越多，但保留可能的帧头
                if len(buf) > 4 * 1024 * 1024:
                    buf = buf[-2:]
                break
            j = buf.find(b"\xff\xd9", i + 2)
            if j < 0:
                buf = buf[i:]
                break
            j += 2
            frames.append((time.time(),
                           hashlib.md5(buf[i:j]).hexdigest()[:8]))
            buf = buf[j:]
    try:
        s.close()
    except Exception:
        pass
    return frames


def start_agent(keepalive_off: bool) -> subprocess.Popen:
    setup = ("import sys; sys.path.insert(0,'.'); "
             f"sys.argv=['agent','--port','{PORT}','--no-discovery',"
             "'--fps','30','--active-fps','60']; ")
    if keepalive_off:
        setup += "import agent.agent as _a; _a.STREAM_KEEPALIVE_SEC = 1e9; "
    setup += "from agent.agent import main; main()"
    return subprocess.Popen(
        [PY, "-c", setup],
        stdout=open(f"build/_keepalive_agent{'_off' if keepalive_off else ''}.log",
                    "w", encoding="utf-8"),
        stderr=subprocess.STDOUT, cwd=".")


def wait_ready(budget=25.0):
    t0 = time.time()
    while time.time() - t0 < budget:
        p = perf()
        if "backend" in p:
            return True
        time.sleep(1.0)
    return False


def probe(label, keepalive_off, expect_pass):
    """注入 kind=none 并观测流。返回判据是否全过。

    ⛔ 窗口必须严格限制在注入期内（注入 6s）：过期后的真实变化帧会把
       「内容唯一」判据冲掉（第一版就是这样，修复后阶段反而报了 11 个
       唯一内容 —— 不是产品错，是探针看串了时间段）。
    """
    print(f"\n=== {label}（预期{'全过' if expect_pass else '失败 = 判据有效'}）===")
    agent = start_agent(keepalive_off)
    try:
        if not wait_ready():
            print("  ✘ agent 没起来")
            return False
        check(f"[{label}] agent 起来了", True)

        # 先连上流拿到第一帧（连接即推当前帧），再注入
        warm = read_stream(2.5)
        check(f"[{label}] 连接即有首帧", len(warm) >= 1, f"{len(warm)} 帧")

        r = inject("none", 6)
        try:
            ok = json.loads(r).get("fault") == "none"
        except Exception:
            ok = False
        check(f"[{label}] 注入 kind=none 生效", ok, r)
        t_inj = time.time()
        frames = read_stream(10.5)             # 一条连接看全程，按时间切片
        win = [(t, h) for t, h in frames
               if t_inj + 0.5 <= t <= t_inj + 5.5]   # 注入期内（留 0.5s 越界宽限）
        ts = [t for t, _ in win]

        c1 = len(win) >= 2
        check(f"[{label}] 注入期间流上有帧（≥2）", c1, f"{len(win)} 帧")
        c2 = False
        if len(ts) >= 2:
            gaps = [b - a for a, b in zip(ts, ts[1:])]
            c2 = max(gaps) < STALL_SEC
            check(f"[{label}] 最大帧间隔 < {STALL_SEC}s（否则主控端必误报）",
                  c2, f"max={max(gaps):.2f}s")
        else:
            check(f"[{label}] 最大帧间隔 < {STALL_SEC}s", False,
                  "帧数不足，无法测间隔")
        uniq = len({h for _, h in win})
        c3 = (uniq <= 1) if win else False
        check(f"[{label}] 注入期内内容唯一（心跳=重发同帧，不伪造变化）",
              c3, f"唯一 {uniq}")
        # 注入过期后画面必须恢复（≥1 帧）：有心跳时这是必然；无心跳时
        # 依赖真实桌面在动 —— 若无帧说明环境静止，如实报告（前提项，
        # 不计入产品判据，但绝不能静默放过）。
        recov = [(t, h) for t, h in frames if t >= t_inj + 6.3]
        if keepalive_off and not recov:
            print(f"  ⚠ [环境前提] 无心跳且注入过期后 4s 内无帧 —— "
                  f"桌面静止，恢复项作废（非产品判据）")
        else:
            check(f"[{label}] 注入过期后画面恢复（≥1 帧）", len(recov) >= 1,
                  f"{len(recov)} 帧")
        return c1 and c2 and c3
    finally:
        agent.terminate()
        time.sleep(1.0)


print("=" * 72)
print("静止心跳端到端测试（/stream keepalive）")
print("=" * 72)

# ---- 阶段 1：回退自证（关掉心跳 = 修复前行为，判据必须失败）----
ok_off = probe("回退自证·无心跳", keepalive_off=True, expect_pass=False)
print(f"\n回退自证：{'有效（判据按预期失败）' if not ok_off else '⛔ 判据无测力！'}")

# ---- 阶段 2：修复后（真实行为）----
ok_on = probe("修复后·有心跳", keepalive_off=False, expect_pass=True)

print("\n" + "=" * 72)
print(f"结果：修复后 {'全部通过' if ok_on else '存在失败'}；"
      f"回退自证 {'判据有效' if not ok_off else '判据无测力（必须修探针）'}")
print("=" * 72)
sys.exit(0 if (ok_on and not ok_off) else 1)
