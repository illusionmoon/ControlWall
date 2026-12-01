"""mfenc —— 被控端 H.264 硬编通路：dxcam 的 BGR 帧 → NV12 → NAL。

架构（2026-10-21，全部本机实测）：
  dxcam grab() 出 BGR numpy（CPU）
    → GPUColorConv：UpdateSubresource 上传 BGRA 纹理 → 计算着色器
      两个 dispatch（Y / UV）写同一个结构化缓冲（**标准 BT.601 全量程**，
      与 numpy 参考实现一致）→ staging → Map → NV12 bytes
    → cwmf.H264Encoder（NVENC，1.5ms/帧）
    → NAL 字节

⛔ 为什么不用 CPU 做 BGR→NV12：实测 numpy 60ms/帧（chroma 2x2 的
   跨步 astype 一项就 42ms），1080p60 的预算是 16.7ms —— 死路。
⛔ 为什么不用 D3D11 VideoProcessor / MF Video Processor MFT：
   前者缺权威 vtable 顺序（头文件拿不到，猜错=直接崩），后者实测
   ProcessInput 全 S_OK 但一个输出帧都不产。
⛔⛔ 为什么 D3D11 调用走**裸 vtable**：dxcam 用 comtypes 定义接口时
   大部分方法没声明参数（`STDMETHOD(None, "Dispatch")`），带参调用
   直接 "this function takes 0 arguments (3 given)"。裸调用的
   vtable 索引按方法名从 dxcam 的 `_methods_` 列表**现算** ——
   不猜任何一个索引。
⛔ 线程绑定：所有 D3D11/MF 对象必须在**采集线程**创建和使用
   （dxcam 的设备就在那个线程建，COM 户型一致才安全）。
⛔ 结构化缓冲：Format=DXGI_FORMAT_UNKNOWN(0)，StructureByteStride=4，
   总字节数必须能被 4 整除（1920×1080×1.5=3110400 ✓）。
⛔ 着色器只吃 4 通道纹理：dxcam 出 BGR(3)，预分配一个 (H,W,4) 缓冲
   每帧填前三通道（A 恒 0，着色器只读 .bgr）。
"""

import ctypes
import os
import sys
import time

import numpy as np

# 让 `import cwmf` 在两种跑法下都成立：
#   源码跑（python agent/agent.py）——agent/ 在 sys.path，项目根不在；
#   PyInstaller exe ——所有模块平铺在解包目录，cwmf 本就能导入。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import cwmf

# ------------------------------------------------------------------ 常量
D3D11_USAGE_DEFAULT = 0
D3D11_USAGE_STAGING = 3
D3D11_BIND_SHADER_RESOURCE = 8
D3D11_BIND_UNORDERED_ACCESS = 128
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_RESOURCE_MISC_BUFFER_STRUCTURED = 0x40
D3D11_MAP_READ = 1
DXGI_FORMAT_UNKNOWN = 0
DXGI_FORMAT_R8_UNORM = 61              # ⛔ 实测确认：着色器逐字节读出即上传值
                                        #   （56 是双字节格式，读出来会跳字节）
D3D_SRV_DIMENSION_TEXTURE2D = 4
D3D11_UAV_DIMENSION_BUFFER = 1

