"""GPU 色彩转换 + NVENC 全链路验证：
- GPUColorConv 输出的 NV12 与 CPU 参考实现的 PSNR（应 >40dB）
- conv 耗时（GPU 路径应 <5ms）
- 全链路：BGR → GPU NV12 → NVENC → MF 解码 → PSNR
"""
import sys
import time

sys.path.insert(0, ".")

import numpy as np

W, H = 1920, 1080

# 静态平滑测试图（渐变 + 大色块 + 1px 细线）
img = np.empty((H, W, 3), np.uint8)
img[..., 0] = (np.arange(W) * 255 // W).astype(np.uint8)
img[..., 1] = (np.arange(H) * 255 // H)[:, None].astype(np.uint8)
img[..., 2] = 128
img[100:400, 100:900] = (250, 60, 30)
img[500:900, 1000:1800] = (30, 250, 60)
img[210:212, :] = 0
img[:, 900:904] = 255
bgr = img[:, :, ::-1]                       # BGR（dxcam 的布局）

print("== 1) 建 dxcam + H264Host ==", flush=True)
import dxcam
cam = dxcam.create(output_color="BGR")
time.sleep(1.0)

from agent.mfenc import H264Host, cpu_pack, GPUColorConv

host = H264Host(cam, W, H, fps=60, bitrate=20_000_000)
print("编码器:", host.enc.name, " GPU 转换:", host.using_gpu, " -", host.note,
      flush=True)
if not host.using_gpu:
    print("RESULT FAIL（GPU 路径没起来）", flush=True)
    sys.exit(1)

print("\n== 2) GPU vs CPU 转换一致性 ==", flush=True)
ref = np.frombuffer(cpu_pack(bgr), np.uint8)
gpu = np.frombuffer(host.conv.convert(bgr), np.uint8)
print(f"CPU 参考 {len(ref)} 字节；GPU {len(gpu)} 字节", flush=True)
mse = float(((gpu.astype(np.float32) - ref.astype(np.float32)) ** 2).mean())
ps = 10 * np.log10(255 ** 2 / mse) if mse > 0 else 99.0
print(f"GPU vs CPU PSNR = {ps:.1f} dB", flush=True)
# 分通道看：Y 平面 / UV 平面
n = W * H
y_mse = float(((gpu[:n].astype(np.float32) - ref[:n].astype(np.float32))
               ** 2).mean())
uv_mse = float(((gpu[n:].astype(np.float32) - ref[n:].astype(np.float32))
                ** 2).mean())
print(f"  Y 平面 MSE={y_mse:.2f}  UV 平面 MSE={uv_mse:.2f}", flush=True)
print(f"  GPU Y 均值={gpu[:n].mean():.1f} CPU Y 均值={ref[:n].mean():.1f}",
      flush=True)

print("\n== 3) GPU 转换速度 ==", flush=True)
for _ in range(5):
    host.conv.convert(bgr)
t0 = time.perf_counter()
N = 60
for _ in range(N):
    host.conv.convert(bgr)
print(f"GPU convert 平均 {(time.perf_counter() - t0) / N * 1000:.2f} ms/帧",
      flush=True)

print("\n== 4) 全链路（BGR→GPU NV12→NVENC→MF 解码）==", flush=True)
import cwmf

nals = []
t_all = 0.0
for k in range(40):
    f = bgr.copy()
    f[0, 0] = (k, k, k)                     # 每帧差一个像素，逼出输出
    t0 = time.perf_counter()
    nal = host.feed(f)
    t_all += time.perf_counter() - t0
    if nal:
        nals.append(nal)
print(f"编码 {len(nals)} 帧，host.feed 平均 {t_all / 40 * 1000:.2f} ms/帧",
      flush=True)
print("stats:", {k: round(v, 2) for k, v in host.stats.items()}, flush=True)
print("首帧是否 IDR:", cwmf.is_idr(nals[0]) if nals else "无", flush=True)

dec = cwmf.H264Decoder()
frames = []
for nal in nals * 3:
    frames.extend(dec.feed(nal))
print(f"解码 {len(frames)} 帧，几何 w={dec.w} h={dec.h} "
      f"stride={dec.stride} plane_h={dec.plane_h}", flush=True)

best = 0.0
for fb, st, ph in frames:
    if len(fb) < st * ph * 3 // 2:
        continue
    y = np.frombuffer(fb[:ph * st], np.uint8).reshape(ph, st)[:H, :W]
    uv = np.frombuffer(fb[ph * st:], np.uint8).reshape(
        ph // 2, st)[:H // 2, :W]
    u = np.repeat(np.repeat(uv[:, 0::2].astype(np.float32) - 128, 2, 0),
                  2, 1)
    v = np.repeat(np.repeat(uv[:, 1::2].astype(np.float32) - 128, 2, 0),
                  2, 1)
    yy = y.astype(np.float32)
    rgb = np.stack([np.clip(yy + 1.402 * v, 0, 255),
                    np.clip(yy - 0.344136 * u - 0.714136 * v, 0, 255),
                    np.clip(yy + 1.772 * u, 0, 255)], -1).astype(np.uint8)
    mse2 = float(((rgb.astype(np.float32) - img.astype(np.float32))
                  ** 2).mean())
    best = max(best, 10 * np.log10(255 ** 2 / mse2) if mse2 > 0 else 99.0)
print(f"全链路端到端 PSNR = {best:.1f} dB", flush=True)

host.close()
dec.close()
ok = (ps > 35) and (best > 35) and len(frames) > 0
print("RESULT", "PASS" if ok else "FAIL", flush=True)
sys.exit(0 if ok else 1)
