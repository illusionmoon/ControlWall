"""/exit 判据：统一退出被控端程序（真子进程端到端，全部外部可观测）。

场景：
  A. 无口令 agent：GET /exit 必须拒绝（只开 POST，防浏览器/预读误触）；
     POST /exit 回 200 + ok，且进程 ~15 秒内真退出；
  B. 有口令 agent：不带 token / 带错 token → 403 且进程**必须活着**
     （这是"能让服务消失"的敏感操作，绝不能局域网裸奔）；
     带对 token → 200 + 真退出。

⛔ 只看外部观测：HTTP 状态码 / 响应体 / 进程存活，不 import agent 内部。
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
    c.request(method, path, body=body,
              headers={"Content-Type": "application/json"} if body else {})
    r = c.getresponse()
    data = r.read(300)
    c.close()
    return r.status, data


def wait_up(port, deadline_s=45):
    dl = time.time() + deadline_s
    while time.time() < dl:
        try:
            st, _ = req(port, "GET", "/status", timeout=2)
            if st in (200, 403):        # 403 也算"起来了"（口令保护下的 /status）
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def spawn(port, token=""):
    args = [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
            "--port", str(port), "--no-pad", "--no-discovery",
            "--backend", "auto", "--active-fps", "5", "--fps", "5"]
    if token:
        args += ["--token", token]
    return subprocess.Popen(args, cwd=_ROOT,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def wait_gone(proc, deadline_s=15):
    dl = time.time() + deadline_s
    while time.time() < dl:
        if proc.poll() is not None:
            return True
        time.sleep(0.3)
    return False


def main():
    # ---------- 场景 A：无口令 ----------
    port = free_port()
    proc = spawn(port)
    try:
        check("A1 agent 起来（/status 可达）", wait_up(port))
        st, _ = req(port, "GET", "/exit")
        check("A2 GET /exit 必须拒绝（只开 POST）", st in (404, 405),
              f"status={st}")
        st, body = req(port, "POST", "/exit", body=b'{"action":"exit"}')
        check("A3 POST /exit 回 200 + ok",
              st == 200 and b"true" in body,
              f"status={st} body={body[:60]!r}")
        check("A4 进程 15 秒内真退出", wait_gone(proc),
              f"alive={proc.poll() is None} rc={proc.poll()}")
        if proc.poll() is None:
            proc.kill()
    except Exception as e:
        check("A 场景异常", False, f"{type(e).__name__}: {e}")
        if proc.poll() is None:
            proc.kill()

    # ---------- 场景 B：有口令 ----------
    port = free_port()
    proc = spawn(port, token="sekrit")
    try:
        check("B1 agent 起来（/status 可达）", wait_up(port))
        st, _ = req(port, "POST", "/exit", body=b'{"action":"exit"}')
        check("B2 不带 token 必须 403", st == 403, f"status={st}")
        time.sleep(2)
        check("B3 被拒后进程必须还活着", proc.poll() is None)
        st, _ = req(port, "POST", "/exit",
                    body=b'{"action":"exit","token":"wrong"}')
        check("B4 错 token 必须 403", st == 403, f"status={st}")
        time.sleep(2)
        check("B5 错 token 后进程必须还活着", proc.poll() is None)
        st, body = req(port, "POST", "/exit",
                       body=b'{"action":"exit","token":"sekrit"}')
        check("B6 对 token 回 200 + ok", st == 200 and b"true" in body,
              f"status={st}")
        check("B7 对 token 后进程真退出", wait_gone(proc),
              f"alive={proc.poll() is None}")
        if proc.poll() is None:
            proc.kill()
    except Exception as e:
        check("B 场景异常", False, f"{type(e).__name__}: {e}")
        if proc.poll() is None:
            proc.kill()

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
