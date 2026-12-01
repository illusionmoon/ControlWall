# -*- coding: utf-8 -*-
"""决定性实验：
  A) 屏幕有真实像素变化时（tkinter 时钟 30fps 重绘），控制窗档能拿到多少 fps？
  B) scan() 发现一个已在线被控端要多久？（用户报"墙反应非常慢"）
"""
import json
import subprocess
import sys
import threading
import time
import urllib.request

BASE = "http://127.0.0.1:27610"
sys.path.insert(0, ".")


def clock_window(stop: threading.Event):
    """30fps 重绘的置顶小窗 —— 制造**真实像素变化**。"""
    import tkinter as tk
    root = tk.Tk()
    root.attributes("-topmost", True)
    root.geometry("+80+80")
    lab = tk.Label(root, text="", font=("Consolas", 48))
    lab.pack()
    i = [0]

    def tick():
        if stop.is_set():
            root.destroy()
            return
        i[0] += 1
        lab.config(text=f"{i[0]:08d}")
        lab.after(33, tick)

    tick()
    root.mainloop()


def pull_stream(path: str, seconds: float, result: dict):
    try:
        u = urllib.request.urlopen(f"{BASE}{path}", timeout=10)
        n = total = 0
        start = time.time()
        while time.time() - start < seconds:
            chunk = u.read(65536)
            if not chunk:
                break
            total += len(chunk)
            n += chunk.count(b"\xff\xd8\xff")
        result["fps"] = n / seconds
        result["kbps"] = total / seconds / 1024
        result["per_frame"] = total / max(1, n) / 1024
        try:
            u.close()
        except Exception:
            pass
    except Exception as e:
        result["err"] = str(e)


def main() -> None:
    # ---- A：真实变化下的流 ----
    stop = threading.Event()
    th = threading.Thread(target=clock_window, args=(stop,), daemon=True)
    th.start()
    time.sleep(1.5)

    for label, path in [("fps=60 全尺寸", "/stream?fps=60"),
                        ("fps=15 scale=0.35", "/stream?fps=15&scale=0.35")]:
        res = {}
        t = threading.Thread(target=pull_stream, args=(path, 6.0, res))
        t.start(); t.join()
        print(f"[变化中 {label}] {res.get('fps', 0):.1f} fps, "
              f"{res.get('kbps', 0):.0f} KB/s, 每帧 {res.get('per_frame', 0):.0f} KB"
              + (f"  ERR: {res['err']}" if "err" in res else ""))
    stop.set()
    time.sleep(0.5)

    # ---- B：扫描耗时 ----
    from gui.scan import scan
    t0 = time.time()
    first = [None]

    def prog(done, total):
        if first[0] is None and done > 0:
            first[0] = time.time()

    found = scan(progress=prog)
    el = time.time() - t0
    ours = [d for d in found if d.get("port") == 27610]
    print(f"扫描总耗时 {el:.2f}s，发现 {len(found)} 台，其中本机被控端 "
          f"{len(ours)} 台：{[d.get('ip') + ':' + str(d.get('port')) + '/' + d.get('via', '?') for d in ours]}")


if __name__ == "__main__":
    main()
