"""1x1 纹理 + 着色器读回：判定 DXGI 格式常量值与通道序。"""
import sys
import ctypes

sys.path.insert(0, ".")
import numpy as np
import dxcam
from ctypes import c_void_p, POINTER, c_uint32, byref, cast
from dxcam._libs.d3d11 import (D3D11_TEXTURE2D_DESC, ID3D11Device,
                               ID3D11DeviceContext, ID3D11DeviceChild)
from agent.mfenc import (_Raw, _ctx_base, _compile_hlsl, _SRV_DESC, _UAV_DESC,
                         _BUF_DESC)

FMT = int(sys.argv[1])          # 纹理/SRV 格式
SWZ = sys.argv[2]               # 着色器里读的通道：bgr 或 rgb

cam = dxcam.create(output_color="BGR")
import time
time.sleep(0.8)
dev = cam._device
dr = _Raw(dev.device, ID3D11Device, 3)
cr = _Raw(dev.im_context, ID3D11DeviceContext, _ctx_base())

W = H = 1
d = D3D11_TEXTURE2D_DESC()
d.Width, d.Height, d.MipLevels, d.ArraySize = W, H, 1, 1
d.Format = FMT
d.SampleDesc.Count = 1
d.Usage = 0
d.BindFlags = 8
tex = c_void_p()
rc = dr.call("CreateTexture2D", c_uint32, (c_void_p, c_void_p, c_void_p),
             byref(d), None, byref(tex))
if rc != 0:
    print(f"FMT={FMT} CreateTexture2D 失败 0x{rc & 0xFFFFFFFF:08X}")
    sys.exit(1)
sd = _SRV_DESC(FMT, 4, (0, 1, 0, 0))
srv = c_void_p()
rc = dr.call("CreateShaderResourceView", c_uint32,
             (c_void_p, c_void_p, c_void_p), tex, byref(sd), byref(srv))
if rc != 0:
    print(f"FMT={FMT} CreateSRV 失败 0x{rc & 0xFFFFFFFF:08X}")
    sys.exit(1)

# 上传 (B=0, G=0, R=255, A=255) —— 若格式真是 B8G8R8A8 且按 bgr 读，Y 应≈76
px = np.array([[[0, 0, 255, 255]]], np.uint8)
cr.call("UpdateSubresource", c_uint32,
        (c_void_p, c_uint32, c_void_p, c_void_p, c_uint32, c_uint32),
        tex, 0, None, px.ctypes.data, 4, 4)

bd = _BUF_DESC(16, 0, 128, 0, 0x40, 4)
out_buf = c_void_p()
dr.call("CreateBuffer", c_uint32, (c_void_p, c_void_p, c_void_p),
        byref(bd), None, byref(out_buf))
ud = _UAV_DESC(0, 1, (0, 4, 0, 0))
uav = c_void_p()
dr.call("CreateUnorderedAccessView", c_uint32, (c_void_p, c_void_p, c_void_p),
        out_buf, byref(ud), byref(uav))
sb = _BUF_DESC(16, 3, 0, 0x20000, 0, 4)
stage = c_void_p()
dr.call("CreateBuffer", c_uint32, (c_void_p, c_void_p, c_void_p),
        byref(sb), None, byref(stage))

SRC = """
RWStructuredBuffer<uint> gOut : register(u0);
Texture2D<float4> gSrc : register(t0);
[numthreads(1, 1, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID)
{
    float4 c = gSrc[uint2(0, 0)];
    float3 v = c.%s;
    gOut[0] = uint(saturate(dot(v, float3(0.114, 0.587, 0.299))) * 255.0 + 0.5);
    gOut[1] = uint(c.r * 255.0 + 0.5);
    gOut[2] = uint(c.g * 255.0 + 0.5);
    gOut[3] = uint(c.b * 255.0 + 0.5);
}
""" % SWZ
code, err = _compile_hlsl(SRC)
if not code:
    print("编译失败:", err)
    sys.exit(1)
cs = c_void_p()
dr.call("CreateComputeShader", c_uint32,
        (c_void_p, ctypes.c_size_t, c_void_p, c_void_p),
        code, len(code), None, byref(cs))
one_srv = (c_void_p * 1)(srv)
one_uav = (c_void_p * 1)(uav)
null_uav = (c_void_p * 1)()
cr.call("CSSetShader", None, (c_void_p, c_void_p, c_uint32), cs, None, 0)
cr.call("CSSetShaderResources", None, (c_uint32, c_uint32, POINTER(c_void_p)),
        0, 1, one_srv)
cr.call("CSSetUnorderedAccessViews", None,
        (c_uint32, c_uint32, POINTER(c_void_p), c_void_p),
        0, 1, one_uav, None)
cr.call("Dispatch", None, (c_uint32, c_uint32, c_uint32), 1, 1, 1)
cr.call("CSSetUnorderedAccessViews", None,
        (c_uint32, c_uint32, POINTER(c_void_p), c_void_p),
        0, 1, null_uav, None)
cr.call("CopyResource", None, (c_void_p, c_void_p), stage, out_buf)


class MAPPED(ctypes.Structure):
    _fields_ = [("pData", c_void_p), ("RowPitch", c_uint32),
                ("DepthPitch", c_uint32)]


m = MAPPED()
cr.call("Map", c_uint32, (c_void_p, c_uint32, c_uint32, c_uint32, c_void_p),
        stage, 0, 1, 0, byref(m))
if m.pData:
    v = ctypes.string_at(m.pData, 16)
    y, r, g, b = [int.from_bytes(v[i*4:i*4+4], "little") for i in range(4)]
    print(f"FMT={FMT} swz={SWz if (SWz := SWZ) else ''} → Y={y} R={r} G={g} B={b}"
          f"（上传的是 B=0,G=0,R=255,A=255）")
cr.call("Unmap", None, (c_void_p, c_uint32), stage, 0)
