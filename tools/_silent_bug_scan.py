# -*- coding: utf-8 -*-
"""同类 BUG 静态扫描器（把 2026-10-07 及之前日志里**真实发生过**的 bug 固化成检查项）。

本脚本不猜"可能有问题的写法"，只检查**本项目已经真实踩过**的几类 bug，
每条规则都在注释里写明它对应哪一次故障：

| 类别 | 对应日志里的真实故障 |
|---|---|
| A 静默 except | `_png_b64_to_qimage` 的 `except Exception: return None` 把 NameError 伪装成"没有图片"，取图 100% 失效零报错（10-07 剪贴板）|
| B 属性未初始化 | `_FileUploader.__init__` 忘了 `self._stop`，`run()` 首句 AttributeError，文件传输**从来没成功过**（10-07 传文件）|
| C 名字未定义 | `QImage` 只在函数体里 import、顶层没导入 → NameError（同上，两个 bug 叠在一起）|
| D string_at 无 size | `ctypes.string_at(p)` 只读到第一个 NUL，PNG 只回 8 字节，写入返回 True、HTTP 200（10-07 剪贴板）|
| E UI 线程同步网络 | 剪贴板图片 1~6MB 同步 POST 把控制窗卡死 3 秒（10-07 剪贴板）|
| G 单位错配 | `_fmt_size()` 拿去格式化百分比 → 显示 `12 B%`（10-07 进度条）|
| I while True 无出口 | 改名循环用户可以一直点确定却始终不改名（10-07 改名，当时靠 3 次上限兜住）|
| K self 方法不存在 | 与 B 同源：`self.xxx()` 拼错/改名后漏改，运行到才炸 |
| N 捕获了却不看 | `except Exception as e:` 但从不打印 e —— 是所有"静默失败"的温床 |

判据说明：静态扫描**只负责提名**，命中项必须人工/实测确认才算 bug。
（MEMORY.md 铁律：静态扫源码字符串天生脆弱，必须避开注释——本脚本全部走 AST。）
"""
from __future__ import annotations

import ast
import builtins
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGETS = ["wall_main.py"]
for _d in ("agent", "gui"):
    for _f in sorted(os.listdir(os.path.join(ROOT, _d))):
        if _f.endswith(".py"):
            TARGETS.append(os.path.join(_d, _f))

# 这些是"把故障暴露出来"的动作——except 里有它们就不算静默
LOUD = ("print", "emit", "log", "warning", "critical", "debug", "info",
        "show", "traceback", "append", "add", "set", "write", "message",
        "setText", "setLabelText", "bubble", "notify", "report")

# Qt 父类自带的属性/方法，self.X 命中它们不算"未初始化"
QT_BASE = {
    "msleep", "sleep", "start", "quit", "exit", "wait", "isRunning",
    "isFinished", "requestInterruption", "isInterruptionRequested",
    "setTerminationEnabled", "objectName", "setObjectName", "deleteLater",
    "thread", "moveToThread", "blockSignals", "receivers", "sender",
    "property", "setProperty", "metaObject", "tr", "priority",
    "setPriority", "idealThreadCount", "currentThread", "usleep",
}


