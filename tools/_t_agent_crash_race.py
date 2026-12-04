"""被控端「自己断 + 自己退出」判据（2026-12-04 生产事故回归锁）。

=== 事故现场（真凭实据，不是推测）===
· Windows 事件日志 Application Error：
    ControlWallHost.exe 2026.12.4.937
    错误模块 _ctypes.pyd / 异常代码 0xc0000005 / 进程 0x4a3c(=19004)
· 进程启动 09:48:51，猝死于 11:07:13，期间审计日志：
    stream_open 916 条 / stream_close 642 条 —— **漏 274 条**
    最后 21 次全是「只开不关」
· 同一时段主控端（192.168.1.107）的墙格子每 3~4 秒重连一次（约 17 次/分钟）

=== 两条根因 ===
① **采集器生命周期竞态**（→ 进程猝死，0xc0000005）：
   `_rebuild_capture()` 跑在独立 daemon 线程里，执行 `old.release()` 与
   `_cam = cam`；采集线程同一时刻可能在 `_cam.grab()`。dxcam 底下是
   comtypes/ctypes 持有的 D3D11/DXGI 指针 —— 对方 release 后继续 grab 就是
   访问已释放的 COM 对象，在 ctypes 内部直接 AV。AV 不是 Exception，
   try/except 抓不到，被控端又没装 faulthandler → 一行栈都没有。

② **重建线程卡死 → 采集永久不产帧 → 流 handler 孤儿化**（→ 自己断）：
   `dxcam.create()` 在 DXGI 半死时永久阻塞，`_rebuilding` 卡在 True，
   之后所有重建请求被 `if _rebuilding: return` 挡掉，`_cam` 永远 None。
   `_frame_jpeg` 一直是空 → 每个 /stream 连接**一个字节都写不出去**，
   write 超时永不触发 → 线程永远不退出、`_stream_clients` 不注销。
   主控端 3s 收不到帧就重连，于是每 3~4 秒断一次、每次漏一个线程。

=== 本判据验什么 ===
A. 静态结构锁（AV 是概率性的，靠 AST 盯死"取帧/摘旧/挂新"是否在同一把锁内）
B. 黑匣子：真崩溃必须留下 build 横幅 + 线程栈（否则下次还是靠猜）
C. 看门狗：伪造"重建卡死 10 秒"状态，`_abort_stuck_rebuild()` 必须作废它并降级 GDI
D. 流孤儿：采集完全不产帧时，一个不读不关的连接必须在 idle 窗口内被服务端回收
   （⛔ 这条是本判据的核心：修复前该线程永不退出，threads 只增不减）

⛔ 判据铁律：D 必须「不 close 本地 socket」—— close 会发 FIN，服务端立刻知道，
   修复前也能过（假绿）。这里靠 CW_TEST_NO_CAPTURE=1 造出真实的"零帧"现场。
"""
import ast
import os
import socket
import subprocess
import sys
import tempfile
import time

os.environ.setdefault("NO_PROXY", "*")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_AGENT = os.path.join(_ROOT, "agent", "agent.py")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


# ------------------------------------------------------------------ A. AST
def _walk_with_lock(node, lock="_cam_lock", in_lock=False):
    """产出 (子节点, 是否位于 with <lock> 内)。"""
    if isinstance(node, ast.With):
        for it in node.items:
            ctx = it.context_expr
            if isinstance(ctx, ast.Name) and ctx.id == lock:
                in_lock = True
    yield node, in_lock
    for ch in ast.iter_child_nodes(node):
        yield from _walk_with_lock(ch, lock, in_lock)


def _func(tree, name):
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return n
    return None


def _find(pattern, *a, **kw):
    pass


