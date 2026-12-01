# -*- coding: utf-8 -*-
"""量解码器输出的真实几何：竖线定位法。

喂一张黑底 + 竖白线(x=100) + 横白线(y=500) 的图，解码后直接在原始
缓冲上扫"候选行长 R"：若 R 正确，竖线必然落在每行的第 100 字节，
横线必然落在第 500 行的整行 —— 响应会非常尖锐。
"""
import sys
from ctypes import POINTER, byref, c_uint32, c_uint64, c_void_p

import numpy as np

sys.path.insert(0, ".")
import tools._mf_probe as P
from tools._mf_probe import (MFObj, make_sample, drain, attr_set_guid,
                             attr_set_uint32, set_size, set_ratio,
                             make_media_type, enum_mfts, hr,
                             GUID_FRAME_SIZE, GUID_FRAME_RATE, GUID_MAJOR,
                             GUID_SUBTYPE, GUID_VIDEO, GUID_NV12, GUID_H264,
                             GUID_INTERLACE, GUID_DEFAULT_STRIDE,
                             GUID_PIXEL_ASPECT, GUID_MPEG2_PROFILE,
                             GUID_AVG_BITRATE, GUID_TRANSFORM_ASYNC,
                             GUID_TRANSFORM_ASYNC_UNLOCK, IID_IMFTransform,
                             CAT_ENCODER, CAT_DECODER)

W, H, FPS = 1920, 1080, 60
LINE_X, LINE_Y = 100, 500


