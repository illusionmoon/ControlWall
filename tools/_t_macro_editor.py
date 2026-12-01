# -*- coding: utf-8 -*-
"""宏编辑 / 热键 / 录制最小化 —— 2026-10-29 新功能判据。

覆盖（外部可观测优先，源码断言一律走 AST）：
  T1  MacroEngine.load_meta/save 往返：编辑器要的完整元数据（name/source/created/events）
  T2  bind_hotkeys 可重入：连续重绑不叠挂、传空串真解绑、解析出键名集合
  T3  录制过滤热键：macro.py 的 on_key 引用 _hk_keys（AST）
  T4  agent.py 有 set_macro_hotkeys 且委托 bind_hotkeys（AST）
  T5  agent_app.py 结构断言：MacroEditorDialog / showMinimized / _restore_after_rec /
      on_hotkey_changed / QScrollArea 双列 / 旧 ed_hotkey 已移除（AST）
  T6  Qt<->pynput 热键格式互转往返（offscreen 真跑）
  T7  MacroEditorDialog 行加载 / _collect_events 往返 / _insert_key 生成 down+up
      （offscreen 真跑，不 show 不写盘）
"""
import ast
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ["no_proxy"] = "*"
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# 记忆铁律：venv 的 PySide6 不带字体目录，offscreen 必须钉系统字体
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS, FAIL = [], []


def check(name, ok, extra=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {extra}", flush=True)


def ast_of(path):
    with open(path, encoding="utf-8") as f:
        return ast.parse(f.read())


def dedent_src(fn):
    import textwrap
    import inspect
    return textwrap.dedent(inspect.getsource(fn))


print("== 宏编辑/热键/录制最小化 判据 ==")

# ---------------------------------------------------------------- 引擎层
import agent.macro as M

eng = M.MacroEngine(inject=lambda op: None, screen_size_fn=lambda: (1920, 1080))

# T1 load_meta/save 往返
NAME = "_t_editor_roundtrip"
evts = [{"t": 0.0, "op": {"op": "key", "key": "a", "down": True}},
        {"t": 80.5, "op": {"op": "key", "key": "a", "down": False}},
        {"t": 150.0, "op": {"op": "move", "x": 0.5, "y": 0.5}}]
eng.save(NAME, evts, "local")
meta = eng.load_meta(NAME)
check("T1 load_meta 字段完整", isinstance(meta, dict) and meta.get("name") == NAME
      and meta.get("source") == "local" and "created" in meta, "")
check("T1 load_meta 事件数一致", len(meta.get("events") or []) == 3, "")
check("T1 事件内容原样", (meta["events"][1]["op"].get("key") == "a"
      and meta["events"][1]["t"] == 80.5), "")
eng.delete(NAME)

# T2 bind_hotkeys 可重入 + 键集合解析
msg1 = eng.bind_hotkeys("<ctrl>+<alt>+<f8>", "<ctrl>+<alt>+<f9>")
hk1 = eng._hotkeys
msg2 = eng.bind_hotkeys("<ctrl>+<alt>+<f10>", "")
hk2 = eng._hotkeys
check("T2 重绑后热键对象被替换（不叠挂）", hk1 is not None and hk2 is not None
      and hk1 is not hk2, "")
check("T2 解析出热键键名集合", eng._hk_keys == {"ctrl", "alt", "f10"},
      f"got={sorted(eng._hk_keys)}")
msg3 = eng.bind_hotkeys("", "")
check("T2 传空串真解绑", eng._hotkeys is None and eng._hk_keys == set(), msg3[:40])

# T3 录制过滤热键（AST：on_key 闭包里引用 _hk_keys）
tree = ast_of(os.path.join(ROOT, "agent", "macro.py"))
src = ast.get_source_segment(open(os.path.join(ROOT, "agent", "macro.py"),
                                  encoding="utf-8").read(),
                             tree) if False else None
raw = open(os.path.join(ROOT, "agent", "macro.py"), encoding="utf-8").read()
check("T3 on_key 过滤热键键集合", "_hk_keys" in raw and "_hk_key_set" in raw
      and "_hk_keys = self._hk_key_set" in raw, "")
fn_on_key = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
             and n.name == "on_key"]
check("T3 on_key 函数体里出现 _hk_keys", bool(fn_on_key) and
      any((isinstance(n, ast.Attribute) and n.attr == "_hk_keys")
          or (isinstance(n, ast.Name) and n.id == "_hk_keys")
          for n in ast.walk(fn_on_key[0])), "")

