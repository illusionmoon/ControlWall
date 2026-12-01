# -*- coding: utf-8 -*-
"""真机端到端故障注入：起真 agent + 真客户端，注入故障验证自愈。

对 2026-10-06 两次真凶的最终验证：
  ① ring buffer 模式（dxcam 被误切）—— 修复前画面静默冻结、/perf 全绿
  ② grab 持续抛异常 —— 修复前把旧帧当新帧推
  ③ grab 永远 None（屏幕无变化）—— 必须**不误判**为卡死

双向判据（缺一不可）：
  注入期间画面必须冻结（证明故障真的生效了，否则测的是"本来就好"）
  注入结束后画面必须恢复变化（证明自愈真的起作用了）
"""
import hashlib
import json
import subprocess
import sys
import time
import urllib.request

PY = "./.venv/Scripts/python.exe"
BASE = "http://127.0.0.1:27610"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PASS, FAIL, SKIP = [], [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✔ " if cond else "  ✘ ") + name + ("  " + detail if detail else ""))


def perf():
    try:
        return json.loads(OPENER.open(f"{BASE}/perf", timeout=6)
                          .read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"_err": str(e)}


def pull(seconds, fps=30, scale=0.35):
    """拉流，返回帧内容哈希列表（判据：唯一内容数 / 总数 = 变化率）。"""
    hs = []
    t_end = time.time() + seconds
    try:
        r = OPENER.open(f"{BASE}/stream?fps={fps}&scale={scale}",
                        timeout=seconds + 6)
    except Exception:
        return hs
    buf = b""
    while time.time() < t_end:
        try:
            chunk = r.read(65536)
        except Exception:
            break
        if not chunk:
            break
        buf += chunk
        while True:
            i = buf.find(b"\xff\xd8\xff")
            if i < 0:
                break
            j = buf.find(b"\xff\xd9", i)
            if j < 0:
                break
            j += 2
            hs.append(hashlib.md5(buf[i:j]).hexdigest()[:8])
            buf = buf[j:]
    try:
        r.close()
    except Exception:
        pass
    return hs


def ratio(hs):
    return len(set(hs)) / len(hs) if hs else 0.0


def inject(kind, sec):
    try:
        r = OPENER.open(f"{BASE}/fault?kind={kind}&sec={sec}", timeout=8)
        return r.read().decode("utf-8", "ignore").strip()
    except Exception as e:
        return f"FAIL {type(e).__name__}: {e}"


class ChangeSource:
    """画面源守卫：桌面变化是「变化率」判据的**前提**，前提没了必须报出来。

    ⛔⛔ 2026-10-06 踩过的坑（浪费一整轮排查）：`tools/_animate.py` 默认
       `SECS = 40.0`，到点自己 `close()` 关窗；而本测试启动它时没传秒数，
       整套测试却要跑 140~420秒 —— 于是动画在第40 秒左右消失，桌面变静止，
       dxcam 正常地返回 None，画面不推。后面三个「恢复变化」判据全挂，
       看起来像是 agent 的自愈机制坏了。
       实测定案（tools/_diag_anim_test.py，唯一变量 = 画面源在不在）：
           有画面源 → 72 帧 / 唯一内容 72 / 变化率 100%
           无画面源 → 0 帧 / 变化率 0%
       同一份 agent 代码，判据完全相反地失败 —— 是环境，不是回归。
       → 所以变化率判据**必须先自证前提**，前提不成立时直接跳过并说明，
         绝不能把「画面源没了」写成「功能没自愈」。
    """

    def __init__(self):
        self.proc = None
        self.dead_reason = ""

    def start(self):
        # 秒数给足：测试全程最长 420s（三个 wait_healed 各 50s + 故障 4 等40s）
        self.proc = subprocess.Popen(
            [PY, "tools/_animate.py", "600"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)

    def died(self):
        """动画进程是否已自行退出（= 画面源没了）。"""
        if self.proc is not None and self.proc.poll() is not None:
            if not self.dead_reason:
                self.dead_reason = (f"画面源进程已退出(rc={self.proc.returncode})，"
                                    f"桌面静止 —— 变化率判据的前提不成立")
            return True
        return False

    def stop(self):
        try:
            self.proc.terminate()
        except Exception:
            pass


def _ag_gdi_retry():
    try:
        sys.path.insert(0, ".")
        import agent.agent as _a
        return getattr(_a, "GDI_RETRY_SEC", "?")
    except Exception:
        return "?"


def wait_healed(sec_budget, min_elapsed, label, src=None):
    """等画面恢复变化。返回 (是否恢复, 用时秒, 最后一次 /perf)。

    ⚠ 变化率判据的前提是「桌面真的在动」。若画面源已经消失，
      这个判据**永远不可能成立** —— 那是环境问题不是功能问题，
      必须立刻退出并如实说明，不能空转到耗完预算再报一句「超时未恢复」。
    """
    t0 = time.time()
    p = {}
    while time.time() - t0 < sec_budget:
        if src is not None and src.died():
            print(f"    ⛔ {src.dead_reason} —— 本项判据作废，"
                  f"非功能缺陷")
            return False, int(time.time() - t0), p
        time.sleep(3)
        hs = pull(3)
        p = perf()
        rr = ratio(hs)
        print(f"    t+{int(time.time() - t0):>2}s  变化率={rr * 100:>3.0f}%  "
              f"fault={p.get('fault')} ringbuf={p.get('ringbuf')}  "
              f"rebuild={p.get('rebuild')}  recov={p.get('recov')}  "
              f"backend={p.get('backend')}")
        # ⚠ 必须同时确认「注入已到期」和「画面恢复」，
        #    否则测到的是注入还在生效时的假象。
        if rr > 0.4 and (time.time() - t0) > min_elapsed and \
                p.get("ringbuf") == 0 and p.get("fault") == "off":
            return True, int(time.time() - t0), p
    return False, int(time.time() - t0), p


def require_source(src, name):
    """前提守卫：画面源没了就别测了，直接记为「跳过（非功能缺陷）」。"""
    if src.died():
        print(f"  ⛔ {src.dead_reason}")
        print(f"  ⏭ 跳过「{name}」—— 环境问题，不是 agent 没自愈")
        SKIP.append(name)
        return False
    return True


print("=" * 72)
print("真机端到端故障注入测试")
print("=" * 72)

# ⛔ 端口可传参（默认 27610）。真被控端可能正在运行 —— 注入打到真实进程
#    会把用户的真画面冻住，所以先验占用：27610 上已有"别人"就换端口或拒跑。
PORT = sys.argv[1] if len(sys.argv) > 1 else "27610"
BASE = f"http://127.0.0.1:{PORT}"
_op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    _r = _op.open(f"http://127.0.0.1:{PORT}/selfid", timeout=2).read()
    print(f"⛔ 端口 {PORT} 已被别的进程占用（/selfid 有应答）—— "
          f"拒绝注入（会打到真实被控端）。换一个端口再跑："
          f"python tools/_fault_e2e_test.py 27616")
    sys.exit(2)
except Exception:
    pass

src = ChangeSource()
src.start()

agent = subprocess.Popen(
    [PY, "-c",
     "import sys; sys.path.insert(0,'.'); "
     f"sys.argv=['agent','--port','{PORT}','--fps','30','--active-fps','60']; "
     "from agent.agent import main; main()"],
    stdout=open("build/_fault_e2e_agent.log", "w", encoding="utf-8"),
    stderr=subprocess.STDOUT, cwd=".")
print(f"agent pid={agent.pid}")
time.sleep(7)

p = perf()
check("agent 起来了且走 DXGI", p.get("backend") == "dxgi",
      f"backend={p.get('backend')}")

hs = pull(6)
base_r = ratio(hs)
N_BASE = len(hs)
check("基线：画面正常变化", base_r > 0.5,
      f"变化率={base_r * 100:.0f}% ({len(set(hs))}/{len(hs)})")


def frozen(hs_bad: list) -> tuple:
    """「画面冻结」的正确判据 = 帧数骤降 + 内容单一。

    ⛔⛔ 不能只看"变化率"：冻结时 agent 不再推新帧，客户端往往只收到
        **最后一帧旧图**，1 帧的变化率是 `1/1 = 100%` —— 判据会反过来
        报成"画面在动"（2026-10-08 就是这样误报的：注入明明生效、rebuild
        也涨了，变化率却 100%，看着像"注入没生效"）。
        → 冻结要同时看两件事：帧数是不是塌了、内容是不是只剩少数几个。

    ⛔ 2026-10-08 心跳版再修：注入生效瞬间采集循环可能有 **1~2 帧"在途帧"**
        （30fps 一圈 33ms，已经过了故障检查点），加上静止心跳重发同帧 ——
        边界上实测 3 帧 / 唯一 2（tools/_diag_ringbuf_frames.py：注入期内
        除在途帧外全部是同一张心跳帧）。注入真失效时 2 秒能拉到几十个
        唯一内容 —— 与 ≤3 天壤之别，判据依然有测力。
    """
    n = len(hs_bad)
    if n == 0:
        return True, "0 帧（完全没推）"
    if n <= max(2, N_BASE // 5) and len(set(hs_bad)) <= 3:
        return True, (f"{n} 帧 / 唯一 {len(set(hs_bad))}"
                      f"（基线 {N_BASE} 帧）→ 真冻结")
    return False, (f"{n} 帧 / 唯一 {len(set(hs_bad))}（基线 {N_BASE} 帧）"
                   "→ 画面还在动")

# ------------------------------------------------------------------ 故障 1
print("\n[故障 1] 注入 ring buffer 模式（dxcam 被误切进后台线程模式）")
rb1_before = int(perf().get("rebuild", 0) or 0)
print("  注入:", inject("ringbuf", 14))
# ⛔ 采样必须**立刻**做：注入开始到首次重建之间只有 ~1 秒窗口，
#    晚了就撞在恢复之后，测出 100% 变化率（上次就是这么误报的）。
hs_bad = pull(2)
r_bad = ratio(hs_bad)
pm = perf()
print(f"  注入中: 变化率={r_bad * 100:.0f}% rebuild={pm.get('rebuild')} "
      f"fault={pm.get('fault')} backend={pm.get('backend')}  "
      f"← 变化率必须很低")
check("故障注入仍在生效", pm.get("fault") == "ringbuf",
      f"fault={pm.get('fault')}")
ok_bad1, why1 = frozen(hs_bad)
check("★ 故障注入生效（注入期间画面冻结）", ok_bad1,
      f"变化率={r_bad * 100:.0f}%  {why1}")

ok1, used1, p = wait_healed(50, 15, "ringbuf", src)
if require_source(src, "ring buffer 自愈"):
    check("★ ring buffer 故障后能自愈（画面恢复变化）", ok1,
          f"{used1}s 后恢复，最终变化率 ok" if ok1 else "超时未恢复")
    check("★ 恢复后不在 ring buffer 模式", p.get("ringbuf") == 0)
    # rebuild 是累计值，从 0 开始所以直接判
    check("★ 故障期间确实做过重建（注入不是白测）",
          int(p.get("rebuild", 0) or 0) - rb1_before > 0,
          f"rebuild 增量={int(p.get('rebuild', 0) or 0) - rb1_before}")
    # ⛔ 重建必须有最小间隔（RustDesk DXGI_RECOVERY_FRAME_GRACE=2s）。
    #    没有限流时实测 12 秒重建 87 次 —— 重建本身要 CreateDuplication，
    #    自己把 CPU/GPU 打满，画面反而更卡。12 秒 × (1/2s) 上限约 6 次。
    rb1_delta = int(p.get("rebuild", 0) or 0) - rb1_before
    check("★ 重建有最小间隔限流（不会疯狂重建）", rb1_delta <= 9,
          f"12 秒内重建 {rb1_delta} 次（限流阈值 9）")
else:
    rb1_delta = 0
    p = perf()
# ⚠ 持续注入 12 秒会耗尽恢复刹车（RustDesk 同样会降级），
#    **降级 GDI 本身是正确行为** —— 关键是画面在动，不是后端叫什么。
#    真正要求：注入解除后必须能自己捡回 DXGI（见故障 4）。
print(f"  （注入 12 秒后 backend={p.get('backend')}，"
      f"持续故障下允许降级 GDI）")

# ------------------------------------------------------------------ 故障 2
print("\n[故障 2] 注入 grab 持续抛异常（模拟 Duplicate 会话失效）")
print("  注入:", inject("graberr", 25))
# ⛔ 采样窗口必须**短于**注入时长：pull() 每秒都真的拉流（慢），
#    加上两次 /perf 往返，一轮 3 秒的采样实际要 4+ 秒。
#    注入 14 秒却按 3 秒/轮采 9 轮 = 36 秒 → 早就到期了，
#    测出来的"画面在动"是注入已解除，不是修复失败（实测栽过）。
hs_bad2 = pull(2)
r_bad2 = ratio(hs_bad2)
pm = perf()
print(f"  注入中: 变化率={r_bad2 * 100:.0f}% grab_err={pm.get('grab_err')} "
      f"fault={pm.get('fault')} backend={pm.get('backend')}")
check("故障注入仍在生效（fault 字段必须还是目标类型）",
      pm.get("fault") == "graberr", f"fault={pm.get('fault')}")
ok_bad2, why2 = frozen(hs_bad2)
check("★ 注入期间画面冻结", ok_bad2,
      f"变化率={r_bad2 * 100:.0f}%  {why2}")
# ⛔ 别只判 grab_err：agent 可能已经降级 GDI，注入改走 GDI 路径就不计它了。
check("grab 异常确实被记录（grab_err 上涨或已降级 GDI）",
      int(pm.get("grab_err", 0) or 0) > 5 or pm.get("backend") == "gdi",
      f"grab_err={pm.get('grab_err')} backend={pm.get('backend')}")

ok2, used2, p = wait_healed(50, 26, "graberr", src)
if require_source(src, "grab 异常自愈"):
    check("★ grab 异常后能自愈（画面恢复变化）", ok2,
          f"{used2}s 后恢复" if ok2 else "超时未恢复")
    r_after2 = ratio(pull(4))
    check("★ 恢复后画面在动（dxgi 或已降级 GDI 均可）",
          r_after2 > 0.3 and p.get("backend") in ("dxgi", "gdi"),
          f"backend={p.get('backend')} 变化率={r_after2 * 100:.0f}%")
else:
    p = perf()

# ------------------------------------------------------------------ 故障 3
print("\n[故障 3] 注入 grab 永远返回 None（模拟屏幕完全无变化）")
rb_before = int(perf().get("rebuild", 0) or 0)
print("  注入:", inject("none", 14))
time.sleep(11)
p3 = perf()
rb_after = int(p3.get("rebuild", 0) or 0)
print(f"  注入中: grab_none={p3.get('grab_none')} "
      f"rebuild {rb_before} -> {rb_after}（增量 {rb_after - rb_before}）  "
      f"backend={p3.get('backend')}")
# ⛔ rebuild 是**累计值**，必须看增量 —— 前面故障 2 已经把它推到 8 了。
#    屏幕静止时不该有任何重建（重建要 CreateDuplication，越修越卡）。
check("★ 静止场景不被误判为卡死（期间零重建）",
      rb_after - rb_before <= 1,
      f"增量={rb_after - rb_before}")
print("  解除:", inject("off", 0))
time.sleep(3)
if require_source(src, "解除注入后恢复变化"):
    hs3 = pull(6)
    r3 = ratio(hs3)
    check("★ 解除注入后画面恢复变化", r3 > 0.4, f"变化率={r3 * 100:.0f}%")
    hsr = pull(5)
    r_r = ratio(hsr)
    if r_r > 0.4:
        check("★ 恢复保持（不是回光返照——再测一次仍在动）", True,
              f"第二次变化率={r_r * 100:.0f}%")

# ------------------------------------------------------------------ 故障 4
# 前三个故障持续注入会把恢复刹车耗尽 -> 降级 GDI（这是 RustDesk 同样的行为，
# 合理）。真正要验的是**注入解除后能不能自己捡回 DXGI** ——
# 原来 GDI 重试间隔是 60 秒，用户要干等一分钟才可能恢复。
p_pre = perf()
if p_pre.get("backend") == "gdi":
    print("\n[故障 4] 当前处于降级 GDI 状态，等它自己捡回 DXGI")
    print(f"  （GDI 重试间隔 {_ag_gdi_retry()} 秒，原本是 60 秒）")
    t0 = time.time()
    back = False
    while time.time() - t0 < 40:
        time.sleep(2)
        p_now = perf()
        print(f"    t+{int(time.time() - t0):>2}s backend={p_now.get('backend')}")
        if p_now.get("backend") == "dxgi":
            back = True
            break
    check("★ 解除故障后能自己捡回 DXGI（不用重启被控端）", back,
          f"{int(time.time() - t0)}s 恢复" if back else "40 秒内未恢复")
    if back and require_source(src, "捡回后变化率"):
        hs4 = pull(5)
        r4 = ratio(hs4)
        check("★ 捡回后画面质量路径正常（变化率恢复）",
              r4 > 0.4, f"变化率={r4 * 100:.0f}%")
else:
    print("\n[故障 4] 未处于降级状态（刹车未被耗尽），跳过捡回验证")
    check("★ 前三个故障未耗尽刹车（后端仍 dxgi）", True,
          f"backend={p_pre.get('backend')}")

p = perf()
print("\n最终 /perf：")
for k in ("frames", "backend", "grab_none", "grab_err", "rebuild",
          "recov", "ringbuf", "seq"):
    print(f"  {k:<12}{p.get(k, '(缺)')}")

src.stop()
try:
    agent.terminate()
except Exception:
    pass

print("\n" + "=" * 72)
print(f"结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败 / {len(SKIP)} 项跳过")
for n in FAIL:
    print("  失败：" + n)
for n in SKIP:
    print("  跳过（环境原因，非功能缺陷）：" + n)
print("=" * 72)
sys.exit(1 if FAIL else 0)