def _src(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------- A 静默 except ----------
def rule_silent_except(tree: ast.AST, path: str):
    out = []
    for h in ast.walk(tree):
        if not isinstance(h, ast.ExceptHandler):
            continue
        # 裸捕获 Exception/BaseException 比具体异常危险得多：
        # 具体异常通常只是"这条退路走不通"，裸捕获会把 NameError/AttributeError
        # 这类**代码写错**也一起吞掉（10-07 的 QImage / _stop 两个都是裸捕获）
        t = h.type
        bare = t is None or (isinstance(t, ast.Name) and t.id in
                             ("Exception", "BaseException"))
        tag = "A1" if bare else "A2"
        body = [s for s in h.body if not (isinstance(s, ast.Pass))]
        if not body:
            out.append((h.lineno, tag, "except 后直接 pass（故障被完全吞掉）"))
            continue
        # 只看有没有"把故障说出去"的动作
        loud = False
        for n in ast.walk(ast.Module(body=body, type_ignores=[])):
            if isinstance(n, ast.Call):
                fn = n.func
                name = getattr(fn, "attr", None) or getattr(fn, "id", None)
                if name and any(k in str(name) for k in LOUD):
                    loud = True
        returns_only = all(isinstance(s, (ast.Return, ast.Continue, ast.Break))
                           for s in body)
        if returns_only and not loud:
            got = getattr(h, "name", None)
            detail = "except 后直接 return/continue，无任何打印或日志"
            if got:
                detail += f"（捕获了 {got!r} 却没用）"
            out.append((h.lineno, tag, detail))
    return out


# ---------- B / K 属性与方法 ----------
def _collect_class_members(tree: ast.AST):
    pool = set()
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for n in cls.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                pool.add(n.name)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        pool.add(t.id)
        for n in ast.walk(cls):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
                    and n.value.id == "self" and isinstance(n.ctx, ast.Store):
                pool.add(n.attr)
    return pool


def rule_attr(tree: ast.AST, path: str, pool: set = None):
    # ⛔ 成员池必须**跨文件**收集：`RemoteView` 在 remote.py，
    #    而 `_cursor_rect` 定义在父类 MjpegView（view.py）里 —— 只扫本文件
    #    会把继承来的成员全报成"未初始化"，噪声淹没真命中。
    pool = pool or _collect_class_members(tree)
    out = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        assigned, called, read = set(), set(), set()
        methods = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)}
        # 类体里的赋值也算（Signal / 类属性），别把 `x = Signal(...)` 报成未初始化
        for st in cls.body:
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    if isinstance(t, ast.Name):
                        assigned.add(t.id)
        for n in ast.walk(cls):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
                    and n.value.id == "self":
                if isinstance(n.ctx, (ast.Store, ast.Del)):
                    assigned.add(n.attr)
                else:
                    read.add(n.attr)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                    and isinstance(n.func.value, ast.Name) \
                    and n.func.value.id == "self":
                called.add(n.func.attr)
        for a in sorted(read - assigned - methods - QT_BASE - pool):
            if not a.startswith("_"):
                continue      # 驼峰名多半是 Qt 父类的方法/属性，噪声太大
            out.append((cls.lineno, "B", f"{cls.name}: self.{a} 被读但类内从未赋值"))
        for c in sorted(called - methods - assigned - QT_BASE - pool):
            if not c.startswith("_"):
                continue
            out.append((cls.lineno, "K", f"{cls.name}: self.{c}() 被调用但类内没有这个方法"))
    return out


# ---------- C 名字未定义（NameError 风险） ----------
def _module_names(tree: ast.AST):
    names = set(dir(builtins))
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif isinstance(n, ast.arg):
            names.add(n.arg)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            names.update(n.names)
        elif isinstance(n, ast.alias):
            names.add((n.asname or n.name).split(".")[0])
    return names


def _fn_locals(fn: ast.FunctionDef):
    loc = {a.arg for a in fn.args.args + fn.args.posonlyargs + fn.args.kwonlyargs}
    if fn.args.vararg:
        loc.add(fn.args.vararg.arg)
    if fn.args.kwarg:
        loc.add(fn.args.kwarg.arg)
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            loc.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            loc.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                loc.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            loc.update(n.names)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            loc.add(n.name)
    return loc


def rule_undefined(tree: ast.AST, path: str):
    mod = _module_names(tree)
    out = []

    def walk_fn(fn, outer):
        loc = _fn_locals(fn) | outer
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                if n.id not in loc and n.id not in mod and n.id != "__class__" \
                        and not (n.id.startswith("__") and n.id.endswith("__")):
                    out.append((n.lineno, "C", f"名字 {n.id!r} 可能未定义（NameError 风险）"))
        for n in ast.walk(fn):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not fn:
                walk_fn(n, loc)

    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # 只从顶层/类内函数进入，避免重复
            pass
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk_fn(node, set())
        elif isinstance(node, ast.ClassDef):
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    walk_fn(m, set())
    return out


