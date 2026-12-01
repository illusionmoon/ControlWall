"""cwmf —— Media Foundation H.264 硬编/硬解（纯 ctypes vtable 直调，零第三方依赖）。

两个使用方：
  - 被控端 `agent/mfenc.py`   → H264Encoder（BGR 帧进、NAL 出）
  - 主控端 `gui/mfdec.py`     → H264Decoder（NAL 进、NV12 帧出）
⛔ 本模块**绝不 import numpy/cv2/PySide6**：Wall 的 exe 一旦 import agent
   就会把 numpy/cv2/dxcam 拖进去（28MB → 87MB）。两边共用同一份 MF 常量与
   vtable 代码，但业务模块各自只依赖本文件。

====================================================================
实测踩过的坑（全部在本机 GTX 1050 Ti 验证过，2026-10-20~21，别重犯）：
1. COM 必须是 MTA：在**任何 MF 调用前**对当前线程 CoInitializeEx(MTA)。
   硬件 MFT 在 STA 下可能直接不干活（RPC_E_CHANGED_MODE 的另一种死法）。
2. `MFTEnumEx` 第一个参数是 GUID **按值**传（不是指针！）。传 byref →
   S_OK 但枚举出 0 个（"成功但啥也没枚举到"，最难查的死法）。
   类型筛选参数反而必须 byref 结构体；`cast(byref(x), c_void_p)` 得到的
   不是可靠地址，别用。
3. NVIDIA / MS 的 H.264 MFT 都是**异步 MFT**：不解锁（属性 store 上
   MF_TRANSFORM_ASYNC=0 + MF_TRANSFORM_ASYNC_UNLOCK=1）→ 所有调用返回
   MF_E_TRANSFORM_ASYNC_LOCKED(0xC00D6D77)，报错长得像"类型不被支持"。
4. 编码器必须**先 SetOutputType 再 SetInputType**：反了报
   MF_E_TRANSFORM_TYPE_NOT_SET(0xC00D6D60)——"我正在设类型"的调用上
   报"类型还没设"，极烧脑。
5. NVENC 输入类型挑食：只给 major/subtype/size/rate/interlace 会被拒，
   要补 MF_MT_DEFAULT_STRIDE（NV12=宽）与 MF_MT_PIXEL_ASPECT_RATIO(1:1)。
6. **MF_MT_FRAME_SIZE 的打包是 `(宽<<32)|高`（宽在高位）**。写反时
   FFmpeg 解出来的帧与源图正好转置（1080宽×1920高）。
7. NVENC 用 E_UNEXPECTED(0x8000FFFF) 表示"没有更多输出"，不是文档里的
   MF_E_TRANSFORM_NEED_MORE_INPUT——drain 循环两个都必须认。
8. ProcessInput 可能回 MF_E_NOTACCEPTING(0xC00D36B5)：标准打法是
   "拉输出→再喂"循环；且重试分支拉出来的输出也必须收。
9. MFT 不提供样本时，调用方必须按 GetOutputStreamInfo.cbSize 分配输出
   缓冲；只建空 sample → ProcessOutput 静默失败 →"解码 0 帧"无报错。
10. MS H.264 解码器**首帧必回 MF_E_TRANSFORM_STREAM_CHANGE(0xC00D6D61)**，
    要按 MSDN 取 GetOutputCurrentType 再 SetOutputType，且可能要重复
    3~5 次才真出帧；DXVA2 预热还要 ~25 帧（喂到出帧为止，别当失败）。
11. MS H.264 解码器在设类型前收 NOTIFY_BEGIN_STREAMING 会直接
    access violation 读 NULL 把整个进程带走。消息必须等类型设好再发。
12. NVENC 对完全相同/时间戳回退的帧直接不产输出（静止跳帧，对产品是
    好事：静止不推帧省带宽）；时间戳必须单调递增。
13. **解码器输出几何：stride=宽（无填充），平面高度 16 对齐**（1080→1088）。
    按紧凑 1080 行读会整幅纵向压缩 0.9927 倍 → PSNR 只有 10dB 的"斜切"。
    实测缓冲 3133440 = 1920×1088×1.5 严丝合缝。
14. HRESULT 必须按**无符号**比：0xC00D36B5 在有符号 int32 下是负数，
    `rc == 0xC00D36B5` 恒假，所有分支一个都进不去。
15. GOP 属性 MF_MT_MAX_KEYFRAME_SPACING 实测被 NVENC 忽略 → 强制关键帧
    只能重建编码器会话（见 H264Encoder.force_keyframe）。
====================================================================
"""

import ctypes
import sys
import time
from ctypes import (POINTER, byref, c_char_p, c_uint32, c_uint64, c_ulong,
                    c_ulonglong, c_void_p, c_wchar_p, cast,
                    create_unicode_buffer, memmove, sizeof, string_at,
                    wstring_at)

# ------------------------------------------------------------------ DLL
mf = ctypes.WinDLL("mfplat")
mf.MFStartup.argtypes = [c_uint32, c_uint32]
mf.MFShutdown.restype = ctypes.c_uint32
mf.MFCreateMediaType.argtypes = [POINTER(c_void_p)]
mf.MFCreateSample.argtypes = [POINTER(c_void_p)]
mf.MFCreateMemoryBuffer.argtypes = [c_uint32, POINTER(c_void_p)]
# ⛔ MFTEnumEx 第一个参数 GUID **按值**传。按值传 GUID 需要 ctypes 的
#    Structure-by-value 支持：给 argtypes[0] 用自定义结构体即可（见 G）。