# HLSL 模板：WIDTH/HEIGHT 编译期内联，免常量缓冲。
# ⛔⛔ UNORM 纹理读出的是**[0,1] 归一化浮点**，必须 *255 才是像素值！
#     第一版忘了乘 → uint(0.299)=0，整幅 Y 全零（且不报错）。
# ⛔ 输入是**单张 R8 宽纹理**（宽=W*3，行距=W*3）：dxcam 的 BGR 帧
#    内存布局正好是"每像素 3 字节连续"，可以**零拷贝直接上传**
#    （BGRA 4 通道纹理要先填 A 通道，numpy 跨步写实测 14.3ms/帧，
#     而 cv2 的 merge/cvtColor 在这个构建里全是坏的）。
#    代价是着色器每像素读 3 个纹素（纹理缓存，实测无感）。
# ⛔ 系数与 numpy 参考实现逐个一致（BT.601 全量程）：
#    Y  = .114B + .587G + .299R
#    Cb = .5B - .331264G - .168736R + 128
#    Cr = -.081312B - .418688G + .5R + 128
#    归一化下 128/255 = 0.50196。
# 字节序：Y 每线程 4 像素 → 1 uint（低位=靠前的像素）；
#         UV 每线程 2 个色度样本 → 1 uint = U0,V0,U1,V1。
HLSL_Y = """
RWStructuredBuffer<uint> gOut : register(u0);
Texture2D<float> gSrc : register(t0);

[numthreads(8, 8, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID)
{
    uint2 p = tid.xy * uint2(4, 1);
    uint v = 0;
    [unroll]
    for (int i = 3; i >= 0; --i) {
        uint x = (p.x + i) * 3;
        float b = gSrc[uint2(x, tid.y)];
        float g = gSrc[uint2(x + 1, tid.y)];
        float r = gSrc[uint2(x + 2, tid.y)];
        v = (v << 8) | uint(saturate(dot(float3(b, g, r),
                                         float3(0.114, 0.587, 0.299)))
                           * 255.0 + 0.5);
    }
    gOut[(tid.y * WIDTH + p.x) >> 2] = v;
}
"""

HLSL_UV = """
RWStructuredBuffer<uint> gOut : register(u0);
Texture2D<float> gSrc : register(t0);

[numthreads(8, 8, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID)
{
    uint2 c = tid.xy * uint2(2, 1);      // 2 chroma samples per thread
    uint2 q = c * 2;
    uint uv = 0;
    [unroll]
    for (int k = 1; k >= 0; --k) {
        float3 s = (float3)0;
        [unroll]
        for (int dy = 0; dy < 2; ++dy) {
            [unroll]
            for (int dx = 0; dx < 2; ++dx) {
                uint x = (q.x + k * 2 + dx) * 3;
                uint yy = q.y + dy;
                s += float3(gSrc[uint2(x, yy)],
                            gSrc[uint2(x + 1, yy)],
                            gSrc[uint2(x + 2, yy)]);
            }
        }
        s *= 0.25;
        float cb = saturate(dot(s, float3(0.5, -0.331264, -0.168736))
                            + 0.50196) * 255.0 + 0.5;
        float cr = saturate(dot(s, float3(-0.081312, -0.418688, 0.5))
                            + 0.50196) * 255.0 + 0.5;
        uv = (uv << 8) | uint(cr);
        uv = (uv << 8) | uint(cb);
    }
    uint off = WIDTH * HEIGHT + tid.y * WIDTH + tid.x * 4;
    gOut[off >> 2] = uv;
}
"""


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [("pData", ctypes.c_void_p),
                ("RowPitch", ctypes.c_uint32),
                ("DepthPitch", ctypes.c_uint32)]


class _SRV_DESC(ctypes.Structure):
    _fields_ = [("Format", ctypes.c_uint32), ("ViewDimension", ctypes.c_uint32),
                ("_u", ctypes.c_uint32 * 4)]


class _UAV_DESC(ctypes.Structure):
    _fields_ = [("Format", ctypes.c_uint32), ("ViewDimension", ctypes.c_uint32),
                ("_u", ctypes.c_uint32 * 4)]


class _BUF_DESC(ctypes.Structure):
    _fields_ = [("ByteWidth", ctypes.c_uint32), ("Usage", ctypes.c_uint32),
                ("BindFlags", ctypes.c_uint32),
                ("CPUAccessFlags", ctypes.c_uint32),
                ("MiscFlags", ctypes.c_uint32),
                ("StructureByteStride", ctypes.c_uint32)]


