# -*- coding: utf-8 -*-
"""新端点集成测试：/config /clipboard /file /audio（要求本机 agent 已启动）。

用 winsound.Beep 在 /audio 采集期间自造声音。
"""
import json
import os
import sys
import threading
import time
import urllib.request

for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    os.environ.pop(k, None)
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"
URL = f"http://{BASE}"
ok_n = 0
fail = []


def check(name, cond, detail=""):
    global ok_n
    print(f"  {'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if cond:
        ok_n += 1
    else:
        fail.append(name)


def post(path, obj=None, data=None, ctype="application/json"):
    body = data if data is not None else json.dumps(obj or {}).encode()
    req = urllib.request.Request(URL + path, data=body,
                                 headers={"Content-Type": ctype})
    r = urllib.request.urlopen(req, timeout=5)
    return r.status, r.read()


def get(path, timeout=5):
    r = urllib.request.urlopen(URL + path, timeout=timeout)
    return r.status, r.read(), dict(r.headers)


print("[1] /config 画质实时切换")
st, body = post("/config", {"quality": 90})
check("POST /config", st == 200)
st, body, _ = get("/config")
cfg = json.loads(body)
check("quality=90 已生效", cfg.get("quality") == 90, str(cfg))
post("/config", {"quality": 85})
st, body, _ = get("/config")
check("改回 85", json.loads(body).get("quality") == 85)

print("[2] /clipboard 双向")
text = f"剪贴板测试 hello {int(time.time())}"
st, body = post("/clipboard", {"text": text})
check("POST /clipboard", st == 200)
st, body, _ = get("/clipboard")
check("GET 读回一致", json.loads(body).get("text") == text)

print("[3] /file 上传到被控端桌面")
payload = os.urandom(256 * 1024)      # 256KB 随机
name = f"camerawall_test_{int(time.time())}.bin"
st, body = post(f"/file?name={name}", data=payload, ctype="application/octet-stream")
info = json.loads(body)
check("POST /file", st == 200 and info.get("ok"), info.get("path", ""))
p = info.get("path", "")
if p and os.path.exists(p):
    with open(p, "rb") as f:
        same = f.read() == payload
    check("落盘内容一致", same, p)
    os.remove(p)
    print(f"  （已清理测试文件 {p}）")
else:
    check("落盘内容一致", False, "文件不存在")

print("[4] /audio 声音流（采集期间用 Beep 自造声音）")


def beep():
    time.sleep(0.8)
    try:
        import winsound
        for f in (880, 1175, 988):
            winsound.Beep(f, 350)
    except Exception:
        pass


threading.Thread(target=beep, daemon=True).start()
r = urllib.request.urlopen(URL + "/audio", timeout=10)
rate = r.headers.get("X-Sample-Rate")
ch = r.headers.get("X-Channels")
total = 0
peak = 0
t0 = time.time()
while time.time() - t0 < 3.5:
    b = r.read(960 * int(ch or 2) * 2)
    if not b:
        break
    total += len(b)
    # 全程统计峰值：Beep 只响 0.8s~2.0s，只看最后一段会漏（踩过）
    for i in range(0, len(b) - 1, 16):
        v = abs(int.from_bytes(b[i:i + 2], "little", signed=True))
        if v > peak:
            peak = v
r.close()
check("X-Sample-Rate/X-Channels", bool(rate) and bool(ch), f"{rate}Hz x{ch}")
check("收到 PCM 数据", total > 100000, f"{total}B / 3.5s")
check("采到真实声音（峰值>1000）", peak > 1000, f"peak={peak}")

print(f"\n结果：{ok_n} 项通过 / {len(fail)} 项失败"
      + ("" if not fail else f"  失败：{fail}"))
sys.exit(1 if fail else 0)
