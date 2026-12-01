# -*- coding: utf-8 -*-
"""2026-10-11 新增功能的判据（借鉴源功能对照后补齐的那批）。

判据原则照旧：**外部可观测**，不靠"没抛异常"。
  * 过滤/分组/导入导出 —— 断言 hosts.json 内容与格子列表真的变了；
  * 录屏 —— 写盘后用 struct 解 AVI 头，验帧数/索引/RIFF 长度；
  * 隐私模式 —— 断言 _grab() 返回的像素**全是黑的**（不是"没崩"）；
  * SAS —— 拦掉 Popen，只验它会去开「Windows 安全」界面（绝不真弹窗）；
  * 一次性码 —— 验"用完即废"，第二次必须失败。
"""
from __future__ import annotations

import io
import os
import struct
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
#   开发虚拟环境的 PySide6 不带 fonts 目录，用到字体的窗口会往 stderr 打两行
#   "QFontDatabase: Cannot find font directory ..." —— 单独跑本脚本时也会被
#   "stderr 必须干净"这条判据判红。指到系统字体目录，从源头不告警（2026-10-11）。
os.environ.setdefault("CW_NO_AUTOSTART_ASK", "1")
os.environ.setdefault("CW_NO_CONFIRM_QUIT", "1")

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

PASS: list = []
FAIL: list = []


def ck(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    # ⛔ 必须 flush=True：进程一旦被 Qt 的 abort（QThread 仍运行时销毁）打死，
    #    缓冲区里没落盘的输出全丢 —— 上次排查时因此把崩溃点误判到半截之前。
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


from PySide6.QtWidgets import QApplication           # noqa: E402

app = QApplication.instance() or QApplication([])

# ---------------------------------------------------------------- 1. 过滤
from gui.wall import CameraWallWindow                # noqa: E402
import gui.wall as WALL                              # noqa: E402
import gui.store as STORE                            # noqa: E402

_tmpdir = tempfile.mkdtemp(prefix="cw_feat_")
STORE.hosts_path = lambda: os.path.join(_tmpdir, "hosts.json")   # 别动真配置
STORE.ini_path = lambda: os.path.join(_tmpdir, "gui.ini")

win = CameraWallWindow()
# ⛔ 别让格子真去连：① 连本机(192.168.1.102)会拉起解码/拉流 QThread，
#    脚本跑完 sys.exit() 也退不出去（非 daemon 线程让解释器等待）；
#    ② 连不可达地址会卡在 SYN 超时上，一个用例等几十秒。
#    这些用例验的是列表/过滤/导入导出，与连通性无关。
WALL.CameraTile.start = lambda self, *a, **k: None
_H = [
    {"name": "8802", "ip": "10.255.255.1", "port": 27610, "group": "机房"},
    {"name": "8803", "ip": "10.255.255.2", "port": 27610, "group": "机房"},
    {"name": "5555", "ip": "10.255.255.3", "port": 27610, "group": "办公"},
]
# ⛔ 不能只设 win.hosts 再 reload_cams()：reload_cams 第一句就是
#    self.hosts = load_hosts()，会把刚设的值冲掉（这是它的设计，不是 bug）。
#    必须先落盘再 reload。
STORE.save_hosts(_H)
win.reload_cams()
ck("3 台机器载入成 3 个格子", len(win.cams) == 3, str(len(win.cams)))

win._filter_text = ""
win._group_filter = "机房"
ck("按分组过滤：机房 = 2 台", len(win._visible_cams()) == 2,
   str([c["name"] for c in win._visible_cams()]))
win._group_filter = "办公"
ck("按分组过滤：办公 = 1 台", len(win._visible_cams()) == 1)
win._group_filter = ""
win._filter_text = "8803"
ck("按名字过滤：8803", [c["name"] for c in win._visible_cams()] == ["8803"],
   str([c["name"] for c in win._visible_cams()]))
win._filter_text = "10.255.255.3"
ck("按 IP 过滤也能命中", [c["name"] for c in win._visible_cams()] == ["5555"])
win._filter_text = "机房"          # 关键字也能打分组名
ck("关键字可匹配分组名", len(win._visible_cams()) == 2)
win._filter_text = ""
win.rebuild_tiles()
ck("过滤后重建格子不越界（下标用原始 id）",
   all(isinstance(t.cam_index, int) for t in win.tiles))

# 分组列表
ck("_groups() 收集到 2 个分组", sorted(win._groups()) == ["办公", "机房"],
   str(win._groups()))

# ---------------------------------------------------------------- 2. 移入分组
win.selected_index = 0
WALL.QInputDialog.getText = staticmethod(
    lambda *a, **k: ("测试组", True))
win.on_move_to_group()
ck("移入分组写进 hosts", win.hosts[0].get("group") == "测试组",
   str(win.hosts[0].get("group")))
STORE.save_hosts(win.hosts)     # 落盘（导出用例从 hosts 读，不受影响但保持一致）

# ---------------------------------------------------------------- 3. 导出/导入
from PySide6.QtWidgets import QFileDialog            # noqa: E402

_json_p = os.path.join(_tmpdir, "book.json")
_csv_p = os.path.join(_tmpdir, "book.csv")
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (_json_p, ""))
win.on_export_hosts()
ck("导出 JSON 落盘", os.path.exists(_json_p))
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (_csv_p, ""))
win.on_export_hosts()
ck("导出 CSV 落盘", os.path.exists(_csv_p))
import csv as _csv                                   # noqa: E402
with open(_csv_p, encoding="utf-8-sig") as f:
    rows = list(_csv.DictReader(f))
