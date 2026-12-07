"""手机网页控制端判据（2026-12-07）。

用户诉求（原话）：「我在局域网手机上也想控制被控端 是用网页吗」

事实：被控端原来**没有任何网页界面** —— 手机浏览器只能打开 /stream 看到
MJPEG 画面，一个操作都发不出去（没有 JS 把触摸变成 /input）。

本次加了内嵌单页（agent/mobile_web.py + GET /m），判据要证明的是三件事：

  A. 这一页在**没有外网**的现场也能用（零外部资源），而且它只发 /input
     —— 网页里绝不许出现第二套注入逻辑，也不许碰 /exec /power 这些危险端点。

  B. 「网页发的 op / 键名」必须和服务端真正认的完全一致。
     这是本次实测踩出来的两个真 BUG 的判据化：
       · 客户端名写成「iPhone-网页」→ HTTP 头只允许 latin-1 → fetch 直接抛
         TypeError → 手机上点了完全没反应（A6）；
       · 口令错时服务端回 **400** 不是 403 → 只认 403 就永远不弹口令框（A10）。

  C. 真 agent 上跑通：页面可访问、POST 真能落到同一条 handle_input 链路、
     并且 /status.controls 里能看到「iPhone-Web 在控制」（这就顺带证明手机
     也会出现在墙的「谁在控制」角标上）。

⛔ 反恒真：B 段先读一次「发指令前 n=0」，再发再读；A4/A5 用**服务端真源码**
   的 kind 集合和**真 _resolve_key** 比对，不是抄一份映射表对抄。
   反向验证：把 /m 路由注释掉 → B1/B2 立刻 FAIL；把 `!r.ok` 改回
   `r.status===403` → A10 FAIL。
"""
import ast
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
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


def req(port, method, path, body=None, name="", timeout=4):
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        h = {}
        if body is not None:
            h["Content-Type"] = "application/json"
        if name:
            h["X-Client-Name"] = name
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read(40000)
    finally:
        c.close()


