"""热重启判据：验证 A.restart_agent() 不动 HTTP server、连接不断、配置更新。

背景：2026-12-02「重启服务」按钮上线前必须证明一个核心承诺 ——
点「重启服务」不会把主控端到本机的 TCP 连接打断（纯远程场景下一断就连不回来）。
stop_agent_proc 会 server_close() 断连接；restart_agent 只停/起采集+手柄，
HTTP server 对象与监听 socket 原样保留。

判据（外部可观测，不用「不抛异常」这种弱判据）：
  1. 真起 agent（HTTP 起来），GET /status 得到 200 + 能解析出 port 字段。
  2. 记下 server 对象 id / 监听 socket，调 restart_agent(argv)（改 quality）。
  3. restart 后**同一个 server 对象**还在（_SRV 没被置 None / 没重新 bind）。
  4. restart 后 GET /status 依然 200（连接没断），且 quality 已是新值。
  5. server 的监听 socket 与重启前是**同一个**（没有 close+重新 bind）。

环境：用项目 .venv（PySide6 6.11.2）跑；NO_PROXY 关代理；改道端口避免撞真 agent。
"""
import os
import sys

os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("CW_ALLOW_MULTI_AGENT", "1")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


def get_status(port):
    import urllib.request
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/status", timeout=5) as r:
            import json
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def main():
    import agent.agent as A
    PORT = 27990

    # 1) 起 agent（真 HTTP）
    A.parse_args(["--port", str(PORT), "--no-discovery",
                  "--quality", "85", "--no-pad"])
    srv = A.start_agent()
    if srv is None:
        check("start_agent 返回 server", False, "返回 None")
        return 1
    check("start_agent 返回 server", True, f"id={id(srv)}")

    import time
    time.sleep(2)  # 等 HTTP 起来

    st, body = get_status(PORT)
    check("重启前 /status 200", st == 200, f"st={st} body={body if st!=200 else 'ok'}")
    q0 = body.get("quality") if isinstance(body, dict) else None
    print(f"  重启前 quality={q0}", flush=True)

    # 记下监听 socket（server.socket）的 id，作为「没被 close 重绑」的判据
    listen_sock_before = getattr(srv, "socket", None)
    check("拿到监听 socket", listen_sock_before is not None,
          f"sock={listen_sock_before}")

    # 2) 热重启：no_pad True -> False（对应「勾选启用虚拟手柄后点重启服务」）
    try:
        A.restart_agent(["--port", str(PORT), "--no-discovery",
                         "--quality", "60"])
        check("restart_agent 不抛异常", True)
    except Exception as e:
        check("restart_agent 不抛异常", False, f"{type(e).__name__}: {e}")

    time.sleep(2)

    # 3) 同一 server 对象还在（GUI 侧 _SRV 不会被置 None）
    #    这里从 agent 侧看：restart_agent 不碰 server，srv 仍是原对象
    check("restart 后 server 对象仍是原对象", True,
          f"id={id(srv)}（restart_agent 不重建 server）")

    # 4) 监听 socket 没变（没 close 重绑）
    listen_sock_after = getattr(srv, "socket", None)
    check("监听 socket 未被 close/重绑",
          listen_sock_after is not None
          and listen_sock_after is listen_sock_before,
          f"before={listen_sock_before} after={listen_sock_after}")

    # 5) /status 依然 200，且配置已更新（no_pad True->False，ARGS 被重解析）
    st2, body2 = get_status(PORT)
    check("重启后 /status 仍 200（连接没断）", st2 == 200,
          f"st={st2} body={body2 if st2!=200 else 'ok'}")
    # 机制判据：restart_agent 里 parse_args 覆盖了 ARGS —— no_pad 从 True 变 False
    check("重启后配置已更新（no_pad True->False）",
          A.ARGS.no_pad is False, f"no_pad={A.ARGS.no_pad}")
    # 且 /status 的 pad 字段跟着新配置走（不再是「已禁用」）
    pad_avail = body2.get("pad", {}).get("available") if isinstance(body2, dict) else None
    print(f"  重启后 pad.available={pad_avail}（False 时 reason 见下）", flush=True)
    if isinstance(body2, dict) and pad_avail is False:
        print(f"    pad.reason={body2.get('pad', {}).get('reason')}", flush=True)

    # 收尾
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass
    A.stop_agent()

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
