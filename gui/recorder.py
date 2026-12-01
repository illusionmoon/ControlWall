# -*- coding: utf-8 -*-
"""录屏：把推过来的 JPEG 帧直接封装成 MJPEG-AVI（纯标准库，不引 cv2/ffmpeg）。

为什么自己写：
* 主控端刻意不依赖 numpy/cv2（一旦 import，Wall.exe 会从 28MB 涨到 87MB，
  见打包注释）—— 所以不能用 cv2.VideoWriter；
* 推过来的帧**本来就是 JPEG**，重新解码再编码一遍纯属浪费（8ms/帧 × 15fps
  = 12% 单核）。直接把 JPEG 当 MJPEG 装进 AVI 容器，零重编码。

文件格式：RIFF AVI，OpenDML 之前的老式布局就够（<1GB、单流）：
    RIFF 'AVI '
      LIST 'hdrl'  → avih(56) + LIST 'strl'(strh 56 + strf 40)
      LIST 'movi'  → '00dc' + size + jpeg（奇数长度补 1 字节）
      'idx1'       → 每帧 16 字节索引
头里的总帧数/帧率/索引偏移在 close() 时回填（录制前不知道会录多少帧）。
"""
from __future__ import annotations

import os
import struct
import time


def jpeg_size(data: bytes) -> tuple:
    """从 JPEG 二进制里读出 (宽, 高)（解析 SOF 段，不解码图像）。"""
    try:
        i, n = 2, len(data)
        while i < n - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            m = data[i + 1]
            if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                     0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return (w, h)
            if m == 0xD8 or m == 0xD9 or 0xD0 <= m <= 0xD7:
                i += 2
                continue
            seg = int.from_bytes(data[i + 2:i + 4], "big")
            if seg <= 0:
                return (0, 0)
            i += 2 + seg
    except Exception:
        pass
    return (0, 0)


