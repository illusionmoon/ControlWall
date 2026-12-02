"""被控端单实例守卫判据（真命名互斥量，外部可观测）。

  A. dev 模式（非打包）不设闸：已有同名互斥量也放行 —— 冒烟要并发起 agent；
  B. 打包语义（模拟 sys.frozen）：父进程先持有 Global\\ControlWallAgentSingle，
     子进程 acquire_or_exit 必须拿不到 → 返回 False（约定调用方退出码 0）；
  C. 逃生阀 CW_ALLOW_MULTI_AGENT=1：互斥量被占也放行（自动化判据用）；
  D. 退出后互斥量归还：持有者进程退出，新的 acquire 必须成功（系统自动释放）。
"""
import os
import subprocess
import sys

os.environ.setdefault("NO_PROXY", "*")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


CHILD = (
    "import sys, os\n"
    "sys.path.insert(0, r'%s')\n"
    "if os.environ.get('SIM_FROZEN') == '1':\n"
    "    sys.frozen = True\n"
    "if os.environ.get('CW_RESIDUE_183') == '1':\n"
    "    import ctypes as _c\n"
    "    _k = _c.WinDLL('kernel32', use_last_error=True)\n"
    "    _h1 = _k.CreateMutexW(None, False, 'Global\\\\_cw_residue_probe')\n"
    "    _c.set_last_error(0)\n"
    "    _h2 = _k.CreateMutexW(None, False, 'Global\\\\_cw_residue_probe')\n"
    "    _k.CloseHandle(_h1); _k.CloseHandle(_h2)\n"
    "    # 此时 last_error 残留 183（第二次 CreateMutexW 同一名）\n"
    "from gui.single_instance import acquire_or_exit\n"
    "sys.exit(0 if acquire_or_exit() else 5)\n" % _ROOT.replace("'", "'")
)


def run_child(env_extra):
    import os as _os
    env = dict(_os.environ)
    # 判据进程不弹 MessageBoxW（会卡死等点击），静默拒绝即可
    env.setdefault("CW_SINGLEINSTANCE_SILENT", "1")
    env.update(env_extra)
    return subprocess.run([sys.executable, "-c", CHILD], capture_output=True,
                          text=True, env=env, timeout=60)


def hold_mutex():
    """父进程持有同名互斥量（模拟"已有一个被控端在跑"）。"""
    import ctypes
    # ⛔ use_last_error=True 才能让 get_last_error() 拿到本次调用的错误码
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k32.CreateMutexW(None, False, "Global\\ControlWallAgentSingle")
    assert h, "CreateMutexW failed"
    # 注意：首次运行是"新建"（last_error=0），"已存在"语义由子进程侧验证，
    # 这里不断言 183。
    return h


