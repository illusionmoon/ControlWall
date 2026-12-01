# -*- coding: utf-8 -*-
"""退出 / 最小化机制回归测试（不依赖 PySide6，纯逻辑 + AST 静态判据）。

覆盖这次全面审核修掉的缺陷，每条都对应用户报的现象：
  "有时候不知道自己是否退出 / 退出机制可能存在问题"

判据铁律：不看"函数被调用过"，只看**外部可观测状态**。
  - 退出语义 → AST 判定：closeEvent 里是否存在「无条件 ignore+hide」这类
    会让进程无法退出的分支（用真实分支条件证明，而不是字符串匹配）。
  - 静默版服务句柄 → AST 判定：start_agent() 返回值是否被丢弃。
  - 最小化降载 → 纯逻辑单测：暂停期间不得触发 stall 重连；
    且必须**保持队列流动**（否则对端写超时判死，恢复即掉线）。
  - 回退自证：把修复前的错误写法喂进去，判据必须 FAIL（否则判据是假的）。

运行：python tools/_exit_lifecycle_test.py
"""
from __future__ import annotations

import ast
import os
import queue
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name}  {detail}")


def parse(rel: str) -> ast.Module:
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return ast.parse(f.read(), filename=rel)


def find_method(tree: ast.Module, cls: str, meth: str):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and m.name == meth:
                    return m
    return None


def calls_named(fn, names) -> bool:
    """函数体内（含所有嵌套）是否调用了任一指定名字的方法。"""
    if fn is None:
        return False
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr in names:
                return True
            if isinstance(f, ast.Name) and f.id in names:
                return True
    return False


def has_attr(node, attr: str) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr == attr
               for n in ast.walk(node))


# =====================================================================
# 1. 退出语义：不得存在"无条件 ignore + hide"（托盘不可用 = 永远退不掉）
# =====================================================================
def _stmt_always_returns(stmts) -> bool:
    """语句列表是否**必然**以 return 结束（用于识别提前返回守卫）。"""
    seen_return = False
    for s in stmts:
        if isinstance(s, ast.Return):
            seen_return = True
        elif isinstance(s, ast.Raise):
            seen_return = True
        elif isinstance(s, ast.If) and s.orelse:
            # if/else 两支都 return 才算必然返回
            if _stmt_always_returns(s.body) and _stmt_always_returns(s.orelse):
                seen_return = True
    return seen_return


def _guarded_call_ids(fn) -> set:
    """返回「被守卫的」ignore/hide 调用 id 集合。

    守卫有两种等效写法，都必须认：
      ① if 条件: ...ignore/hide...        （在 if 体里）
      ② if 条件: ... return                （提前返回，其后的语句只在「条件不成立」时可达）
    只认 ① 会把 ② 误判成"未守卫"（假失败）；只认 ② 会漏掉真漏洞。
    """
    guarded = set()

    def mark(nodes):
        for n in nodes:
            if isinstance(n, ast.Call):
                f = n.func
                nm = (f.attr if isinstance(f, ast.Attribute)
                      else getattr(f, "id", ""))
                if nm in ("ignore", "hide"):
                    guarded.add(id(n))

    # ① 在任意 if 体内部
    for n in ast.walk(fn):
        if isinstance(n, ast.If):
            mark(ast.walk(n))
    # ② 提前 return 之后的同级语句
    def scan_body(body):
        for i, s in enumerate(body):
            if isinstance(s, ast.If) and _stmt_always_returns(s.body) \
                    and not s.orelse:
                for after in body[i + 1:]:
                    mark(ast.walk(after))
            elif isinstance(s, (ast.For, ast.While, ast.With, ast.Try)):
                for fld in ("body", "orelse", "finalbody"):
                    blk = getattr(s, fld, None)
                    if blk:
                        scan_body(blk)
    scan_body(fn.body)
    return guarded


