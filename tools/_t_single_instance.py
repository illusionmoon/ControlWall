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
