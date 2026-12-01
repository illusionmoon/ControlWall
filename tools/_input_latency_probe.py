# -*- coding: utf-8 -*-
"""控制端 → 被控端 输入延迟探针（现场排障用）。

用法：
    python tools/_input_latency_probe.py <被控端IP> [端口]

输出四件事，全是可复核的数字：
  1. ICMP 往返（ping）：粗判链路
  2. TCP 27610 的 HTTP /input 往返 p50 / p95 / max  <-- 真正决定"跟不跟手"的数
  3. 本机到该 IP 走哪张网卡/网关（route print 解析）
     若出接口是 singbox_tun / Wintun / TAP 等虚拟网卡 => 局域网流量被代理劫持，
     延迟会凭空多出 10~30ms，这就是"用这台控制就卡"的典型根因
  4. 连续 60 次 /input 的**吞吐上限**（串行等待响应时能发多少条/秒）

判定标准（2026-10-10 实测基准，同一局域网有线）：
    /input p50 <= 3ms    正常
    3 ~ 10ms             偏慢（WiFi / 交换机拥塞 / 被控端忙）
    > 10ms               异常：几乎必然是虚拟网卡劫持或跨网段
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import subprocess
import sys
import time

VIRTUAL_PAT = re.compile(
    r"sing-?box|singbox|tun|wintun|tap-|zerotier|tailscale|wsl|hyper-v|"
    r"docker|vethernet|virtual|vpn|proton|clash|mihomo", re.I)


def ping(host: str) -> str:
    try:
        r = subprocess.run(["ping", "-n", "6", "-w", "800", host],
                           capture_output=True, text=True, errors="ignore")
        nums = re.findall(r"(\d+)ms", r.stdout)
        lost = re.search(r"(\d+)\s*\(\s*\d+%", r.stdout) or re.search(r"= (\d+)", r.stdout)
        if nums:
            return f"{nums[-1]} ms（样本 {len(nums)}）  丢包 {lost.group(1) if lost else '?'}"
        return "不通/超时"
    except Exception as e:
        return f"ERR {type(e).__name__}"


def route_iface(host: str) -> str:
    """目标 IP 走哪张网卡：判 TUN 劫持最直接的证据。"""
    try:
        r = subprocess.run(["route", "print", "-4"],
                           capture_output=True, text=True, errors="ignore")
        out = r.stdout
        ifaces = {}
        m_if = re.search(r"接口列表.*?={5,}\s*(.*?)={5,}", out, re.S)
        if m_if:
            for line in m_if.group(1).splitlines():
                m = re.match(r"\s*(\d+)\.{3,}\s*([0-9a-f ]{0,20})\s*\.{0,}\s*(.+?)\s*$",
                             line.strip())
                if m:
                    ifaces[m.group(1)] = m.group(3).strip()
        # 找最长前缀匹配的路由行
        best = None
        import ipaddress
        try:
            tgt = ipaddress.IPv4Address(host)
        except Exception:
            return "IP 无法解析"
        for line in out.splitlines():
            m = re.match(r"\s*(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)\s+"
                         r"(\S+)\s+(\d+\.\d+\.\d+\.\d+)\s+(\d+)\s*$", line.strip())
            if not m:
                continue
            net, mask, gw, ifip, metric = m.groups()
            try:
                n = ipaddress.IPv4Network(f"{net}/{mask}", strict=False)
            except Exception:
                continue
            if tgt in n and (best is None or n.prefixlen > best[0]):
                best = (n.prefixlen, net, mask, gw, ifip, metric)
        if not best:
            return "路由表里没找到（？）"
        _, net, mask, gw, ifip, metric = best
        iface = ifaces.get(metric, "") or "（接口名未解析）"
        virt = "★虚拟网卡（流量被接管）" if VIRTUAL_PAT.search(iface) or \
            VIRTUAL_PAT.search(str(gw)) else "物理网卡"
        return f"{net}/{mask} -> 网关 {gw}  出接口 {ifip} [{iface}]  metric {metric}  {virt}"
    except Exception as e:
        return f"ERR {type(e).__name__}"


def bench(host: str, port: int, n: int = 60) -> tuple:
    conn = http.client.HTTPConnection(host, port, timeout=3)
    conn.connect()
    try:
        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    lat = []
    for i in range(n):
        body = json.dumps({"op": "move", "x": 0.5, "y": 0.5}).encode()
        t = time.perf_counter()
        try:
            conn.request("POST", "/input", body=body,
                         headers={"Content-Type": "application/json",
                                  "Connection": "keep-alive"})
            resp = conn.getresponse()
            resp.read()
        except Exception as e:
            return None, f"第 {i} 次失败：{type(e).__name__}: {e}"
        lat.append((time.perf_counter() - t) * 1000)
        if resp.status != 200:
            return None, f"HTTP {resp.status}（被控端口令或旧版程序？）"
    lat.sort()
    total = sum(lat) / 1000.0
    return lat, None


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    host = sys.argv[1]
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 27610
    print(f"=== 控制端 → 被控端 {host}:{port} 输入延迟探针 ===")
    print(f"[1] ICMP      : {ping(host)}")
    print(f"[2] 路由出接口 : {route_iface(host)}")
    lat, err = bench(host, port)
    if err:
        print(f"[3] /input    : {err}")
        return 1
    n = len(lat)
    print(f"[3] /input RTT: p50={lat[n//2]:.2f}ms  p95={lat[int(n*0.95)]:.2f}ms  "
          f"max={lat[-1]:.2f}ms  (n={n}, 串行等待响应)")
    print(f"[4] 吞吐上限   : 约 {n / (sum(lat) / 1000.0):.0f} 条指令/秒")
    p50 = lat[n // 2]
    if p50 <= 3:
        print("判定：正常（局域网有线水准）")
    elif p50 <= 10:
        print("判定：偏慢 —— 查 WiFi / 交换机 / 被控端是否忙")
    else:
        print("判定：异常 —— 优先查虚拟网卡(TUN)劫持或跨网段，见上面[2]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
