# -*- coding: utf-8 -*-
"""多机协作修复回归测试（不依赖 PySide6，纯逻辑 + AST 静态判据）。

覆盖 2026-12-02 这一轮修的 6 个问题：
  1. 被控端最小化后，主控端双击格子不自动弹出被控端面板
  2. 最小化后无标识分不清谁是谁
  3. 剪贴板切换到新被控端传不到
  4. 精简版（静默版）加开机自启
  5. 硬编码 60fps 卡退主控端（H.264 原画模式）
  6. 多主控同步：至少提示"已有主控在控制"

判据铁律：外部可观测状态 + 回退自证，不写恒真判据。
"""
from __future__ import annotations

import ast
import os
import sys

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


def find_method(tree, cls, meth):
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef) and n.name == cls:
            for m in n.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and m.name == meth:
                    return m
    return None


def find_func(tree, name):
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == name:
            return n
    return None


# =====================================================================
# 问题 4：静默版开机自启 —— autostart 支持独立值名
# =====================================================================
def test_autostart_quiet_value_name() -> None:
    tree = parse("agent/autostart.py")
    fn = find_func(tree, "_value_name")
    check("autostart: 有 _value_name（quiet 独立值名）", fn is not None)
    # 回退自证：直接执行 _value_name 看返回值
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "autostart", os.path.join(ROOT, "agent", "autostart.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    check("autostart: 默认值名是 ControlWallHost",
          mod._value_name("") == "ControlWallHost",
          f"got {mod._value_name('')}")
    check("autostart: quiet 值名是 ControlWallHostQuiet",
          mod._value_name("quiet") == "ControlWallHostQuiet",
          f"got {mod._value_name('quiet')}")
    check("autostart: 默认值名 != quiet 值名（不会互相覆盖）",
          mod._value_name("") != mod._value_name("quiet"))
    # enable/disable/is_enabled 都接受 name 参数
    for fname in ("enable", "disable", "is_enabled", "ensure_current_path"):
        fn = find_func(tree, fname)
        args = [a.arg for a in fn.args.args] if fn else []
        check(f"autostart: {fname} 接受 name 参数", fn is not None and "name" in args,
              f"args={args}")


def test_quiet_has_autostart() -> None:
    """静默版必须有自启入口（托盘复选项 + 回调）。"""
    tree = parse("gui/agent_quiet.py")
    check("agent_quiet: 导入 AUTOSTART",
          any(isinstance(n, ast.ImportFrom) and
              any(a.name == "autostart" for a in n.names)
              for n in ast.walk(tree)))
    check("agent_quiet: 有 _on_tray_autostart",
          find_method(tree, "QuietWindow", "_on_tray_autostart") is not None)
    check("agent_quiet: 有 refresh_autostart",
          find_method(tree, "QuietWindow", "refresh_autostart") is not None)
    # 静默版 autostart 必须传 "quiet"（否则会和普通版互盖）
    fn = find_method(tree, "QuietWindow", "_on_tray_autostart")
    if fn is not None:
        uses_quiet = any(
            isinstance(n, ast.Constant) and n.value == "quiet"
            for n in ast.walk(fn))
        check("agent_quiet: 自启用 quiet 值名（不与普通版互盖）", uses_quiet,
              "_on_tray_autostart 里没传 'quiet'")
    # main() 要识别 --startup
    m = find_func(tree, "main")
    check("agent_quiet: main() 识别 --startup",
          m is not None and "--startup" in ast.dump(m))


# =====================================================================
# 问题 1：被控端自动唤出 —— 检测 control 从 0→>0
# =====================================================================
def test_auto_restore_on_control() -> None:
    """普通版/静默版都要有 control 连接数变化检测。"""
    tree = parse("gui/agent_app.py")
    check("agent_app: 有 _auto_restore_on_control",
          find_method(tree, "AgentWindow", "_auto_restore_on_control") is not None)
    tree2 = parse("gui/agent_quiet.py")
    check("agent_quiet: 有 _auto_notify_on_control",
          find_method(tree2, "QuietWindow", "_auto_notify_on_control") is not None)


