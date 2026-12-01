# ⛔ 防火墙入站自愈判据（2026-10-25 事故：新机器 JW28VG0 上 agent 进程活着、
#    主控端永远「连接中…」——Windows 防火墙拦了入站 27610/27611）。
# 判据口径：纯函数硬判 + 接线 AST + 同源锁 + 真机功能（管理员才跑真加规则）。
import ast
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS, FAIL = [], []


def ck(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""),
          flush=True)


from agent import fwrule

# ---------- 1. 命令构造（纯函数） ----------
cmds = fwrule.netsh_commands(27610)
ck("netsh_commands 四条（删+加 × TCP/UDP）", len(cmds) == 4, str(len(cmds)))
ck("TCP 规则带 localport=27610",
   any("protocol=TCP" in c and "localport=27610" in c for c in cmds))
ck("UDP 规则带 localport=27611",
   any("protocol=UDP" in c and "localport=27611" in c for c in cmds))
ck("规则名固定（面板/托盘/自愈三处同源）",
   all(fwrule.RULE_AGENT in cmds[1] and fwrule.RULE_DISC in cmds[3]
       for _ in [0]))
ck("自定义端口跟着变",
   "localport=27999" in fwrule.netsh_commands(27999)[1])

# ---------- 2. 端口解析（纯函数，中英文系统） ----------
ck("_rule_port 中文输出",
   fwrule._rule_port("  本地端口:        27610\n  协议:            TCP\n") == 27610)
ck("_rule_port 英文输出",
   fwrule._rule_port("  LocalPort:    27610\n") == 27610)
ck("_rule_port 解析不出返回 0（调用方按需重加，幂等无害）",
   fwrule._rule_port("没有端口信息") == 0)

# ---------- 3. 逃生阀 ----------
os.environ["CW_NO_FW_RULE"] = "1"
ck("CW_NO_FW_RULE=1 时 ensure 直接放行（测试不碰系统防火墙）",
   fwrule.ensure_fw_rules(27610) is True)
del os.environ["CW_NO_FW_RULE"]

# ---------- 4. 只读检查不炸 ----------
try:
    r = fwrule.rules_present(27610)
    ck("rules_present 返回 bool 且不抛", isinstance(r, bool), f"value={r}")
except Exception as e:
    ck("rules_present 返回 bool 且不抛", False, repr(e))

# ---------- 5. 接线 AST：start_agent 真调了 fwrule ----------
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "agent", "agent.py"), encoding="utf-8").read()
tree = ast.parse(src)
fn = next((n for n in ast.walk(tree)
           if isinstance(n, ast.FunctionDef) and n.name == "start_agent"), None)
ck("start_agent 存在", fn is not None)
if fn is not None:
    seg = ast.get_source_segment(src, fn) or ""
    ck("start_agent 里调了 ensure_fw_rules_async",
       "ensure_fw_rules_async" in seg)
    ck("start_agent 里双形态导入 fwrule（防脚本直跑 ImportError 被吞）",
       "from agent import fwrule" in seg and "import fwrule as _fwrule" in seg)

# ---------- 6. 同源锁：GUI 两处不许再出现裸 netsh 放行命令 ----------
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for rel in ("gui/agent_app.py", "gui/agent_quiet.py"):
    s = open(os.path.join(root, rel), encoding="utf-8").read()
    bad = [l.strip()[:60] for l in s.splitlines()
           if "advfirewall firewall add rule" in l]
    ck(f"{rel} 无裸 netsh 放行命令（必须走 agent/fwrule.py）",
       not bad, "; ".join(bad[:2]))

# ---------- 7. 真机功能（仅管理员；非管理员环境跳过是预期，不算失败） ----------
if fwrule.is_admin():
    try:
        ok = fwrule.ensure_fw_rules(27610)
        ck("管理员环境 ensure_fw_rules 真放行", ok is True)
        ck("放行后 rules_present 为真（幂等可重复跑）",
           fwrule.rules_present(27610) is True)
    except Exception as e:
        ck("管理员环境 ensure_fw_rules 真放行", False, repr(e))
else:
    print("SKIP 真机功能：当前非管理员（出厂环境预期如此，开机自启就是非提权）",
          flush=True)

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
sys.exit(1 if FAIL else 0)
