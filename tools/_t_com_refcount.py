"""_t_com_refcount —— 判据：COM 引用必须归还，提交内存不得单调增长。

⛔⛔ 真 BUG 回归锁（2026-11-12 用户实测「ControlWallHost 子进程泄漏
   33GB 提交内存、撑爆 RAM+pagefile 上限」）：
   cwmf.sample_bytes() 用 GetBufferByIndex/ConvertToContiguousBuffer 拿到
   IMFMediaBuffer*（caller-owned、已 AddRef），只读不 Release。MFObj 没有
   __del__，Python 作用域结束只丢掉一个整数地址 → 引用计数永久 +1 →
   每帧整个 buffer backing (0.2~8.3MB) 无法释放。被控端 /stream?codec=h264
   每帧必调 drain→sample_bytes，60fps 下 1~几十分钟吃满 35GB 提交上限。

   历史误判要记住：「GetBufferByIndex 是借用指针、放会堆损坏」是错的 ——
   当年炸的是给 MFObj 加全局 __del__，把 drain 里已显式释放过的
   ob.pSample 又放一次（双释放）。本判据 C 组显式 release 且不崩即证。

判据（外部可观测 = 进程 PrivateUsage/Commit Charge，不是「没抛异常」）：
   A 组 make_sample + s.release()                      → 基线，应持平
   B 组 make_sample + cwmf.sample_bytes(s) + s.release() → 修复后必须持平
   C 组 独立复刻一份「读+release」                    → 持平且不崩
   每轮 256KB × 220 轮；漏一个引用 = +56MB，一眼可辨。
   再加 AST 静态锁：所有 COM/D3D11 释放点与重建冷却都不许被改回去。
"""

import ast
import ctypes
import os
import sys
from ctypes import (HRESULT, POINTER, byref, c_uint32, c_void_p,
                    wintypes)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

MB = 1024 * 1024
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"   {detail}" if detail else ""), flush=True)


# ---------------------------------------------------------------- 内存测量
class PMC_EX(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
    ] + [(n, ctypes.c_size_t) for n in (
        "PeakWorkingSetSize", "WorkingSetSize",
        "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
        "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
        "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]


def commit_bytes():
    """进程提交内存（Windows pagefile/PrivateUsage），字节。"""
    try:
        import psutil
        return int(psutil.Process(os.getpid()).memory_info().pagefile)
    except Exception:
        pass
    p = PMC_EX()
    p.cb = ctypes.sizeof(p)
    api = ctypes.windll.psapi.GetProcessMemoryInfo
    api.argtypes = [wintypes.HANDLE, POINTER(PMC_EX), wintypes.DWORD]
    api.restype = wintypes.BOOL
    k32 = ctypes.windll.kernel32.GetCurrentProcess
    k32.restype = wintypes.HANDLE
    if not api(k32(), byref(p), p.cb):
        raise RuntimeError("GetProcessMemoryInfo failed")
    return int(p.PrivateUsage)


def read_with_release(s):
    """独立复刻 sample_bytes：读完显式归还 caller-owned buffer 引用。"""
    bufp = c_void_p()
    rc = s.call(40, HRESULT, (c_uint32, POINTER(c_void_p)), 0, byref(bufp))
    if rc != 0:
        rc = s.call(41, HRESULT, (POINTER(c_void_p),), byref(bufp))
        if rc != 0:
            return b""
    if not bufp.value:
        return b""
    import cwmf
    buf = cwmf.MFObj(bufp.value)
    try:
        n = c_uint32()
        buf.call(5, HRESULT, (POINTER(c_uint32),), byref(n))
        if not n.value:
            return b""
        ptr = c_void_p()
        mx = c_uint32()
        cur = c_uint32()
        buf.call(3, HRESULT, (POINTER(c_void_p), POINTER(c_uint32),
                              POINTER(c_uint32)),
                 byref(ptr), byref(mx), byref(cur))
        try:
            return ctypes.string_at(ptr, min(n.value, 16))
        finally:
            buf.call(4, HRESULT, ())
    finally:
        buf.release()


def run(label, mode, n=220, size=256 * 1024):
    import cwmf
    for _ in range(10):                      # 预热，排除首次 MF/堆固定开销
        s = cwmf.make_sample(b"\x5a" * 1024, 0, 1)
        if s is None:
            raise RuntimeError("MFCreateSample 失败，环境不支持 MF")
        if mode == "B":
            cwmf.sample_bytes(s)
        elif mode == "C":
            read_with_release(s)
        s.release()
    before = commit_bytes()
    for i in range(n):
        s = cwmf.make_sample(b"\x5a" * size, i, 1)
        if s is None:
            raise RuntimeError(f"MFCreateSample 在第 {i} 轮失败")
        if mode == "B":
            cwmf.sample_bytes(s)
        elif mode == "C":
            read_with_release(s)
        s.release()
    after = commit_bytes()
    delta = after - before
    print(f"    {label}: {before/MB:.1f} -> {after/MB:.1f} MB  "
          f"delta={delta/MB:+.1f} MB ({delta/n/1024:+.1f} KB/轮)", flush=True)
    return delta


# ---------------------------------------------------------------- AST 工具
def parse(path):
    with open(os.path.join(ROOT, path), "r", encoding="utf-8") as f:
        return ast.parse(f.read(), filename=path)


def func_in(tree, name, cls=None):
    if cls is not None:
        node = next((n for n in tree.body if isinstance(n, ast.ClassDef)
                     and n.name == cls), None)
        if node is None:
            return None
        return next((n for n in node.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.name == name), None)
    return next((n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name == name), None)


def calls(node):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def has_call(node, attr, recv=None):
    for c in calls(node):
        f = c.func
        if isinstance(f, ast.Attribute) and f.attr == attr:
            if recv is None or (isinstance(f.value, ast.Name) and f.value.id == recv):
                return True
        # 模块级函数（如 _release_pv(p)）是 ast.Name，不是 ast.Attribute
        if recv is None and isinstance(f, ast.Name) and f.id == attr:
            return True
    return False


def has_name(node, name):
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))


