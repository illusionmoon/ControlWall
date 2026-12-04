"""入口冷启动判据（2026-10-23 固化）：每个 GUI 入口真跑几秒再杀。

背景：wall_main 加看门狗时把 QTimer(app) 放在 QApplication 之前 →
UnboundLocalError，墙直接起不来。**py_compile 查不出未绑定名**，smoke 的
import 层测试也测不出（只 import 不跑 main）——只有把 main() 真跑起来才知道。

覆盖三个入口（offscreen、杀进程前留足启动时间）：
  1. wall_main.py --no-scan     断言 stage 日志到达 "show() done, exec"
  2. gui.agent_app.main()       （--port 改道，避免撞用户在跑的真 agent）
  3. gui.agent_quiet.main()
共同断言：输出里**不许出现** UnboundLocalError / NameError / ImportError /
ModuleNotFoundError —— 入口类的"名字解析/导入序"错误一律拦下。
⛔ frozen 的真 exe 冷启动仍是手工纪律：改了哪个入口就冷启动哪个 exe。
"""
import os
import subprocess
import sys
import time

os.environ.setdefault("NO_PROXY", "*")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PASS, FAIL = [], []
_BAD = ("UnboundLocalError", "NameError", "ImportError",
        "ModuleNotFoundError")


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  ★ {name}   {detail}", flush=True)


def run_entry(args, env_extra, seconds, marker="", wait_s=0.0):
    """起入口 → 等 seconds 秒（或等 stage 里出现 marker，最多 wait_s 秒）→ 杀掉。

    返回 (输出全文, stage 日志内容或 '')。

    ⛔ 为什么不能只靠固定 seconds：实测同一份代码从进程启动到 "show() done,
       exec" 是 6.2~10.8s（磁盘/杀软/负载都在影响），固定 9s 会随机假红
       （smoke 里连挂三次、单独跑三次全过）。改成**轮询 marker**：断言不变
       （仍必须真的到达 exec），只是不再用固定的墙钟去赌机器快慢。
    """
    import tempfile
    tmp = tempfile.mkdtemp(prefix="cw_entry_smoke_")
    env = dict(os.environ)
    env.update({
        "QT_QPA_PLATFORM": "offscreen",
        "QT_QPA_FONTDIR": r"C:\Windows\Fonts",
        "CW_NO_AUTOSTART_ASK": "1",
        "CW_ALLOW_MULTI_AGENT": "1",
        "NO_PROXY": "*",
        "TEMP": tmp,                      # wall_main 的 stage 日志导去临时目录
        "CW_SINGLEINSTANCE_SILENT": "1",
    })
    env.update(env_extra)
    p = subprocess.Popen(args, cwd=_ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace")
    sp = os.path.join(tmp, "CameraWall_wall_crash.log")
    t0 = time.time()
    deadline = time.time() + max(seconds, wait_s)
    while time.time() < deadline:
        if marker:
            try:
                if os.path.exists(sp) and marker in open(
                        sp, encoding="utf-8", errors="replace").read():
                    break
            except Exception:
                pass
        elif time.time() - t0 >= seconds:
            break
        time.sleep(0.1)
    p.kill()
    try:
        out = p.communicate(timeout=10)[0] or ""
    except Exception:
        out = ""
    stage = ""
    if os.path.exists(sp):
        stage = open(sp, encoding="utf-8", errors="replace").read()
    return out, stage


def scan(out, stage, tag):
    hits = [b for b in _BAD if b in out]
    check(f"{tag} 输出无入口类错误", not hits,
          f"hits={hits} out={out[:200]!r}")
    return hits


def main():
    # 1) wall_main：必须真跑到事件循环（2026-10-23 的 UnboundLocalError
    #    正好死在 QApplication 与 exec 之间，只有跑到 exec 才算过）
    # ⛔ 轮询 "show() done, exec"（最多 25s）而不是固定 9s：实测同代码
    #    6.2~10.8s 才到 exec，固定窗口随机假红（smoke 里连挂、单独跑全过）。
    #    断言不变，只是不再拿机器快慢赌。
    out, stage = run_entry(
        [sys.executable, os.path.join(_ROOT, "wall_main.py"), "--no-scan"],
        {}, 9, marker="show() done, exec", wait_s=25)
    scan(out, stage, "wall_main")
    check("wall_main 到达事件循环（show() done, exec）",
          "show() done, exec" in stage, stage[-160:])

    # 2) agent_app（面板被控端）：--port 改道防撞真 agent
    out, _ = run_entry(
        [sys.executable, "-c",
         "import sys; sys.argv=['x','--startup','--port','27997',"
         "'--no-discovery']; "
         "sys.path.insert(0, r'%s'); from gui import agent_app; "
         "agent_app.main()" % _ROOT],
        {"QT_QPA_PLATFORM": "offscreen"}, 9)
    scan(out, "", "agent_app")

    # 3) agent_quiet（静默被控端）：同理
    out, _ = run_entry(
        [sys.executable, "-c",
         "import sys; sys.argv=['x','--port','27996','--no-discovery']; "
         "sys.path.insert(0, r'%s'); from gui import agent_quiet; "
         "agent_quiet.main()" % _ROOT],
        {"QT_QPA_PLATFORM": "offscreen"}, 9)
    scan(out, "", "agent_quiet")

    print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
