# -*- coding: utf-8 -*-
"""连接可见性 + 远程命令行 专项判据（2026-10-12 补，对照 RustDesk）。

补的两块：
  ① 连接可见性：GET /peers（谁在连我）+ POST /peers 踢单路 + 审计日志
  ② 远程命令行：POST /exec（默认关闭，三道门：开关 / 口令 / 不经 shell）

⛔⛔ 铁律照旧：
  * **subprocess 全部换成记录器** —— 只断言"打算怎么调 + 回了什么"，
    绝不在判据里真跑任何命令（这是能在别人机器上执行程序的接口）。
  * 判据必须外部可观测；print 必须 flush=True；
  * 固定 sleep 一律换成"等条件成立 + 超时上限"；
  * 审计日志重定向到临时目录，绝不碰用户真实的 logs/。
"""
import contextlib
import inspect
import io as _io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("CW_NO_AUTOSTART_ASK", "1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT", "1")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def ck(name: str, ok: bool, detail: str = "") -> None:
    PASS.append(name) if ok else FAIL.append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


from PySide6.QtWidgets import QApplication           # noqa: E402

app = QApplication.instance() or QApplication([])    # noqa: E402

import agent.agent as A                              # noqa: E402

# ⛔ 审计日志重定向到临时目录：默认落点是 exe（或项目根）旁边，
#    判据跑一遍会在那儿留一堆假事件，把用户真正的审计记录冲花。
_TMPAUDIT = tempfile.mkdtemp(prefix="cw_audit_")
A._APP_DIR = _TMPAUDIT
_orig_args = A.ARGS

# ============================================================
# 1. 来源 IP 白名单
# ============================================================
print("\n[A] 来源白名单", flush=True)

A.parse_args(["--allow-ips", ""])
ck("不配白名单 = 不限制（别一升级就连不上）",
   A._ip_allowed("1.2.3.4") and A._ip_allowed("192.168.5.5"))

A.parse_args(["--allow-ips", "192.168.1.0/24"])
ck("网段内放行", A._ip_allowed("192.168.1.107"))
ck("网段外拒绝", not A._ip_allowed("192.168.2.7"))
ck("回环永远放行（本机探测/自连不能被自己挡住）", A._ip_allowed("127.0.0.1"))

A.parse_args(["--allow-ips", "192.168.1.0/24, 10.0.0.5; 172.16.0.0/12"])
nets = [str(n) for n in A._ALLOWED_NETS]
ck("逗号/分号都能分隔，三个网段全解析出来", len(A._ALLOWED_NETS) == 3, str(nets))
ck("白名单里单个 IP 生效", A._ip_allowed("10.0.0.5"))
ck("白名单里没写的同段 IP 仍拒绝", not A._ip_allowed("10.0.0.6"))

# ⛔ 非法项必须**提示**（静默忽略 = "我明明限制了"其实是假的），但提示走 stderr，
#    而 smoke 要求子判据 stderr 干净 —— 所以这里捕获它，顺便变成一条正向判据。
_buf = _io.StringIO()
with contextlib.redirect_stderr(_buf):
    A.parse_args(["--allow-ips", "192.168.1.0/33, bad/xx, 192.168.9.0/24"])
ck("非法项被忽略、其余照常生效（不是整条失效）",
   len(A._ALLOWED_NETS) == 1 and A._ip_allowed("192.168.9.1"))
ck("非法白名单项会明确提示（不是静默忽略）",
   _buf.getvalue().count("忽略非法白名单项") == 2, repr(_buf.getvalue()[:80]))

A.parse_args(["--allow-ips", "192.168.1.0/24"])
ck("看不懂的地址：白名单开着时保守拒绝", not A._ip_allowed("not-an-ip"))


# ============================================================
# 2. subprocess 记录器（后面 exec 全靠它）
# ============================================================
print("\n[B] exec 执行体（subprocess 全换记录器，绝不真跑）", flush=True)


