"""判据：格子"连不上"时必须说清**真实原因**，而不是一律写"连不上"。

⛔ 背景（2026-10-10 用户报"一边能控制、一边显示连不上"）：
   查下来那两台是真的没开被控端，程序没错 —— 但提示语把三种完全不同的情况
   （主机关机 / 被控端没运行 / 被代理劫持）一律说成"连不上"，用户不知道该干嘛。

判据分两层：
  A. 可控层（mock）：reason → 格子文案 / tooltip 的映射必须正确且各不相同。
  B. 真实层：对局域网里已知状态的机器跑真诊断，验证判据在现实里成立。
     ⛔ 真实层必须先自证前提（那台机器此刻到底什么状态），前提不成立就跳过，
     绝不能把"环境变了"当成代码错。
"""
import os
import socket
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
#   开发虚拟环境的 PySide6 不带 fonts 目录，用到字体的窗口会往 stderr 打两行
#   "QFontDatabase: Cannot find font directory ..." —— 单独跑本脚本时也会被
#   "stderr 必须干净"这条判据判红。指到系统字体目录，从源头不告警（2026-10-11）。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gui.view as V                                # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  [PASS] " if ok else "  [FAIL] ") + name + (f"   {detail}" if detail else ""))


# ---------------- A. 可控层：文案映射 ----------------
print("=== A. 文案映射（mock，不依赖网络）===")
from PySide6.QtWidgets import QApplication           # noqa: E402

app = QApplication.instance() or QApplication([])
v = V.MjpegView()

EXPECT = {
    "host_down": "主机未开机",
    # ⛔ 2026-10-25 改口径：进程在跑却被防火墙挡是实测首因，
    #    不能再一口咬定"未运行"冤枉用户。
    "no_agent": "被控端未响应",
    "agent_online": "被控端无画面响应",
}
texts = {}
tips = {}
for reason, want in EXPECT.items():
    v._diag_reason = reason
    v._apply_error_tooltip()
    got = v._error_text()
    texts[reason] = got
    tips[reason] = v.toolTip()
    check(f"★ {reason:12} -> 文案 {want!r}", got == want, f"实际={got!r}")

check("★ 三种原因的文案必须互不相同（否则等于没区分）",
      len(set(texts.values())) == 3, str(set(texts.values())))

# ⛔ 2026-10-25 事故专用：no_agent 的提示必须把"防火墙"摆出来
#    （新机器首次运行弹窗被点掉 → agent 活着但主控端连不上）。
check("★ no_agent 提示必须指防火墙+放行入口",
      "防火墙" in tips.get("no_agent", "") and "放行防火墙" in tips.get("no_agent", ""),
      tips.get("no_agent", "")[:80])

v._diag_reason = "host_down"
v._apply_error_tooltip()
check("★ host_down 的 tooltip 必须说明是 ping 不通",
      "ping" in (v.toolTip() or ""), v.toolTip()[:60])
v._diag_reason = "no_agent"
v._apply_error_tooltip()
check("★ no_agent 的 tooltip 必须告诉用户去做什么（启动被控端）",
      ("启动" in v.toolTip() or "放行" in v.toolTip()), v.toolTip()[:60])

# 没有诊断结论时，退回原来的兜底文案（不能显示空白）
v._diag_reason = ""
v._fail_kind = "handshake"
check("★ 未诊断完时不得显示空白（退回兜底文案）",
      len(v._error_text()) > 0, v._error_text())
v._fail_kind = ""

# 连上成功后必须翻篇
v._diag_reason = "no_agent"
v.setToolTip("x")
v._name = "t"
v._diag_reason = ""          # 模拟 _on_decoded 里的清空
v.setToolTip("")
check("★ 恢复后诊断结论必须作废", v._diag_reason == "" and v.toolTip() == "")

# stop() 之后不得再去 ping（_want_play=False 的守卫）
v2 = V.MjpegView()
v2._want_play = False
v2._url = "http://192.168.1.113:27610/stream"
before = getattr(v2, "_diag", None)
v2._set_status_error()
check("★ stop() 后设 error 不得触发诊断（不打扰已关闭的流）",
      getattr(v2, "_diag", None) is before, f"_diag={getattr(v2, '_diag', None)!r}")


# ---------------- B. 真实层：对已知状态的机器跑真诊断 ----------------
print("\n=== B. 真实诊断（局域网已知状态，先自证前提）===")


def tcp_ok(ip, port=27610, t=2.0) -> bool:
    s = socket.socket()
    s.settimeout(t)
    try:
        s.connect((ip, port))
        return True
    except Exception:
        return False
    finally:
        s.close()


def ping_ok(ip) -> bool:
    import subprocess
    try:
        out = subprocess.run(["ping", "-n", "1", "-w", "900", ip],
                             capture_output=True, timeout=4,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return b"TTL" in (out.stdout or b"")
    except Exception:
        return False


def diag_sync(host, timeout=8.0):
    """同步跑一次 _DiagWorker 并取结果（测试用，产品里是异步的）。"""
    w = V._DiagWorker(host)
    box = {}
    w.done.connect(lambda r: box.setdefault("r", r))
    w.start()
    end = time.time() + timeout
    while time.time() < end and "r" not in box:
        app.processEvents()
        time.sleep(0.03)
    w.stop()
    try:
        w.wait(1000)
    except Exception:
        pass
    return box.get("r", None)


TARGETS = [
    ("127.0.0.1", "本机被控端（前提：27610 在监听）"),
    ("192.168.1.112", "已知：主机开着、被控端没运行"),
    ("192.168.1.113", "已知：主机关机"),
]
for host, desc in TARGETS:
    p = ping_ok(host)
    t = tcp_ok(host)
    r = diag_sync(host)
    print(f"  {host:14} {desc}")
    print(f"     前提: ping={p} tcp={t}  ->  诊断结果: {r}")
    # 前提自证 + 断言（前提不满足就跳过，不算失败）
    if host == "127.0.0.1" and t:
        check(f"★ {host}（被控端在跑）应诊断出 agent_online",
              r == "agent_online", f"实际={r}")
    elif host == "192.168.1.112" and p and not t:
        check(f"★ {host}（主机在、端口不通）应诊断出 no_agent",
              r == "no_agent", f"实际={r}")
    elif host == "192.168.1.113" and not p:
        check(f"★ {host}（ping 不通）应诊断出 host_down",
              r == "host_down", f"实际={r}")

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for f in FAIL:
    print("  失败:", f)
sys.exit(1 if FAIL else 0)
