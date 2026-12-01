# -*- coding: utf-8 -*-
"""静态扫描：UnboundLocalError 隐患（2026-10-06 画面全卡的根因）。

原理：函数体里只要出现 `_var = ...` 形式的**名字赋值**，Python 就会把 `_var`
当成局部变量；此时若函数别处**读**`_var`，入口处就抛 UnboundLocalError。
2026-10-06 的看门狗就是这么死的：

    def _capture_watchdog():
        idle = now - _last_frame_at      # ← 读
        ...
        _last_frame_at = time.time()    # ← 写（给静止桌面续命）
                              # Python 认为 _last_frame_at 是局部变量 -> 入口就崩
                              # -> 看门狗线程死亡 -> 采集器半死无人救
                              # -> 画面永久冻结，命令照常生效，/perf 全绿

这种 bug 在源码里完全看不出来（语法合法、pyflakes 也不报），只靠人肉 review
太不可靠 —— 所以固化成检查脚本，每次打包前跑一遍。

判据：模块级变量 ∩ 函数内 Name 级赋值 - 该函数的 global 声明 = 隐患。
注意只算 Name 赋值，`_perf["x"] += 1` 这种 dict item 修改不算（不产生局部名）。
"""
from __future__ import annotations

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGETS = ["agent/agent.py", "wall_main.py"] + [
    os.path.join("gui", f) for f in os.listdir(os.path.join(ROOT, "gui"))
    if f.endswith(".py")
]


def scan(path: str):
    tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
    mod = set()
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name):
                    mod.add(t.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mod.add(n.name)          # 函数名本身也可能在别处被当变量用
    bad = []
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        assigned = {t.id for x in ast.walk(fn) if isinstance(x, ast.Assign)
                    for t in x.targets if isinstance(t, ast.Name)}
        globs = {n for x in ast.walk(fn) if isinstance(x, ast.Global)
                 for n in x.names}
        for r in sorted((assigned & mod) - globs):
            bad.append((fn.name, r))
    return bad


total = 0
for rel in TARGETS:
    p = os.path.join(ROOT, rel)
    if not os.path.exists(p):
        continue
    bad = scan(p)
    if bad:
        print(f"★ {rel}")
        for fn, var in bad:
            print(f"    {fn}()  赋值了模块级变量 {var} 却没声明 global")
            print(f"      -> 运行时一读就 UnboundLocalError"
                  f"（{'看门狗/采集类函数崩溃 = 画面永久冻结' if 'agent' in rel else '功能静默失效'}）")
        total += len(bad)
    else:
        print(f"  PASS  {rel}")

print()
if total:
    print(f"结果：{total} 处 UnboundLocalError 隐患 —— 必须先修再打包")
    sys.exit(1)
print("结果：0 处隐患")
sys.exit(0)
