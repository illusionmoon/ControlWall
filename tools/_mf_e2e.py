# -*- coding: utf-8 -*-
"""端到端决定性验证：把探针里的 cv2 非标准 YUV 转换换成标准 BT.601 自写转换。

若 PSNR 从 10dB 跳到 40dB+ → 证实：
  1. NVENC 硬编 + MF 硬解管线本身完全正确（画质近无损）；
  2. 之前的斜切/低 PSNR 全是 cv2 5.0 非标准 YUV 转换的锅；
  3. 剩余工作只有"把 CPU 色彩转换搬到 GPU"。
"""
import sys

import numpy as np

sys.path.insert(0, ".")
import tools._mf_probe as P


def std_bgra_to_nv12(bgr):
    """标准 BT.601 全量程：BGR(H,W,3) → NV12 字节。"""
    H, W = bgr.shape[:2]
    f = bgr.astype(np.float32)
    y = f @ np.array([0.114, 0.587, 0.299], np.float32)
    sub = (bgr[0::2, 0::2].astype(np.float32) + bgr[1::2, 0::2]
           + bgr[0::2, 1::2] + bgr[1::2, 1::2]) * 0.25
    cb = sub @ np.array([0.5, -0.331264, -0.168736], np.float32) + 128.0
    cr = sub @ np.array([-0.081312, -0.418688, 0.5], np.float32) + 128.0
    out = np.empty((H * 3 // 2, W), np.uint8)
    out[:H] = y
    uv = out[H:].reshape(H // 2, W)
    uv[:, 0::2] = cb
    uv[:, 1::2] = cr
    return out.tobytes()


def std_nv12_to_rgb(fb, fmt, w, h, expand=False):
    """标准 BT.601 全量程：NV12 → RGB。"""
    if len(fb) < w * h * 3 // 2:
        return None
    y = np.frombuffer(fb[:w * h], np.uint8).reshape(h, w).astype(np.float32)
    uv = np.frombuffer(fb[w * h:w * h * 3 // 2], np.uint8).reshape(h // 2, w)
    u = uv[:, 0::2].astype(np.float32) - 128.0
    v = uv[:, 1::2].astype(np.float32) - 128.0
    u = np.repeat(np.repeat(u, 2, 0), 2, 1)
    v = np.repeat(np.repeat(v, 2, 0), 2, 1)
    r = np.clip(y + 1.402 * v, 0, 255)
    g = np.clip(y - 0.344136 * u - 0.714136 * v, 0, 255)
    b = np.clip(y + 1.772 * u, 0, 255)
    return np.stack([r, g, b], -1).astype(np.uint8)


# 换掉探针里的两个转换函数
P.bgr_to_nv12 = std_bgra_to_nv12
P.frame_to_rgb = std_nv12_to_rgb

sys.exit(P.main())