class _Blob:
    """ID3DBlob（D3DCompile 的字节码/错误信息）。"""

    def __init__(self, ptr):
        self.p = ptr

    def bytes(self):
        if not self.p:
            return b""
        vtbl = ctypes.cast(self.p, ctypes.POINTER(ctypes.c_void_p))[0]
        gp = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p)(
            ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[3])
        gs = ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_void_p)(
            ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[4])
        ptr, n = gp(self.p), gs(self.p)
        return ctypes.string_at(ptr, n) if ptr and n else b""

    def release(self):
        if not self.p:
            return
        vtbl = ctypes.cast(self.p, ctypes.POINTER(ctypes.c_void_p))[0]
        rel = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(
            ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[2])
        rel(self.p)


def _compile_hlsl(src, entry="CSMain", target="cs_5_0"):
    """现场编译 HLSL → (字节码, 错误信息)。失败时字节码为 b""。"""
    try:
        d3dc = ctypes.WinDLL("d3dcompiler_47")
    except Exception:
        return b"", "d3dcompiler_47 加载失败"
    # ⛔ argtypes 必须显式声明：不声明时 ctypes 把 Python str 当宽字符传，
    #    D3DCompile 只读到 'c' 一个字符 → "unrecognized compiler target 'c'"。
    #    所有字符串参数一律用 bytes。
    d3dc.D3DCompile.restype = ctypes.c_int32
    d3dc.D3DCompile.argtypes = [PV, CU32, ctypes.c_char_p, PV, PV,
                                ctypes.c_char_p, ctypes.c_char_p,
                                U32, U32, PV, PV]
    code = ctypes.c_void_p()
    err = ctypes.c_void_p()
    rc = d3dc.D3DCompile(src.encode("ascii"), len(src), b"cwmf", None, None,
                         entry.encode("ascii"), target.encode("ascii"),
                         1, 0, ctypes.byref(code), ctypes.byref(err))
    # ⛔ D3DCompile 返回的两个 ID3DBlob 是 caller-owned，必须 Release。
    #    每次建 GPUColorConv 编译 2 个着色器 → 不还会随编码器重建线性累积。
    blob = eblob = None
    try:
        if rc != 0 or not code.value:
            msg = ""
            if err.value:
                try:
                    eblob = _Blob(err.value)
                    msg = eblob.bytes().decode("utf-8", "replace")
                except Exception:
                    pass
            return b"", f"D3DCompile 失败 {rc & 0xFFFFFFFF:08X} {msg[:300]}"
        blob = _Blob(code.value)
        return blob.bytes(), ""
    finally:
        for b in (blob, eblob):
            try:
                if b is not None:
                    b.release()
            except Exception:
                pass


# ------------------------------------------------------------------ 裸调用
U32 = ctypes.c_uint32
PV = ctypes.c_void_p
P_PV = ctypes.POINTER(ctypes.c_void_p)
CU32 = ctypes.c_size_t


class _Raw:
    """comtypes 对象的裸 vtable 直调。

    ⛔ dxcam 的 comtypes 定义大部分方法不带参数列表，带参调用会
       "takes 0 arguments" —— 这里全部裸调。
    ⛔⛔ 索引 = IUnknown(3) + **继承链上的方法数** + 本类 _methods_ 位置。
       ID3D11DeviceContext 继承 ID3D11DeviceChild（4 个方法：
       GetDevice/GetPrivateData/SetPrivateData/SetPrivateDataInterface
       —— dxcam 少声明了 SetName，所以是 4 不是 5），BASE=7。
       少算这个偏移 → 调到的全是邻居方法（Map 调成 Unmap 之类），
       而且**不报错**（void 方法返回 0），极难查。BASE 一律从
       comtypes 的 MRO 现算，不写死。
    """

    def __init__(self, com_ptr, iface_cls, base):
        self.p = ctypes.cast(com_ptr, ctypes.c_void_p).value
        self.base = base
        self.names = [m[1] for m in iface_cls._methods_]

    def call(self, name, restype, argtypes, *args):
        idx = self.base + self.names.index(name)
        vtbl = ctypes.cast(self.p, ctypes.POINTER(ctypes.c_void_p))[0]
        fn = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(
            ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[idx])
        return fn(self.p, *args)


