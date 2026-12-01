"""_t_drain_release —— 判据：cwmf.drain 对拿到的样本必须**只 release 一次**。

⛔⛔ 真 BUG 回归锁（2026-10-21 用户实测「控制端选原画就闪退」的根因）：
   用户机器上的 Wall 是 21:18 build。那份 cwmf.drain 在 provides=False
   分支（MS H.264 解码器正是这一支：不提供样本、用调用方传入的）写了：
       out.append(sample_bytes(MFObj(ob.pSample)))
       MFObj(ob.pSample).release()        # 释放 1
       if sample is not None:
           sample.release()               # ob.pSample 就是 sample 本体 → 又放 1 次
   同一指针 release 两次：第一次引用计数归零、对象已析构，第二次在**已释放
   内存上调 vtable** → access violation 0xc0000002 → 整进程猝死。
   本机用用户那份旧 .pyc 复现（faulthandler 实抓）：
       cwmf.py:250 release → cwmf.py:246 call → cwmf.py:431 drain
   修复（22:22，已进 22:34 build）：provides=False 放 sample；
   provides=True 放 ob.pSample —— 二选一，绝不都放。

判据（外部可观测，不靠"没抛异常"）：
   ctypes 搭**假 MFT + 假样本**（真 vtable、真内存），数 Release 次数：
     1) provides=False：Release 计数必须 == 1（==2 就是用户的闪退）
     2) provides=True（MFT 自供样本）：计数同样必须 == 1
     3) sample_bytes 必须真从假缓冲读到数据（证明链路没被桩断）
     4) 桩对象没被多release/漏release（计数恰为 1，不是 0 也不是 3）
⛔ 假对象必须给**真内存**：MFObj 会读对象头 8 字节当 vtable 指针再
   vtbl[idx] 调，Python 属性/闭包都不行。
⛔ 回调必须全局持有引用，否则 ctypes 函数指针内存被回收 → 野调用。
"""

import ctypes
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cwmf

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"   {detail}" if detail else ""), flush=True)


# ---------------------------------------------------------------- 假 COM 件
# 真内存布局：[对象头 8 字节 = vtable 指针][vtable: 函数指针数组]
def make_fake(vtable_fns, n_slots=32):
    addrs = []
    for f in vtable_fns:
        addrs.append(ctypes.cast(f, ctypes.c_void_p).value)
    n = max(n_slots, len(vtable_fns))       # 槽位自适应，别越界
    vtbl = (ctypes.c_void_p * n)(*addrs)
    obj = (ctypes.c_void_p * 1)(ctypes.addressof(vtbl))
    return ctypes.addressof(obj), vtbl, obj      # 三者都要活着


DATA = b"\xde\xad\xbe\xef"


class FakeSample:
    """假 IMFSample：GetBufferByIndex/AddBuffer/Release 全部可数。"""

    def __init__(self):
        self.release_count = 0
        self.addbuf_count = 0
        U32, PV = ctypes.c_uint32, ctypes.c_void_p

        @ctypes.CFUNCTYPE(U32, PV, U32, ctypes.POINTER(PV))     # 40 GetBufferByIndex
        def get_buf(this, idx, out):
            out[0] = self._buf_ptr
            return 0

        @ctypes.CFUNCTYPE(U32, PV, PV)                          # 42 AddBuffer
        def add_buf(this, p):
            self.addbuf_count += 1
            return 0

        @ctypes.CFUNCTYPE(ctypes.c_ulong, PV)                  # 2 Release
        def release(this):
            self.release_count += 1
            return self.release_count

        self._fns = [get_buf, add_buf, release]      # 防回收
        self._buf_ptr = 0
        # vtable 槽位：2=Release，40=GetBufferByIndex，42=AddBuffer
        # ⛔ 槽位必须按 vtable 索引摆：摆错一个字节都不会报错，只是调到
        #    邻居方法（本项目 _Raw 同款坑）。
        self.ptr, self._vtbl, self._obj = make_fake(
            [None] * 2 + [release] + [None] * 37
            + [get_buf] + [None] + [add_buf])

    def set_buffer(self, buf_ptr):
        self._buf_ptr = buf_ptr


class FakeBuffer:
    """假 IMFMediaBuffer：Lock/Unlock/GetCurrentLength。"""

    def __init__(self, data: bytes):
        self.lock_count = 0
        self._data = ctypes.create_string_buffer(data)
        U32, PV = ctypes.c_uint32, ctypes.c_void_p

        @ctypes.CFUNCTYPE(U32, PV, ctypes.POINTER(U32))         # 5 GetCurrentLength
        def get_len(this, out):
            out[0] = len(data)
            return 0

        @ctypes.CFUNCTYPE(U32, PV, ctypes.POINTER(PV),
                          ctypes.POINTER(U32), ctypes.POINTER(U32))  # 3 Lock
        def lock(this, pp, pmax, pcur):
            pp[0] = ctypes.addressof(self._data)
            pmax[0] = len(data)
            pcur[0] = len(data)
            self.lock_count += 1
            return 0

        @ctypes.CFUNCTYPE(U32, PV)                              # 4 Unlock
        def unlock(this):
            return 0

        self._fns = [get_len, lock, unlock]
        # vtable 槽位：3=Lock，4=Unlock，5=GetCurrentLength
        self.ptr, self._vtbl, self._obj = make_fake(
            [None] * 3 + [lock, unlock, get_len])


