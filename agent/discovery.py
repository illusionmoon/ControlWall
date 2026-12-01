# -*- coding: utf-8 -*-
"""局域网发现 —— 被控端「应答」侧。

主控端不需要知道 IP 也能找到被控机，靠两条腿：

  1) UDP 广播（同网段，秒级）
     主控 -> 广播地址:27611   b"CW-DISCOVER1\\n<token>"
     被控 -> 单播回复         JSON {"name","ip","port","host","screen",...}

  2) TCP 端口探测兜底（跨网段 / 广播被路由器或防火墙挡掉时）
     主控并发连 子网内每台 IP 的 27610，连上就 GET /info 拿名字。
     这条腿在 gui/scan.py，不依赖本模块。

协议刻意做成明文极简包：不引 mDNS/avahi/zeroconf 任何依赖，
打包成 exe 时不会踩 DLL / 服务发现组件的坑。

安全：设了 token 的被控机仍然应答，但回包里 token_required=True 且
不带任何画面/控制能力 —— 主控端据此提示用户填口令，而不是静默连不上。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading

MAGIC = b"CW-DISCOVER1"
DEFAULT_PORT = 27611          # 发现用的 UDP 端口（与控制端口 27610 分开）

MAX_HOSTS_PER_SCAN = 1024     # 单次扫描最多探测的 IP 数（防止 /8 大网把人扫死）


# ------------------------------------------------------- 虚拟网卡（必须剔除）
# ⛔ 真故障：v2rayN 的 TUN 网卡（ipconfig 里叫 "未知适配器 singbox_tun"，
# 172.18.0.1/30、网关 172.18.0.2）出现在本机网卡列表里。墙的广播经 TUN 到达
# 被控端时 peer 看起来是 172.18.0.2，pick_ip() 的"同网段优先"就正好命中这张
# 虚拟卡，把 172.18.0.1 回给主控 → 主控连它 → 进 TUN → 假握手 + 超时 →
# 墙格永远"连接中"。所以：虚拟网卡的地址一律不参与选 IP。
# 注：不能误伤真实网卡（本项目的实体网卡可能是 VirtIO / Red Hat 等，不在名单里）。
VIRTUAL_ADAPTER_PAT = re.compile(
    r"(sing-?box|singbox|wintun|tap-win|tap-windows|tun-?tap|"
    r"wsl|hyper-v|docker|vethernet|virtualbox|vmware|zerotier|tailscale|"
    r"openvpn|wireguard|hamachi|radmin|npcap|loopback|bluetooth|vpn)",
    re.I,
)


def _allow_virtual_adapters() -> bool:
    """逃生开关：确实要靠虚拟网卡（如容器内 host 网络）时设 CW_INCLUDE_VIRTUAL_ADAPTERS=1。"""
    return str(os.environ.get("CW_INCLUDE_VIRTUAL_ADAPTERS", "")).strip().lower() in (
        "1", "true", "yes", "on")


def _looks_virtual_adapter(name: str) -> bool:
    return bool(name) and bool(VIRTUAL_ADAPTER_PAT.search(name))


# ---------------------------------------------------------------- 本机网卡
def _i(s: str) -> int:
    try:
        a, b, c, d = (int(x) for x in str(s).split("."))
        return (a << 24) | (b << 16) | (c << 8) | d
    except Exception:
        return 0


def _parse_local_adapters(text: str) -> tuple[list[tuple[str, str]],
                                              list[tuple[str, str]]]:
    """解析 ipconfig 文本 → (普通网卡, 虚拟网卡)，元素 (ip, mask)。

    抽出来是为了能用固定文本做测试（判据不能依赖机器上真装了 TUN）。
    """
    res: list[tuple[str, str]] = []
    virt_res: list[tuple[str, str]] = []
    last = ""
    virt = False          # 当前网卡标题是否命中虚拟网卡关键字
    allow_virt = _allow_virtual_adapters()
    for line in (text or "").splitlines():
        # 网卡标题行：顶格、以冒号结尾、含「适配器 / adapter」
        if line and not line[:1].isspace() and line.rstrip().endswith(":") \
                and re.search(r"(适配器|adapter)", line, re.I):
            virt = (not allow_virt) and _looks_virtual_adapter(line)
            last = ""
            continue
        m = re.search(r"IPv4[^:]*:\s*([\d.]+)", line)          # IPv4 地址 / IPv4 Address
        if m:
            last = m.group(1)
            continue
        m = re.search(r"(?:Subnet Mask|子网掩码)[^:]*:\s*([\d.]+)", line)
        if m and last:
            (virt_res if virt else res).append((last, m.group(1)))
            last = ""
    return res, virt_res


def local_adapters() -> list[tuple[str, str]]:
    """本机所有 IPv4 网卡 [(ip, mask)]，已排除回环与 169.254。

    解析 ipconfig：中英文 Windows 都能匹配（GBK / UTF-8 都试）。

    ⛔ 已排除虚拟网卡（singbox_tun / Wintun / TAP / WSL / Hyper-V / Docker /
    ZeroTier / Tailscale …）—— 见 VIRTUAL_ADAPTER_PAT。只有「全被滤光」时才
    退回不过滤的结果，避免极少数只有虚拟网卡的机器彻底失联。
    """
    text = ""
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        raw = out.stdout or b""
        for enc in ("gbk", "utf-8"):
            t = raw.decode(enc, "ignore")
            if "IPv4" in t:
                text = t
                break
    except Exception:
        text = ""
    res, virt_res = _parse_local_adapters(text)
    res = [(ip, mk) for ip, mk in res
           if ip and not ip.startswith(("127.", "169.254.", "0."))]
    if res:
        return res
    # 过滤到全空（机器只有虚拟网卡）→ 退回原始列表，宁可错也别彻底连不上
    return [(ip, mk) for ip, mk in virt_res
            if ip and not ip.startswith(("127.", "169.254.", "0."))]


def pick_ip(peer: str = "") -> str:
    """回给主控端用哪个 IP —— 这一步错了主控就永远连不上。

    优先挑「和请求方同网段」的那张网卡；挑不到再按
    192.168.* > 10.* > 172.16~31.* 排序。

    为什么这么讲究：装了 WSL / Hyper-V / Docker 的机器会多出虚拟网卡
    （典型如 172.18.0.1），若按「默认路由那张网卡」回，主控端拿到的
    就是个在真实局域网里根本不可达的地址。
    """
    ads = local_adapters()
    if not ads:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if ip:
                return ip
        except Exception:
            pass
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"

    if peer:
        pi = _i(peer)
        for ip, mk in ads:
            m = _i(mk)
            if m and (_i(ip) & m) == (pi & m):
                return ip

    def rank(item: tuple[str, str]) -> int:
        parts = item[0].split(".")
        try:
            a, b = int(parts[0]), int(parts[1])
        except Exception:
            return 9
        if a == 192 and b == 168:
            return 0
        if a == 10:
            return 1
        if a == 172 and 16 <= b <= 31:
            return 2
        return 3

    return sorted(ads, key=rank)[0][0]


class Beacon:
    """在 UDP 端口上应答发现请求。start()/stop() 可反复调用。"""

    def __init__(self, udp_port: int = DEFAULT_PORT, info_fn=None,
                 token: str = "") -> None:
        self.udp_port = int(udp_port or DEFAULT_PORT)
        self.info_fn = info_fn          # () -> dict，由 agent 提供实时信息
        self.token = token or ""
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error = ""

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", self.udp_port))
        except OSError as e:
            self.error = f"{e}"
            self._sock = None
            return False
        self._sock = s
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="cw-discovery")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.close()      # 让 recvfrom 立刻抛 OSError，线程自然退出
            except OSError:
                pass

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------ 主循环
    def _payload(self, peer: str = "") -> dict:
        info = {}
        if self.info_fn is not None:
            try:
                # 让 agent 知道请求方是谁 —— 它要据此挑一张同网段的网卡回 IP
                info = self.info_fn(peer) or {}
            except TypeError:
                info = (self.info_fn() or {}) if self.info_fn else {}
            except Exception:
                info = {}
        info.setdefault("port", None)
        out = {
            "magic": "CONTROLWALL",
            "name": info.get("host") or info.get("name") or "",
            "host": info.get("host", ""),
            "ip": info.get("ip", ""),
            "port": info.get("port"),
            "screen": info.get("screen", [0, 0]),
            "backend": info.get("backend", ""),
            "version": info.get("version", 1),
        }
        # 带口令的机器不暴露细节，只告诉主控「要口令」
        if self.token:
            out["token_required"] = True
            out["screen"] = [0, 0]
        return out

    def _loop(self) -> None:
        s = self._sock
        if s is None:
            return
        while not self._stop.is_set():
            try:
                data, addr = s.recvfrom(4096)
            except OSError:
                break
            try:
                if not data.startswith(MAGIC):
                    continue
                # 请求可自带 token（b"CW-DISCOVER1\n<token>"）；不带则视为空
                tail = data[len(MAGIC):].lstrip(b"\r\n").decode("utf-8", "ignore").strip()
                if self.token and tail != self.token:
                    # 口令不对：只回「这里有台机器，但需要口令」
                    body = {"magic": "CONTROLWALL", "token_required": True,
                            "name": "", "ip": "", "port": None}
                else:
                    body = self._payload(addr[0] if addr else "")
                s.sendto(json.dumps(body, ensure_ascii=False).encode("utf-8"), addr)
            except Exception:
                continue
