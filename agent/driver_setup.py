# -*- coding: utf-8 -*-
"""Interception 驱动的安装/卸载/状态查询（被控端一键引导用）。

为什么必须自带驱动：Interception 是**内核过滤驱动**，微软没有 WHQL 签名，
官方只发 GitHub release 的源码/编译产物。宏要拿到"无注入标记"的内核级
事件就得装它 —— 让使用者自己去 GitHub 找、还得会开管理员命令行，
等于这个功能交付不了。

三条硬约束（都是驱动本身的性质，不是选择）：
  * 必须管理员 —— 装内核服务要提权；
  * 必须重启 —— 服务 Start=3（demand），装完当次不生效；
  * Secure Boot 打开的机器装不上（未签名驱动被拒）。本机已确认
    Secure Boot=关闭、HVCI=未启用，所以能装。

用法：
    python driver_setup.py status     查看状态
    python driver_setup.py install    安装（需管理员）
    python driver_setup.py uninstall  卸载（需管理员）
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import winreg

MAX_KB = 10          # INTERCEPTION_MAX_KEYBOARD


def _is_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def _driver_files() -> list:
    r"""探测 Interception 的 .sys。

    ⚠ 实测坑：Interception 的安装器**不**释放 interception.sys 之类的独立文件。
    它把驱动注册成 keyboard/mouse 这两个设备类服务的 Upper Filter，
    DisplayName 改成 "Keyboard/Mouse Upper Filter Driver"，
    Start=3（随设备需求启动）。所以判据是注册表 DisplayName，不是文件名 ——
    我一开始按 `drivers\*interception*.sys` 找，结果是"文件缺失"的假告警。
    """
    out = []
    for name in ("keyboard", "mouse"):
        try:
            with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    rf"SYSTEM\CurrentControlSet\Services\{name}") as k:
                dn, _ = winreg.QueryValueEx(k, "DisplayName")
                start, _ = winreg.QueryValueEx(k, "Start")
                if "Upper Filter" in str(dn):
                    out.append((name, str(dn), int(start)))
        except OSError:
            pass
    return out


def _installer_path() -> str:
    """找内置安装器。

    顺序很重要：**随包分发的 driver/ 优先**，最后才回落到仓库内的
    build/_icpdrv（那是开发期下载的，不该在打包后被优先命中 ——
    否则改了 driver/ 里的安装器却仍在用旧的，是很难查的坑）。
    """
    cands = []
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
        cands += [os.path.join(base, "driver", "install-interception.exe")]
        # onefile 模式：driver/ 也被 spec 打进 exe 内部，解压到 sys._MEIPASS，
        # 单独拷 exe（不带外部 driver/）时从这里兜底。
        _meipass = getattr(sys, "_MEIPASS", "")
        if _meipass:
            cands += [os.path.join(_meipass, "driver", "install-interception.exe")]
    here = os.path.dirname(os.path.abspath(__file__))
    cands += [os.path.join(here, "driver", "install-interception.exe"),
              # 本文件在 agent/ 下，而 driver/ 在仓库根 —— 开发期运行要向上找一层
              os.path.join(here, "..", "driver", "install-interception.exe"),
              os.path.join(here, "..", "build", "_icpdrv", "Interception",
                           "command line installer", "install-interception.exe")]
    for c in cands:
        c = os.path.abspath(c)
        if os.path.isfile(c):
            return c
    return ""


def _service_exists(name: str) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SYSTEM\CurrentControlSet\Services\{name}"):
            return True
    except OSError:
        return False


def status() -> dict:
    """驱动状态。分清三种情况 —— 混为一谈会让用户按错误步骤操作。"""
    filters = _driver_files()
    loaded = False
    try:
        from interception import lib as _lib
        ctx = _lib.interception_create_context()
        loaded = bool(ctx)
        if ctx:
            _lib.interception_destroy_context(ctx)
    except Exception:
        loaded = False

    if loaded:
        state = "ready"
        detail = "已安装且已生效（宏会用内核级注入）"
    elif filters:
        state = "installed_needs_reboot"
        detail = "已安装但未生效 —— 需要重启电脑"
    else:
        state = "not_installed"
        detail = "未安装"
    return {
        "state": state, "loaded": loaded,
        "service_registered": bool(filters), "filters": filters,
        "admin": _is_admin(),
        "installer": _installer_path(), "detail": detail,
    }


def _run_installer(arg: str) -> tuple:
    exe = _installer_path()
    if not exe:
        return False, "找不到内置安装器（缺少 driver/install-interception.exe）"
    d = os.path.dirname(exe)
    try:
        r = subprocess.run([exe, arg], cwd=d, capture_output=True, text=True,
                           encoding="gbk", errors="ignore", timeout=180)
        return r.returncode == 0, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return False, f"执行失败：{e}"


def install() -> tuple:
    if not _is_admin():
        return False, "需要管理员权限（装内核服务），请以管理员身份运行"
    ok, msg = _run_installer("/install")
    return ok, msg


def uninstall() -> tuple:
    if not _is_admin():
        return False, "需要管理员权限，请以管理员身份运行"
    ok, msg = _run_installer("/uninstall")
    return ok, msg


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    act = argv[0] if argv else "status"
    st = status()

    if act == "status":
        print(f"状态: {st['state']}")
        print(f"说明: {st['detail']}")
        print(f"管理员: {'是' if st['admin'] else '否'}")
        print(f"服务已注册: {'是' if st['service_registered'] else '否'}")
        print(f"安装器: {st['installer'] or '未找到'}")
        return 0

    if act == "install":
        ok, msg = install()
        print(("✔ " if ok else "✘ ") + (msg or ""))
        if ok:
            print("\n已注册，重启电脑后生效。重启后宏会自动使用内核级注入。")
            print("（未重启也不会失效 —— 会自动回落到 SendInput）")
        return 0 if ok else 1

    if act == "uninstall":
        ok, msg = uninstall()
        print(("✔ " if ok else "✘ ") + (msg or ""))
        if ok:
            print("\n请重启电脑以完全卸载。")
        return 0 if ok else 1

    print("用法: driver_setup.py [status|install|uninstall]")
    return 2


if __name__ == "__main__":
    sys.exit(main())