class _FakeProc:
    """假进程：communicate 返回预设输出，可按需要第一次就抛 TimeoutExpired。"""

    def __init__(self, rec):
        self.pid = 4242
        self._rec = rec
        self.returncode = rec.rc
        self._n = 0

    def communicate(self, timeout=None):
        self._n += 1
        # ⛔ timeout 是传给 **communicate** 的，不在 Popen 的 kw 里 ——
        #    第一版断言去 Popen.kw 里找，恒为 None，判据假红。
        self._rec.timeouts.append(timeout)
        if self._rec.forever and self._n == 1:
            raise subprocess.TimeoutExpired("cmd", timeout)
        return (self._rec.out, self._rec.err)


class _Rec:
    def __init__(self, rc=0, out=b"", err=b"", forever=False):
        self.rc, self.out, self.err, self.forever = rc, out, err, forever
        self.popens = []      # 每次 Popen 的 (argv, kw)
        self.runs = []        # 每次 run（目前只有 taskkill 用）
        self.timeouts = []    # 每次 communicate 收到的 timeout

    def Popen(self, argv, **kw):
        self.popens.append((list(argv), dict(kw)))
        return _FakeProc(self)

    def run(self, argv, **kw):
        self.runs.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")


_orig_popen, _orig_run = subprocess.Popen, subprocess.run


def with_rec(rec, fn):
    """在记录器下执行 fn（exec_cmd 内部是 `import subprocess as _sp`，
    拿到的是同一个模块对象，所以 patch 对它有效）。"""
    subprocess.Popen, subprocess.run = rec.Popen, rec.run
    try:
        return fn()
    finally:
        subprocess.Popen, subprocess.run = _orig_popen, _orig_run


A.parse_args(["--allow-exec"])

r = _Rec(out="hi\r\n".encode())
out = with_rec(r, lambda: A.exec_cmd({"exe": "ipconfig", "args": ["/all"]}))
ck("exec 模式：argv = [exe] + args",
   r.popens and r.popens[0][0] == ["ipconfig", "/all"], str(r.popens[:1]))
ck("exec 模式：shell 恒为 False（不给解释器，没有 & | > 注入面）",
   r.popens and r.popens[0][1].get("shell") is False)
ck("exec 模式：stdout 原样回传", out.get("stdout") == "hi\r\n", repr(out.get("stdout")))
ck("exec 模式：ok/rc 字段齐全",
   out.get("ok") is True and out.get("rc") == 0 and out.get("shell") == "exec")

r = _Rec(out=b"x")
out = with_rec(r, lambda: A.exec_cmd({"shell": "cmd", "cmd": "dir /b"}))
ck("cmd 模式：argv = cmd.exe /c <命令>",
   r.popens and r.popens[0][0] == ["cmd.exe", "/c", "dir /b"], str(r.popens[:1]))

r = _Rec(out=b"x")
out = with_rec(r, lambda: A.exec_cmd({"shell": "ps", "cmd": "Get-Process"}))
ck("ps 模式：argv 带 -NoProfile -NonInteractive -Command",
   r.popens and r.popens[0][0] == ["powershell.exe", "-NoProfile",
                                   "-NonInteractive", "-Command", "Get-Process"],
   str(r.popens[:1]))
ck("ps 模式：也不经 shell", r.popens and r.popens[0][1].get("shell") is False)

# ---- 参数校验：不合法的一次 Popen 都不许发 ----
for label, op in (("未知 shell", {"shell": "sh", "cmd": "ls"}),
                  ("exec 缺 exe", {"exe": "", "args": []}),
                  ("cmd 是空的", {"shell": "cmd", "cmd": "   "})):
    r = _Rec()
    out = with_rec(r, lambda op=op: A.exec_cmd(op))
    ck(f"{label}：报错且一次 Popen 都没发",
       out.get("ok") is False and r.popens == [], str(out.get("error")))

r = _Rec()
out = with_rec(r, lambda: A.exec_cmd({"exe": "cmd", "args": ["/c", "echo", "1"],
                                      "cwd": r"C:\no_such_dir_zzz"}))
ck("工作目录不存在：报错且不启动进程", out.get("ok") is False and r.popens == [])

