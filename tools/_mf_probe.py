# -*- coding: utf-8 -*-
"""MF H.264 硬编硬解可行性探针 v2（2026-10-20，纯 ctypes 直调 vtable）。

v1 用 comtypes 被 out 参数调用风格坑惨（ActivateObject/GetOutputStreamInfo
全要"省略 out 参数拿返回值"的写法，ProcessOutput 的 in-out 数组还没法表达）。
v2 起：**纯 ctypes 按 vtable 索引直调**，每个方法的索引都对着头文件逐一核对
（mfobjects.idl / mftransform.h），参数全靠自己编排 —— 啰嗦但可核对、不会
被库的调用风格反咬，且**最终模块零 comtypes 依赖**（PyInstaller 打包更干净）。

⛔ v1 实测结论（都写进代码注释）：
  - COM 必须 MTA：v1 里 comtypes 只认 `sys.coinit_flags=0`（import 前设）。
  - 本机 `IMFDXGIDeviceManager::ResetDevice` 恒返回 E_HANDLE(0x80070006)，
    带不带 D3D11_CREATE_DEVICE_VIDEO_SUPPORT 都一样 → 走"无 manager 直编"路线。
  - NVIDIA H.264 Encoder MFT 存在（NVENC 可用）。

v2 要回答：无 D3D manager 能不能直接编、编码耗时、GOP、PSNR、解码输出格式。
全部 print 必须 flush=True：进程被 COM 层打死时缓冲区内容全丢，崩溃点会误判。
"""
import ctypes
import sys
import time
from ctypes import (POINTER, byref, c_uint32, c_uint64, c_ulonglong,
                    c_void_p, c_wchar_p, cast, memmove, string_at)

mf = ctypes.WinDLL("mfplat")
mf.MFStartup.argtypes = [c_uint32, c_uint32]
mf.MFShutdown.restype = ctypes.HRESULT
mf.MFCreateAttributes.argtypes = [POINTER(c_void_p), c_uint32]
mf.MFCreateMediaType.argtypes = [POINTER(c_void_p)]
mf.MFCreateSample.argtypes = [POINTER(c_void_p)]
mf.MFCreateMemoryBuffer.argtypes = [c_uint32, POINTER(c_void_p)]
mf.MFCreateDXGIDeviceManager.argtypes = [POINTER(c_uint32), POINTER(c_void_p)]
HRESULT = ctypes.HRESULT
MF_E_TRANSFORM_NEED_MORE_INPUT = 0xC00D6E72


def hr(rc):
    if not rc:
        return "S_OK"
    return f"0x{rc & 0xFFFFFFFF:08X}"


class MFObj:
    """一个 COM 对象 + 按 vtable 索引直调。

    ⛔ 索引 = 3(IUnknown) + 方法在 IDL 里的序号-1，逐个对齐头文件：
      IMFAttributes : GetUINT32=7 GetStringLength=11 GetString=12
                      SetUINT32=21 SetUINT64=22 SetGUID=24（共 30 个方法）
      IMFSample      : 继承 IMFAttributes，之后 GetSampleFlags=33 …
                      SetSampleTime=36 SetSampleDuration=38 GetBufferByIndex=40
                      ConvertToContiguousBuffer=41 AddBuffer=42
      IMFMediaBuffer : Lock=3 Unlock=4 GetCurrentLength=5 SetCurrentLength=6
      IMFActivate    : 继承 IMFAttributes，ActivateObject=33
      IMFTransform   : GetOutputStreamInfo=7 GetAttributes=8 SetInputType=15
                      SetOutputType=16 GetInputStatus=19 GetOutputStatus=20
                      ProcessMessage=23 ProcessInput=24 ProcessOutput=25
      IMFDXGIDeviceManager : ResetDevice=3
    """

    def __init__(self, ptr):
        self.p = ptr if isinstance(ptr, ctypes.c_void_p) else ctypes.c_void_p(ptr)

    def call(self, idx, restype, argtypes, *args):
        this = cast(self.p, c_void_p)
        vtbl = cast(this, POINTER(c_void_p))[0]
        # ⛔ HRESULT 当 restype 时 ctypes 见到失败码会**自动抛 OSError**
        #    （MF_E_ATTRIBUTENOTFOUND 这种"正常失败"也会炸）→ 降级成
        #    **无符号** c_uint32 原样返回。必须无符号：0xC00D36B5 这类
        #    失败码在有符号 int32 下是负数，`rc == 0xC00D36B5` 恒为假，
        #    NOTACCEPTING/NEED_MORE_INPUT 的分支一个都进不去（实测踩中）。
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


# ---------------------------------------------------------------- GUID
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


