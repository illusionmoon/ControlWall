# -*- coding: utf-8 -*-
"""端到端判据：墙启动时会自动剔除 hosts.json 里的虚拟网卡（TUN）脏条目。

判据是外部可观测状态：①内存里的 hosts 列表不再含该条目 ②hosts.json 已落盘
③用户能看到的提示文本。不是"调过函数"就算过。
"""
import os
import sys
import json
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

import gui.scan as scan
from gui import wall as W
from gui import store as S

print("本机 TUN 是否开着（虚拟专属地址）:", scan.virtual_only_ips())
if not scan.virtual_only_ips():
    print("SKIP：本机当前没有虚拟网卡，前提不成立（判据不强行生效）")
    sys.exit(0)

hp = Path(S.hosts_path())
bak = hp.read_text(encoding="utf-8") if hp.exists() else None
try:
    dirty = [
        {"name": "脏条目-TUN", "ip": "172.18.0.2", "port": 27610},
        {"name": "脏条目-TUN本机", "ip": "172.18.0.1", "port": 27610},
        {"name": "正常机器", "ip": "192.168.1.115", "port": 27610},
    ]
    hp.write_text(json.dumps(dirty, ensure_ascii=False, indent=2), encoding="utf-8")
    print("写入测试 hosts.json:", [h["ip"] for h in dirty])

    msgs = []

    class FakeBar:
        def showMessage(self, t, *a):
            msgs.append(t)

    fake = types.SimpleNamespace(
        hosts=[], cams=[], selected_index=-1, _view={},
        rebuild_tiles=lambda: None,
        statusBar=lambda: FakeBar(),
    )
    # 调真实方法（不是复刻逻辑）
    W.CameraWallWindow.reload_cams(fake)

    left = [h.get("ip") for h in fake.hosts]
    on_disk = [h.get("ip") for h in json.loads(hp.read_text(encoding="utf-8"))]
    print("剔除后内存 hosts:", left)
    print("剔除后落盘 hosts:", on_disk)
    # 提示走 QTimer.singleShot（构造早期 statusBar 还没建好），必须给事件循环时间
    import time as _t
    _deadline = _t.time() + 2.5
    while _t.time() < _deadline and not msgs:
        app.processEvents()
        _t.sleep(0.05)
    print("界面提示:", msgs)

    ok = True
    ok &= ("172.18.0.2" not in left) and ("172.18.0.1" not in left)
    ok &= "192.168.1.115" in left                      # 正常地址不能误删
    ok &= on_disk == left                             # 必须落盘，否则下次还在
    ok &= any("172.18.0" in m for m in msgs)          # 用户必须看得见
    print("\nRESULT:", "PASS" if ok else "FAIL")
finally:
    if bak is None:
        hp.unlink(missing_ok=True)
    else:
        hp.write_text(bak, encoding="utf-8")
    print("已还原 hosts.json")