MF_VERSION = 0x00020070
# ⛔ MFSTARTUP_LITE 实测不能用：LITE 下 MS 解码器 drain 出的样本对象
#    release 直接 access violation（0xc0000002，隔离复现）。
#    普通 MFStartup 与 Qt OpenGL 并发也有段错误（另一个待解问题），
#    所以主控端渲染已改走 CPU 转换 + QImage（见 gui/h264view.py）。

# HRESULT（有符号 32 位，但比较时按无符号）
HRESULT = ctypes.c_int32

S_OK = 0
MF_E_TRANSFORM_NEED_MORE_INPUT = 0xC00D6E72
MF_E_TRANSFORM_STREAM_CHANGE = 0xC00D6D61
MF_E_TRANSFORM_ASYNC_LOCKED = 0xC00D6D77
MF_E_TRANSFORM_TYPE_NOT_SET = 0xC00D6D60
MF_E_INVALIDMEDIATYPE = 0xC00D6D64
MF_E_NOTACCEPTING = 0xC00D36B5
MF_E_INVALIDSTREAMNUMBER = 0xC00D36B8
E_UNEXPECTED = 0x8000FFFF

MFT_ENUM_FLAG_SYNCHRONOUS = 0x0001
MFT_ENUM_FLAG_SOFTWARE = 0x0002
MFT_ENUM_FLAG_HARDWARE = 0x0004
MFT_ENUM_FLAG_SORTANDFILTER = 0x0040
MFT_MESSAGE_SET_D3D_MANAGER = 0x2
MFT_MESSAGE_COMMAND_FLUSH = 0x0
MFT_MESSAGE_COMMAND_DRAIN = 0x1
MFT_MESSAGE_NOTIFY_BEGIN_STREAMING = 0x10000000
MFT_MESSAGE_NOTIFY_START_OF_STREAM = 0x10000003
MFT_OUTPUT_STREAM_PROVIDES_SAMPLES = 0x100


def hr(rc):
    if not rc:
        return "S_OK"
    return f"0x{rc & 0xFFFFFFFF:08X}"


# ------------------------------------------------------------------ GUID
class G(ctypes.Structure):
    _fields_ = [("d", ctypes.c_ubyte * 16)]

    @staticmethod
    def make(s):
        h = s.strip("{}").replace("-", "")
        b = bytes.fromhex(h)
        # GUID 内存布局：Data1/2/3 小端，Data4 原样
        raw = (int.from_bytes(b[0:4], "big").to_bytes(4, "little")
               + int.from_bytes(b[4:6], "big").to_bytes(2, "little")
               + int.from_bytes(b[6:8], "big").to_bytes(2, "little") + b[8:16])
        g = G()
        g.d[:] = (ctypes.c_ubyte * 16).from_buffer_copy(raw)
        return g


GUID_MAJOR = G.make("{48eba18e-f8c9-4687-bf11-0a74c9f96a8f}")      # MF_MT_MAJOR_TYPE
GUID_SUBTYPE = G.make("{f7e34c9a-42e8-4714-b74b-cb29d72c35e5}")    # MF_MT_SUBTYPE
GUID_FRAME_SIZE = G.make("{1652c33d-d6b2-4012-b834-72030849a37d}")  # MF_MT_FRAME_SIZE
GUID_FRAME_RATE = G.make("{c459a2e8-3d2c-4e44-b132-fee5156c7bb0}")  # MF_MT_FRAME_RATE
GUID_AVG_BITRATE = G.make("{20332624-fb0d-4d9e-bd0d-cbf6786c102e}")  # MF_MT_AVG_BITRATE_RATE
GUID_INTERLACE = G.make("{e2724bb8-e676-4806-b4b2-a8d6efb44ccd}")  # MF_MT_INTERLACE_MODE
GUID_MPEG2_PROFILE = G.make("{ad76a80b-2d5c-4e0b-b375-64e520137036}")  # MF_MT_MPEG2_PROFILE
GUID_MAX_KEYFRAME = G.make("{c16eb52b-73a1-476f-8d62-839d6a020652}")  # MF_MT_MAX_KEYFRAME_SPACING
GUID_DEFAULT_STRIDE = G.make("{644b4e48-1e02-4516-b0eb-c01ca9d49ac6}")  # MF_MT_DEFAULT_STRIDE
GUID_PIXEL_ASPECT = G.make("{c1f2e555-9b4c-4b79-9cb1-dbb7e5e5e5e5}")  # MF_MT_PIXEL_ASPECT_RATIO
GUID_NV12 = G.make("{3231564e-0000-0010-8000-00aa00389b71}")
GUID_H264 = G.make("{34363248-0000-0010-8000-00aa00389b71}")
GUID_VIDEO = G.make("{73646976-0000-0010-8000-00aa00389b71}")
GUID_RGB32 = G.make("{00000016-0000-0010-8000-00aa00389b71}")
GUID_D3D_AWARE = G.make("{eaa35c29-775e-488e-9b61-b3283e49583b}")  # MF_SA_D3D_AWARE
GUID_FRIENDLY_NAME = G.make("{314ffbae-5b41-4c95-9c19-4e7d586face3}")
GUID_TRANSFORM_ASYNC = G.make("{f81a699a-649a-497d-8c73-29f8fed6ad7a}")
GUID_TRANSFORM_ASYNC_UNLOCK = G.make("{e5666d6b-3422-4eb6-a421-da7db1f8e207}")