if __name__ == "__main__":
    print("=== 提交内存实测：每轮 256KB IMFSample/Buffer × 220 轮 ===", flush=True)
    try:
        a = run("A 基线(不读样本)", "A")
        b = run("B 真实 cwmf.sample_bytes", "B")
        c = run("C 独立复刻(读+release)", "C")
        check("C1 基线本身不涨（测量链路可信）", abs(a) < 8 * MB,
              f"A={a/MB:+.1f}MB")
        check("C2 ★ sample_bytes 不漏 IMFMediaBuffer（删掉 buf.release 会涨 ~56MB）",
              b < 8 * MB, f"B={b/MB:+.1f}MB")
        check("C3 ★ B 与基线无显著差异", (b - a) < 8 * MB,
              f"B-A={(b-a)/MB:+.1f}MB")
        check("C4 显式 buf.release() 安全且持平（证明是 caller-owned 而非借用）",
              c < 8 * MB, f"C={c/MB:+.1f}MB")
    except Exception as e:
        check("C 组提交内存实测", False, f"{type(e).__name__}: {e}")

    print("=== AST 静态锁（注释里的反例不会被字符串匹配误命中）===", flush=True)
    cw = parse("cwmf.py")
    mf = parse("agent/mfenc.py")
    ag = parse("agent/agent.py")

    sb = func_in(cw, "sample_bytes")
    check("S1 sample_bytes 里 buf.release() 存在",
          sb is not None and has_call(sb, "release", "buf"), "")
    check("S2 sample_bytes 里 string_at 必带 size",
          sb is not None and any(
              isinstance(c, ast.Call) and getattr(c.func, "id", "") == "string_at"
              and len(c.args) >= 2 for c in calls(sb)), "")

    em = func_in(cw, "enum_mfts")
    check("S3 enum_mfts 归还 CoTaskMemFree 数组",
          em is not None and has_call(em, "CoTaskMemFree"), "")
    ms = func_in(cw, "make_sample")
    check("S4 make_sample 早退也归还 IMFSample",
          ms is not None and has_call(ms, "release", "s"), "")

    gcc_close = func_in(mf, "close", "GPUColorConv")
    check("S5 GPUColorConv 有 close()", gcc_close is not None, "")
    check("S6 close() 逐个归还裸 D3D11 指针",
          gcc_close is not None and has_call(gcc_close, "_release_pv"), "")
    host_close = func_in(mf, "close", "H264Host")
    check("S7 H264Host.close() 调用 conv.close()",
          host_close is not None and any(
              isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
              and c.func.attr == "close"
              and isinstance(c.func.value, ast.Attribute)
              and c.func.value.attr == "conv" for c in calls(host_close)), "")
    chl = func_in(mf, "_compile_hlsl")
    check("S8 _compile_hlsl 归还 ID3DBlob",
          chl is not None and has_call(chl, "release", "b"), "")

    feed = func_in(ag, "_h264_feed")
    check("S9 _h264_feed 有失败重建冷却闸",
          feed is not None and has_name(feed, "_h264_fail_at"), "")
    sh = func_in(ag, "_stream_h264")
    check("S10 _stream_h264 设置写超时防僵尸线程",
          sh is not None and has_call(sh, "settimeout"), "")
    sd = func_in(ag, "status_dict")
    check("S11 /status 暴露 commit_mb（远程可观测复发）",
          sd is not None and any(
              isinstance(n, ast.Constant) and n.value == "commit_mb"
              for n in ast.walk(sd)), "")
    cmb = func_in(ag, "_commit_mb")
    check("S12 _commit_mb 走 Windows API 而非 psutil（frozen 下恒 -1 的假开关回归锁）",
          cmb is not None
          and not any(isinstance(n, ast.Import)
                      and any(a.name == "psutil" for a in n.names)
                      for n in ast.walk(cmb))
          and any(isinstance(n, ast.Constant) and n.value == "PrivateUsage"
                  for n in ast.walk(cmb)), "")

    print("", flush=True)
    print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
    for f in FAIL:
        print("  FAILED: " + f, flush=True)
    sys.exit(0 if not FAIL else 1)