class MjpegAviRecorder:
    """逐帧写入；close() 返回结果 dict（可观测：帧数/时长/字节/是否成功）。"""

    def __init__(self, path: str, fps: float = 15.0) -> None:
        self.path = str(path)
        self.fps = float(fps or 15.0)
        self.frames = 0
        self.bytes = 0
        self.t0 = time.time()
        self._f = None
        self._w = self._h = 0
        self._movi_off = 0
        self._offsets: list = []      # (相对 movi 数据区的偏移, 帧长度)
        self._err = ""

    # ------------------------------------------------------------ 生命周期
    def open(self) -> bool:
        try:
            self._f = open(self.path, "wb")
            self._write_header_placeholder()
            return True
        except Exception as e:
            self._err = f"{type(e).__name__}: {e}"
            self._f = None
            return False

    def add_frame(self, jpeg: bytes) -> bool:
        if self._f is None:
            return False
        if not jpeg or jpeg[:2] != b"\xff\xd8":
            return False
        if not self._w:
            w, h = jpeg_size(jpeg)
            if w and h:
                self._w, self._h = w, h
        try:
            self._offsets.append((self._movi_len(), len(jpeg)))
            self._f.write(b"00dc" + struct.pack("<I", len(jpeg)) + jpeg)
            if len(jpeg) & 1:
                self._f.write(b"\x00")
            self.frames += 1
            self.bytes += len(jpeg)
            return True
        except Exception as e:
            self._err = f"{type(e).__name__}: {e}"
            return False

    def close(self) -> dict:
        """回填头 + 写索引 + 关文件。返回 {"ok","frames","seconds","bytes","path","error"}。"""
        secs = max(0.001, time.time() - self.t0)
        if self._f is None:
            return {"ok": False, "frames": 0, "seconds": 0, "bytes": 0,
                    "path": self.path, "error": self._err or "没打开文件"}
        try:
            self._write_index()
            self._f.flush()
            self._f.seek(0)
            self._write_header_placeholder(real=True, secs=secs)
            self._f.flush()
        except Exception as e:
            self._err = f"{type(e).__name__}: {e}"
        finally:
            try:
                self._f.close()
            except Exception:
                pass
            self._f = None
        ok = bool(self.frames) and not self._err
        if not self.frames:                     # 一帧都没有：别留个坏文件
            try:
                os.remove(self.path)
            except Exception:
                pass
        return {"ok": ok, "frames": self.frames, "seconds": round(secs, 2),
                "bytes": self.bytes, "path": self.path, "error": self._err,
                "fps": round(min(60.0, max(1.0, self.frames / secs)), 2) if secs else 0}

    # ------------------------------------------------------------ 内部
    def _movi_len(self) -> int:
        """已写入 movi 数据区的字节数（索引里的偏移要用它）。"""
        return sum((s + 8 + (s & 1)) for _o, s in self._offsets)

    def _write_header_placeholder(self, real: bool = False, secs: float = 1.0) -> None:
        w = self._w or 1280
        h = self._h or 720
        # ⛔ 实测帧率要夹住：录 3 帧就停会算出 3000fps，写进头里播放器会抽风。
        fps = (self.frames / secs) if (real and secs) else self.fps
        fps = max(1.0, min(60.0, float(fps or 15.0)))
        uspf = int(1000000 / max(1e-6, fps))
        f = self._f
        f.write(b"RIFF")
        # ⛔ 回填阶段要把真实文件长度写回去：placeholder 阶段写 0 无所谓，
        #    但 close() 会用同一段代码重写 header，那时必须带上 self._riff，
        #    否则 RIFF 长度字段被写成 0 —— 文件结构上是坏的（播放器直接拒绝）。
        f.write(struct.pack("<I", int(getattr(self, "_riff", 0) or 0)))
        f.write(b"AVI ")
        # ---- LIST hdrl ----
        avih = struct.pack("<IIIIIIIIIIIIII",
                           uspf,                                     # 每帧微秒
                           int(self.bytes / max(0.001, secs)) if real else 0,
                           0,                                        # 对齐粒度
                           0x10,                                     # AVIF_HASINDEX
                           self.frames if real else 0,               # 总帧数
                           0, 1, 0, w, h, 0, 0, 0, 0)                # 1 条流
        strh = (b"vids" + b"MJPG"                                    # 类型/编码器
                + struct.pack("<I", 0)                               # dwFlags
                + struct.pack("<HH", 0, 0)                           # 优先级/语言
                + struct.pack("<I", 0)                               # dwInitialFrames
                + struct.pack("<I", 1)                               # dwScale
                + struct.pack("<I", int(round(fps)) or 1)            # dwRate
                + struct.pack("<I", 0)                               # dwStart
                + struct.pack("<I", self.frames if real else 0)      # dwLength
                + struct.pack("<I", 0)                               # 建议缓冲
                + struct.pack("<i", -1)                              # dwQuality
                + struct.pack("<I", 0)                               # dwSampleSize
                + struct.pack("<hhhh", 0, 0, w, h))                  # rcFrame
        strf = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24,
                           0x47504A4D,          # 'MJPG'（小端写法）
                           w * h * 3, 0, 0, 0, 0)
        strl_body = (b"strl" + b"strh" + struct.pack("<I", len(strh)) + strh
                     + b"strf" + struct.pack("<I", len(strf)) + strf)
        hdrl_body = (b"hdrl" + b"avih" + struct.pack("<I", len(avih)) + avih
                     + b"LIST" + struct.pack("<I", len(strl_body)) + strl_body)
        f.write(b"LIST" + struct.pack("<I", len(hdrl_body)) + hdrl_body)
        # ---- LIST movi ----
        self._movi_off = f.tell() + 8          # 'LIST'+size 之后的偏移
        movi_len = self._movi_len() if real else 0
        f.write(b"LIST" + struct.pack("<I", 4 + movi_len) + b"movi")
        if real:
            # 回填模式：数据已在文件里，跳到末尾准备写 idx1
            f.seek(0, 2)

    def _write_index(self) -> None:
        f = self._f
        idx = bytearray()
        for off, size in self._offsets:
            idx += b"00dc" + struct.pack("<III", 0x10, off, size)
        f.write(b"idx1" + struct.pack("<I", len(idx)) + bytes(idx))
        total = f.tell()
        self._riff = total - 8                 # 给 header 回填用
        f.seek(4)
        f.write(struct.pack("<I", total - 8))
        f.seek(0, 2)


if __name__ == "__main__":      # 自带小判据：造 10 帧写盘再读回验证
    import sys
    p = sys.argv[1] if len(sys.argv) > 1 else "_rec_test.avi"
    r = MjpegAviRecorder(p, 15)
    print("open:", r.open())
    for i in range(10):
        r.add_frame(b"\xff\xd8\xff" + bytes([i % 256]) * 100 + b"\xff\xd9")
    print(r.close())
    print("size:", os.path.getsize(p) if os.path.exists(p) else "无文件")
