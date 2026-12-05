"""扫描「添加选中」合入逻辑判据（2026-12-05）。

用户现场（原话）：
  「我删掉主控端的 8803 重装 8803 放上被控端，主控端也扫上了 但是添加不上」

现场取证：
  hosts 里已有   HOST-EXAMPLE2      | 192.168.1.111 27610
  扫描勾选的是  HOST-EXAMPLE9 | 192.168.1.111 27610
  → 同一个 ip:port，**名字不同**（重装后机器名变了）。
  `_merge_hosts` 只按 (ip, port) 判重，命中就 continue，既不更新名字也不报
  任何提示 → 界面上「点了没反应」。

三处缺陷，全部外部可观测：
  A. 同 ip:port 命中后不更新名字（重装/刷机后墙上永远显示旧名）
  B. added=0 时彻底静默（用户分不清「已在列表」「被忽略名单」「当成本机」）
  C. 手动勾选仍被「忽略名单」挡住（删掉→重装→想加回来，加不上）

⛔ 这里直接调用**真的** CameraWallWindow._merge_hosts（用假 self 提供
   hosts/_view/save_view），不复制一份逻辑——复制出来的判据只能证明复制体对。
⛔ 反恒真：
   A1 先证明「旧名 ≠ 新名」（同名的场景另测 A3，必须 renamed=0）；
   C1 先证明「honor_ignored=True 时确实被挡住」（若 ignored 根本不生效，
      C2 的"能加回来"就毫无意义）；
   A5 先证明 update_name=False 时旧名保持不变（否则 A1 的改名可能是恒真）。
"""
import os
import sys

os.environ.setdefault("NO_PROXY", "*")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

PASS, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


def skip(name, why=""):
    SKIP.append(name)
    print(f"  SKIP  · {name}   {why}", flush=True)


# ---------------------------------------------------------------- 假 self
class Fake:
    """只提供 _merge_hosts 真正会碰到的那几样东西，其余一律 no-op。

    ⛔ 不用真的 CameraWallWindow：那会拉起整屏墙、扫描定时器、占用轮询，
       判据跑 6 秒就够了，不需要把用户桌面上的东西折腾一遍。
    """

    _name_key = staticmethod(lambda name: None)      # 下面会覆盖成真函数
    _existing_names = None
    _merge_hosts = None

    def __init__(self, hosts, ignored=None):
        self.hosts = [dict(h) for h in hosts]
        self._view = {"ignored": list(ignored or [])}
        self.saved = 0
        self.reloaded = 0

    def _save_hosts(self):
        self.saved += 1

    def reload_cams(self):
        self.reloaded += 1


def merge(fake, rows, **kw):
    """调用真的 _merge_hosts，返回 (added, report)。"""
    rep = {}
    added = Fake._merge_hosts(fake, rows, report=rep, **kw)
    return added, rep


def names(fake):
    return [h.get("name") for h in fake.hosts]


