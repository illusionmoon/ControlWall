# -*- coding: utf-8 -*-
"""静默版托盘「启用虚拟手柄」开关的 AST + 逻辑判据（2026-12-02）。

验证点：
  1. _build_tray 加了「启用虚拟手柄」可勾选菜单项（act_tray_pad）
  2. _on_tray_pad 勾选→写 no_pad=False（取反），取消→写 True，并 save_cfg
  3. refresh_pad 以 ini 的 no_pad 为准回填勾选状态
  4. __init__ 启动时调用 refresh_pad 回填
  5. 与普通版共用同一份 ini（no_pad 字段同源，不另造第二份）
"""
import ast
import sys
import textwrap

PASS, FAIL = [], []


def check(name, ok, extra=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {extra}", flush=True)


def seg(src, node):
    try:
        return textwrap.dedent(ast.get_source_segment(src, node) or "")
    except Exception:
        return ""


def main() -> int:
    path = "gui/agent_quiet.py"
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(n for n in ast.walk(tree)
               if isinstance(n, ast.ClassDef) and n.name == "QuietWindow")
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}

    # 1. 方法存在性
    check("有 _on_tray_pad 方法", "_on_tray_pad" in methods)
    check("有 refresh_pad 方法", "refresh_pad" in methods)

    # 2. _on_tray_pad 写 no_pad 取反 + save_cfg
    fn = methods.get("_on_tray_pad")
    if fn is not None:
        s = seg(src, fn)
        check("_on_tray_pad 写 no_pad（取反，勾选=启用）",
              'self.cfg["no_pad"] = not on' in s,
              "" if 'self.cfg["no_pad"] = not on' in s else repr(s[:200]))
        check("_on_tray_pad 调 save_cfg(self.cfg)",
              "save_cfg(self.cfg)" in s)
        check("_on_tray_pad 调 refresh_pad 回填", "refresh_pad()" in s)
        check("_on_tray_pad 提示需重启生效", "重启" in s)

    # 3. refresh_pad 回填 act_tray_pad
    rp = methods.get("refresh_pad")
    if rp is not None:
        s = seg(src, rp)
        check("refresh_pad 读 no_pad 取反为勾选态",
              "no_pad" in s and "not" in s)
        check("refresh_pad 回填 act_tray_pad.setChecked",
              "act_tray_pad" in s and "setChecked" in s)
        check("refresh_pad 用 blockSignals 防回环",
              "blockSignals" in s)

    # 4. __init__ 调用 refresh_pad
    init = methods.get("__init__")
    if init is not None:
        s = seg(src, init)
        check("__init__ 启动时调 refresh_pad()", "refresh_pad()" in s)

    # 5. _build_tray 菜单项
    bt = methods.get("_build_tray")
    if bt is not None:
        s = seg(src, bt)
        check("托盘菜单加「启用虚拟手柄」", "启用虚拟手柄" in s)
        check("act_tray_pad 可勾选(setCheckable)", "setCheckable(True)" in s)
        check("act_tray_pad 连接 _on_tray_pad",
              "_on_tray_pad" in s)

    # 6. 同源：仍从 agent_app import（不另造 no_pad 语义）
    check("仍复用 agent_app 的 load_cfg/save_cfg（同源）",
          "from gui.agent_app import build_argv, load_cfg, save_cfg" in src)

    print(f"== 结果: {len(PASS)} pass / {len(FAIL)} fail ==", flush=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
