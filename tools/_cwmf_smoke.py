"""cwmf 冒烟：CPU NV12 打包 → 编码 → 解码 → 解包，量 PSNR 与耗时。

⛔ 测试图必须**静态 + 平滑可压缩**（见 cwmf 模块文档第 12/14 条）。
"""
import sys
import time

sys.path.insert(0, ".")

import numpy as np

import cwmf


def bgr_to_nv12(bgr, stride=None):
    """标准 BT.601 全量程 BGR → NV12（stride 默认=宽）。"""
    h, w = bgr.shape[:2]
    st = stride or w
    f = bgr.astype(np.float32)
    y = f @ np.array([0.114, 0.587, 0.299], np.float32)
    sub = (bgr[0::2, 0::2].astype(np.float32) + bgr[1::2, 0::2]
           + bgr[0::2, 1::2] + bgr[1::2, 1::2]) * 0.25
    cb = sub @ np.array([0.5, -0.331264, -0.168736], np.float32) + 128.0
    cr = sub @ np.array([-0.081312, -0.418688, 0.5], np.float32) + 128.0
    out = np.full((h // 2 * 3, st), 128, np.uint8)
    out[:h, :w] = y
    uv = out[h:].reshape(h // 2, st)
    uv[:, 0:w:2] = cb
    uv[:, 1:w:2] = cr
    return out.ravel()


def nv12_to_rgb(buf, w, h, stride, plane_h):
    y = np.frombuffer(buf[:plane_h * stride], np.uint8)
    y = y.reshape(plane_h, stride)[:h, :w].astype(np.float32)
    uv = np.frombuffer(buf[plane_h * stride:], np.uint8)
    uv = uv.reshape(plane_h // 2, stride)[:h // 2, :w]
    u = np.repeat(np.repeat(uv[:, 0::2].astype(np.float32) - 128, 2, 0), 2, 1)
    v = np.repeat(np.repeat(uv[:, 1::2].astype(np.float32) - 128, 2, 0), 2, 1)
    return np.stack([np.clip(y + 1.402 * v, 0, 255),
                     np.clip(y - 0.344136 * u - 0.714136 * v, 0, 255),
                     np.clip(y + 1.772 * u, 0, 255)], -1).astype(np.uint8)


def psnr(a, b):
    mse = float(((a.astype(np.float32) - b.astype(np.float32)) ** 2).mean())
    return 99.0 if mse == 0 else 10 * np.log10(255 ** 2 / mse)


W, H = 1920, 1080
# 静态平滑图：渐变 + 大色块 + 1px 细线（暴露错位）
img = np.empty((H, W, 3), np.uint8)
img[..., 0] = (np.arange(W) * 255 // W).astype(np.uint8)
img[..., 1] = (np.arange(H) * 255 // H)[:, None].astype(np.uint8)
img[..., 2] = 128
img[100:400, 100:900] = (250, 60, 30)
img[500:900, 1000:1800] = (30, 250, 60)
img[210:212, :] = 0
img[:, 900:904] = 255
bgr = img[:, :, ::-1]                      # 生产里 dxcam 出的就是 BGR

print("== cwmf 编解码往返冒烟 ==", flush=True)
print("h264_supported:", cwmf.h264_supported(), flush=True)

enc = cwmf.H264Encoder(W, H, fps=60, bitrate=20_000_000)
print("编码器:", enc.name, flush=True)

nals = []
t_enc = 0.0
for k in range(30):                        # 编码器有延迟，多喂几帧
    nv12 = bgr_to_nv12(bgr) if k == 0 else nv12
    if k > 0:
        bgr2 = bgr.copy()
        bgr2[0, 0] = (k, k, k)             # 每帧差一个像素，逼出输出
        nv12 = bgr_to_nv12(bgr2)
    t0 = time.perf_counter()
    nal = enc.encode(nv12, W)
    t_enc += time.perf_counter() - t0
    if nal:
        nals.append(nal)
print(f"编码 {len(nals)} 帧，平均 {t_enc / 30 * 1000:.2f}ms/帧", flush=True)
print("首帧是否 IDR:", cwmf.is_idr(nals[0]) if nals else "无", flush=True)

dec = cwmf.H264Decoder()
print("解码器:", dec.name, flush=True)
frames = []
t_dec = 0.0
for nal in nals * 3:                       # DXVA2 预热 ~25 帧，重复喂
    t0 = time.perf_counter()
    got = dec.feed(nal)
    t_dec += time.perf_counter() - t0
    frames.extend(got)
print(f"解码 {len(frames)} 帧，喂入总耗时 {t_dec * 1000:.0f}ms", flush=True)
print("解码器输出几何: w=%s h=%s stride=%s plane_h=%s" %
      (dec.w, dec.h, dec.stride, dec.plane_h), flush=True)

best = 0.0
for fb, st, ph in frames:
    if len(fb) < st * ph * 3 // 2:
        continue
    rgb = nv12_to_rgb(fb, W, H, st, ph)
    best = max(best, psnr(rgb, img))
print(f"端到端 PSNR = {best:.1f} dB（>40dB 肉眼无损）", flush=True)
enc.close()
dec.close()
ok = best > 35 and len(frames) > 0
print("RESULT", "PASS" if ok else "FAIL", flush=True)
sys.exit(0 if ok else 1)
