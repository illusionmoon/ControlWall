# -*- coding: utf-8 -*-
"""对比三种屏幕采集方式的耗时：PIL ImageGrab / 复用 DC 的 BitBlt / mss / dxcam。"""
import ctypes
import time
from ctypes import wintypes

import statistics as st

try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

gdi32 = ctypes.WinDLL("gdi32")
user32 = ctypes.WinDLL("user32")

SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
W = user32.GetSystemMetrics(0)
H = user32.GetSystemMetrics(1)
print(f"屏幕 {W}x{H}\n")


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER),
                ("bmiColors", wintypes.DWORD * 3)]


class FastGDI:
    """复用 DC 的 BitBlt 抓屏（省掉 ImageGrab 每次建 DC/选对象的开销）。"""

    def __init__(self, x=0, y=0, w=W, h=H):
        self.x, self.y, self.w, self.h = x, y, w, h
        self.hdc_screen = user32.GetDC(0)
        self.hdc_mem = gdi32.CreateCompatibleDC(self.hdc_screen)
        self.hbm = gdi32.CreateCompatibleBitmap(self.hdc_screen, w, h)
        self.old = gdi32.SelectObject(self.hdc_mem, self.hbm)
        self.bmi = BITMAPINFO()
        self.bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        self.bmi.bmiHeader.biWidth = w
        self.bmi.bmiHeader.biHeight = -h      # top-down
        self.bmi.bmiHeader.biPlanes = 1
        self.bmi.bmiHeader.biBitCount = 32
        self.bmi.bmiHeader.biCompression = 0
        self.buf = ctypes.create_string_buffer(w * h * 4)

    def grab(self):
        gdi32.BitBlt(self.hdc_mem, 0, 0, self.w, self.h,
                     self.hdc_screen, self.x, self.y, SRCCOPY)
        gdi32.GetDIBits(self.hdc_mem, self.hbm, 0, self.h, self.buf,
                        ctypes.byref(self.bmi), DIB_RGB_COLORS)
        return self.buf.raw

    def __del__(self):
        try:
            gdi32.SelectObject(self.hdc_mem, self.old)
            gdi32.DeleteObject(self.hbm)
            gdi32.DeleteDC(self.hdc_mem)
            user32.ReleaseDC(0, self.hdc_screen)
        except Exception:
            pass


def bench(name, fn, n=30):
    try:
        fn()          # 预热
    except Exception as e:
        print(f"{name:<28} 不可用：{e}")
        return
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    s = sorted(ts)
    print(f"{name:<28} avg {st.mean(ts):6.2f}  p50 {s[len(s)//2]:6.2f}  "
          f"min {min(ts):6.2f}  max {max(ts):6.2f} ms")


from PIL import ImageGrab, Image  # noqa: E402

bench("PIL ImageGrab(all_screens)", lambda: ImageGrab.grab(all_screens=True))

fg = FastGDI()
bench("BitBlt 复用DC -> raw bytes", lambda: fg.grab())


def blt_to_image():
    raw = fg.grab()
    return Image.frombuffer("RGB", (W, H), raw, "raw", "BGRX", 0, 1)


bench("BitBlt + frombuffer", blt_to_image)

try:
    import mss
    sct = mss.mss()
    mon = sct.monitors[0]
    bench("mss.grab", lambda: sct.grab(mon))
except Exception as e:
    print("mss 不可用：", e)

try:
    import dxcam
    cam = dxcam.create(output_color="BGR", processor_backend="numpy")
    if cam:
        bench("dxcam (DXGI) grab", lambda: cam.grab(), n=30)
except Exception as e:
    print("dxcam 不可用：", e)


# ---- StretchBlt 直接缩放抓取（少拷 64% 像素） ----
class FastGDIScaled:
    def __init__(self, dw, dh):
        self.dw, self.dh = dw, dh
        self.hdc_screen = user32.GetDC(0)
        self.hdc_mem = gdi32.CreateCompatibleDC(self.hdc_screen)
        self.hbm = gdi32.CreateCompatibleBitmap(self.hdc_screen, dw, dh)
        self.old = gdi32.SelectObject(self.hdc_mem, self.hbm)
        self.bmi = BITMAPINFO()
        self.bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        self.bmi.bmiHeader.biWidth = dw
        self.bmi.bmiHeader.biHeight = -dh
        self.bmi.bmiHeader.biPlanes = 1
        self.bmi.bmiHeader.biBitCount = 24
        self.bmi.bmiHeader.biCompression = 0
        self.buf = ctypes.create_string_buffer(dw * dh * 3)

    def grab(self):
        gdi32.SetStretchBltMode(self.hdc_mem, 3)     # COLORONCOLOR 最快
        gdi32.StretchBlt(self.hdc_mem, 0, 0, self.dw, self.dh,
                         self.hdc_screen, 0, 0, W, H, SRCCOPY)
        gdi32.GetDIBits(self.hdc_mem, self.hbm, 0, self.dh, self.buf,
                        ctypes.byref(self.bmi), DIB_RGB_COLORS)
        return self.buf.raw


fgs = FastGDIScaled(int(W * 0.6), int(H * 0.6))
bench(f"StretchBlt 0.6x -> raw", lambda: fgs.grab())


def scaled_to_image():
    raw = fgs.grab()
    return Image.frombuffer("RGB", (fgs.dw, fgs.dh), raw, "raw", "BGR", 0, 1)


bench("StretchBlt 0.6x + frombuf", scaled_to_image)
