"""keep-alive 连接泄漏判据（2026-12-04，「长时间断连必须重启被控端」的回归锁）。

现象：被控端跑几十分钟后主控端彻底连不上，**只有重启被控端**才恢复。
根因：HTTP/1.1 keep-alive + BaseHTTPRequestHandler.timeout 默认 None →
对端静默消失（睡眠/WiFi断/NAT 过期，不发 FIN/RST）时，Handler 线程
永久卡在 rfile.readline()，每个漏掉的连接漏一个线程 + socket + 缓冲。
累积到 listen backlog(默认5) 占满 → 新连接 SYN 被丢 → 主控端看不到。

判据（外部可观测，只看 /status 的 threads 和子进程存活）：

  A. 起 agent（CW_HTTP_IDLE_SEC=2 把空闲窗口调小，不用等 30s）
  B. /status 的 threads 字段必须 >0（诊断字段不是假开关）
  C. 建立 40 条 keep-alive 连接，各发一次 /status 后**攥住不放**
     （不 close —— close 会发 FIN，服务端立刻能感知，掩盖泄漏）
  D. 线程数应立刻涨到 base+30 以上（判据有效，不是恒真）
  E. 等 2 个空闲超时窗口后，线程数必须回落 —— 服务端若无超时就永远
     占着这 40 个线程（这一步是本判据的核心，区分「有修复/无修复」）
  F. agent 仍存活、仍能正常响应 /status

⛔ 修正记录：初版在最后 close() 全部连接再看线程数 —— close 发 FIN，
   服务端立刻回收，**有 bug 也能过**（反向验证实测：timeout=None 时
   close 前 72 线程、close 后 32，判据假绿）。改成「攥住不放 + 等服务端
   自己超时」，才真正区分得出。
"""
import http.client
import os
import socket
import subprocess
import sys
import time

os.environ.setdefault("NO_PROXY", "*")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PASS, FAIL = [], []
# ⛔ IDLE_SEC 不能太小：连接是**串行**建立的（每条一次 HTTP 往返 ~20~50ms），
#   窗口太短会让先建立的连接在建立第 N 条的过程中就超时回收，线程数呈
#   滚动窗口、涨不到 N 条（初版 2s/40 条实测 peak 只比基线多 0 —— B1 假红）。
#   6s 窗口 + 24 条（≈1.2s 建完）能保证全部同时活着。
IDLE_SEC = 6.0
N_CONN = 24
TOLERANCE = 10          # 允许的抖动（Python 内部线程 / 采集线程波动）


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(port, method, path, body=None, timeout=3):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request(method, path, body=body,
                  headers={"Content-Type": "application/json"} if body else {})
        r = c.getresponse()
        data = r.read(4000)
        return r.status, data
    finally:
        c.close()


def threads(port):
    """读线程数；读不到（服务端已被占满、连不上）返回 -1。"""
    import json
    try:
        st, body = req(port, "GET", "/status", timeout=3)
    except Exception:
        return -1
    if st != 200:
        return -1
    try:
        return int(json.loads(body.decode("utf-8")).get("threads", -1))
    except Exception:
        return -1


def threads_n(port, n=3):
    """连续取 n 次线程数，返回 (max, min)。

    ⛔ 单次采样不稳（Python 内部线程起落、采集/编码线程波动会让基线
       飘 2~4 个），判据必须用区间而不是单点，否则假红/假绿。
    """
    vals = []
    for _ in range(n):
        v = threads(port)
        if v > 0:
            vals.append(v)
        time.sleep(0.15)
    if not vals:
        return -1, -1
    return max(vals), min(vals)


