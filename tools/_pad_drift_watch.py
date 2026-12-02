import ctypes
import json
import sys
import time
import urllib.request

try:
    x = ctypes.WinDLL('xinput1_4.dll')
except Exception:
    x = None


class XIS(ctypes.Structure):
    _fields_ = [('dwPacketNumber', ctypes.c_uint32), ('Gamepad', ctypes.c_byte * 12)]


def slots():
    if x is None:
        return '?'
    occ = []
    for i in range(4):
        st = XIS()
        if x.XInputGetState(i, ctypes.byref(st)) == 0:
            occ.append(i)
    return occ


def status():
    try:
        d = json.loads(urllib.request.urlopen(
            'http://127.0.0.1:27610/status', timeout=2).read().decode())
        p = d.get('pad', {})
        return f"player={p.get('player')} slot={p.get('slot')} avail={p.get('available')}"
    except Exception as e:
        return f"/status失败 {type(e).__name__}"


for t in range(10, 100, 10):
    time.sleep(10)
    print(f"T+{t}s 槽位={slots()}  {status()}", flush=True)
