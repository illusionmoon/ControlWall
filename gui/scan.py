# -*- coding: utf-8 -*-
"""局域网扫描 —— 主控端「找机器」侧（对应被控端 agent/discovery.py 的 Beacon）。

两条腿并行，谁先回来用谁：

  A. UDP 广播（同网段，通常 <1s 就有回包）
     往每个网卡的广播地址 + 255.255.255.255 发 b"CW-DISCOVER1\\n<token>"，
     被控端单播回自己的名字/端口。

  B. TCP 并发探测（跨网段、或广播被防火墙/路由器挡掉时的兜底）
     对本机所在子网的每个 IP 连一次 27610，通就 GET /info 拿主机名。
     短超时 + 大并发，扫一个 /24 大约 2~4 秒。

零第三方依赖（只用 stdlib），打包不会带额外 DLL。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

DISCOVERY_PORT = 27611
MAGIC = b"CW-DISCOVER1"
DEFAULT_AGENT_PORT = 27610
MAX_HOSTS = 1024          # 单次最多探测多少个 IP（/16 大网会被收敛到 /24）


# ------------------------------------------------------- 虚拟网卡（必须剔除）
# ⛔ 真故障：v2rayN 的 TUN 网卡（"未知适配器 singbox_tun"，172.18.0.1/30）
# 会在本机网段列表里出现一个 /30。墙按「每个网卡的子网都扫一遍」去扫它时，
# TCP 连 172.18.0.2:27610 会被 TUN 的用户态协议栈**假接受**（握手成功、
# 数据永不到）→ 每次扫描都白等一个超时，v2ray 日志刷
# "outbound/direct dial 172.18.0.2:27610 i/o timeout"。
# 所以扫描/广播必须跳过虚拟网卡。真实网卡（VirtIO / Red Hat 等）不在名单里。
VIRTUAL_ADAPTER_PAT = re.compile(
    r"(sing-?box|singbox|wintun|tap-win|tap-windows|tun-?tap|"
    r"wsl|hyper-v|docker|vethernet|virtualbox|vmware|zerotier|tailscale|"
    r"openvpn|wireguard|hamachi|radmin|npcap|loopback|bluetooth|vpn)",
    re.I,
)


def _allow_virtual_adapters() -> bool:
    """逃生开关：确实要扫虚拟网卡时设 CW_INCLUDE_VIRTUAL_ADAPTERS=1。"""
    return str(os.environ.get("CW_INCLUDE_VIRTUAL_ADAPTERS", "")).strip().lower() in (
        "1", "true", "yes", "on")


def _looks_virtual_adapter(name: str) -> bool:
    return bool(name) and bool(VIRTUAL_ADAPTER_PAT.search(name))


# ---------------------------------------------------------------- 本地网段
def _ip_to_int(s: str) -> int:
    try:
        a, b, c, d = (int(x) for x in s.split("."))
        return (a << 24) | (b << 16) | (c << 8) | d
    except Exception:
        return 0


def _int_to_ip(n: int) -> str:
    return f"{(n >> 24) & 255}.{(n >> 16) & 255}.{(n >> 8) & 255}.{n & 255}"


def _parse_ipconfig(text: str) -> tuple[list[tuple[int, int, int]],
                                        list[tuple[int, int, int]]]:
    """解析 ipconfig 文本 → (普通网卡网段, 虚拟网卡网段)，元素 (网络号, 掩码, 本机IP)。

    单独抽出来是为了能拿固定文本做测试（真实机器上不一定装了 TUN，
    但判据必须能在任何机器上都跑得出来）。中英文 Windows 都能匹配。
    """
    nets: list[tuple[int, int, int]] = []
    virt_nets: list[tuple[int, int, int]] = []
    last_ip = ""
    virt = False          # 当前网卡标题是否命中虚拟网卡关键字
    allow_virt = _allow_virtual_adapters()
    for line in (text or "").splitlines():
        if line and not line[:1].isspace() and line.rstrip().endswith(":") \
                and re.search(r"(适配器|adapter)", line, re.I):
            virt = (not allow_virt) and _looks_virtual_adapter(line)
            last_ip = ""
            continue
        m = re.search(r"IPv4[^:]*:\s*([\d.]+)", line)          # IPv4 地址 / IPv4 Address
        if m:
            last_ip = m.group(1)
            continue
        m = re.search(r"(?:Subnet Mask|子网掩码)[^:]*:\s*([\d.]+)", line)
        if m and last_ip:
            ip_i, mask_i = _ip_to_int(last_ip), _ip_to_int(m.group(1))
            if mask_i and ip_i:
                (virt_nets if virt else nets).append((ip_i & mask_i, mask_i, ip_i))
            last_ip = ""
    return nets, virt_nets


def local_networks(include_virtual: bool = False) -> list[tuple[int, int, int]]:
    """本机各网卡的 (网络号, 掩码, 本机IP)，已剔除回环 / APIPA(169.254)。

    解析 ipconfig：中英文 Windows 都能匹配。解析不出来时退回「本机 IP 所在 /24」。

    ⛔ 已剔除虚拟网卡（singbox_tun / Wintun / TAP / WSL / Hyper-V / Docker /
    VPN …）—— 见 VIRTUAL_ADAPTER_PAT。只有「全被滤光」时才退回不过滤的结果。

    include_virtual=True 时**连同虚拟网卡一起返回**：那是给「这是不是我自己」
    用的（旧版被控端可能把 TUN 的 172.18.0.1 报出来，认自己必须宽松；
    而「扫哪些网段 / 往哪广播」必须严格，默认 False）。
    """
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = (out.stdout or b"").decode("gbk", "ignore") + \
               (out.stdout or b"").decode("utf-8", "ignore")
    except Exception:
        text = ""
    nets, virt_nets = _parse_ipconfig(text)

    # 兜底（ipconfig 解析失败 / 非 Windows）
    # ⚠ 这条兜底在开了 TUN 的机器上会拿到 TUN 地址（默认路由是 TUN），
    #   所以只在「ipconfig 一张卡都没解析出来」时才用，属于最后手段。
    if not nets and not virt_nets:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect(("8.8.8.8", 80))
            ip_i = _ip_to_int(s.getsockname()[0])
            s.close()
            nets.append((ip_i & 0xFFFFFF00, 0xFFFFFF00, ip_i))
        except Exception:
            pass
    if not nets and virt_nets:
        nets = list(virt_nets)          # 全被过滤掉了 → 宁可错也别扫不到

    cleaned = []
    seen: set[tuple[int, int, int]] = set()
    for net, mask, ip_i in (nets + virt_nets if include_virtual else nets):
        if (net, mask, ip_i) in seen:
            continue
        seen.add((net, mask, ip_i))
        if (ip_i >> 24) == 127:
            continue                                   # 回环
        if (ip_i >> 16) == 0xA9FE:
            continue                                   # 169.254.x APIPA
        cleaned.append((net, mask, ip_i))
    return cleaned


def candidate_ips() -> list[str]:
    """要探测的 IP 列表（去重、不含网络号与广播号）。"""
    ips: list[str] = []
    for net, mask, ip_i in local_networks():
        if ((~mask) & 0xFFFFFFFF) + 1 > MAX_HOSTS:
            # 网段太大（/8、/16）：只扫本机所在 /24，别把整个企业网扫穿
            mask = 0xFFFFFF00
            net = ip_i & mask
        for i in range(1, min((~mask) & 0xFFFFFFFF, MAX_HOSTS)):
            ip = net + i
            if (ip & mask) == 0 or (~ip & mask) == 0:
                continue                      # 网络号 / 广播号
            s = _int_to_ip(ip)
            if s.startswith("127.") or s.startswith("169.254."):
                continue
            if s not in ips:
                ips.append(s)
    return ips


def local_ips() -> list[str]:
    """本机所有 IPv4（**含虚拟网卡**，供「这是不是我自己」判定用）。

    ⛔ 这里刻意用宽松口径：旧版被控端可能把 TUN 的 172.18.0.1 报出来，
    如果认自己时把它排除，墙就会把自己当成一台新机器加进来 → 又回到
    「永远连接中」。扫哪些网段（local_networks 默认口径）才是严格的。
    """
    try:
        return [_int_to_ip(ip) for _, _, ip in local_networks(include_virtual=True)]
    except Exception:
        return []


def virtual_only_ips() -> set[str]:
    """本机**只属于虚拟网卡**的地址（严格列表里没有的那些）。

    例：开了 TUN 时返回 {"172.18.0.1"}。这些地址对其他机器一律不可达。
    「全被滤光 → 退回虚拟网卡」的兜底情况下这里返回空集（不误杀）。
    """
    try:
        strict = {_int_to_ip(ip) for _, _, ip in local_networks()}
        loose = {_int_to_ip(ip) for _, _, ip in local_networks(include_virtual=True)}
        return loose - strict
    except Exception:
        return set()


def virtual_only_subnets() -> list[tuple[int, int]]:
    """本机**只属于虚拟网卡**的网段 [(网络号, 掩码)]（如 TUN 的 172.18.0.0/30）。"""
    try:
        strict = {(net, mask) for net, mask, _ in local_networks()}
        return [(net, mask) for net, mask, _ in local_networks(include_virtual=True)
                if (net, mask) not in strict]
    except Exception:
        return []


def is_virtual_only_addr(ip: str) -> bool:
    """某个已保存的被控端地址，是不是落在**本机虚拟网卡**网段里。

    ⛔ 用途：清理历史脏数据。旧版被控端会把 TUN 的 172.18.0.1 当自己的地址
    报给主控并存进 hosts.json，换新版 exe 只会阻止「再产生新的」，旧条目
    还在、会一直卡「连接中」。这里判出来后由调用方剔除。

    只在「确实识别出虚拟网卡且还有真实网卡」时才判 True —— 若机器上只有
    虚拟网卡（WSL / Tailscale-only），一律返回 False，绝不把人整失联。
    """
    ip = str(ip or "").strip()
    if not ip:
        return False
    ip_i = _ip_to_int(ip)
    if not ip_i:
        return False
    if ip in virtual_only_ips():
        return True
    for net, mask in virtual_only_subnets():
        if mask and (ip_i & mask) == net:
            return True
    return False


def broadcast_targets() -> list[str]:
    """各网卡的广播地址 + 全域广播。"""
    targets = ["255.255.255.255"]
    for net, mask, ip_i in local_networks():
        if ((~mask) & 0xFFFFFFFF) + 1 > MAX_HOSTS:
            mask = 0xFFFFFF00
            net = ip_i & mask
        b = net | ((~mask) & 0xFFFFFFFF)
        s = _int_to_ip(b)
        if s not in targets:
            targets.append(s)
    return targets


# ---------------------------------------------------------------- 探测
def _probe_tcp(ip: str, port: int, timeout: float) -> dict | None:
    """连上就 GET /info 拿名字；连不上返回 None。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        if s.connect_ex((ip, port)) != 0:
            s.close()
            return None
    except OSError:
        return None
    try:
        s.sendall(b"GET /info HTTP/1.0\r\nHost: " + ip.encode() + b"\r\n\r\n")
        buf = b""
        while len(buf) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
            if b"\r\n\r\n" in buf:
                head, _, body = buf.partition(b"\r\n\r\n")
                if body.lstrip().startswith(b"{") and body.rstrip().endswith(b"}"):
                    break
    except OSError:
        s.close()
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass
    try:
        _, _, body = buf.partition(b"\r\n\r\n")
        info = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        info = {}
    name = str(info.get("host") or info.get("name") or "").strip()
    return {
        "name": name or ip,
        "ip": ip,
        "port": port,
        "screen": info.get("screen", [0, 0]),
        "backend": info.get("backend", ""),
        "token_required": bool(info.get("token_required", False)),
        # 远程唤醒用（旧版被控端不报 → 空串，UI 会把"唤醒"置灰并说明原因）
        "mac": str(info.get("mac") or ""),
        "via": "tcp",
    }