IID_IMFTransform = G.make("{bf94c121-5b05-4e6f-8000-ba598961414d}")

CAT_ENCODER = G.make("{f79eac7d-e545-4387-bdee-d647d7bde42a}")
CAT_DECODER = G.make("{d6c02d4b-6833-45b4-971a-05a4b04bab91}")


class REG_TYPE(ctypes.Structure):
    _fields_ = [("major", G), ("sub", G)]


class OUT_STREAM_INFO(ctypes.Structure):
    _fields_ = [("dwFlags", c_uint32), ("cbSize", c_uint32),
                ("cbAlignment", c_uint32)]


class OUT_DATA_BUFFER(ctypes.Structure):
    _fields_ = [("dwStreamID", c_uint32), ("pSample", c_void_p),
                ("dwStatus", c_uint32), ("pEvents", c_void_p)]


# ⛔ MFTEnumEx：第一个参数 GUID **按值**（argtypes[0]=G，传 G 实例本身，
#    传指针会"S_OK 但枚举出 0 个"）；类型筛选参数必须 POINTER(REG_TYPE)
#    接 byref（cast(byref(x), c_void_p) 得到的不是可靠地址，别用）。
mf.MFTEnumEx.argtypes = [G, c_uint32, POINTER(REG_TYPE), POINTER(REG_TYPE),
                         POINTER(POINTER(c_void_p)), POINTER(c_uint32)]


# ------------------------------------------------------------------ COM
import threading as _threading

_tls = _threading.local()   # ⛔ MFStartup/MFShutdown 是 **per-thread** 的
                            #   COM 服务：计数必须 thread-local！模块级计数
                            #   会让"主线程先探测过 h264_supported"的进程里
                            #   worker 线程跳过自己的 MFStartup → 该线程所有
                            #   MF 调用静默失败（解码 0 帧，无任何报错）。


def ensure_com():
    """把当前线程切到 MTA 并 MFStartup。可重复调用（每线程独立计数）。

    ⛔ 必须在任何 MF 调用之前。硬件 MFT 在 STA 下可能不干活。
    ⛔ 被控端编码器在采集线程、主控端解码器在拉流线程 —— 各自 ensure，
       创建与使用必须在**同一线程**（COM 对象不跨线程裸用）。
    """
    n = getattr(_tls, "mf_started", 0)
    try:
        ctypes.windll.ole32.CoInitializeEx(None, 0)      # 0 = MTA
        # S_OK / S_FALSE(已初始化) 都算成功；RPC_E_CHANGED_MODE 说明
        # 本线程已是别的户型 —— 记录但继续（MF 大多仍可工作）。
    except Exception:
        pass
    _tls.mf_started = n + 1
    if n == 0:
        mf.MFStartup(MF_VERSION, 0)


def release_com():
    n = getattr(_tls, "mf_started", 0)
    if n > 0:
        _tls.mf_started = n - 1
        if _tls.mf_started == 0:
            try:
                mf.MFShutdown()
            except Exception:
                pass


# ------------------------------------------------------------------ MFObj
class MFObj:
    """一个 COM 对象 + 按 vtable 索引直调（不依赖 comtypes）。

    索引 = 3(IUnknown) + 方法在 IDL 里的序号-1：
      IMFAttributes : GetUINT32=7 GetUINT64=8 GetGUID=10
                      GetStringLength=11 GetString=12
                      SetUINT32=21 SetUINT64=22 SetGUID=24
      IMFSample      : GetSampleFlags=33 SetSampleTime=36
                      SetSampleDuration=38 GetBufferByIndex=40
                      ConvertToContiguousBuffer=41 AddBuffer=42
      IMFMediaBuffer : Lock=3 Unlock=4 GetCurrentLength=5 SetCurrentLength=6
      IMFActivate    : ActivateObject=33
      IMFTransform   : GetStreamCount=4 GetStreamIDs=5
                      GetInputStreamInfo=6 GetOutputStreamInfo=7
                      GetAttributes=8 GetInputAvailableType=13
                      GetOutputAvailableType=14 SetInputType=15
                      SetOutputType=16 GetInputCurrentType=17
                      GetOutputCurrentType=18 GetInputStatus=19
                      GetOutputStatus=20 ProcessMessage=23
                      ProcessInput=24 ProcessOutput=25
    """

    def __init__(self, ptr):
        self.p = ptr if isinstance(ptr, ctypes.c_void_p) else ctypes.c_void_p(ptr)

    def call(self, idx, restype, argtypes, *args):
        this = cast(self.p, c_void_p)
        vtbl = cast(this, POINTER(c_void_p))[0]
        # ⛔ HRESULT 当 restype 时 ctypes 见到失败码会**自动抛 OSError**
        #    （MF_E_ATTRIBUTENOTFOUND 这种"正常失败"也会炸）→ 降级成
        #    **无符号** c_uint32 原样返回。必须无符号：0xC00D36B5 这类
        #    失败码在有符号 int32 下是负数，`rc == 0xC00D36B5` 恒为假。
        if restype is HRESULT:
            restype = ctypes.c_uint32
        fn = ctypes.CFUNCTYPE(restype, c_void_p, *argtypes)(
            cast(vtbl, POINTER(c_void_p))[idx])
        return fn(this, *args)

    def release(self):
        try:
            self.call(2, c_ulong, ())
        except Exception:
            pass


# ------------------------------------------------------------------ 属性
def attr_set_guid(mt, key, val):
    return mt.call(24, HRESULT, (POINTER(G), POINTER(G)), byref(key), byref(val))


