# -*- coding: utf-8 -*-
"""远程唤醒（Wake-on-LAN）—— 主控端「发包」侧。

原理一句话：目标机器关机后没有 IP、也答不了 ARP，唯一能被它认出来的东西是
**网卡固件监听的魔术包**（6 字节 0xFF + MAC 重复 16 次），所以只能靠广播：

    FF*6 + MAC*16   →   UDP 广播（端口 9 discard / 7 echo）

⛔ 因此这几个细节不能省（省了就是"发了但没效果"的玄学故障）：
  1. **每个物理网段都要发一遍**：只发 255.255.255.255 时，包只会从默认路由那张
     网卡出去；多网卡机器（有线 + 无线 + 第二网段）必须逐网段广播，否则目标
     在另一网段就永远收不到。
  2. **端口 9 和 7 都发**：部分网卡固件只认 7（echo），只发 9 会漏。
  3. **必须剔除虚拟网卡网段**（TUN / WSL / Docker）：往 172.18.0.255 这种地址发
     只会喂给 sing-box 的用户态栈，真网卡一个包都收不到。
  4. **发了不等于开机**：BIOS/网卡没开 WoL 时包会被丢弃。调用方要把这个前提
     告诉用户，别让人以为功能坏了。

被控端上报 MAC 见 agent/wol.py（那边只负责"我是谁"，不发包）。
"""
from __future__ import annotations

import re
import socket

from .scan import local_networks

_MAC_CLEAN = re.compile(r"[^0-9A-Fa-f]")
WOL_PORTS = (9, 7)


def normalize_mac(mac: str) -> str:
    """把各种写法（AABBCCDDEEFF / AA-BB-.. / AA:BB:..）统一成大写连字符形式。"""
    s = _MAC_CLEAN.sub("", mac or "")
    if len(s) != 12:
        return ""
    s = s.upper()
    return "-".join(s[i:i + 2] for i in range(0, 12, 2))


def is_mac(s: str) -> bool:
    return bool(normalize_mac(s or ""))


def magic_packet(mac: str) -> bytes:
    """6×0xFF + MAC×16。"""
    m = normalize_mac(mac)
    if not m:
        return b""
    raw = bytes.fromhex(m.replace("-", ""))
    return b"\xff" * 6 + raw * 16


def _looks_tunnel_subnet(net: int, mask: int) -> bool:
    """不看 ipconfig 也能认出来的隧道网段（第三道防线）。

    ⛔ 前两道（local_networks 的虚拟网卡过滤 + virtual_only_subnets 自查）都依赖
    **当前** ipconfig 里有那张虚拟卡。v2ray 没开时 sing-box 的 TUN 不存在，
    判据就失效 —— 判据脚本造了个"假装 TUN 在"的场景，直接暴露了这个洞
    （2026-10-11：同一份代码在 TUN 运行时 35/35 通过，关掉 v2ray 就红一项）。

    这里按**网段特征**判，跟网卡在不在无关：
      * 极小网段（/29 及更小，广播域里就没几台机器）**且**
      * 落在隧道软件惯用段（172.16/12 内网段、100.64/10 CGNAT=tailscale）
    → 必是隧道。真实局域网不会是 /30 又落在 CGNAT 段，误伤风险可忽略。
    """
    try:
        net = int(net) & 0xFFFFFFFF
        mask = int(mask) & 0xFFFFFFFF
        bits = bin(mask).count("1")
        if bits < 29:                       # /28 及以上（>=16 个地址）放行
            return False
        if 0xAC100000 <= net <= 0xAC1FFFFF:     # 172.16.0.0/12
            return True
        if 0x64400000 <= net <= 0x647FFFFF:     # 100.64.0.0/10（CGNAT）
            return True
    except Exception:
        return False
    return False


def broadcast_targets() -> list[str]:
    """要发往的广播地址：本机每个物理网段的广播 + 全局广播（去重）。

    ⛔ 三重过滤，缺一层都会出现"界面显示已发送、真网卡一个包没收到"：
      1. `local_networks()` 默认口径已经剔了虚拟网卡（按 ipconfig 标题行认）；
      2. `virtual_only_subnets()` 自查一遍（防上游被改成 include_virtual=True）；
      3. `_looks_tunnel_subnet()` 按网段特征兜底（虚拟卡当前不存在时也认得出）。
    """
    out: list[str] = []

    def add(s: str) -> None:
        if s and s not in out:
            out.append(s)

    try:
        from .scan import virtual_only_subnets
        vnets = [(int(n), int(m)) for n, m in virtual_only_subnets()]
    except Exception:
        vnets = []
    try:
        for net, mask, _ip in local_networks():
            net, mask = int(net), int(mask)
            if any((net & m) == n for n, m in vnets if m):
                continue                      # 虚拟网卡专属网段：跳过
            if _looks_tunnel_subnet(net, mask):
                continue                      # 隧道网段特征：跳过
            bcast = (net | ((~mask) & 0xFFFFFFFF)) & 0xFFFFFFFF
            add(socket.inet_ntoa(bcast.to_bytes(4, "big")))
    except Exception:
        pass
    add("255.255.255.255")
    return out


def wake(mac: str, repeats: int = 2) -> dict:
    """发唤醒包。返回 {"ok","sent","targets","error"} —— 可观测，不静默。

    ok=True 只表示**包发出去了**，不代表机器会醒（那取决于 BIOS/网卡设置）。
    """
    pkt = magic_packet(mac)
    if not pkt:
        return {"ok": False, "sent": 0, "targets": [],
                "error": "MAC 地址无效"}
    targets = broadcast_targets()
    sent = 0
    err = ""
    for addr in targets:
        for port in WOL_PORTS:
            for _ in range(max(1, int(repeats))):
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    try:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                        s.settimeout(1.0)
                        s.sendto(pkt, (addr, port))
                        sent += 1
                    finally:
                        s.close()
                except Exception as e:
                    err = err or f"{type(e).__name__}: {e}"
    return {"ok": sent > 0, "sent": sent, "targets": targets, "error": err}
