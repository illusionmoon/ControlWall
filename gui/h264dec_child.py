"""h264dec_child —— H.264 解码隔离子进程（2026-10-23）。

⛔⛔ 为什么要把解码拆出墙进程：MF 解码 MFT 与墙进程的 Qt 事件循环/其它线程
   并发时不稳定——UI 线程枚举 MFT 会**整墙挂死**（用户机器实测），工作线程
   建/喂解码器会 **C 级崩**（本机 e2e 实测、用户 1918 会话实测）。两种表现
   同一根源：MF 不该和 Qt GUI 同进程。子进程里崩/挂只杀自己，父进程收到
   EOF → failed 信号 → 优雅回落 JPEG 模式。

协议（父→子 stdin，子→父 stdout，都是裸二进制，定长头防粘包）：
  父→子：先发 [u32 w][u32 h]（几何）；之后每个 NAL：[u32 len][NAL bytes]
         （len==0 = 退出）
  子→父：启动先发一行 JSON 握手 {"ok": true, "name": "..."} 或
         {"ok": false, "error": "..."}（父据此早失败）；
         每喂一个 NAL 后发 [u32 帧数]，随后每帧：
         [u32 nv12_len][nv12 bytes][u32 stride][u32 plane_h][u32 w][u32 h]
⛔ 本进程绝不 import PySide6/numpy：只碰 cwmf + 标准库。
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cwmf

_HDR = struct.Struct("<I")
_GEOM = struct.Struct("<IIII")


def _recv_exact(f, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return b""
        buf += chunk
    return buf


def _handshake(ok: bool, **kv) -> None:
    import json
    d = dict(kv)
    d["ok"] = ok
    sys.stdout.write(json.dumps(d, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def main() -> int:
    hdr = _recv_exact(sys.stdin.buffer, 8)
    if len(hdr) != 8:
        _handshake(False, error="no geometry")
        return 2
    w, h = struct.unpack("<II", hdr)
    try:
        dec = cwmf.H264Decoder(w, h)
    except Exception as e:
        _handshake(False, error=str(e)[:120])
        return 3
    _handshake(True, name=dec.name)

    out = sys.stdout.buffer
    while True:
        ln = _recv_exact(sys.stdin.buffer, 4)
        if len(ln) != 4:
            break
        (n,) = _HDR.unpack(ln)
        if n == 0:
            break
        nal = _recv_exact(sys.stdin.buffer, n)
        if len(nal) != n:
            break
        try:
            frames = dec.feed(nal)
        except Exception:
            frames = []
        usable = [f for f in frames if f[1] and f[2]]
        out.write(_HDR.pack(len(usable)))
        for fb, st, ph in usable:
            out.write(_HDR.pack(len(fb)))
            out.write(fb)
            out.write(_GEOM.pack(st, ph, dec.w or w, dec.h or h))
        out.flush()
    try:
        dec.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
