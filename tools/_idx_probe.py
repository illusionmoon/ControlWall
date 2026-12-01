"""探测 UpdateSubresource 的真实 vtable 索引（一个子进程只测一个索引）。"""
import sys
import ctypes
import time

sys.path.insert(0, ".")
import numpy as np
import dxcam
from ctypes import c_void_p, POINTER, c_uint32, byref
from dxcam._libs.d3d11 import (D3D11_TEXTURE2D_DESC, ID3D11Device,
                               ID3D11DeviceContext)

IDX = int(sys.argv[1])
cam = dxcam.create(output_color="BGR")
time.sleep(0.8)
dev = cam._device
devp = ctypes.cast(dev.device, c_void_p).value
ctxp = ctypes.cast(dev.im_context, c_void_p).value
dnames = [m[1] for m in ID3D11Device._methods_]

W, H = 64, 48
desc = D3D11_TEXTURE2D_DESC()
desc.Width, desc.Height, desc.MipLevels, desc.ArraySize = W, H, 1, 1
desc.Format = 87
desc.SampleDesc.Count = 1
desc.Usage = 0
desc.BindFlags = 8
tex = c_void_p()
dvt = ctypes.cast(devp, POINTER(c_void_p))[0]
fn = ctypes.CFUNCTYPE(c_uint32, c_void_p, c_void_p, c_void_p, c_void_p)(
    ctypes.cast(dvt, POINTER(c_void_p))[3 + dnames.index("CreateTexture2D")])
rc = fn(devp, byref(desc), None, byref(tex))
if rc != 0 or not tex.value:
    print(f"IDX={IDX} CreateTexture2D 失败 {rc & 0xFFFFFFFF:08X}")
    sys.exit(2)

bgra = np.zeros((H, W, 4), np.uint8)
bgra[..., 0] = 100
buf = (ctypes.c_ubyte * (W * H * 4)).from_buffer_copy(bgra.tobytes())
cvt = ctypes.cast(ctxp, POINTER(c_void_p))[0]
fn2 = ctypes.CFUNCTYPE(c_uint32, c_void_p, c_void_p, c_uint32, c_void_p,
                       c_void_p, c_uint32, c_uint32)(
    ctypes.cast(cvt, POINTER(c_void_p))[IDX])
rc = fn2(ctxp, tex, 0, None, buf, W * 4, W * 4 * H)
print(f"IDX={IDX} -> 0x{rc & 0xFFFFFFFF:08X}")