# ---- timeout 夹取 ----
r = _Rec()
with_rec(r, lambda: A.exec_cmd({"exe": "x", "timeout": 0}))
ck("timeout=0 被夹到 1（不能真的不等）", r.timeouts == [1], str(r.timeouts))
r = _Rec()
with_rec(r, lambda: A.exec_cmd({"exe": "x", "timeout": 99999}))
ck("timeout=99999 被夹到 300（别让一条命令挂一整天）",
   r.timeouts == [300], str(r.timeouts))
r = _Rec()
with_rec(r, lambda: A.exec_cmd({"exe": "x", "timeout": "abc"}))
ck("timeout 不是数字：回落默认 30，不抛异常", r.timeouts == [30], str(r.timeouts))

# ---- 超时：必须杀进程树，且如实回报 ----
r = _Rec(forever=True, out=b"partial")
out = with_rec(r, lambda: A.exec_cmd({"exe": "x", "timeout": 2}))
ck("超时：timeout=True 且 ok=False", out.get("timeout") is True and out.get("ok") is False)
ck("超时：调用 taskkill 杀**进程树**（/T），不是只杀直接子进程",
   any(a[:1] == ["taskkill"] and "/T" in a for a in r.runs), str(r.runs[:1]))
ck("超时：杀的是自己拉起的那个 pid",
   any("4242" in a for a in r.runs), str(r.runs[:1]))
ck("超时后仍把已收到的输出交回去（partial output 不丢）",
   out.get("stdout") == "partial", repr(out.get("stdout")))

# ---- 输出解码与截断 ----
r = _Rec(out="中文输出".encode("gbk"))
out = with_rec(r, lambda: A.exec_cmd({"exe": "x"}))
ck("GBK 控制台输出能正确解出中文（不是乱码/问号）",
   out.get("stdout") == "中文输出", repr(out.get("stdout")))
r = _Rec(out="x".encode("utf-8") * 10)
out = with_rec(r, lambda: A.exec_cmd({"exe": "x"}))
ck("UTF-8 输出原样解出", out.get("stdout") == "x" * 10)

r = _Rec(out=b"y" * (A.EXEC_MAX_OUT + 1000))
out = with_rec(r, lambda: A.exec_cmd({"exe": "x"}))
ck("超长输出被截断且**明确标记** truncated（不是静默丢）",
   out.get("truncated") is True and len(out.get("stdout", "")) == A.EXEC_MAX_OUT,
   f"len={len(out.get('stdout',''))}")

r = _Rec(rc=1, err=b"boom")
out = with_rec(r, lambda: A.exec_cmd({"exe": "x"}))
ck("命令返回非 0：ok=False 但结果照回（HTTP 仍是 200）",
   out.get("ok") is False and out.get("rc") == 1 and out.get("stderr") == "boom")

# ---- 审计：exec 必须留痕 ----
A.audit_path()
with open(os.path.join(_TMPAUDIT, "connections.log"), "r", encoding="utf-8") as f:
    evs = [json.loads(x).get("event") for x in f]
# 参数不合法的那几次**不该**记（没执行成功就没有执行记录）
ck("每次成功的执行都记进审计日志（可回溯谁跑了什么）",
   evs.count("exec") >= 10, f"exec 事件 {evs.count('exec')} 条")
ck("参数不合法的调用不写执行审计（没跑成就不该留记录）",
   evs.count("exec") <= 11, f"exec 事件 {evs.count('exec')} 条")


# ============================================================
# 3. 连接可见性 / 踢单路
# ============================================================
print("\n[C] 连接可见性与踢单路", flush=True)

A.parse_args([])
snap = A.peers_snapshot()
ck("空态快照字段齐全",
   all(k in snap for k in ("n", "view", "control", "peers", "exec_allowed",
                           "ip_whitelist", "audit")), str(sorted(snap)))
ck("空态：0 路连接", snap["n"] == 0 and snap["peers"] == [])


class _FakeConn:
    def __init__(self):
        self.shutdown_n = 0
        self.close_n = 0

    def shutdown(self, how):
        self.shutdown_n += 1

    def close(self):
        self.close_n += 1