ck("CSV 含 name/ip/port/group 表头",
   bool(rows) and {"name", "ip", "group"} <= set(rows[0].keys()),
   str(list(rows[0].keys()) if rows else "空"))

# 导入：清掉再导回来
keep = list(win.hosts)
win.hosts = []
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (_json_p, ""))
win.on_import_hosts()
ck("导入 JSON 恢复 3 台", len(win.hosts) == 3, str(len(win.hosts)))
ck("导入后分组字段保留",
   any(h.get("group") == "测试组" for h in win.hosts))
# 重复导入不产生重复条目，且名字不冲突
win.on_import_hosts()
ck("重复导入不产生重复条目（按 ip:port 去重）", len(win.hosts) == 3,
   str(len(win.hosts)))
# 脏数据（隧道段地址）不该进来。
# ⛔ 用 100.64.x（CGNAT）而不是 172.18.0.1：后者只有在 v2ray **正在运行**时
#    才被判为虚拟地址，判据会随用户是否开代理而变色（WOL 那次已经踩过一次）。
bad = os.path.join(_tmpdir, "bad.json")
with open(bad, "w", encoding="utf-8") as f:
    f.write('[{"name":"TUN","ip":"100.64.0.7","port":27610},'
            '{"name":"APIPA","ip":"169.254.9.9","port":27610}]')
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (bad, ""))
win.on_import_hosts()
ck("导入时剔除隧道/无效地址（不依赖虚拟网卡当前是否存在）",
   not any(h.get("ip") in ("100.64.0.7", "169.254.9.9") for h in win.hosts),
   str([h.get("ip") for h in win.hosts]))
win.hosts = keep

# ---------------------------------------------------------------- 4. 视图开关
win.set_wall_fps(8)
ck("墙帧率可切到 8 并写进配置",
   win._wall_fps == 8 and int(win._view.get("wallFps", 0)) == 8)
win.set_wall_fps(15)
win.toggle_keepalive(True)
ck("「最小化继续收流」开关落盘", win._view.get("keepAliveWhenMin") is True)
win.toggle_statusbar(False)
ck("状态栏可隐藏", win.statusBar().isVisible() is False)
win.toggle_statusbar(True)
win.toggle_confirm_quit(True)
ck("退出确认默认/可设为开", win._confirm_quit is True)

# 背景图
_png = os.path.join(_tmpdir, "bg.png")
try:
    from PIL import Image
    Image.new("RGB", (8, 8), (30, 30, 30)).save(_png)
    win._view["bgImage"] = _png
    win._apply_bg()
    ck("背景图生效（样式表真的带上 url）",
       "background-image" in (win.styleSheet() or ""))
    win._view["bgImage"] = ""
    win._apply_bg()
    ck("清除背景图后样式表清空", "background-image" not in (win.styleSheet() or ""))
except Exception as e:
    ck("背景图生效", False, str(e))