def main():
    # ---- 接线：把真函数绑到 Fake 上（同源，不复制实现） ----------------
    import gui.wall as W

    Fake._name_key = staticmethod(W.CameraWallWindow._name_key)
    Fake._existing_names = W.CameraWallWindow._existing_names
    Fake._merge_hosts = W.CameraWallWindow._merge_hosts

    W.save_view = lambda *a, **k: None      # ⛔ 绝不写用户的真实视图配置

    IP = "203.0.113.11"                     # TEST-NET-3：不会撞上本机网卡
    PORT = 27610
    old = {"name": "HOST-EXAMPLE2", "ip": IP, "port": PORT, "token": "", "mac": ""}
    scanned = {"name": "HOST-EXAMPLE9", "ip": IP, "port": PORT,
               "token": "", "mac": "AA-BB-CC-DD-EE-01"}

    # ================= A 名字更新 =================
    fake = Fake([old])
    check("A0 反恒真：旧名和新名确实不同",
          old["name"] != scanned["name"], f"{old['name']} vs {scanned['name']}")

    added, rep = merge(fake, [scanned], skip_self=False, update_name=True)
    check("A1 手动勾选（update_name=True）会把旧名更新成扫到的新名",
          names(fake) == ["HOST-EXAMPLE9"],
          f"names={names(fake)} renamed={rep.get('renamed')}")
    check("A1b 改名计入 result，且不重复新增（还是 1 台）",
          added == 0 and int(rep.get("renamed", 0)) == 1
          and len(fake.hosts) == 1,
          f"added={added} renamed={rep.get('renamed')} n={len(fake.hosts)}")
    check("A2 顺手补齐 MAC（否则这台永远显示『无法唤醒』）",
          fake.hosts[0].get("mac") == "AA-BB-CC-DD-EE-01",
          f"mac={fake.hosts[0].get('mac')}")
    check("A2b 有改动才落盘 + 重建格子",
          fake.saved == 1 and fake.reloaded == 1,
          f"saved={fake.saved} reload={fake.reloaded}")

    # A3 同名不该被当成改名
    fake = Fake([old])
    added, rep = merge(fake, [{"name": "HOST-EXAMPLE2", "ip": IP, "port": PORT}],
                       skip_self=False, update_name=True)
    check("A3 名字本来就一样时不改名（renamed=0，只算已存在）",
          int(rep.get("renamed", 0)) == 0 and int(rep.get("dup", 0)) == 1,
          f"renamed={rep.get('renamed')} dup={rep.get('dup')} names={names(fake)}")

    # A4 自动扫描不许冲掉用户别名
    fake = Fake([{"name": "客厅电脑", "ip": IP, "port": PORT}])
    added, rep = merge(fake, [scanned], skip_self=True, update_name=False)
    check("A4 反恒真：自动扫描（update_name=False）保留用户起的别名",
          names(fake) == ["客厅电脑"], f"names={names(fake)}")

    # A5 改名不许撞上别人的名字
    fake = Fake([{"name": "A机", "ip": IP, "port": PORT},
                 {"name": "HOST-EXAMPLE9", "ip": "203.0.113.99", "port": PORT}])
    added, rep = merge(fake, [scanned], skip_self=False, update_name=True)
    check("A5 新名字已被别的机器占用时拒绝改名（不制造重名）",
          names(fake)[0] == "A机" and int(rep.get("renamed", 0)) == 0,
          f"names={names(fake)} renamed={rep.get('renamed')}")

    # ================= B 结果必须说清楚 =================
    fake = Fake([old])
    added, rep = merge(fake, [scanned], skip_self=False, update_name=False)
    check("B1 一台都没加时 report 里有可读的原因（dup），不再静默",
          added == 0 and int(rep.get("dup", 0)) == 1,
          f"added={added} rep={rep}")

    fake = Fake([])
    added, rep = merge(fake, [], skip_self=False)
    check("B2 空选择时 report 全零（调用方会说『没有选中任何机器』）",
          added == 0 and int(rep.get("dup", 0)) == 0
          and int(rep.get("ignored", 0)) == 0 and int(rep.get("self", 0)) == 0,
          f"rep={rep}")

    # B3 播报文案：非空且带原因（走真 _report_merge）
    msgs = []

    class Bar:
        def showMessage(self, m, t=0):
            msgs.append(m)

    class Fake2(Fake):
        def statusBar(self):
            return Bar()

    # 旧记录 MAC 已经有了 → 扫描结果什么都不会改，这条必须说"没有新增"
    same_mac = dict(old, mac="AA-BB-CC-DD-EE-01")
    fake = Fake2([same_mac])
    added, rep = merge(fake, [scanned], skip_self=False, update_name=False)
    W.CameraWallWindow._report_merge(fake, rep)
    check("B3 什么都不会改时，状态栏说『没有新增』+ 原因（不是一片沉默）",
          bool(msgs) and "没有新增" in msgs[-1] and "已经在墙上" in msgs[-1],
          f"added={added} msg={msgs[-1] if msgs else ''}")

    # B3b 只补了 MAC（旧记录 MAC 空）→ 仍必须点明"另有 N 台本来就在墙上"
    fake = Fake2([old])
    added, rep = merge(fake, [scanned], skip_self=False, update_name=False)
    W.CameraWallWindow._report_merge(fake, rep)
    check("B3b 只补 MAC 时也要说『另有 N 台本来就在墙上』",
          bool(msgs) and "补全 MAC" in msgs[-1]
          and "本来就在墙上" in msgs[-1],
          f"msg={msgs[-1] if msgs else ''}")

    # B3c 改名的就是那台"已在墙上"的：不能再被重复说成"另有 1 台"
    fake = Fake2([old])
    added, rep = merge(fake, [scanned], skip_self=False, update_name=True)
    W.CameraWallWindow._report_merge(fake, rep)
    check("B3c 改名后文案不自相矛盾（不出现『另有 1 台本来就在墙上』）",
          bool(msgs) and "更新名字 1 台" in msgs[-1] and "另有" not in msgs[-1],
          f"msg={msgs[-1] if msgs else ''}")

    fake = Fake2([])
    added, rep = merge(fake, [dict(scanned, ip="203.0.113.12")], skip_self=False)
    W.CameraWallWindow._report_merge(fake, rep)
    check("B4 加了 1 台时状态栏说『新增 1 台』",
          bool(msgs) and "新增 1 台" in msgs[-1], f"msg={msgs[-1] if msgs else ''}")

    # ================= C 忽略名单 =================
    fake = Fake([], ignored=[f"{IP}:{PORT}"])
    added, rep = merge(fake, [scanned], skip_self=False)      # 默认 honor=True
    check("C1 反恒真：自动扫描尊重忽略名单（被挡住，added=0）",
          added == 0 and int(rep.get("ignored", 0)) == 1
          and fake.hosts == [],
          f"added={added} ignored={rep.get('ignored')} n={len(fake.hosts)}")

    fake = Fake([], ignored=[f"{IP}:{PORT}"])
    added, rep = merge(fake, [scanned], skip_self=False, honor_ignored=False)
    check("C2 手动勾选 = 撤销忽略，能加回来",
          added == 1 and len(fake.hosts) == 1,
          f"added={added} names={names(fake)}")
    check("C3 撤销后忽略名单要落盘（否则下一轮又当它是被删的）",
          f"{IP}:{PORT}" not in (fake._view.get("ignored") or []),
          f"ignored={fake._view.get('ignored')}")

    # ================= D 安全：本机自己永远不加 =================
    import gui.wall as W2
    me = None
    try:
        ips = W2.local_ips()
        me = ips[0] if ips else None
    except Exception:
        me = None
    if me:
        fake = Fake([])
        added, rep = merge(fake, [{"name": "SELF", "ip": me, "port": PORT}],
                           skip_self=True, honor_ignored=False,
                           update_name=True)
        check("D1 即使手动勾选 + 撤销忽略，主控机自己仍被跳过",
              added == 0 and int(rep.get("self", 0)) == 1,
              f"me={me} added={added} self={rep.get('self')}")
    else:
        skip("D1 主控机自己仍被跳过", "local_ips() 没返回地址（环境问题）")

    print(f"\nPASS {len(PASS)} · FAIL {len(FAIL)} · SKIP {len(SKIP)}")
    if FAIL:
        print("  失败：" + "；".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
