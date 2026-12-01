# -*- coding: utf-8 -*-
"""端到端真机验收：HTTP 指令 → 被控端注入 → 真实 Windows 桌面响应。

跑法（被控端先在本机起好 agent）：

    .venv/Scripts/python.exe tools/e2e_test.py [ip:port]

它不看代码、不看返回值，只看**真实桌面发生了什么**：
  * 光标是否真的移到指定归一化坐标（读 /status 自证 + 系统光标实测）
  * Win+R 是否真的弹出「运行」对话框（枚举顶层窗口）
  * 键盘大小写/上档符号是否打对（往记事本里打字再 WM_GETTEXT 读回）
  * 鼠标点击/滚轮是否真的下发且不留卡键

退出码 0 = 全部通过。
"""
from __future__ import annotations

import ctypes
import json
import sys
import time
import urllib.request
from ctypes import wintypes

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"
if "://" not in BASE:
    BASE = "http://" + BASE

u = ctypes.WinDLL("user32", use_last_error=True)
WM_GETTEXT, WM_GETTEXTLENGTH, WM_CLOSE = 0x000D, 0x000E, 0x0010
EnumWindows = u.EnumWindows
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
GetWindowTextW = u.GetWindowTextW
GetWindowTextLengthW = u.GetWindowTextLengthW
FindWindowExW = u.FindWindowExW

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   {extra}" if extra else ""))


# 局域网必须直连：机器开着 sing-box / v2rayN / Clash 之类的系统代理时，
# 127.0.0.1 和 192.168.x.x 会被送去代理 → 502 Bad Gateway，误判成被控端挂了。
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))


def inp(op):
    req = urllib.request.Request(BASE + "/input", data=json.dumps(op).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=4) as r:
        return r.read().decode()[:40]


def status():
    with urllib.request.urlopen(BASE + "/status", timeout=4) as r:
        return json.loads(r.read())


def wtext(h):
    n = GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1)
    GetWindowTextW(h, b, n + 1)
    return b.value


def find(part):
    res = []
    EnumWindows(EnumWindowsProc(
        lambda h, l: (res.append(h) if part in wtext(h) else None, True)[1]), 0)
    return res


def kill(proc):
    """强杀进程收尾 —— WM_CLOSE 会弹「是否保存」对话框，反而越关越多。"""
    import subprocess
    subprocess.run(["taskkill", "/F", "/IM", proc], capture_output=True)


print(f"[1] 鼠标移动（目标 {BASE}）")
for tx, ty in ((0.9, 0.9), (0.1, 0.1)):
    inp({"op": "move", "x": tx, "y": ty})
    time.sleep(0.5)
    s = status()
    n = s.get("cursorN")
    ok = n is not None and abs(n[0] - tx) < 0.02 and abs(n[1] - ty) < 0.02
    check(f"光标移到 ({tx},{ty})", ok, f"cursorN={n} cursor={s.get('cursor')}")

print("[2] 键盘：Win+R 真的弹出「运行」对话框")
kill("notepad.exe")            # 清场：残留窗口会让 [3] 读到旧内容，误判为失败
time.sleep(0.5)
inp({"op": "hotkey", "keys": ["win", "r"]})
time.sleep(1.5)
check("弹出「运行」窗口", bool(find("运行")))

print("[3] 键盘：大小写与上档符号（往记事本打字再读回）")
for ch in "notepad":
    inp({"op": "key", "key": ch, "down": True})
    inp({"op": "key", "key": ch, "down": False})
    time.sleep(0.03)
inp({"op": "key", "key": "enter", "down": True})
inp({"op": "key", "key": "enter", "down": False})
time.sleep(2.0)
hs = find("记事本")
check("记事本被打开", bool(hs))
if hs:
    # ⚠ 只认**新开的**那个窗口：残留的旧记事本内容会让断言读到上一轮的结果
    ed = FindWindowExW(hs[-1], None, "Edit", None)
    msg = 'Hello 世界 123!@#'
    for ch in msg:
        inp({"op": "key", "key": ch, "down": True})
        inp({"op": "key", "key": ch, "down": False})
        time.sleep(0.03)
    time.sleep(0.8)
    n = u.SendMessageW(ed, WM_GETTEXTLENGTH, 0, 0)
    b = ctypes.create_unicode_buffer(n + 2)
    u.SendMessageW(ed, WM_GETTEXT, n + 1, ctypes.cast(b, ctypes.c_void_p))
    got = b.value
    check("文本逐字一致（含大写 H 和 !@#）", got.strip() == msg,
          f"发出={msg!r} 读回={got!r}")

print("[4] 鼠标点击/滚轮不留卡键")
inp({"op": "down", "button": "left", "x": 0.5, "y": 0.5})
inp({"op": "up", "button": "left", "x": 0.5, "y": 0.5})
inp({"op": "scroll", "dy": -2, "x": 0.5, "y": 0.5})
time.sleep(0.5)
s = status()
check("点击后无残留按键/钮", s["keys"] == 0 and s["buttons"] == 0,
      f"keys={s['keys']} buttons={s['buttons']}")

print("[5] 清理测试窗口")
kill("notepad.exe")
time.sleep(0.8)
check("测试窗口已关闭", not find("记事本"))

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
for n in FAIL:
    print("  失败：" + n)
sys.exit(1 if FAIL else 0)
