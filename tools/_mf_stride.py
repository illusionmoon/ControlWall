# -*- coding: utf-8 -*-
"""NVENC 输入跨距扫描：给编码器不同 stride 的缓冲 + 声明同样 stride，
逐个测解码后 PSNR，找到真正能让画面不变形的那一个。

背景：诊断帧（Y=行号）实测出解码出来的纵向梯度被压缩 0.9927 倍
（= 1906/1920），说明编码器读取输入用的有效跨距不是我们声明的 1920。
这个脚本直接把候选 stride 全试一遍，用 PSNR 说话，不猜。
"""
import sys
from ctypes import POINTER, byref, c_uint32, c_uint64, c_void_p

import numpy as np

sys.path.insert(0, ".")
import tools._mf_probe as P
from tools._mf_probe import (MFObj, make_sample, drain, attr_set_guid,
                             attr_set_uint32, attr_get_guid, set_size,
                             set_ratio, make_media_type, enum_mfts, hr,
                             guid_str, attr_get_uint32, attr_get_uint64,
                             GUID_FRAME_SIZE, GUID_FRAME_RATE, GUID_MAJOR,
                             GUID_SUBTYPE, GUID_VIDEO, GUID_NV12, GUID_H264,
                             GUID_INTERLACE, GUID_DEFAULT_STRIDE,
                             GUID_PIXEL_ASPECT, GUID_MPEG2_PROFILE,
                             GUID_AVG_BITRATE, GUID_TRANSFORM_ASYNC,
                             GUID_TRANSFORM_ASYNC_UNLOCK, IID_IMFTransform,
                             CAT_ENCODER, CAT_DECODER)

def set_size_swapped(mt, key, w, h):
    """**另一种**帧尺寸打包：cx 放高位（怀疑 MF_MT_FRAME_SIZE 约定与我想的反）。

    证据：正常打包时 FFmpeg 解出的帧是 1080 宽 × 1920 高（与源图 1920×1080
    正好转置），说明编码器把宽高读反了。
    """
    mt.call(22, P.HRESULT, (POINTER(P.G), c_uint64), byref(key),
            (w << 32) | h)


W, H, FPS = (int(sys.argv[2]) if len(sys.argv) > 2 else 1920,
            int(sys.argv[3]) if len(sys.argv) > 3 else 1080, 60)
BITRATE = 20_000_000