class _FakeHandler:
    """假的连接 handler：唯一目的是看踢人到底有没有真的去关 socket。"""

    def __init__(self):
        self.connection = _FakeConn()
        self.close_connection = False
        self._cw_kicked = False


_KEYGEN = iter(range(900001, 999999))


def _mk_peer(kind="view", fps=8, scale=0.5, peer="192.168.1.109"):
    # ⛔ 别用 id(object())：临时对象一创建就被回收，下一个 object() 会**复用同一个
    #    地址** —— 两路连接的 key 撞车，第二路把第一路覆盖掉，n 永远是 1。
    #    判据里拿单调递增的整数当 key 就行（真实场景是 id(handler)，语义相同）。
    key = next(_KEYGEN)
    h = _FakeHandler()
    cid = A._conn_register(key, {"fps": fps, "scale": scale, "kind": kind,
                                 "peer": peer, "at": time.time()})
    A._stream_conns[key] = h
    return key, cid, h


k1, id1, h1 = _mk_peer(kind="view")
k2, id2, h2 = _mk_peer(kind="control", fps=60, scale=1.0, peer="192.168.1.102")

snap = A.peers_snapshot()
ck("两路登记后 n=2，控制/观看各 1",
   snap["n"] == 2 and snap["control"] == 1 and snap["view"] == 1, str(snap["n"]))
ck("快照里带着来源 IP（这才叫「谁在连我」）",
   {p["peer"] for p in snap["peers"]} == {"192.168.1.109", "192.168.1.102"})
ck("连接号 id 单调且互不相同（不是内存地址）",
   [p["id"] for p in snap["peers"]] == sorted({id1, id2}))

ok = A.kick_peer(id1)
ck("踢人：返回 True", ok is True)
ck("踢人：真的去关了底层 socket（shutdown + close）",
   h1.connection.shutdown_n == 1 and h1.connection.close_n == 1,
   f"shutdown={h1.connection.shutdown_n} close={h1.connection.close_n}")
ck("踢人：置位 close_connection（让框架别再接着处理）",
   h1.close_connection is True)
ck("踢人：标记 _cw_kicked（审计能分清「被踢」和「自己断」）",
   h1._cw_kicked is True)
ck("⛔ 只掐指定的那一路：另一路完全没被碰",
   h2.connection.shutdown_n == 0 and h2.connection.close_n == 0
   and h2.close_connection is False)

ck("踢不存在的 id：返回 False", A.kick_peer(999999) is False)

# 踢完之后清理（模拟对端线程收到关闭后走 finally 注销）
with A._stream_lock:
    A._stream_clients.pop(k1, None)
    A._stream_conns.pop(k1, None)
snap = A.peers_snapshot()
ck("对端注销后只剩 1 路", snap["n"] == 1 and snap["peers"][0]["id"] == id2)

n = A.kick_all_peers()
ck("全部踢掉：返回实际处理的路数", n == 1, f"kicked={n}")
ck("全部踢掉：剩下那一路的 socket 也被关了", h2.connection.shutdown_n == 1)
# ⛔ 注册表不是 kick 自己清的：kick 只负责叫醒对端，注销由连接线程走 finally 完成。
#    这里模拟对端收到关闭后的收尾，验证"都注销完就归零"。
with A._stream_lock:
    A._stream_clients.clear()
    A._stream_conns.clear()
ck("对端都注销完：连接数归零", A.peers_snapshot()["n"] == 0)

with open(os.path.join(_TMPAUDIT, "connections.log"), "r", encoding="utf-8") as f:
    evs = [json.loads(x).get("event") for x in f]
ck("踢人动作记进审计（kick 事件）", "kick" in evs, f"{evs.count('kick')} 条")


# ============================================================
# 4. HTTP 层端到端（真 Handler + 真 Server，不起采集线程）
# ============================================================
print("\n[D] HTTP 端点（真 Handler / 真 Server）", flush=True)

