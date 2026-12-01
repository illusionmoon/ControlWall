# -*- coding: utf-8 -*-
"""远程唤醒(WOL) + 开机自启 的判据脚本（被 tools/smoke_test.py 以子进程接入）。

判据原则（这个项目的老规矩）：
  - 不靠"没抛异常"，要**外部可观测**：魔术包的字节内容、广播目标里有没有
    虚拟网段、无 MAC 时界面给没给提示。
  - 不依赖机器真的装了 TUN：用**固定 ipconfig 文本**断言解析结果。
  - 界面判据不落"有没有弹框"（模态框会让无人值守测试永久卡住）→ patch 掉。
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")
#   开发虚拟环境的 PySide6 不带 fonts 目录，用到字体的窗口会往 stderr 打两行
#   "QFontDatabase: Cannot find font directory ..." —— 单独跑本脚本时也会被
#   "stderr 必须干净"这条判据判红。指到系统字体目录，从源头不告警（2026-10-11）。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def ck(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (
        f"   [{detail}]" if detail else ""), flush=True)


FAKE_ZH = """\r
Windows IP 配置\r
\r
以太网适配器 以太网3:\r
\r
   连接特定的 DNS 后缀 . . . . . . . : \r
   物理地址. . . . . . . . . . . . . : A4-BB-6D-11-22-33\r
   IPv4 地址 . . . . . . . . . . . . : 192.168.1.102\r
   子网掩码  . . . . . . . . . . . . : 255.255.255.0\r
\r
未知适配器 singbox_tun:\r
\r
   物理地址. . . . . . . . . . . . . : 02-11-22-33-44-55\r
   IPv4 地址 . . . . . . . . . . . . : 172.18.0.1\r
   子网掩码  . . . . . . . . . . . . : 255.255.255.252\r
\r
以太网适配器 以太网2（已断开）:\r
\r
   物理地址. . . . . . . . . . . . . : 00-00-00-00-00-00\r
"""

FAKE_EN = """\r
Windows IP Configuration\r
\r
Ethernet adapter Ethernet0:\r
\r
   Physical Address. . . . . . . . . : A4-BB-6D-AA-BB-CC\r
   IPv4 Address. . . . . . . . . . . : 10.0.0.5\r
   Subnet Mask . . . . . . . . . . . : 255.255.255.0\r
\r
Unknown adapter singbox_tun:\r
\r
   Physical Address. . . . . . . . . : 02-AA-BB-CC-DD-EE\r
   IPv4 Address. . . . . . . . . . . : 172.18.0.1\r
   Subnet Mask . . . . . . . . . . . : 255.255.255.252\r
