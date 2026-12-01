# -*- coding: utf-8 -*-
"""故障注入客户端（配合 agent 的 /fault 端点）。

用法：
  python tools/_inject_fault.py ringbuf 8   # 注入 8 秒 ring buffer 故障
  python tools/_inject_fault.py graberr 8
  python tools/_inject_fault.py off
"""
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:27610"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

kind = sys.argv[1] if len(sys.argv) > 1 else "off"
sec = sys.argv[2] if len(sys.argv) > 2 else "0"

url = f"{BASE}/fault?kind={kind}&sec={sec}"
try:
    r = OPENER.open(url, timeout=8)
    print(r.read().decode("utf-8", "ignore"))
except Exception as e:
    print(f"注入失败: {type(e).__name__}: {e}")
    sys.exit(1)