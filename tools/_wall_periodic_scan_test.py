# -*- coding: utf-8 -*-
"""屏幕墙「周期自动发现」的判据测试（2026-10-08 用户报：对已上线被控端反应非常慢）。

根因：以前只在开墙 600ms 后扫一次 —— 被控端后上线（或临时掉线又回来）
就永远不出现，用户只能手动扫。修法：SCAN_PERIOD_SEC=15s 周期自动扫描。

⛔ 判据铁律：外部可观测状态：
  · 定时器必须真的在跑（isActive + 间隔 == SCAN_PERIOD_SEC*1000）
  · 后上线的机器必须真的进 hosts（stub 扫描回一行 → _merge_hosts 生效）
  · 扫描进行中再来一轮 → 绝不能起第二个扫描线程
  · 周期扫描没扫到新机器 → 状态栏必须安静（15s 一轮不能刷屏）
  · 关掉开关 → 定时器必须真的停
  · 回退自证：把 ScanThread 换成永不回结果的桩 → 机器不出现（判据有效）
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QTimer, Signal          # noqa: E402
from PySide6.QtWidgets import QApplication                  # noqa: E402

_app = QApplication.instance() or QApplication([])

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  [OK] " if cond else "  [FAIL] ") + name
          + ("  " + detail if detail else ""))


import gui.wall as W                                        # noqa: E402

# 不许把测试写进用户真实配置（⛔ hosts.json 也要挡：
#   第一版只挡了 save_view，结果测试机器被写进真实 hosts.json，
#   第二轮 added=0、消息不出 —— 测试自己污染了自己）。
# ⛔ save/load 必须成对换到**内存层**：只挡 save 的话 reload_cams() 从
#   磁盘重读会把刚合并的机器冲掉（判据就变成假失败）。
_MEM_HOSTS = None
_real_load_hosts = W.load_hosts
_real_save_hosts = W.save_hosts


def _mem_load():
    return list(_MEM_HOSTS) if _MEM_HOSTS is not None else _real_load_hosts()


def _mem_save(rows):
    global _MEM_HOSTS
    _MEM_HOSTS = list(rows or [])


W.save_view = lambda view: None
W.load_hosts = _mem_load
W.save_hosts = _mem_save
_real_load = W.load_view
W.load_view = lambda: {**_real_load(), "autoScan": True}

# 假扫描线程：记录起扫、可控地交结果（照抄替身铁律：借真实调用序列）
ROWS_A = [{"name": "后上线机器", "ip": "203.0.113.77", "port": 27610,
           "screen": [1920, 1080], "backend": "dxgi", "via": "udp"}]


class _StubScan(QObject):
    done = Signal(object)
    started = []

    def __init__(self, ports, token, parent=None):
        super().__init__(parent)
        self.ports = ports
        self._running = False
        _StubScan.started.append(self)

    def start(self):
        self._running = True

    def isRunning(self):
        return self._running

    def finish(self, rows):
        self.done.emit(rows)
        self._running = False


def pump(sec=0.3):
    from time import time as _t, sleep
    dl = _t() + sec
    while _t() < dl:
        _app.processEvents()
        sleep(0.01)


def drain_startup_scan():
    """把 __init__ 里 singleShot(600ms) 的开墙扫描跑到完，免得它插进后面
    各节的时序（覆盖结果消息 / 占住重叠防护）。"""
    pump(0.8)
    while _StubScan.started and _StubScan.started[-1].isRunning():
        _StubScan.started[-1].finish([])
        pump(0.2)


_orig_scan = W.ScanThread
try:
    # ================================================ 1. 定时器接线
    print("\n=== 1. 周期扫描定时器必须真的接好并跑起来 ===")
    W.ScanThread = _StubScan
    w = W.CameraWallWindow()
    w.show()
    drain_startup_scan()
    _StubScan.started.clear()
    check("_scan_timer 存在且在跑",
          getattr(w, "_scan_timer", None) is not None
          and w._scan_timer.isActive())
    check(f"间隔 == SCAN_PERIOD_SEC({W.SCAN_PERIOD_SEC}s)",
          w._scan_timer.interval() == int(W.SCAN_PERIOD_SEC * 1000),
          f"实际 {w._scan_timer.interval()}ms")

    # ================================================ 2. 后上线的机器进墙
    print("\n=== 2. 后上线的被控端：一轮扫描后必须出现在墙上 ===")
    _StubScan.started.clear()
    w._auto_scan()                       # 手动触发一轮（与定时器同一入口）
    check("扫描线程起了 1 个", len(_StubScan.started) == 1,
          f"{len(_StubScan.started)}")
    st = _StubScan.started[0]
    st.finish(ROWS_A)
    pump(0.4)
    ips = {str(h.get("ip")) for h in w.hosts}
    check("新机器进了 hosts", "203.0.113.77" in ips, str(ips)[-80:])
    check("状态栏报了新机器",
          "1 台" in w.statusBar().currentMessage(),
          w.statusBar().currentMessage())

    # ================================================ 3. 扫描重叠防护
    print("\n=== 3. 上一轮没扫完 → 绝不能起第二个扫描线程 ===")
    before = len(_StubScan.started)
    w._auto_scan()                       # st 已 finish，可以再起
    st2 = _StubScan.started[-1] if len(_StubScan.started) > before else None
    check("上一轮结束后能再起一轮", st2 is not None)
    if st2:
        w._auto_scan()                   # st2 还在"跑"
        check("进行中不重复起扫",
              len(_StubScan.started) == before + 1,
              f"{len(_StubScan.started)} vs {before + 1}")
        st2.finish([])

    # ================================================ 4. 周期扫描的安静
    print("\n=== 4. 周期扫描没扫到新机器 → 状态栏安静（不刷屏）===")
    pump(0.2)
    w.statusBar().showMessage("守门员消息", 8000)
    w._auto_scan(quiet=True)
    st3 = _StubScan.started[-1]
    st3.finish([])                       # 什么都没扫到
    pump(0.4)
    msg = w.statusBar().currentMessage()
    check("没有'没有新机器'刷屏", "没有新机器" not in msg, repr(msg))

    # ================================================ 5. 关掉开关
    print("\n=== 5. 关掉自动扫描 → 定时器必须真的停 ===")
    n0 = len(_StubScan.started)
    w.toggle_auto_scan(False)
    check("定时器停了", not w._scan_timer.isActive())
    w._auto_scan()
    check("关掉后手动入口也不再起扫", len(_StubScan.started) == n0)
    w.toggle_auto_scan(True)
    check("再打开 → 定时器恢复", w._scan_timer.isActive())
    pump(0.2)
    check("再打开 → 立即补扫一轮", len(_StubScan.started) == n0 + 1)
finally:
    W.ScanThread = _orig_scan
    W.load_view = _real_load
    try:
        w.close()
    except Exception:
        pass

# ================================================ 6. 回退自证
print("\n=== 6. 回退自证：扫描永不回结果 → 后上线机器不出现（判据有效）===")


class _SilentScan(_StubScan):
    def finish(self, rows):
        pass                             # 永不交结果（模拟扫描坏掉）


W.ScanThread = _SilentScan
try:
    w2 = W.CameraWallWindow()
    w2.hosts = []
    w2._auto_scan()
    _StubScan.started[-1].finish(ROWS_A)   # _SilentScan 吞掉
    pump(0.3)
    check("结果被吞 → 机器不出现（判据有测力）",
          all(str(h.get("ip")) != "203.0.113.77" for h in w2.hosts))
finally:
    W.ScanThread = _orig_scan
    try:
        w2.close()
    except Exception:
        pass

print(f"\n结果：{len(PASS)}/{len(PASS) + len(FAIL)}")
if FAIL:
    print("失败项：", FAIL)
    sys.exit(1)
