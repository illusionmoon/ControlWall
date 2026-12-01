"""着色器读数判定格式纹素大小：texel(0,0) 与 texel(1,0) 应分别等于第 0、1 字节。"""
import sys
import ctypes
import time

sys.path.insert(0, ".")
import numpy as np
import dxcam
from ctypes import c_void_p, POINTER, c_uint32, byref, cast
from dxcam._libs.d3d11 import (D3D11_TEXTURE2D_DESC, ID3D11Device,
                               ID3D11DeviceContext, ID3D11DeviceChild)
from agent.mfenc import (_Raw, _ctx_base, _compile_hlsl, _SRV_DESC, _UAV_DESC,
                         _BUF_DESC)

FMT = int(sys.argv[1])
cam = dxcam.create(output_color="BGR")
time.sleep(0.8)
dev = cam._device
dr = _Raw(dev.device, ID3D11Device, 3)
cr = _Raw(dev.im_context, ID3D11DeviceContext, _ctx_base())

TW, H = 16, 2
d = D3D11_TEXTURE2D_DESC()
d.Width, d.Height, d.MipLevels, d.ArraySize = TW, H, 1, 1
d.Format = FMT
d.SampleDesc.Count = 1
d.Usage = 0
d.BindFlags = 8
tex = c_void_p()
rc = dr.call("CreateTexture2D", c_uint32, (c_void_p, c_void_p, c_void_p),
             byref(d), None, byref(tex))
if rc != 0:
    print(f"FMT={FMT} 创建失败"); sys.exit(1)
sd = _SRV_DESC(FMT, 4, (0, 1, 0, 0))
srv = c_void_p()
rc = dr.call("CreateShaderResourceView", c_uint32, (c_void_p, c_void_p, c_void_p),
             tex, byref(sd), byref(srv))
if rc != 0:
    print(f"FMT={FMT} SRV 失败 0x{rc & 0xFFFFFFFF:08X}"); sys.exit(1)

data = np.array([10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 130, 140, 150, 160,
                 11, 21, 31, 41, 51, 61, 71, 81, 91, 101, 111, 121, 131, 141, 151, 161], np.uint8)
cr.call("UpdateSubresource", c_uint32,
        (c_void_p, c_uint32, c_void_p, c_void_p, c_uint32, c_uint32),
        tex, 0, None, data.ctypes.data, TW, TW * H)

bd = _BUF_DESC(64, 0, 128, 0, 0x40, 4)
out_buf = c_void_p()
dr.call("CreateBuffer", c_uint32, (c_void_p, c_void_p, c_void_p),
        byref(bd), None, byref(out_buf))
ud = _UAV_DESC(0, 1, (0, 16, 0, 0))
uav = c_void_p()
dr.call("CreateUnorderedAccessView", c_uint32, (c_void_p, c_void_p, c_void_p),
        out_buf, byref(ud), byref(uav))
sb = _BUF_DESC(64, 3, 0, 0x20000, 0, 4)
stage = c_void_p()
dr.call("CreateBuffer", c_uint32, (c_void_p, c_void_p, c_void_p),
        byref(sb), None, byref(stage))

SRC = """
RWStructuredBuffer<uint> gOut : register(u0);
Texture2D<float> gSrc : register(t0);
[numthreads(4, 1, 1)]
void CSMain(uint3 tid : SV_DispatchThreadID)
{
    gOut[tid.x] = uint(gSrc[uint2(tid.x, 0)] * 255.0 + 0.5);
}
"""
code, err = _compile_hlsl(SRC)
if not code:
    print("编译失败:", err); sys.exit(1)
cs = c_void_p()
dr.call("CreateComputeShader", c_uint32, (c_void_p, ctypes.c_size_t, c_void_p, c_void_p),
        code, len(code), None, byref(cs))
one_srv = (c_void_p * 1)(srv)
one_uav = (c_void_p * 1)(uav)
null_uav = (c_void_p * 1)()
cr.call("CSSetShader", None, (c_void_p, c_void_p, c_uint32), cs, None, 0)
cr.call("CSSetShaderResources", None, (c_uint32, c_uint32, POINTER(c_void_p)), 0, 1, one_srv)
cr.call("CSSetUnorderedAccessViews", None, (c_uint32, c_uint32, POINTER(c_void_p), c_void_p),
        0, 1, one_uav, None)
cr.call("Dispatch", None, (c_uint32, c_uint32, c_uint32), 4, 1, 1)
cr.call("CSSetUnorderedAccessViews", None, (c_uint32, c_uint32, POINTER(c_void_p), c_void_p),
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
    got = [int.from_bytes(v[i*4:i*4+4], "little") for i in range(4)]
    print(f"FMT={FMT} 着色器读 texel[0..3] = {got}")
    print(f"  R8_UNORM 期望 [10,20,30,40]；R16 类期望 [10,30,50,70]")
cr.call("Unmap", None, (c_void_p, c_uint32), stage, 0)
