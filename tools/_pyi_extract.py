"""_pyi_extract —— 从 PyInstaller onefile exe 里抽出 PYZ 内的模块（.pyc）。

用途（2026-10-21「原画闪退」排查）：用户机器上跑的是 21:18 的旧 Wall build，
本地 dist 里只有 22:34 的新 build。要拿**用户那份旧代码**做 A/B 复现，就得把
旧 exe 里的模块解出来和新的对比、并直接加载运行。

⛔ 格式（PyInstaller 6.22，照 venv 里 PyInstaller/archive/readers.py 与
   loader/pyimod01_archive.py 抄的，别手猜）：
   - onefile = [bootloader][CArchive(PKG)][cookie 88B]
   - cookie: '!8sIIII64s' = magic, archive_length, toc_offset, toc_length,
     pyvers, pylib_name；archive_start = cookie起点+88-archive_length
   - CArchive TOC 是**二进制**（!IIIIBc + 名字），不是 marshal
   - 'z' 项 = PYZ：PYZ\\0 magic + py Magic(4B) + toc_offset(4B)；
     TOC 是 marshal dict {name: (typecode, offset, length)}；
     每条目 zlib 压过的 marshal code object
⛔ 直接复用 PyInstaller 自己的 reader，零格式风险。
⛔ 只读 exe。解出物放 tools/_extract_<tag>/ 供对照/复现。
"""

import marshal
import os
import sys

# 借用 venv 里 PyInstaller 6.22 的官方 reader
from PyInstaller.archive.readers import CArchiveReader
from PyInstaller.loader.pyimod01_archive import ZlibArchiveReader

# PYZ 条目类型（pyimod01_archive：0=模块 1=包 3=命名空间包）
PYZ_ITEM_MODULE = 0
PYZ_ITEM_PKG = 1
PYZ_ITEM_NSPKG = 3


def extract(exe_path: str, out_dir: str, only=None):
    print(f"读 {exe_path} …")
    pkg = CArchiveReader(exe_path)
    print(f"CArchive: {len(pkg.toc)} 项；选项: {pkg.options}")
    os.makedirs(out_dir, exist_ok=True)
    got = {}
    for name, (off, dlen, ulen, cflag, typecode) in pkg.toc.items():
        if typecode != "z":
            continue
        # PYZ 起点 = archive_start + off；reader 要绝对路径，用文件+偏移形式
        pyz = ZlibArchiveReader(exe_path, pkg._start_offset + off)
        print(f"PYZ「{name}」内 {len(pyz.toc)} 个模块")
        for mname, (mtype, moff, mlen) in pyz.toc.items():
            if only and not any(k in mname for k in only):
                continue
            with open(exe_path, "rb") as f:
                f.seek(pkg._start_offset + off + moff)
                blob = f.read(mlen)
            import zlib
            raw = zlib.decompress(blob)
            if mtype in (PYZ_ITEM_MODULE, PYZ_ITEM_PKG):
                code = marshal.loads(raw)
                fn = os.path.join(out_dir, mname.replace(".", os.sep) + ".pyc")
                os.makedirs(os.path.dirname(fn), exist_ok=True)
                with open(fn, "wb") as g:
                    g.write(raw)
                got[mname] = fn
    print(f"解出 {len(got)} 个模块 → {out_dir}")
    return got


if __name__ == "__main__":
    exe = sys.argv[1]
    out = sys.argv[2]
    only = sys.argv[3:] or None
    extract(exe, out, only)