def test_static_locks():
    tree = ast.parse(open(_AGENT, encoding="utf-8").read())

    # A1/A2：所有 .grab() 调用都必须在 with _cam_lock 内
    for fn_name in ("_grab_jpeg", "_grab"):
        fn = _func(tree, fn_name)
        if fn is None:
            check(f"A1 {fn_name} 存在", False, "函数没找到")
            continue
        grabs, locked = 0, 0
        for node, in_lock in _walk_with_lock(fn):
            # ⛔ 只认 `_cam.grab()`；`ImageGrab.grab()` 是 GDI 兜底路径，
            #    跟 dxcam 的 COM 生命周期无关，混进来会让判据假红。
            if isinstance(node, ast.Call) and \
                    isinstance(node.func, ast.Attribute) and \
                    node.func.attr == "grab" and \
                    isinstance(node.func.value, ast.Name) and \
                    node.func.value.id == "_cam":
                grabs += 1
                if in_lock:
                    locked += 1
        check(f"A {fn_name} 里 {grabs} 处 _cam.grab() 全在 _cam_lock 内",
              grabs > 0 and locked == grabs,
              f"locked={locked}/{grabs}")

    # A3：三条「摘相机」路径的 _cam 赋值都必须入锁
    for fn_name in ("_rebuild_capture", "_abort_stuck_rebuild",
                    "_try_upgrade_dxgi"):
        fn = _func(tree, fn_name)
        if fn is None:
            check(f"A {fn_name} 存在", False, "函数没找到")
            continue
        assigns, safe = 0, 0
        for node, in_lock in _walk_with_lock(fn):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id == "_cam":
                        assigns += 1
                        if in_lock:
                            safe += 1
        check(f"A {fn_name} 里 _cam 赋值全在 _cam_lock 内",
              assigns >= 1 and safe == assigns, f"locked={safe}/{assigns}")

    # A3b：所有 _drop_encoder 调用必须在 with _enc_lock 内（含 A3b 的锁序要求）
    drops, locked_d = 0, 0
    for node, in_lock in _walk_with_lock(tree, lock="_enc_lock"):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "_drop_encoder":
            drops += 1
            if in_lock:
                locked_d += 1
    check("A 所有 _drop_encoder() 都在 _enc_lock 内（锁序 enc→cam）",
          drops >= 3 and locked_d == drops, f"locked={locked_d}/{drops}")

    # A3c：_h264_feed 建编码器必须在 _cam_lock 内（编码器持有相机设备裸指针）
    fn = _func(tree, "_h264_feed")
    made, made_locked = 0, 0
    for node, in_lock in _walk_with_lock(fn):
        if isinstance(node, ast.Call) and \
                isinstance(node.func, ast.Attribute) and \
                node.func.attr == "H264Host":
            made += 1
            if in_lock:
                made_locked += 1
    check("A _h264_feed 建 H264Host 在 _cam_lock 内",
          made >= 1 and made_locked == made, f"locked={made_locked}/{made}")

    # A4：必须核对代次（防止卡死线程事后把半死相机挂回去）
    src = ast.get_source_segment(open(_AGENT, encoding="utf-8").read(),
                                 _func(tree, "_rebuild_capture")) or ""
    check("A 重建有代次核对（epoch != _cam_epoch）", "epoch != _cam_epoch" in src)

    # A5：采集循环必须调看门狗
    fn = _func(tree, "_capture_loop")
    calls = {n.func.id for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    check("A _capture_loop 调用了 _abort_stuck_rebuild()",
          "_abort_stuck_rebuild" in calls)

    # A6：流循环必须有 last_io 绝对期限
    fn = _func(tree, "_stream")
    src = ast.get_source_segment(open(_AGENT, encoding="utf-8").read(), fn) or ""
    check("A _stream 有 last_io 静默期限判据",
          "last_io > STREAM_IDLE_SEC" in src)

    # A7：黑匣子必须真的在模块级装上（不是定义了没调用）
    top_calls = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            f = stmt.value.func
            if isinstance(f, ast.Name):
                top_calls.add(f.id)
    check("A 模块级调用 _install_crash_log()", "_install_crash_log" in top_calls)


# ------------------------------------------------------------------ B. 黑匣子
def test_blackbox():
    log = os.path.join(tempfile.gettempdir(), f"cw_crash_{os.getpid()}.log")
    try:
        os.remove(log)
    except OSError:
        pass
    code = (
        "import sys, os\n"
        f"sys.path.insert(0, {_ROOT!r})\n"
        "import agent.agent\n"          # 装黑匣子
        "import ctypes\n"
        # 故意制造访问冲突（和事故同一类：ctypes 里 AV）
        "ctypes.cast(1, ctypes.POINTER(ctypes.c_int))[0] = 1\n"
    )
    env = dict(os.environ)
    env["CW_CRASH_LOG"] = log
    env["NO_PROXY"] = "*"
    p = subprocess.run([sys.executable, "-c", code], env=env,
                       capture_output=True, timeout=180)
    txt = ""
    try:
        txt = open(log, encoding="utf-8", errors="replace").read()
    except OSError:
        pass
    check("B 崩溃日志文件已生成", os.path.exists(log))
    check("B 有会话 build 横幅", "ControlWall agent build" in txt,
          (txt.splitlines()[:2] or [""])[0][:80])
    check("B 有线程栈（Current thread / Thread 0x）",
          ("Current thread" in txt) or ("Thread 0x" in txt))
    check("B 抓到 access violation 且能定位到 Python 帧",
          ("access violation" in txt) and ('File "' in txt),
          [ln for ln in txt.splitlines() if "File " in ln][:1])
    check("B 进程确实异常退出（rc!=0）", p.returncode != 0,
          f"rc={p.returncode}")
    try:
        os.remove(log)
    except OSError:
        pass


# ------------------------------------------------------------------ C. 看门狗
def test_watchdog():
    os.environ["CW_CRASH_LOG"] = os.path.join(
        tempfile.gettempdir(), f"cw_crash_wd_{os.getpid()}.log")
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    import agent.agent as A                     # noqa: E402

    class _FakeCam:
        released = False

        def grab(self):
            return None

        def release(self):
            _FakeCam.released = True

    A._cam = _FakeCam()
    A._backend = "dxgi"
    A._rebuilding = True
    A._rebuild_started_at = time.time() - (A.REBUILD_HANG_SEC + 5)
    epoch0 = A._cam_epoch
    A._abort_stuck_rebuild()
    check("C 看门狗解除 _rebuilding", A._rebuilding is False)
    check("C 看门狗降级到 GDI", A._backend == "gdi", A._backend)
    check("C 看门狗摘掉旧相机", A._cam is None)
    check("C 代次已作废（卡死线程无法再挂回）", A._cam_epoch == epoch0 + 1)
    time.sleep(0.4)
    check("C 旧相机被异步释放", _FakeCam.released)


# ------------------------------------------------------------------ D. 流孤儿
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_stream_orphan():
    import http.client
    import json

    def threads(port):
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c.request("GET", "/status")
            d = json.loads(c.getresponse().read().decode())
            c.close()
            return int(d.get("threads", -1))
        except Exception:
            return -1

    idle = 3.0
    port = free_port()
    env = dict(os.environ)
    env.update({"NO_PROXY": "*", "CW_TEST_NO_CAPTURE": "1",
                "CW_STREAM_IDLE_SEC": str(idle),
                "CW_HTTP_IDLE_SEC": "30"})
    log = os.path.join(tempfile.gettempdir(), f"cw_crash_so_{os.getpid()}.log")
    env["CW_CRASH_LOG"] = log
    proc = subprocess.Popen(
        [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
         "--port", str(port), "--no-pad", "--no-discovery",
         "--backend", "gdi", "--fps", "5", "--active-fps", "5"],
        cwd=_ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        base = -1
        for _ in range(120):
            base = threads(port)
            if base > 0:
                break
            time.sleep(0.4)
        check("D agent 起来了（/status 有 threads）", base > 0, f"base={base}")

        # 连一条流：不读、不关（照真实客户端"abort 后不发 FIN"的样子）
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(b"GET /stream?fps=15&scale=0.35 HTTP/1.1\r\n"
                  b"Host: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")
        # ⛔ 必须先把响应头读掉：服务端发完 200+headers 才进推送循环，
        #    不读头会立刻 recv 到 header，误判成"被关掉了"（初版踩过）。
        head = b""
        s.settimeout(5)
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            if not chunk:
                break
            head += chunk
        check("D 已收到 200 响应头", head.startswith(b"HTTP/1.1 200"),
              head[:24].decode("latin1", "replace"))
        s.settimeout(idle * 2 + 4)
        got = b""
        t0 = time.time()
        try:
            got = s.recv(65536)
        except socket.timeout:
            got = b"<timeout>"
        dt = time.time() - t0
        check("D 零帧连接被服务端主动关闭（recv 返回空）",
              got == b"", f"recv={got[:40]!r} 用时 {dt:.1f}s")
        check("D 关闭发生在 idle 窗口附近（不是立刻就断）",
              dt >= idle * 0.5, f"{dt:.1f}s / idle={idle}s")
        try:
            s.close()
        except OSError:
            pass

        time.sleep(1.5)
        after = threads(port)
        check("D 处理后线程数回落（无孤儿堆积）",
              after > 0 and after <= base + 3, f"base={base} after={after}")
        check("D agent 仍存活", proc.poll() is None, f"rc={proc.poll()}")
    finally:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        try:
            os.remove(log)
        except OSError:
            pass


def test_cam_race():
    """E. 确定性竞态检测：release 之后绝不允许再 grab。

    AV 本身是概率性的，不能靠"跑一次没崩"当判据。这里用假相机把窗口放大：
      · grab() 先睡 1ms 再看 alive —— 模拟 dxcam 抓屏这段真实耗时
      · release() 睡 5ms —— 模拟 COM 释放
      修复前：采集线程可能拿着旧引用在这 1ms 里醒来 → grab-after-release
      修复后：grab 与"摘旧"共用 _cam_lock，摘旧必须等在飞的那次 grab 退出去
    判据是**外部可观测的违规计数**，与调度顺序无关。
    """
    import threading
    import types

    os.environ["CW_CRASH_LOG"] = os.path.join(
        tempfile.gettempdir(), f"cw_crash_race_{os.getpid()}.log")
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    import agent.agent as A                       # noqa: E402
    import numpy as _np                           # noqa: E402

    A.ARGS = A.AP.parse_args(["--port", "0", "--no-pad", "--no-discovery",
                              "--backend", "dxgi", "--fps", "5"])
    violations = []

    class FakeCam:
        is_capturing = False

        def __init__(self):
            self.alive = True

        def grab(self):
            time.sleep(0.001)        # 模拟真抓屏耗时 → 放大竞态窗口
            if not self.alive:
                violations.append("grab-after-release")
                raise RuntimeError("grab after release")
            return _np.zeros((32, 32, 3), dtype=_np.uint8)

        def release(self):
            self.alive = False
            time.sleep(0.005)        # 模拟 COM 释放耗时

    A._cam = FakeCam()
    A._backend = "dxgi"
    A._rebuilding = False
    A._rebuild_started_at = 0.0

    mod = types.ModuleType("dxcam")
    mod.create = lambda **kw: FakeCam()
    _saved = sys.modules.get("dxcam")
    sys.modules["dxcam"] = mod

    stop = threading.Event()

    def grabber():
        while not stop.is_set():
            try:
                A._grab_jpeg(True)
            except RuntimeError as e:
                if "grab after release" not in str(e):
                    violations.append(f"grab raised {e}")
            except Exception:
                pass

    t = threading.Thread(target=grabber, daemon=True)
    t.start()
    try:
        for i in range(60):
            A._last_rebuild_at = 0.0
            A._recov_attempts = 0
            A._recov_window_start = 0.0
            A._rebuild_capture(f"race-{i}")
            time.sleep(0.002)
    finally:
        stop.set()
        t.join(timeout=5)
        if _saved is not None:
            sys.modules["dxcam"] = _saved
        else:
            sys.modules.pop("dxcam", None)
    check("E 并发 grab/rebuild 零次 grab-after-release",
          not violations, f"违规 {len(violations)} 次")


def main():
    print("=== 被控端「自己断 / 自己退出」判据 ===", flush=True)
    print("\n[A] 静态结构锁（AV 竞态）", flush=True)
    test_static_locks()
    print("\n[B] 黑匣子（真崩溃必须留栈）", flush=True)
    test_blackbox()
    print("\n[C] 重建卡死看门狗", flush=True)
    test_watchdog()
    print("\n[D] 流孤儿回收（零帧现场）", flush=True)
    test_stream_orphan()
    print("\n[E] 并发 grab/rebuild 竞态", flush=True)
    test_cam_race()
    print(f"\n=== 结果：{len(PASS)} pass / {len(FAIL)} fail ===", flush=True)
    if FAIL:
        for f in FAIL:
            print(f"  FAILED: {f}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
