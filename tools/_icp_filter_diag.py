# -*- coding: utf-8 -*-
"""检查 Interception 过滤器是否真的挂进设备栈。

create_context() 返回非空 只说明驱动加载了；过滤器是否挂在
Keyboard/Mouse 设备类的 UpperFilters 上，才决定收不收得到事件。
"""
import ctypes
import winreg

print("当前进程管理员 =", bool(ctypes.windll.shell32.shell32 if False else
                               ctypes.windll.shell32.IsUserAnAdmin()))
print()

CLASSES = {
    "Keyboard": "{4d36e96b-e325-11ce-bfc1-08002be10318}",
    "Mouse": "{4d36e96f-e325-11ce-bfc1-08002be10318}",
    "HIDClass": "{745a17a0-74d3-11d0-b6fe-00a0c90f57da}",
}
BASE = r"SYSTEM\CurrentControlSet\Control\Class"

print("=== 设备类 UpperFilters（驱动装好后这里应出现过滤驱动名）===")
for nm, guid in CLASSES.items():
    path = BASE + "\\" + guid
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            uf = winreg.QueryValueEx(k, "UpperFilters")[0]
            lf = winreg.QueryValueEx(k, "LowerFilters")[0]
        print(f"{nm:10s} Upper={uf}   Lower={lf}")
    except Exception as e:
        print(f"{nm:10s} ERR {e}")

print()
print("=== keyboard / mouse 服务 DisplayName（安装器应改过）===")
for n in ("keyboard", "mouse"):
    p = rf"SYSTEM\CurrentControlSet\Services\{n}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, p) as k:
            dn = winreg.QueryValueEx(k, "DisplayName")[0]
            st = winreg.QueryValueEx(k, "Start")[0]
            ty = winreg.QueryValueEx(k, "Type")[0]
        print(f"{n:9s} Start={st} Type={ty} DisplayName={dn!r}")
    except Exception as e:
        print(f"{n:9s} ERR {e}")

print()
print("=== 驱动设备对象是否存在 ===")
import glob
import os
for pat in (r"C:\Windows\System32\drivers\*interception*",
            r"C:\Windows\System32\drivers\*upper*",
            r"C:\Windows\System32\drivers\*ihelper*"):
    hit = glob.glob(pat)
    if hit:
        for p in hit:
            print(" ", os.path.basename(p), os.path.getsize(p), "bytes")
    else:
        print("  (无)", pat.split("\\")[-1])