"""


def main() -> int:
    from agent import wol as AWOL
    from gui import wol as GWOL

    # ---------- 1. MAC 解析：中文 ipconfig ----------
    rows = AWOL._parse_ipconfig_all(FAKE_ZH)
    macs = [r["mac"] for r in rows]
    ck("中文 ipconfig 能解析出物理网卡 MAC", "A4-BB-6D-11-22-33" in macs, str(macs))
    ck("虚拟网卡(singbox_tun)的 MAC 必须被剔除",
       all("02-11-22-33-44-55" != m for m in macs), str(macs))
    ck("全 0 的 MAC 必须被剔除（不是可用物理地址）",
       all(m.replace("-", "") != "000000000000" for m in macs), str(macs))
    ck("解析结果带 IP（供主控端按网段选广播口）",
       any(r.get("ip") == "192.168.1.102" for r in rows), str(rows))

    # ---------- 2. 英文 ipconfig ----------
    rows_en = AWOL._parse_ipconfig_all(FAKE_EN)
    ck("英文 ipconfig 同样解析得出", "A4-BB-6D-AA-BB-CC" in
       [r["mac"] for r in rows_en], str([r["mac"] for r in rows_en]))

    # ---------- 3. 魔术包结构 ----------
    pkt = GWOL.magic_packet("A4-BB-6D-11-22-33")
    raw = bytes.fromhex("A4BB6D112233")
    ck("魔术包长度必须是 6+96=102 字节", len(pkt) == 102, str(len(pkt)))
    ck("魔术包前 6 字节必须是 0xFF", pkt[:6] == b"\xff" * 6)
    ck("魔术包后 96 字节必须是 MAC×16", pkt[6:] == raw * 16)
    ck("非法 MAC 不产生包（不能发出垃圾广播）",
       GWOL.magic_packet("not-a-mac") == b"")

    # ---------- 4. MAC 归一化 ----------
    ck("MAC 归一化：带连字符", GWOL.normalize_mac("a4-bb-6d-11-22-33")
       == "A4-BB-6D-11-22-33")
    ck("MAC 归一化：带冒号", GWOL.normalize_mac("A4:BB:6D:11:22:33")
       == "A4-BB-6D-11-22-33")
    ck("MAC 归一化：无分隔", GWOL.normalize_mac("a4bb6d112233")
       == "A4-BB-6D-11-22-33")
    ck("MAC 归一化：长度不对判无效", GWOL.normalize_mac("A4-BB-6D") == "")

    # ---------- 5. 广播目标：必须排除虚拟网段 ----------
    import gui.wol as wol_mod
    orig = wol_mod.local_networks
    try:
        # 假装有两张卡：真局域网 + TUN 的 /30
        wol_mod.local_networks = lambda include_virtual=False: [
            (0xC0A80100, 0xFFFFFF00, 0xC0A80116),      # 192.168.1.0/24
            (0xAC120000, 0xFFFFFFFC, 0xAC120001),      # 172.18.0.0/30 (TUN)
        ]
        tg = GWOL.broadcast_targets()
        ck("广播目标含真网段广播地址", "192.168.1.255" in tg, str(tg))
        ck("广播目标含全局广播 255.255.255.255", "255.255.255.255" in tg, str(tg))
        ck("⛔ 广播目标绝不能含 TUN 网段（往那发等于喂给 sing-box）",
           all(not t.startswith("172.18.") for t in tg), str(tg))
    finally:
        wol_mod.local_networks = orig

    # ---------- 6. 真发一次包（可观测：不报错 + 报了几个） ----------
    r = GWOL.wake("A4-BB-6D-11-22-33")
    ck("wake() 不静默：返回可观测的发包统计",
       isinstance(r, dict) and "sent" in r and "targets" in r, str(r))
    ck("wake() 至少发出一个包", bool(r.get("ok")) and int(r.get("sent", 0)) > 0,
       str(r))
    r2 = GWOL.wake("bad-mac")
    ck("MAC 非法时 wake() 明确失败（不是假装成功）",
       (not r2.get("ok")) and "无效" in str(r2.get("error")), str(r2))

    # ---------- 7. 界面：没有 MAC 时必须给提示，不能什么都不做 ----------
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from gui.wall import CameraWallWindow
    w = CameraWallWindow()
    tips = []
    w._wakeDone.connect(lambda m, ok: tips.append((m, ok)))
    n = w._wake_cams([{"name": "没MAC的机器", "ip": "192.168.1.99"}])
    ck("无 MAC 时唤醒返回 0 台（没发出任何包）", n == 0, str(n))
    ck("⛔ 无 MAC 必须告诉用户原因（不能静默什么都不做）",
       any("MAC" in m for m, _ in tips), str(tips))

    # ---------- 8. 有 MAC 时真的会去发（monkeypatch 断言调用参数） ----------
    called = []
    orig_wake = wol_mod.wake
    try:
        wol_mod.wake = lambda mac, repeats=2: (called.append(mac) or
                                               {"ok": True, "sent": 4,
                                                "targets": ["255.255.255.255"],
                                                "error": ""})
        tips.clear()
        n2 = w._wake_cams([{"name": "0801", "ip": "192.168.1.31",
                            "mac": "a4:bb:6d:11:22:33"}])
        ck("有 MAC 时被计入唤醒目标", n2 == 1, str(n2))
        # 后台线程：给一点时间跑完
        import time
        for _ in range(50):
            app.processEvents()
            if called:
                break
            time.sleep(0.05)
        ck(" wake() 真的被调用（不是只更新了 UI）", bool(called), str(called))
        ck("传给 wake() 的 MAC 已归一化",
           called and called[0] == "A4-BB-6D-11-22-33", str(called))
        for _ in range(60):
            app.processEvents()
            if tips:
                break
            time.sleep(0.05)
        ck("唤醒完成要有回执（用户看得到结果）", bool(tips), str(tips))
        ck("回执说明开机需要时间（别让人以为失败了）",
           any("秒" in m for m, _ in tips), str(tips))
    finally:
        wol_mod.wake = orig_wake

    # ---------- 9. 编辑框：非法 MAC 必须被拦下（判据落字段，不落弹框） ----------
    from gui.dialogs import AddHostDialog
    import gui.dialogs as dlg_mod
    from unittest import mock
    with mock.patch.object(dlg_mod.QMessageBox, "warning", lambda *a, **k: None):
        d = AddHostDialog(host={"name": "x", "ip": "192.168.1.5", "port": 27610})
        d.ed_mac.setText("乱写的MAC")
        d._accept()
        ck("非法 MAC 被拦下（不写入结果）", bool(d._bad_mac), str(d._bad_mac))
        ck("非法 MAC 时不关闭对话框（_result 仍为空）", d._result is None)
        d2 = AddHostDialog(host={"name": "y", "ip": "192.168.1.106", "port": 27610})
        d2.ed_mac.setText("a4:bb:6d:11:22:33")
        d2._accept()
        ck("合法 MAC 被接受并归一化",
           (d2._result or {}).get("mac") == "A4-BB-6D-11-22-33",
           str(d2._result))

    # ---------- 10. 主控端开机自启：读写闭环（用假的 winreg，绝不动真注册表） ----------
    from gui import autostart as AST
    with mock.patch.object(AST, "_winreg", return_value=None):
        ok, msg = AST.enable()
        ck("非 Windows（无 winreg）时自启明确失败而不是假装成功",
           (not ok) and "Windows" in msg, str(msg))
    ck("自启命令行在非冻结模式下指向 wall_main.py",
       "wall_main" in AST.command_line() or AST.command_line().endswith('exe"'),
       AST.command_line())
    ck("主控端自启用的注册表名与别控端不同（不能互相覆盖）",
       AST.VALUE_NAME == "ControlWallWall", AST.VALUE_NAME)
    try:
        import agent.autostart as AAST
        ck("被控端自启注册表名 = ControlWallHost",
           AAST.VALUE_NAME == "ControlWallHost", AAST.VALUE_NAME)
    except Exception as e:
        ck("被控端自启注册表名 = ControlWallHost", False, str(e))

    # ---------- 11. 真实本机：能取到 MAC（前提守卫：机器没网卡就跳过） ----------
    macs_real = AWOL.local_macs()
    if macs_real:
        ck("真实机器上能枚举到网卡 MAC", bool(macs_real[0].get("mac")),
           str(macs_real[:2]))
        ck("primary_mac() 返回非空", bool(AWOL.primary_mac()),
           AWOL.primary_mac())
    else:
        print("  跳过  真实机器 MAC 枚举（这台机器 ipconfig 解析不出，环境原因）")

    try:
        w.close()
    except Exception:
        pass
    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    for f in FAIL:
        print("  失败：" + f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
