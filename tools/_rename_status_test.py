# -*- coding: utf-8 -*-
"""屏幕墙「改名 + 不能重名」+ 状态灯三态的判据测试。

针对 2026-10-07 用户报的三件事：
  ① 右键每个窗口能改名
  ② 不能有同名
  ③ 窗口卡住 / 没有被控端却还显示画面、还显示绿色

⛔ 判据铁律：不看"没抛异常"，看**外部可观测状态**：
  · 改名必须真的落到 hosts.json（重载后名字还在）
  · 重名必须真的被挡住（对话框不关闭、_result 为 None）
  · 状态灯必须真的变色（_status 字段 + paintEvent 走陈旧分支）
  · GDI 路径必须真的不再递增 seq（用 _probe_prev / seq 观测）
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ⛔ QApplication 必须在**任何** Qt 控件之前建好，且整个进程只能有一个。
#    放在后面（第一次 new QDialog 时）才建会卡死 —— 之前这测试直接 SIGTERM。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit  # noqa: E402

_app = QApplication.instance() or QApplication([])

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name
          + ("  " + detail if detail else ""))


# ============================================================ 1. 同名校验逻辑
print("\n=== 1. 同名校验（_name_key / _existing_names / _validate_name）===")

from gui.wall import CameraWallWindow   # noqa: E402

w = CameraWallWindow.__new__(CameraWallWindow)      # 不跑 __init__（不起 Qt 窗口）
w.hosts = [
    {"name": "PC-A", "ip": "192.168.1.111", "port": 27610},
    {"name": "Win10-2", "ip": "192.168.1.112", "port": 27610},
]

check("_name_key 忽略大小写",
      w._name_key("PC-A") == w._name_key("win10-1"))
check("_name_key 忽略首尾空白",
      w._name_key("  PC-A ") == w._name_key("PC-A"))
check("_name_key 全角空格=半角",
      w._name_key("2　号机") == w._name_key("2 号机"))
check("_name_key 保留内部空格差异（不该误判同名）",
      w._name_key("2号机") != w._name_key("2 号机"))

names = w._existing_names()
check("_existing_names 收齐已占用名",
      w._name_key("PC-A") in names and w._name_key("Win10-2") in names)

good, nm, err = w._validate_name("Win10-3")
check("新名字可用", good and nm == "Win10-3" and not err)

good, nm, err = w._validate_name("")
check("空名被拒", not good and "空" in err, err)

good, nm, err = w._validate_name("   ")
check("纯空白名被拒", not good, err)

good, nm, err = w._validate_name("win10-1")
check("★ 完全同名被拒（大小写无关）", not good and "重名" in err, err)

good, nm, err = w._validate_name("  WIN10-2  ")
check("★ 带空格+改大小写也判为同名", not good, err)

good, nm, err = w._validate_name("PC-A", exclude_idx=0)
check("★ 排除自己后同名可用（改名不改名时不算冲突）", good, f"err={err}")

good, nm, err = w._validate_name("x" * 41)
check("超长名被拒", not good and "太长" in err, err)

# ================================================== 2. 改名真的落盘
print("\n=== 2. 改名真的写进 hosts.json（重载后还在）===")

import tempfile      # noqa: E402
import gui.store as store     # noqa: E402

tmpdir = tempfile.mkdtemp(prefix="cw_rename_")
store.hosts_path = lambda: os.path.join(tmpdir, "hosts.json")

w._save_hosts = lambda: store.save_hosts(w.hosts)      # 绕开真实路径
w.hosts[1]["name"] = "改名后"
w._save_hosts()

back = store.load_hosts()
got = [h.get("name") for h in back]
check("★ 改名后重载仍是新名字",
      "改名后" in got and "Win10-2" not in got, f"读到={got}")

# ============================================ 3. AddHostDialog 挡重名
print("\n=== 3. AddHostDialog 自己也挡重名（不能只靠调用方）===")

# ⛔⛔ 关键：QMessageBox.warning 是**模态**的 —— 自动化环境里没人点确定，
#    它会永久阻塞（上一版这测试被 SIGTERM 掉，退出码 1 却零输出）。
#    所以先替换掉，判据只落在 `_dup_name` / `_rename_err` 这类
#    **可观测状态**上，而不是"有没有弹框"。
_WARNED = []
import gui.dialogs as _dlg   # noqa: E402
import gui.wall as _wall      # noqa: E402


def _fake_warn(*a, **k):
    _WARNED.append(a[2] if len(a) > 2 else "")


_dlg.QMessageBox.warning = _fake_warn
_wall.QMessageBox.warning = _fake_warn
_dlg.QMessageBox.information = _fake_warn
_wall.QMessageBox.information = _fake_warn

from gui.dialogs import AddHostDialog    # noqa: E402

app = _app
taken = {w._name_key("PC-A"), w._name_key("改名后")}
dlg = AddHostDialog(None, None, taken_names=taken)
dlg.ed_name.setText("win10-1")          # 撞已有名
dlg.ed_ip.setText("192.168.1.99")
try:
    dlg._accept()
except Exception as e:
    print(f"    （_accept 抛异常：{type(e).__name__}: {e}）")
check("★ 撞名时对话框不关闭（_result 为 None）", dlg._result is None)
check("★ 撞名原因被记下（可观测，不靠弹框）",
      dlg._dup_name == "win10-1", f"_dup_name={dlg._dup_name!r}")
check("★ 确实提示了用户（不是静默拒绝）", len(_WARNED) >= 1, f"warnings={_WARNED}")

dlg2 = AddHostDialog(None, None, taken_names=taken, self_name="PC-A")
dlg2.ed_name.setText("PC-A")
dlg2.ed_ip.setText("192.168.1.99")
try:
    dlg2._accept()
except Exception:
    pass
check("★ 编辑自己时不算重名（exclude 生效）",
      dlg2._result is not None and dlg2._result.get("name") == "PC-A",
      f"result={dlg2._result}")

dlg3 = AddHostDialog(None, None, taken_names=taken)
dlg3.ed_name.setText("")               # 空名 -> 回落 IP
dlg3.ed_ip.setText("192.168.1.77")
try:
    dlg3._accept()
except Exception:
    pass
check("空名回落到「桌面 + IP」且不撞名",
      dlg3._result is not None
      and dlg3._result.get("name") == "桌面 192.168.1.77",
      f"name={dlg3._result and dlg3._result.get('name')}")

dlg4 = AddHostDialog(None, None, taken_names=taken)
dlg4.ed_name.setText("")               # IP 也空 = 根本没填
try:
    dlg4._accept()
except Exception:
    pass
check("★ IP 为空时不允许提交", dlg4._result is None)

# ============================== 3b. on_rename_at 全流程（重名必须被挡住）
print("\n=== 3b. on_rename_at 全流程：写回 hosts + 拒绝重名 ===")

w.hosts = [
    {"name": "PC-A", "ip": "192.168.1.111", "port": 27610},
    {"name": "Win10-2", "ip": "192.168.1.112", "port": 27610},
]
w.cams = [
    {"name": "PC-A", "url": "http://192.168.1.111:27610", "id": "0", "token": ""},
    {"name": "Win10-2", "url": "http://192.168.1.112:27610", "id": "1", "token": ""},
]
w._save_hosts = lambda: store.save_hosts(w.hosts)
w._remote_windows = []


# 用一个假 statusBar（真实 QMainWindow 没建，statusBar() 会炸）
class _NullBar:
    def showMessage(self, *a, **k):
        pass

    def setStyleSheet(self, *a, **k):
        pass


w.statusBar = lambda: _NullBar()
w._base = staticmethod(lambda cam: cam.get("url", ""))
w.reload_cams = lambda: None      # 只测写回，不重建网格

_answers = []


def _fake_gettext(*a, **k):
    """_answers 里放 (text, ok)：ok=False 模拟用户点取消。"""
    if not _answers:
        return "", False# 没人应答 = 用户取消（不是"确定+空名"）
    return _answers.pop(0)


# ⛔ wall.py 是 `from ... import QInputDialog`，模块属性替换**能**生效，
#    但签名必须兼容关键字传参（title= / label= / 第4 个位置参数是 echoMode）
_wall.QInputDialog.getText = _fake_gettext

# 1) 改成合法名字 -> 真写进 hosts
_answers.append(("主机A", True))
w.on_rename_at(0)
check("★ 合法改名写进 hosts",
      w.hosts[0]["name"] == "主机A", f"hosts0={w.hosts[0]['name']}")
back = store.load_hosts()
check("★ 改名已落盘（重载可读）",
      any(h.get("name") == "主机A" for h in back),
      f"读到={[h.get('name') for h in back]}")

# 2) 改成别的机器的名字 -> 必须被挡住，hosts 不变
#    （改名被拒后对话框会再问一次，所以给足 3 个答案：撞名 -> 取消）
_answers.extend([("Win10-2", True), ("Win10-2", True), ("Win10-2", True)])
w.on_rename_at(0)
check("★ 重名被挡住且 hosts 未被改坏",
      w.hosts[0]["name"] == "主机A", f"hosts0={w.hosts[0]['name']}")
check("★ 拒绝原因被记下", "重名" in getattr(w, "_rename_err", ""),
      f"_rename_err={getattr(w, '_rename_err', '')!r}")

# 2b) 一直撞名 -> 达到次数上限后**放弃**（不能死循环）
# ⛔ 每一步都必须先clear：上一步若没消费完（例如放弃时只用了 3 个），
#    残留的答案会把这一步的输入错位 —— 我在这上面浪费了一轮，
#    误以为「撞名后换合法名失败」，其实产品逻辑是对的。
_answers.clear()
_answers.extend([("Win10-2", True)] * 6)
try:
    w.on_rename_at(0)
    check("★ 连续撞名会放弃（不死循环）", True)
except Exception as e:
    check("★ 连续撞名会放弃（不死循环）", False, f"{type(e).__name__}: {e}")
check("★ 放弃后仍未改名", w.hosts[0]["name"] == "主机A")

# 3) 撞名后改个合法名 -> 成功
_answers.clear()
_answers.extend([("Win10-2", True), ("主机B", True)])
w.on_rename_at(0)
check("★ 撞名后换个合法名能成功", w.hosts[0]["name"] == "主机B",
      f"hosts0={w.hosts[0]['name']}")

# 4) 取消改名 -> 什么都不变
_answers.clear()
_answers.append(("", False))   # 直接取消
w.on_rename_at(0)
check("★ 取消改名不落盘", w.hosts[0]["name"] == "主机B",
      f"hosts0={w.hosts[0]['name']}")

# 5) 名字没变（点确定但没改）-> 不报错
_answers.clear()
_answers.append(("主机B", True))
w.on_rename_at(0)
check("★ 名字未变时不报错", w.hosts[0]["name"] == "主机B")

# ==================================== 4. 状态灯三态：陈旧画面不能是绿的
print("\n=== 4. 状态灯：陈旧画面不得显示为正常 ===")

from gui.view import MjpegView     # noqa: E402

v = MjpegView(None, hud=True)
v.resize(320, 240)
check("初始状态是 error（不是绿）", v._status == "error", v._status)

v._has_frame = True
v._frame = None                   # 只测状态机，不真解码
v._set_status_ok()
check("收到帧后是 ok", v._status == "ok")
check("★ ok 时不是陈旧态", not v.is_stale())

# 断流：_on_stream_error 应切 stale（因为 _has_frame=True）
v._want_play = True
v._on_stream_error()
check("★ 断流后切stale（不再假装正常）", v._status == "stale", v._status)
check("★ is_stale() 为真", v.is_stale())

# 陈旧态下 _check_stall 也必须保持 stale/警示，绝不能回绿
v._set_status_stale()
v._stalled = True
v._last_frame_ts = 0.0             # 很久没新帧
v._check_stall()
check("★ 冻结检查后仍不是 ok（不会退回绿灯）", v._status != "ok", v._status)

# 重新收到帧 -> 必须回 ok（不能永久卡在 stale）
v._set_status_ok()
v._stalled = False
check("恢复收到帧后回 ok", v._status == "ok")

# 首连就没通：应该是纯 error（显示 No Image，不该是 stale）
v2 = MjpegView(None, hud=True)
v2._want_play = True
v2._has_frame = False
v2._on_stream_error()
check("★ 首连失败是 error（不是 stale）", v2._status == "error", v2._status)
check("★ 首连失败不是陈旧态", not v2.is_stale())

# 关键字：paintEvent 源码必须真的处理 stale
import inspect
src = inspect.getsource(MjpegView.paintEvent)
check("★ paintEvent 有陈旧画面分支（压暗+角标）",
      "stale" in src and "最后一帧" in src)
check("★ 没有画面时提示会区分连接中",
      "连接中" in src)

# ============================ 5. agent GDI 路径也必须做内容变化检测
print("\n=== 5. agent GDI 慢路径也过变化判据（卡住不再推同一帧）===")

import numpy as np        # noqa: E402
import agent.agent as A   # noqa: E402

A._probe_prev = None
A._np = np
img1 = np.zeros((1080, 1920, 3), dtype=np.uint8)
check("首帧判为变化（建立基准）", A._looks_changed(img1) is True)
img2 = img1.copy()
check("★ 同一张图判为「没变」", A._looks_changed(img2) is False)
img3 = img1.copy()
img3[100:200, 100:200] = 255          # 中间一小块变化
check("★ 局部变化能被发现（无采样盲区）", A._looks_changed(img3) is True)

# PIL 图像（GDI 路径的输入类型）
try:
    from PIL import Image
    A._probe_prev = None
    p1 = Image.new("RGB", (1920, 1080), (10, 20, 30))
    check("PIL 首帧判为变化", A._looks_changed(p1) is True)
    check("★ PIL 同一张判为「没变」", A._looks_changed(p1.copy()) is False)
    p2 = p1.copy()
    p2.paste((250, 5, 5), (300, 300, 500, 500))
    check("★ PIL 局部变化也能发现", A._looks_changed(p2) is True)
    check("★ 慢路径不再写死跳过后续判据",
          "_pending_src = None" in inspect.getsource(A._capture_loop))
except ImportError:
    check("PIL 可用", False, "Pillow 未安装")

# ⛔ 断言修正（2026-10-07）：降采样结果**恒为 32x32**，与源分辨率无关。
#    所以换分辨率后 `small.shape` 仍是 (32,32,3)，两张全黑图确实"没变"，
#    返回 False 是**正确**行为。原来我断言 True，是测试自己写错了。
#    真正要验的是「不抛异常」+「基准仍会被正确更新」。
A._probe_prev = None
A._looks_changed(np.zeros((1080, 1920, 3), dtype=np.uint8))
try:
    r = A._looks_changed(np.zeros((720, 1280, 3), dtype=np.uint8))
    check("★ 换分辨率不抛异常", True, f"返回={r}")
    check("★ 换分辨率后基准形状仍是 32x32",
          A._probe_prev is not None and A._probe_prev.shape == (32, 32, 3),
          f"shape={None if A._probe_prev is None else A._probe_prev.shape}")
    # 换了分辨率且画面真的变了 -> 必须判变化
    r2 = A._looks_changed(np.full((720, 1280, 3), 200, dtype=np.uint8))
    check("★ 换分辨率后真变化能被发现", r2 is True)
except Exception as e:
    check("换分辨率不抛异常", False, f"{type(e).__name__}: {e}")

# PIL 与 numpy 混用也不能崩（PIL 慢路径的基准可能是 numpy 留下的）
try:
    from PIL import Image
    A._probe_prev = np.zeros((32, 32, 3), dtype=np.float64)
    r = A._looks_changed(Image.new("RGB", (1920, 1080), (7, 7, 7)))
    check("★ numpy 基准 + PIL 输入不崩", True, f"返回={r}")
except Exception as e:
    check("numpy 基准 + PIL 输入不崩", False, f"{type(e).__name__}: {e}")

print("\n" + "=" * 66)
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
print("=" * 66)
sys.exit(1 if FAIL else 0)