# ---------- D ctypes.string_at 无 size ----------
def rule_string_at(tree: ast.AST, path: str):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            fn = n.func
            name = getattr(fn, "attr", None) or getattr(fn, "id", None)
            if name == "string_at" and len(n.args) < 2:
                out.append((n.lineno, "D", "string_at() 没传 size → 只读到第一个 NUL"))
    return out


# ---------- E UI 线程同步网络 ----------
NET = ("urlopen", "create_connection", "socket", "requests", "http.client",
       "Request", "getaddrinfo")
SYNC_OK = ("_request", "_post_json")   # 封装，单独看调用方


def rule_ui_block(tree: ast.AST, path: str):
    out = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        bases = {getattr(b, "id", getattr(b, "attr", "")) for b in cls.bases}
        if "QThread" in bases or "Thread" in bases:
            continue
        # 只关心 **UI 类**（窗口/控件）里的同步网络；后台服务类的不算
        if not (bases & {"QWidget", "QMainWindow", "QDialog", "QObject"}):
            continue
        for m in cls.body:
            if not isinstance(m, ast.FunctionDef):
                continue
            hits = []
            for n in ast.walk(m):
                if isinstance(n, ast.Call):
                    fn = n.func
                    nm = getattr(fn, "attr", None) or getattr(fn, "id", None)
                    if nm and any(k == nm for k in NET):
                        hits.append(f"{nm}@{n.lineno}")
            if hits:
                out.append((m.lineno, "E",
                            f"{cls.name}.{m.name}（非 QThread）里同步网络 {hits}"))
    return out


# ---------- G _fmt_size 单位错配 ----------
def rule_fmt_unit(tree: ast.AST, path: str):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            nm = getattr(n.func, "id", None) or getattr(n.func, "attr", None)
            if nm == "_fmt_size" and n.args:
                frag = ast.dump(n.args[0])
                if "Mult" in frag or "Div" in frag:
                    seg = ast.get_source_segment(_CUR_SRC[0], n) or ""
                    if "%" in seg or "100" in seg or "/ total" in seg or "*100" in seg:
                        out.append((n.lineno, "G",
                                    f"_fmt_size 的参数看着像百分比/比例：{seg}"))
    return out


# ---------- I while True 无出口 ----------
def rule_while_true(tree: ast.AST, path: str):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.While):
            test = n.test
            is_true = (isinstance(test, ast.Constant) and test.value is True) \
                or (isinstance(test, ast.Constant) and test.value == 1)
            if not is_true:
                continue
            has_exit = any(isinstance(x, (ast.Break, ast.Return, ast.Raise))
                           for x in ast.walk(ast.Module(body=n.body, type_ignores=[])))
            if not has_exit:
                out.append((n.lineno, "I", "while True 体内没有 break/return/raise"))
    return out


# ---------- N 捕获了却不看 ----------
def rule_unused_exc(tree: ast.AST, path: str):
    out = []
    for h in ast.walk(tree):
        if isinstance(h, ast.ExceptHandler) and h.name:
            used = False
            for n in ast.walk(ast.Module(body=h.body, type_ignores=[])):
                if isinstance(n, ast.Name) and n.id == h.name:
                    used = True
            if not used:
                out.append((h.lineno, "N", f"except ... as {h.name} 但从不使用 {h.name}"))
    return out