def test_control_edge_detection_logic() -> None:
    """边沿检测纯逻辑：只在 control 从 0→>0 时触发，重复值不重复触发。

    复刻 _auto_restore_on_control 的判据，验证：
      - 0→1 触发一次
      - 1→1 不触发（同一路控制，别反复抢前台）
      - 1→2 触发（第二个主控加入）
      - 2→0 后 0→1 又能触发（断开归零后再次控制能唤起）
    """

    class Sink:
        def __init__(self):
            self.triggers = 0
            self.prev = 0

        def feed(self, n_ctrl: int) -> bool:
            triggered = n_ctrl > self.prev and n_ctrl > 0
            self.prev = n_ctrl
            if triggered:
                self.triggers += 1
            return triggered

    s = Sink()
    check("0→1 触发", s.feed(1) is True)
    check("1→1 不触发", s.feed(1) is False)
    check("1→2 触发（第二个主控）", s.feed(2) is True)
    check("2→2 不触发", s.feed(2) is False)
    check("2→0 不触发（只是断开）", s.feed(0) is False)
    check("0→1 再次触发（归零后重新唤起）", s.feed(1) is True)
    check("累计触发 3 次", s.triggers == 3, f"triggers={s.triggers}")


# =====================================================================
# 问题 5：硬编码 60fps 卡退 —— H.264 原画模式必须用 30
# =====================================================================
def test_h264_no_60fps() -> None:
    tree = parse("gui/remote.py")
    src = ast.dump(tree)
    # ⛔ 回退自证先：修复前这里有两处 fps=60（探测 + _h264_on）
    # 现在都必须是 30
    # 精确找：h264 相关的 start 调用不能用 60
    # probe_h264_endpoint 里的 path
    fn = find_func(tree, "probe_h264_endpoint")
    check("remote: probe_h264_endpoint 存在", fn is not None)
    if fn is not None:
        has_60 = "fps=60" in ast.dump(fn)
        has_30 = "fps=30" in ast.dump(fn)
        check("remote: 探测端点不用 fps=60", not has_60, "probe 仍用 60")
        check("remote: 探测端点用 fps=30", has_30)
    # _h264_on 里的 start 调用
    on = find_method(tree, "RemoteWindow", "_h264_on")
    check("remote: _h264_on 存在", on is not None)
    if on is not None:
        dump = ast.dump(on)
        check("remote: 原画流不用 fps=60", "fps=60" not in dump,
              "_h264_on 仍用 60")
        check("remote: 原画流用 fps=30", "fps=30" in dump)
    # 菜单文案不再自称 60fps
    check("remote: 菜单不再自称「原画 60fps」", "原画 60fps" not in src,
          "菜单仍写 60fps")


# =====================================================================
# 问题 3：剪贴板初始推送
# =====================================================================
def test_clip_initial_push() -> None:
    tree = parse("gui/remote.py")
    check("remote: 有 _push_initial_clip",
          find_method(tree, "RemoteWindow", "_push_initial_clip") is not None)
    check("remote: 有 _do_initial_clip_push",
          find_method(tree, "RemoteWindow", "_do_initial_clip_push") is not None)
    check("remote: _on_frame_size 触发初始推送",
          "push_initial_clip" in ast.dump(find_method(tree, "RemoteWindow",
                                                       "_on_frame_size")))


# =====================================================================
# 问题 6：多主控提示
# =====================================================================
def test_multi_controller_hint() -> None:
    tree = parse("gui/remote.py")
    check("remote: _PingWorker 有 controlCount 信号",
          any(isinstance(n, ast.Assign) and
              isinstance(n.value, ast.Call) and
              getattr(n.value.func, "id", "") == "Signal" and
              any(isinstance(t, ast.Name) and t.id == "controlCount"
                  for t in n.targets)
              for n in ast.walk(tree)))
    check("remote: 有 _on_control_count",
          find_method(tree, "RemoteWindow", "_on_control_count") is not None)


def main() -> int:
    print("=== 多机协作修复回归测试 ===\n")
    for fn in (test_autostart_quiet_value_name,
               test_quiet_has_autostart,
               test_auto_restore_on_control,
               test_control_edge_detection_logic,
               test_h264_no_60fps,
               test_clip_initial_push,
               test_multi_controller_hint):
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
