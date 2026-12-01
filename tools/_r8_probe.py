"""判定 R8_UNORM 的 DXGI 枚举值：建纹理→上传→回读。"""
import sys
import ctypes
import time

sys.path.insert(0, ".")
import numpy as np
import dxcam
from ctypes import c_void_p, POINTER, c_uint32, byref, cast
from dxcam._libs.d3d11 import (D3D11_TEXTURE2D_DESC, ID3D11Device,
                               ID3D11DeviceContext, ID3D11DeviceChild)
from agent.mfenc import _Raw, _ctx_base

FMT = int(sys.argv[1])
cam = dxcam.create(output_color="BGR")
time.sleep(0.8)
dev = cam._device
dr = _Raw(dev.device, ID3D11Device, 3)
cr = _Raw(dev.im_context, ID3D11DeviceContext, _ctx_base())

W, H = 64, 4          # 宽 64（每像素 3 字节 = 192 字节宽？这里宽=W*3）
TW = W * 3

def make(fmt, usage, bind, cpu=0):
    d = D3D11_TEXTURE2D_DESC()
    d.Width, d.Height, d.MipLevels, d.ArraySize = TW, H, 1, 1
    d.Format = fmt
    d.SampleDesc.Count = 1
    d.Usage = usage
    d.BindFlags = bind
    d.CPUAccessFlags = cpu
    t = c_void_p()
    rc = dr.call("CreateTexture2D", c_uint32, (c_void_p, c_void_p, c_void_p),
                 byref(d), None, byref(t))
    return rc, t

rc, tex = make(FMT, 0, 8)
if rc != 0:
    print(f"FMT={FMT} DEFAULT+SRV 纹理创建失败 0x{rc & 0xFFFFFFFF:08X}")
    sys.exit(1)
rc2, stage = make(FMT, 3, 0, 0x20000)
if rc2 != 0:
    print(f"FMT={FMT} STAGING 纹理创建失败 0x{rc2 & 0xFFFFFFFF:08X}")
    sys.exit(1)

data = (np.arange(TW * H) % 256).astype(np.uint8)
cr.call("UpdateSubresource", c_uint32,
        (c_void_p, c_uint32, c_void_p, c_void_p, c_uint32, c_uint32),
        tex, 0, None, data.ctypes.data, TW, TW * H)
cr.call("CopyResource", None, (c_void_p, c_void_p), stage, tex)


class MAPPED(ctypes.Structure):
    _fields_ = [("pData", c_void_p), ("RowPitch", c_uint32),
                ("DepthPitch", c_uint32)]


m = MAPPED()
rc = cr.call("Map", c_uint32, (c_void_p, c_uint32, c_uint32, c_uint32, c_void_p),
             stage, 0, 1, 0, byref(m))
if rc == 0 and m.pData:
    got = np.ctypeslib.as_array(ctypes.cast(m.pData, POINTER(c_uint8 := ctypes.c_ubyte)),
                                shape=(H, m.RowPitch))[:, :TW].copy()
    print(f"FMT={FMT} RowPitch={m.RowPitch} 正确={np.array_equal(got, data.reshape(H, TW))}")
    cr.call("Unmap", None, (c_void_p, c_uint32), stage, 0)
else:
    print(f"FMT={FMT} Map 失败 0x{rc & 0xFFFFFFFF:08X}")
