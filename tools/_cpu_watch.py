"""零干扰长时监控：对运行中的 ControlWallHostQuiet 每 60s 记一次账。

用途：回应「运行久了占用爬起来」——是慢泄漏还是场景性波动，用数据说话。
⛔ 铁律：只做 psutil 采样 + GET /perf，绝不 dxcam.create()（会踢掉真被控端的
DXGI 会话，制造画面冻结——今天用户报的"看不到画面"一半是我们自己的探针干的）。

用法：python _cpu_watch.py [pid] [minutes] [outfile]
"""
import json
import os
import sys
import time
import urllib.request

import psutil

PID = int(sys.argv[1]) if len(sys.argv) > 1 else None
MINUTES = float(sys.argv[2]) if len(sys.argv) > 2 else 60
OUT = sys.argv[3] if len(sys.argv) > 3 else os.path.join(
    os.path.dirname(__file__), "_cpu_watch.csv")


def find_pid():
    ps = [p for p in psutil.process_iter(["name"])
          if p.info["name"] == "ControlWallHostQuiet.exe"]
    if not ps:
        return None
    return max(ps, key=lambda p: p.memory_info().rss).pid  # 真身 = RSS 最大


def perf():
    try:
        with urllib.request.urlopen("http://127.0.0.1:27610/perf",
                                    timeout=3) as r:
            return json.loads(r.read())
    except Exception:
        return {}


def main():
    pid = PID or find_pid()
    if not pid:
        print("no ControlWallHostQuiet.exe found")
        return
    p = psutil.Process(pid)
    p.cpu_percent(None)                     # 首次调用是基准
    print(f"watching pid={pid} for {MINUTES}min -> {OUT}", flush=True)
    t_end = time.time() + MINUTES * 60
    new = not os.path.exists(OUT)
    while time.time() < t_end:
        time.sleep(60)
        try:
            cpu1 = p.cpu_percent(0.0)       # 距上次调用的百分比（单核口径）
        except psutil.NoSuchProcess:
            print("process gone", flush=True)
            return
        try:
            nthreads = p.num_threads()
            rss = p.memory_info().rss // 1048576
            handles = p.num_handles()
        except psutil.NoSuchProcess:
            return
        d = perf()
        # ⛔ psutil cpu_percent 返回"单核百分比"（100=1个核），全机% = 值/核数。
        #    今天已在 _cpu_probe/_cpu_iso 连犯两次同款换算错，这里注释钉死。
        row = (f"{time.strftime('%H:%M:%S')},{cpu1:.1f},{cpu1 / 12:.1f},"
               f"{nthreads},{rss},{handles},{d.get('lap_ms', 0):.0f},"
               f"{d.get('stream_clients', '?')},{d.get('grab_none', '?')},"
               f"{d.get('frames', '?')},{d.get('rebuild', '?')},"
               f"{d.get('recov', '?')},{d.get('backend', '?')}")
        with open(OUT, "a", encoding="utf-8") as f:
            if new:
                f.write("time,cpu_core%,cpu_machine%,threads,rssMB,handles,"
                        "lap_ms,clients,grab_none,frames,rebuild,recov,backend\n")
                new = False
            f.write(row + "\n")
        print(row, flush=True)


if __name__ == "__main__":
    main()