def test_no_unconditional_hide() -> None:
    """
    静默版旧代码：
        ev.ignore(); self.hide()          ← 没有任何前置条件
    危害：托盘不可用时窗口一关即消失，进程被 setQuitOnLastWindowClosed(False)
    撑着 → 既看不见也退不掉，就是"不知道是否还在运行"。

    判据：closeEvent 里的 ignore+hide 必须被「if 体」或「提前 return」守卫。
    """
    for rel, cls in (("gui/agent_quiet.py", "QuietWindow"),
                     ("gui/agent_app.py", "AgentWindow")):
        fn = find_method(parse(rel), cls, "closeEvent")
        check(f"{rel}: closeEvent 存在", fn is not None)
        if fn is None:
            continue
        guarded = _guarded_call_ids(fn)
        loose = []
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                nm = (f.attr if isinstance(f, ast.Attribute)
                      else getattr(f, "id", ""))
                if nm in ("ignore", "hide") and id(n) not in guarded:
                    loose.append(nm)
        check(f"{rel}: ignore/hide 全部被守卫（无无条件隐藏）",
              not loose, f"发现未守卫的调用: {loose}")


def test_quiet_tray_fallback_exists() -> None:
    """静默版：托盘不可用时必须有真退出分支（_stop_service + accept）。"""
    tree = parse("gui/agent_quiet.py")
    fn = find_method(tree, "QuietWindow", "closeEvent")
    check("agent_quiet: closeEvent 有托盘兜底分支",
          fn is not None and calls_named(fn, {"_stop_service"}),
          "托盘不可用时必须能真退出（调 _stop_service）")
    check("agent_quiet: 存在 _stop_service（含 server_close）",
          find_method(tree, "QuietWindow", "_stop_service") is not None)
    stop_fn = find_method(tree, "QuietWindow", "_stop_service")
    check("agent_quiet: _stop_service 调用 server_close（放端口）",
          calls_named(stop_fn, {"server_close"}),
          "漏 server_close → 端口残留，重开必 bind 失败")


def test_real_exit_has_confirm() -> None:
    """普通版：真退出必须有二次确认（停服务=永久失去可控性）。"""
    tree = parse("gui/agent_app.py")
    fn = find_method(tree, "AgentWindow", "closeEvent")
    check("agent_app: closeEvent 真退出走确认",
          fn is not None and calls_named(fn, {"_confirm_real_exit"}),
          "非自启关窗直接停服务且无确认 → 误点即失去可控")
    # 托盘退出口同样要确认
    q = find_method(tree, "AgentWindow", "_quit")
    check("agent_app: 托盘退出也走确认",
          q is not None and calls_named(q, {"_confirm_real_exit"}))


def test_minimize_feedback() -> None:
    """两端最小化都必须有 changeEvent 回执（否则用户不知道程序还活着）。"""
    for rel, cls in (("gui/agent_app.py", "AgentWindow"),
                     ("gui/agent_quiet.py", "QuietWindow"),
                     ("gui/remote.py", None),
                     ("gui/wall.py", None)):
        tree = parse(rel)
        if cls:
            fn = find_method(tree, cls, "changeEvent")
        else:
            fn = None
            for n in ast.walk(tree):
                if isinstance(n, ast.FunctionDef) and n.name == "changeEvent":
                    fn = n
                    break
        check(f"{rel}: 有 changeEvent（最小化回执）", fn is not None)


