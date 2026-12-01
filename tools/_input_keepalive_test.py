# -*- coding: utf-8 -*-
"""按住键/钮时的「控制端续命」测试（2026-10-08 全面审核发现的同类 BUG #2）。

与当天的「画面太不稳定」是**同一类**：一方合法沉默、另一方把沉默判死。
  · 视频：采集侧「画面没变不推帧」× 客户端「3s 没帧=卡死」
  · 输入：主控端「按住不动就不发指令」（鼠标没有自动重复）
          × 被控端看门狗「SILENCE=6s 完全失声 → 松开一切」（防卡键，正确）
→ 用户按住鼠标左键拖东西、中途停 6 秒思考 → 被控端把左键松了，拖放中断。
  游戏里按住 W 走 6 秒（鼠标不动）同理会被松开。
修法同视频心跳：**沉默侧必须主动证明自己活着** —— 主控端在有键/钮按住时
每 INPUT_PING_SEC(2s) 发一条无副作用的 ping（被控端收到即续命）。

三节判据（都要能失败）：
  ① 主控端侧（安全，不注入）：借**真实的** InputSender 指向假 HTTP 服务，
     按住后静置 8s，服务应持续收到续命指令。修复前 0 条 → 判据失败即自证。
  ② 端到端（真注入 Ctrl）：按住后完全沉默 8.5s → GetAsyncKeyState 会变 False
     （= BUG 复现：被看门狗松开）。这是"故障必须真生效"的那一半。
  ③ 端到端 + 每 2s ping：8.5s 后键**仍按住** → 修复生效。
"""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

PY = "./.venv/Scripts/python.exe"
AGENT_PORT = "27618"
BASE = f"http://127.0.0.1:{AGENT_PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
VK_LCONTROL = 0xA2
SILENCE = 6.0          # 必须与 agent.agent.SILENCE 一致
HOLD_WINDOW = 8.5      # 观测时间（> SILENCE）

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✔ " if cond else "  ✘ ") + name + ("  " + detail if detail else ""))


def key_down() -> bool:
    """GetAsyncKeyState：外部可观测的"键真的按着吗"（不发事件、不依赖返回值）。"""
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_LCONTROL) & 0x8000)


def post_input(op: dict) -> str:
    try:
        req = urllib.request.Request(
            BASE + "/input", data=json.dumps(op).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        return OPENER.open(req, timeout=4).read().decode("utf-8", "ignore")[:80]
    except Exception as e:
        return f"ERR {type(e).__name__}: {e}"


# ------------------------------------------------------------------ 节 ①
print("=" * 72)
print("节① 主控端侧：按住键/钮期间必须持续发出续命（不注入，安全）")
print("=" * 72)

GOT = []


class FakeAgent(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(n) if n else b"{}"
        try:
            GOT.append((time.time(), json.loads(body).get("op", "")))
        except Exception:
            GOT.append((time.time(), "?"))
        out = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeAgent)
fake_port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

from PySide6.QtCore import QCoreApplication          # noqa: E402
app = QCoreApplication(sys.argv)
from gui.input import InputSender                    # noqa: E402

sender = InputSender(f"http://127.0.0.1:{fake_port}")
sender.send({"op": "key", "key": "ctrl", "down": True})
t0 = time.time()
while time.time() - t0 < HOLD_WINDOW:
    time.sleep(0.2)
    app.processEvents()
kinds = [k for _, k in GOT]
print(f"  假被控端收到：{kinds}")
check("按住期间主控端持续发续命（≥3 条）",
      len([k for k in kinds if k == "ping"]) >= 3,
      f"ping {kinds.count('ping')} 条 / 共 {len(kinds)} 条")
check("续命间隔 < SILENCE(6s)",
      len(kinds) < 2 or max(b - a for a, b in zip([t for t, _ in GOT],
                                                  [t for t, _ in GOT][1:])) < SILENCE,
      f"最大间隔 {max([b - a for a, b in zip([t for t, _ in GOT], [t for t, _ in GOT][1:])] or [0]):.2f}s")

# ------------------------------------------------------------------ 节 ②③
print("\n" + "=" * 72)
print("节②③ 端到端：真 agent + 真注入（Ctrl，单独按下无副作用）")
print("=" * 72)

agent = subprocess.Popen(
    [PY, "-c",
     "import sys; sys.path.insert(0,'.'); "
     f"sys.argv=['agent','--port','{AGENT_PORT}','--no-discovery',"
     "'--fps','30','--active-fps','60']; "
     "from agent.agent import main; main()"],
    stdout=open("build/_input_keepalive_agent.log", "w", encoding="utf-8"),
    stderr=subprocess.STDOUT, cwd=".")
try:
    for _ in range(30):
        try:
            if "backend" in json.loads(OPENER.open(BASE + "/perf", timeout=5)
                                       .read().decode("utf-8", "ignore")):
                break
        except Exception:
            pass
        time.sleep(1)
    time.sleep(2)

    # ---- 节 ②：完全沉默（= 修复前主控端的行为）----
    print("\n--- 节② 按住后完全沉默 8.5s（复现 BUG 的那一半）---")
    post_input({"op": "key", "key": "ctrl", "down": True})
    time.sleep(0.3)
    down_now = key_down()
    check("注入生效：Ctrl 真的按下了", down_now)
    t1 = time.time()
    while time.time() - t1 < HOLD_WINDOW:
        time.sleep(0.3)
    still = key_down()
    print(f"  ⛔ 沉默 {HOLD_WINDOW}s 后 Ctrl 状态={'仍按住' if still else '被松开了'}")
    check("★ 沉默会被看门狗松开（证明故障真的存在）", not still,
          "若仍按住，说明 SILENCE 判据没生效，本节判据无意义")
    post_input({"op": "release_all"})
    time.sleep(0.5)

    # ---- 节 ③：每 2s ping 续命（= 修复后的行为）----
    print("\n--- 节③ 每 2s 发一条 ping 续命（修复后的行为）---")
    post_input({"op": "key", "key": "ctrl", "down": True})
    time.sleep(0.3)
    check("注入生效：Ctrl 真的按下了", key_down())
    t2 = time.time()
    n_ping = 0
    while time.time() - t2 < HOLD_WINDOW + 1.0:
        time.sleep(0.5)
        if time.time() - t2 >= n_ping * 2.0 + 1.0:
            r = post_input({"op": "ping"})
            n_ping += 1
            if n_ping == 1 and "ERR" in r:
                print(f"  ping 被拒：{r}")
    alive = key_down()
    check("★ 有续命时按住 8.5s 不被误松（修复生效）", alive,
          f"发了 {n_ping} 条 ping")
    post_input({"op": "release_all"})
    time.sleep(0.4)
    check("清理：release_all 后已松开", not key_down())
finally:
    agent.terminate()
    srv.shutdown()

print("\n" + "=" * 72)
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for f in FAIL:
    print("  失败：" + f)
print("=" * 72)