def attr_set_uint32(mt, key, v):
    return mt.call(21, HRESULT, (POINTER(G), c_uint32), byref(key), v)


def attr_set_uint64(mt, key, v):
    return mt.call(22, HRESULT, (POINTER(G), c_uint64), byref(key), v)


def attr_get_uint32(mt, key):
    v = c_uint32(0)
    rc = mt.call(7, HRESULT, (POINTER(G), POINTER(c_uint32)), byref(key), byref(v))
    return rc, v.value


def attr_get_guid(mt, key):
    buf = (ctypes.c_ubyte * 16)()
    rc = mt.call(10, HRESULT, (POINTER(G), POINTER(ctypes.c_ubyte)),
                 byref(key), buf)
    return rc, bytes(buf)


def attr_get_uint64(mt, key):
    v = c_uint64(0)
    rc = mt.call(8, HRESULT, (POINTER(G), POINTER(c_uint64)), byref(key), byref(v))
    return rc, v.value


def set_size(mt, key, w, h):
    """⛔ MF_MT_FRAME_SIZE 打包 = `(宽<<32)|高`（宽在高位）。

    写反时 NVENC 会把宽高读颠倒（FFmpeg 解出的帧与源图正好转置），
    而 SetInputType 照样回 S_OK —— 完全不报错，只有第三方解码器能发现。
    """
    return attr_set_uint64(mt, key, (w << 32) | h)


def set_ratio(mt, key, num, den):
    """帧率/宽高比打包 = `(分母<<32)|分子`（探针实测、端到端验证过的约定）。"""
    return attr_set_uint64(mt, key, (den << 32) | num)


def make_media_type():
    p = c_void_p()
    rc = mf.MFCreateMediaType(byref(p))
    if rc != 0:
        return None
    return MFObj(p.value)


def friendly_name(act):
    n = c_uint32(0)
    rc = act.call(11, HRESULT, (POINTER(G), POINTER(c_uint32)),
                  byref(GUID_FRIENDLY_NAME), byref(n))
    if rc != 0 or not n.value:
        return "?"
    buf = create_unicode_buffer(n.value + 1)
    got = c_uint32(0)
    rc = act.call(12, HRESULT,
                  (POINTER(G), c_wchar_p, c_uint32, POINTER(c_uint32)),
                  byref(GUID_FRIENDLY_NAME), buf, n.value + 1, byref(got))
    return buf.value if rc == 0 else "?"


def enum_mfts(category, in_sub, out_sub, flags=None):
    """枚举 MFT。⛔ category 按值传；类型筛选 byref 结构体。"""
    tin = REG_TYPE(GUID_VIDEO, in_sub) if in_sub is not None else None
    tout = REG_TYPE(GUID_VIDEO, out_sub) if out_sub is not None else None
    arr = POINTER(c_void_p)()
    cnt = c_uint32(0)
    flags = flags if flags is not None else (
        MFT_ENUM_FLAG_SORTANDFILTER | MFT_ENUM_FLAG_HARDWARE
        | MFT_ENUM_FLAG_SOFTWARE)
    # ⛔ category 按值传 G（argtypes[0]=G），别 cast(byref(...)) ——
    #    实测 cast(byref()) 得到的不是可靠地址，会"S_OK 但枚举出 0 个"。
    rc = mf.MFTEnumEx(category, flags,
                      byref(tin) if tin is not None else None,
                      byref(tout) if tout is not None else None,
                      byref(arr), byref(cnt))
    if rc != 0:
        return []
    out = []
    try:
        for i in range(cnt.value):
            p = MFObj(arr[i])
            out.append((friendly_name(p), p))
    finally:
        # ⛔ MFTEnumEx 用 CoTaskMemAlloc 分配激活器指针数组，必须归还。
        #    IMFActivate 对象本身由调用方 a.release() 归还（见 _open），
        #    数组和对象是两笔账，只放对象会每次枚举漏下 cnt*8 字节。
        if arr:
            try:
                ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(arr, c_void_p))
            except Exception:
                pass
    return out


def make_sample(data, hns_t, hns_d):
    p = c_void_p()
    if mf.MFCreateSample(byref(p)) != 0:
        return None
    s = MFObj(p.value)
    b = c_void_p()
    if mf.MFCreateMemoryBuffer(max(1, len(data)), byref(b)) != 0:
        s.release()        # ⛔ 早退也必须归还已创建的 IMFSample
        return None
    buf = MFObj(b.value)
    ptr = c_void_p()
    mx = c_uint32()
    cur = c_uint32()
    buf.call(3, HRESULT, (POINTER(c_void_p), POINTER(c_uint32), POINTER(c_uint32)),
             byref(ptr), byref(mx), byref(cur))               # Lock
    memmove(ptr, data, len(data))
    buf.call(4, HRESULT, ())                                   # Unlock
    buf.call(6, HRESULT, (c_uint32,), len(data))               # SetCurrentLength
    s.call(42, HRESULT, (c_void_p,), buf.p)                    # AddBuffer
    buf.release()          # ⛔ AddBuffer 已 AddRef，创建引用必须还（否则每帧漏一个 buffer）
    s.call(36, HRESULT, (c_ulonglong,), hns_t)                 # SetSampleTime
    s.call(38, HRESULT, (c_ulonglong,), hns_d)                 # SetSampleDuration
    return s