def _ctx_base():
    """ID3D11DeviceContext 自己的方法在 vtable 里的起始索引（现算）。"""
    from dxcam._libs.d3d11 import ID3D11DeviceChild
    return 3 + len(ID3D11DeviceChild._methods_)


def _release_pv(p):
    """归还一个裸 D3D11 COM 指针（vtable[2] = IUnknown::Release）。

    ⛔ 这些对象是 CreateTexture2D/CreateBuffer/... 直接返回的，引用计数 +1，
       Python 的 c_void_p 出作用域**不会**调用 Release。设备是共享且长期
       存活的，注释里那句「随 dxcam 设备生命周期」只在进程退出时成立 ——
       编码器每次重建就白送一整套资源（1080p 约 12.4MB）给系统，
       是 2026-11-12「33GB 提交内存」的第二条泄漏路径。
    """
    if p is None or not getattr(p, "value", None):
        return
    try:
        vtbl = ctypes.cast(p, ctypes.POINTER(ctypes.c_void_p))[0]
        if not vtbl:
            return
        fn = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(
            ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[2])
        fn(p)
    except Exception:
        pass


class GPUColorConv:
    """GPU BGR→NV12（计算着色器）。复用 dxcam 的设备，不新建。

    所有方法必须在**采集线程**调用。失败即抛异常，调用方回落 CPU。
    ⛔ 生命周期：用完必须 close() —— 7 个 D3D11 对象都是 caller-owned。
    """

    _PV_FIELDS = ("src_tex", "srv", "out_buf", "uav", "stage_buf",
                  "cs_y", "cs_uv")

    def __init__(self, device, context, w, h):
        from dxcam._libs.d3d11 import (D3D11_TEXTURE2D_DESC,
                                       ID3D11Device, ID3D11DeviceContext)
        self._tdesc = D3D11_TEXTURE2D_DESC
        self._dev_raw = _Raw(device, ID3D11Device, 3)
        self._ctx_raw = _Raw(context, ID3D11DeviceContext, _ctx_base())
        self._closed = False
        for _n in self._PV_FIELDS:
            setattr(self, _n, None)
        self._one_srv = self._null_uav = self._one_uav = None
        self.w = int(w)
        self.h = int(h)
        self.nv12_bytes = w * h * 3 // 2
        if w % 4 or h % 2 or self.nv12_bytes % 4:
            raise ValueError(f"尺寸 {w}x{h} 不满足 W%4==0/H%2==0/字节数%4==0")
        try:
            self._build(w, h)
        except Exception:
            # ⛔ _build 中途失败（着色器编译/某个 Create* 失败）时，
            #    此前已建好的那几个对象也必须还，否则静默泄漏。
            self.close()
            raise

    def close(self):
        """逐个归还 7 个 D3D11 COM 对象；幂等，防双释放。"""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        for name in self._PV_FIELDS:
            p = getattr(self, name, None)
            if p is not None:
                _release_pv(p)
                setattr(self, name, None)
        # 这三个是 (PV*1) 值拷贝（借用指针，未 AddRef），只清引用不 Release。
        self._one_srv = self._null_uav = self._one_uav = None

    # ---------------------------------------------------------- 构建
    def _build(self, w, h):
        from dxcam._libs.d3d11 import D3D11_TEXTURE2D_DESC

        # 输入 R8 宽纹理：宽 = W*3（BGR 每像素 3 字节），行距 = W*3
        # —— dxcam 的 BGR 帧可以直接零拷贝上传（见模块文档）。
        desc = D3D11_TEXTURE2D_DESC()
        desc.Width = w * 3
        desc.Height = h
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.Format = DXGI_FORMAT_R8_UNORM
        desc.SampleDesc.Count = 1
        desc.Usage = D3D11_USAGE_DEFAULT
        desc.BindFlags = D3D11_BIND_SHADER_RESOURCE
        self.src_tex = PV()
        rc = self._dev_raw.call(
            "CreateTexture2D", U32, (PV, PV, PV),
            ctypes.byref(desc), None, ctypes.byref(self.src_tex))
        if rc != 0:
            raise RuntimeError(
                f"CreateTexture2D(R8 {w * 3}x{h}) {rc & 0xFFFFFFFF:08X}")

        sd = _SRV_DESC(DXGI_FORMAT_R8_UNORM,
                       D3D_SRV_DIMENSION_TEXTURE2D, (0, 1, 0, 0))
        self.srv = PV()
        rc = self._dev_raw.call(
            "CreateShaderResourceView", U32, (PV, PV, PV),
            self.src_tex, ctypes.byref(sd), ctypes.byref(self.srv))
        if rc != 0:
            raise RuntimeError(
                f"CreateShaderResourceView {rc & 0xFFFFFFFF:08X}")

        # 结构化输出缓冲（DEFAULT + UAV）
        bd = _BUF_DESC(self.nv12_bytes, D3D11_USAGE_DEFAULT,
                       D3D11_BIND_UNORDERED_ACCESS, 0,
                       D3D11_RESOURCE_MISC_BUFFER_STRUCTURED, 4)
        self.out_buf = PV()
        rc = self._dev_raw.call(
            "CreateBuffer", U32, (PV, PV, PV),
            ctypes.byref(bd), None, ctypes.byref(self.out_buf))
        if rc != 0:
            raise RuntimeError(f"CreateBuffer(UAV) {rc & 0xFFFFFFFF:08X}")
        ud = _UAV_DESC(DXGI_FORMAT_UNKNOWN, D3D11_UAV_DIMENSION_BUFFER,
                       (0, self.nv12_bytes // 4, 0, 0))
        self.uav = PV()
        rc = self._dev_raw.call(
            "CreateUnorderedAccessView", U32, (PV, PV, PV),
            self.out_buf, ctypes.byref(ud), ctypes.byref(self.uav))
        if rc != 0:
            raise RuntimeError(
                f"CreateUnorderedAccessView {rc & 0xFFFFFFFF:08X}")

        # staging 读回缓冲
        sb = _BUF_DESC(self.nv12_bytes, D3D11_USAGE_STAGING, 0,
                       D3D11_CPU_ACCESS_READ, 0, 4)
        self.stage_buf = PV()
        rc = self._dev_raw.call(
            "CreateBuffer", U32, (PV, PV, PV),
            ctypes.byref(sb), None, ctypes.byref(self.stage_buf))
        if rc != 0:
            raise RuntimeError(
                f"CreateBuffer(staging) {rc & 0xFFFFFFFF:08X}")

        # 编译着色器（W/H 内联）
        code_y, err = _compile_hlsl(HLSL_Y.replace("WIDTH", str(w)))
        if not code_y:
            raise RuntimeError(f"Y 着色器编译失败：{err}")
        code_uv, err = _compile_hlsl(HLSL_UV.replace("WIDTH", str(w))
                                     .replace("HEIGHT", str(h)))
        if not code_uv:
            raise RuntimeError(f"UV 着色器编译失败：{err}")
        self.cs_y = PV()
        self.cs_uv = PV()
        rc = self._dev_raw.call(
            "CreateComputeShader", U32, (PV, CU32, PV, PV),
            code_y, len(code_y), None, ctypes.byref(self.cs_y))
        if rc != 0:
            raise RuntimeError(
                f"CreateComputeShader(Y) {rc & 0xFFFFFFFF:08X}")
        rc = self._dev_raw.call(
            "CreateComputeShader", U32, (PV, CU32, PV, PV),
            code_uv, len(code_uv), None, ctypes.byref(self.cs_uv))
        if rc != 0:
            raise RuntimeError(
                f"CreateComputeShader(UV) {rc & 0xFFFFFFFF:08X}")

        self._one_srv = (PV * 1)(self.srv)
        self._null_uav = (PV * 1)()
        self._one_uav = (PV * 1)(self.uav)

    # ---------------------------------------------------------- 转换
    def convert(self, bgr):
        """BGR numpy(H,W,3) → NV12 bytes（stride=W，紧凑）。

        ⛔ 输入必须 C 连续（dxcam 的默认输出）。行距 W*3 正好等于
           BGR 帧的内存布局 → 零拷贝直传。
        """
        if getattr(self, "_closed", False):
            raise RuntimeError("GPUColorConv 已关闭，不能再 convert")
        w, h = self.w, self.h
        if bgr.shape[0] != h or bgr.shape[1] != w or bgr.shape[2] != 3:
            raise ValueError(f"帧尺寸 {bgr.shape} != {h}x{w}x3")
        # ⛔ 必须 C 连续：负步进视图（如 bgr[:, :, ::-1]）的 .ctypes.data
        #    指向逻辑首元素（物理偏移 2），整幅错位一字节 —— 不报错，
        #    但解出来的图整体花掉（本轮实测 PSNR 11.7dB 的假象）。
        if not bgr.flags["C_CONTIGUOUS"]:
            bgr = np.ascontiguousarray(bgr)
        # 1) 整帧零拷贝上传（pitch = W*3 = BGR 帧的自然行距）
        rc = self._ctx_raw.call(
            "UpdateSubresource", U32,
            (PV, U32, PV, PV, U32, U32),
            self.src_tex, 0, None, bgr.ctypes.data, w * 3, w * 3 * h)
        if rc != 0:
            raise RuntimeError(f"UpdateSubresource {rc & 0xFFFFFFFF:08X}")
        # 2) Y pass：每线程 4 像素
        self._ctx_raw.call("CSSetShader", None, (PV, PV, U32),
                           self.cs_y, None, 0)
        self._ctx_raw.call("CSSetShaderResources", None, (U32, U32, P_PV),
                           0, 1, self._one_srv)
        self._ctx_raw.call("CSSetUnorderedAccessViews", None,
                           (U32, U32, P_PV, PV),
                           0, 1, self._one_uav, None)
        self._ctx_raw.call("Dispatch", None, (U32, U32, U32),
                           (w // 4 + 7) // 8, (h + 7) // 8, 1)
        self._ctx_raw.call("CSSetUnorderedAccessViews", None,
                           (U32, U32, P_PV, PV),
                           0, 1, self._null_uav, None)
        # 3) UV pass：每线程 2 个色度样本
        self._ctx_raw.call("CSSetShader", None, (PV, PV, U32),
                           self.cs_uv, None, 0)
        self._ctx_raw.call("CSSetShaderResources", None, (U32, U32, P_PV),
                           0, 1, self._one_srv)
        self._ctx_raw.call("CSSetUnorderedAccessViews", None,
                           (U32, U32, P_PV, PV),
                           0, 1, self._one_uav, None)
        self._ctx_raw.call("Dispatch", None, (U32, U32, U32),
                           (w // 4 + 7) // 8, (h // 2 + 7) // 8, 1)
        self._ctx_raw.call("CSSetUnorderedAccessViews", None,
                           (U32, U32, P_PV, PV),
                           0, 1, self._null_uav, None)
        # 4) 拷回 staging 并 Map
        self._ctx_raw.call("CopyResource", None, (PV, PV),
                           self.stage_buf, self.out_buf)
        mapped = D3D11_MAPPED_SUBRESOURCE()
        rc = self._ctx_raw.call(
            "Map", U32, (PV, U32, U32, U32, PV),
            self.stage_buf, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped))
        if rc != 0:
            raise RuntimeError(f"Map {rc & 0xFFFFFFFF:08X}")
        try:
            if not mapped.pData:
                raise RuntimeError("Map 返回空指针")
            return ctypes.string_at(mapped.pData, self.nv12_bytes)
        finally:
            self._ctx_raw.call("Unmap", None, (PV, U32),
                               self.stage_buf, 0)


# ------------------------------------------------------------------ CPU 兜底
_MY = np.array([0.114, 0.587, 0.299], np.float32)
_MCB = np.array([0.5, -0.331264, -0.168736], np.float32)
_MCR = np.array([-0.081312, -0.418688, 0.5], np.float32)


def cpu_pack(bgr):
    """CPU BGR→NV12（兜底：~60ms/帧，仅供 GPU 路径不可用时保功能）。"""
    h, w = bgr.shape[:2]
    f = bgr.astype(np.float32)
    y = f @ _MY
    sub = (bgr[0::2, 0::2].astype(np.float32) + bgr[1::2, 0::2]
           + bgr[0::2, 1::2] + bgr[1::2, 1::2]) * 0.25
    cb = sub @ _MCB + 128.0
    cr = sub @ _MCR + 128.0
    out = np.full((h // 2 * 3, w), 128, np.uint8)
    out[:h, :w] = y
    uv = out[h:].reshape(h // 2, w)
    uv[:, 0:w:2] = cb
    uv[:, 1:w:2] = cr
    return out.tobytes()


# ------------------------------------------------------------------ 对外
class H264Host:
    """被控端 H.264 直播编码器（GPU 转换 + NVENC）。

    用法（采集线程）：
        host = H264Host(cam, w, h, fps=60)     # cam: dxcam Camera
        nal = host.feed(bgr_frame)             # 可能返回 b""（静止跳帧）
        host.force_keyframe()                  # 新客户端接入时
        host.close()
    stats 暴露分段耗时，/perf 可查。
    """

    def __init__(self, cam=None, w=1920, h=1080, fps=60, bitrate=None,
                 device=None, context=None):
        self.w = int(w)
        self.h = int(h)
        self.fps = int(fps)
        self.using_gpu = False
        self.note = ""
        self.stats = {"conv_ms": 0.0, "enc_ms": 0.0, "n": 0}
        if device is None and cam is not None:
            dev = getattr(cam, "_device", None)
            if dev is not None:
                device = getattr(dev, "device", None)
                context = context or getattr(dev, "im_context", None)
        self.conv = None
        if device is not None and context is not None:
            try:
                self.conv = GPUColorConv(device, context, self.w, self.h)
                self.using_gpu = True
                self.note = "D3D11 计算着色器"
            except Exception as e:
                self.note = f"GPU 转换不可用（{e}），回落 CPU 打包"
                self.conv = None
        else:
            self.note = "拿不到 dxcam 设备，用 CPU 打包"
        self.enc = cwmf.H264Encoder(self.w, self.h, fps=self.fps,
                                    bitrate=bitrate)

    def feed(self, bgr):
        h, w = bgr.shape[:2]
        # ⛔ 尺寸不符 = 屏幕分辨率变了（RDP 重连/换显示器/改显示设置）。
        #    不能默默用旧尺寸喂：NVENC 对错尺寸缓冲区静默返回空 NAL
        #    → _h264_latest 不更新 → 客户端画面**冻住**且双方都不报错
        #    （项目最忌讳的「冻住但全绿」）。抛出去让 _h264_feed 的异常
        #    路径发错误帧（0x02）→ 客户端回落 JPEG 并说清原因。
        if (w, h) != (self.w, self.h):
            raise RuntimeError(
                f"屏幕分辨率变化（{self.w}x{self.h} → {w}x{h}），"
                f"请重新开启原画模式")
        t0 = time.perf_counter()
        nv12 = (self.conv.convert(bgr) if self.conv is not None
                else cpu_pack(bgr))
        t1 = time.perf_counter()
        nal = self.enc.encode(nv12, self.w)
        t2 = time.perf_counter()
        n = self.stats["n"]
        self.stats["conv_ms"] = (self.stats["conv_ms"] * n
                                 + (t1 - t0) * 1000) / (n + 1)
        self.stats["enc_ms"] = (self.stats["enc_ms"] * n
                                + (t2 - t1) * 1000) / (n + 1)
        self.stats["n"] = n + 1
        return nal

    def force_keyframe(self):
        self.enc.force_keyframe()

    def close(self):
        try:
            self.enc.close()
        except Exception:
            pass
        # ⛔ 2026-11-12：编码器每次异常重建都会新建一套 GPUColorConv，
        #    旧的那套必须显式归还 7 个 D3D11 对象（共享设备不会替我们释放）。
        try:
            if self.conv is not None:
                self.conv.close()
        except Exception:
            pass
        self.conv = None
