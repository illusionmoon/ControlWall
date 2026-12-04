"""多主控端「谁在控制/能否同时控制/首帧必达/同步控制」判据（2026-12-04）。

用户现场（原话）：
  ·「两个主控端…一个控制了被控端，另一个看到的应该是『这台已有控制人』，
     而不是显示别的」
  ·「目前一个主控端控制后，另一个看到的是未连接」
  ·「三个被控端，想同时控制这三个窗同步」
  ·「主控手柄 / 被控手柄 UI 混乱，尽量统一」

拆成三件事，全部外部可观测：

  A. 占用状态真的存在（不是画个好看的角标）
     agent 的 /status.controls 必须按「真的发过输入指令」登记，带对端名字；
     B2/B3 用 127.0.0.2 冒充第二台主控端，验证是**两条独立记录**。
     这一条同时证明「两台主控端控制同一台」是被允许的（被控端不拦）。

  B. 「另一个主控看到未连接」的真根因：**首帧根本没发出去**
     静止桌面上 `_frame_seq` 不动 → `_preset_small` 不跑 → 新连接要的档位
     没人编过 → `_small_jpeg` 返回 None → 推流线程一个字节都不写 →
     客户端 10s 握手超时 → 断开重连（审计日志现场：同一 IP 每 10.0s
     开一次关一次）。B6 直接证明 `_small_jpeg_now` 能补上这一帧；
     B7 从 `_stream` 源码锁定「miss 时必须走兜底」这个结构。

  C. 同步控制的数据通路
     InputSender.set_mirrors 建镜像；镜像**自身不许再带镜像**（否则
     A→B→A 成环，一条 move 被无限放大）；自己不能当自己的镜像
     （自我注入回环，见 wall.py open_remote 的注释）。

⛔ 反恒真：A 段先验「没发指令时 n=0」（若 registration 恒为真，B2 会直接挂在 A1）。
   B6 先验「缓存为空时 `_small_jpeg` 必须返回 None」，再验兜底能出图 ——
   两步都过才说明兜底真的在补洞，而不是本来就有图。
"""
import json
import os
import socket
import subprocess
import sys
import time

os.environ.setdefault("NO_PROXY", "*")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

PASS, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


def skip(name, why=""):
    SKIP.append(name)
    print(f"  SKIP  · {name}   {why}", flush=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(port, method, path, body=None, src=None, name="", timeout=3):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout,
                                   source_address=(src, 0) if src else None)
    try:
        h = {}
        if body is not None:
            h["Content-Type"] = "application/json"
        if name:
            h["X-Client-Name"] = name
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        return r.status, r.read(20000)
    finally:
        c.close()


def controls(port):
    st, body = req(port, "GET", "/status")
    if st != 200:
        return None
    return (json.loads(body.decode("utf-8")) or {}).get("controls")


