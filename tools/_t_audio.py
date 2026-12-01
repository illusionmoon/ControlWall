"""判据：被控端 /audio 系统声音流（此前零覆盖的子系统）。

契约（agent._audio ↔ gui.remote._AudioPlayer）：
  1. GET /audio 必须回 200 + Content-Type: audio/pcm-int16-le
  2. 必须回 X-Sample-Rate（8000~192000 合理区间）/ X-Channels（1 或 2）
  3. 必须 chunked（客户端 resp.read 自动解码，不认 Content-Length）
  4. **静音也要有数据流**：WASAPI loopback 无声时不产回调，被控端必须补
     静音心跳块保活，否则客户端 read 永久卡死（沉默语义冲突的又一实例）
  5. 每个块必须是 ch*2 的整数倍（PCM16 帧对齐，否则播音器错帧）
⛔ 环境自适应：无音频适配器时被控端回 500 + JSON 原因 —— 那是环境问题，
   明说并跳过，不算代码失败。
"""
import http.client
import json
import os
import socket
import subprocess
import sys
import time

os.environ["NO_PROXY"] = "*"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name
          + (f"   {detail}" if detail else ""))


def main():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    proc = subprocess.Popen(
        [sys.executable, os.path.join("agent", "agent.py"),
         "--port", str(port), "--no-pad", "--no-discovery"],
        cwd=_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        status = None
        deadline = time.time() + 45
        while time.time() < deadline and status is None:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/status")
                r = c.getresponse()
                if r.status == 200:
                    status = json.loads(r.read())
                c.close()
            except Exception:
                time.sleep(0.5)
        check("★ 真 agent 能启动（/status 可达）", status is not None,
              "45s 内无响应")
        if status is None:
            return finish()

        c = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
        c.request("GET", "/audio")
        r = c.getresponse()
        if r.status != 200:
            body = b""
            try:
                body = r.read(300)
            except Exception:
                pass
            txt = body.decode("utf-8", "replace")
            check("★ /audio 必须回 200（无音频适配器时回 500+原因，属环境问题）",
                  False, f"HTTP {r.status} {txt[:120]}")
            c.close()
            return finish()

        check("★ /audio 必须回 200", True)
        check("★ Content-Type 必须是 audio/pcm-int16-le",
              (r.getheader("Content-Type") or "") == "audio/pcm-int16-le",
              f"ct={r.getheader('Content-Type')!r}")
        rate = r.getheader("X-Sample-Rate")
        ch = r.getheader("X-Channels")
        try:
            rate_i = int(rate)
            ch_i = int(ch)
        except Exception:
            rate_i = ch_i = 0
        check("★ X-Sample-Rate 必须在合理区间（8000~192000）",
              8000 <= rate_i <= 192000, f"rate={rate!r}")
        check("★ X-Channels 必须是 1 或 2", ch_i in (1, 2), f"ch={ch!r}")
        check("★ 必须 chunked 传输（客户端靠 resp.read 自动解码）",
              (r.getheader("Transfer-Encoding") or "").lower() == "chunked",
              f"te={r.getheader('Transfer-Encoding')!r}")

        # 静音心跳保活：无声也要有数据（3 秒至少 2 块，0.5s 心跳一块）
        block = 960 * ch_i * 2 if ch_i else 3840
        got = total = misaligned = 0
        t_end = time.time() + 3
        while time.time() < t_end:
            try:
                data = r.read(block)
            except socket.timeout:
                break
            except Exception:
                break
            if not data:
                break
            got += 1
            total += len(data)
            if ch_i and len(data) % (ch_i * 2) != 0:
                misaligned += 1
        check("★ 静音时也必须持续有数据（心跳保活，客户端 read 不许卡死）",
              got >= 2, f"blocks={got} bytes={total}")
        check("★ 每个 PCM 块必须是 ch*2 的整数倍（帧对齐）",
              misaligned == 0, f"错帧块={misaligned}/{got}")
        c.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    return finish()


def finish():
    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