# ---------------------------------------------------------------- agent 层
tree_a = ast_of(os.path.join(ROOT, "agent", "agent.py"))
fns = {n.name: n for n in ast.walk(tree_a) if isinstance(n, ast.FunctionDef)}
check("T4 set_macro_hotkeys 存在", "set_macro_hotkeys" in fns, "")
if "set_macro_hotkeys" in fns:
    calls = [n.func.attr for n in ast.walk(fns["set_macro_hotkeys"])
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    check("T4 委托 MACRO.bind_hotkeys（不绕守卫）", "bind_hotkeys" in calls, "")

# ---------------------------------------------------------------- GUI 层
tree_g = ast_of(os.path.join(ROOT, "gui", "agent_app.py"))
classes = {n.name: n for n in ast.walk(tree_g) if isinstance(n, ast.ClassDef)}
check("T5 MacroEditorDialog 类存在", "MacroEditorDialog" in classes, "")
check("T5 旧 ed_hotkey 裸文本框已移除", "ed_hotkey" not in
      open(os.path.join(ROOT, "gui", "agent_app.py"), encoding="utf-8").read(), "")
mth = {}
for c in ast.walk(tree_g):
    if isinstance(c, ast.ClassDef):
        for f in c.body:
            if isinstance(f, ast.FunctionDef):
                mth[f.name] = f
fn_rec = mth.get("on_rec")
check("T5 on_rec 最小化（录本机时 showMinimized）",
      fn_rec is not None and any(
          isinstance(n, ast.Attribute) and n.attr == "showMinimized"
          for n in ast.walk(fn_rec)), "")
check("T5 录制结束恢复窗口 _restore_after_rec 存在且被轮询调用",
      "_restore_after_rec" in mth and "refresh_status" in mth and any(
          (isinstance(n, ast.Attribute) and n.attr == "_restore_after_rec")
          or (isinstance(n, ast.Name) and n.id == "_restore_after_rec")
          for n in ast.walk(mth["refresh_status"])), "")
check("T5 热键即时生效 on_hotkey_changed 存在", "on_hotkey_changed" in mth, "")
raw_g = open(os.path.join(ROOT, "gui", "agent_app.py"), encoding="utf-8").read()
check("T5 双列布局 QScrollArea", "QScrollArea" in raw_g and "setWidgetResizable" in raw_g, "")
check("T5 编辑按钮接入 on_edit", "on_edit" in mth and "b_edit" in raw_g, "")

# T8 虚拟手柄默认关（2026-10-29 用户要求：开软件不要凭空多出一个手柄）
all_fns = {n.name: n for n in ast.walk(tree_g) if isinstance(n, ast.FunctionDef)}
load_cfg_fn = all_fns.get("load_cfg")
check("T8 load_cfg 里 no_pad 默认值必须是 True（默认不开虚拟手柄）",
      load_cfg_fn is not None and
      any(isinstance(n, ast.Constant) and n.value is True
          for n in ast.walk(load_cfg_fn)), "")
_src_app_txt = raw_g
check("T8 ini 里存的旧 no_pad=false 不再被无条件沿用（有 no_pad 传参链）",
      '"no_pad": bool(s.value("Agent/no_pad", True)' in _src_app_txt
      and '"no_pad": "no_pad"' in _src_app_txt, "")

# ---------------------------------------------------------------- Qt 真跑
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QKeySequence
app = QApplication.instance() or QApplication(sys.argv)

import gui.agent_app as G

# T6 格式互转往返
s1 = G._qtseq_to_pynput(QKeySequence("Ctrl+Alt+F8"))
check("T6 Qt->pynput", s1 == "<ctrl>+<alt>+<f8>", f"got={s1}")
back = G._pynput_to_qtseq("<ctrl>+<alt>+<f8>")
check("T6 pynput->Qt", back.toString() == "Ctrl+Alt+F8", f"got={back.toString()}")
s2 = G._qtseq_to_pynput(QKeySequence("F9"))
check("T6 单 F 键", s2 == "<f9>", f"got={s2}")
s3 = G._qtseq_to_pynput(QKeySequence())
check("T6 空序列 -> 空串", s3 == "", "")
s4 = G._pynput_to_qtseq("")
check("T6 空串 -> 空序列", s4.isEmpty(), "")
s5 = G._qtseq_to_pynput(QKeySequence("Ctrl+Alt+Space"))
check("T6 空格键命名", s5 == "<ctrl>+<alt>+<space>", f"got={s5}")

# T7 编辑器：行加载 / 采集往返 / 插入按键
meta = {"name": NAME, "source": "local", "created": "x", "events": evts}
dlg = G.MacroEditorDialog(NAME, meta)
check("T7 行数=事件数", dlg.table.rowCount() == 3, "")
collected = dlg._collect_events()
check("T7 采集往返（±1ms，int 步进显示）",
      len(collected) == 3 and abs(collected[1]["t"] - 80.5) <= 1.0
      and collected[1]["op"].get("key") == "a", "")
# 改中间一行间隔：80.5 -> 40（第 2 行间隔原为 80.5-0=80.5）
sp = dlg.table.cellWidget(1, 1)
sp.setValue(40)
collected = dlg._collect_events()
check("T7 ms 级间隔可改且累计正确", collected[1]["t"] == 40.0,
      f"t1={collected[1]['t']}")
dlg.ks_capture.setKeySequence(QKeySequence("Ctrl+Shift+K"))
dlg._insert_key()
# Ctrl/Shift down + K down + K up + Shift/Ctrl up = 6 行（组合键完整拆解）
check("T7 插入组合键=6 个事件", dlg.table.rowCount() == 3 + 6,
      f"rows={dlg.table.rowCount()}")
newops = [dlg.table.item(r, 3).data(Qt.UserRole)
          for r in range(3, dlg.table.rowCount())]
check("T7 插入事件键序正确（修饰符->主键 down/up->修饰符逆序）",
      [o.get("key") for o in newops] == ["ctrl", "shift", "k", "k", "shift", "ctrl"],
      f"keys={[o.get('key') for o in newops]}")
check("T7 down/up 交替", [o.get("down") for o in newops] ==
      [True, True, True, False, False, False], "")
check("T7 间隔 20/20/40/60/20/20",
      [dlg.table.cellWidget(r, 1).value() for r in range(3, 9)] ==
      [20, 20, 40, 60, 20, 20], "")

print(f"== 结果: {len(PASS)} pass / {len(FAIL)} fail ==")
sys.exit(1 if FAIL else 0)
