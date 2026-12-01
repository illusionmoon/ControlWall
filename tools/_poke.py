# -*- coding: utf-8 -*-
"""持续给被控端制造画面变化（移动光标），供帧率测试用。

用法：python tools/_poke.py [base] [秒数]
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
    import os
    os.environ.pop(_k, None)
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

BASE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:27610"
SECS = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0

end = time.time() + SECS
i = 0
while time.time() < end:
    i += 1
    x = 0.30 + 0.40 * ((i % 60) / 60.0)
    y = 0.30 + 0.30 * ((i % 37) / 37.0)
    try:
        req = urllib.request.Request(
            f"http://{BASE}/input",
            data=json.dumps({"op": "move", "x": x, "y": y}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=2).read()
    except Exception:
        pass
    time.sleep(0.02)
print("poke done")
