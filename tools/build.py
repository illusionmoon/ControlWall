"""标准打包入口（2026-10-22 起每次打包自动带版本号，别再裸跑 pyinstaller）。

用法（必须用项目 .venv 的 python）：
  .venv/Scripts/python.exe tools/build.py              # 打全部三个
  .venv/Scripts/python.exe tools/build.py wall         # 只打 Wall
  .venv/Scripts/python.exe tools/build.py wall host    # 只打指定目标

做的事：
  1. 重新生成 version.py（BUILD_ID = 打包时刻，精确到分）—— exe 状态栏
     build 标记、崩溃日志每会话的 [build] 横幅、Host 启动行都取自这里。
     ⛔ 这就是"日志跨版本追加时分不清谁写的"的解法：每个进程启动第一行
        先报自己的版本，旧日志里的会话也能按横幅归版。
  2. 依次跑所选 spec 的 pyinstaller。
  3. 打完提醒跑 smoke_test + _scan_global_bug（打包铁律，本脚本不代跑，
     因为 smoke 要真窗口交互的项需人工确认）。
⛔ 打包前确认对应 exe 没在跑（文件被占覆盖会失败）；旧包建议先 mv 进
   dist/backup_*/ 备份目录。
"""
import datetime
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = {
    "wall": "ControlWallWall.spec",
    "host": "ControlWallHost.spec",
    "quiet": "ControlWallHostQuiet.spec",
}


def stamp_version() -> str:
    bid = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    (ROOT / "version.py").write_text(
        "# ⛔ 本文件由 tools/build.py 打包时自动重新生成，手改无意义（会被覆盖）。\n"
        "# BUILD_ID = 打包时刻（精确到分），exe 状态栏 build 标记、崩溃日志会话横幅、\n"
        "# Host 启动行都取自这里。\n"
        f'BUILD_ID = "{bid}"\n',
        encoding="utf-8")
    # PE 版本资源（exe 属性 → 详细信息 → 文件版本）：
    # BUILD_ID "20261023-1600" → FileVersion 2026.10.23.1600（年.月.日.时分）
    y, md = bid.split("-")
    ver4 = f"{int(y[:4])}, {int(y[4:6])}, {int(y[6:8])}, {int(md)}"
    ver_dots = ver4.replace(", ", ".")
    (ROOT / "exe_version.txt").write_text(
        "# ⛔ 由 tools/build.py 生成（PyInstaller version 文件格式）。\n"
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers=({ver4}), prodvers=({ver4}),\n"
        "    mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0,\n"
        "    date=(0, 0),\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([\n"
        "      StringTable('040904B0', [\n"
        "        StringStruct('CompanyName', 'ControlWall'),\n"
        "        StringStruct('FileDescription', 'ControlWall remote screen'),\n"
        f"        StringStruct('FileVersion', '{ver_dots}'),\n"
        "        StringStruct('InternalName', 'ControlWall'),\n"
        "        StringStruct('ProductName', 'ControlWall'),\n"
        f"        StringStruct('ProductVersion', '{ver_dots}'),\n"
        f"        StringStruct('BuildID', '{bid}'),\n"
        "      ])\n"
        "    ]),\n"
        "    VarFileInfo([VarStruct('Translation', [1033, 1200])]),\n"
        "  ]\n"
        ")\n",
        encoding="utf-8")
    return bid


def main() -> int:
    args = [a.lower() for a in sys.argv[1:]] or list(TARGETS)
    bad = [a for a in args if a not in TARGETS]
    if bad:
        print(f"未知目标：{bad}（可选：{list(TARGETS)}）")
        return 2
    bid = stamp_version()
    print(f"[build] BUILD_ID = {bid}", flush=True)
    for a in args:
        print(f"[build] === {TARGETS[a]} ===", flush=True)
        r = subprocess.run([sys.executable, "-m", "PyInstaller",
                            TARGETS[a], "--noconfirm"], cwd=str(ROOT))
        if r.returncode != 0:
            print(f"[build] {a} 打包失败 rc={r.returncode}", flush=True)
            return r.returncode
    _copy_driver()
    print(f"[build] 完成 version={bid}。打完必跑：smoke_test + _scan_global_bug。", flush=True)
    return 0


def _copy_driver() -> None:
    """把 driver/ 随包分发到 dist/driver/（exe 旁边）。

    ⛔ 这是被控端「安装内核组件」能点得动的关键：agent/driver_setup.py 的
    _installer_path() 在 frozen 模式下**优先**找 exe 同目录的
    driver/install-interception.exe（外部文件）。spec 只是把 driver 打进 exe
    内部资源（onefile 兜底），真正随包分发的是这里 —— 少了它，用户点安装
    就弹「找不到内置安装器」。
    """
    src = ROOT / "driver"
    if not src.is_dir():
        print("[build] 跳过 driver 拷贝：仓库 driver/ 不存在", flush=True)
        return
    dst = ROOT / "dist" / "driver"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    n = len(list(dst.iterdir()))
    print(f"[build] 已拷贝 driver/ → dist/driver/（{n} 项）", flush=True)


if __name__ == "__main__":
    sys.exit(main())