def _same_lan(a: str, b: str, nets=None) -> bool:
    """两个 IPv4 是否在同一网段（按本机已知网段判，兜底比前三段）。"""
    try:
        ai, bi = _ip_to_int(a), _ip_to_int(b)
    except Exception:
        return False
    if nets is None:
        nets = local_networks()
    for net, mask, _ip in nets:
        if mask and (ai & mask) == net and (bi & mask) == net:
            return True
    if not nets:                       # 兜底：比前三段
        return a.rsplit(".", 1)[0] == b.rsplit(".", 1)[0]
    return False


def _plausible_ip(ip: str, src: str, nets=None, virt_only=None) -> str:
    """被控端回包里宣告的 ip 未必能连（虚拟网卡/错网卡 → 经典 172.18.0.1）。

    校验不过就退回**回包来源地址** —— 来源地址是包真正走的那张网卡，一定可达。
    virt_only：本机「只有虚拟网卡才有的地址」集合，命中即视为不可达地址。
    """
    ip = str(ip or "").strip()
    if not ip or ip.startswith(("0.", "127.", "169.254.")):
        return src
    try:
        octet0 = int(ip.split(".")[0])
    except Exception:
        return src
    if octet0 >= 224:                  # 组播 / 保留
        return src
    if ip == src:
        return ip
    if virt_only and ip in virt_only:
        return src                     # 本机虚拟网卡的地址（TUN/WSL/Docker…）
    if _same_lan(ip, src, nets):
        return ip
    return src


