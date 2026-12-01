# -*- coding: utf-8 -*-
"""真机端到端耐久测试：抓「用户报的画面全卡」到底会不会再发生。

跑法：起真 agent（子进程），客户端反复拉流并**逐帧比对内容哈希**，
静默期 / 活动期交替 3 分钟。任何一次「内容冻结」立即判定失败。

判据（2026-10-06 现场教训）：只看字节数和帧数会误判为健康 ——
必须比对每帧内容哈希，唯一内容数接近 1 就是冻结。
"""
import hashlib
import re
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, ".")

PY = "./.venv/Scripts/python.exe"
PORT = 27610
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DURATION = int(sys.argv[1]) if len(sys.argv) > 1 else 180

print("=" * 70)
print(f"真机端到端耐久测试：{DURATION} 秒（静默/活动交替）")
print("=" * 70)

agent = subprocess.Popen(
    [PY, "-c",
     "import sys; sys.path.insert(0,'.'); "
     "sys.argv=['agent','--port','27610','--fps','30','--active-fps','60']; "
     "from agent.agent import main; main()"],
    stdout=open("build/_durability_agent.log", "w", encoding="utf-8"),
    stderr=subprocess.STDOUT,
    cwd=".",
)
print(f"agent pid={agent.pid}")
time.sleep(7)


def perf():
    try:
        return json_loads(OPENER.open(f"{BASE}/perf", timeout=5).read())
    except Exception as e:
        return {"_err": str(e)}


def json_loads(b):
    import json
    return json.loads(b.decode("utf-8", "ignore"))


def pull(seconds, fps=30, scale=0.35):
    """拉流并返回帧哈希列表。"""
    hs = []
    t_end = time.time() + seconds
    try:
        r = OPENER.open(f"{BASE}/stream?fps={fps}&scale={scale}", timeout=seconds + 5)
    except Exception:
        return hs
    buf = b""
    while time.time() < t_end:
        try:
            chunk = r.read(65536)
        except Exception:
            break
        if not chunk:
            break
        buf += chunk
        while True:
            i = buf.find(b"\xff\xd8\xff")
            if i < 0:
                break
            j = buf.find(b"\xff\xd9", i)
            if j < 0:
                break
            j += 2
            hs.append(hashlib.md5(buf[i:j]).hexdigest()[:8])
            buf = buf[j:]
    try:
        r.close()
    except Exception:
        pass
    return hs


# 让画面有真实变化（静止桌面 dxcam 会返回 None，测不出问题）
anim = subprocess.Popen([PY, "tools/_animate.py"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(2)

print(f"\n{'轮次':<5}{'场景':<10}{'帧数':<8}{'唯一内容':<10}"
      f"{'变化率':<9}{'backend':<10}判定")
print("-" * 70)

results = []
rounds = max(6, DURATION // 20)
per = max(8, DURATION // rounds)
for r in range(rounds):
    # 活动期与静默期交替：活动=有动画(必须一直有新帧)
    #                      静默=关掉动画(静止时 None 是正常的，不能误判)
    active = (r % 2 == 0)
    tag = "活动" if active else "静默"
    if not active:
        anim.terminate()
        try:
            anim.wait(timeout=5)
        except Exception:
            anim.kill()
    hs = pull(per)
    p = perf()
    n = len(hs)
    u = len(set(hs))
    ratio = u / n if n else 0
    # 判定标准：活动期内容变化率必须高；静默期允许低（屏幕真没动）
    if active:
        ok = n > 0 and ratio >= 0.15
    else:
        ok = n > 0 and ratio >= 0.02
    results.append((tag, ok, n, u, ratio, p))
    print(f"{r + 1:<5}{tag:<10}{n:<8}{u:<10}{ratio * 100:>5.0f}%  "
          f"{str(p.get('backend', '?')):<10}{'✔' if ok else '✘ 不健康'}")
    if not active:
        anim = subprocess.Popen([PY, "tools/_animate.py"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        time.sleep(1.5)

p = perf()
print("\n最终 /perf：")
for k in ("frames", "backend", "frame_age_s", "tick", "grab_none", "grab_err",
          "rebuild", "recov", "ringbuf", "seq"):
    print(f"  {k:<14}{p.get(k, '(缺)')}")

bad = [x for x in results if not x[1]]
print("\n" + "=" * 70)
print(f"结果：{len(results) - len(bad)}/{len(results)} 轮健康")
if bad:
    for tag, _, n, u, ratio, _ in bad:
        print(f"  ✘ {tag} 期：帧数={n} 唯一内容={u} 变化率={ratio * 100:.0f}%")
if p.get("ringbuf") == 1:
    print("  ✘✘ ring buffer 模式 = 1（画面必然冻结！）")
if int(p.get("rebuild", 0) or 0) > 0:
    print(f"  ⚠ 期间发生过 {p['rebuild']} 次重建（已自愈）")
print("=" * 70)

try:
    anim.terminate()
except Exception:
    pass
agent.terminate()
sys.exit(1 if bad or p.get("ringbuf") == 1 else 0)