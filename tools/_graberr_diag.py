# -*- coding: utf-8 -*-
"""定位：注入 graberr 期间画面为何仍在变化。"""
import hashlib, json, subprocess, sys, time, urllib.request
BASE="http://127.0.0.1:27610"
OP=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def perf():
    try: return json.loads(OP.open(f"{BASE}/perf",timeout=6).read().decode("utf-8","ignore"))
    except Exception as e: return {"_err":str(e)}
def pull(sec):
    hs=[]; t=time.time()+sec
    try: r=OP.open(f"{BASE}/stream?fps=30&scale=0.35",timeout=sec+6)
    except Exception: return hs
    buf=b""
    while time.time()<t:
        try: c=r.read(65536)
        except Exception: break
        if not c: break
        buf+=c
        while True:
            i=buf.find(b"\xff\xd8\xff")
            if i<0: break
            j=buf.find(b"\xff\xd9",i)
            if j<0: break
            j+=2; hs.append(hashlib.md5(buf[i:j]).hexdigest()[:8]); buf=buf[j:]
    return hs
anim=subprocess.Popen(["./.venv/Scripts/python.exe","tools/_animate.py"],
                      stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
time.sleep(1.5)
ag=subprocess.Popen(["./.venv/Scripts/python.exe","-c",
  "import sys; sys.path.insert(0,'.'); sys.argv=['agent','--port','27610','--fps','30','--active-fps','60']; from agent.agent import main; main()"],
  stdout=open("build/_diag.log","w",encoding="utf-8"),stderr=subprocess.STDOUT,cwd=".")
time.sleep(7)
print("baseline:", len(pull(4)), "帧", perf().get("seq"))
OP.open(f"{BASE}/fault?kind=graberr&sec=20",timeout=8).read()
print("\n注入 graberr 20 秒，逐 2 秒观测：")
for k in range(9):
    p1=perf(); hs=pull(2); p2=perf()
    print(f"  t+{k*2:>2}s 帧={len(hs):>3} 唯一={len(set(hs)):>3} "
          f"seq {p1.get('seq')}->{p2.get('seq')} "
          f"grab_err={p2.get('grab_err')} backend={p2.get('backend')} fault={p2.get('fault')} "
          f"rebuild={p2.get('rebuild')} frame_age={p2.get('frame_age_s')}")
OP.open(f"{BASE}/fault?kind=off&sec=0",timeout=8).read()
anim.terminate(); ag.terminate()