def bgr_to_nv12_pad(bgr, stride):
    """标准 BT.601 全量程 BGR→NV12，按 stride 逐行垫（行尾填充 128）。"""
    h, w = bgr.shape[:2]
    f = bgr.astype(np.float32)
    y = f @ np.array([0.114, 0.587, 0.299], np.float32)
    sub = (bgr[0::2, 0::2].astype(np.float32) + bgr[1::2, 0::2]
           + bgr[0::2, 1::2] + bgra_pad(bgr)[1::2, 1::2]) * 0.25
    cb = sub @ np.array([0.5, -0.331264, -0.168736], np.float32) + 128.0
    cr = sub @ np.array([-0.081312, -0.418688, 0.5], np.float32) + 128.0
    out = np.full((h // 2 * 3, stride), 128, np.uint8)
    out[:h, :w] = y
    uv = out[h:].reshape(h // 2, stride)
    # NV12 = Y 平面 + **逐像素交替**的 U/V（不是左右分半！）
    uv[:, 0:w:2] = cb
    uv[:, 1:w:2] = cr
    return out.tobytes()


def bgra_pad(bgr):
    return bgr


def nv12_to_rgb(buf, w, h, stride):
    """解码器输出的 NV12 → RGB。

    ⛔⛔ **平面高度是 16 对齐的**（1080 → 1088），不是 h！
    实测缓冲 3133440 = 1088×1920×1.5 整除（1080 行只能整除出 1934.2，
    而 1088 行 × 1920 严丝合缝）。按 h=1080 紧凑读会整幅纵向错位
    （1080/1088 = 0.9927 —— 正是之前 PSNR 10dB + 斜切变形的真凶）。
    """
    plane_h = ((h + 15) // 16) * 16          # 解码器按 16 对齐输出
    y = np.frombuffer(buf[:plane_h * stride], np.uint8)
    y = y.reshape(plane_h, stride)[:h, :w]
    uv = np.frombuffer(buf[plane_h * stride:], np.uint8)
    uv = uv.reshape(plane_h // 2, stride)[:h // 2, :w]
    u = uv[:, 0::2].astype(np.float32) - 128
    v = uv[:, 1::2].astype(np.float32) - 128
    u = np.repeat(np.repeat(u, 2, 0), 2, 1)
    v = np.repeat(np.repeat(v, 2, 0), 2, 1)
    yf = y.astype(np.float32)
    r = np.clip(yf + 1.402 * v, 0, 255)
    g = np.clip(yf - 0.344136 * u - 0.714136 * v, 0, 255)
    b = np.clip(yf + 1.772 * u, 0, 255)
    return np.stack([r, g, b], -1).astype(np.uint8)


def build_test_frames():
    """**静态**平滑测试图，6 帧完全相同（渐变 + 大色块 + 1px 细线）。

    ⛔⛔ 两个血泪教训：
    ① 必须静态：解码器预热 ~25 帧才出第一帧，取到的输出帧对应的是
       "预热期间某一帧输入"。输入帧各不相同却拿它跟 frames[0] 比，
       PSNR 必然崩（本轮被这个假象骗了很久）。
    ② 必须平滑可压缩：8px 黑白梳状图对 H.264 是灾难（20Mbps 也编不动，
       PSNR 只有 4dB）—— 用它测"链路对不对"会被压缩噪声淹没。
    细线（1px 横/竖）保留：它们专门用来暴露任何错位。
    """
    frames = []
    base = np.empty((H, W, 3), np.uint8)
    base[..., 0] = (np.arange(W) * 255 // W).astype(np.uint8)
    base[..., 1] = (np.arange(H) * 255 // H)[:, None].astype(np.uint8)
    base[..., 2] = 128
    base[100:400, 100:900] = (250, 60, 30)
    base[500:900, 1000:1800] = (30, 250, 60)
    base[210:212, :] = 0                  # 横细线：纵向错位立刻暴露
    base[:, 900:904] = 255                # 竖细线：水平错位立刻暴露
    for _ in range(6):
        frames.append(base.copy())        # 静态：6 帧完全相同
    return frames


def try_stride(stride, frames, dec=None):
    """用给定 stride 编码 6 帧并解码回来，算 PSNR。"""
    mf = P.mf
    # ---- 编码器 ----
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
    set_size_swapped(tout, GUID_FRAME_SIZE, W, H)
    set_ratio(tout, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tout, GUID_AVG_BITRATE, BITRATE)
    attr_set_uint32(tout, GUID_MPEG2_PROFILE, 100)
    if enc.call(16, P.HRESULT, (c_uint32, c_void_p, c_uint32), 0,
                tout.p, 0) != 0:
        return None, "SetOutputType 失败"

    tin = make_media_type()
    attr_set_guid(tin, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(tin, GUID_SUBTYPE, GUID_NV12)
    set_size_swapped(tin, GUID_FRAME_SIZE, W, H)
    set_ratio(tin, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tin, GUID_INTERLACE, 2)
    attr_set_uint32(tin, GUID_DEFAULT_STRIDE, stride)
    set_ratio(tin, GUID_PIXEL_ASPECT, 1, 1)
    if enc.call(15, P.HRESULT, (c_uint32, c_void_p, c_uint32), 0,
                tin.p, 0) != 0:
        return None, f"SetInputType(stride={stride}) 失败"

    info = P.OUT_STREAM_INFO()
    enc.call(7, P.HRESULT, (c_uint32, POINTER(P.OUT_STREAM_INFO)), 0, byref(info))
    provides = bool(info.dwFlags & P.MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)
    enc.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    enc.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)

    dur = 10_000_000 // FPS
    nals = []
    # ⛔⛔ 必须传**真 BGR**：bgr_to_nv12_pad 按 BGR 顺序算 YUV，
    #    而 build_test_frames 造的是 RGB（生产里 dxcam 出 BGR，所以线上
    #    没问题；判据里喂错通道序 → 解出来 R/B 互换，PSNR 只有 9dB）。
    for k, _fr in enumerate(frames * 4):
        bgr = _fr[:, :, ::-1]                   # RGB → BGR
        sd = make_sample(bgr_to_nv12_pad(bgr, stride), k * dur, dur)
        for _ in range(10):
            rc = enc.call(24, P.HRESULT, (c_uint32, c_void_p, c_uint32),
                          0, sd.p, 0)
            if rc == 0:
                break
            if rc == 0xC00D36B5:
                nals.extend(drain(enc, provides))
                continue
            break
        nals.extend(drain(enc, provides))
    if not nals:
        return None, "没编出帧"
    # 交叉验证用：把编码结果落盘，交给 cv2(FFmpeg) 解 —— 若它解出来是对的，
    # 说明编码器没问题，问题在我的 MF 解码用法（而不是码流本身）。
    if "dump" in sys.argv:
        with open("tools/_enc_dump.h264", "wb") as _f:
            _f.write(b"".join(nals))
        print("    已写 tools/_enc_dump.h264（%d 帧）" % len(nals), flush=True)

    # ---- 解码（每次全新实例，避免状态污染）----
    decs = enum_mfts(CAT_DECODER, GUID_H264, GUID_NV12)
    if not decs:
        decs = enum_mfts(CAT_DECODER, GUID_H264, None)
    if not decs:
        decs = enum_mfts(CAT_DECODER, None, None, flags=0x3F)
    pick = next(d for d in decs if "H264" in d[0].upper())
    dpv = c_void_p()
    pick[1].call(33, P.HRESULT, (POINTER(P.G), POINTER(c_void_p)),
                 byref(IID_IMFTransform), byref(dpv))
    dec = MFObj(dpv.value)
    dap = c_void_p()
    dec.call(8, P.HRESULT, (POINTER(c_void_p),), byref(dap))
    dat = MFObj(dap.value)
    attr_set_uint32(dat, GUID_TRANSFORM_ASYNC, 0)
    attr_set_uint32(dat, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
    din = make_media_type()
    attr_set_guid(din, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(din, GUID_SUBTYPE, GUID_H264)
    set_size(din, GUID_FRAME_SIZE, W, H)
    set_ratio(din, GUID_FRAME_RATE, FPS, 1)
    dec.call(15, P.HRESULT, (c_uint32, c_void_p, c_uint32), 0, din.p, 0)

    di = P.OUT_STREAM_INFO()
    dec.call(7, P.HRESULT, (c_uint32, POINTER(P.OUT_STREAM_INFO)), 0, byref(di))
    dprov = bool(di.dwFlags & P.MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)

    # ⛔ 不要在喂帧前设输出类型（此时只有输入类型，必然 TYPE_NOT_SET）；
    #    正解见下面喂帧循环里的 STREAM_CHANGE 处理。
    dec.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    dec.call(23, P.HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)
    rgb_out = []

    # 自适应喂到出帧（解码器 DXVA 预热需 ~25 帧）
    for rep in range(200):
        nal = nals[rep % len(nals)]
        sn = make_sample(nal, rep * dur, dur)
        for _ in range(8):
            rc = dec.call(24, P.HRESULT, (c_uint32, c_void_p, c_uint32),
                          0, sn.p, 0)
            if rc == 0:
                break
            if rc == 0xC00D36B5:
                drain(dec, dprov)
                continue
            break
        frames_out = []
        for _ in range(5):
            frames_out = drain(dec, dprov)
            if frames_out:
                break
            c2 = c_void_p()
            if dec.call(18, P.HRESULT, (c_uint32, POINTER(c_void_p)),
                        0, byref(c2)) != 0 or not c2.value:
                c2 = c_void_p()
                dec.call(14, P.HRESULT, (c_uint32, c_uint32,
                                         POINTER(c_void_p)), 0, 0, byref(c2))
            if c2.value:
                dec.call(16, P.HRESULT, (c_uint32, c_void_p, c_uint32),
                         0, c2.value, 0)
        if frames_out:
            fb = frames_out[0]
            np.save(f"tools/_dec_raw_s{stride}.npy", np.frombuffer(fb, np.uint8))
            np.save("tools/_enc_src.npy", frames[0][:, :, ::-1])
            # ⛔ 解码器输出几何**与输入 stride 无关**：固定 stride=W、
            #    平面高 16 对齐（1080→1088）。别拿被测的输入 stride 去读它。
            rgb_out.append(nv12_to_rgb(fb, W, H, W))
            if len(rgb_out) >= len(frames):
                break
    if not rgb_out:
        return None, "解码 0 帧"
    ps = []
    for i, img in enumerate(rgb_out[:len(frames)]):
        # ⛔ 参考图**不要翻通道**：pack 把输入当 BGR 算 YUV，unpack 再按同一
        #    顺序还原，输出与输入是同序的。翻一次等于拿 R/B 对调的图做基准
        #    （本轮第三次栽在这上面，PSNR 白白只有 9dB）。
        mse = float(((img.astype(np.float32)
                      - frames[i].astype(np.float32)) ** 2).mean())
        if mse > 0:
            ps.append(10 * np.log10(255.0 ** 2 / mse))
    return (float(np.mean(ps)) if ps else None), f"解出 {len(rgb_out)} 帧"


def main():
    # ⛔ 一个进程只测一个 stride：同一进程里连续创建几十个 MFT/激活对象会
    #    把 COM 状态搞坏（实测第二轮起就 NULL pointer access / 解码 0 帧），
    #    必须靠"一进程一 stride"隔离。
    stride = int(sys.argv[1]) if len(sys.argv) > 1 else 1920
    print(f"=== stride={stride} {W}x{H} ===", flush=True)
    P.mf.MFStartup(P.MF_VERSION, 0)
    frames = build_test_frames()
    try:
        ps, note = try_stride(stride, frames)
    except Exception as e:
        ps, note = None, f"异常 {type(e).__name__}: {e}"
    print(f"RESULT stride={stride} psnr="
          f"{'FAIL' if ps is None else f'{ps:.2f}'} note={note}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())