def pack(bgr, stride=1920):
    h, w = bgr.shape[:2]
    f = bgr.astype(np.float32)
    y = f @ np.array([0.114, 0.587, 0.299], np.float32)
    sub = (bgr[0::2, 0::2].astype(np.float32) + bgr[1::2, 0::2]
           + bgr[0::2, 1::2] + bgr[1::2, 1::2]) * 0.25
    cb = sub @ np.array([0.5, -0.331264, -0.168736], np.float32) + 128.0
    cr = sub @ np.array([-0.081312, -0.418688, 0.5], np.float32) + 128.0
    out = np.full((h // 2 * 3, stride), 128, np.uint8)
    out[:h, :w] = y
    uv = out[h:].reshape(h // 2, stride)
    uv[:, 0:w:2] = cb
    uv[:, 1:w:2] = cr
    return out.ravel()


def build_line_frame():
    """黑底 + 竖白线(x=100) + 横白线(y=500)，灰度中性的颜色。"""
    f = np.zeros((H, W, 3), np.uint8)
    f[:, LINE_X:LINE_X + 2] = (255, 255, 255)
    f[LINE_Y:LINE_Y + 2, :] = (255, 255, 255)
    return f


def make_decoder():
    decs = enum_mfts(CAT_DECODER, GUID_H264, GUID_NV12)
    if not decs:
        decs = enum_mfts(CAT_DECODER, GUID_H264, None)
    if not decs:
        decs = enum_mfts(CAT_DECODER, None, None, flags=0x3F)
    pick = next(d for d in decs if "H264" in d[0].upper())
    pv = c_void_p()
    pick[1].call(33, P.HRESULT, (POINTER(P.G), POINTER(c_void_p)),
                 byref(IID_IMFTransform), byref(pv))
    dec = MFObj(pv.value)
    ap = c_void_p()
    dec.call(8, P.HRESULT, (POINTER(c_void_p),), byref(ap))
    at = MFObj(ap.value)
    attr_set_uint32(at, GUID_TRANSFORM_ASYNC, 0)
    attr_set_uint32(at, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
    din = make_media_type()
    attr_set_guid(din, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(din, GUID_SUBTYPE, GUID_H264)
    set_size(din, GUID_FRAME_SIZE, W, H)
    set_ratio(din, GUID_FRAME_RATE, FPS, 1)
    dec.call(15, P.HRESULT, (c_uint32, c_void_p, c_uint32), 0, din.p, 0)
    di = P.OUT_STREAM_INFO()
    dec.call(7, P.HRESULT, (c_uint32, POINTER(P.OUT_STREAM_INFO)), 0, byref(di))
    dec.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    dec.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)
    return dec, bool(di.dwFlags & P.MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)


def decode_first(dec, dprov, nals, tries=200):
    dur = 10_000_000 // FPS
    for rep in range(tries):
        sn = make_sample(nals[rep % len(nals)], rep * dur, dur)
        for _ in range(8):
            rc = dec.call(24, P.HRESULT, (c_uint32, c_void_p, c_uint32),
                          0, sn.p, 0)
            if rc == 0:
                break
            if rc == 0xC00D36B5:
                drain(dec, dprov)
                continue
            break
        for _ in range(5):
            got = drain(dec, dprov)
            if got:
                return got[0]
            c2 = c_void_p()
            if dec.call(18, P.HRESULT, (c_uint32, POINTER(c_void_p)),
                        0, byref(c2)) != 0 or not c2.value:
                c2 = c_void_p()
                dec.call(14, P.HRESULT, (c_uint32, c_uint32, POINTER(c_void_p)),
                         0, 0, byref(c2))
            if c2.value:
                dec.call(16, P.HRESULT, (c_uint32, c_void_p, c_uint32),
                         0, c2.value, 0)
    return None


def main():
    print("=== 解码器输出几何：竖线定位 ===", flush=True)
    P.mf.MFStartup(P.MF_VERSION, 0)
    dur = 10_000_000 // FPS

    # 编码
    name, act = enum_mfts(CAT_ENCODER, GUID_NV12, GUID_H264)[0]
    pv = c_void_p()
    act.call(33, P.HRESULT, (POINTER(P.G), POINTER(c_void_p)),
             byref(IID_IMFTransform), byref(pv))
    enc = MFObj(pv.value)
    ap = c_void_p()
    enc.call(8, P.HRESULT, (POINTER(c_void_p),), byref(ap))
    at = MFObj(ap.value)
    attr_set_uint32(at, GUID_TRANSFORM_ASYNC, 0)
    attr_set_uint32(at, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
    tout = make_media_type()
    attr_set_guid(tout, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(tout, GUID_SUBTYPE, GUID_H264)
    set_size(tout, GUID_FRAME_SIZE, W, H)
    set_ratio(tout, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tout, GUID_AVG_BITRATE, 20_000_000)
    attr_set_uint32(tout, GUID_MPEG2_PROFILE, 100)
    enc.call(16, P.HRESULT, (c_uint32, c_void_p, c_uint32), 0, tout.p, 0)
    tin = make_media_type()
    attr_set_guid(tin, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(tin, GUID_SUBTYPE, GUID_NV12)
    set_size(tin, GUID_FRAME_SIZE, W, H)
    set_ratio(tin, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tin, GUID_INTERLACE, 2)
    attr_set_uint32(tin, GUID_DEFAULT_STRIDE, W)
    set_ratio(tin, GUID_PIXEL_ASPECT, 1, 1)
    rc = enc.call(15, P.HRESULT, (c_uint32, c_void_p, c_uint32), 0, tin.p, 0)
    print(f"SetInputType -> {hr(rc)}", flush=True)
    info = P.OUT_STREAM_INFO()
    enc.call(7, P.HRESULT, (c_uint32, POINTER(P.OUT_STREAM_INFO)), 0, byref(info))
    prov = bool(info.dwFlags & P.MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)
    enc.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    enc.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)

    frame = build_line_frame()
    nals = []
    for k in range(6):
        sd = make_sample(pack(frame).tobytes(), k * dur, dur)
        for _ in range(10):
            rc = enc.call(24, P.HRESULT, (c_uint32, c_void_p, c_uint32),
                          0, sd.p, 0)
            if rc == 0:
                break
            if rc == 0xC00D36B5:
                nals.extend(drain(enc, prov))
                continue
            break
        nals.extend(drain(enc, prov))
    print(f"编码产出 {len(nals)} 帧 {[len(n) for n in nals]}", flush=True)
    if not nals:
        return 1

    dec, dprov = make_decoder()
    fb = decode_first(dec, dprov, nals)
    if fb is None:
        print("❌ 解码没出帧", flush=True)
        return 1
    b = np.frombuffer(fb, np.uint8)
    np.save("tools/_geom_raw.npy", b)
    print(f"解码缓冲 {len(b)} 字节（已存 _geom_raw.npy）", flush=True)

    # 扫候选行长：竖线响应 = 各行第 LINE_X 字节的均值
    scores = []
    for R in range(1800, 2100):
        need = R * (H + 4)
        if need > len(b):
            break
        col = np.array([b[i * R + LINE_X] for i in range(0, H, 4)])
        row = b[LINE_Y * R:LINE_Y * R + W]
        scores.append((float(col.mean()) + float(row.mean()), R))
    scores.sort(reverse=True)
    print("竖线响应最强的候选行长（前 6）：", scores[:6], flush=True)
    R = scores[0][1]
    print(f"\n=== 解码器输出行长 = {R}（我们以为 {W}），"
          f"平面高 = {len(b) / (1.5 * R):.1f}（我们以为 {H}）", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())