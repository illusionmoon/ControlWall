"""/update 远程自更新判据（真子进程 + 外部可观测）。

场景：
  A. 未设口令的 agent：POST /update 直接 403「未设控制口令」——
     没口令 = 局域网任何人可推任意 exe，绝不允许；
  B. 设了口令（开发模式跑 agent.py）：
     不带 token → 403 bad token；错 token → 403；
     对 token → 403「仅打包版」（闸门顺序：口令闸在 frozen 闸之前，
     消息可区分，证明三道闸逐道生效、且没有一道漏放行）；
  C. GET /status 必须带 build + exe 字段（墙按它识别版本与程序名）；
  D. 单元：替换脚本必须按 PID 杀（绝不按镜像名）、换文件失败回滚 .old、
     重启不带参数、自清理；_same_image_pids 至少含自己的 PID。
"""
import http.client
import json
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


def req(port, method, path, body=None, headers=None, timeout=5):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read(262144)      # ⛔ /status 的 json 有几 KB，截读会让尾部字段丢
    c.close()
    return r.status, data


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


def spawn(port, token=""):
    args = [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
            "--port", str(port), "--no-pad", "--no-discovery",
            "--backend", "auto", "--active-fps", "5", "--fps", "5"]
    if token:
        args += ["--token", token]
    return subprocess.Popen(args, cwd=_ROOT,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def fake_exe_bytes():
    # 闸门测试用小载荷：口令/token/frozen 三道闸都在读 body 之前就拒绝
    # （被拒时服务端不收大 body，客户端发 10MB 会被中途掐断 10053）。
    # 体积/MZ/校验和闸在打包版上才到得了，由真机替换流程验证。
    return b"MZ" + b"\x00" * 62


def main():
    # ---------- A：未设口令 ----------
    port = free_port()
    proc = spawn(port)
    try:
        check("A1 agent 起来", wait_up(port))
        st, body = req(port, "POST", "/update", body=fake_exe_bytes(),
                       headers={"Content-Type": "application/octet-stream",
                                "X-SHA256": "0" * 64})
        check("A2 未设口令必须 403 且明说",
              st == 403 and "未设控制口令" in body.decode("utf-8", "replace"),
              f"status={st} body={body[:80]!r}")
        check("A3 进程还活着", proc.poll() is None)
    except Exception as e:
        check("A 场景异常", False, f"{type(e).__name__}: {e}")
    finally:
        if proc.poll() is None:
            proc.kill()

    # ---------- B：设了口令（开发模式）----------
    port = free_port()
    proc = spawn(port, token="sekrit")
    try:
        check("B1 agent 起来", wait_up(port))
        st, body = req(port, "POST", "/update", body=fake_exe_bytes(),
                       headers={"Content-Type": "application/octet-stream"})
        check("B2 不带 token 必须 403", st == 403, f"status={st}")
        st, _ = req(port, "POST", "/update", body=fake_exe_bytes(),
                    headers={"Content-Type": "application/octet-stream",
                             "X-Token": "wrong"})
        check("B3 错 token 必须 403", st == 403, f"status={st}")
        st, body = req(port, "POST", "/update", body=fake_exe_bytes(),
                       headers={"Content-Type": "application/octet-stream",
                                "X-Token": "sekrit"})
        msg = body.decode("utf-8", "replace")
        check("B4 对 token 也要过「仅打包版」闸（开发模式拒绝替换 python.exe）",
              st == 403 and "仅打包版" in msg, f"status={st} msg={msg[:60]!r}")
        check("B5 全程进程活着（没有任何闸放行）", proc.poll() is None)
        # C：/status 契约（设了口令时 /status 也要带 token）
        st, body = req(port, "GET", "/status",
                       headers={"X-Token": "sekrit"})
        try:
            info = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            info = {}
        check("C1 /status 必须带 build 字段", st == 200 and
              isinstance(info.get("build"), str), f"build={info.get('build')!r}")
        check("C2 /status 必须带 exe 字段", st == 200 and
              info.get("exe") == "agent.py", f"exe={info.get('exe')!r}")
    except Exception as e:
        check("B/C 场景异常", False, f"{type(e).__name__}: {e}")
    finally:
        if proc.poll() is None:
            proc.kill()

    # ---------- D：单元（替换脚本 / PID 枚举）----------
    try:
        sys.path.insert(0, _ROOT)
        from agent import agent as A
        txt = A._update_bat_text(r"C:\t\ControlWallHostQuiet.exe", [111, 222])
        check("D1 替换脚本按 PID 杀（不按镜像名）",
              "taskkill /F /PID 111" in txt and "taskkill /F /PID 222" in txt
              and "taskkill /F /IM" not in txt)
        check("D2 换文件失败必须回滚 .old",
              '.old" "' in txt.replace("move /y ", "move /y ")
              and "exit /b 1" in txt and "ControlWallHostQuiet.exe.old" in txt)
        check("D3 重启不带参数（读同目录 ini 恢复配置）",
              'start "" /D' in txt and "--port" not in txt)
        check("D4 自清理（删 .old 与脚本自身）",
              'del "C:\\t\\ControlWallHostQuiet.exe.old"' in txt
              and 'del "%~f0"' in txt)
        pids = A._same_image_pids()
        check("D5 _same_image_pids 至少含自己的 PID",
              isinstance(pids, list) and os.getpid() in pids, f"pids={pids}")
    except Exception as e:
        check("D 单元判据异常", False, f"{type(e).__name__}: {e}")

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
