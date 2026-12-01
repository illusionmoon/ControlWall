# -*- coding: utf-8 -*-
"""锁定 NVENC 输入跨距：喂 Y=行号 的诊断帧，从解码结果反推编码器真实跨距。

原理：我喂的缓冲是紧凑 NV12，Y 平面第 p 字节 = (p // W) & 0xFF（行号）。
编码器按它自己的跨距 S 读行：编码后第 i 行第 0 列 = 缓冲字节 (i*S) 处的值
= ((i*S) // W) & 0xFF。解码出 Y[i][0]=v 后，对多个 i 解方程即可得 S。
"""
import sys
from ctypes import POINTER, byref, c_uint32, c_uint64, c_void_p

import numpy as np

sys.path.insert(0, ".")
import tools._mf_probe as P
from ctypes import byref, c_void_p, POINTER
from tools._mf_probe import (attr_get_guid, attr_get_uint64,
                             attr_get_uint32, guid_str,
                             MFObj, make_sample, drain, attr_set_guid,
                             attr_set_uint32, set_size, set_ratio,
                             make_media_type, enum_mfts, hr,
                             GUID_FRAME_SIZE, GUID_FRAME_RATE,
                             GUID_MAJOR, GUID_SUBTYPE, GUID_VIDEO, GUID_NV12,
                             GUID_H264, GUID_INTERLACE,
                             GUID_DEFAULT_STRIDE, GUID_PIXEL_ASPECT,
                             GUID_MPEG2_PROFILE, GUID_AVG_BITRATE,
                             GUID_TRANSFORM_ASYNC,
                             GUID_TRANSFORM_ASYNC_UNLOCK, IID_IMFTransform,
                             CAT_ENCODER, CAT_DECODER, MF_VERSION)

W, H, FPS = 1920, 1080, 60