def wait_up(port, deadline_s=50):
    dl = time.time() + deadline_s
    while time.time() < dl:
        try:
            if req(port, "GET", "/status", timeout=2)[0] in (200, 403):
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def spawn(port, token=""):
    args = [sys.executable, os.path.join(_ROOT, "agent", "agent.py"),
            "--port", str(port), "--no-pad", "--no-discovery",
            "--backend", "auto", "--fps", "4", "--active-fps", "4"]
    if token:
        args += ["--token", token]
    env = dict(os.environ)
    env["CW_ALLOW_MULTI_AGENT"] = "1"
    env["CW_CRASH_LOG"] = os.path.join(_ROOT, "tools", "_t_mobile_crash.log")
    return subprocess.Popen(args, cwd=_ROOT, env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def stop(proc):
    try:
        proc.terminate()
        proc.wait(8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ------------------------------------------------------------- A 静态（离线也能跑）
def _page() -> str:
    sys.path.insert(0, os.path.join(_ROOT, "agent"))
    import importlib
    m = importlib.import_module("mobile_web")
    importlib.reload(m)
    return m.render_html().decode("utf-8")


def _agent_src() -> str:
    return open(os.path.join(_ROOT, "agent", "agent.py"), encoding="utf-8").read()


def _op_kinds(src: str) -> set:
    """服务端**真正认**的 op 名：扫 _apply_with 与 handle_input 里的 kind 常量。

    ⛔ 不抄一份手写清单：清单会和代码漂移（这正是「网页发了个服务端不认的
       op」的根源）。这里直接读 AST。
    """
    tree = ast.parse(src)
    kinds = set()

    def take(fn_name):
        fns = [n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == fn_name]
        for fn in fns:
            for node in ast.walk(fn):
                if isinstance(node, ast.Compare) and \
                        isinstance(node.left, ast.Name) and node.left.id == "kind":
                    for op, comp in zip(node.ops, node.comparators):
                        if isinstance(op, (ast.Eq, ast.In)):
                            vals = comp.elts if isinstance(
                                comp, (ast.Tuple, ast.List)) else [comp]
                            for v in vals:
                                if isinstance(v, ast.Constant) and \
                                        isinstance(v.value, str):
                                    kinds.add(v.value)

    take("_apply_with")
    take("handle_input")
    return kinds


def static_checks():
    page = _page()
    src = _agent_src()

    # A1 是一整页
    check("A1 页面是完整 HTML（doctype + viewport，手机才不会缩放成一团）",
          page.lstrip().startswith("<!doctype html>")
          and 'name="viewport"' in page and 'id="stage"' in page,
          f"{len(page)} 字符")

    # A2 零外部资源 —— 现场常常没有外网
    ext = re.findall(r'(?:src|href)\s*=\s*["\'](https?://[^"\']+|//[^"\']+)', page)
    check("A2 零外部资源（无外网现场也不白屏）", not ext, f"外链={ext[:3]}")

    # A3 只发 /input，绝不碰危险端点
    danger = [p for p in ("/exec", "/power", "/update", "/config", "/file", "/macro")
              if p in page]
    check("A3 页面只走 /input（不碰 exec/power/update/config/file/macro）",
          ("/input" in page) and not danger, f"危险端点={danger}")

    # A4 op 同源锁
    used = set(re.findall(r"op\s*:\s*'([A-Za-z_]+)'", page))
    kinds = _op_kinds(src)
    unknown = sorted(used - kinds)
    check("A4 网页用到的 op 全部是服务端认的（逐个数，允许多不许少）",
          used and not unknown,
          f"网页={sorted(used)} 服务端少这些={unknown}")

    # A5 键名同源锁：真跑 _resolve_key，不抄映射表
    keys = set()
    for m in re.findall(r'data-k="([^"]+)"', page):
        for k in m.split("+"):
            keys.add(k.strip())
    ok_keys = dict()
    if keys:
        code = (
            "import sys,json;"
            f"sys.path.insert(0,{os.path.join(_ROOT, 'agent')!r});"
            "import agent as A;"
            f"ks={sorted(keys)!r};"
            "out={}\n"
            "for k in ks:\n"
            "    try: A._resolve_key(k); out[k]=True\n"
            "    except Exception as e: out[k]=str(e)\n"
            "print(json.dumps(out,ensure_ascii=False))"
        )
        try:
            r = subprocess.run([sys.executable, "-c", code], cwd=_ROOT,
                               capture_output=True, timeout=90)
            # ⛔ 不能直接 json.loads(stdout)：agent 模块一 import 就打一行
            #    crashlog 横幅（stdout），把 JSON 顶掉了 —— 判据会变成
            #    "__err__" 这种看不出所以然的假红。取最后一个 JSON 行。
            lines = [x.strip() for x in
                     r.stdout.decode("utf-8", "replace").splitlines()
                     if x.strip().startswith("{")]
            ok_keys = json.loads(lines[-1]) if lines else {
                "__err__": (r.stderr.decode("utf-8", "replace") or "no output")[-300:]}
        except Exception as e:
            ok_keys = {"__err__": str(e)}
    bad = [k for k, v in ok_keys.items() if v is not True]
    check("A5 手机键盘上的每个键名服务端都认（真调 _resolve_key 验的）",
          bool(keys) and not bad, f"键={sorted(keys)} 不认={bad}")

    # A6 客户端名必须纯 ASCII（HTTP 头只允许 latin-1）
    m = re.search(r"return\s+n\+'([^']*)'", page)
    suffix = m.group(1) if m else ""
    try:
        suffix.encode("ascii")
        ascii_ok = True
    except UnicodeEncodeError:
        ascii_ok = False
    check("A6 X-Client-Name 是纯 ASCII（中文名会让 fetch 直接抛 TypeError）",
          ascii_ok and "X-Client-Name" in page, f"后缀={suffix!r}")

    # A7 服务端路由
    check("A7 服务端有 /m 路由且吐内嵌页（含双路导入，GUI/打包两种加载都活）",
          '"/m"' in src and "_mobile_page()" in src
          and "from . import mobile_web" in src
          and "import mobile_web" in src)

    # A8 可发现性：/status 里报手机入口
    check("A8 /status 报出手机入口字段 mobile（墙/面板能直接显示）",
          '"mobile": "/m"' in src)

    # A9 手机浏览器缓存
    check("A9 页面带 no-store（微信/UC 内核缓存极凶，否则改了还是老界面）",
          "no-store" in src)

    # A10 口令判定不能用 403 字面量（服务端对 bad token 回 400）
    check("A10 口令错时靠 !r.ok 判定（服务端回 400 不是 403，只认 403 就永不弹框）",
          "if(!r.ok)" in page and "status===403" not in page)

    # A11 主控端机器名净化（同类 latin-1 坑）
    src_in = open(os.path.join(_ROOT, "gui", "input.py"), encoding="utf-8").read()
    check("A11 主控端 client_name 也做了 ASCII 净化（中文计算机名会静默发不出指令）",
          "ord(ch) < 128" in src_in and 'or "PC"' in src_in)

    # A12 页面 JS 必须语法合法：语法错 = 手机整页白屏，源码看着一切正常
    m2 = re.search(r"<script>(.*?)</script>", page, re.S)
    js = m2.group(1) if m2 else ""
    node = shutil.which("node")
    if not node:
        skip("A12 页面 JS 语法（node --check）", "本机没有 node")
    elif not js:
        check("A12 页面 JS 语法合法", False, "没找到 <script>")
    else:
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(suffix=".js")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(js)
            r = subprocess.run([node, "--check", tmp],
                               capture_output=True, timeout=90)
            err = (r.stderr or b"").decode("utf-8", "replace").strip()
            check("A12 页面 JS 语法合法（语法错=手机整页白屏，肉眼看不出来）",
                  r.returncode == 0, err[:220])
        except Exception as e:
            check("A12 页面 JS 语法合法", False, f"{type(e).__name__}: {e}")
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    # A13 必须真的接了触摸 + 阻止浏览器默认滚动（否则手机上滑不动画面、
    #     或者手指一动整页跟着滚，根本点不准）
    check("A13 接了触摸事件且 touch-action:none（否则手指一动整页跟着滚）",
          "touchstart" in page and "touchmove" in page
          and "touch-action:none" in page and "{passive:false}" in page)

    # A14 iOS/UC 兜底：Safari 15+ 彻底禁用 multipart/x-mixed-replace
    #     （实测资料：连接几秒后被主动关闭），只靠 <img> 等于 iPhone 全黑。
    check("A14 有 fetch+canvas 兜底（Safari 15+/UC 禁用 MJPEG，只靠 img 会全黑）",
          "enterCanvasMode" in page and "createImageBitmap" in page
          and "getReader" in page and "0xD9" in page)

    # A15 兜底切换必须是**自动**的（用户不会知道要手动点"换个模式"）
    check("A15 4 秒拿不到帧就自动切 canvas（不靠用户自己发现）",
          "probeMJPEG" in page and "enterCanvasMode()" in page)

    # A16 切到 canvas 后坐标仍按画面实际尺寸算（否则 iOS 上点位全偏）
    check("A16 触摸坐标用 srcSize()（canvas/img 两种渲染取同一尺寸源）",
          "function srcSize()" in page and "var sz=srcSize()" in page)


# ------------------------------------------------------------- B 真 agent（无口令）
def runtime_checks(port, proc):
    st, hdr, body = req(port, "GET", "/m")
    html = body.decode("utf-8", "replace")
    check("B1 GET /m 返回 200 + text/html + 完整的舞台",
          st == 200 and "text/html" in (hdr.get("Content-Type") or "")
          and 'id="stage"' in html, f"{len(body)}B")

    st2, hdr2, body2 = req(port, "GET", "/")
    check("B2 GET / 也是同一页（手机只输 ip:端口 就能用，不撞 404 JSON）",
          st2 == 200 and body2 == body)

    st3, _, body3 = req(port, "GET", "/definitely-not-a-page")
    check("B3 未知路径仍是 404（没把原来的兜底搞坏）",
          st3 == 404 and b"not found" in body3)

    check("B4 页面带 Cache-Control: no-store（真响应头，不是只在源码里写了）",
          "no-store" in (hdr.get("Cache-Control") or ""),
          f"Cache-Control={hdr.get('Cache-Control')!r}")

    # 反恒真：发之前必须是 0
    st, _, b = req(port, "GET", "/status")
    ctl0 = (json.loads(b.decode("utf-8")) or {}).get("controls") or {}
    check("B5 发指令前账本为 0（否则下一条证明不了任何事）",
          ctl0.get("n") == 0, f"n={ctl0.get('n')}")

    st, _, b = req(port, "POST", "/input",
                   json.dumps({"op": "move", "x": 0.5, "y": 0.5}).encode(),
                   name="iPhone-Web")
    check("B6 页面发的那条 move 真的被接受（200）", st == 200, f"HTTP {st}")

    time.sleep(0.35)
    st, _, b = req(port, "GET", "/status")
    ctl1 = (json.loads(b.decode("utf-8")) or {}).get("controls") or {}
    names = ctl1.get("names") or []
    check("B7 账本里出现 iPhone-Web —— 手机和主控端走的是同一条输入链路",
          ctl1.get("n") == 1 and names == ["iPhone-Web"],
          f"n={ctl1.get('n')} names={names}")

    # 网页会发的其余 op 全打一遍，确认没有哪个"服务端不认"藏在运行时
    all_ok = True
    detail = []
    for op in ({"op": "down", "x": .5, "y": .5, "button": "left"},
               {"op": "up", "x": .5, "y": .5, "button": "left"},
               {"op": "click", "x": .5, "y": .5, "button": "right"},
               {"op": "scroll", "dy": 1, "dx": 0, "x": .5, "y": .5},
               {"op": "hotkey", "keys": ["esc"]},
               {"op": "text", "text": "ok"},
               {"op": "ping"}):
        s, _, bb = req(port, "POST", "/input", json.dumps(op).encode(),
                       name="iPhone-Web")
        if s != 200:
            all_ok = False
            detail.append(f"{op['op']}->{s}:{bb[:40]}")
    check("B8 页面用到的 7 种 op 全部 200（move/down/up/click/scroll/hotkey/text/ping）",
          all_ok, "; ".join(detail))

    check("B9 跑完这一串之后进程还活着（没有被某条指令搞崩）",
          proc.poll() is None)


# ------------------------------------------------------------- C 真 agent（带口令）
def token_checks():
    port = free_port()
    proc = spawn(port, token="S3cret-9")
    try:
        if not wait_up(port):
            check("C0 带口令的被控端起来", False, f"port={port}")
            return
        st, _, body = req(port, "GET", "/m")
        check("C1 /m 本身仍可访问（页面不含权限判断，门禁在 /input）",
              st == 200 and b'id="stage"' in body)

        st, _, b = req(port, "GET", "/status")
        j = json.loads(b.decode("utf-8")) or {}
        check("C2 /status 报 token=true（页面据此一进来就弹口令框、并收起警告条）",
              j.get("token") is True)

        s1, _, _ = req(port, "POST", "/input",
                       json.dumps({"op": "move", "x": .3, "y": .3}).encode())
        s2, _, _ = req(port, "POST", "/input",
                       json.dumps({"op": "move", "x": .3, "y": .3,
                                   "token": "wrong"}).encode())
        s3, _, _ = req(port, "POST", "/input",
                       json.dumps({"op": "move", "x": .3, "y": .3,
                                   "token": "S3cret-9"}).encode())
        check("C3 无口令被拒（非 2xx）", s1 not in (200, 201), f"HTTP {s1}")
        check("C4 错口令被拒（非 2xx）", s2 not in (200, 201), f"HTTP {s2}")
        check("C5 对口令放行（200）", s3 == 200, f"HTTP {s3}")

        # ⛔ 这条是给页面 A10 做事实支撑：服务端确实是 400
        check("C6 口令错的真实状态码是 400（页面必须按 !r.ok 判，不能写死 403）",
              s2 == 400, f"HTTP {s2}")
    finally:
        stop(proc)


def main():
    static_checks()

    port = free_port()
    proc = spawn(port)
    try:
        if not wait_up(port):
            check("B0 被控端起来（/status 可达）", False, f"port={port}")
        else:
            runtime_checks(port, proc)
    finally:
        stop(proc)

    token_checks()

    print()
    print(f"PASS {len(PASS)} · FAIL {len(FAIL)} · SKIP {len(SKIP)}", flush=True)
    if FAIL:
        for f in FAIL:
            print("  FAIL:", f, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