class FakeXform:
    """假 IMFTransform：只实现 drain 用到的 GetOutputStreamInfo/ProcessOutput。"""

    def __init__(self, provides: bool, out_sample: FakeSample):
        self.provides = provides
        self.out_sample = out_sample
        self.po_calls = 0
        U32, PV = ctypes.c_uint32, ctypes.c_void_p
        INFO = cwmf.OUT_STREAM_INFO
        OB = cwmf.OUT_DATA_BUFFER

        @ctypes.CFUNCTYPE(U32, PV, U32, ctypes.POINTER(INFO))   # 7 GetOutputStreamInfo
        def get_info(this, sid, out):
            out.dwFlags = 0x100 if self.provides else 0
            out.cbSize = 64
            out.cbAlignment = 0
            return 0

        @ctypes.CFUNCTYPE(U32, PV, U32, U32, ctypes.POINTER(OB),
                          ctypes.POINTER(U32))                  # 25 ProcessOutput
        def proc_out(this, sid, nbuf, bufs, status):
            self.po_calls += 1
            if self.po_calls > 1:
                # "没有更多输出"：NVENC 用 E_UNEXPECTED、标准 MFT 用 NEED_MORE
                return cwmf.MF_E_TRANSFORM_NEED_MORE_INPUT
            if self.provides:
                # MFT 自供样本：ob.pSample 换成我的假样本
                bufs[0].pSample = self.out_sample.ptr
            # provides=False：ob.pSample 保持调用方传入的那个（真实语义）
            status[0] = 0
            return 0

        self._fns = [get_info, proc_out]
        self.ptr, self._vtbl, self._obj = make_fake(
            [None] * 7 + [get_info] + [None] * 17 + [proc_out])


# ---------------------------------------------------------------- 桩掉分配
_real_create_sample = cwmf.mf.MFCreateSample
_real_create_buf = cwmf.mf.MFCreateMemoryBuffer
_KEEP = []          # 防回调被回收


def _patch_allocators(factory, buf: FakeBuffer):
    """让 drain 的 MFCreateSample/MFCreateMemoryBuffer 返回假对象。

    ⛔ 必须是 CFUNCTYPE 函数指针，不能是普通 Python 函数：drain 传的是
       byref(p)，普通函数收到的是 CArgObject，ctypes.cast 吃它会直接
       access violation（2026-10-22 实测）；函数指针才会被 ctypes 正确
       转换成指针参数。
    ⛔ MFCreateMemoryBuffer 参数序是 (cbSize, ppBuffer)，写反会
       "expected LP_c_void_p instead of int"。
    ⛔ MFCreateSample 必须**每次返回新样本**：drain 循环每轮都分配一个，
      共用一个假对象会把两轮的释放计数叠一起，判不出"同一轮内放两次"。
    """
    PV = ctypes.POINTER(ctypes.c_void_p)

    @ctypes.CFUNCTYPE(ctypes.c_uint32, PV)
    def fake_sample(pp):
        s = factory()
        pp.contents.value = s.ptr
        return 0

    @ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_uint32, PV)
    def fake_buf(n, pp):
        pp.contents.value = buf.ptr
        return 0

    cwmf.mf.MFCreateSample = fake_sample
    cwmf.mf.MFCreateMemoryBuffer = fake_buf
    _KEEP.append(fake_sample)
    _KEEP.append(fake_buf)


def _restore_allocators():
    cwmf.mf.MFCreateSample = _real_create_sample
    cwmf.mf.MFCreateMemoryBuffer = _real_create_buf


# ---------------------------------------------------------------- 判据
_shared_buf = None                 # run_case 里赋值（各用例独立的假缓冲）


def run_case(provides: bool):
    made = []                       # drain 分配出来的每个假样本（逐个审）

    def factory():
        s = FakeSample()
        s.set_buffer(_shared_buf.ptr)
        made.append(s)
        return s

    global _shared_buf
    _shared_buf = FakeBuffer(DATA)
    out_sample = FakeSample()
    out_sample.set_buffer(_shared_buf.ptr)
    xform = FakeXform(provides, out_sample)
    _patch_allocators(factory, _shared_buf)
    try:
        out = cwmf.drain(cwmf.MFObj(xform.ptr), provides)
    finally:
        _restore_allocators()
    return out, made, out_sample


def main():
    # ---- 1) provides=False（MS H.264 解码器的真实分支）----
    try:
        out, made, _ = run_case(False)
        counts = [s.release_count for s in made]
        check("★ provides=False：drain 分配的每个样本 Release 次数必须恰为 1"
              "（同一轮放 2 次就是 21:18 版的整进程猝退）",
              bool(made) and all(c == 1 for c in counts),
              f"共分配 {len(made)} 个样本，各自 Release 次数={counts}")
        check("★ provides=False：sample_bytes 必须真读到假缓冲数据"
              "（证明链路没被桩断）",
              out == [DATA], f"out={out!r}")
    except Exception as e:
        check("★ provides=False 判据", False, f"{type(e).__name__}: {e}")

    # ---- 2) provides=True（MFT 自供样本）----
    try:
        out, made, out_sample = run_case(True)
        check("★ provides=True：drain 不应自配样本（MFT 提供）",
              not made, f"意外自配 {len(made)} 个")
        check("★ provides=True：MFT 自供样本 Release 次数必须恰为 1",
              out_sample.release_count == 1,
              f"Release x{out_sample.release_count}")
        check("★ provides=True：同样必须读到数据",
              out == [DATA], f"out={out!r}")
    except Exception as e:
        check("★ provides=True 判据", False, f"{type(e).__name__}: {e}")

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
    if FAIL:
        for f in FAIL:
            print("  失败:", f, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