GUID_MAJOR = G.make("{48eba18e-f8c9-4687-bf11-0a74c9f96a8f}")
GUID_SUBTYPE = G.make("{f7e34c9a-42e8-4714-b74b-cb29d72c35e5}")
GUID_FRAME_SIZE = G.make("{1652c33d-d6b2-4012-b834-72030849a37d}")
GUID_FRAME_RATE = G.make("{c459a2e8-3d2c-4e44-b132-fee5156c7bb0}")
GUID_AVG_BITRATE = G.make("{20332624-fb0d-4d9e-bd0d-cbf6786c102e}")
GUID_INTERLACE = G.make("{e2724bb8-e676-4806-b4b2-a8d6efb44ccd}")
GUID_MPEG2_PROFILE = G.make("{ad76a80b-2d5c-4e0b-b375-64e520137036}")
GUID_MAX_KEYFRAME = G.make("{c16eb52b-73a1-476f-8d62-839d6a020652}")
GUID_DEFAULT_STRIDE = G.make("{644b4e48-1e02-4516-b0eb-c01ca9d49ac6}")
GUID_PIXEL_ASPECT = G.make("{c1f2e555-9b4c-4b79-9cb1-dbb7e5e5e5e5}")
GUID_NV12 = G.make("{3231564e-0000-0010-8000-00aa00389b71}")
GUID_H264 = G.make("{34363248-0000-0010-8000-00aa00389b71}")
GUID_VIDEO = G.make("{73646976-0000-0010-8000-00aa00389b71}")
GUID_RGB32 = G.make("{00000016-0000-0010-8000-00aa00389b71}")
GUID_D3D_AWARE = G.make("{eaa35c29-775e-488e-9b61-b3283e49583b}")
GUID_FRIENDLY_NAME = G.make("{314ffbae-5b41-4c95-9c19-4e7d586face3}")
IID_IMFTransform = G.make("{bf94c121-5b05-4e6f-8000-ba598961414d}")
GUID_TRANSFORM_ASYNC = G.make("{f81a699a-649a-497d-8c73-29f8fed6ad7a}")
GUID_TRANSFORM_ASYNC_UNLOCK = G.make("{e5666d6b-3422-4eb6-a421-da7db1f8e207}")
CAT_ENCODER = G.make("{f79eac7d-e545-4387-bdee-d647d7bde42a}")
CAT_DECODER = G.make("{d6c02d4b-6833-45b4-971a-05a4b04bab91}")

MFT_ENUM_FLAG_HARDWARE = 0x0004
MFT_ENUM_FLAG_SOFTWARE = 0x0002
MFT_ENUM_FLAG_SORTANDFILTER = 0x0040
MFT_MESSAGE_SET_D3D_MANAGER = 0x2
MFT_MESSAGE_NOTIFY_BEGIN_STREAMING = 0x10000000
MFT_MESSAGE_NOTIFY_START_OF_STREAM = 0x10000003
MFT_OUTPUT_STREAM_PROVIDES_SAMPLES = 0x100
MF_VERSION = 0x00020070


class REG_TYPE(ctypes.Structure):
    _fields_ = [("major", G), ("sub", G)]


class OUT_STREAM_INFO(ctypes.Structure):
    _fields_ = [("dwFlags", c_uint32), ("cbSize", c_uint32),
                ("cbAlignment", c_uint32)]


class OUT_DATA_BUFFER(ctypes.Structure):
    _fields_ = [("dwStreamID", c_uint32), ("pSample", c_void_p),
                ("dwStatus", c_uint32), ("pEvents", c_void_p)]


class IN_STREAM_INFO(ctypes.Structure):
    _fields_ = [("hnsMaxLatency", c_ulonglong), ("dwFlags", c_uint32),
                ("cbSize", c_uint32), ("cbMaxLookahead", c_uint32),
                ("cbAlignment", c_uint32)]

# ⛔ MFTEnumEx 第一个参数是 GUID **按值**（不是指针）——v2 第一版传了
#    byref 结果枚举出 0 个 MFT，而 v1 按值传能找到 NVIDIA 编码器。
mf.MFTEnumEx.argtypes = [G, c_uint32, POINTER(REG_TYPE), POINTER(REG_TYPE),
                         POINTER(POINTER(c_void_p)), POINTER(c_uint32)]


# ---------------------------------------------------------------- 属性 helpers
def attr_set_guid(mt, key, val):
    mt.call(24, HRESULT, (POINTER(G), POINTER(G)), byref(key), byref(val))


def attr_set_uint32(mt, key, v):
    mt.call(21, HRESULT, (POINTER(G), c_uint32), byref(key), v)


def attr_set_uint64(mt, key, v):
    mt.call(22, HRESULT, (POINTER(G), c_uint64), byref(key), v)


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


def guid_str(b):
    d1 = int.from_bytes(b[0:4], "little")
    d2 = int.from_bytes(b[4:6], "little")
    d3 = int.from_bytes(b[6:8], "little")
    return f"{{{d1:08X}-{d2:04X}-{d3:04X}-{b[8]:02X}{b[9]:02X}-" \
           f"{b[10]:02X}{b[11]:02X}{b[12]:02X}{b[13]:02X}{b[14]:02X}{b[15]:02X}}}"


def dump_types(tag, xform, count=3):
    """打印前 count 个可用输入/输出类型，看 MFT 到底吃什么。"""
    for i in range(count):
        p = c_void_p()
        rc = xform.call(13, HRESULT, (c_uint32, c_uint32, POINTER(c_void_p)),
                        0, i, byref(p))
        if rc != 0:
            print(f"    [{tag}] GetInputAvailableType({i}) -> {hr(rc)}", flush=True)
            break
        mt = MFObj(p.value)
        _, sub = attr_get_guid(mt, GUID_SUBTYPE)
        _, sz = attr_get_uint64(mt, GUID_FRAME_SIZE)
        _, rate = attr_get_uint64(mt, GUID_FRAME_RATE)
        print(f"    [{tag}] #{i} sub={guid_str(sub)} "
              f"size={sz & 0xFFFFFFFF}x{(sz >> 32) & 0xFFFFFFFF} "
              f"rate={rate >> 32}/{rate & 0xFFFFFFFF}", flush=True)


def set_size(mt, key, w, h):
    attr_set_uint64(mt, key, (h << 32) | w)      # (cy<<32)|cx


def set_ratio(mt, key, num, den):
    attr_set_uint64(mt, key, (den << 32) | num)  # (den<<32)|num


def make_media_type():
    p = c_void_p()
    rc = mf.MFCreateMediaType(byref(p))
    assert rc == 0, hr(rc)
    return MFObj(p.value)


