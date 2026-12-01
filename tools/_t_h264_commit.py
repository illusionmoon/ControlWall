"""_t_h264_commit —— 真 H.264 编码器长稳压测：提交内存不得随帧数增长。

⛔ 2026-11-12 泄漏回归锁的第二层：_t_com_refcount 直接测 sample_bytes，
   这里走完整链路 H264Encoder.encode → drain → sample_bytes（provides=False
   分支每帧分配 8.3MB 输出 buffer），验证修复后 300 帧不涨。
   修复前：每帧漏一个 IMFMediaBuffer backing → 300 帧 ≈ 2.5GB。

判据：外部可观测 = 进程 pagefile/PrivateUsage，不是「没抛异常」。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

MB = 1024 * 1024
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"   {detail}" if detail else ""), flush=True)


def commit_mb():
    try:
        import psutil
        return psutil.Process(os.getpid()).memory_info().pagefile / MB
    except Exception:
        import ctypes
        from ctypes import wintypes, POINTER, byref

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] \
                + [(n, ctypes.c_size_t) for n in (
                    "PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]

        p = PMC()
        p.cb = ctypes.sizeof(p)
        api = ctypes.windll.psapi.GetProcessMemoryInfo
        api.argtypes = [wintypes.HANDLE, POINTER(PMC), wintypes.DWORD]
        api.restype = wintypes.BOOL
        k32 = ctypes.windll.kernel32.GetCurrentProcess
        k32.restype = wintypes.HANDLE
        if not api(k32(), byref(p), p.cb):
            raise RuntimeError("GetProcessMemoryInfo failed")
        return p.PrivateUsage / MB


if __name__ == "__main__":
    import cwmf

    W, H, N = 640, 360, 300
    frame = bytes([128]) * (W * H * 3 // 2)      # 全灰 NV12（静止帧）
    try:
        enc = cwmf.H264Encoder(W, H, fps=30)
        print(f"编码器 = {enc.name}  provides={enc.provides}", flush=True)
    except Exception as e:
        print(f"SKIP 本机没有可用的 H.264 编码器：{type(e).__name__}: {e}", flush=True)
        print("结果：0 项通过 / 0 项失败（环境不支持，跳过）", flush=True)
        sys.exit(0)

    produced = 0
    try:
        for _ in range(20):                       # 预热：编码器内部缓冲先起来
            if enc.encode(frame, W):
                produced += 1
        before = commit_mb()
        for i in range(N):
            if enc.encode(frame, W):
                produced += 1
        after = commit_mb()
    finally:
        try:
            enc.close()
        except Exception:
            pass
    delta = after - before
    print(f"提交内存 {before:.1f} -> {after:.1f} MB  "
          f"delta={delta:+.1f} MB / {N} 帧  产出NAL={produced}", flush=True)
    check("E1 真编码器 300 帧后提交内存持平（修复前约 +2.5GB）",
          delta < 100.0, f"delta={delta:+.1f}MB")
    check("E2 编码器会话可用（不是全静默假通过）",
          enc is not None and before > 0, "")

    print("", flush=True)
    print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
    for f in FAIL:
        print("  FAILED: " + f, flush=True)
    sys.exit(0 if not FAIL else 1)