A.parse_args(["--port", "0", "--fps", "8"])
# ⛔ HTTP 访问日志默认打 stderr，smoke 要求子判据 stderr 干净 —— 就地关掉
#    （只影响这个测试进程；别改生产代码里的 log_message，那是排障用的）。
A.Handler.log_message = lambda self, *a, **k: None
srv = A.AgentHTTPServer(("127.0.0.1", 0), A.Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(path, timeout=5):
    try:
        with opener.open(f"http://127.0.0.1:{PORT}{path}", timeout=timeout) as f:
            return f.status, json.loads(f.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _post(path, obj, timeout=5):
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=json.dumps(obj).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(req, timeout=timeout) as f:
            return f.status, json.loads(f.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


code, body = _get("/peers")
ck("GET /peers：200 且结构完整", code == 200 and "peers" in body, str(code))
ck("GET /peers：如实报出 exec 是否允许（默认关闭）",
   body.get("exec_allowed") is False)

code, body = _post("/exec", {"exe": "cmd", "args": ["/c", "echo", "x"]})
ck("⛔ exec 默认关闭：403 + 明确提示（口令都没到就拦住）",
   code == 403 and "未开启" in str(body.get("error", "")), str(code))

rc = _Rec()
code, body = with_rec(rc, lambda: _post(
    "/exec", {"exe": "cmd", "args": ["/c", "echo", "x"]}))
ck("⛔ exec 默认关闭：一次 Popen 都没发（不是「执行完再报错」）",
   rc.popens == [] and rc.runs == [])

with open(os.path.join(_TMPAUDIT, "connections.log"), "r", encoding="utf-8") as f:
    evs = [json.loads(x).get("event") for x in f]
ck("exec 被拒也记审计（想跑但没跑成的更要记）", "exec_denied" in evs)

# 开启 exec 之后
A.parse_args(["--port", "0", "--fps", "8", "--allow-exec"])
rc = _Rec(out=b"ok-from-agent")
code, body = with_rec(rc, lambda: _post("/exec", {"exe": "cmd", "args": ["/c", "echo", "hi"]}))
ck("开了开关：200 且拿到 stdout", code == 200 and body.get("stdout") == "ok-from-agent",
   str(code))
ck("开了开关：确实调用了 Popen", len(rc.popens) == 1, str(len(rc.popens)))

# 口令门
A.parse_args(["--port", "0", "--fps", "8", "--allow-exec", "--token", "pw123"])
rc = _Rec(out=b"x")
code, body = with_rec(rc, lambda: _post("/exec", {"exe": "cmd"}))
ck("⛔ 设了口令不带 token：403 且不执行", code == 403 and rc.popens == [], str(code))
rc = _Rec(out=b"x")
code, body = with_rec(rc, lambda: _post("/exec", {"exe": "cmd", "token": "wrong"}))
ck("⛔ 口令错误：403 且不执行", code == 403 and rc.popens == [], str(code))
rc = _Rec(out=b"pwed")
code, body = with_rec(rc, lambda: _post("/exec", {"exe": "cmd", "token": "pw123"}))
ck("口令正确：200 且执行", code == 200 and body.get("stdout") == "pwed", str(code))

code, body = _get("/peers")
ck("⛔ GET /peers 无 token：403（连接清单本身也是信息）", code == 403, str(code))
code, body = _get("/peers?token=pw123")
ck("GET /peers 带对 token：200", code == 200 and "peers" in body, str(code))
code, body = _post("/peers", {"op": "kick", "id": 1})
ck("⛔ 踢人无 token：403", code == 403, str(code))
code, body = _post("/peers", {"op": "kick", "id": 777, "token": "pw123"})
ck("踢不存在的 id：ok=False + 明确原因（不是假装成功）",
   body.get("ok") is False and "没有这一路" in str(body.get("error", "")))
code, body = _post("/peers", {"op": "nonsense", "token": "pw123"})
ck("未知 op：按 kick 处理且不崩", code == 200, str(code))

# 白名单在**接入层**生效（这段是踩过坑的地方：写成 Handler 的方法就是假开关）
A.parse_args(["--port", "0", "--fps", "8", "--allow-ips", "10.0.0.0/8"])
ck("⛔⛔ verify_request 必须在 **Server 类**上（写在 Handler 里永远不会被调用）",
   "verify_request" in A.AgentHTTPServer.__dict__
   and "verify_request" not in A.Handler.__dict__)
ck("白名单生效时 /peers 如实报 ip_whitelist=True",
   _get("/peers")[1].get("ip_whitelist") is True)

srv.shutdown()
srv.server_close()


# ============================================================
# 5. 被控端面板接线（GUI 侧）
# ============================================================
print("\n[E] 被控端面板接线", flush=True)

import gui.agent_app as AA                                     # noqa: E402

cfg = AA.load_cfg()
ck("配置里三个新键都有默认值",
   "allow_exec" in cfg and "no_audit" in cfg and "allow_ips" in cfg, str(sorted(cfg)))
ck("⛔ 默认：远程命令行关、白名单空、审计开",
   cfg.get("allow_exec") is False and cfg.get("allow_ips") == ""
   and cfg.get("no_audit") is False,
   f"exec={cfg.get('allow_exec')} ips={cfg.get('allow_ips')!r} no_audit={cfg.get('no_audit')}")

W = AA.AgentWindow
ck("面板：连接与安全分组已挂上（构造/刷新/踢人三个方法都在）",
   all(hasattr(W, m) for m in ("_build_peers_box", "_refresh_peers",
                               "_kick_sel", "_kick_all")))

# argv 拼装：用 spy 抓 parse_args 收到的参数（不起真服务）
_orig_parse, _orig_start = A.parse_args, A.start_agent
seen = {}


def _spy_parse(argv=None):
    seen["argv"] = list(argv or [])
    return _orig_parse(argv)


A.parse_args = _spy_parse
A.start_agent = lambda *a, **k: None
try:
    AA.start_agent_proc(dict(cfg, allow_exec=True, no_audit=False,
                             allow_ips="192.168.1.0/24"))
    argv = seen.get("argv") or []
    ck("面板勾了「允许远程命令行」-> argv 里真有 --allow-exec",
       "--allow-exec" in argv, str([a for a in argv if "exec" in a]))
    ck("白名单进了 argv 且值原样带过去",
       "--allow-ips" in argv and argv[argv.index("--allow-ips") + 1] == "192.168.1.0/24")
    ck("审计开着时**不**带 --no-audit", "--no-audit" not in argv)

    AA.start_agent_proc(dict(cfg, allow_exec=False, no_audit=True, allow_ips=""))
    argv = seen.get("argv") or []
    ck("默认配置下三个开关都不进 argv（默认=全关，除了审计）",
       "--allow-exec" not in argv and "--allow-ips" not in argv
       and "--no-audit" in argv)
finally:
    A.parse_args = _orig_parse
    A.start_agent = _orig_start

# ⛔⛔ 静默版 gui/agent_quiet.py 曾经**自己抄了一份** argv 拼装（少了 inject-backend，
#    更没有安全三件套）—— 结果"面板勾了允许远程命令行"在普通版生效、在静默版永远
#    不生效，而静默版恰恰是开机自启长期在跑的那个形态。用 AST 盯住这份重复。
import ast                                                   # noqa: E402

_src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "gui", "agent_quiet.py"), encoding="utf-8").read()
_tree = ast.parse(_src)
_calls, _lits = set(), []
for _n in ast.walk(_tree):
    if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Name):
        _calls.add(_n.func.id)
    if isinstance(_n, ast.Constant) and isinstance(_n.value, str):
        _lits.append(_n.value)
ck("静默版走 build_argv（不是自己拼一份）", "build_argv" in _calls)
ck("静默版里不再残留 --xxx 的字面量参数（拼装只剩一个入口）",
   not any(x.startswith("--") for x in _lits),
   str([x for x in _lits if x.startswith("--")]))
ck("build_argv 带齐安全三件套（exec / 白名单 / 审计）",
   all(k in inspect.getsource(AA.build_argv)
       for k in ("--allow-exec", "--allow-ips", "--no-audit")))

# 收尾：还原 ARGS，清掉临时审计目录
A.ARGS = _orig_args
A._APP_DIR = None
try:
    import shutil
    shutil.rmtree(_TMPAUDIT, ignore_errors=True)
except Exception:
    pass

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
sys.exit(0 if not FAIL else 1)