def wait_up(port, deadline_s=45):
    dl = time.time() + deadline_s
    while time.time() < dl:
        try:
            if req(port, "GET", "/status", timeout=2)[0] in (200, 403):
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def spawn(port):
    args = [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
            "--port", str(port), "--no-pad", "--no-discovery",
            "--backend", "auto", "--fps", "4", "--active-fps", "4"]
    env = dict(os.environ)
    env["CW_CRASH_LOG"] = os.path.join(_ROOT, "tools", "_t_multictrl_crash.log")
    return subprocess.Popen(args, cwd=_ROOT, env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- A 静态同源锁
def static_checks():
    import ast

    src_agent = open(os.path.join(_ROOT, "agent", "agent.py"),
                     encoding="utf-8").read()
    src_wall = open(os.path.join(_ROOT, "gui", "wall.py"),
                    encoding="utf-8").read()
    src_remote = open(os.path.join(_ROOT, "gui", "remote.py"),
                      encoding="utf-8").read()
    src_input = open(os.path.join(_ROOT, "gui", "input.py"),
                     encoding="utf-8").read()

    # A1 status_dict 一处定义 controls（同源铁律）
    tree = ast.parse(src_agent)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "status_dict"), None)
    keys = set()
    if fn is not None:
        for n in ast.walk(fn):
            if isinstance(n, ast.Dict):
                for k in n.keys:
                    if isinstance(k, ast.Constant):
                        keys.add(k.value)
    check("A1 status_dict 暴露 controls（面板/HTTP 同一份）",
          "controls" in keys, f"keys含={('controls' in keys)}")

    # A2 /status 不许内联手拼第二份
    check("A2 /status 走 status_dict()，没有内联第二份 controls",
          "self._json(status_dict())" in src_agent)

    # A3 指令入口必须能拿到对端身份
    check("A3 handle_input 带 peer/name 且真的登记控制者",
          "def handle_input(op: dict, peer: str = \"\", name: str = \"\")"
          in src_agent and "note_controller(peer, name)" in src_agent)

    # A4 首帧兜底存在 + 用在 miss 分支
    check("A4 _small_jpeg_now 存在（静止画面也能给首帧）",
          "def _small_jpeg_now(scale: float):" in src_agent)
    i = src_agent.find("data = _small_jpeg(eff)")
    win = src_agent[i:i + 900] if i >= 0 else ""
    check("A5 _stream 小图 miss 时走 _small_jpeg_now（不是 continue）",
          "_small_jpeg_now(eff)" in win,
          "命中" if "_small_jpeg_now(eff)" in win else "未命中")

    # A6 墙：占用轮询 + 同步开关 + 控制窗拿到 provider
    check("A6 墙有 /status.controls 轮询（_OccProbe）",
          "class _OccProbe" in src_wall and "controls" in src_wall)
    check("A7 墙有唯一同步开关 act_sync，目标只取已开控制窗",
          "self.act_sync" in src_wall and "_sync_targets" in src_wall)
    check("A8 控制窗接收 sync_provider/sync_enabled（状态源在墙）",
          "sync_provider=None" in src_remote
          and "sender.set_mirrors(mirrors)" in src_remote,
          f"签名={'sync_provider=None' in src_remote} "
          f"调用={'sender.set_mirrors(mirrors)' in src_remote}")

    # A9 镜像不许成环
    check("A9 镜像 sender 构造为普通 InputSender（不会自我递归）",
          "self._mirror_senders[b] = InputSender(b, t)" in src_input)

    # A10 占用轮询线程的生命周期（自己写出来的坑：deleteLater 后再 isRunning）
    i = src_wall.find("def _poll_occupancy")
    seg = src_wall[i:i + 1400] if i >= 0 else ""
    check("A10 占用轮询对已删的 QThread 做 try/except（否则每 3s 刷异常）",
          "def _poll_occupancy" in src_wall
          and seg.count("RuntimeError") >= 1
          and "isRunning" in seg,
          f"段内 RuntimeError={seg.count('RuntimeError')}")
    check("A10b 线程结束后先清引用再 deleteLater",
          "def _on_occ_done" in src_wall
          and "self._occ_thread = None" in src_wall)
    check("A10c 关窗 wait 宽于单台 /status 超时（1.5s → 3000ms）",
          "t.wait(3000)" in src_wall)


# ---------------------------------------------------------------- B 运行时
def runtime_checks(port, proc):
    # A1 反恒真：谁都没发指令时应为 0
    c0 = controls(port)
    check("B1 无指令时 controls.n = 0（登记不是恒真）",
          isinstance(c0, dict) and int(c0.get("n", -1)) == 0,
          f"controls={c0}")

    # 主控 A 发一条真实指令（127.0.0.1）
    st, _ = req(port, "POST", "/input",
                body=json.dumps({"op": "move", "x": 0.5, "y": 0.5}).encode(),
                name="ctl-A")
    check("B2 主控 A 指令被接受（多主控不拦第一步）", st == 200, f"status={st}")
    c1 = controls(port) or {}
    names1 = [str(x) for x in (c1.get("names") or [])]
    check("B3 主控 A 被登记为控制者（名字来自 X-Client-Name）",
          int(c1.get("n", 0)) >= 1 and any("ctl-A" in x for x in names1),
          f"names={names1}")

    # 主控 B 从 127.0.0.2 发指令 —— 冒充「第二个主控端」
    ok_b = True
    try:
        st2, _ = req(port, "POST", "/input",
                     body=json.dumps({"op": "move", "x": 0.4, "y": 0.4}).encode(),
                     src="127.0.0.2", name="ctl-B")
    except Exception as e:
        ok_b, st2 = False, f"{type(e).__name__}: {e}"
    if not ok_b:
        skip("B4/B5 第二个主控端（127.0.0.2 绑定失败）", str(st2))
    else:
        check("B4 第二个主控端同样被接受（两台可同时控制同一台）",
              st2 == 200, f"status={st2}")
        c2 = controls(port) or {}
        names2 = [str(x) for x in (c2.get("names") or [])]
        check("B5 两台主控端是两条独立记录（不是合并成一条）",
              int(c2.get("n", 0)) >= 2
              and any("ctl-A" in x for x in names2)
              and any("ctl-B" in x for x in names2),
              f"n={c2.get('n')} names={names2}")

    # ping/pad_ping 也应算「这条链路活着」（按住不动时靠它续命）
    req(port, "POST", "/input", body=json.dumps({"op": "ping"}).encode())
    c3 = controls(port) or {}
    check("B6 ping 也算控制者存活（按住不动不会掉出列表）",
          int(c3.get("n", 0)) >= 1, f"n={c3.get('n')}")

    check("B7 被控端进程仍存活（多主控没把它弄崩）", proc.poll() is None,
          f"rc={proc.poll()}")