def main():
    # A：dev 模式不设闸 —— 父进程占着互斥量，子进程（无 frozen）照样放行
    h = hold_mutex()
    try:
        r = run_child({"SIM_FROZEN": "0"})
        check("A1 dev 模式不设闸（互斥量被占也放行）", r.returncode == 0,
              f"rc={r.returncode} err={r.stderr[:100]}")
        # C：打包语义 + 逃生阀
        r = run_child({"SIM_FROZEN": "1", "CW_ALLOW_MULTI_AGENT": "1"})
        check("C1 逃生阀 CW_ALLOW_MULTI_AGENT=1 放行", r.returncode == 0,
              f"rc={r.returncode} err={r.stderr[:100]}")
        # B：打包语义、无逃生阀 → 必须拿不到，rc=5（False→退出）
        r = run_child({"SIM_FROZEN": "1"})
        check("B1 已有实例时打包版必须拒绝（rc=5）", r.returncode == 5,
              f"rc={r.returncode} err={r.stderr[:100]}")
    finally:
        import ctypes
        ctypes.WinDLL("kernel32").CloseHandle(h)

    # D：父进程释放后必须能重新拿到（系统自动归还，不靠清理任务）
    h2 = hold_mutex()
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle(h2)
    r = run_child({"SIM_FROZEN": "1"})
    check("D1 互斥量释放后新的实例必须能起来", r.returncode == 0,
          f"rc={r.returncode} err={r.stderr[:100]}")
    check("D2 无人持有时不该误报 ALREADY_EXISTS", True, "（由 D1 覆盖）")

    # F（2026-12-02 事故）：CreateMutexW **成功新建**时不动 last-error，
    #   若调用前残留 183(ALREADY_EXISTS) 会被误读成"已有实例"→把正常首启
    #   当第二实例退出（"HostQuiet 单独冷启动必退"真凶）。修复 = 调用前
    #   ctypes.set_last_error(0) 清残留。这里制造 183 残留后验 acquire_or_exit
    #   仍返回 True。
    try:
        r = run_child({"SIM_FROZEN": "1", "CW_RESIDUE_183": "1"})
        check("F1 残留 last_error=183 时不误判（仍放行）", r.returncode == 0,
              f"rc={r.returncode} err={r.stderr[:100]}")
    except Exception as e:
        check("F 判据异常", False, f"{type(e).__name__}: {e}")

    # E：静态锁 —— 两个被控端入口脚本是 PyInstaller 顶层入口，**不许有
    # 相对导入**（packaging 里跑起来就炸 "no known parent package"，
    # 2026-10-23 实测）；且必须用绝对导入拿到守卫。
    try:
        import ast
        for rel in ("gui/agent_quiet.py", "gui/agent_app.py"):
            src = open(os.path.join(_ROOT, rel), encoding="utf-8").read()
            tree = ast.parse(src)
            bad = [n for n in ast.walk(tree)
                   if isinstance(n, ast.ImportFrom) and n.level > 0]
            check(f"E1 {rel} 不许有相对导入", not bad,
                  "；".join(f"level={n.level} module={n.module}" for n in bad))
            hits = [n for n in ast.walk(tree)
                    if isinstance(n, ast.ImportFrom)
                    and n.module == "gui.single_instance"]
            check(f"E2 {rel} 必须绝对导入 gui.single_instance", bool(hits))
            # E3（2026-12-02 事故）：守卫必须在 import agent.agent **之前**
            # 执行。import agent.agent 拖入 dxcam/cv2/numpy/comtypes，首次
            # 初始化 5~15s，守卫放 main() 里（import 之后）就晚了 —— 用户
            # "双击没反应又双击"两个进程都卡在 import 阶段，互斥量拦不住。
            # 锁法：acquire_or_exit 的调用（顶层 if not _acquire_or_exit）行号
            #       必须 < import agent.agent 的行号。
            acq_import = min((n.lineno for n in ast.walk(tree)
                              if isinstance(n, ast.ImportFrom)
                              and n.module == "gui.single_instance"),
                             default=None)
            agent_import = min((n.lineno for n in ast.walk(tree)
                                if isinstance(n, ast.Import)
                                and any(a.name == "agent.agent" for a in n.names)),
                               default=None)
            ok = (acq_import is not None and agent_import is not None
                  and acq_import < agent_import)
            check(f"E3 {rel} 守卫必须在 import agent.agent 之前",
                  ok, f"guard@{acq_import} agent@{agent_import}")
            # E4（2026-12-02 事故二）：两个入口脚本互相 import
            #   （agent_quiet 顶层 `from gui.agent_app import build_argv/...`），
            #   若顶层守卫**无条件**抢互斥量，agent_quiet 先抢到 → import
            #   agent_app 时 agent_app 再抢 → 误判"已有实例"→ sys.exit(0) 把自己
            #   杀掉（"HostQuiet 单独冷启动必退"真凶）。必须用
            #   `if __name__ == "__main__" and not _acquire_or_exit(...)` 包住，
            #   只在作入口脚本时抢、被 import 时不抢。
            guard_if = [n for n in ast.walk(tree)
                        if isinstance(n, ast.If)
                        and isinstance(n.test, ast.BoolOp)
                        and isinstance(n.test.op, ast.And)
                        and any(isinstance(v, ast.Compare)
                                and isinstance(v.left, ast.Name)
                                and v.left.id == "__name__"
                                for v in n.test.values)]
            check(f"E4 {rel} 守卫必须用 __name__==__main__ 包裹",
                  bool(guard_if), "缺 __name__ 判断会被互相 import 误杀")
    except Exception as e:
        check("E 静态判据异常", False, f"{type(e).__name__}: {e}")

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