def wait_up(port, deadline_s=45):
    dl = time.time() + deadline_s
    while time.time() < dl:
        try:
            st, _ = req(port, "GET", "/status", timeout=2)
            if st in (200, 403):
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def spawn(port):
    args = [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
            "--port", str(port), "--no-pad", "--no-discovery",
            "--backend", "auto", "--active-fps", "5", "--fps", "5"]
    env = dict(os.environ)
    env["CW_HTTP_IDLE_SEC"] = str(IDLE_SEC)   # 把空闲超时调小，判据才跑得快
    return subprocess.Popen(args, cwd=_ROOT, env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def hold_conns(port, n):
    """建立 n 条 keep-alive 连接：各发一次 /status，然后**攥住不放**。

    模拟对端静默消失：socket 一直开着但永不发 FIN。服务端若无空闲超时，
    每条都占一个 Handler 线程，直到进程重启。
    """
    held = []
    for _ in range(n):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c.request("GET", "/status")
            r = c.getresponse()
            r.read()
            held.append(c)     # 关键：不 close，连接保持 keep-alive
        except Exception:
            pass
    return held


def main():
    port = free_port()
    proc = spawn(port)
    held = []
    try:
        check("A1 agent 起来（/status 可达）", wait_up(port))
        base = threads(port)
        check("A2 /status 暴露 threads 且 >0（诊断字段真生效）",
              base > 0, f"threads={base}")
        if base <= 0:
            print("  （threads 字段无效，泄漏判据无意义，提前结束）", flush=True)
            return 1

        # 等一会儿让稳态线程就位，取干净基线
        time.sleep(1.0)
        b_max, b_min = threads_n(port, 3)
        base = b_min
        print(f"  基线 threads = {b_min}~{b_max}", flush=True)

        # 攥住 24 条静默连接（不 close）
        held = hold_conns(port, N_CONN)
        time.sleep(0.8)                       # 让 Handler 线程都起来
        p_max, p_min = threads_n(port, 3)
        peak = p_max
        print(f"  攥住 {len(held)} 条后 threads = {p_min}~{p_max}（基线 {base}）",
              flush=True)
        # ⛔ 判据有效性的锚点：连接确实占了线程。
        #   不看「相对基线的绝对增量」（基线会飘），看「攥住期间的最小值
        #   也明显高于基线最小值」—— 24 条连接至少该多出一半的线程。
        check("B1 连接建立后线程数确实涨了（判据有效，非恒真）",
              p_min >= base + N_CONN // 3,
              f"peak={p_min}~{p_max} base={base} n={len(held)}")

        # 核心：什么都不做，只等服务端自己的空闲超时回收。
        #   有修复 → 服务端主动关掉这 24 条 → 线程回落
        #   无修复 → 服务端永远不关 → 线程保持 peak（本判据会 FAIL）
        # 注意：**不 close 本地 socket**，否则发 FIN 会让服务端提前感知，
        #      有 bug 也能过（初版踩过，在这里假绿）。
        time.sleep(IDLE_SEC * 2 + 2.0)
        a_max, a_min = threads_n(port, 3)
        after = a_max
        print(f"  等 {IDLE_SEC*2+2:.0f}s 后 threads = {a_min}~{a_max}"
              f"（峰值 {peak}，基线 {base}）", flush=True)
        check("B2 静默连接被服务端空闲超时回收（无泄漏）",
              after > 0 and after <= base + TOLERANCE,
              f"after={after} base={base} peak={peak} 允许多出 {TOLERANCE}"
              + ("（after<=0 = 服务端已无法响应新连接，泄漏坐实）"
                 if after <= 0 else ""))
        check("B3 回收前后确有下降（连接真的被释放，不是没建立过）",
              peak - after >= N_CONN // 3,
              f"peak={peak} after={after} 差={peak-after}")

        st, _ = req(port, "GET", "/status", timeout=3)
        check("B4 agent 仍存活且能正常响应", st == 200, f"status={st}")
        check("B5 进程未被自己的超时打死", proc.poll() is None,
              f"rc={proc.poll()}")
    except Exception as e:
        check("异常", False, f"{type(e).__name__}: {e}")
    finally:
        for c in held:
            try:
                c.close()             # 收尾才关，判据已经观测完了
            except Exception:
                pass
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass

    print(f"\nPASS {len(PASS)} / FAIL {len(FAIL)}", flush=True)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
