"""_commit_patrol —— 局域网被控端提交内存巡检（2026-11-12）。

用途：全量排查「ControlWallHost 泄漏 33GB 提交内存」是否复发 / 谁还没换新版。
      读 CameraWall-hosts.json 里登记的机器，逐个 GET /status 取
      commit_mb / commit_warn / build，一眼看出旧版与异常增长。

用法（项目 .venv，NO_PROXY=* 必带，否则 127.0.0.1 被系统代理劫到 502）：
  NO_PROXY="*" .venv/Scripts/python.exe tools/_commit_patrol.py

判读：
  commit_mb 缺失      → 那台还是旧 exe，没有监控字段，必须升级
  commit_mb > 2048    → commit_warn=True，泄漏中，立即结束该进程再换新版
  commit_mb 1024~2048 → 偏高（可能开了多路原画），观察是否持续上涨
  commit_mb < 1024    → 正常
退出码：有任何机器缺失字段或 commit_warn=True 时返回 1。
"""
import http.client
import json
import os
import sys

# ⛔ 系统代理会劫 127.0.0.1 → 502，判据/巡检必须先清
for k in list(os.environ):
    if k.lower() in ("http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)
os.environ["NO_PROXY"] = "*"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOSTS = os.path.join(ROOT, "CameraWall-hosts.json")

WARN_MB = 2048.0


def probe(ip, port, timeout=3):
    c = http.client.HTTPConnection(ip, port, timeout=timeout)
    try:
        c.request("GET", "/status")
        r = c.getresponse()
        if r.status != 200:
            return None, f"HTTP {r.status}"
        return json.loads(r.read().decode("utf-8", "replace")), ""
    finally:
        c.close()


def main():
    try:
        with open(HOSTS, encoding="utf-8") as f:
            hosts = json.load(f)
    except Exception as e:
        print(f"读 hosts.json 失败：{e}")
        return 2
    if not isinstance(hosts, list):
        hosts = hosts.get("hosts", [])

    print(f"{'名称':<10} {'地址':<22} {'build':<16} {'commit_mb':>10}  状态")
    print("-" * 78)
    bad = 0
    for h in hosts:
        name = str(h.get("name", "?"))[:10]
        ip = str(h.get("ip", ""))
        port = int(h.get("port", 27610) or 27610)
        addr = f"{ip}:{port}"
        if not ip:
            print(f"{name:<10} {addr:<22} {'-':<16} {'-':>10}  跳过（无 IP）")
            continue
        try:
            st, err = probe(ip, port)
        except Exception as e:
            print(f"{name:<10} {addr:<22} {'-':<16} {'-':>10}  离线/被防火墙拦：{type(e).__name__}")
            continue
        if st is None:
            print(f"{name:<10} {addr:<22} {'-':<16} {'-':>10}  {err}")
            continue
        build = str(st.get("build", "?"))[:16]
        if "commit_mb" not in st:
            print(f"{name:<10} {addr:<22} {build:<16} {'缺失':>10}  ⚠ 旧版 exe，请升级")
            bad += 1
            continue
        mb = st.get("commit_mb")
        warn = bool(st.get("commit_warn"))
        if not isinstance(mb, (int, float)) or mb < 0:
            status = "⚠ 字段不可用（假开关）"
            bad += 1
        elif warn or mb > WARN_MB:
            status = "⚠ 泄漏中：结束进程 + 换新版"
            bad += 1
        elif mb > 1024:
            status = "偏高，观察是否持续上涨"
        else:
            status = "正常"
        print(f"{name:<10} {addr:<22} {build:<16} {mb:>10.1f}  {status}")

    print("-" * 78)
    print(f"异常/待升级机器数 = {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
