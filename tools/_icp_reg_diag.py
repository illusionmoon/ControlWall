# -*- coding: utf-8 -*-
"""枚举 Control\\Class 实际内容 + 全盘找驱动文件。

上一条诊断里 Keyboard/Mouse 设备类的 UpperFilters 键直接"找不到"，
这在真实 Windows 上不可能（{4d36e96b-...} 永远存在）。要搞清是
环境异常还是我路径写错了。
"""
import glob
import os
import winreg

print("=== 枚举 HKLM\\SYSTEM\\CCS\\Control\\Class 的子键（前 12 个）===")
try:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SYSTEM\CurrentControlSet\Control\Class") as k:
        i = 0
        names = []
        while True:
            try:
                names.append(winreg.EnumKey(k, i))
                i += 1
            except OSError:
                break
        print(f"共 {len(names)} 个")
        for n in names[:12]:
            print("  ", n)
except Exception as e:
    print("ERR", e)

print()
print("=== 用 winreg 的常量方式打开键盘类（不带花括号）===")
KB_GUID = "{4d36e96b-e325-11ce-bfc1-08002be10318}"
for probe in (KB_GUID, KB_GUID.lower(), "4d36e96b-e325-11ce-bfc1-08002be10318"):
    p = r"SYSTEM\CurrentControlSet\Control\Class" + "\\" + probe
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, p) as k:
            vals = []
            j = 0
            while True:
                try:
                    vals.append(winreg.EnumValue(k, j)[:2])
                    j += 1
                except OSError:
                    break
        print(f"  {probe[:20]:22s} ✔ 键存在，{len(vals)} 个值")
        for name, v in vals:
            if "Filter" in name:
                print(f"      {name} = {v}")
    except Exception as e:
        print(f"  {probe[:20]:22s} ✘ {e}")

print()
print("=== 全盘搜驱动文件（限 System32\\drivers 与 System32）===")
pats = [r"C:\Windows\System32\drivers\*.sys"]
for p in pats:
    allsys = glob.glob(p)
    hits = [os.path.basename(x) for x in allsys
            if "nter" in os.path.basename(x).lower()
            or "upper" in os.path.basename(x).lower()
            or "ihelper" in os.path.basename(x).lower()]
    print(f"  {p}  共 {len(allsys)} 个 .sys，匹配: {hits or '无'}")
    recent = sorted(((os.path.getmtime(x), os.path.basename(x)) for x in allsys),
                    reverse=True)[:8]
    print("  最近修改的 .sys:")
    for mtime, nm in recent:
        import datetime
        print(f"      {datetime.datetime.fromtimestamp(mtime):%m-%d %H:%M}  {nm}")

print()
print("=== 服务注册详情（含 ImagePath / Parameters）===")
for n in ("keyboard", "mouse"):
    base = rf"SYSTEM\CurrentControlSet\Services\{n}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as k:
            i = 0
            print(f"  [{n}]")
            while True:
                try:
                    nm, v, _ = winreg.EnumValue(k, i)
                    print(f"      {nm} = {v!r}")
                    i += 1
                except OSError:
                    break
    except Exception as e:
        print(f"  {n} ERR {e}")
    for sub in ("Parameters", ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base + "\\" + sub) as k:
                i = 0
                print(f"    [{sub}]")
                while True:
                    try:
                        nm, v, _ = winreg.EnumValue(k, i)
                        print(f"        {nm} = {v!r}")
                        i += 1
                    except OSError:
                        break
        except Exception as e:
            pass

print()
print("=== 系统驱动加载状态（sc query）===")
import subprocess
for n in ("keyboard", "mouse"):
    r = subprocess.run(["sc", "query", n], capture_output=True, text=True,
                       encoding="gbk", errors="ignore")
    print(f"  sc query {n}: rc={r.returncode}")
    for line in (r.stdout or "").splitlines():
        if line.strip():
            print("     ", line.strip())