# 退出确认：代码 close()（非 spontaneous）绝不弹框 —— 自动化会被卡死
import PySide6.QtWidgets as _QW                      # noqa: E402
_called = {"n": 0}
_orig_q = _QW.QMessageBox.question
_QW.QMessageBox.question = staticmethod(lambda *a, **k: _called.__setitem__("n", _called["n"] + 1) or _QW.QMessageBox.Yes)
try:
    win._confirm_quit = True
    from PySide6.QtGui import QCloseEvent
    ev = QCloseEvent()                       # 必须用真 QCloseEvent：
    #   super().closeEvent() 会校验类型，传假对象直接 TypeError（而且断言不到）
    win.closeEvent(ev)
    ck("代码发起的 close() 不弹确认框（否则无人值守脚本被卡死）",
       _called["n"] == 0, f"弹了 {_called['n']} 次")
finally:
    _QW.QMessageBox.question = _orig_q

# ---------------------------------------------------------------- 5. 语言
from gui import i18n                                 # noqa: E402
i18n.set_lang("en")
ck("英文表命中：菜单名翻译", i18n._("被控机(&H)") == "Hosts(&H)", i18n._("被控机(&H)"))
ck("英文表漏翻时回落中文（永不返回空串）",
   i18n._("根本不存在的词条") == "根本不存在的词条")
i18n.set_lang("zh")
ck("切回中文后原样返回", i18n._("被控机(&H)") == "被控机(&H)")

# ---------------------------------------------------------------- 6. 显示器枚举
from agent import monitors as MON                    # noqa: E402
ms = MON.list_monitors()
ck("能枚举到至少 1 块屏", len(ms) >= 1, str(len(ms)))
if ms:
    ck("显示器条目带 宽/高/主屏标记",
       all(("w" in m and "h" in m and "primary" in m) for m in ms))
    ck("主屏排在第 1 位（和 Windows 显示设置一致）", bool(ms[0].get("primary")))
    ck("矩形尺寸自洽", ms[0]["w"] == ms[0]["right"] - ms[0]["left"])

# ---------------------------------------------------------------- 7. agent 侧
import agent.agent as A                              # noqa: E402
r = A.set_monitor(0)
ck("set_monitor(0) 成功", bool(r.get("ok")), str(r))
r_bad = A.set_monitor(99)
ck("set_monitor 越界要报错（不能假装成功）",
   (not r_bad.get("ok")) and bool(r_bad.get("error")), str(r_bad))
r_bad2 = A.set_monitor("x")
ck("set_monitor 非整数要报错", not r_bad2.get("ok"))
A.set_monitor(0)

# 隐私模式：必须真的出黑图
from PIL import Image as _Img                        # noqa: E402
A._privacy = True
img = A._grab()
A._privacy = False
ck("隐私模式：_grab() 返回图而不是 None（None=画面冻结，等于没遮挡）",
   img is not None)
if img is not None:
    ext = img.convert("L").getextrema()
    ck("隐私模式：整张图纯黑", ext == (0, 0), f"灰度范围 {ext}")

# 一次性授权码
otp = A._new_otp()
ck("一次性码 6 位数字", len(otp) == 6 and otp.isdigit(), otp)
ck("一次性码第一次能用", A._otp_accept(otp) is True)
ck("一次性码用完即废（第二次必须失败）", A._otp_accept(otp) is False)
otp2 = A._new_otp()
ck("换新码后旧的不能再用", A._otp_accept(otp) is False)
ck("错误码不被接受", A._otp_accept("000000") is False or otp2 == "000000")
st = A._otp_state()
ck("otp 状态带剩余秒数", isinstance(st.get("left"), int), str(st.get("left")))

# SAS：拦掉 Popen，绝不真的弹窗
import subprocess as _sp                             # noqa: E402
_opened = {}
_orig_popen = _sp.Popen
_sp.Popen = lambda *a, **k: _opened.setdefault("args", a[0] if a else None) or _sp.Popen.__class__ and None
try:
    r = A._send_sas()
finally:
    _sp.Popen = _orig_popen
ck("Ctrl+Alt+Del 有明确回执（ok + 走的哪条路）",
   isinstance(r, dict) and bool(r.get("how")) and bool(r.get("msg")), str(r)[:120])
ck("回退路径会去开「Windows 安全」界面",
   r.get("how") == "security-screen" or r.get("how") == "sas", str(r.get("how")))