def sample_bytes(s):
    """读样本内容。

    ⛔⛔ 2026-11-12 修复「ControlWallHost 子进程泄漏 33GB 提交内存」根因：
       GetBufferByIndex(40) / ConvertToContiguousBuffer(41) 返回的
       IMFMediaBuffer* 是 **caller-owned（已 AddRef）**，必须 Release。
       原实现 `buf = MFObj(bufp.value)` 出作用域只丢掉一个整数地址，
       MFObj 无 __del__ → 引用计数永久 +1 → 每帧整个 buffer backing
       (0.2~8.3MB) 无法释放。60fps 下 1~几十分钟就吃满 RAM+pagefile。
       实证 tools/_probe_com_leak.py：220 轮 B 组 +56.0MB(260.6KB/轮)，
       补 release 的 C 组 +0.3MB 且不崩 —— 它不是「借用指针」。
       （历史「GetBufferByIndex 不能放、放会堆损坏」是误判：真凶是给
        MFObj 加全局 __del__，把 drain 里显式释放过的 ob.pSample 又放一次。）
    """
    bufp = c_void_p()
    rc = s.call(40, HRESULT, (c_uint32, POINTER(c_void_p)), 0, byref(bufp))
    if rc != 0:
        rc = s.call(41, HRESULT, (POINTER(c_void_p),), byref(bufp))
        if rc != 0:
            return b""
    if not bufp.value:
        return b""
    buf = MFObj(bufp.value)
    try:
        n = c_uint32()
        buf.call(5, HRESULT, (POINTER(c_uint32),), byref(n))
        if not n.value:
            return b""
        ptr = c_void_p()
        mx = c_uint32()
        cur = c_uint32()
        buf.call(3, HRESULT, (POINTER(c_void_p), POINTER(c_uint32), POINTER(c_uint32)),
                 byref(ptr), byref(mx), byref(cur))
        try:
            return string_at(ptr, n.value)   # ⛔ 必传 size，否则读越界
        finally:
            buf.call(4, HRESULT, ())         # Unlock
    finally:
        buf.release()                        # ⛔ 归还 caller-owned 引用


def drain(xform, provides):
    """把 MFT 的输出全拉干净。E_UNEXPECTED / NEED_MORE_INPUT = 拉取结束。"""
    out = []
    for _ in range(8):
        info = OUT_STREAM_INFO()
        if xform.call(7, HRESULT, (c_uint32, POINTER(OUT_STREAM_INFO)),
                      0, byref(info)) != 0:
            break
        sample = None
        if not provides:
            # ⛔ MFT 不提供样本时，调用方必须按 cbSize 分配输出缓冲。
            p = c_void_p()
            if mf.MFCreateSample(byref(p)) != 0:
                break
            sample = MFObj(p.value)
            need = info.cbSize or (1920 * 1080 * 4)
            bp = c_void_p()
            if mf.MFCreateMemoryBuffer(need, byref(bp)) != 0:
                break
            sample.call(42, HRESULT, (c_void_p,), bp)      # AddBuffer
            MFObj(bp).release()    # ⛔ AddBuffer 已 AddRef，创建引用必须还
        ob = OUT_DATA_BUFFER(0, sample.p if sample else None, 0, None)
        st = c_uint32()
        rc = xform.call(25, HRESULT,
                        (c_uint32, c_uint32, POINTER(OUT_DATA_BUFFER),
                         POINTER(c_uint32)),
                        0, 1, byref(ob), byref(st))
        # ⛔ NVENC 用 E_UNEXPECTED 表示"没有更多输出"；两个码都当结束。
        if rc in (MF_E_TRANSFORM_NEED_MORE_INPUT, E_UNEXPECTED):
            if sample is not None:
                sample.release()
            break
        if rc != 0 or not ob.pSample:
            if sample is not None:
                sample.release()
            break
        out.append(sample_bytes(MFObj(ob.pSample)))
        # ⛔ 只释放一次：provides=False 时 MFT 用我们传入的 sample，
        #   ob.pSample 与 sample 是同一指针；provides=True 时 ob.pSample
        #   是 MFT 自供的样本、sample 为 None。两种情况下都只 release 一次，
        #   重复 release 会双释放 → COM 堆损坏 → 解码读到垃圾尺寸、0 帧。
        if sample is not None:
            sample.release()
        else:
            MFObj(ob.pSample).release()
    return out