def ttl_checks():
    """TTL：超过 CTRL_TTL 没指令 = 不再算控制（进程内直接验，不睡 90 秒）。"""
    try:
        import agent.agent as A
    except Exception as e:
        skip("B8 控制者 TTL", f"import agent 失败：{e}")
        return
    with A._ctrl_lock:
        A._controllers.clear()
    A.note_controller("10.9.9.9", "old-ctl")
    snap = A.controllers_snapshot()
    ok_add = int(snap.get("n", 0)) == 1
    with A._ctrl_lock:
        A._controllers["10.9.9.9|old-ctl"]["last"] = time.time() - (A.CTRL_TTL + 5)
    snap2 = A.controllers_snapshot()
    check("B8 控制者超过 TTL 自动消失（不留幽灵『有人在控制』）",
          ok_add and int(snap2.get("n", 0)) == 0,
          f"add={snap.get('n')} after_ttl={snap2.get('n')}")
    with A._ctrl_lock:
        A._controllers.clear()


def first_frame_checks():
    """首帧兜底：缓存空 → _small_jpeg=None；兜底必须能当场出图。"""
    try:
        import numpy as np
        import cv2
        import agent.agent as A
    except Exception as e:
        skip("B9 首帧兜底（缺 numpy/cv2）", str(e))
        return
    # 造一帧真图，当作「采集器最后出的那帧」（静止画面就是它）
    img = np.zeros((240, 320, 3), dtype=np.uint8)
    img[:, :160] = (10, 20, 30)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    with A._lock:
        A._frame_jpeg = buf.tobytes()
        A._src_frame = img
        A._frame_seq = 7
    with A._small_lock:
        A._small_cache["map"].clear()
    miss = A._small_jpeg(0.35)
    check("B9 新档位缓存未命中时 _small_jpeg 返回 None（问题现场复现）",
          miss is None, f"miss={type(miss).__name__}")
    got = A._small_jpeg_now(0.35)
    check("B10 兜底当场编出小图（同一帧，不是等下一帧）",
          isinstance(got, (bytes, bytearray)) and bytes(got[:2]) == b"\xff\xd8",
          f"len={0 if not got else len(got)}")
    hit = A._small_jpeg(0.35)
    check("B11 兜底结果写回缓存（后续帧不再重复编码）",
          isinstance(hit, (bytes, bytearray)) and len(hit) == len(got or b""),
          f"hit={0 if not hit else len(hit)}")