def friendly_name(act):
    n = c_uint32(0)
    rc = act.call(11, HRESULT, (POINTER(G), POINTER(c_uint32)),
                  byref(GUID_FRIENDLY_NAME), byref(n))       # GetStringLength
    if rc != 0 or not n.value:
        return "?"
    buf = ctypes.create_unicode_buffer(n.value + 1)
    got = c_uint32(0)
    rc = act.call(12, HRESULT, (POINTER(G), c_wchar_p, c_uint32, POINTER(c_uint32)),
                  byref(GUID_FRIENDLY_NAME), buf, n.value + 1, byref(got))
    return buf.value if rc == 0 else "?"


def enum_mfts(category, in_sub, out_sub, flags=None):
    tin = REG_TYPE(GUID_VIDEO, in_sub) if in_sub is not None else None
    tout = REG_TYPE(GUID_VIDEO, out_sub) if out_sub is not None else None
    arr = POINTER(c_void_p)()
    cnt = c_uint32(0)
    flags = flags if flags is not None else (
        MFT_ENUM_FLAG_SORTANDFILTER | MFT_ENUM_FLAG_HARDWARE
        | MFT_ENUM_FLAG_SOFTWARE)
    # ⛔ 类型筛选参数必须 byref 传结构体地址；v2 第一版手贱写了
    #    cast(byref(tin), c_void_p)，byref 对象被 cast 后不是可靠地址 →
    #    MFTEnumEx 返回 S_OK 但 cnt=0（"成功但啥也没枚举到"最难查）。
    rc = mf.MFTEnumEx(category, flags,
                      byref(tin) if tin is not None else None,
                      byref(tout) if tout is not None else None,
                      byref(arr), byref(cnt))
    if rc != 0:
        print(f"    [enum] MFTEnumEx -> {hr(rc)} flags={flags:#x} cnt={cnt.value}",
              flush=True)
        return []
    return [(friendly_name(MFObj(arr[i])), MFObj(arr[i])) for i in range(cnt.value)]


def make_sample(data, hns_t, hns_d):
    p = c_void_p()
    assert mf.MFCreateSample(byref(p)) == 0
    s = MFObj(p.value)
    b = c_void_p()
    assert mf.MFCreateMemoryBuffer(len(data), byref(b)) == 0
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
    s.call(36, HRESULT, (c_ulonglong,), hns_t)                 # SetSampleTime
    s.call(38, HRESULT, (c_ulonglong,), hns_d)                 # SetSampleDuration
    return s


def sample_bytes(s):
    bufp = c_void_p()
    rc = s.call(40, HRESULT, (c_uint32, POINTER(c_void_p)), 0, byref(bufp))
    if rc != 0:
        rc = s.call(41, HRESULT, (POINTER(c_void_p),), byref(bufp))
        if rc != 0:
            return b""
    buf = MFObj(bufp.value)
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
        return string_at(ptr, n.value)
    finally:
        buf.call(4, HRESULT, ())


_DBG_DRAIN = False


def drain(xform, provides):
    out = []
    for _ in range(8):
        info = OUT_STREAM_INFO()
        if xform.call(7, HRESULT, (c_uint32, POINTER(OUT_STREAM_INFO)),
                      0, byref(info)) != 0:
            break
        sample = None
        if not provides:
            # ⛔ MFT 不提供样本时，**调用方必须按 GetOutputStreamInfo 的
            #    cbSize 分配输出缓冲**。第一版只建了空 sample（无 buffer），
            #    ProcessOutput 直接失败 → 表现为"解码 0 帧"且无任何报错。
            p = c_void_p()
            if mf.MFCreateSample(byref(p)) != 0:
                break
            sample = MFObj(p.value)
            need = info.cbSize or (1920 * 1080 * 4)
            bp = c_void_p()
            if mf.MFCreateMemoryBuffer(need, byref(bp)) != 0:
                break
            sample.call(42, HRESULT, (c_void_p,), bp)      # AddBuffer
        ob = OUT_DATA_BUFFER(0, sample.p if sample else None, 0, None)
        st = c_uint32()
        rc = xform.call(25, HRESULT,
                        (c_uint32, c_uint32, POINTER(OUT_DATA_BUFFER),
                         POINTER(c_uint32)),
                        0, 1, byref(ob), byref(st))
        if _DBG_DRAIN:
            print(f"      [drain] ProcessOutput -> {hr(rc)} "
                  f"provides={provides} sample={'有' if ob.pSample else '无'}",
                  flush=True)
        # ⛔ NVENC 表示"没有更多输出"用的是 E_UNEXPECTED(0x8000FFFF)，
        #    不是文档里的 MF_E_TRANSFORM_NEED_MORE_INPUT(0xC00D6E72) ——
        #    两个都必须当"拉取结束"，否则循环空转。
        if rc in (MF_E_TRANSFORM_NEED_MORE_INPUT, 0x8000FFFF):
            if sample is not None:
                sample.release()
            break
        if rc != 0 or not ob.pSample:
            if sample is not None:
                sample.release()
            break
        out.append(sample_bytes(MFObj(ob.pSample)))
        MFObj(ob.pSample).release()          # MFT 提供的样本归我们，必须放
        if sample is not None:
            sample.release()
    return out


def is_idr(nal):
    i = 0
    while True:
        j = nal.find(b"\x00\x00\x01", i)
        if j < 0:
            return False
        if j + 3 < len(nal) and (nal[j + 3] & 0x1F) in (5, 7):
            return True
        i = j + 3


