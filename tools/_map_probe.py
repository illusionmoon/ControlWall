"""Map 锚点探针 v2（修正指针提取：cast(x, c_void_p).value 才是接口指针）。"""
import sys
import ctypes
import time

sys.path.insert(0, ".")
import dxcam
from ctypes import c_void_p, POINTER, c_uint32, byref
from dxcam._libs.d3d11 import ID3D11Device, ID3D11DeviceContext

IDX = int(sys.argv[1])


class MAPPED(ctypes.Structure):
    _fields_ = [("pData", c_void_p), ("RowPitch", c_uint32),
                ("DepthPitch", c_uint32)]


class BUF_DESC(ctypes.Structure):
    _fields_ = [("ByteWidth", c_uint32), ("Usage", c_uint32),
                ("BindFlags", c_uint32), ("CPUAccessFlags", c_uint32),
                ("MiscFlags", c_uint32), ("StructureByteStride", c_uint32)]


cam = dxcam.create(output_color="BGR")
time.sleep(0.8)
dev = cam._device
devp = ctypes.cast(dev.device, c_void_p).value
ctxp = ctypes.cast(dev.im_context, c_void_p).value
dnames = [m[1] for m in ID3D11Device._methods_]

bd = BUF_DESC(4096, 3, 0, 0x20000, 0, 4)
buf = c_void_p()
dvt = ctypes.cast(devp, POINTER(c_void_p))[0]
fn = ctypes.CFUNCTYPE(c_uint32, c_void_p, c_void_p, c_void_p, c_void_p)(
    ctypes.cast(dvt, POINTER(c_void_p))[3 + dnames.index("CreateBuffer")])
rc = fn(devp, byref(bd), None, byref(buf))
if rc != 0 or not buf.value:
    print(f"IDX={IDX} CreateBuffer 失败 0x{rc & 0xFFFFFFFF:08X}")
    sys.exit(2)

cvt = ctypes.cast(ctxp, POINTER(c_void_p))[0]
fn2 = ctypes.CFUNCTYPE(c_uint32, c_void_p, c_void_p, c_uint32, c_uint32,
                       c_uint32, c_void_p)(
    ctypes.cast(cvt, POINTER(c_void_p))[IDX])
m = MAPPED()
rc = fn2(ctxp, buf, 0, 1, 0, byref(m))
print(f"IDX={IDX} -> 0x{rc & 0xFFFFFFFF:08X} pData={'有' if m.pData else '无'}")
if rc == 0 and m.pData:
    for u in (IDX - 1, IDX + 1):
        try:
            fn3 = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_uint32)(
                ctypes.cast(cvt, POINTER(c_void_p))[u])
            fn3(ctxp, buf, 0)
            print(f"  Unmap@{u} OK")
            break
        except Exception as e:
            print(f"  Unmap@{u} 失败 {e}")
