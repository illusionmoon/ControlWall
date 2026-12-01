# -*- coding: utf-8 -*-
"""隔离定位：NV12 往返损失到底在哪一步。"""
import sys

import cv2
import numpy as np

H, W = 1080, 1920
rng = np.random.default_rng(7)
bgr = rng.integers(0, 256, (H, W, 3), dtype=np.uint8)


def psnr(a, b):
    mse = float(((a.astype(np.float32) - b.astype(np.float32)) ** 2).mean())
    return 99.0 if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)


# 1) cv2 自带 I420 往返（基线）
i420 = cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)
back_i420 = cv2.cvtColor(i420, cv2.COLOR_YUV2BGR_I420)
print("cv2 I420 往返 PSNR:", round(psnr(bgr, back_i420), 1), "i420 shape:", i420.shape)

# 2) 我的打包 → NV12 → 解回
y = i420[:H]
u = i420[H:H + H // 4].reshape(H // 2, W // 2)
v = i420[H + H // 4:].reshape(H // 2, W // 2)
nv12 = np.empty((H * 3 // 2, W), np.uint8)
nv12[:H] = y
uv = nv12[H:].reshape(H // 2, W)
uv[:, 0::2] = u
uv[:, 1::2] = v
back_nv12 = cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)
print("我的 NV12 往返 PSNR:", round(psnr(bgr, back_nv12), 1), "nv12 shape:", nv12.shape)

# 3) 我的解包路径（跟 frame_to_rgb 一致：拆回 y/uv 再 concat）
y2 = np.frombuffer(nv12.tobytes()[:W * H], np.uint8).reshape(H, W)
uv2 = np.frombuffer(nv12.tobytes()[W * H:W * H * 3 // 2], np.uint8).reshape(H // 2, W)
nv12_again = np.concatenate([y2.reshape(-1), uv2.reshape(-1)]).reshape(H * 3 // 2, W)
print("拆回一致:", np.array_equal(nv12, nv12_again))
back3 = cv2.cvtColor(nv12_again, cv2.COLOR_YUV2BGR_NV12)
print("拆回后解 PSNR:", round(psnr(bgr, back3), 1))

# 4) 逐通道看差异集中在哪
d = np.abs(bgr.astype(np.int16) - back_nv12.astype(np.int16))
print("差异均值 per-channel (B,G,R):", d.mean(axis=(0, 1)).round(2))
print("差异最大:", d.max())
# 存图眼看
cv2.imwrite("tools/_dbg_src.png", bgr)
cv2.imwrite("tools/_dbg_rt.png", back_nv12)
print("已存 tools/_dbg_src.png / tools/_dbg_rt.png")
