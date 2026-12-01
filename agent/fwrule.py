"""被控端防火墙入站规则：检查 / 自愈 / 一键修复（Host 与 Quiet 共用，勿抄两份）。

⛔⛔ 2026-10-25 用户实测事故（新机器 DESKTOP-JW28VG0）：agent 进程明明在跑，
    主控端格子却永远「连接中…」。根因：新 Windows 首次运行新 exe 时弹出
    「Defender 防火墙已阻止此应用的某些功能」，用户随手点掉 → 入站 TCP
    27610 / UDP 27611 全被丢包（连接超时，不是拒绝——agent 自己毫无感知，
    它 listen 得好好的）。RDP(3389) 通、其余端口全 timeout 是典型指纹。

为什么以前没兜住：
- 老方案只有 Host 面板上一个手动按钮（UAC 提权跑 netsh）；Quiet 是开机
  自启那版、根本没有 UI，新机器配一次就再没人提醒；
- 开机自启走注册表 Run（非提权，见 agent/autostart.py 的取舍说明），
  所以**不能指望开机时静默加规则**——非管理员跑 netsh 只会失败。

因此本模块三层口径：
1. `rules_present(port)`：只读检查（netsh show，不碰系统）；
2. `ensure_fw_rules(port)`：**仅管理员**时静默 delete+add（幂等），
   启动路径在提权场景下自动调；
3. 非提权场景不静默弹 UAC（那是骚扰），由调用方用本模块的命令文本
   做「一键修复」按钮 / 托盘气泡，用户点一次才提权。

逃生阀：`CW_NO_FW_RULE=1` 时 ensure 直接跳过（自动化测试用）。
"""
from __future__ import annotations

import os
import re
import subprocess
import threading

RULE_AGENT = "ControlWall Agent"          # TCP 端口（画面+控制+文件+更新）
RULE_DISC = "ControlWall Discovery"       # UDP 发现
DISC_PORT = 27611
DEFAULT_PORT = 27610

_ON_WINDOWS = os.name == "nt"


def netsh_commands(port: int) -> list:
    """放行入站的 netsh 命令序列（幂等：先删后加）。

    ⛔ 面板按钮 / 托盘一键修复 / 静默自愈三处共用这一份，别处再抄一遍
    就是同源铁律违纪（改端口口径时要同时改三处的教训还少吗）。
    """
    return [
        f'netsh advfirewall firewall delete rule name="{RULE_AGENT}"',
        f'netsh advfirewall firewall add rule name="{RULE_AGENT}" '
        f'dir=in action=allow protocol=TCP localport={int(port)}',
        f'netsh advfirewall firewall delete rule name="{RULE_DISC}"',
        f'netsh advfirewall firewall add rule name="{RULE_DISC}" '
        f'dir=in action=allow protocol=UDP localport={DISC_PORT}',
    ]


def is_admin() -> bool:
    """当前进程是否带管理员令牌（非 Windows 一律算 False）。"""
    if not _ON_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _run_netsh(args, timeout: float = 6.0):
    """跑 netsh，不弹黑窗。返回 (rc, stdout)。"""
    try:
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run(["netsh"] + args, capture_output=True, timeout=timeout,
                           creationflags=creation,
                           encoding="gbk", errors="ignore")
        return p.returncode, (p.stdout or "")
    except Exception:
        return -1, ""


def _rule_port(out: str) -> int:
    """从 netsh show 输出里解析规则的本地端口（中英文系统都伺候）。

    "本地端口:        27610" / "LocalPort:    27610" —— 也可能是一条
    范围/多值，解析不出就返回 0（调用方按"需重加"处理，幂等无害）。
    """
    m = re.search(r"(?:本地端口|LocalPort)\s*[:：]\s*([0-9,]+)", out or "")
    if not m:
        return 0
    try:
        return int(m.group(1).split(",")[0])
    except Exception:
        return 0


def rules_present(port: int) -> bool:
    """只读检查：Agent 规则存在且端口对 + Discovery 规则存在。

    查不动（netsh 不存在/超时）时返回 True —— 宁可不吭声也别误报
    （判据纪律：查不了≠没有）。
    """
    if not _ON_WINDOWS:
        return True
    rc, out = _run_netsh(["advfirewall", "firewall", "show",
                          "rule", f"name={RULE_AGENT}"])
    if rc != 0 or not out or RULE_AGENT not in out:
        # 中文系统上 name= 过滤偶发不命中的兜底：再全量 grep 一次名字
        rc2, out2 = _run_netsh(["advfirewall", "firewall", "show",
                                "rule", "name=all"])
        out = (out or "") + "\n" + (out2 or "")
        if RULE_AGENT not in out:
            return False
    if _rule_port(out) not in (0, int(port)):
        return False                    # 规则在但端口是老的 → 要重加
    rc, out = _run_netsh(["advfirewall", "firewall", "show",
                          "rule", f"name={RULE_DISC}"])
    if rc != 0 or not out or RULE_DISC not in out:
        return False
    return True


def ensure_fw_rules(port: int) -> bool:
    """静默自愈（仅管理员；非管理员/非 Windows/逃生阀 → 直接放弃）。

    返回 True = 确定已放行（原本就在或刚加成功）；False = 没能放行
    （调用方应给出人类可见的提示，而不是假装没事）。
    """
    if not _ON_WINDOWS:
        return True
    if os.environ.get("CW_NO_FW_RULE") == "1":
        return True
    if not is_admin():
        return False
    try:
        if rules_present(port):
            return True
        # delete+add 一次性跑完（netsh 每次调用有 ~0.3s 开销，合成一条快）
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run(" && ".join(netsh_commands(port)), shell=True,
                           capture_output=True, timeout=20,
                           creationflags=creation)
        if p.returncode != 0:
            return False
        return rules_present(port)
    except Exception:
        return False


def ensure_fw_rules_async(port: int) -> None:
    """后台线程版（启动路径用：netsh 要几百 ms，不卡服务起来）。

    线程 daemon=True，绝不 join；失败只影响返回值没人要，
    由 rules_present 的可视化提示兜第二层。
    """
    t = threading.Thread(target=lambda: ensure_fw_rules(port),
                         name="cw-fwrule", daemon=True)
    t.start()
