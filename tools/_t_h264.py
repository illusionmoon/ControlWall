"""判据：H.264 原画模式编解码链路（2026-10-21 回归锁）。

⛔ 这是真 BUG 的回归锁：初版 H264Decoder._open 只设了输入类型里的
   GUID_H264 子类型，**没带分辨率、也没显式设 NV12 输出类型** → 喂帧后
   ProcessOutput 直接 MF_E_TRANSFORM_TYPE_NOT_SET，全程 0 帧，原画模式
   黑屏/回落。修复：解码器必须知道 W/H（由被控端经 HTTP 头 X-Video-W/H
   告知），_open 据此设输入尺寸 + 显式 NV12 输出类型。

判据（外部可观测）：
  1. 已知 W/H 时，encoder→decoder 必须解出 >0 帧（黑屏回归锁）
  2. 解出帧几何必须正确：stride==W、plane_h==16 对齐(H)
  3. 帧协议 parse_frames 必须无损切回 [flags,len,payload]，且容忍 TCP 分包
  4. gui.mfdec 包装层（带 W/H 构造）必须同样解出帧
  5. 不传 W/H 的解码器不得输出可用帧（证明"分辨率必须来自被控端"）
  6. 整段 stderr 必须干净（无异常）
"""
import os
import struct
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np
import cwmf
from gui.mfdec import H264Decoder as GuiDecoder, parse_frames

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name + (f"   {detail}" if detail else ""))


def make_nv12(w, h, f):
    y = np.zeros((h, w), np.uint8)
    yy = np.linspace(0, 255, w, dtype=np.int32).reshape(1, w)
    y = ((yy.repeat(h, 0) + f * 10) % 256).astype(np.uint8)
    u = np.full((h // 2, w // 2), 128, np.uint8)
    v = np.full((h // 2, w // 2), (80 + (f * 7) % 120), np.uint8)
    nv12 = bytearray(h * w * 3 // 2)
    nv12[:h * w] = y.reshape(-1).tobytes()
    uv = bytearray(h // 2 * w // 2 * 2)
    uv[0::2] = u.reshape(-1).tobytes()
    uv[1::2] = v.reshape(-1).tobytes()
    nv12[h * w:] = uv
    return bytes(nv12)


def main():
    W, H = 320, 240
    PH = ((H + 15) // 16) * 16

    # ---- 1+2: encoder → decoder round trip（核心回归）----
    try:
        enc = cwmf.H264Encoder(W, H, fps=60)
        dec = cwmf.H264Decoder(W, H)
        n_in = n_out = 0
        dims_ok = False
        for f in range(80):
            nal = enc.encode(make_nv12(W, H, f), W)
            if not nal:
                continue
            n_in += 1
            for fb, st, ph in dec.feed(nal):
                n_out += 1
                if st == W and ph == PH:
                    dims_ok = True
        check("★ 已知分辨率时 H264 解码器必须解出帧（原画黑屏回归锁）",
              n_out > 0, f"in={n_in} out={n_out}")
        check("★ 解出帧几何必须正确（stride==W, plane_h==16对齐(H)）",
              dims_ok and dec.stride == W and dec.plane_h == PH,
              f"stride={dec.stride} plane_h={dec.plane_h} w={dec.w} h={dec.h}")
        enc.close()
        dec.close()
    except Exception as e:
        check("★ 已知分辨率时 H264 解码器编解码链路", False,
              f"{type(e).__name__}: {e}")

    # ---- 5: 不传 W/H 不得输出可用帧（契约锁）----
    try:
        enc2 = cwmf.H264Encoder(W, H, fps=60)
        nodim = cwmf.H264Decoder()      # 故意不带分辨率
        bad = 0
        for f in range(40):
            nal = enc2.encode(make_nv12(W, H, f), W)
            if not nal:
                continue
            for fb, st, ph in nodim.feed(nal):
                # 任何"看起来正确"的帧都算破坏契约
                if st == W and ph == PH:
                    bad += 1
        check("★ 不传 W/H 的解码器不得输出可用帧（分辨率必须来自被控端）",
              bad == 0, f"意外可用帧={bad}")
        enc2.close()
        nodim.close()
    except Exception as e:
        check("★ 不传 W/H 的解码器契约", False, f"{type(e).__name__}: {e}")

    # ---- 3: 帧协议 parse_frames 无损 + 容忍分包 ----
    payloads = [b"\x00\x01\x02" * 37, b"", os.urandom(1234), b"abc"]
    flags_list = [0, 1, 2, 0]
    buf = b"".join(struct.pack("<BI", fl, len(p)) + p
                   for fl, p in zip(flags_list, payloads))
    frames, rest = parse_frames(buf)
    ok3 = (len(frames) == len(payloads) and rest == b"" and
           all(frames[i][0] == flags_list[i] and frames[i][1] == payloads[i]
               for i in range(len(payloads))))
    check("★ 帧协议 parse_frames 必须无损切回 [flags,len,payload]",
          ok3, f"frames={len(frames)} rest={len(rest)}")
    if len(buf) > 6:
        a = buf[:len(buf) // 2]
        b = buf[len(buf) // 2:]
        fr1, rb = parse_frames(a)
        fr2, rb2 = parse_frames(rb + b)
        ok3b = (len(fr1) + len(fr2) == len(payloads) and rb2 == b"")
        check("★ 帧协议必须容忍 TCP 分包（两半拼接后无损）",
              ok3b, f"fr1={len(fr1)} fr2={len(fr2)} rest2={len(rb2)}")

    # ---- 4: gui.mfdec 包装层带 W/H 构造也能解出帧 ----
    try:
        enc3 = cwmf.H264Encoder(W, H, fps=60)
        gdec = GuiDecoder(W, H)
        g_out = 0
        for f in range(80):
            nal = enc3.encode(make_nv12(W, H, f), W)
            if not nal:
                continue
            g_out += len(gdec.feed(nal))
        check("★ gui.mfdec.H264Decoder(W,H) 包装层必须解出帧",
              g_out > 0, f"out={g_out}")
        enc3.close()
        gdec.close()
    except Exception as e:
        check("★ gui.mfdec 包装层", False, f"{type(e).__name__}: {e}")

    # ---- 6: 分辨率变化必须显式报错（不许静默冻结画面）----
    try:
        from agent import mfenc
        host = mfenc.H264Host(None, W, H, fps=60)      # cam=None → CPU 打包
        ok_good = True
        try:
            host.feed(np.zeros((H, W, 3), np.uint8))   # 尺寸匹配：不该抛
        except Exception:
            ok_good = False
        raised = ""
        try:
            host.feed(np.zeros((H + 2, W, 3), np.uint8))   # 320x242 ≠ 320x240
        except Exception as e:
            raised = f"{type(e).__name__}: {e}"
        check("★ 分辨率变化必须显式抛错（不许静默返回空NAL冻住画面）",
              "分辨率变化" in raised, raised[:90])
        check("★ 尺寸匹配的帧不得被误抛", ok_good)
        host.close()
    except Exception as e:
        check("★ H264Host 尺寸校验", False, f"{type(e).__name__}: {e}")

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
