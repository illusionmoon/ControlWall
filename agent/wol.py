# -*- coding: utf-8 -*-

"""网卡 MAC 地址枚举（给远程唤醒 WOL 用）。

为什么自己解析 ipconfig /all，而不是 uuid.getnode() / psutil：
  - `uuid.getnode()` 只回**一张**卡的 MAC，多网卡机器上到底回哪张不确定，
    而且取不到时（很常见）会返回一个**随机**地址 —— 拿它去发唤醒包必失败，
    还看不出原因（静默失败，正是本项目最忌讳的）。
  - psutil 能给 AF_LINK 地址，但要新增依赖；agent 侧刻意保持轻量。
  - ipconfig /all 是本模块唯一确定能拿到「网卡名 + MAC + IPv4 对应关系」的
    零依赖途径，而且项目里 discovery.py 已经在解析它（同一套判据、同一套
    虚拟网卡过滤），风格一致、可测（能用固定文本断言）。

⛔ 虚拟网卡（TUN / WSL / Hyper-V / Docker / VPN …）的 MAC 一律不上报：
   它们不是能收唤醒包的物理网卡，报上去只会让主控端对着空气发魔术包。
"""
from __future__ import annotations

import re
import subprocess

from .discovery import (_allow_virtual_adapters, _looks_virtual_adapter)

_MAC_RE = re.compile(
    r"(?:物理地址|Physical Address)[^:]*:\s*"
    r"([0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5})")
_IPV4_RE = re.compile(r"IPv4[^:]*:\s*([\d.]+)")
_TITLE_RE = re.compile(r"(适配器|adapter)", re.I)


def _parse_ipconfig_all(text: str) -> list[dict]:
    """解析 `ipconfig /all` 文本 → [{"nic","mac","ip"}]（已剔除虚拟网卡）。

    抽成纯函数是为了能用固定文本做判据（判据不能依赖机器真装了 TUN）。
    """
    out: list[dict] = []
    virt_out: list[dict] = []
    nic = ""
    virt = False
    mac = ""
    ip = ""
    allow_virt = _allow_virtual_adapters()

    def flush() -> None:
        if mac:
            (virt_out if virt else out).append(
                {"nic": nic, "mac": mac.upper().replace(":", "-"), "ip": ip})

    for line in (text or "").splitlines():
        # 网卡标题行：顶格、以冒号结尾、含「适配器 / adapter」
        if line and not line[:1].isspace() and line.rstrip().endswith(":") \
                and _TITLE_RE.search(line):
            flush()
            nic, mac, ip = line.rstrip()[:-1].strip(), "", ""
            virt = (not allow_virt) and _looks_virtual_adapter(nic)
            continue
        m = _MAC_RE.search(line)
        if m and not mac:
            mac = m.group(1)
            continue
        m = _IPV4_RE.search(line)
        if m and not ip:
            ip = m.group(1)
    flush()

    res = [d for d in out if _plausible(d["mac"])]
    if not res:
        # 全被滤光（极端：机器只有虚拟网卡）→ 退回原样，宁可给个可能无效的
        # MAC，也别让"唤醒"按钮直接消失（静默失效比报错更糟）。
        res = [d for d in virt_out if _plausible(d["mac"])]
    # 有 IPv4 的排前面：主控端要按 IP 选同网段那张卡来发广播
    res.sort(key=lambda d: (not d["ip"], not d["mac"]))
    return res


def _plausible(mac: str) -> bool:
    """排除全 0 / 全 F / 组播位（这些不可能是可唤醒的物理网卡）。"""
    m = (mac or "").upper().replace(":", "-")
    if len(m) != 17 or m.count("-") != 5:
        return False
    if m.replace("-", "") in ("000000000000", "FFFFFFFFFFFF"):
        return False
    try:
        first = int(m.split("-")[0], 16)
    except Exception:
        return False
    return not (first & 0x01)          # 组播位：不是单播 MAC


def local_macs() -> list[dict]:
    """本机物理网卡的 MAC 列表（可能多张）。失败返回 []。

    ⛔ 编码必须两种都试（中文 Windows 输出是 GBK）：
       先 utf-8 后 gbk 的写法看着没问题，但 `decode("utf-8","ignore")` 对 GBK
       字节**不会返回空串**（英文部分还在），`or` 兜底永远不生效 ——
       于是"物理地址"四个字变成乱码，MAC 一行都匹配不到，而函数**不报错**，
       只是安静地返回空列表（实测本机就是这样"解析不出"的）。
       所以：两种解码各解析一次，取 MAC 多的那份。
    """
    try:
        r = subprocess.run(["ipconfig", "/all"], capture_output=True,
                           timeout=6,
                           creationflags=getattr(subprocess,
                                                 "CREATE_NO_WINDOW", 0))
        raw = r.stdout or b""
    except Exception:
        return []
    best: list[dict] = []
    for enc in ("gbk", "utf-8", "mbcs"):
        try:
            rows = _parse_ipconfig_all(raw.decode(enc, "ignore"))
        except Exception:
            rows = []
        if len(rows) > len(best):
            best = rows
        if best:
            break                      # 中文系统通常 gbk 一次就中
    return best


def primary_mac() -> str:
    """挑一张最像"主网卡"的 MAC（有 IPv4 的第一张）。没有则空串。"""
    for d in local_macs():
        if d.get("mac"):
            return d["mac"]
    return ""


def wol_enabled_hint() -> str:
    """给面板显示的一句提示：告诉用户 WOL 还要在 BIOS/网卡里开。

    不开的话主控端发再多魔术包也没用 —— 这类"发了但没效果"最容易变成
    玄学故障，所以把前提直接写在界面上。
    """
    return ("远程唤醒还需要在本机网卡和 BIOS 里开启 WoL："
            "设备管理器 → 网卡 → 高级 → 「唤醒魔包/魔术封包」启用，"
            "电源管理 → 允许此设备唤醒计算机；笔记本还需 BIOS 开启 Wake on LAN")