# ---------- P 长连接缺「心跳 / 沉默兜底」 ----------
# ⛔ 2026-10-08 全面审核抽象出的模式（当天两处真 BUG 都是它）：
#     一方合法地沉默（画面没变不推帧 / 按住键不动不发指令 / 无声不推音频），
#     另一方把沉默判成"死了"（3s 没帧=卡死 / 6s 失声=松键 / 播放器断流）。
#     一枚硬币的两面：
#       · 沉默侧必须**主动证明自己活着**（心跳）
#       · 对端沉默时本端必须**有超时兜底**（不能无限等）
#    缺任一面就出"明明正常却误判死亡"或"线程永久卡住不释放"。
# 这里只做粗粒度提名：长连接读写循环里既没 settimeout 也没有心跳/保活痕迹
# 就报出来，剩下的语义判断仍然靠人。
_HEARTBEAT_HINT = ("keepalive", "ping", "silent", "heartbeat", "心跳", "保活",
                   "静音", "KEEPALIVE", "IDLE")


def rule_long_conn(tree: ast.AST, path: str):
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = ast.Module(body=fn.body, type_ignores=[])
        # ⛔ 必须是**循环体内**做长连接读写才算长连接（_json/_fault/_snapshot
        #    里也有 wfile.write，但那是短请求的一次性写，报出来全是噪声）
        loops = [n for n in ast.walk(body)
                 if isinstance(n, (ast.While, ast.For))]
        long_conn = False
        for lp in loops:
            inner = ast.Module(body=lp.body, type_ignores=[])
            for n in ast.walk(inner):
                if isinstance(n, ast.Attribute) and n.attr in ("write", "read"):
                    v = n.value
                    nm = getattr(v, "attr", getattr(v, "id", ""))
                    if nm in ("wfile", "rfile"):
                        long_conn = True
        if not long_conn:
            continue
        has_timeout = False
        has_hb = False
        for n in ast.walk(body):
            if isinstance(n, ast.Attribute) and n.attr == "settimeout":
                has_timeout = True
            if isinstance(n, ast.Name) and any(h in n.id for h in _HEARTBEAT_HINT):
                has_hb = True
            if isinstance(n, ast.Attribute) and \
                    any(h in n.attr for h in _HEARTBEAT_HINT):
                has_hb = True
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and \
                    any(h in n.value for h in _HEARTBEAT_HINT):
                has_hb = True
        if not has_timeout:
            out.append((fn.lineno, "P1",
                        f"{fn.name} 是长连接读写循环但没有 settimeout —— "
                        f"对端沉默（崩溃/休眠不发 FIN）时会永久占用线程"))
        if not has_hb:
            out.append((fn.lineno, "P2",
                        f"{fn.name} 是长连接推送但没有心跳痕迹 —— "
                        f"本端合法沉默时会被对端判成'死了'（见视频/输入那两次）"))
    return out


RULES = [rule_silent_except, rule_attr, rule_undefined, rule_string_at,
         rule_ui_block, rule_fmt_unit, rule_while_true, rule_unused_exc,
         rule_long_conn]

_CUR_SRC = [""]


def main():
    total = 0
    # 先全项目扫一遍，建好"类成员池"（跨文件继承要用）
    pool = set()
    trees = {}
    for rel in TARGETS:
        p = os.path.join(ROOT, rel)
        try:
            src = _src(p)
            t = ast.parse(src, filename=rel)
        except SyntaxError as e:
            print(f"[SKIP] {rel}: {e}")
            continue
        trees[rel] = t
        pool |= _collect_class_members(t)
    for rel, tree in trees.items():
        p = os.path.join(ROOT, rel)
        _CUR_SRC[0] = _src(p)
        rows = []
        for r in RULES:
            try:
                rows += (r(tree, rel, pool) if r is rule_attr else r(tree, rel))
            except Exception as e:      # 规则自身出错不影响别的规则
                print(f"[RULE-ERR] {r.__name__} on {rel}: {e}")
        rows.sort(key=lambda x: (x[0], x[1]))
        if rows:
            print(f"\n=== {rel} ===")
            for ln, kind, msg in rows:
                print(f"  L{ln:<5} [{kind}] {msg}")
        total += len(rows)
    print(f"\n合计候选 {total} 条（需人工/实测确认，静态扫描只负责提名）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