def mirror_checks():
    """同步控制的数据通路（不开网络：只看 sender 结构）。"""
    try:
        from gui.input import InputSender
    except Exception as e:
        skip("C1~C4 同步控制镜像", f"import gui.input 失败：{e}")
        return
    own = "http://127.0.0.1:1"
    s = InputSender(own, "tok-a")
    try:
        s.set_mirrors([("http://127.0.0.1:2", "tok-b"),
                       ("http://127.0.0.1:3", "")])
        check("C1 建立 2 个镜像目标", s.mirror_count() == 2,
              f"n={s.mirror_count()}")
        inner = list(s._mirror_senders.values())
        check("C2 镜像自身不带镜像（A→B→A 不成环）",
              all(x.mirror_count() == 0 for x in inner),
              f"inner={[x.mirror_count() for x in inner]}")
        # 幂等：同样入参不该重建对象（否则每次 1.5s 一次 tick 都在掉连接）
        ids = {k: id(v) for k, v in s._mirror_senders.items()}
        s.set_mirrors([("http://127.0.0.1:2", "tok-b"),
                       ("http://127.0.0.1:3", "")])
        ids2 = {k: id(v) for k, v in s._mirror_senders.items()}
        check("C3 重复设置幂等（不会反复重建连接）", ids == ids2,
              f"{len(ids)} vs {len(ids2)}")
        # 自己不能当镜像：否则指令回到自己 → 自我注入回环。
        # ⛔ 这里用**不同写法**（localhost）测：同一个被控端在 hosts.json 里
        #    可能是 127.0.0.1 / localhost / 不带 http:// 三种形式，按字符串
        #    比会漏判，必须按 host:port 判。
        s.set_mirrors([("http://localhost:1", "tok-a"),
                       ("http://127.0.0.1:2", "tok-b")])
        check("C4 自己的地址被剔除（按 host:port 判，localhost 也算自己）",
              s.mirror_count() == 1, f"n={s.mirror_count()}")
        s.set_mirrors([])
        check("C5 关同步后镜像全部回收", s.mirror_count() == 0,
              f"n={s.mirror_count()}")
    finally:
        try:
            s._shutdown()
        except Exception:
            pass


def occ_text_checks():
    """角标文案（纯函数）+ 真控件落字：第二台主控端必须看到"谁在控制"。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from gui.wall import occ_text
    except Exception as e:
        skip("D1~D3 占用角标", f"import gui.wall 失败：{e}")
        return
    check("D1 别人的名字 → 「张三 控制中」",
          occ_text(["ZHANG-PC"], "MY-PC") == "● ZHANG-PC 控制中",
          occ_text(["ZHANG-PC"], "MY-PC"))
    check("D2 只有自己 → 「你正在控制」（不是「你 + 0 人」）",
          occ_text(["MY-PC"], "MY-PC") == "● 你正在控制",
          occ_text(["MY-PC"], "MY-PC"))
    check("D3 自己 + 1 个别人 → 「你 + 1 人控制中」",
          "你 + 1 人" in occ_text(["MY-PC", "OTHER"], "MY-PC"),
          occ_text(["MY-PC", "OTHER"], "MY-PC"))
    check("D4 没人控制 → 空串（不显示角标）", occ_text([], "MY-PC") == "")
    check("D4b 同机两个控制窗 → 「你有 2 个窗口在控制」",
          "2 个窗口" in occ_text(["MY-PC", "MY-PC"], "MY-PC"),
          occ_text(["MY-PC", "MY-PC"], "MY-PC"))

    # 真控件：画面还没来（未连接）时也必须能显示"谁在控制"
    try:
        from PySide6.QtWidgets import QApplication
        from gui.tile import CameraTile
        app = QApplication.instance() or QApplication(sys.argv[:1])
        t = CameraTile()
        t.resize(320, 200)
        t.set_occupancy("● OTHER-PC 控制中")
        check("D5 格子（未连接/无画面）也能显示占用角标",
              t.occupancy() == "● OTHER-PC 控制中", t.occupancy())
        t.set_occupancy("")
        check("D6 角标可清除", t.occupancy() == "")
        t.stop()
        t.deleteLater()
        app.processEvents()
    except Exception as e:
        skip("D5/D6 真控件角标", f"{type(e).__name__}: {e}")


def main():
    static_checks()
    mirror_checks()
    ttl_checks()
    first_frame_checks()
    occ_text_checks()

    port = free_port()
    proc = spawn(port)
    try:
        if not wait_up(port):
            check("B0 被控端起来（/status 可达）", False, f"port={port}")
        else:
            runtime_checks(port, proc)
    finally:
        try:
            proc.terminate()
            proc.wait(8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    print()
    print(f"PASS {len(PASS)} · FAIL {len(FAIL)} · SKIP {len(SKIP)}", flush=True)
    if FAIL:
        for f in FAIL:
            print("  FAIL:", f, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
