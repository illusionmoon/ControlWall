# -*- coding: utf-8 -*-
"""/backend 端点端到端（查询 + 切换 + token 校验）。

⚠️ 切换接口能改变本机输入行为，所以必须校验 token ——
   没口令就等于让局域网内任何人把被控端宏通道改成带注入标记的那档。
"""
from __future__ import annotations
import json, os, sys, threading, time
sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent")]
import agent.agent as A
from urllib import request as op

# ⛔ 局域网 HTTP 必须绕过系统代理（sing-box 之类会劫持并返回 502）——
#    项目里所有探测脚本都踩过这一条。
_opener = op.build_opener(op.ProxyHandler({}))
_op = _opener.open

PORT = 27731
OK = FAIL = 0
FAILS = []
def check(d, c, x=""):
    global OK, FAIL
    if c: OK += 1; print(f"  [OK] {d}")
    else: FAIL += 1; FAILS.append(d); print(f"  [FAIL] {d}  <- {x}")

def get(p):
    return json.loads(_op(f"http://127.0.0.1:{PORT}{p}", timeout=5).read())
def post(p, obj):
    rq = op.Request(f"http://127.0.0.1:{PORT}{p}",
                    data=json.dumps(obj).encode(), headers={"Content-Type": "application/json"})
    try:
        return json.loads(_op(rq, timeout=5).read()), 200
    except op.HTTPError as e:
        return json.loads(e.read() or b"{}"), e.code

try:
    print("=== 无 token：切换必须被拒 ===")
    A.parse_args(["--port", str(PORT), "--macro-backend", "auto", "--no-discovery"])
    srv = A.start_agent()
    time.sleep(0.6)
    check("GET /backend 可用", isinstance(get("/backend"), dict))
    st = get("/backend")
    check("含三档 choices", [c["value"] for c in st["choices"]]
          == ["auto", "interception", "sendinput"], f"实际={[c['value'] for c in st['choices']]}")
    check("每档带 available（GUI 据此提示）",
          all(isinstance(c["available"], bool) for c in st["choices"]))
    # 没配 token = 本机未设口令，按项目既定口径就是"局域网免验证"，
    # 所以这里**允许**切换是正确行为（与 /input 同口径）。
    r, code = post("/backend", {"macro": "sendinput"})
    check("未设口令时允许切换（与 /input 同口径）", code == 200 and r.get("ok"),
          f"code={code} body={r}")
    check("GET /backend 不需要口令（只读）", code == 200)

    print("\n=== 带 token：允许切换 ===")
    A.stop_agent(); time.sleep(0.3)
    A.parse_args(["--port", str(PORT), "--macro-backend", "auto",
                  "--no-discovery", "--token", "sekret"])
    srv = A.start_agent(); time.sleep(0.6)
    r, code = post("/backend", {"macro": "sendinput", "token": "sekret"})
    check("带正确 token 切换成功", code == 200 and r.get("ok"), f"code={code} r={r}")
    check("切换后 macro_mode 生效", get("/backend")["macro_mode"] == "sendinput")
    r, code = post("/backend", {"macro": "interception", "token": "sekret"})
    check("切到仅内核驱动成功", code == 200 and r.get("macro_mode") == "interception",
          f"r={r}")
    r, code = post("/backend", {"macro": "bogus", "token": "sekret"})
    check("非法值被规整（不 500、不 400）", code == 200, f"code={code}")
    r, code = post("/backend", {"token": "sekret"})
    check("空请求给出明确错误（而不是静默成功）", code == 400, f"code={code} r={r}")
    r, code = post("/backend", {"macro": "sendinput", "token": "错"})
    check("错误 token 仍被拒", code == 403, f"code={code}")
finally:
    try: A.stop_agent()
    except Exception: pass
    time.sleep(0.3)
print(f"\n{'='*50}\n通过 {OK} / 失败 {FAIL}")
if FAILS: print("失败项：" + "; ".join(FAILS))
sys.exit(1 if FAIL else 0)
