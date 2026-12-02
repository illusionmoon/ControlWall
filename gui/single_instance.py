"""被控端单实例守卫（2026-10-22：实测一台机器能同时挂 3 个 HostQuiet）。

多开的实际后果：只有 1 个实例抢到 27610 端口在服务，其余全是**抢不到端口的
僵尸**——白吃 GPU/CPU（各持一个 dxcam 采集器）、还让"更新被控端"时文件被
多个进程占着换不掉。所以语义就是"一台机器一个被控端"。

设计：
  ⛔ 只在**打包版**生效：dev 用 `python agent/agent.py` 起多进程做冒烟，
     设了闸全被挡（判据环境必须能并发起 agent）。
  ⛔ 互斥量用 `Global\\` 前缀按**机器**算：不分 Host/Quiet、不分 exe 目录 ——
     面板版和静默版也是同一个"被控端"，不该同时跑。
  逃生阀：`CW_ALLOW_MULTI_AGENT=1`（自动化判据要并发多实例时用）。
  第二实例：MessageBoxW 说清原因后由调用方退出（退出码 0，不算崩溃）。
"""
import os
import sys

_MUTEX_NAME = "Global\\ControlWallAgentSingle"
_handle = None          # 进程存活期间保持持有（被回收=互斥量失效）


def _msg_box(title: str, text: str) -> None:
    try:
        import ctypes
        # 静默版是无窗进程，但 windowed exe 弹 MessageBoxW 没问题；
        # 任何失败都吞掉 —— 提示失败绝不能影响退出流程。
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)
    except Exception:
        pass


def acquire_or_exit(app_title: str = "ControlWall 被控端") -> bool:
    """拿到单实例互斥量返回 True；已有实例在跑则提示并返回 False。

    调用方（agent_app / agent_quiet 的 main）拿到 False 必须 `sys.exit(0)`。
    """
    if os.environ.get("CW_ALLOW_MULTI_AGENT") == "1":
        return True
    if not getattr(sys, "frozen", False):
        return True                     # dev 模式不设闸（冒烟要并发起 agent）
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # ⛔ CreateMutexW **成功新建**互斥量时不会动 last-error，GetLastError()
    #    返回的是"上一个内核调用"的残留码。父进程（尤其 import psutil、
    #    遍历进程等做大量 Win32 调用）可能留下 183(ALREADY_EXISTS) → 被
    #    误判成"已有实例"，把正常的首次启动当第二实例杀掉（2026-12-02
    #    "一个被控变两个"修复后又冒出"HostQuiet 单独冷启动必退"的真凶）。
    #    必须先 SetLastError(0) 清残留，再调 CreateMutexW，才拿得到真实结果。
    ctypes.set_last_error(0)
    h = k32.CreateMutexW(None, False, _MUTEX_NAME)
    if h and ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
        # ⛔ CW_SINGLEINSTANCE_SILENT=1：不弹框（自动化判据进程会卡在
        #    MessageBoxW 等人点确定）；提示只是体验，不是流程依赖。
        if os.environ.get("CW_SINGLEINSTANCE_SILENT") != "1":
            _msg_box(app_title,
                     "被控端程序已在运行（本机只允许开一个）。\n\n"
                     "本次启动将退出。若要重启服务，请先退出正在运行的被控端"
                     "（或用主控端「退出所有被控端程序」），再重新打开。")
        return False
    globals()["_handle"] = h        # 持有句柄；进程退出时系统自动释放
    return True
