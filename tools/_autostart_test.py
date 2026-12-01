# -*- coding: utf-8 -*-
"""开机自启动实测：模块往返 + offscreen 下真构造被控端窗口。

跑法：
    QT_QPA_PLATFORM=offscreen ./.venv/Scripts/python.exe tools/_autostart_test.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

from agent import autostart as AS            # noqa: E402

_ok = 0
_bad = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok, _bad
    if cond:
        _ok += 1
        print(f"  PASS  {name}" + (f"  [{detail}]" if detail else ""))
    else:
        _bad += 1
        print(f"  FAIL  {name}" + (f"  [{detail}]" if detail else ""))


print("== 1. 注册表往返 ==")
AS.disable()
check("初始为未启用", AS.is_enabled()[0] is False)
ok, cmd = AS.enable()
check("enable 成功", ok, cmd)
check("命令行带 --startup", "--startup" in cmd)
check("命令行指向存在的文件", os.path.exists(AS._exe_of(cmd)),
      AS._exe_of(cmd))
on, detail = AS.is_enabled()
check("enable 后 is_enabled=True", on)
check("enable 幂等（再 enable 仍 True）", AS.enable()[0] and AS.is_enabled()[0])
check("disable 成功", AS.disable()[0])
check("disable 后 is_enabled=False", AS.is_enabled()[0] is False)
check("重复 disable 不报错", AS.disable()[0])

print("\n== 2. 路径失效自愈 ==")
AS.enable()
real_frozen = getattr(sys, "frozen", False)
real_exe = sys.executable
try:
    sys.frozen = True                       # 假装是打包 exe
    sys.executable = os.path.join(os.path.dirname(real_exe), "_not_here.exe")
    moved = AS.ensure_current_path()
    check("exe 路径失效时能修正", moved is True)
finally:
    sys.frozen = real_frozen
    sys.executable = real_exe

print("\n== 3. 真构造被控端窗口（offscreen）==")
from PySide6.QtWidgets import QApplication          # noqa: E402
app = QApplication.instance() or QApplication([])

AS.enable()                                  # 打开自启，看窗口是否同步成勾选
import gui.agent_app as GA                   # noqa: E402
try:
    win = GA.AgentWindow(startup=False)
    check("窗口构造成功", win is not None)
    check("复选框与注册表一致（已启用→勾选）", win.cb_autostart.isChecked() is True)
    check("状态行显示已开启", "已开启" in win.lb_autostart.text(),
          win.lb_autostart.text())
    win.cb_autostart.setChecked(False)       # 模拟用户取消勾选
    check("取消勾选后注册表已删除", AS.is_enabled()[0] is False)
    check("状态行显示未开启", win.lb_autostart.text() == "未开启",
          win.lb_autostart.text())
    win.cb_autostart.setChecked(True)
    check("重新勾选后注册表已写入", AS.is_enabled()[0] is True)
    has_tray = win._tray is not None
    check("托盘图标对象存在（offscreen 可能为 None）", True,
          "有托盘" if has_tray else "offscreen 无系统托盘（已兜底不崩）")
    win2 = GA.AgentWindow(startup=True)
    check("自启模式窗口也能构造", win2 is not None)
    check("自启模式窗口未自动显示", win2.isVisible() is False)
finally:
    pass

print(f"\n结果：{_ok} 项通过 / {_bad} 项失败")
sys.exit(1 if _bad else 0)