def _udp_scan(token: str, timeout: float, found: list, lock: threading.Lock) -> None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", 0))
        s.settimeout(0.25)
    except OSError:
        return
    payload = MAGIC + b"\n" + (token or "").encode("utf-8", "ignore")
    for t in broadcast_targets():
        try:
            s.sendto(payload, (t, DISCOVERY_PORT))
        except OSError:
            pass

    # 校验用的网段信息只解析一次（ipconfig 有开销，别每个回包都跑）
    nets = local_networks()
    virt_only = {_int_to_ip(i) for _, _, i in local_networks(include_virtual=True)} - \
                {_int_to_ip(i) for _, _, i in nets}

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data, addr = s.recvfrom(8192)
        except socket.timeout:
            continue
        except OSError:
            break
        try:
            obj = json.loads(data.decode("utf-8", "ignore"))
        except Exception:
            continue
        if obj.get("magic") != "CONTROLWALL":
            continue
        # ⛔ 回包里宣告的 ip 可能不可达（虚拟网卡，典型 172.18.0.1）→ 交叉校验
        ip = _plausible_ip(str(obj.get("ip") or ""), addr[0], nets, virt_only)
        port = int(obj.get("port") or DEFAULT_AGENT_PORT)
        with lock:
            found.append({
                "name": str(obj.get("name") or obj.get("host") or ip).strip() or ip,
                "ip": ip,
                "port": port,
                "screen": obj.get("screen", [0, 0]),
                "backend": obj.get("backend", ""),
                "token_required": bool(obj.get("token_required", False)),
                "mac": str(obj.get("mac") or ""),
                "via": "udp",
            })
    try:
        s.close()
    except OSError:
        pass


