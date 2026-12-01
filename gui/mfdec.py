"""mfdec —— 主控端 H.264 硬解（MF Microsoft H264 Video Decoder MFT）。

与 agent/mfenc.py 相对的一端：NAL 进、NV12 帧出。渲染（NV12→RGB）
在 H264GLView 的着色器里做（GPU，零 CPU 转换）。

⛔ 线程绑定：解码器创建与 feed 必须在**同一线程**（COM 户型一致性），
   由 _H264Worker 线程持有，UI 线程只收信号。
⛔ 输出几何：stride=宽（无填充）、**平面高度 16 对齐**（1080→1088）——
   按紧凑高度读会整幅纵向压缩 0.9927 倍（PSNR 10dB 的"斜切"真凶）。
⛔ 首帧必回 MF_E_TRANSFORM_STREAM_CHANGE + DXVA2 预热约 25 帧，
   cwmf.H264Decoder 内部已处理（喂到出帧为止，别当失败）。
⛔ 本模块与 cwmf 都不 import agent/*（Wall 的 exe 不能拖进
   numpy/cv2/dxcam —— 28MB 变 87MB 的老路）。
"""

import sys
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import cwmf


def _dbg(msg: str) -> None:
    """原画解码器面包屑：写墙的崩溃日志（与 h264view._dbg 同一文件）。

    这里只记**解码器创建/首帧**这两个关键转折 —— 解码器是 C 层 COM 对象，
    一旦在用户机器上段错误，faulthandler 只会 dump Python 栈（停在 ctypes
    调用），看不出选了哪个 MFT、卡在 ProcessInput 还是首帧。这几条面包屑
    就能定位：看到 "dec created name=Intel..." 没后续 = 硬件解码器炸；
    看到 "feed first nal" 没 "frame out" = ProcessInput/ProcessOutput 炸。
    ⛔ 任何异常都必须吞掉。
    """
    try:
        p = os.path.join(os.environ.get("TEMP", "."),
                         "CameraWall_wall_crash.log")
        with open(p, "a", encoding="utf-8", buffering=1) as f:
            f.write(f"[mfdec] {msg}\n")
    except Exception:
        pass


# 帧头：[u8 flags][u32 len][payload]，与被控端 _stream_h264 一致
#   flags bit0 = 关键帧；bit1 = 错误帧（payload 是 JSON）
HEADER_LEN = 5


def parse_frames(buf: bytes):
    """从字节流里切出完整帧。返回 (frames, 剩余不完整字节)。

    frames: [(flags, payload)]；剩余部分留给下次（TCP 分包）。
    """
    out = []
    i = 0
    n = len(buf)
    while i + 5 <= n:
        flags = buf[i]
        ln = int.from_bytes(buf[i + 1:i + 5], "little")
        if i + 5 + ln > n:
            break
        out.append((flags, buf[i + 5:i + 5 + ln]))
        i += 5 + ln
    return out, buf[i:]


class H264Decoder:
    """NAL → NV12 帧。线程绑定：创建与 feed 同线程。

    feed(nal) → [(nv12_bytes, stride, plane_h)]（通常 0 或 1 帧）。
    """

    def __init__(self, w=None, h=None):
        _dbg(f"dec init w={w} h={h}")
        self.dec = cwmf.H264Decoder(w, h)
        _dbg(f"dec created name={self.dec.name!r} provides={self.dec.provides}")
        self.w = 0
        self.h = 0
        self.stride = 0
        self.plane_h = 0
        self.frames = 0
        self._first = True

    def feed(self, nal: bytes):
        if self._first:
            _dbg(f"feed first nal len={len(nal)}")
            self._first = False
        frames = self.dec.feed(nal)
        if frames and self.dec.w:
            if self.w == 0:
                _dbg(f"frame out w={self.dec.w} h={self.dec.h} "
                     f"stride={self.dec.stride} plane_h={self.dec.plane_h}")
            self.w, self.h = self.dec.w, self.dec.h
            self.stride, self.plane_h = self.dec.stride, self.dec.plane_h
        self.frames += len(frames)
        return frames

    def close(self):
        self.dec.close()


def h264_supported() -> bool:
    return cwmf.h264_supported()