def bgr_to_nv12(bgr):
    """BGR(H,W,3) → NV12 字节（编码器只吃 NV12；cv2 无直通，走 I420 交织 UV）。

    ⛔ NV12 的 UV 是**逐行交织**：UV 平面第 k 行 = [U[k,0],V[k,0],U[k,1],
        V[k,1],…]，共 H/2 行 × W 字节。第一版按"隔行"写（偶数行 U、奇数行 V）
        直接广播失败 —— 那种布局是 NV16 的思路，不是 NV12。
    """
    import cv2
    import numpy as np
    H, W = bgr.shape[:2]
    yuv = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)
    y = yuv[:H]
    u = yuv[H:H + H // 4].reshape(H // 2, W // 2)
    v = yuv[H + H // 4:].reshape(H // 2, W // 2)
    nv12 = np.empty((H * 3 // 2, W), np.uint8)
    nv12[:H] = y
    uv = nv12[H:].reshape(H // 2, W)
    uv[:, 0::2] = u
    uv[:, 1::2] = v
    return np.ascontiguousarray(nv12).tobytes()


def frame_to_rgb(fb, fmt, w, h, expand=False):
    """解码器输出 → RGB。expand=True 按 limited range(16-235) 展开。

    ⛔ 量程必须显式处理：NVENC 默认编 limited range，按全量程直接解
    会整体发灰（实测 PSNR 11dB vs 40dB+ 的差距）。Wall 端要用同一套。
    """
    import cv2
    import numpy as np
    if fmt == "RGB32":
        if len(fb) < w * h * 4:
            return None
        return np.frombuffer(fb[:w * h * 4], np.uint8).reshape(h, w, 4)[..., :3]
    if len(fb) < w * h * 3 // 2:
        return None
    y = np.frombuffer(fb[:w * h], np.uint8).reshape(h, w)
    uv = np.frombuffer(fb[w * h:w * h * 3 // 2], np.uint8).reshape(h // 2, w)
    nv12 = np.concatenate([y.reshape(-1), uv.reshape(-1)]).reshape(h * 3 // 2, w)
    rgb = cv2.cvtColor(nv12, cv2.COLOR_YUV2RGB_NV12)
    if expand:
        # limited → full：Y=(Y-16)*255/219，UV=(UV-128)*224/128+128
        yf = np.clip((y.astype(np.float32) - 16) * 255.0 / 219.0, 0, 255)
        uvf = np.clip((uv.astype(np.float32) - 128) * 224.0 / 128.0 + 128, 0, 255)
        nv12f = np.concatenate([yf.reshape(-1), uvf.reshape(-1)]).reshape(h * 3 // 2, w)
        rgb = cv2.cvtColor(nv12f.astype(np.uint8), cv2.COLOR_YUV2RGB_NV12)
    return rgb


def try_d3d_manager():
    """建 D3D11 设备 + DXGI Manager。⛔ 本机 ResetDevice 恒 E_HANDLE（v1 实测），
    失败就返回 None，走无 manager 直编。"""
    d3d = ctypes.WinDLL("d3d11")
    d3d.D3D11CreateDevice.argtypes = [c_void_p, c_uint32, c_void_p, c_uint32,
                                      c_void_p, c_uint32, c_uint32,
                                      POINTER(c_void_p), POINTER(c_uint32),
                                      POINTER(c_void_p)]
    dev = c_void_p()
    ctx = c_void_p()
    fl = c_uint32()
    rc = d3d.D3D11CreateDevice(None, 1, None, 0x08 | 0x20, None, 0, 7,
                               byref(dev), byref(fl), byref(ctx))
    print(f"    D3D11CreateDevice(VIDEO|BGRA) -> {hr(rc)} FL={hex(fl.value)}",
          flush=True)
    if rc != 0 or not dev.value:
        return None
    token = c_uint32()
    mgr_p = c_void_p()
    rc = mf.MFCreateDXGIDeviceManager(byref(token), byref(mgr_p))
    if rc != 0 or not mgr_p.value:
        print(f"    MFCreateDXGIDeviceManager -> {hr(rc)}", flush=True)
        return None
    mgr = MFObj(mgr_p.value)
    rc = mgr.call(3, HRESULT, (c_void_p,), dev)      # ResetDevice
    print(f"    IMFDXGIDeviceManager::ResetDevice -> {hr(rc)}", flush=True)
    return mgr if rc == 0 else None


def main():
    import numpy as np

    print("=== MF H.264 硬编硬解可行性探针 v2（纯 ctypes vtable） ===", flush=True)
    ctypes.windll.ole32.CoInitializeEx(None, 0)        # MTA
    rc = mf.MFStartup(MF_VERSION, 0)
    print(f"MFStartup -> {hr(rc)}", flush=True)
    if rc != 0:
        return 1

    W, H, FPS = 1920, 1080, 60
    encs = enum_mfts(CAT_ENCODER, GUID_NV12, GUID_H264)
    print(f"\n[1] H.264 编码器 MFT × {len(encs)}：{[n for n, _ in encs]}", flush=True)
    if not encs:
        print("❌ 无编码器", flush=True)
        return 1
    name, act = encs[0]
    print(f"    选用：{name}", flush=True)

    pv = c_void_p()
    rc = act.call(33, HRESULT, (POINTER(G), POINTER(c_void_p)),
                  byref(IID_IMFTransform), byref(pv))          # ActivateObject
    print(f"    ActivateObject -> {hr(rc)}", flush=True)
    if rc != 0:
        return 1
    enc = MFObj(pv.value)

    # ⛔⛔ NVIDIA H.264 Encoder MFT 是**异步 MFT**：不解锁的话
    #    GetStreamIDs / GetInputAvailableType / SetInputType 全部返回
    #    MF_E_TRANSFORM_ASYNC_LOCKED(0xC00D6D77) —— 报错长得像
    #    "类型不被支持"，极易误判成 NV12 格式错。解法（MSDN
    #    "Asynchronous MFTs"）：在 MFT 属性 store 上把
    #    MF_TRANSFORM_ASYNC 置 FALSE、MF_TRANSFORM_ASYNC_UNLOCK 置 TRUE。
    mgr = None
    attrs_p = c_void_p()
    if enc.call(8, HRESULT, (POINTER(c_void_p),), byref(attrs_p)) == 0:
        attrs = MFObj(attrs_p.value)
        attr_set_uint32(attrs, GUID_TRANSFORM_ASYNC, 0)
        attr_set_uint32(attrs, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
        _, aware = attr_get_uint32(attrs, GUID_D3D_AWARE)
        print(f"    已解锁异步 MFT；MF_SA_D3D_AWARE = {aware}", flush=True)
        if aware:
            mgr = try_d3d_manager()
    if mgr is not None:
        rc = enc.call(23, HRESULT, (c_uint32, c_uint64),
                      MFT_MESSAGE_SET_D3D_MANAGER, mgr.p.value)
        print(f"    解锁 D3D manager -> {hr(rc)}", flush=True)

    # 先弄清流 ID：有些 MFT 的输入流 ID 不是 0（用索引去调会
    # MF_E_INVALIDSTREAMNUMBER，报错长得像"类型不被支持"）
    nin = c_uint32(0)
    nout = c_uint32(0)
    rc_sc = enc.call(4, HRESULT, (POINTER(c_uint32), POINTER(c_uint32)),
                     byref(nin), byref(nout))
    print(f"    GetStreamCount -> {hr(rc_sc)} in={nin.value} out={nout.value}",
          flush=True)
    ids_in = (c_uint32 * 8)()
    ids_out = (c_uint32 * 8)()
    rc_ids = enc.call(5, HRESULT,
                      (c_uint32, POINTER(c_uint32), c_uint32, POINTER(c_uint32)),
                      8, ids_in, 8, ids_out)
    print(f"    GetStreamIDs -> {hr(rc_ids)} in={[ids_in[i] for i in range(nin.value)]}"
          f" out={[ids_out[i] for i in range(nout.value)]}", flush=True)
    dump_types("enc-in", enc, 4)
    tout = make_media_type()
    attr_set_guid(tout, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(tout, GUID_SUBTYPE, GUID_H264)
    set_size(tout, GUID_FRAME_SIZE, W, H)
    set_ratio(tout, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tout, GUID_AVG_BITRATE, 20_000_000)
    attr_set_uint32(tout, GUID_MPEG2_PROFILE, 100)             # High
    attr_set_uint64(tout, GUID_MAX_KEYFRAME, 2 * 10_000_000)   # GOP 2s
    rc = enc.call(16, HRESULT, (c_uint32, c_void_p, c_uint32), 0, tout.p, 0)
    print(f"    SetOutputType(H264 High 20Mbps GOP2s) -> {hr(rc)}", flush=True)
    if rc != 0:
        return 1

    # ⛔⛔ 顺序铁律：编码器必须**先 SetOutputType 再 SetInputType**。
    #    反过来（先输入）会拿到 MF_E_TRANSFORM_TYPE_NOT_SET(0xC00D6D60) ——
    #    "类型还没设"的报错出现在"我正在设类型"的调用上，极烧脑。
    #    输入类型挑食：只给 major/subtype/size/rate/interlace 会被拒，
    #    补 DEFAULT_STRIDE（非压缩跨距）与 PIXEL_ASPECT_RATIO(1:1) 才认。
    # ⛔ 优先试 RGB32 输入：它的内存布局(B,G,R,X) == dxcam 的 BGRA 输出
    #    == Qt QImage Format_RGB32 —— 三边一致就能**全程零色彩转换**
    #    （实测 CPU 转换 1080p 要 23~59ms，60fps 下直接没预算）。
    #    必须带 MF_MT_DEFAULT_STRIDE（RGB32 = W*4），否则被当无效类型。
    enc_in_fmt = None
    for g, tag, stride in ((GUID_RGB32, "RGB32", W * 4),
                           (GUID_NV12, "NV12", W)):
        tin = make_media_type()
        attr_set_guid(tin, GUID_MAJOR, GUID_VIDEO)
        attr_set_guid(tin, GUID_SUBTYPE, g)
        set_size(tin, GUID_FRAME_SIZE, W, H)
        set_ratio(tin, GUID_FRAME_RATE, FPS, 1)
        attr_set_uint32(tin, GUID_INTERLACE, 2)                # Progressive
        attr_set_uint32(tin, GUID_DEFAULT_STRIDE, stride)
        set_ratio(tin, GUID_PIXEL_ASPECT, 1, 1)
        rc = enc.call(15, HRESULT, (c_uint32, c_void_p, c_uint32), 0, tin.p, 0)
        print(f"    SetInputType({tag}) -> {hr(rc)}", flush=True)
        if rc == 0:
            enc_in_fmt = (tag, g)
            break
    if not enc_in_fmt:
        return 1

    info = OUT_STREAM_INFO()
    enc.call(7, HRESULT, (c_uint32, POINTER(OUT_STREAM_INFO)), 0, byref(info))
    provides = bool(info.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)
    iinfo = IN_STREAM_INFO()
    enc.call(6, HRESULT, (c_uint32, POINTER(IN_STREAM_INFO)), 0, byref(iinfo))
    print(f"    输入流信息：要求缓冲 cbSize={iinfo.cbSize}"
          f"（紧凑 NV12 = {W * H * 3 // 2}）"
          f"{'→ 缓冲太小，编码器读越界！' if iinfo.cbSize > W * H * 3 // 2 else ''}"
          f" alignment={iinfo.cbAlignment}", flush=True)
    enc.call(23, HRESULT, (c_uint32, c_uint64), MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    enc.call(23, HRESULT, (c_uint32, c_uint64), MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)

    dur = 10_000_000 // FPS
    rng = np.random.default_rng(42)
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    nals, srcs = [], []
    t_enc = 0.0
    N = 180
    NOT_ACCEPTING = 0xC00D36B5        # MF_E_NOTACCEPTING

    def pull():
        got = drain(enc, provides)
        if got:
            nals.append(b"".join(got))
            srcs.append(srcs_cur[0])
        return got

    srcs_cur = [None]
    for i in range(N):
        bgr = np.empty((H, W, 3), np.uint8)
        bgr[..., 0] = ((xx / W * 255 + i * 2) % 256).astype(np.uint8)
        bgr[..., 1] = ((yy / H * 255) % 256).astype(np.uint8)
        bgr[..., 2] = (((xx + yy) / (W + H) * 255) % 256).astype(np.uint8)
        # ⛔ 测试图必须用**平滑内容**（渐变+纯色块）：逐像素随机噪声经
        #    4:2:0 色度抽样后 PSNR 必然只有 11~13dB，会把"编解码正常"
        #    误判成"编码烂"（本轮因此白查了好几轮 cv2）。
        x0, y0 = (i * 7) % (W - 160), (i * 3) % (H - 160)
        bgr[y0:y0 + 160, x0:x0 + 160] = (250, 200, 60)     # BGR 纯色块
        bgr[y0 + 4:y0 + 40, x0 + 4:x0 + 150] = (30, 30, 220)
        srcs_cur[0] = bgr
        if enc_in_fmt[0] == "RGB32":
            # dxcam 出 BGRA(B,G,R,A)，MF RGB32 要 (B,G,R,X) —— 布局一致，
            # 直接把 BGRA 当 RGB32 喂（A 通道被忽略）。
            frame_bytes = np.ascontiguousarray(bgr[..., ::-1]).tobytes() \
                if bgr.shape[2] == 3 else np.ascontiguousarray(bgr).tobytes()
        else:
            frame_bytes = bgr_to_nv12(bgr)
        s = make_sample(frame_bytes, i * dur, dur)
        t0 = time.perf_counter()
        # ⛔ 编码器有内部缓冲：ProcessInput 可能返回 MF_E_NOTACCEPTING，
        #    标准打法是"拉输出 → 再喂"的循环（MSDN Basic MFT Processing
        #    Model）。第一版喂完 #0 直接喂 #1 就被 NOTACCEPTING 打脸。
        for attempt in range(8):
            rc = enc.call(24, HRESULT, (c_uint32, c_void_p, c_uint32), 0, s.p, 0)
            if rc == 0:
                break
            if rc == NOT_ACCEPTING:
                pull()
                continue
            print(f"    ProcessInput #{i} -> {hr(rc)}", flush=True)
            return 1
        else:
            print(f"    ProcessInput #{i} 反复不被接受", flush=True)
            return 1
        pull()
        t_enc += time.perf_counter() - t0

    tb = sum(len(n) for n in nals)
    idr = [i for i, n in enumerate(nals) if is_idr(n)]
    print(f"\n[2] 编码 {N} 帧 → {len(nals)} 帧；{t_enc*1000:.0f}ms 总耗时 "
          f"= {t_enc/max(1,len(nals))*1000:.2f}ms/帧", flush=True)
    print(f"    均码率 {tb*8/max(1,len(nals))*FPS/1e6:.1f} Mbps；"
          f"关键帧 #{idr[:6]}… 共 {len(idr)}（GOP≈{len(nals)//max(1,len(idr))} 帧）",
          flush=True)

    # ---- 静态帧量程标定 ----
    # ⛔ PSNR 11dB 不是编码烂，是**量程**：NVENC 默认 limited range
    #    (Y 16-235)，按全量程解会整体发灰。用同一张静态图连续编多帧，
    #    **从 IDR 开始按序**喂给解码器（孤立 P 帧没有参考帧，解出来必是
    #    垃圾 —— 第一版拿 static_nals[-2:] 就是这么翻车的），逐帧比对。
    print("\n[5] 静态帧量程标定", flush=True)
    # ⛔ 标定图用平滑图案：随机噪声过 4:2:0 抽样后 PSNR 只有 13dB，
    #    会把量程问题淹没在抽样噪声里。平滑图才能看清量程差异。
    _sy, _sx = np.mgrid[0:H, 0:W]
    static_bgr = np.empty((H, W, 3), np.uint8)
    static_bgr[..., 0] = ((_sx / W * 200) % 256).astype(np.uint8)
    static_bgr[..., 1] = ((_sy / H * 200) % 256).astype(np.uint8)
    static_bgr[..., 2] = 128
    static_bgr[H // 4:H // 2, W // 4:W // 2] = (30, 220, 250)
    static_bgr[H // 2:H * 3 // 4, W // 2:W * 3 // 4] = (250, 30, 30)
    static_nals = []
    for k in range(10):
        static_bgr[0, 0] = (k, k, k)      # 每帧差一个像素，逼出输出
        s2 = make_sample(
            np.ascontiguousarray(static_bgr[..., ::-1]).tobytes()
            if enc_in_fmt[0] == "RGB32" else bgr_to_nv12(static_bgr),
            (N + k) * dur, dur)
        got_static = []
        for _ in range(8):
            rc_in = enc.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                             0, s2.p, 0)
            if rc_in == 0:
                break
            if rc_in == 0xC00D36B5:        # NOTACCEPTING：先拉再喂
                got_static.extend(drain(enc, provides))
                continue
            break
        got_static.extend(drain(enc, provides))
        static_nals.extend(got_static)
    print(f"    静态段产出 {len(static_nals)} 帧，"
          f"大小 {[len(x) for x in static_nals]}", flush=True)

    decs = enum_mfts(CAT_DECODER, GUID_H264, GUID_NV12)
    if not decs:
        # ⛔ 有些解码器 MFT 不按 NV12 枚举输出类型 → 不过滤输出类型再试；
        #    还是没有就全 flags 全类型列一遍，看系统里到底有什么。
        decs = enum_mfts(CAT_DECODER, GUID_H264, None)
    if not decs:
        decs = enum_mfts(CAT_DECODER, None, None, flags=0x3F)
        print(f"    （全枚举视频解码器：{[n for n, _ in decs][:12]}）", flush=True)
    # ⛔ 别用列表第一个：全枚举里第一个是 MPEG 解码器。按名字挑 H264 的。
    pick_dec = next((d for d in decs if "H264" in d[0].upper()), decs[0])
    decs = [pick_dec]
    print(f"    选用解码器：{pick_dec[0]}", flush=True)
    print(f"\n[3] H.264 解码器 MFT × {len(decs)}：{[n for n, _ in decs]}", flush=True)
    if not decs:
        print("❌ 无解码器", flush=True)
        return 1
    dpv = c_void_p()
    rc_da = decs[0][1].call(33, HRESULT, (POINTER(G), POINTER(c_void_p)),
                            byref(IID_IMFTransform), byref(dpv))
    print(f"    解码器 ActivateObject -> {hr(rc_da)}", flush=True)
    if rc_da != 0 or not dpv.value:
        print("❌ 解码器激活失败", flush=True)
        return 1
    dec = MFObj(dpv.value)
    # ⛔ MS 的 H.264 解码器同样是**异步 MFT**：不解锁 → ProcessInput 全
    #    MF_E_TRANSFORM_ASYNC_LOCKED，表现为"解码 0 帧"且不报错。
    dattrs_p = c_void_p()
    if dec.call(8, HRESULT, (POINTER(c_void_p),), byref(dattrs_p)) == 0:
        dattrs = MFObj(dattrs_p.value)
        attr_set_uint32(dattrs, GUID_TRANSFORM_ASYNC, 0)
        attr_set_uint32(dattrs, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
        _, aware = attr_get_uint32(dattrs, GUID_D3D_AWARE)
        if aware and mgr is not None:
            dec.call(23, HRESULT, (c_uint32, c_uint64),
                     MFT_MESSAGE_SET_D3D_MANAGER, mgr.p.value)
    # ⛔ NOTIFY_BEGIN_STREAMING 必须等类型设好再发：实测在设类型前发，
    #    MS H.264 解码器直接 access violation（读 NULL）整个进程带走。
    din = make_media_type()
    attr_set_guid(din, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(din, GUID_SUBTYPE, GUID_H264)
    set_size(din, GUID_FRAME_SIZE, W, H)
    set_ratio(din, GUID_FRAME_RATE, FPS, 1)
    rc = dec.call(15, HRESULT, (c_uint32, c_void_p, c_uint32), 0, din.p, 0)
    print(f"    SetInputType(H264) -> {hr(rc)}", flush=True)
    out_fmt = None
    # ⛔ 先试 RGB32 直出（带 stride=W*4）：成了 Wall 端就能把字节直接
    #    塞进 QImage，零转换。NV12 兜底（需要 Wall 端做转换，见报告）。
    for g, tag, stride in ((GUID_RGB32, "RGB32", W * 4),
                           (GUID_NV12, "NV12", W)):
        dt = make_media_type()
        attr_set_guid(dt, GUID_MAJOR, GUID_VIDEO)
        attr_set_guid(dt, GUID_SUBTYPE, g)
        set_size(dt, GUID_FRAME_SIZE, W, H)
        set_ratio(dt, GUID_FRAME_RATE, FPS, 1)
        attr_set_uint32(dt, GUID_DEFAULT_STRIDE, stride)
        if dec.call(16, HRESULT, (c_uint32, c_void_p, c_uint32), 0, dt.p, 0) == 0:
            out_fmt = tag
            break
    print(f"    解码输出格式：{out_fmt}", flush=True)
    if not out_fmt:
        return 1
    # 问解码器：输出类型的真实跨距/尺寸（MF_MT_DEFAULT_STRIDE）
    cur = c_void_p()
    if dec.call(18, HRESULT, (c_uint32, POINTER(c_void_p)), 0, byref(cur)) == 0:
        mt_cur = MFObj(cur.value)
        rc_st, stride = attr_get_uint32(mt_cur, GUID_DEFAULT_STRIDE)
        rc_fs, fsz = attr_get_uint64(mt_cur, GUID_FRAME_SIZE)
        rc_sub, sub = attr_get_guid(mt_cur, GUID_SUBTYPE)
        print(f"    输出类型：stride={stride}(rc={hr(rc_st)}) "
              f"size={(fsz >> 32) & 0xFFFFFFFF}x{fsz & 0xFFFFFFFF} "
              f"sub={guid_str(sub)}", flush=True)
    dinfo = OUT_STREAM_INFO()
    dec.call(7, HRESULT, (c_uint32, POINTER(OUT_STREAM_INFO)), 0, byref(dinfo))
    dprov = bool(dinfo.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)
    _rc_s, _stride = attr_get_uint32(dec_cur_type_holder, GUID_DEFAULT_STRIDE) \
        if False else (0, 0)
    dec.call(23, HRESULT, (c_uint32, c_uint64), MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    dec.call(23, HRESULT, (c_uint32, c_uint64), MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)

    t_dec = 0.0
    psnrs = []
    dec_n = 0
    for i, nal in enumerate(nals):
        s = make_sample(nal, i * dur, dur)
        rc_d = dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32), 0, s.p, 0)
        if rc_d != 0:
            if i < 2:
                print(f"    解码 ProcessInput #{i} -> {hr(rc_d)}", flush=True)
            # 与编码同型：NOTACCEPTING 时先拉输出再重试
            if rc_d == 0xC00D36B5:
                drain(dec, dprov)
                rc_d = dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                                0, s.p, 0)
                if rc_d == 0 and i < 2:
                    print(f"    （拉输出后 #{i} 重试成功）", flush=True)
            if rc_d != 0:
                continue
        t0 = time.perf_counter()
        frames = drain(dec, dprov)
        t_dec += time.perf_counter() - t0
        for fb in frames:
            if i < 3 or len(fb) != W * H * 3 // 2:
                print(f"    [dbg] 帧 #{i} 解出 {len(fb)} 字节"
                      f"（紧凑 NV12 期望 {W * H * 3 // 2}）"
                      f"{'→ 有跨距填充！' if len(fb) != W * H * 3 // 2 else ''}",
                      flush=True)
            img = frame_to_rgb(fb, out_fmt, W, H)
            if img is None:
                continue
            if i < len(srcs):
                mse = float(((img.astype(np.float32)
                              - srcs[i][:, :, ::-1].astype(np.float32)) ** 2).mean())
                if mse > 0:
                    psnrs.append(10 * np.log10(255.0 ** 2 / mse))
            dec_n += 1
    print(f"\n[4] 解码 {dec_n}/{len(nals)} 帧，"
          f"{t_dec/max(1,dec_n)*1000:.2f}ms/帧", flush=True)
    if psnrs:
        a = np.array(psnrs)
        print(f"    PSNR 均值 {a.mean():.1f}dB / 最小 {a.min():.1f}dB"
              f"（>40dB 近无损）", flush=True)
    want = static_bgr[:, :, ::-1].astype(np.float32)      # RGB
    # ---- 先验证我自己的 NV12 往返（不经过编解码器）----
    # 往返 PSNR 低 → bgr_to_nv12 / frame_to_rgb 有 bug；高 → 问题在编解码链路
    rt = frame_to_rgb(bgr_to_nv12(static_bgr), out_fmt, W, H)
    if rt is not None:
        mse = float(((rt.astype(np.float32) - want) ** 2).mean())
        print(f"    [往返] NV12 打包+解包（无编解码器）PSNR = "
              f"{10 * np.log10(255.0 ** 2 / mse):.1f}dB", flush=True)
    else:
        print("    [往返] 解不出来", flush=True)

    # ---- 量程标定的解码与比对（必须在解码器建好、类型设好之后）----
    for tag, expand in (("全量程", False), ("limited(16-235)", True)):
        ps = []
        for nal in static_nals:
            s3 = make_sample(nal, 0, dur)
            if dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                        0, s3.p, 0) != 0:
                drain(dec, dprov)
                if dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                            0, s3.p, 0) != 0:
                    continue
            for fb in drain(dec, dprov):
                img = frame_to_rgb(fb, out_fmt, W, H, expand=expand)
                if img is None:
                    continue
                mse = float(((img.astype(np.float32) - want) ** 2).mean())
                if mse > 0:
                    ps.append(10 * np.log10(255.0 ** 2 / mse))
        print(f"    量程[{tag}]：解出 {len(ps)} 帧，"
              f"PSNR 均值 {float(np.mean(ps)):.1f}dB" if ps else
              f"    量程[{tag}]：没解出帧", flush=True)

    #  dump 一张解码帧 + 源帧，肉眼判断损坏形态
    if static_nals:
        s9 = make_sample(static_nals[0], 0, dur)
        if dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32), 0, s9.p, 0) == 0:
            for fb in drain(dec, dprov):
                img9 = frame_to_rgb(fb, out_fmt, W, H)
                if img9 is not None:
                    from PIL import Image
                    Image.fromarray(img9).save("tools/_dbg_dec.png")
                    # Y 平面单独存图：Y 正常 → 问题在 UV；Y 也斜 → 整体错位
                    y_only = np.frombuffer(fb[:W * H], np.uint8).reshape(H, W)
                    Image.fromarray(y_only).save("tools/_dbg_y.png")
                    np.save("tools/_dbg_nv12.npy", np.frombuffer(fb, np.uint8))
                    np.save("tools/_dbg_want.npy", want.astype(np.uint8))
                    print(f"    [dump] 原始 NV12 {len(fb)} 字节已存 "
                          f"_dbg_nv12.npy", flush=True)
                    # UV 交错情况也存一张（按 NV12 与 NV21 两种假设）
                    uv_raw = np.frombuffer(fb[W * H:W * H + W * H // 2],
                                           np.uint8).reshape(H // 2, W)
                    Image.fromarray(uv_raw).save("tools/_dbg_uv.png")
                    Image.fromarray(want.astype(np.uint8)).save("tools/_dbg_want.png")
                    print("    已存 tools/_dbg_dec.png（解码）与 _dbg_want.png（源）",
                          flush=True)
                    break

    print("\n=== 结论 ===", flush=True)
    per = t_enc / max(1, len(nals))
    print(f"编码 {per*1000:.2f}ms/帧 → "
          f"{'✅ 60fps 有余量' if per < 0.0167 else '❌ 太慢'}；"
          f"输出 {out_fmt}；PSNR "
          f"{'✅' if psnrs and float(np.mean(psnrs)) > 35 else '⚠️'}", flush=True)
    mf.MFShutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