def scan(ports=(DEFAULT_AGENT_PORT,), token: str = "", udp_timeout: float = 1.2,
         tcp_timeout: float = 0.35, workers: int = 192,
         progress=None) -> list[dict]:
    """扫描局域网。返回 [{'name','ip','port','screen','backend','via'}]（已去重排序）。

    progress: 可选回调 (done:int, total:int)。
    """
    ports = [int(p) for p in (ports or [DEFAULT_AGENT_PORT])]
    ips = candidate_ips()
    found: list[dict] = []
    lock = threading.Lock()

    # 腿 A：UDP 广播（后台线程，边收边记）
    t = threading.Thread(target=_udp_scan, args=(token, udp_timeout, found, lock),
                         daemon=True)
    t.start()

    # 腿 B：TCP 并发探测
    jobs = [(ip, p) for ip in ips for p in ports]
    total = len(jobs)
    done = 0
    if total:
        with ThreadPoolExecutor(max_workers=min(workers, max(8, total))) as ex:
            futs = {ex.submit(_probe_tcp, ip, p, tcp_timeout): (ip, p)
                    for ip, p in jobs}
            for fu in futs:
                try:
                    r = fu.result()
                except Exception:
                    r = None
                done += 1
                if progress and (done % 32 == 0 or done == total):
                    try:
                        progress(done, total)
                    except Exception:
                        pass
                if r:
                    with lock:
                        found.append(r)
    t.join(timeout=udp_timeout + 0.5)

    # 去重：同一 ip:port 保留信息更全的那条（分数越大越优：广播回包 > 端口探测）
    def _score(d: dict) -> tuple:
        return (1 if d.get("via") == "udp" else 0,
                len(str(d.get("name") or "")),
                1 if d.get("screen") not in (None, [0, 0]) else 0)

    best: dict[tuple, dict] = {}
    for f in found:
        key = (f["ip"], int(f.get("port") or DEFAULT_AGENT_PORT))
        old = best.get(key)
        if old is None:
            best[key] = f
            continue
        if _score(f) > _score(old):
            best[key] = f
    out = list(best.values())
    out.sort(key=lambda d: tuple(int(x) for x in d["ip"].split(".")))
    # 标出主控机自己：接管自己会让键鼠注入自我循环（点了=又发一次），务必默认不选
    me = set(local_ips())
    for f in out:
        f["self"] = f["ip"] in me
    return out