# ---------------------------------------------------------------- 8. 录屏
from gui.recorder import MjpegAviRecorder, jpeg_size  # noqa: E402
_buf = io.BytesIO()
_Img.new("RGB", (320, 180), (200, 100, 50)).save(_buf, "JPEG", quality=80)
_jpg = _buf.getvalue()
ck("jpeg_size 能从 JPEG 二进制解出尺寸", jpeg_size(_jpg) == (320, 180),
   str(jpeg_size(_jpg)))

_avi = os.path.join(_tmpdir, "rec.avi")
rec = MjpegAviRecorder(_avi, fps=15)
ck("录屏文件能打开", rec.open() is True)
for _i in range(12):
    rec.add_frame(_jpg)
ck("非 JPEG 数据被拒绝（不能写坏帧）", rec.add_frame(b"hello") is False)
res = rec.close()
ck("录屏收尾成功", bool(res.get("ok")), str(res))
ck("录屏帧数正确", res.get("frames") == 12, str(res.get("frames")))
if os.path.exists(_avi):
    d = open(_avi, "rb").read()
    ck("AVI 头是 RIFF/AVI ", d[:4] == b"RIFF" and d[8:12] == b"AVI ")
    ck("RIFF 长度字段与实际一致",
       struct.unpack("<I", d[4:8])[0] == len(d) - 8)
    ck("视频流标记为 MJPG", b"MJPG" in d[:400])
    i = d.find(b"idx1")
    n = struct.unpack("<I", d[i + 4:i + 8])[0]
    ck("索引条目数 = 帧数", n // 16 == 12, str(n // 16))
    j = d.find(b"avih")
    ck("头里总帧数 = 12", struct.unpack("<I", d[j + 24:j + 28])[0] == 12)
else:
    ck("AVI 文件存在", False)
# 空录制不留坏文件
_empty = os.path.join(_tmpdir, "empty.avi")
rec2 = MjpegAviRecorder(_empty, fps=15)
rec2.open()
rec2.close()
ck("一帧都没录到时不留坏文件", not os.path.exists(_empty))

# ---------------------------------------------------------------- 9. 录屏钩子
from gui.view import MjpegView                        # noqa: E402
v = MjpegView()
# ⛔ 必须先把**真的**解码线程停掉再顶替：QThread 只要还在 isRunning()，
#    被 Python GC 回收时 Qt 直接 abort（"QThread: Destroyed while thread is
#    still running"），进程整个死掉，后面的用例一条都跑不到（2026-10-11 实测）。
v._worker.stop()
v._worker = type("W", (), {"submit": lambda self, b: None})()
got = []
v.on_frame_bytes = got.append
v._buf = bytearray()
v._reply = type("R", (), {"readAll": lambda self: b"xx" + _jpg + b"yy"})()
v._want_play = True
v._on_data()
# ⛔ 同上：断言"默认 None"这条用的是另一个实例，它的解码线程也要停，
#    否则这条断言一过、对象一回收就 abort。
v2 = MjpegView()
_default_hook = v2.on_frame_bytes
v2.shutdown()
ck("view 有 on_frame_bytes 钩子（默认 None 不影响老代码）",
   _default_hook is None)
ck("收到帧时钩子拿到的是完整 JPEG",
   len(got) == 1 and got[0][:2] == b"\xff\xd8" and got[0][-2:] == b"\xff\xd9",
   str(len(got)))
v.on_frame_bytes = None

v.on_frame_bytes = None
try:
    v.stop()
except Exception:
    pass

# 收尾：停掉所有定时器与格子线程，否则解释器退出时会挂在非 daemon 线程上
for t in list(getattr(win, "tiles", [])):
    try:
        t.stop()
    except Exception:
        pass
for tmr in ("_scan_timer", "rotate_timer", "_stats_timer", "_autowake_timer"):
    try:
        getattr(win, tmr).stop()
    except Exception:
        pass

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for f in FAIL:
    print("  失败：" + f)
try:
    sys.stdout.flush()
except Exception:
    pass
# ⛔ 用 os._exit：PySide6 的 QThread 即使 stop() 过也可能还在收尾，
#    普通 sys.exit 会等它们，判据脚本就"莫名卡住"。
os._exit(1 if FAIL else 0)