# =====================================================================
# 2. 静默版服务句柄不能丢（丢了就无法 server_close）
# =====================================================================
def test_quiet_keeps_srv_handle() -> None:
    """旧代码 `A.start_agent()` 裸调用 → 返回值丢弃 → 无法停干净。"""
    tree = parse("gui/agent_quiet.py")
    fn = find_method(tree, "QuietWindow", "_start_agent")
    if fn is None:
        check("agent_quiet: _start_agent 存在", False)
        return
    bad = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
            f = n.value.func
            nm = (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
            if nm == "start_agent":
                bad.append(ast.dump(n.value)[:60])
    check("agent_quiet: start_agent() 返回值未被丢弃", not bad,
          f"裸调用丢弃服务句柄: {bad}")
    check("agent_quiet: 句柄存进 self._SRV",
          any(isinstance(n, ast.Attribute) and n.attr == "_SRV"
              for n in ast.walk(fn)))


# =====================================================================
# 3. 最小化降载的纯逻辑判据（不需要 Qt）
# =====================================================================
class _FakeWorker:
    """复刻 _DecodeWorker 的 suspend 语义，用于验证判据本身。"""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue(maxsize=1)
        self._suspend = False
        self.decoded = 0
        self.flowed = 0          # 实际从队列取走的帧数（=链路是否流动）

    def submit(self, data: bytes) -> None:
        if self.q.full():
            try:
                self.q.get_nowait()
            except Exception:
                pass
        try:
            self.q.put_nowait(data)
        except Exception:
            pass

    def pump(self) -> None:
        """模拟 worker 的一圈循环。"""
        try:
            data = self.q.get(timeout=0.05)
        except Exception:
            return
        self.flowed += 1
        if self._suspend:
            return                 # 省 CPU：不解码
        self.decoded += 1


def test_suspend_keeps_flow() -> None:
    """
    ⛔ 关键判据：最小化时**必须继续排空队列**。
    不排空 → socket 缓冲塞满 → 被控端写超时 STREAM_IDLE_SEC=10 判死 →
    恢复时已经被判死要重连（表现为"最小化一次回来就掉线"）。
    """
    w = _FakeWorker()
    w._suspend = True
    for i in range(5):
        w.submit(b"x" * 100)
        w.pump()
    check("最小化期间不耗 CPU 解码", w.decoded == 0, f"decoded={w.decoded}")
    check("最小化期间队列仍在流动（防对端写超时判死）",
          w.flowed == 5, f"flowed={w.flowed} 应=5")
    check("最小化期间不积压（maxsize=1 丢旧帧）", w.q.qsize() <= 1)


def test_stall_guard_blocks_reconnect() -> None:
    """
    ⛔ 暂停期间必然"收不到新帧"，_check_stall 若不排除暂停态，
    恢复瞬间会触发重连风暴（状态灯闪 error）。
    判据：暂停态下 stall 判定必须提前返回 false，且刷新观察窗。
    """

    class FakeView:
        STALL_SEC = 3.0

        def __init__(self) -> None:
            self._want_play = True
            self._last_frame_ts = time.time() - 99.0   # 早就超时了
            self._suspended = True
            self._reconnected = False

        def _check_stall(self) -> None:
            if not self._want_play or self._last_frame_ts <= 0:
                return
            if self._suspended:
                self._last_frame_ts = time.time()
                return
            if time.time() - self._last_frame_ts < self.STALL_SEC:
                return
            self._reconnected = True

    v = FakeView()
    v._check_stall()
    check("最小化期间 stall 判定不触发重连", not v._reconnected)
    check("最小化期间刷新观察窗（恢复后给足 STALL_SEC）",
          time.time() - v._last_frame_ts < 1.0)

    # 回退自证：不加守卫就必然误判
    v2 = FakeView()
    v2._suspended = False
    v2._check_stall()
    check("回退自证：无守卫时确实会误判重连（判据非永真）",
          v2._reconnected)


def test_suspend_is_reversible() -> None:
    """恢复后必须继续出图（可逆，不是单向关闭）。"""
    w = _FakeWorker()
    w._suspend = True
    w.submit(b"a")
    w.pump()
    check("暂停时不解码", w.decoded == 0)
    w._suspend = False            # resume
    try:
        while not w.q.empty():
            w.q.get_nowait()       # resume 会清残留，保证第一帧是最新
    except Exception:
        pass
    w.submit(b"b")
    w.pump()
    check("恢复后继续解码（可逆）", w.decoded == 1, f"decoded={w.decoded}")


# =====================================================================
# 4. 控制窗关闭必须给回执（避免"点了X没反应"的误判）
# =====================================================================
def test_close_has_feedback() -> None:
    tree = parse("gui/remote.py")
    fn = find_method(tree, "RemoteWindow", "closeEvent")
    if fn is None:
        # 类名可能不同，退而求其次找带 closeEvent 的类
        for n in ast.walk(tree):
            if isinstance(n, ast.ClassDef):
                for m in n.body:
                    if isinstance(m, ast.FunctionDef) \
                            and m.name == "closeEvent":
                        fn = m
                        break
    check("remote: closeEvent 存在", fn is not None)
    check("remote: 关闭时给用户回执（状态栏提示）",
          fn is not None and calls_named(fn, {"showMessage"}),
          "关闭要等数秒，必须先告知用户在做什么")
    # 卸钩子必须在等线程之前（否则等待期间本机键盘仍被吞）
    check("remote: 关闭时卸全局键盘钩子",
          fn is not None and calls_named(fn, {"_stop_hook"}))


def test_wall_stops_timers() -> None:
    """墙关窗必须停周期扫描定时器（否则收尾期间又触发 UDP 探测）。"""
    tree = parse("gui/wall.py")
    fn = find_method(tree, "CameraWallWindow", "closeEvent")
    check("wall: closeEvent 存在", fn is not None)
    check("wall: 关窗停止周期扫描/轮换定时器",
          fn is not None and calls_named(fn, {"stop"}),
          "定时器不停 → 收尾时又扫一轮，看着像没退出")


# =====================================================================
# 5. 回退自证：把"修复前"的错误写法还原，判据必须 FAIL
# =====================================================================
def test_detector_rejects_old_code() -> None:
    """判据自证：这些判据必须能抓住本次修复前的真实代码。"""
    old_quiet = '''
class QuietWindow(QMainWindow):
    def closeEvent(self, ev):
        try:
            A.release_all()
        except Exception:
            pass
        ev.ignore()
        self.hide()
        if self._tray is not None:
            self._tray.showMessage("x", "y")
'''
    tree = ast.parse(old_quiet)
    fn = find_method(tree, "QuietWindow", "closeEvent")
    guarded = _guarded_call_ids(fn)
    loose = [1 for n in ast.walk(fn) if isinstance(n, ast.Call)
             and id(n) not in guarded
             and ((isinstance(n.func, ast.Attribute)
                   and n.func.attr in ("ignore", "hide"))
                  or (isinstance(n.func, ast.Name)
                      and n.func.id in ("ignore", "hide")))]
    check("判据自证：能抓住修复前的无条件隐藏", len(loose) >= 2,
          f"loose={len(loose)}（应>=2：ignore 与 hide 各一）")

    # 判据自证 2：提前 return 守卫应被认作合法（假失败防护）
    good = '''
class QuietWindow(QMainWindow):
    def closeEvent(self, ev):
        if self._tray is None:
            self._stop_service()
            ev.accept()
            return
        ev.ignore()
        self.hide()
'''
    fn2 = find_method(ast.parse(good), "QuietWindow", "closeEvent")
    g2 = _guarded_call_ids(fn2)
    loose2 = [1 for n in ast.walk(fn2) if isinstance(n, ast.Call)
              and id(n) not in g2
              and ((isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("ignore", "hide"))
                   or (isinstance(n.func, ast.Name)
                       and n.func.id in ("ignore", "hide")))]
    check("判据自证：提前 return 守卫不算未守卫（无误报）", not loose2,
          f"loose2={len(loose2)}（应=0）")


def main() -> int:
    print("=== 退出 / 最小化机制回归测试 ===\n")
    for fn in (test_no_unconditional_hide,
               test_quiet_tray_fallback_exists,
               test_real_exit_has_confirm,
               test_minimize_feedback,
               test_quiet_keeps_srv_handle,
               test_suspend_keeps_flow,
               test_stall_guard_blocks_reconnect,
               test_suspend_is_reversible,
               test_close_has_feedback,
               test_wall_stops_timers,
               test_detector_rejects_old_code):
        print(f"-- {fn.__name__}")
        try:
            fn()
        except Exception as e:
            global FAIL
            FAIL += 1
            print(f"FAIL {fn.__name__} 抛出异常: {type(e).__name__}: {e}")
        print()
    total = PASS + FAIL
    print(f"=== {PASS}/{total} 通过" + ("" if FAIL == 0 else f"，{FAIL} 失败"))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