def _unlock_async(xform):
    """异步 MFT 解锁（NVIDIA/MS 的 H.264 MFT 都是异步的）。"""
    attrs_p = c_void_p()
    if xform.call(8, HRESULT, (POINTER(c_void_p),), byref(attrs_p)) != 0:
        return False
    attrs = MFObj(attrs_p.value)
    attr_set_uint32(attrs, GUID_TRANSFORM_ASYNC, 0)
    attr_set_uint32(attrs, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
    attrs.release()                      # ⛔ GetAttributes 返回 caller-owned
    return True


def _activate(pick):
    dpv = c_void_p()
    rc = pick.call(33, HRESULT, (POINTER(G), POINTER(c_void_p)),
                   byref(IID_IMFTransform), byref(dpv))
    if rc != 0 or not dpv.value:
        return None
    return MFObj(dpv.value)


def nal_type(nal):
    """NAL 类型（5=IDR 1=P 7=SPS 8=PPS 9=AUD）。"""
    i = 0
    while True:
        j = nal.find(b"\x00\x00\x01", i)
        if j < 0 or j + 3 >= len(nal):
            return 0
        t = nal[j + 3] & 0x1F
        if t in (1, 5):
            return t
        i = j + 3


def is_idr(nal):
    return nal_type(nal) == 5


# ================================================================== 编码器
class H264Encoder:
    """NVENC/软编 H.264 编码器。线程绑定：创建与 encode 必须在同一线程。

    encode(nv12_bytes, stride) → NAL 字节（可能为空：NVENC 有内部缓冲，
    且对完全相同的连续帧不产输出 —— 静止不推帧，对产品是好事）。
    """

    def __init__(self, w, h, fps=60, bitrate=None, keyframe_sec=2):
        ensure_com()
        self.w = int(w)
        self.h = int(h)
        self.fps = int(fps)
        self.bitrate = int(bitrate) if bitrate else max(2_000_000,
                                                        int(w * h * fps * 0.12))
        self.keyframe_sec = keyframe_sec
        self._t = 0                      # 单调时间戳（100ns 单位）
        self._dur = 10_000_000 // max(1, self.fps)
        self.enc = None
        self.provides = False
        self.name = ""
        self._open()

    # ---------------------------------------------------------- 内部
    def _encoder_candidates(self):
        encs = enum_mfts(CAT_ENCODER, GUID_NV12, GUID_H264)
        if not encs:
            encs = enum_mfts(CAT_ENCODER, GUID_NV12, None)
        if not encs:
            encs = enum_mfts(CAT_ENCODER, None, None,
                             flags=MFT_ENUM_FLAG_SORTANDFILTER
                             | MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SOFTWARE)
        return encs

    def _open(self):
        encs = self._encoder_candidates()
        if not encs:
            raise RuntimeError("没有可用的 H.264 编码器 MFT")
        # 优先硬件（名字里带 NVIDIA/Intel/AMD/Quick Sync/Hardware）
        idx = 0
        for i, (name, _) in enumerate(encs):
            u = name.upper()
            if any(k in u for k in ("NVIDIA", "INTEL", "AMD", "QUICK SYK",
                                    "QUICK SYNC", "HARDWARE")):
                idx = i
                break
        self.name, act = encs[idx]
        enc = _activate(act)
        # ⛔⛔ 全部 activate 释放（含选中的，ActivateObject 后 activate 可放）：
        #    NVIDIA 的 IMFActivate 持有驱动级资源，不释放会**永久扣住 NVENC
        #    会话名额**（消费卡上限 3 个），第 4 次建编码器 SetOutputType 直接
        #    拒绝（0xC00D6D76），进程退出才归还 —— 实测：不放 3 次就死，
        #    全放 8/8 活（2026-10-22，被控端每接入一个客户端 force_keyframe
        #    重建一次编码器，泄漏 3 次后原画彻底打不开）。
        for _, a in encs:
            a.release()
        if enc is None:
            raise RuntimeError(f"编码器激活失败：{self.name}")
        self.enc = enc
        _unlock_async(enc)
        W, H, FPS = self.w, self.h, self.fps
        # ⛔ 先输出后输入（反了报 MF_E_TRANSFORM_TYPE_NOT_SET）
        tout = make_media_type()
        attr_set_guid(tout, GUID_MAJOR, GUID_VIDEO)
        attr_set_guid(tout, GUID_SUBTYPE, GUID_H264)
        set_size(tout, GUID_FRAME_SIZE, W, H)
        set_ratio(tout, GUID_FRAME_RATE, FPS, 1)
        attr_set_uint32(tout, GUID_AVG_BITRATE, self.bitrate)
        attr_set_uint32(tout, GUID_MPEG2_PROFILE, 100)      # High
        # GOP 属性实测被 NVENC 忽略（见 force_keyframe），但软编 MFT 认，
        # 照设无害。帧间预测靠 H.264 标准行为（IDR 之后全是 P 帧）。
        attr_set_uint64(tout, GUID_MAX_KEYFRAME,
                        self.keyframe_sec * 10_000_000)
        rc = enc.call(16, HRESULT, (c_uint32, c_void_p, c_uint32), 0, tout.p, 0)
        tout.release()
        if rc != 0:
            raise RuntimeError(f"SetOutputType 失败 {hr(rc)}")
        tin = make_media_type()
        attr_set_guid(tin, GUID_MAJOR, GUID_VIDEO)
        attr_set_guid(tin, GUID_SUBTYPE, GUID_NV12)
        set_size(tin, GUID_FRAME_SIZE, W, H)
        set_ratio(tin, GUID_FRAME_RATE, FPS, 1)
        attr_set_uint32(tin, GUID_INTERLACE, 2)              # Progressive
        attr_set_uint32(tin, GUID_DEFAULT_STRIDE, W)
        set_ratio(tin, GUID_PIXEL_ASPECT, 1, 1)
        rc = enc.call(15, HRESULT, (c_uint32, c_void_p, c_uint32), 0, tin.p, 0)
        tin.release()
        if rc != 0:
            raise RuntimeError(f"SetInputType 失败 {hr(rc)}")
        # ⛔ 必须发这两个 NOTIFY，否则 ProcessInput 永久 MF_E_NOTACCEPTING
        #    （实测：不发的编码器"永远不饿"，喂多少都退回来，且不报错）。
        #    顺序：类型设好之后。反过来说，MS 解码器在设类型前收
        #    BEGIN_STREAMING 会直接 access violation —— 消息永远在类型之后。
        enc.call(23, HRESULT, (c_uint32, c_uint64),
                 MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
        enc.call(23, HRESULT, (c_uint32, c_uint64),
                 MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)
        info = OUT_STREAM_INFO()
        enc.call(7, HRESULT, (c_uint32, POINTER(OUT_STREAM_INFO)), 0, byref(info))
        self.provides = bool(info.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)

    # ---------------------------------------------------------- 公开
    def encode(self, nv12, stride):
        """喂一帧 NV12（bytes 或 buffer），返回 NAL 字节（可能为空）。"""
        if self.enc is None:
            return b""
        s = make_sample(bytes(nv12), self._t * self._dur, self._dur)
        self._t += 1                     # ⛔ 时间戳必须单调递增，回退会被丢弃
        if s is None:
            return b""
        try:
            # ⛔ NOTACCEPTING → 拉输出→再喂 的循环；重试分支的输出也要收
            got = []
            for _ in range(8):
                rc = self.enc.call(24, HRESULT,
                                   (c_uint32, c_void_p, c_uint32), 0, s.p, 0)
                if rc == 0:
                    break
                if rc == MF_E_NOTACCEPTING:
                    got.extend(drain(self.enc, self.provides))
                    continue
                return b"".join(got)
            got.extend(drain(self.enc, self.provides))
            return b"".join(got)
        finally:
            s.release()

    def force_keyframe(self):
        """强制下一帧为 IDR。

        ⛔ GOP 属性 MF_MT_MAX_KEYFRAME_SPACING 实测被 NVENC 忽略，
        唯一可靠办法是重建会话（~100ms 卡顿，只在客户端接入时发生）。
        """
        if self.enc is None:
            return
        try:
            self.enc.release()
        except Exception:
            pass
        self.enc = None
        self._t = 0
        self._open()

    def close(self):
        if self.enc is not None:
            try:
                self.enc.release()
            except Exception:
                pass
            self.enc = None
        release_com()


# ================================================================== 解码器
class H264Decoder:
    """MF H.264 硬解。线程绑定：创建与 feed 必须在同一线程。

    feed(nal) → [(nv12_bytes, stride, plane_h)]（通常 0 或 1 帧）。
    ⛔ 输出几何：**stride=宽（无填充），平面高度 16 对齐**（1080→1088）。
       按紧凑高度读会整幅纵向压缩 0.9927 倍（PSNR 10dB 的"斜切"真凶）。
    """

    def __init__(self, w=None, h=None):
        ensure_com()
        self.dec = None
        self.provides = False
        self.name = ""
        self.w = w
        self.h = h
        self.stride = w or 0
        self.plane_h = h or 0
        self._warm = 0
        self._open()

    def _decoder_candidates(self):
        decs = enum_mfts(CAT_DECODER, GUID_H264, GUID_NV12)
        if not decs:
            decs = enum_mfts(CAT_DECODER, GUID_H264, None)
        if not decs:
            decs = enum_mfts(CAT_DECODER, None, None, flags=0x3F)
        return decs

    def _open(self):
        decs = self._decoder_candidates()
        if not decs:
            raise RuntimeError("没有可用的 H.264 解码器 MFT")
        # ⛔ 优先 Microsoft 软件解码器：硬件解码器（Intel/NVIDIA/AMD）通常要求
        #    先经 MFT_MESSAGE_SET_D3D_MANAGER 注入 D3D 设备管理器，否则在部分
        #    驱动上 ProcessInput/ProcessOutput 直接段错误/卡死（用户机器实测
        #    「选原画就闪退」、双端本地都复现不了，正是硬件解码器行为差异）。
        #    MS 软件解码器不依赖 D3D，最稳；局域网单窗口软件解码 CPU 完全吃得消。
        #    仍保留硬件解码器作兜底：极端情况下 MS 软解不可用时才退回去。
        idx = 0
        for i, (name, _) in enumerate(decs):
            u = name.upper()
            if "MICROSOFT" in u and "H264" in u:
                idx = i
                break
        else:
            # ⛔ 别用列表第一个：全枚举里第一个可能是 MPEG 解码器。按名字挑 H264。
            for i, (name, _) in enumerate(decs):
                u = name.upper()
                if "H264" in u or "H.264" in u:
                    idx = i
                    break
        self.name, act = decs[idx]
        dec = _activate(act)
        # ⛔ 同编码器：全部 activate 必须释放（见 H264Encoder._open 注释）。
        for _, a in decs:
            a.release()
        if dec is None:
            raise RuntimeError(f"解码器激活失败：{self.name}")
        self.dec = dec
        _unlock_async(dec)
        din = make_media_type()
        attr_set_guid(din, GUID_MAJOR, GUID_VIDEO)
        attr_set_guid(din, GUID_SUBTYPE, GUID_H264)
        # ⛔ 必须带分辨率：解码器靠输入类型里的 W/H 推导输出 W/H，
        #    不带尺寸时 SetInputType 虽成，但喂帧后 ProcessOutput 直接报
        #    MF_E_TRANSFORM_TYPE_NOT_SET，全程 0 帧（原画模式黑屏/回落）。
        if self.w and self.h:
            set_size(din, GUID_FRAME_SIZE, self.w, self.h)
            set_ratio(din, GUID_FRAME_RATE, 60, 1)
        rc = dec.call(15, HRESULT, (c_uint32, c_void_p, c_uint32), 0, din.p, 0)
        din.release()
        if rc != 0:
            raise RuntimeError(f"解码 SetInputType 失败 {hr(rc)}")
        # ⛔ 有分辨率时显式设 NV12 输出类型（@W,H + 默认 stride=W）。
        #    不设，解码器在 SetInputType 无尺寸时连 STREAM_CHANGE 都给不出
        #    正确几何；设了之后 _settle_output 仍能读回真实 stride/平面高兜底。
        if self.w and self.h:
            dt = make_media_type()
            attr_set_guid(dt, GUID_MAJOR, GUID_VIDEO)
            attr_set_guid(dt, GUID_SUBTYPE, GUID_NV12)
            set_size(dt, GUID_FRAME_SIZE, self.w, self.h)
            set_ratio(dt, GUID_FRAME_RATE, 60, 1)
            attr_set_uint32(dt, GUID_DEFAULT_STRIDE, self.w)
            rc = dec.call(16, HRESULT,
                          (c_uint32, c_void_p, c_uint32), 0, dt.p, 0)
            dt.release()
            # 预设失败不致命：feed() 的 _settle_output 会兜底（DXVA2 预热
            # / STREAM_CHANGE 后回正确类型）。
            self.stride = self.w
            self.plane_h = ((self.h + 15) // 16) * 16
        info = OUT_STREAM_INFO()
        dec.call(7, HRESULT, (c_uint32, POINTER(OUT_STREAM_INFO)), 0, byref(info))
        self.provides = bool(info.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)

    def _settle_output(self):
        """按 MSDN 处理 STREAM_CHANGE：取它要的输出类型并设回去。

        可能要重复几次（实测 3~5 次内出帧）。
        """
        for _ in range(6):
            cur = c_void_p()
            rc = self.dec.call(18, HRESULT, (c_uint32, POINTER(c_void_p)),
                               0, byref(cur))          # GetOutputCurrentType
            if rc != 0 or not cur.value:
                pmt = c_void_p()
                if self.dec.call(14, HRESULT,
                                 (c_uint32, c_uint32, POINTER(c_void_p)),
                                 0, 0, byref(pmt)) == 0 and pmt.value:
                    cur = pmt
            if not cur.value:
                return False
            if self.dec.call(16, HRESULT, (c_uint32, c_void_p, c_uint32),
                             0, cur.value, 0) != 0:
                MFObj(cur.value).release()   # ⛔ caller-owned，设完也要放
                return False
            # 记下真实 stride / 平面高（16 对齐）
            mt = MFObj(cur.value)
            rc_s, st = attr_get_uint32(mt, GUID_DEFAULT_STRIDE)
            rc_f, fsz = attr_get_uint64(mt, GUID_FRAME_SIZE)
            mt.release()                     # ⛔ GetOutputCurrentType caller-owned
            if rc_s == 0 and st:
                self.stride = st
            if rc_f == 0:
                self.w = (fsz >> 32) & 0xFFFFFFFF
                self.h = fsz & 0xFFFFFFFF
                if self.h:
                    self.plane_h = ((self.h + 15) // 16) * 16
            return True
        return False

    def feed(self, nal):
        """喂一个 NAL，返回 [(nv12_bytes, stride, plane_h)]。"""
        if self.dec is None:
            return []
        s = make_sample(bytes(nal), 0, 10_000_000 // 60)
        if s is None:
            return []
        try:
            for _ in range(8):
                rc = self.dec.call(24, HRESULT,
                                   (c_uint32, c_void_p, c_uint32), 0, s.p, 0)
                if rc == 0:
                    break
                if rc == MF_E_NOTACCEPTING:
                    drain(self.dec, self.provides)
                    continue
                return []
            frames = []
            for _ in range(6):
                got = drain(self.dec, self.provides)
                if got:
                    frames.extend(got)
                    break
                if not self._settle_output():
                    break
            self._warm += 1
            out = []
            for fb in frames:
                if not fb:
                    continue
                stride, plane_h = self.stride, self.plane_h
                if not stride or not plane_h:
                    # 属性没拿到：按"平面高 16 对齐 + stride=宽"反推
                    plane_h = ((self.h + 15) // 16) * 16 if self.h else 0
                    if plane_h:
                        need = plane_h * 3 // 2
                        for cand in range(max(1, self.w or 1),
                                          (self.w or 1) + 65):
                            if cand * need == len(fb):
                                stride = cand
                                break
                if not stride or not plane_h or len(fb) < stride * plane_h * 3 // 2:
                    continue
                out.append((fb, stride, plane_h))
            return out
        finally:
            s.release()

    def close(self):
        if self.dec is not None:
            try:
                self.dec.release()
            except Exception:
                pass
            self.dec = None
        release_com()


def h264_supported():
    """本机能不能编/解 H.264（探测 MFT 存在性，不建会话）。

    ⛔ 回退链必须给全：实测本机 `enum(H264→NV12)` 和 `enum(H264→None)`
       都返回 0 个，只有**全枚举**（不过滤类型）才列得出 MS 解码器。
    """
    try:
        ensure_com()
        encs = enum_mfts(CAT_ENCODER, GUID_NV12, GUID_H264)
        if not encs:
            encs = enum_mfts(CAT_ENCODER, GUID_NV12, None)
        if not encs:
            encs = enum_mfts(CAT_ENCODER, None, None, flags=0x3F)
        decs = enum_mfts(CAT_DECODER, GUID_H264, GUID_NV12)
        if not decs:
            decs = enum_mfts(CAT_DECODER, GUID_H264, None)
        if not decs:
            decs = enum_mfts(CAT_DECODER, None, None, flags=0x3F)
        for _, a in encs:
            a.release()
        for _, a in decs:
            a.release()
        return bool(encs) and bool(decs)
    except Exception:
        return False