def main():
    print("=== NVENC 输入跨距锁定 ===", flush=True)
    mf = P.mf
    mf.MFStartup(MF_VERSION, 0)

    # ---- 编码器 ----
    name, act = enum_mfts(CAT_ENCODER, GUID_NV12, GUID_H264)[0]
    pv = c_void_p()
    act.call(33, HRESULT := P.HRESULT, (POINTER(G := P.G), POINTER(c_void_p)),
             byref(IID_IMFTransform), byref(pv))
    enc = MFObj(pv.value)
    attrs_p = c_void_p()
    enc.call(8, HRESULT, (POINTER(c_void_p),), byref(attrs_p))
    attrs = MFObj(attrs_p.value)
    attr_set_uint32(attrs, GUID_TRANSFORM_ASYNC, 0)
    attr_set_uint32(attrs, GUID_TRANSFORM_ASYNC_UNLOCK, 1)

    tout = make_media_type()
    attr_set_guid(tout, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(tout, GUID_SUBTYPE, GUID_H264)
    set_size(tout, GUID_FRAME_SIZE, W, H)
    set_ratio(tout, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tout, GUID_AVG_BITRATE, 20_000_000)
    attr_set_uint32(tout, GUID_MPEG2_PROFILE, 100)
    rc = enc.call(16, HRESULT, (c_uint32, c_void_p, c_uint32), 0, tout.p, 0)
    print(f"SetOutputType -> {hr(rc)}", flush=True)

    tin = make_media_type()
    attr_set_guid(tin, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(tin, GUID_SUBTYPE, GUID_NV12)
    set_size(tin, GUID_FRAME_SIZE, W, H)
    set_ratio(tin, GUID_FRAME_RATE, FPS, 1)
    attr_set_uint32(tin, GUID_INTERLACE, 2)
    attr_set_uint32(tin, GUID_DEFAULT_STRIDE, W)
    set_ratio(tin, GUID_PIXEL_ASPECT, 1, 1)
    rc = enc.call(15, HRESULT, (c_uint32, c_void_p, c_uint32), 0, tin.p, 0)
    print(f"SetInputType(NV12) -> {hr(rc)}", flush=True)

    info = P.OUT_STREAM_INFO()
    enc.call(7, HRESULT, (c_uint32, POINTER(P.OUT_STREAM_INFO)), 0, byref(info))
    provides = bool(info.dwFlags & P.MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)
    enc.call(23, HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    enc.call(23, HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)

    # ---- 诊断帧 ×3（Y=行号+k，UV=128）----
    dur = 10_000_000 // FPS
    nals = []
    for k in range(3):
        buf = np.full((H * 3 // 2, W), 128, np.uint8)
        buf[:H] = (np.arange(H) + k * 40)[:, None] & 0xFF   # 行号，间隔 40 防回绕歧义
        sd = make_sample(buf.tobytes(), k * dur, dur)
        for attempt in range(8):
            rc = enc.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                          0, sd.p, 0)
            if rc == 0:
                break
            if rc == 0xC00D36B5:
                nals.extend(drain(enc, provides))
                continue
            print(f"    [dbg] 编码 #{k} -> {hr(rc)}", flush=True)
            break
        else:
            print(f"    [dbg] 编码 #{k} 反复不被接受", flush=True)
        nals.extend(drain(enc, provides))
        print(f"    [dbg] 编码 #{k} 后累计 {len(nals)} 帧", flush=True)
    print(f"诊断段产出 {len(nals)} 帧 {[len(n) for n in nals]}", flush=True)
    if nals:
        nal = nals[0]
        # 列出 NAL 结构：start code 位置 + 类型
        i, types = 0, []
        while True:
            j = nal.find(b"\x00\x00\x01", i)
            if j < 0:
                break
            types.append(nal[j + 3] & 0x1F)
            i = j + 3
        print(f"    首 NAL 类型序列：{types}（7=SPS 8=PPS 5=IDR 1=P）", flush=True)
    if not nals:
        print("❌ 没产出", flush=True)
        return 1

    # ---- 独立解码器（干净状态）----
    decs = enum_mfts(CAT_DECODER, GUID_H264, GUID_NV12)
    if not decs:
        decs = enum_mfts(CAT_DECODER, GUID_H264, None)
    if not decs:
        decs = enum_mfts(CAT_DECODER, None, None, flags=0x3F)
    pick = next(d for d in decs if "H264" in d[0].upper())
    print(f"    选用解码器：{pick[0]}", flush=True)
    dpv = c_void_p()
    pick[1].call(33, HRESULT, (POINTER(P.G), POINTER(c_void_p)),
                 byref(IID_IMFTransform), byref(dpv))
    dec = MFObj(dpv.value)
    dattrs_p = c_void_p()
    dec.call(8, HRESULT, (POINTER(c_void_p),), byref(dattrs_p))
    dattrs = MFObj(dattrs_p.value)
    attr_set_uint32(dattrs, GUID_TRANSFORM_ASYNC, 0)
    attr_set_uint32(dattrs, GUID_TRANSFORM_ASYNC_UNLOCK, 1)
    din = make_media_type()
    attr_set_guid(din, GUID_MAJOR, GUID_VIDEO)
    attr_set_guid(din, GUID_SUBTYPE, GUID_H264)
    set_size(din, GUID_FRAME_SIZE, W, H)
    set_ratio(din, GUID_FRAME_RATE, FPS, 1)
    rc = dec.call(15, HRESULT, (c_uint32, c_void_p, c_uint32), 0, din.p, 0)
    print(f"解码 SetInputType -> {hr(rc)}", flush=True)
    # ⛔⛔ **不要预设输出类型**：MS 解码器拿到手搓的 NV12 类型后，
    #    每次 ProcessOutput 都回 MF_E_TRANSFORM_STREAM_CHANGE（0xC00D6D61），
    #    连"取它自己的类型再设回去"都不认（实测 8 次重设仍 S_OK 但照样
    #    STREAM_CHANGE）。正解：先只设输入类型，让它在首帧后用
    #    STREAM_CHANGE 把真实输出类型交回来，再 GetOutputCurrentType 取。
    print("解码输出类型：**先不预设**，等 STREAM_CHANGE 交回来", flush=True)
    # 列出解码器真正的可用输出类型（首帧前枚举不出来的话，
    # SetInputType 之后即可）

    GUID_BITS = P.G.make('{7c664763-7825-48f4-8a31-2076116813e1}')  # MF_MT_BITS_PER_SAMPLE
    for idx in range(6):
        pmt = c_void_p()
        rc_av = dec.call(14, HRESULT, (c_uint32, c_uint32, POINTER(c_void_p)),
                         0, idx, byref(pmt))
        if rc_av != 0:
            print(f"    输出类型 #{idx}: {hr(rc_av)}", flush=True)
            break
        mt = P.MFObj(pmt.value)
        _, sub = attr_get_guid(mt, P.GUID_SUBTYPE)
        _, fsz = attr_get_uint64(mt, P.GUID_FRAME_SIZE)
        _, st = attr_get_uint32(mt, P.GUID_DEFAULT_STRIDE)
        _, ch = attr_get_uint32(mt, GUID_BITS)
        print(f"    输出类型 #{idx}: sub={guid_str(sub)} "
              f"size={(fsz & 0xFFFFFFFF)}x{(fsz >> 32) & 0xFFFFFFFF} "
              f"stride={st} bits={ch}", flush=True)

    dec.call(23, HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)
    dec.call(23, HRESULT, (c_uint32, c_uint64),
             P.MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)
    dinfo = P.OUT_STREAM_INFO()
    dec.call(7, HRESULT, (c_uint32, POINTER(P.OUT_STREAM_INFO)), 0, byref(dinfo))
    dprov = bool(dinfo.dwFlags & P.MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)
    print(f"    解码输出流：dwFlags={dinfo.dwFlags:#x} cbSize={dinfo.cbSize} "
          f"cbAlign={dinfo.cbAlignment} provides={dprov}", flush=True)


    # ---- 解码诊断帧，采样求解跨距 ----
    # ---- 自适应喂入：DXVA2 预热帧数不确定（实测同样 40 帧，有时 0 帧
    #      有时 16 帧），必须一直喂到真出帧为止 ----
    samples = []
    for rep in range(120):
        nal = nals[rep % len(nals)]
        sn = make_sample(nal, (rep // len(nals)) * dur, dur)
        for _ in range(8):
            rc = dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                          0, sn.p, 0)
            if rc == 0:
                break
            if rc == 0xC00D36B5:
                drain(dec, dprov)
                continue
            break
        frames = []
        # ⛔ 一次重设不够：实测首帧会连着回好几次 STREAM_CHANGE，
        #    必须"拉→重设→再拉"循环若干次（实测 3 次内出帧）。
        for _ in range(5):
            frames = drain(dec, dprov)
            if frames:
                break
            cur = c_void_p()
            if dec.call(18, HRESULT, (c_uint32, POINTER(c_void_p)),
                        0, byref(cur)) != 0 or not cur.value:
                pmt = c_void_p()
                if dec.call(14, HRESULT, (c_uint32, c_uint32,
                                          POINTER(c_void_p)), 0, 0,
                            byref(pmt)) == 0 and pmt.value:
                    cur = pmt
            if not cur.value:
                break
            dec.call(16, HRESULT, (c_uint32, c_void_p, c_uint32),
                     0, cur.value, 0)
        for fb in frames:
            y = np.frombuffer(fb[:W * H], np.uint8).reshape(H, W)
            samples.append((rep, y))
        if samples:
            print(f"    第 {rep + 1} 次喂入后开始出帧（共 {len(samples)}）",
                  flush=True)
            break
    # 尾部 flush
    dec.call(23, HRESULT, (c_uint32, c_uint64), 0x1, 0)   # COMMAND_DRAIN
    for fb in drain(dec, dprov):
        samples.append((999, np.frombuffer(fb[:W * H], np.uint8).reshape(H, W)))

    print(f"解码出 {len(samples)} 帧", flush=True)
    # 再解一帧并保存原始缓冲，做输出布局判定
    if True:
        sn = make_sample(nals[0], 0, dur)
        for _ in range(8):
            if dec.call(24, HRESULT, (c_uint32, c_void_p, c_uint32),
                        0, sn.p, 0) == 0:
                break
            drain(dec, dprov)
        got = []
        for _ in range(5):
            got.extend(drain(dec, dprov))
            if got:
                break
            cur = c_void_p()
            if dec.call(18, HRESULT, (c_uint32, POINTER(c_void_p)),
                        0, byref(cur)) == 0 and cur.value:
                dec.call(16, HRESULT, (c_uint32, c_void_p, c_uint32),
                         0, cur.value, 0)
        if got:
            np.save("tools/_dbg_dec_raw.npy", np.frombuffer(got[0], np.uint8))
            print(f"    原始解码缓冲 {len(got[0])} 字节已存 "
                  f"_dbg_dec_raw.npy", flush=True)
    if not samples:
        print("❌ 解码 0 帧", flush=True)
        return 1

    y0 = samples[0][1]
    # 在多行采样：Y[i][0] = ((i*S) // W) & 0xFF（S=编码器实际跨距）
    pts = []
    for i in range(0, H, 60):
        v = int(y0[i, 0])
        pts.append((i, v))
        print(f"    解码 Y[{i}][0] = {v}", flush=True)

    # 反推 S：对每组相邻点，(i2*S)//W - (i1*S)//W ≈ v2-v1（模 256）
    # 用第一行之后的所有点做最小二乘搜 S
    # 逐候选跨距打分：直接比"预测值 vs 实测值"的相等点数（不看差分，
    # 因为 &0xFF 回绕会让差分失真）
    act_ = np.array([v for _, v in pts], dtype=np.int32)
    rows = np.array([i for i, _ in pts], dtype=np.int64)
    scored = []
    for S in range(W - 256, W + 256):
        pred = ((rows * S) // W) & 0xFF
        # 允许整体偏移（诊断帧有 k*40 的常量偏移），取最佳平移
        best_shift = max(
            int(((pred + sh - act_) % 256 == 0).sum())
            for sh in range(0, 256))
        scored.append((len(rows) - best_shift, S))
    scored.sort()
    print("  最匹配的候选跨距（前 5）：", scored[:5], flush=True)
    err, S = scored[0]
    print(f"\n=== 结论：编码器实际跨距 S = {S}（我声明的 {W}），"
          f"匹配误差 {err}/{len(pts) - 1}", flush=True)
    if S != W:
        print(f"→ 输入缓冲每行要垫 {S - W} 字节，总缓冲 {S * H * 3 // 2} 字节",
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
