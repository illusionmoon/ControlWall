# 一次性：局域网被控端普查（发现 JW28VG0 到底什么状态）
import http.client
import json
import socket
import subprocess
import sys
import time

sys.path.insert(0, ".")

# 1) UDP 27611 广播发现
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
sock.bind(("0.0.0.0", 0))
sock.settimeout(2.0)
found = {}
t0 = time.time()
for rnd in range(3):
    try:
        sock.sendto(b"CAMERAWALL_DISCOVER", ("255.255.255.255", 27611))
    except Exception as e:
        print("sendto err:", e)
    dl = time.time() + 1.2
    while time.time() < dl:
        try:
            data, addr = sock.recvfrom(2048)
        except socket.timeout:
            break
        try:
            d = json.loads(data.decode("utf-8", "replace"))
        except Exception:
            continue
        key = (d.get("name"), addr[0])
        found[key] = d
sock.close()
print("=== UDP 发现到的被控端 ===")
for (name, ip), d in sorted(found.items()):
    print(f"  {name} @ {ip}:{d.get('port', 27610)} "
          f"build={d.get('build', '?')} exe={d.get('exe', '?')}")

# 2) 对每个发现到的 + hosts.json 里的，逐个验 /status 和 /stream
targets = {}
for (name, ip), d in found.items():
    targets[(name, ip, d.get("port", 27610))] = 1
try:
    hosts = json.load(open("CameraWall-hosts.json", encoding="utf-8"))
    for h in hosts:
        targets.setdefault((h.get("name"), h.get("ip"), h.get("port", 27610)), 1)
except Exception:
    pass

print("\n=== 逐个探测 /status + /stream ===")
for (name, ip, port) in sorted(targets, key=lambda t: str(t[0])):
    line = [f"{name} @ {ip}:{port}"]
    try:
        c = http.client.HTTPConnection(ip, port, timeout=4)
        c.request("GET", "/status")
        r = c.getresponse()
        body = r.read(400)
        c.close()
        d = json.loads(body.decode("utf-8", "replace"))
        line.append(f"status=200 build={d.get('build')} exe={d.get('exe')} "
                    f"screen={d.get('screen')}")
    except Exception as e:
        line.append(f"status=ERR {type(e).__name__}: {e}")
        print(" | ".join(line))
        continue
    # /stream JPEG 探一下（真拉 2 字节看首帧速度）
    try:
        t1 = time.time()
        c = http.client.HTTPConnection(ip, port, timeout=6)
        c.request("GET", "/stream?fps=10")
        r = c.getresponse()
        chunk = r.read(2)
        took = time.time() - t1
        ct = r.getheader("Content-Type") or ""
        c.close()
        line.append(f"stream={r.status} ct={ct[:40]} first2b={len(chunk)} "
                    f"took={took:.2f}s")
    except Exception as e:
        line.append(f"stream=ERR {type(e).__name__}: {e}")
    print(" | ".join(line))
print("\ndone")
