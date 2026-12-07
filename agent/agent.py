# -*- coding: utf-8 -*-
"""ControlWall 被控端 Agent
====================================================================
跑在被控电脑（2~7 号机）上，把这台机器变成屏幕墙的一个"格子"：

  GET  /stream     -> MJPEG 实时桌面流（boundary=camerawall，与 CameraWall 服务一致）
  GET  /snapshot   -> 当前帧 JPEG
  GET  /info       -> {host, screen:[w,h], version}
  POST /input      -> 键鼠注入（JSON，见下方 OPS）

设计要点：
  * 纯 stdlib + Pillow + pynput，零配置，局域网免验证（与项目约定一致）
  * 全响应带 CORS 头 —— 控制端浏览器可以跨源直接 POST /input
  * 采集线程固定节拍（默认 12fps），缩放 0.75 / 质量 70，可查询参数覆盖
  * 坐标协议：控制端发送 归一化坐标 x,y ∈ [0,1]，agent 乘以实际屏幕分辨率注入
    —— 控制端无需知道被控端分辨率，letterbox/缩放随意
  * 防卡键看门狗（成熟 VNC 同款，双口径）：
      - 完全失声 6s（任何事件都没有）-> 自动松开所有按住的键/钮
      - 有键钮按住、且距最后一次“按下”超过 10s、近 2s 无事件 -> 也松开
        （专门修“拖出窗口丢了 mouseup，却还在发 move”导致的鼠标永久按住）
  * 可选口令 --token：设置后所有 /input 指令必须携带，防局域网内第三方劫持

启动：python agent.py [--port 27610] [--fps 10] [--quality 60] [--scale 0.6] [--token xxx]
"""
from __future__ import annotations

import argparse
import atexit
import base64
import hashlib
import io
import json
import os

# ⛔⛔⛔ 2026-10-09 CPU 占用 85% 的第一大真凶（必须在这里、任何科学计算库
#    import 之前设置）：numpy 2.5.3 自带的 OpenBLAS 会按逻辑核数拉起线程池
#    （本机 12 核 = 11 个 worker），而 dxcam 每帧的像素处理 / 我们的 ufunc
#    运算虽然**根本不走 BLAS**，却会反复"惊扰"池子 —— worker 进入忙等自旋。
#    实测（tools/_cpu_iso.py + psutil.threads）：空闲态 8fps 采集时 12 个原生
#    线程各烧 ~1000s CPU，进程占 66% 全机（任务管理器同口径）；设为 1 后
#    同样循环 8 秒总 CPU 从 12+ 核秒掉到 1.6 核秒（0.2 核）。
#    py-spy 看不见它们（纯原生自旋线程、不在任何 Python 帧上）—— 这就是
#    "热点采样只显示 1 核、任务管理器却 85%" 的矛盾来源。
#    本项目对 numpy 只做逐像素运算，从不做线性代数，1 线程池零损失。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import queue
import socket
import struct
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 让本模块既能被 GUI 作为子模块 import（agent.agent），也能当脚本直接跑。
# 不加这行，作为子模块导入时 `import pad / macro` 会找不到同目录文件。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
# 项目根也要进 path：cwmf.py 在根目录（被控端/主控端共用的纯 ctypes
# MF 编解码模块）。exe 里所有模块平铺在解包目录，这行无害。
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 中文 Windows 控制台默认 GBK：任何 print 含 emoji / 罕见字符都会抛
# UnicodeEncodeError，在冻结 exe 里会直接让 start_agent() 崩掉、HTTP 服务起不来。
# 统一把标准流改成 utf-8 + replace 容错，从根上杜绝这类崩溃。
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from PIL import Image, ImageGrab


# ---------------------------------------------------------------- 黑匣子
# ⛔⛔ 2026-12-04 生产事故：ControlWallHost.exe 跑 1~2 小时后整个进程消失，
#    Windows 事件日志只有一行 `Application Error / _ctypes.pyd / 0xc0000005`，
#    **一句 Python 栈都没有**。原因有三：
#      ① 访问冲突（AV）不是 Exception，try/except 抓不到；
#      ② 被控端进程**没装 faulthandler**（主控墙装了，被控端漏了）；
#      ③ Quiet 版 console=False，sys.stderr 是 None，所有 print/traceback 全丢。
#    这导致连"哪个线程、哪一行"都不知道，只能靠代码考古。
#    这里补齐：faulthandler 全线程栈 + stderr 落盘 + 每会话 build 横幅。
_CRASH_LOG = os.environ.get("CW_CRASH_LOG") or os.path.join(
    __import__("tempfile").gettempdir(), "CameraWall_agent_crash.log")


class _Tee:
    """stdout/stderr 双写：日志文件 + 原流（frozen 无控制台时原流为 None）。"""

    def __init__(self, path: str, orig=None) -> None:
        self._f = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
        self._orig = orig

    def write(self, s):
        try:
            self._f.write(s)
        except Exception:
            pass
        if self._orig is not None:
            try:
                self._orig.write(s)
            except Exception:
                pass
        return len(s)

    def writelines(self, lines):
        for x in lines:
            self.write(x)

    def flush(self):
        for x in (self._f, self._orig):
            try:
                if x is not None:
                    x.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        if self._orig is not None and hasattr(self._orig, "fileno"):
            return self._orig.fileno()
        raise OSError("Tee has no fileno")


def _install_crash_log() -> None:
    """装黑匣子（幂等；任何异常都不许影响服务）。"""
    try:
        import faulthandler
        # 日志超过 2MB 就滚一份，避免长期运行无限增长
        try:
            if os.path.getsize(_CRASH_LOG) > 2 * 1024 * 1024:
                os.replace(_CRASH_LOG, _CRASH_LOG + ".1")
        except Exception:
            pass
        f = open(_CRASH_LOG, "a", encoding="utf-8", errors="replace", buffering=1)
        try:
            from version import BUILD_ID as _b
        except Exception:
            _b = "dev"
        # ⛔ 会话横幅：跨版本追加同一份文件，分析时**必须先按 build 归版**
        f.write(f"\n===== ControlWall agent build {_b} start "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} "
                f"=====\n")
        f.flush()
        faulthandler.enable(file=f, all_threads=True)
        # ⛔ 只在「没有控制台」时才接管 sys.stdout/stderr（frozen console=False
        #    时它们是 None，print/traceback 全丢）。dev / 冒烟里控制台是好的，
        #    接管会让输出双写、破坏冒烟的输出解析。
        if sys.stderr is None:
            sys.stderr = _Tee(_CRASH_LOG, None)
        if sys.stdout is None:
            sys.stdout = _Tee(_CRASH_LOG, None)
        _orig_hook = sys.excepthook

        def _hook(t, v, tb):
            try:
                traceback.print_exception(t, v, tb)
            except Exception:
                pass
            try:
                _orig_hook(t, v, tb)
            except Exception:
                pass

        sys.excepthook = _hook
        print(f"[crashlog] 黑匣子已启用（build={_b}）：{_CRASH_LOG}", flush=True)
    except Exception as e:                     # pragma: no cover
        print(f"[crashlog] 启用失败（不影响服务）：{e}", flush=True)


_install_crash_log()

# H.264 硬编（「原画 60fps」）：MF NVENC + D3D11 计算着色器色彩转换。
# ⛔ cwmf（项目根，纯 ctypes）与 mfenc（本目录）都不引入新重量级依赖；
#    dxcam 已经在用 comtypes，mfenc 只是复用它的设备与接口定义。
try:
    import cwmf as _cwmf
    import mfenc as _mfenc
    _H264_OK = _cwmf.h264_supported()
except Exception as _e:                       # pragma: no cover
    _cwmf = None
    _mfenc = None
    _H264_OK = False
    print(f"[h264] 硬编不可用：{_e}", flush=True)

# 虚拟手柄（ViGEm）—— 惰性使用，驱动不存在时本模块导入也不失败
try:
    import pad as _padmod
except Exception:                       # pragma: no cover
    _padmod = None

# --- DPI 一致性（Windows 缩放 125%/150% 时坐标错位的经典坑） --------------
# ImageGrab 取的是物理像素；让本进程也声明 DPI-Aware，则 pynput 的
# Get/SetCursorPos 同样是物理像素 —— 两端坐标系统一，注入坐标才不会偏。
try:
    import ctypes
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

# ---------------------------------------------------------------- 参数
AP = argparse.ArgumentParser(description="ControlWall 被控端 agent")
# 默认参数按“屏幕墙多机同看”场景调优：1080p 桌面 / 0.6 缩放 / q60
# 帧率自适应：没人操作时 --fps（省带宽），一旦有人动键鼠立刻升到 --active-fps
AP.add_argument("--port", type=int, default=27610)
AP.add_argument("--fps", type=int, default=8, help="空闲帧率（默认 8）")
AP.add_argument("--active-fps", type=int, default=30,
                help="有人操作时的帧率（默认 30；60 会把 CPU 吃到 ~25%，"
                     "实际受编码速度限制）")
AP.add_argument("--quality", type=int, default=85,
                help="JPEG 质量（默认 85；控制窗可实时改）")
# 采集固定全分辨率：缩放交给每个客户端自己要（?scale=0.5 半尺寸）。
# ⛔ 以前默认 0.6 —— 用户报"画质太差"的主因：控制窗也被迫看 1152x648。
AP.add_argument("--scale", type=float, default=1.0,
                help="采集端缩放（默认 1.0 = 原生分辨率）")
AP.add_argument("--backend", choices=["auto", "dxgi", "gdi"], default="auto",
                help="采集后端：dxgi=Desktop Duplication(~0.5ms) / gdi=BitBlt(~45ms)")
# ⛔ 已移除 --input-backend interception：Interception 是内核过滤驱动，
#    未 WHQL 签名、要管理员装 + 重启，且 Secure Boot 严格时装不上。
#    项目定调只做「键鼠走 SendInput + 手柄走 ViGEmBus」两条路。
AP.add_argument("--macro-hotkey", type=str, default="",
                help="本机宏热键，如 '<ctrl>+<alt>+<f8>' 录 / '<ctrl>+<alt>+<f9>' 播"
                     "（两个用逗号分隔；留空=不用热键，主控触发即可）")
# 可选：设置后所有 /input 指令必须带 {"token": "..."} —— 防止局域网内第三方劫持
AP.add_argument("--token", type=str, default="", help="控制口令（可空=免验证）")
AP.add_argument("--no-pad", action="store_true", help="不启用虚拟手柄")
AP.add_argument("--pad-hz", type=int, default=125, help="虚拟手柄心跳频率")
# 局域网发现：主控端不用手填 IP 也能扫描到本机（UDP 广播应答，端口 27611）
AP.add_argument("--no-discovery", action="store_true",
                help="不响应局域网发现（主控端只能手动填 IP）")
AP.add_argument("--discovery-port", type=int, default=27611,
                help="局域网发现用的 UDP 端口（默认 27611）")
# 设备名：主控端列表/墙格子上显示的名字（向日葵/UU 同款）。
# 留空则用计算机名 —— 而计算机名常常是 "DESKTOP-XXXX" / "61CF93053869CD4" 这种
# 认不出是谁的串，所以默认让用户自己起个能认的名字。
AP.add_argument("--name", type=str, default="",
                help="本机显示名（主控端扫描列表里显示；留空=用计算机名）")
AP.add_argument("--install-vigembus", action="store_true",
                help="安装 ViGEmBus 虚拟手柄驱动（需管理员，装完重启）")
# 注入通道选择（宏与实时控制各自独立 —— 两者诉求相反：宏要无注入标记，
# 实时控制要低延迟）。取值见 BACKEND_CHOICES：auto/interception/sendinput。
AP.add_argument("--macro-backend", type=str, default="auto",
                choices=["auto", "interception", "sendinput"],
                help="宏回放的注入通道（默认 auto=优先内核驱动）")
AP.add_argument("--inject-backend", type=str, default="sendinput",
                choices=["auto", "interception", "sendinput"],
                help="实时控制的注入通道（默认 sendinput=最低延迟）")
AP.add_argument("--monitor", type=int, default=0,
                help="采集第几块屏（0=第 1 屏，1=第 2 屏…-1=全部屏）")
AP.add_argument("--privacy", action="store_true",
                help="一启动就是隐私模式（只推黑帧）")
# ---------------------------------------------------------------- 安全与审计
# 2026-10-12 对照 RustDesk 补的三项：远程命令行 / 来源白名单 / 连接可见性。
# ⛔ 默认全部「关」：被控端是别人的机器也要装的，能跑任意命令的口子
#    绝不能默认开 —— 想用必须在被控端面板上显式勾一次。
AP.add_argument("--allow-exec", action="store_true",
                help="允许远程命令行 POST /exec（默认关闭）")
AP.add_argument("--allow-ips", type=str, default="",
                help="来源 IP 白名单，逗号分隔，支持 192.168.1.0/24（空=不限制）")
AP.add_argument("--no-audit", action="store_true",
                help="不写连接审计日志（默认写 logs/connections.log）")
ARGS = None   # 由 parse_args()/main() 填充；置 None 让模块可被 GUI 安全 import


def device_name() -> str:
    """本机显示名：用户在被控端起的名字 > 计算机名。

    计算机名经常是 `DESKTOP-3F9A2` / `61CF93053869CD4` 这种认不出是谁的串，
    多机一多就分不清哪个格子是哪台，所以允许自己起名（向日葵/UU 同款）。
    """
    custom = str(getattr(ARGS, "name", "") or "").strip() if ARGS is not None else ""
    if custom:
        return custom
    try:
        return socket.gethostname()
    except Exception:
        return ""


def set_device_name(name: str) -> str:
    """改设备名并**立即生效**（不用重启服务）。

    发现广播的 info_fn 是每次请求现算的，所以改 ARGS.name 就够 ——
    主控端下次扫描（或点「刷新名称」）立刻看到新名字。
    """
    global ARGS
    if ARGS is None:
        parse_args([])
    ARGS.name = str(name or "").strip()
    return device_name()

_ATEXIT_PAD = False   # 是否已注册虚拟手柄退出清理（只注册一次）
# GUI 里「停止服务/启动服务」可反复切换：必须能真正停掉上一轮的采集与看门狗线程，
# 否则每点一次启动就多一条采集线程抢 dxcam，画面反而越点越卡。
_STOP = threading.Event()   # set() = 停止本轮所有后台循环


def parse_args(argv=None):
    """解析命令行参数到模块全局 ARGS（GUI 进程内启动时也走这里）。"""
    global ARGS
    ARGS = AP.parse_args(argv)
    # 命令行指定的屏/隐私模式要落进采集全局量（不落的话 /status 说是第1屏，
    # 实际参数也没生效 —— 又是"显示与实况不一致"）。
    globals()["_mon_idx"] = int(getattr(ARGS, "monitor", 0) or 0)
    globals()["_privacy"] = bool(getattr(ARGS, "privacy", False))
    # 来源白名单**只在这里解析一次**（不是每个请求重新解析一遍字符串）。
    global _ALLOWED_NETS
    _ALLOWED_NETS = _parse_allow_ips(getattr(ARGS, "allow_ips", ""))
    return ARGS

VERSION = 1
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}

# ---------------------------------------------------------------- 采集
_lock = threading.Lock()
_frame_jpeg = b""          # 最近一帧（缩放后，JPEG）
_screen = (0, 0)           # 真实屏幕分辨率（未缩放）
_frame_seq = 0             # 帧序号，供流等待新帧


# ---------------------------------------------------------------- 采集后端
# 三档速度（本机 1920x1080 实测）：
#   dxgi  Desktop Duplication（GPU 复制，走 DXGI 内核路径）  ~0.5 ms/帧
#   gdi   GDI BitBlt / ImageGrab（CPU 逐像素拷贝）          ~45 ms/帧
# 差 100 倍 —— 采集换成 dxgi 后，单核占用从 ~50% 掉到 ~10%，
# 顺带把 HTTP 控制指令的 p95 抖动（GIL 争抢）一起压下去。
_backend = "gdi"
_cam = None
_backend_note = ""

# ⛔⛔ 2026-12-04 生产事故：`_cam` 的**生命周期锁**（进程退出级崩溃的元凶）
#   现象：ControlWallHost.exe 跑 1~2 小时后整个进程消息框消失，
#         事件日志 `Application Error` → 模块 `_ctypes.pyd`、异常码 **0xc0000005**。
#   根因：`_rebuild_capture()` 在**独立线程**里 `old.release()` + `_cam = cam`，
#         而采集线程同一时刻正在 `_cam.grab()`。dxcam 底下是 comtypes/ctypes
#         持有 D3D11/DXGI 指针 —— 对方 release 之后继续 grab 就是**访问已释放
#         的 COM 对象**，在 ctypes 内部 memcpy/虚表调用处直接 AV → 进程猝死，
#         Python 层抓不到（不是 Exception），faulthandler 也没装 → 无任何栈。
#   修法：所有 `_cam` 的取用与摘除都在 `_cam_lock` 内完成（见 _grab_jpeg /
#         _rebuild_capture）。⛔ `dxcam.create()` 绝不能在锁内调（它自己可能
#         卡几分钟，会把采集线程整个堵死）——只把「摘旧 / 挂新」这两步入锁，
#         中间 `_cam=None` 的空窗期采集线程看到 None 会直接返回「没帧」。
_cam_lock = threading.Lock()
# 重建代次：看门狗放弃某个卡死的重建线程后 +1，卡死线程醒来若发现代次变了
# 就不再 `_cam = cam`（否则它会把已经降级成 GDI 的进程又拽回半死状态）。
_cam_epoch = 0
# ⛔⛔ 编码器锁（2026-12-04）：`mfenc.H264Host` 会把 `cam._device.device` 这个
#   **裸 D3D11 COM 指针**存进 GPUColorConv。相机一被 release，编码器里的指针
#   就悬空，下一帧 feed 就是 0xc0000005 —— 和采集竞态同一类死法。
#   所以「销毁编码器」必须和「摘相机」原子发生，并且和 `feed()` 互斥。
#   ⛔ 固定加锁顺序 **_enc_lock → _cam_lock**（反过来会死锁）。
_enc_lock = threading.Lock()

# ---------------------------------------------------------------- 多显示器
# 以前写死 output 0（第一屏），双屏用户想看副屏只能把窗口拖过来。
# -1 = 全部屏拼起来的虚拟桌面（只有 GDI 后端真能拼；DXGI 单 output 抓不到跨屏，
#      这种情况回落到第 1 屏并在 /status 的 note 里说清楚，不假装成功）。
# ------------------------------------------------------------ 一次性授权码
# 场景：被控端设了口令，主控端的人想连，总不能把口令念给他听（口令是要长期用的）。
# 于是给一个 6 位一次性码：当面报给他，用一次就作废。
# ⛔ 只认一次、5 分钟过期；过期时间也一并返回，界面能显示"还剩多久"。
_otp = ""
_otp_at = 0.0
_otp_used = False
OTP_TTL_SEC = 300.0


def _new_otp() -> str:
    global _otp, _otp_at, _otp_used
    import random
    _otp = "%06d" % random.randint(0, 999999)
    _otp_at = time.time()
    _otp_used = False
    return _otp


def _otp_state() -> dict:
    """当前一次性码的状态；没有/已过期就现生成一个（懒生成，别开机就占着一个）。"""
    if not _otp or _otp_used or (time.time() - _otp_at) > OTP_TTL_SEC:
        _new_otp()
    return {"otp": _otp, "used": _otp_used,
            "left": int(max(0, OTP_TTL_SEC - (time.time() - _otp_at)))}


def _otp_accept(tok: str) -> bool:
    """口令校验的兜底：一次性码命中即作废（用完这一次就再也不能用）。"""
    global _otp_used
    if not _otp or _otp_used:
        return False
    if (time.time() - _otp_at) > OTP_TTL_SEC:
        return False
    if str(tok or "").strip() != _otp:
        return False
    _otp_used = True
    return True


def _send_sas() -> dict:
    """Ctrl+Alt+Del（安全注意序列 SAS）。

    ⛔ SendInput **发不出**这个组合：Windows 内核只接受真正的 SAS，普通进程
       伪造不了（这是刻意的安全设计），所以发组合键那条路到这儿必然失效。
       剩下两条路，按顺序试：
       1) sas.dll!SendSAS —— 只有以**服务**身份运行时才成功
          （被控端装成服务时这条路真能弹出安全桌面）；
       2) 失败就退到「Windows 安全」界面（shell:::{2559A1F2-…}）——
          同一个面板里 锁定/切换用户/注销/任务管理器 都在，日常够用。
       两条路的结果都如实回传，绝不假装"已发送"。
    """
    err = ""
    try:
        import ctypes
        sas = ctypes.WinDLL("sas")
        sas.SendSAS.restype = ctypes.c_int
        sas.SendSAS.argtypes = [ctypes.c_int]
        if sas.SendSAS(0):
            return {"ok": True, "how": "sas",
                    "msg": "已发送安全注意序列（SAS）"}
        err = "SendSAS 被拒绝（普通进程无权发送，需以服务身份运行）"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    try:
        import subprocess
        subprocess.Popen(
            ["C:\\Windows\\explorer.exe",
             "shell:::{2559A1F2-21D7-11D4-BDAF-00C04F60B9F0}"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"ok": True, "how": "security-screen",
                "msg": "已打开「Windows 安全」界面"
                       "（锁定 / 切换用户 / 注销 / 任务管理器）",
                "note": err}
    except Exception as e:
        return {"ok": False, "error": f"{err}；回退也失败：{e}"}


# ------------------------------------------------------------------ 远程电源
# 2026-10-11 补：远程唤醒(WOL)早有了，但"叫得醒、关不掉"—— 借完机器还得跑过去
#   按电源键。锁屏/注销/重启/关机补齐，才算完整的一对。
# ⛔ 这是**会丢数据**的接口，所以：
#     1) 只开 POST（GET 不能被浏览器/预读误触）；
#     2) 设了口令必须带 token（和 /input 同口径）；
#     3) 主控端界面必须先弹二次确认（见 gui/remote.py）。
POWER_ACTIONS = ("lock", "logoff", "reboot", "shutdown")
_POWER_LABEL = {"lock": "锁定", "logoff": "注销",
                "reboot": "重启", "shutdown": "关机"}
# ExitWindowsEx 的标志位
_EWX_LOGOFF, _EWX_SHUTDOWN, _EWX_REBOOT, _EWX_FORCE = 0x0, 0x1, 0x2, 0x4

# ---- /exit：退出被控端程序本体（升级/换 exe 前把旧进程退干净）----
# ⛔ 与 /power 同三道纪律：只开 POST；设了口令必带 token；主控端必须先弹确认。
#    这是"能让服务当场消失"的敏感操作，不能局域网裸奔。
_EXIT_REQ = threading.Event()      # 主循环看到就退（收尾由 worker 线程做完）
_EXIT_HOOK = None                  # 判据注入点：设了就不真退，只记录（测试用）


def _agent_exit_now(srv) -> None:
    """真正退出被控端进程（/exit 的执行半段，在后台线程里跑）。

    收尾与 GUI「停止服务」同口径：stop_agent（采集/看门狗线程 + 虚拟手柄）
    → srv.shutdown/server_close（HTTP 服务）→ 通知主循环退出。
    ⛔ 5 秒兜底 os._exit：清理已完成，绝不能"点了退出还赖着不走"
       （onefile exe 里有非 daemon 线程时 join 不到就会挂住）。
    """
    try:
        audit_log("agent_exit", note="via /exit")
    except Exception:
        pass
    try:
        stop_agent()
        globals()["_padmod"] = None      # 已回收，防 main() finally 二次 shutdown
    except Exception:
        pass
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
    _EXIT_REQ.set()
    time.sleep(5.0)                      # 给主循环自然退出的机会
    try:
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(0)


# ---- /update：远程自更新（收新 exe → 落盘 → 按 PID 精确替换 → 自动重启）----
_UPDATE_MAX = 300 * 1024 * 1024      # exe 体积上限（现包 ~87MB，留足余量）


def _build_id() -> str:
    try:
        from version import BUILD_ID
        return BUILD_ID
    except Exception:
        return "dev"


def _exe_name() -> str:
    try:
        if getattr(sys, "frozen", False):
            return os.path.basename(sys.executable)
    except Exception:
        pass
    return "agent.py"


def _same_image_pids() -> list:
    """所有与本进程**同一 exe 文件**的进程 PID（含自己）。

    ⛔ 自更新替换脚本必须按 **PID** 杀，绝不能按镜像名杀：机器上可能同时
       跑着备份目录里的同名 exe（2026-10-22 实测本机就有 3 个 HostQuiet），
       按名字杀会把别人的实例一起带走。
    """
    import ctypes
    from ctypes import wintypes
    me = os.path.abspath(sys.executable)
    out = []
    try:
        TH32CS_SNAPPROCESS = 0x2

        class _PE(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD),
                        ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(wintypes.ULONG)),
                        ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_wchar * 260)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap in (-1, 0xFFFFFFFFFFFFFFFF):
            return [os.getpid()]
        entry = _PE()
        entry.dwSize = ctypes.sizeof(_PE)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        base = os.path.basename(me).lower()
        while ok:
            if entry.szExeFile.lower() == base:
                h = k32.OpenProcess(0x1000, False, entry.th32ProcessID)
                if h:
                    buf = ctypes.create_unicode_buffer(1024)
                    n = wintypes.DWORD(1024)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                        if os.path.abspath(buf.value).lower() == me.lower():
                            out.append(entry.th32ProcessID)
                    k32.CloseHandle(h)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)
    except Exception:
        pass
    if os.getpid() not in out:
        out.append(os.getpid())
    return out


def _update_bat_text(exe_path: str, pids) -> str:
    """生成自替换脚本：杀同 exe 的 PID → 换文件 → 重启 → 自清理。

    ⛔ 重启**不带任何参数**：新进程是包装层，自己会读 exe 同目录的
       ControlWall-agent.ini，端口/口令/名字原样回来。
    ⛔ 换文件失败必须把 .old 挪回去（绝不能把机器更新成没程序可用）。
    """
    exe = os.path.abspath(exe_path)
    old, new = exe + ".old", exe + ".new"
    d = os.path.dirname(exe)
    kills = "\r\n".join(f"taskkill /F /PID {p} >nul 2>&1" for p in pids)
    return (
        "@echo off\r\n"
        "rem ControlWall self-update (generated by agent; safe to delete)\r\n"
        "timeout /t 2 /nobreak >nul\r\n"
        f"{kills}\r\n"
        "timeout /t 1 /nobreak >nul\r\n"
        f'move /y "{exe}" "{old}" >nul\r\n'
        f'move /y "{new}" "{exe}"\r\n'
        "if errorlevel 1 (\r\n"
        f'  move /y "{old}" "{exe}" >nul\r\n'
        "  exit /b 1\r\n"
        ")\r\n"
        f'start "" /D "{d}" "{exe}"\r\n'
        "timeout /t 3 /nobreak >nul\r\n"
        f'del "{old}" >nul 2>&1\r\n'
        'del "%~f0" >nul 2>&1\r\n'
    )


def _win_lock() -> bool:
    """锁定工作站。不需要任何特权，也不会丢数据。"""
    import ctypes
    return bool(ctypes.windll.user32.LockWorkStation())


def _win_lock_fallback() -> bool:
    """第一条路失败时的兜底（rundll32 走 shell 那条路）。"""
    import subprocess
    try:
        subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    except Exception:
        return False


def _win_exit(flags: int) -> bool:
    """ExitWindowsEx：注销/重启/关机。**提权失败时会直接返回 0**。"""
    import ctypes
    return bool(ctypes.windll.user32.ExitWindowsEx(int(flags), 0))


def _enable_shutdown_priv() -> bool:
    """给本进程开 SeShutdownPrivilege —— 不开的话 ExitWindowsEx 一定失败。

    装成服务/管理员运行时基本都能开出来；普通用户进程开不出也没关系，
    下面还有 shutdown.exe 兜底。
    """
    try:
        import ctypes
        from ctypes import wintypes
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD),
                        ("Privileges", LUID_AND_ATTRIBUTES * 1)]

        tok = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0028,
                                    ctypes.byref(tok)):   # 0x28 = QUERY|ADJUST
            return False
        try:
            luid = LUID()
            if not adv.LookupPrivilegeValueW(None, "SeShutdownPrivilege",
                                             ctypes.byref(luid)):
                return False
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = 0x00000002      # SE_PRIVILEGE_ENABLED
            return bool(adv.AdjustTokenPrivileges(tok, False, ctypes.byref(tp),
                                                  0, None, None))
        finally:
            k32.CloseHandle(tok)
    except Exception:
        return False


def _shell_power(action: str, delay: int) -> bool:
    """shutdown.exe 兜底：ExitWindowsEx 提权失败时的第二条路。

    ⛔ 注销没有"延迟"这个说法（/l 立刻生效），所以只有重启/关机带 /t。
    """
    import subprocess
    m = {"logoff": ["shutdown", "/l"],
         "reboot": ["shutdown", "/r", "/t", str(int(delay))],
         "shutdown": ["shutdown", "/s", "/t", str(int(delay))]}
    cmd = m.get(action)
    if not cmd:
        return False
    try:
        subprocess.Popen(cmd,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    except Exception:
        return False


def _power_do(action: str, force: bool = False, delay: int = 0) -> dict:
    """执行电源操作。

    ⛔ 判据要点（tools/_t_power.py）：
       * 不认识的 action 必须报错且**一次系统 API 都不许碰**；
       * 锁屏不能顺手把机器关了（lock 与其它三条路完全分开）；
       * 两条路都失败必须 ok=False + error，绝不能"发了就算成功"。
    """
    action = str(action or "").strip().lower()
    if action not in POWER_ACTIONS:
        return {"ok": False, "action": action,
                "error": f"不支持的电源操作：{action or '（空）'}"
                         f"（只能 {('/'.join(POWER_ACTIONS))}）"}
    try:
        delay = max(0, min(600, int(delay or 0)))     # 0~600 秒，别让人传个 99999
    except (TypeError, ValueError):
        delay = 0
    label = _POWER_LABEL[action]
    tail = f"（{delay} 秒后）" if delay else ""

    if action == "lock":
        if _win_lock():
            return {"ok": True, "action": "lock", "how": "lockws",
                    "msg": "已锁定屏幕（不结束任何程序）"}
        if _win_lock_fallback():
            return {"ok": True, "action": "lock", "how": "rundll32",
                    "msg": "已锁定屏幕", "note": "LockWorkStation 返回 0，走的 rundll32"}
        return {"ok": False, "action": "lock",
                "error": "锁定失败：LockWorkStation 与 rundll32 都拒绝"}

    flags = {"logoff": _EWX_LOGOFF, "reboot": _EWX_REBOOT,
             "shutdown": _EWX_SHUTDOWN}[action]
    if force:
        flags |= _EWX_FORCE
    _enable_shutdown_priv()
    if _win_exit(flags):
        return {"ok": True, "action": action, "how": "exitwindows",
                "msg": f"已{'强制' if force else ''}{label}{tail}",
                "force": bool(force), "delay": delay}
    if _shell_power(action, delay):
        return {"ok": True, "action": action, "how": "shell",
                "msg": f"已{'强制' if force else ''}{label}{tail}",
                "note": "ExitWindowsEx 提权失败，走的 shutdown.exe",
                "force": bool(force), "delay": delay}
    return {"ok": False, "action": action,
            "error": f"{label}失败：ExitWindowsEx 与 shutdown.exe 都拒绝"
                     "（多半是本机策略禁止远程关机）"}


# ---------------------------------------------------------------- 远程命令行
# 2026-10-12 补（对照 RustDesk「远程命令行」）。局域网 1 控 N 的日常里，
# 「在 3 台机器上跑同一条命令」以前只能开 3 个控制窗手动敲。
# ⛔⛔ 这是**能在别人机器上跑任意程序**的口子：默认关闭（--allow-exec 才开），
#    且必须过口令（与 /input、/power 同口径）。默认模式 exec 不经 shell，
#    没有 & | > 的注入面 —— 这是默认值的全部理由。
EXEC_MAX_OUT = 65536          # stdout / stderr 各自的上限（超出截断，不报错）
EXEC_TIMEOUT_MAX = 300        # 单条命令最长 5 分钟
EXEC_SHELLS = {
    "exec": [],                                              # 直接跑程序（默认）
    "cmd": ["cmd.exe", "/c"],
    "ps": ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"],
}


def _decode_console(b: bytes) -> str:
    """控制台输出解码：先试 UTF-8，认错再退 GBK。

    ⛔ Windows 控制台默认 936（GBK），但 git/winget/新版 PowerShell 输出 UTF-8。
       只按一种解，中文要么全乱、要么抛异常；而直接 errors="replace" 会把乱码
       **静默吞成问号**（"命令好像执行了但结果看不懂"，比报错更难查）。
    """
    if not b:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            s = b.decode(enc)
            # 解出一堆替换符 = 编码认错了，换下一个再试
            if s.count("\ufffd") * 20 < len(s):
                return s
        except Exception:
            continue
    return b.decode("utf-8", errors="replace")


def _kill_tree(pid: int) -> None:
    """杀掉整个进程树。

    ⛔ subprocess 超时只 kill **直接子进程**，它拉起来的孙进程会变孤儿继续跑
       （"超时返回了，程序其实还在后台转"）。taskkill /T 递归杀树。
    """
    try:
        import subprocess as _sp
        _sp.run(["taskkill", "/pid", str(pid), "/T", "/F"],
                capture_output=True,
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
                timeout=10)
    except Exception:
        pass


def exec_cmd(op: dict) -> dict:
    """远程命令行的执行体（**不含权限判断**，权限在调用方 do_POST 里）。

      exec（默认） {"exe": "ipconfig", "args": ["/all"]}   直接跑程序，不经 shell
      cmd          {"shell": "cmd",  "cmd": "dir /b"}
      ps           {"shell": "ps",   "cmd": "Get-Process"}
      可选 {"timeout": 30, "cwd": "D:\\work"}

    ⛔⛔ 判据铁律（tools/_t_peers_exec.py）：subprocess 全部换成记录器，
       只断言"打算怎么调 + 回了什么"，**绝不在判据里真跑任何命令**。
    """
    shell = str(op.get("shell", "exec") or "exec").strip().lower()
    if shell not in EXEC_SHELLS:
        return {"ok": False,
                "error": f"不支持的 shell：{shell}（只能 exec/cmd/ps）"}
    # ⛔ 别写 `int(op.get("timeout", 30) or 30)`：0 是 falsy，会被 `or` 悄悄换成
    #    默认 30 —— 调用方想"尽快返回"却拿到 30 秒，是个双向都看不出来的坑。
    tv = op.get("timeout", 30)
    try:
        timeout = max(1, min(EXEC_TIMEOUT_MAX, int(tv)))
    except (TypeError, ValueError):
        timeout = 30
    cwd = str(op.get("cwd", "") or "").strip()
    if cwd and not os.path.isdir(cwd):
        return {"ok": False, "error": f"工作目录不存在：{cwd}"}

    if shell == "exec":
        exe = str(op.get("exe", "") or "").strip()
        if not exe:
            return {"ok": False, "error": "exec 模式必须给 exe（要跑哪个程序）"}
        argv = [exe] + [str(a) for a in (op.get("args") or [])]
    else:
        cmd = str(op.get("cmd", "") or "")
        if not cmd.strip():
            return {"ok": False, "error": "命令行是空的"}
        argv = list(EXEC_SHELLS[shell]) + [cmd]
    shown = " ".join(argv) if shell == "exec" else str(op.get("cmd", ""))

    import subprocess as _sp
    t0 = time.time()
    try:
        p = _sp.Popen(argv, stdout=_sp.PIPE, stderr=_sp.PIPE,
                      cwd=(cwd or None),
                      shell=False,          # ⛔ 硬编码：这里永远不给解释器
                      creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        return {"ok": False, "error": f"找不到程序：{argv[0]}", "cmd": shown}
    except Exception as e:
        return {"ok": False, "error": f"启动失败：{e}", "cmd": shown}

    timed_out = False
    try:
        out, err = p.communicate(timeout=timeout)
    except _sp.TimeoutExpired:
        timed_out = True
        _kill_tree(p.pid)                  # 杀树，不是只杀直接子进程
        try:
            out, err = p.communicate(timeout=10)
        except Exception:
            out, err = b"", b""
    so = _decode_console(out or b"")
    se = _decode_console(err or b"")
    trunc = False
    if len(so) > EXEC_MAX_OUT:
        so, trunc = so[:EXEC_MAX_OUT], True
    if len(se) > EXEC_MAX_OUT:
        se, trunc = se[:EXEC_MAX_OUT], True
    rc = p.returncode
    r = {"ok": (rc == 0 and not timed_out), "rc": rc, "cmd": shown,
         "shell": shell, "ms": int((time.time() - t0) * 1000),
         "timeout": timed_out, "truncated": trunc,
         "stdout": so, "stderr": se}
    audit_log("exec", cmd=shown[:500], shell=shell, rc=rc,
              ms=r["ms"], timeout=timed_out)
    return r


def set_monitor(idx: int) -> dict:
    """切换采集哪块屏。

    ⛔ DXGI 的 output 是 create() 时就定死的，换屏必须**重建采集器**；
       只改变量不重建 = 画面还是老那块屏，而 /status 已经显示"换了"——
       典型的"显示成功、实际没生效"。所以这里直接触发 _rebuild_capture。
    """
    global _mon_idx, _mon_note, _screen
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return {"ok": False, "error": "monitor 必须是整数（0=第1屏，-1=全部屏）"}
    ms = _MON.list_monitors()
    n = len(ms)
    if idx < -1 or (n and idx >= n):
        return {"ok": False, "error": f"这台机器只有 {n} 块屏（0~{n - 1}），-1=全部"}
    _mon_idx = idx
    _mon_note = ""
    if idx >= 0 and idx < n:
        m = ms[idx]
        with _lock:
            _screen = (int(m["w"]), int(m["h"]))     # 输入坐标换算要用这块屏的尺寸
    elif idx < 0 and ms:
        xs = [m["left"] for m in ms] + [m["right"] for m in ms]
        ys = [m["top"] for m in ms] + [m["bottom"] for m in ms]
        with _lock:
            _screen = (max(xs) - min(xs), max(ys) - min(ys))
        if _backend == "dxgi":
            _mon_note = ("DXGI 后端一次只能抓一块 output，跨屏合并暂不支持"
                         "（GDI 后端可以）；这里已按第 1 屏继续")
    if _backend == "dxgi":
        threading.Thread(target=_rebuild_capture,
                         args=(f"切换显示器 #{idx}",), daemon=True).start()
    return {"ok": True, "monitor": idx, "screen": list(_screen),
            "monitors": ms, "note": _mon_note}

_mon_idx = 0
_privacy = False                 # 隐私模式：推纯黑帧（别人看着你在操作，看不到内容）
_mon_note = ""
try:
    from . import monitors as _MON
except Exception:                # pragma: no cover（直接跑 agent.py 时）
    import monitors as _MON      # type: ignore

# 缩放：默认算法很关键 —— 1080p->0.6 实测 LANCZOS 57ms / BOX 19ms / cv2 AREA ~2ms。
# 采集换成 DXGI 后，缩放就是新的头号瓶颈，所以优先抢 cv2，没有再退回 BOX。
# ⛔ 2026-10-09 曾尝试用 PIL 替代 cv2 省 41MB 打包体积，实测回退：PIL 的 BOX
#    降采样比 cv2 INTER_AREA 慢 10~20 倍（变化检测 7ms vs 0.3ms、小图缩放同量级），
#    每帧必经 → 观看态 CPU 反升 2~5% 全机。CPU 是用户第一优先，宁可多 41MB。
try:
    import cv2                                # 缩放/编码快 10 倍
except Exception:                             # pragma: no cover
    cv2 = None
else:
    # ⛔ 同一场战役的第二枪：OpenCV 的 parallel_for 线程池（默认=核数）。
    #    encode/resize 都是毫秒级小任务，惊群唤醒 12 个 worker 的调度/唤醒
    #    开销比任务本身还大；空闲态下池子反复被唤醒白烧 CPU。
    #    0 = 全部在调用线程内串行执行（1080p encode 实测 8.3ms，足够）。
    try:
        cv2.setNumThreads(0)
    except Exception:
        pass
try:
    import numpy as _np                       # dxcam 依赖它，一般一起装好
except Exception:                             # pragma: no cover
    _np = None


def _shrink(img, dw: int, dh: int):
    if cv2 is not None and _np is not None:
        arr = cv2.resize(_np.asarray(img), (dw, dh),
                         interpolation=cv2.INTER_AREA)
        if img.mode == "RGB":
            arr = arr[:, :, ::-1]             # cv2 是 BGR，翻回来
        return Image.fromarray(arr)
    return img.resize((dw, dh), Image.BOX)    # 比 LANCZOS 快 3 倍，画质够用


def _init_backend() -> str:
    global _cam, _backend_note
    if ARGS.backend in ("auto", "dxgi"):
        try:
            import dxcam                      # 依赖 numpy，可选装
            cam = dxcam.create(output_idx=max(0, _mon_idx), output_color="BGR",
                               processor_backend="numpy")
            if cam is not None:
                cam.grab()                    # 预热一次，确认真能出帧
                _cam = cam
                _backend_note = "DXGI Desktop Duplication"
                return "dxgi"
        except Exception as e:
            _backend_note = f"DXGI 不可用：{e}"
            print(f"[capture] DXGI 不可用（{e}），回退 GDI", flush=True)
            if ARGS.backend == "dxgi":
                raise
    _backend_note = "GDI BitBlt（慢 100 倍，建议装 dxcam）"
    return "gdi"


def _grab():
    """抓一帧 -> PIL.Image(RGB)；返回 None 表示这一轮没抓到（不是错误）。"""
    global _grab_none, _grab_err
    # ---- 隐私模式：根本不抓屏，直接给一张纯黑 ----
    # 场景：有人站在你屏幕后面（或墙上有十几个人在看），你要输密码/看私事。
    # ⛔ 必须返回**真的一张黑图**而不是 None：None 的语义是"屏幕没变化"，
    #    主控端会继续保持上一帧 —— 那就等于没遮挡，比不做还糟。
    if _privacy:
        sw, sh = _screen
        return Image.new("RGB", (sw or 1280, sh or 720), (0, 0, 0))
    if _backend == "dxgi":
        try:
            # ⛔ 同 _grab_jpeg：取帧必须与重建线程的 release 互斥（见 _cam_lock）
            with _cam_lock:
                if _cam is None:
                    return None
                f = _cam.grab()
        except Exception as e:
            # ⛔ 异常**必须**计进 _grab_err，不能只 return None。
            #    None 的语义是"这一瞬间屏幕没变"（grab_none），异常是
            #    "采集器出事了"（grab_err）—— 看门狗靠这两个数分开判断
            #    「静止桌面」和「采集器僵死」（MEMORY：两条判据必须分开看）。
            #    漏计 err = 僵死被当成静止 → 看门狗永不重建 → 画面永久冻结。
            _grab_err += 1
            if _grab_err <= 5 or _grab_err % 200 == 0:
                print(f"[capture] grab 异常（第 {_grab_err} 次）："
                      f"{type(e).__name__}: {e}", flush=True)
            return None
        if f is None:
            return None
        return Image.fromarray(f[:, :, ::-1])    # dxcam 出 BGR，翻回 RGB
    # ⛔ 故障注入对 GDI 同样生效。两种理由，缺一不可：
    #    ① agent 降级 GDI 后，注入若只在 `_grab_jpeg` 里就会**整个失效** ——
    #       因为 `_grab_jpeg` 开头就有 `if _backend != "dxgi": return`，
    #       压根不会被调用。实测注入 graberr 时，agent 一降级 GDI 就开始
    #       正常出帧，画面照常变化，注入形同虚设（测试误以为"没冻住"）。
    #    ② 更本质的：这三类故障（僵死/异常/无变化）都与后端无关，
    #       只在一条路径上注入 = 有一半覆盖面是假的。
    #    注意语义要对齐：graberr 要**增加 _grab_err**（让降级后的看门狗
    #    知道这是真异常），none 只加 _grab_none，否则统计与实际不符。
    if _fault_kind == "graberr":
        _grab_err += 1
        return None
    if _fault_kind in ("none", "ringbuf"):
        _grab_none += 1
        return None
    # ---- GDI 路径 ----
    try:
        if _mon_idx >= 0:
            r = _MON.monitor_rect(_mon_idx)
            if r:
                # 抓整块虚拟桌面，再裁出这一屏。虚拟桌面原点可能是负数
                # （副屏在主屏左边），所以坐标要减掉原点。
                img = ImageGrab.grab(all_screens=True)
                ox, oy = _MON.virtual_origin()
                img = img.crop((r["left"] - ox, r["top"] - oy,
                                r["right"] - ox, r["bottom"] - oy))
                return img.convert("RGB") if img.mode != "RGB" else img
        else:
            img = ImageGrab.grab(all_screens=True)     # -1 = 全部屏
            return img.convert("RGB") if img.mode != "RGB" else img
    except Exception:
        pass                                  # 裁剪失败就退回抓主屏，别断流
    img = ImageGrab.grab()
    return img.convert("RGB") if img.mode != "RGB" else img


def _grab_jpeg(want_full: bool = True):
    """快路径：dxgi + cv2 时全程 numpy，不进 PIL（省掉两次 6MB 数组拷贝）。

    want_full=False 时**只抓帧不编全尺寸**（给各档小图用）—— 全尺寸编码
    9.8ms/帧是采集循环最大开销，没人看就别编。
    返回 (jpeg_bytes, 是否走了快路径, 抓屏ms, 编码ms)；
    抓到帧但跳过编码时 jpeg_bytes 为 None，调用方看 _pending_src 判断。
    """
    global _screen, _grab_none, _grab_err, _pending_src
    if _privacy and cv2 is not None and _np is not None:
        # 隐私模式（DXGI 快路径同样要挡）：直接编一张纯黑 JPEG。
        # 尺寸用当前 _screen，让主控端那边窗口比例不跳变。
        try:
            sw, sh = _screen
            f = _np.zeros((sh or 720, sw or 1280, 3), _np.uint8)
            ok, buf = cv2.imencode(".jpg", f,
                                   [int(cv2.IMWRITE_JPEG_QUALITY), 40])
            if ok:
                return buf.tobytes(), True, 0.0, 0.0
        except Exception:
            pass
        return None, True, 0.0, 0.0           # 编不出来就交给 GDI 路径出黑图
    if SYNTH_FRAMES and cv2 is not None and _np is not None:
        # ⛔ 判据专用（CW_SYNTH_FRAMES=1，生产绝不设）：产出**每次都不一样**的
        #    噪声帧。真实桌面上"屏幕有没有在动"决定了判据能不能被触发（静止
        #    时 _frame_seq 不递增），这是环境依赖 —— 合成帧把这件事变成确定的。
        #    噪声图压出来约 130~200KB@1080p q85，和真实复杂桌面同量级，
        #    带宽压力是真实的（不是靠塞小图"测过"）。
        try:
            sw, sh = _screen
            f = _np.random.randint(0, 256,
                                   (sh or 720, sw or 1280, 3), _np.uint8)
            ok, buf = cv2.imencode(
                ".jpg", f, [int(cv2.IMWRITE_JPEG_QUALITY), int(ARGS.quality)])
            if ok:
                return buf.tobytes(), True, 0.0, 0.0
        except Exception:
            traceback.print_exc()
        return None, True, 0.0, 0.0
    if not (_backend == "dxgi" and cv2 is not None and _np is not None):
        return None, False, 0.0, 0.0
    ta = time.time()
    # ⛔ 故障注入（/fault 端点）：仅供自动化测试与现场排障，默认 off。
    #    没这段代码的话，下面三条自愈链路只能靠"真的碰巧坏掉"来验证 ——
    #    而 2026-10-06 的两次真凶恰恰是"极难自然复现"的那类。
    _fz = _fault_kind
    if _fz and _fault_until and time.time() > _fault_until:
        # 到期自动解除（测试脚本只管注入，不管收尾）
        globals()["_fault_kind"] = ""
        print(f"[fault] 注入已到期，自动解除（kind={_fz}）", flush=True)
        _fz = ""
    if _fz == "graberr":
        _grab_err += 1
        _pending_src = None
        if _grab_err % 20 == 1:
            print(f"[fault] 注入：grab 抛异常（累计 {_grab_err}）", flush=True)
        return None, True, 0.0, 0.0
    if _fz == "none":
        _grab_none += 1
        _pending_src = None
        return None, True, 0.0, 0.0
    # ⛔⛔ 2026-10-06 画面全卡真凶就在这一行。
    # grab() 抛异常时必须**清掉 _pending_src**：它还留着上一帧的旧数组，
    # 采集循环的出帧判定 `data or (tried and _pending_src is not None)`
    # 会把它当成「这一帧抓到了」→ _last_frame_at 照旧刷新 → 看门狗永不触发，
    # 同时把**同一张旧图**反复推给主控端（实测 /perf grab_err 每秒 +52、
    # frame_age_s=0、但 118 帧内容哈希完全相同 = 画面永久冻结在最后一帧）。
    # 桌面 Duplication 会话失效时 grab() 就是抛异常，异常必须算「没抓到」。
    try:
        # ⛔ 故障注入：ring buffer 模式（模拟 start() 被误调后的坏相机）
        if _fault_kind == "ringbuf":
            _grab_none += 1
            _pending_src = None
            # 注入也要走真实修复路径，否则测的是"没人管的故障"而不是自愈
            if not _rebuilding:
                threading.Thread(target=_rebuild_capture,
                                 args=("[fault] 注入的 ring buffer 模式",),
                                 daemon=True).start()
            return None, True, 0.0, 0.0
        # ⛔⛔ 第四道防线：dxcam 被误切进 ring buffer 模式。
        # start() 会让 grab() 只读内存旧帧（永不 None、永不抛异常）——
        # 那种状态下看门狗三条判据全部失效，画面静默冻结。我们从不调 start()，
        # 所以这里一旦发现 is_capturing=True 就是出 bug 了。
        #
        # ⛔⛔ 必须**当场重建**，不能只返回 None —— 返回 None 会让采集循环把它
        # 当成「屏幕静止」而永不重建（故障注入实测：注入期间冻结但 rebuild=0，
        # 画面一直冻到注入结束才自己好）。识破了却不修 = 白识破。
        # ⛔⛔ 取帧必须在 _cam_lock 内：重建线程会在锁内把 _cam 摘成 None，
        #   拿到旧引用的 grab 与 release 并发 = 0xc0000005（见 _cam_lock 注释）。
        with _cam_lock:
            if _cam is None:
                # 重建中的空窗期（或已降级）：不是错误，等下一圈
                _pending_src = None
                return None, True, 0.0, 0.0
            if getattr(_cam, "is_capturing", False):
                print("[capture] ★检测到 dxcam 处于 ring buffer 模式（不该发生）"
                      "—— 重建采集器", flush=True)
                _grab_none = 0
                _pending_src = None
                if not _rebuilding:
                    threading.Thread(target=_rebuild_capture,
                                     args=("dxcam 被误切进 ring buffer 模式",),
                                     daemon=True).start()
                return None, True, 0.0, 0.0
            f = _cam.grab()
    except Exception as e:
        _grab_err += 1                  # 抓屏抛异常：/perf 可见，别再静默吞掉
        _pending_src = None             # ← 关键：不能让旧帧冒充新帧
        if _grab_err <= 5 or _grab_err % 200 == 0:
            print(f"[capture] grab 异常（第 {_grab_err} 次）："
                  f"{type(e).__name__}: {e}", flush=True)
        return None, True, 0.0, 0.0
    tb = time.time()
    if f is None:
        _grab_none += 1                 # 没新帧（屏幕静止 / Duplicate 失效）
        return None, True, (tb - ta) * 1000, 0.0
    # 屏幕真实分辨率必须在这里更新：SendInput 后端靠 _screen 换算绝对坐标
    with _lock:
        _screen = (int(f.shape[1]), int(f.shape[0]))
    _pending_src = f                    # 未缩放的原始帧（BGR）
    if not want_full:
        return None, True, (tb - ta) * 1000, 0.0      # 有帧，但没人要全尺寸
    if ARGS.scale and 0 < ARGS.scale < 1.0:
        f = cv2.resize(f, (max(1, int(f.shape[1] * ARGS.scale)),
                           max(1, int(f.shape[0] * ARGS.scale))),
                       interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", f,
                           [int(cv2.IMWRITE_JPEG_QUALITY), int(ARGS.quality)])
    tc = time.time()
    if not ok:
        return None, True, (tb - ta) * 1000, 0.0
    return buf.tobytes(), True, (tb - ta) * 1000, (tc - tb) * 1000


def _drop_encoder(reason: str) -> None:
    """销毁 H.264 编码器（**调用方必须已持有 _enc_lock**）。

    ⛔ 相机一换就必须重建编码器：`H264Host.__init__` 从 `cam._device.device`
      取的是**裸 COM 指针**存进 GPUColorConv，`release()` 之后继续 feed
      就是访问已释放设备 → 0xc0000005（和采集竞态同一类死法）。
    """
    global _h264_enc
    enc = _h264_enc
    _h264_enc = None
    if enc is not None:
        try:
            enc.close()
        except Exception:
            pass
        print(f"[h264] 编码器已销毁（{reason}）", flush=True)


def _h264_feed(src):
    """采集线程：把一帧 BGR 喂给 H.264 编码器，更新 _h264_latest 快照。

    ⛔ 只在采集线程调用（COM 线程绑定）。推流线程只读快照。
    ⛔ 编码器失败必须**清掉 latest 并留原因**：否则推流线程会把上一帧
       旧 NAL 反复发给新客户端（假新帧），主控端永远等不到 IDR。
    """
    global _h264_enc, _h264_latest, _h264_want_key, _h264_err, _h264_stats
    global _h264_fail_at, _h264_fail_n
    if not _H264_OK or not _h264_clients:
        return
    now = time.monotonic()
    # ⛔ 冷却闸（2026-11-12）：持续异常（分辨率变化、NVENC 掉会话）会让
    #    下面的 except 每帧把 _h264_enc 置 None，下一帧又重建一整套
    #    D3D11 资源 + NVENC 会话。即使对象释放都修对了，这种重建风暴
    #    也会在 60fps 下把提交内存和显卡会话名额瞬间打爆。失败后 2s
    #    内只报警不重建，让客户端收到错误帧回落 JPEG。
    if _h264_fail_at and now - _h264_fail_at < 2.0:
        return
    try:
        # ⛔ 建/用编码器必须与「重建线程销毁编码器」互斥（见 _enc_lock）。
        #    加锁顺序 _enc_lock → _cam_lock，和 _rebuild_capture 一致。
        with _enc_lock:
            if _h264_enc is None:
                with _lock:
                    sw, sh = _screen
                # ⛔ 启动瞬间 _screen 可能是 0x0（dxcam 还没出帧）：拿 0 建
                #    编码器必炸，还会把 _h264_err 写成噪音。等有真实尺寸。
                if sw < 64 or sh < 64:
                    return
                with _cam_lock:
                    if _cam is None:
                        return      # 重建中/已降级 GDI：没有 D3D 设备可挂
                    _h264_enc = _mfenc.H264Host(
                        _cam, sw, sh, fps=max(30, int(ARGS.active_fps or 30)))
                _h264_err = ""
                print(f"[h264] 编码器就绪：{_h264_enc.enc.name} / "
                      f"{_h264_enc.note} {sw}x{sh}", flush=True)
            if _h264_want_key:
                print("[h264] 强制 IDR：重建编码器会话", flush=True)
                _h264_enc.force_keyframe()
                _h264_want_key = False
            nal = _h264_enc.feed(src)
        if nal and _cwmf.is_idr(nal):
            print(f"[h264] 产出 IDR（{_h264_stats['n']} 帧后）", flush=True)
        if nal:
            with _h264_lock:
                _h264_latest = (nal, _cwmf.is_idr(nal))
                _h264_stats["n"] += 1
                _h264_stats["bytes"] += len(nal)
                st = _h264_enc.stats
                _h264_stats["conv_ms"] = round(st["conv_ms"], 2)
                _h264_stats["enc_ms"] = round(st["enc_ms"], 2)
        _h264_fail_at = 0.0
        _h264_fail_n = 0
    except Exception as e:
        _h264_fail_at = now
        _h264_fail_n += 1
        _h264_err = f"{type(e).__name__}: {e}"
        print(f"[h264] 编码失败（第 {_h264_stats['n']} 帧后）：{_h264_err}",
              flush=True)
        with _h264_lock:
            _h264_latest = None
        enc, _h264_enc = _h264_enc, None
        if enc is not None:
            try:
                enc.close()
            except Exception:
                pass


# 原始帧（BGR numpy）：_small_jpeg 直接拿它缩放，省掉每次 imdecode 全尺寸 JPEG
_src_frame = None
_pending_src = None_probe_prev = None          # 上一帧的 32x32 缩略图（_looks_changed 用）
_last_snapshot_at = 0.0         # 最近一次 /snapshot：5 秒内仍要编全尺寸
_perf = {"grab": 0.0, "rest": 0.0, "small": 0.0, "n": 0,
         "lap": 0.0, "lap_n": 0}   # 分段耗时（ms），/perf 可查

# --- H.264 硬编直播（「原画 60fps」，2026-10-21）--------------------------------
# ⛔ 线程绑定：编码器在**采集线程**创建与使用（dxcam 的设备就在那个线程建，
#   COM 户型一致才安全）。推流线程只读 _h264_latest 快照，不碰 COM 对象。
# ⛔ 编码器不随客户端断开而销毁：NVENC 空闲不耗 CPU，D3D11 对象随 dxcam
#   设备生命周期；重连时强制 IDR 起播即可（_h264_want_key）。
_h264_enc = None                # mfenc.H264Host 单例
_h264_lock = threading.Lock()
_h264_latest = None             # (nal_bytes, is_keyframe) 快照
_h264_clients = {}              # key -> True（H.264 流客户端）
_h264_want_key = False          # 新客户端接入 → 下一帧强制 IDR
_h264_err = ""                  # 编码器不可用原因（/perf 可见）
_h264_stats = {"n": 0, "conv_ms": 0.0, "enc_ms": 0.0, "bytes": 0}
_h264_fail_at = 0.0             # 上次编码失败时刻（重建冷却，防风暴）
_h264_fail_n = 0                # 连续失败计数（/perf 可见）

# --- 采集健康度（/perf 暴露；看门狗据此自愈） ---------------------------------
# ⛔ 真实现象：dxcam 跑着跑着再也出不了帧（锁屏/解锁、显卡切换、切到安全桌面、
#    独占全屏游戏、Duplicate 会话失效…），采集循环还在空转、_frame_seq 却一动不动
#    => 主控端控制窗和屏幕墙**同时**永久冻结在最后一帧（用户报的"卡住"）。
#    光看"连续 None 计数"救不了：一旦 grab() 卡住不返回，计数本身也不再增长。
#    所以判定必须基于**时间**：多久没出成功帧。
_last_frame_at = time.time()    # 最后一次成功出帧的时刻
_cap_tick = 0                   # 采集循环圈数（>0 且在涨 = 线程还活着）
_cap_at = 0.0                   # 最后一圈的时刻
_grab_none = 0                  # grab() 返回 None 的次数
_none_mark0 = 0                 # 采集循环自己的 None 基准（判「屏幕静止」用）
_grab_err = 0                   # grab() 抛异常的次数
_rebuild_n = 0                  # 采集器重建次数
_rebuilding = False             # 重建中（释放/新建可能很慢，别并发）
_rebuild_started_at = 0.0       # 本次重建的开始时刻（看门狗判卡死用，见下方）
NO_FRAME_SEC = 2.0              # dxgi 超过这么久没出帧 -> 重建采集器
DEAD_SEC = 8.0                  # 重建若干次仍这么久没出帧 -> 降级 GDI

# 没有任何观众时的采集保活帧率（2026-10-09）：只维持看门狗探测 + seq 活性。
# 2fps 下 grab ~5ms/圈，空闲整机 CPU 贡献 < 0.5%；有人连上立刻恢复常规节奏。
IDLE_CAPTURE_FPS = 2

# --- 编码预算（2026-10-09 二次优化，对照 RustDesk video_service）----------------
# ⛔ 用户拿 UU 远程（0~3%）对比，我们 busy 60fps 仍 ~8-10% 全机。编码是唯一大头，
#    而「编码出多少帧」和「采集多新鲜」「输入延迟多少」**完全无关**（输入走独立
#    /input 通道），纯粹是给眼睛看的。所以照抄 RustDesk 的「按实测编码耗时自适应
#    降帧」：给编码单独一条 CPU 预算（token bucket）——
#      每圈按实际经过时间回填额度 → 编一帧扣一帧实测耗时 → 余额不足跳过本帧编码。
#    效果 = 编码 fps 自适应封顶、永不超预算；格子/控制窗小图远够用，busy 60fps
#    自动降到预算允许的档位（肉眼无感），空闲/静止零影响。采集与变化检测照常跑，
#    不违反任何「绝不推假新帧」判据（跳编只少推一帧，不推旧图）。
ENC_BUDGET_MS = 300.0        # 每秒允许烧在编码上的毫秒（=0.30 核 ≈ 全机 2.5%）
ENC_BANK_MS = 120.0          # 额度银行上限：攒多了会"突发放飞"，压住
_enc_credit_ms = ENC_BUDGET_MS * 0.5
_enc_refill_at = 0.0
_enc_ema_ms = {"full": 5.0, "small": 3.0}   # 各类编码耗时 EMA（起值取量级，不猜 0）

# DXGI 恢复刹车（数值照抄 RustDesk src/server/video_service.rs 的 DXGI_RECOVERY_*）：
#   DXGI_RECOVERY_LIMIT=3 / DXGI_RECOVERY_WINDOW=10s
# ⛔ 之前是「无限次重建、且用 stop/start 复用旧对象」——重建本身要
#    CreateDuplication，越修越卡；而且永远不会自己降级到 GDI。
#    现在：窗口内超次数就降级，宁可慢也不能冻住。
RECOV_MAX_ATTEMPTS = 3
RECOV_WINDOW_SEC = 10.0
RECOV_MIN_INTERVAL_SEC = 2.0     # 两次重建的最小间隔（RustDesk FRAME_GRACE=2s）
# ⛔ 重建线程超过这么久还没结束 = 卡死（dxcam.create/release 在 DXGI 半死时
#    会永久阻塞）。宁可慢不能冻：直接作废它、降级 GDI。见 _abort_stuck_rebuild。
REBUILD_HANG_SEC = float(os.environ.get("CW_REBUILD_HANG_SEC", "8") or 8)
GDI_RETRY_SEC = 5.0              # 降级 GDI 后多久尝试捡回 DXGI（原 60s 太慢）

# ⛔ 长连接/长传输的**沉默兜底**（2026-10-08 全面审核）。
#    与"沉默侧必须有心跳"是同一枚硬币的另一面：对端沉默时，本端不能无限等。
#    主控端传文件传一半崩溃、或笔记本直接休眠（不发 FIN），被控端的
#    read()/write() 会**永久阻塞** —— 线程不释放、/stream 客户端不注销，
#    采集循环就一直按 60fps 白烧 CPU（用户体感"被控端变卡"）。
#    取值只针对"真死了"：正常推帧/传文件都是毫秒级，10~60s 极度宽松。
FILE_IDLE_SEC = 60.0             # 收文件时 60s 收不到一个字节 = 对端死了
# ⛔ 同一条判据两个用途：①推流写不出去 N 秒 = 对端不读了；
#    ②**一帧都写不出去的孤儿连接**也按这个窗口回收（见 _stream 的 last_io）。
#    CW_STREAM_IDLE_SEC 仅供判据把窗口调小（tools/_t_agent_stream_leak.py）。
#
# ⛔⛔ 2026-12-07 用户报「无线网非常容易中断重连」。原来 10s 太短了：
#    WiFi 丢包后 TCP 会指数退避重传（RTO 1→2→4→8s…），一次稍重的抖动就能让
#    一次 write() 阻塞超过 10s —— 于是**服务端主动断流**，而链路其实马上就好。
#    用户看到的就是"断流重连"，每次黑 5 秒。
#    20s 的依据：① Windows 默认 TCP 重传能撑到这个量级，是"网络暂时不可达"
#    的合理容忍；② 孤儿连接多活 10s 的代价只是采集线程多跑 10s（很小），
#    而"把一次抖动变成断流"的代价是用户直接不可用 —— 权衡明显偏前者。
STREAM_IDLE_SEC = float(os.environ.get("CW_STREAM_IDLE_SEC", "20") or 20)

# 视频流静止心跳。⛔ 2026-10-08 用户报「太不稳定了」的真凶：
#   采集循环「内容没变就不递增 seq」（省带宽，正确）+ 主控端
#   「STALL_SEC=3s 没新帧就判卡死、断流重连」（防死连接，也正确）
#   —— 两个正确设计打架：静止桌面上主控端每 3 秒误报一次
#   「画面已停止更新」并无限重连（实测 0 fps · 0 KB/s · 命令 RTT 正常）。
#   修法照抄 _audio 的先例（无声补静音心跳）：静止时定期**重发当前帧**
#   —— 内容相同显示无任何变化，主控端只看到"流还活着"。
#   取 2.0s：必须 < 主控端 STALL_SEC=3.0，留 1s 网络抖动余量。
#   重连对「采集僵死」本来就无效（seq 没变，重连拿到的还是同一张旧帧），
#   僵死自愈主责在采集看门狗 —— 心跳不损失任何自愈能力。
STREAM_KEEPALIVE_SEC = 2.0

# ⛔ 拥塞降档梯子：带宽不够时**缩帧换帧率**。用户实测 WiFi 下控制窗只有
#    4fps·1781KB/s —— 全尺寸 541KB×60fps 要 213Mbps，WiFi 给不动，
#    TCP 背压把 fps 压死。梯子降档后每帧变小，同样的带宽能跑更多帧。
SCALE_LADDER = (1.0, 0.8, 0.67, 0.5, 0.35, 0.25)

# ⛔⛔ 2026-12-07 重写拥塞判据：**用吞吐，不用写耗时**。
#    旧判据看单次 write() 花了多久。它有个致命漏洞：一帧比 SNDBUF 小时
#    write 立刻返回（数据还在本机缓冲里，根本没上链路），于是被判"快"→ 升档
#    → 帧变大 → 真阻塞 → 判"慢"→ 降档 → 帧又变小 → 又判"快"……
#    实测这是 1 秒级的吞吐振荡，用户看到的就是"忽快忽慢地卡"。
#    新判据只看一个事实：**这个窗口内实际发出去多少帧**。发不出去就降，
#    跟缓冲区多大、write 返回多快都无关 —— 这是唯一骗不了的信号。
STREAM_SLOW_MBPS = float(os.environ.get("CW_STREAM_SLOW_MBPS", "2.5"))  # <=0 = 关闭
STREAM_JUDGE_WINDOW = float(os.environ.get("CW_STREAM_JUDGE_WINDOW", "1.0"))
STREAM_DOWN_RATIO = float(os.environ.get("CW_STREAM_DOWN_RATIO", "0.60"))  # <60% 目标帧率 → 降
STREAM_UP_RATIO = float(os.environ.get("CW_STREAM_UP_RATIO", "0.95"))      # >=95% 才算"跟得上"
STREAM_UP_WINDOWS = int(os.environ.get("CW_STREAM_UP_WINDOWS", "3"))        # 连续 3 个窗口才升
STREAM_DOWN_COOLDOWN = float(os.environ.get("CW_STREAM_DOWN_COOLDOWN", "2.0"))
# 首次连接（没有链路记忆）从这一档起步：别一上来就把链路灌满。
# 1.0 档 144KB×30fps ≈ 34Mbps，2.4G WiFi 一到就爆；0.67 ≈ 16Mbps 能扛，
# 链路好则 2~3 秒升满（等价于 TCP slow start，代价是开头一秒稍糊）。
COLD_START_SCALE = float(os.environ.get("CW_COLD_START_SCALE", "0.67"))

# ⛔ 仅供判据：产出**每次都不一样**的合成噪声帧（见 _grab_jpeg）。
#    为什么需要：真实桌面上判据能不能被触发，取决于"屏幕此刻恰好有没有在动"
#    （静止时 _frame_seq 不递增，降档判据压根不跑）—— 这是环境依赖，不是判据。
#    合成帧让"有画面在流动"变成确定的、可复现的，且噪声图压出来约 130~200KB
#    （1080p q85），带宽压力和真实复杂桌面基本一致。
#    ⛔ 生产绝不设（只有 tools/_congestion_ladder_test.py 设 CW_SYNTH_FRAMES=1）。
SYNTH_FRAMES = os.environ.get("CW_SYNTH_FRAMES", "") not in ("", "0")

# ⛔ 跨连接链路记忆（(peer, 请求档) → 上次稳定档）。这是"反复中断"的**真正解药**：
#    每次断流重连原本都从客户端请求的最高档重新灌 → 必然再灌爆 → 再断，
#    无限循环。记住上次能跑的档，重连直接从那一档起，循环就断了。
#    TTL 120s：链路能力变化（换位置/换路由器）后旧结论该作废，别永久锁死。
#    键含 scale0：控制窗(1.0) 的降档结论不能污染墙格子(0.5)，两者带宽需求差 10 倍。
SCALE_MEMO_TTL = float(os.environ.get("CW_SCALE_MEMO_TTL", "120"))
_scale_memo: dict = {}
_scale_memo_lock = threading.Lock()


def _scale_memo_get(peer: str, scale0: float) -> float:
    """上次这台机器在这个请求档上稳定跑到的档位；没有/过期 = 0.0（未知）。"""
    p = str(peer or "").strip()
    if not p:
        return 0.0
    k = (p, round(float(scale0), 2))
    with _scale_memo_lock:
        v = _scale_memo.get(k)
        if not v:
            return 0.0
        s, t = v
        if time.time() - t > SCALE_MEMO_TTL:
            _scale_memo.pop(k, None)
            return 0.0
        return float(s)


def _scale_memo_set(peer: str, scale0: float, s: float) -> None:
    p = str(peer or "").strip()
    if not p:
        return                      # 拿不到对端地址就不记（避免污染所有连接）
    k = (p, round(float(scale0), 2))
    with _scale_memo_lock:
        _scale_memo[k] = (float(s), time.time())


# 旧判据的常量保留（有外部判据/运维脚本引用），新判据不再使用它们。
STREAM_FAST_MBPS = float(os.environ.get("CW_STREAM_FAST_MBPS", "8.0"))
STREAM_SLOW_WRITES = int(os.environ.get("CW_STREAM_SLOW_WRITES", "3"))
STREAM_FAST_WRITES = int(os.environ.get("CW_STREAM_FAST_WRITES", "12"))


def _ladder_next(cur: float, down: bool, cap: float) -> float:
    """在 SCALE_LADDER 上走一步；down=True 向小走，否则向大走但不超过 cap。"""
    idx = min(range(len(SCALE_LADDER)),
              key=lambda i: abs(SCALE_LADDER[i] - cur))
    if down:
        idx = min(idx + 1, len(SCALE_LADDER) - 1)
    else:
        idx = max(idx - 1, 0)
    v = SCALE_LADDER[idx]
    if not down and v > cap:
        v = cap
    return v
_recov_attempts = 0              # 当前窗口内已重建次数
_recov_window_start = 0.0        # 窗口起点
_last_rebuild_at = 0.0           # 最后一次重建的时刻（限流用）

# 故障注入（/fault 端点）：默认空 = 正常。详见 _grab_jpeg 里的说明。
_fault_kind = ""                 # "" | "ringbuf" | "graberr" | "none"
_fault_until = 0.0               # 到期自动解除（0 = 手动解除前一直生效）


# 控制窗会在 /stream 上带 ?fps=60：有人正在真操作时，采集循环按这个帧率跑。
# ⛔ 不改这里的话：墙里的格子为了省带宽跑 8fps，控制窗口也跟着 8fps
#    —— 实测帧间隔 125ms，指令 1.3ms 就到了、画面 125ms 才动，"控制很卡"全是这个。
_stream_clients: dict = {}
_stream_lock = threading.Lock()
# 2026-10-12 连接可见性（对照 RustDesk「谁在连我」）：
#   _stream_clients  只放「推流要用的参数」（fps/scale），采集循环每圈读它，
#                    ⛔ 别往里塞大对象（handler 引用会让 socket 被 GC 拖住）。
#   _stream_conns    key(id(self)) -> Handler，只供踢人时摸到底层 socket。
#   _conn_seq        给用户看的连接号（单调递增 1,2,3…），绝不用 id(self)
#                    —— 那是个内存地址，重启就变，还会泄露堆布局。
_stream_conns: dict = {}
_conn_seq = 0


def _conn_register(key, meta: dict) -> int:
    """给一路新连接分配 id 并登记元信息。返回连接号。"""
    global _conn_seq
    with _stream_lock:
        _conn_seq += 1
        meta = dict(meta)
        meta["id"] = _conn_seq
        _stream_clients[key] = meta
    return _conn_seq


def peers_snapshot() -> dict:
    """当前所有连接的可见性快照。

    ⛔ 与 status_dict() 同款教训：以前 HTTP 侧内联手拼一份、GUI 侧再拼一份，
       加字段只改一处，排障就被另一处的旧值带偏。现在两边都走这一个函数。
    """
    now = time.time()
    with _stream_lock:
        snap = [(k, dict(v)) for k, v in _stream_clients.items()
                if isinstance(v, dict)]
    items = []
    for _k, v in snap:
        items.append({
            "id": int(v.get("id", 0)),
            "kind": v.get("kind", "view"),
            "peer": v.get("peer", ""),
            "port": int(v.get("peer_port", 0) or 0),
            "since": round(now - float(v.get("at", now)), 1),
            "fps": int(v.get("fps", 0) or 0),
            "scale": round(float(v.get("scale", 0) or 0), 3),
        })
    items.sort(key=lambda d: d["id"])
    n_ctrl = sum(1 for d in items if d["kind"] == "control")
    return {"n": len(items), "view": len(items) - n_ctrl, "control": n_ctrl,
            "peers": items,
            "exec_allowed": bool(ARGS is not None and
                                getattr(ARGS, "allow_exec", False)),
            "ip_whitelist": bool(_ALLOWED_NETS),
            "audit": bool(ARGS is None or not getattr(ARGS, "no_audit", False))}


# --- 「谁在控制这台机器」（2026-12-04：多主控可见性） ----------------------
# ⛔ 为什么不能复用 peers 里的 kind 标签：那个标签是**猜**出来的
#    （fps>=20 且全尺寸就算 control），墙的格子只要带对参数也能自称 control，
#    反过来控制窗被拥塞降档后还会掉成 view。真正的"控制"只有一条判据 ——
#    这条链路**真的发过键鼠/手柄指令**。所以按对端 IP 独立记账。
#    主控端在 /input 里带上 X-Client-Name，这里就能显示"谁"而不只是"哪个 IP"。
_ctrl_lock = threading.Lock()
_controllers: dict = {}          # peer -> {"peer","name","since","last","ops"}
CTRL_TTL = 90.0                  # 超过这么久没有任何指令 = 不再算"正在控制"


def note_controller(peer: str, name: str = "") -> None:
    """记一笔「这条链路刚发过输入指令」。

    ⛔ 键用 peer+name 而不是只用 peer：同一台机器上开两个主控端（测试/双屏
       场景很常见）时，只用 IP 会把两个窗口合并成一个人，用户就看不到
       「你 + 1 人」这个真实情况了。
    """
    peer = str(peer or "").strip()
    if not peer:
        return                       # 本地宏回放没有对端，不记
    nm = str(name or "")[:64]
    key = f"{peer}|{nm}" if nm else peer
    now = time.time()
    with _ctrl_lock:
        c = _controllers.get(key)
        if c is None:
            _controllers[key] = {"peer": peer, "name": nm,
                                 "since": now, "last": now, "ops": 1}
        else:
            if nm:
                c["name"] = nm
            c["last"] = now
            c["ops"] = int(c.get("ops", 0)) + 1


def controllers_snapshot() -> dict:
    """当前正在控制本机的对端快照（按最近活动排序）。

    ⛔ 与 status_dict()/peers_snapshot() 同款纪律：HTTP 侧和内联状态面板
       都走这一个函数，绝不许各拼一份（加字段只改一处）。
    """
    now = time.time()
    with _ctrl_lock:
        for k, c in list(_controllers.items()):
            if now - float(c.get("last", 0) or 0) > CTRL_TTL:
                _controllers.pop(k, None)
        items = [{"peer": c.get("peer", ""), "name": c.get("name", ""),
                  "since": round(now - float(c.get("since", now)), 1),
                  "idle": round(now - float(c.get("last", now)), 1),
                  "ops": int(c.get("ops", 0))}
                 for c in _controllers.values()]
    items.sort(key=lambda d: d["idle"])
    return {"n": len(items), "items": items,
            "names": [str(d["name"] or d["peer"]) for d in items]}


def kick_peer(cid: int) -> bool:
    """掐断某一路连接（按 peers 里的 id）。

    ⛔ 只删注册表没用：推流线程正卡在 wfile.write() 上，它自己不会醒来，
       连接会一直吊到 TCP 超时。必须**直接关底层 socket** 把它叫醒 ——
       关闭让它手上的 send 抛异常，走 except → finally 照常注销。
    """
    key = None
    with _stream_lock:
        for k, v in _stream_clients.items():
            if isinstance(v, dict) and int(v.get("id", -1)) == int(cid):
                key = k
                break
        st = dict(_stream_clients.get(key) or {}) if key is not None else {}
        h = _stream_conns.pop(key, None) if key is not None else None
    if key is None:
        return False
    audit_log("kick", peer=st.get("peer", ""), kind=st.get("kind", ""),
              id=int(cid), since=round(time.time() - float(st.get("at", 0) or 0), 1))
    if h is None:
        return True
    try:
        h._cw_kicked = True                 # 让审计分得清「被踢」和「自己断了」
        h.close_connection = True
        conn = getattr(h, "connection", None)
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        traceback.print_exc()
    return True


def kick_all_peers() -> int:
    """掐断所有连接（面板「全部踢掉」；返回实际处理的路数）。"""
    with _stream_lock:
        ids = [int(v.get("id", 0)) for v in _stream_clients.values()
               if isinstance(v, dict)]
    n = 0
    for cid in ids:
        n += 1 if kick_peer(cid) else 0
    return n


def _boost_fps() -> int:
    with _stream_lock:
        vals = [(v.get("fps", 0) if isinstance(v, dict) else v)
                for v in _stream_clients.values()]
    return max(vals) if vals else 0


def _wanted_scales() -> dict:
    """当前所有客户端要的缩放档位 -> 各档需要的最小编码间隔（秒）。

    ⛔⛔ 2026-10-09 按档限频：墙格子只要 8fps（不带 fps 参数按空闲档算），
       而控制窗在操作时采集循环跑 30~60fps —— 原实现每出一帧就把**每一档**
       小图重编一遍，等于替 8fps 的格子付了 30fps 的编码钱（py-spy 实测
       有观众态的 CPU 一半在小图编码上）。现在每档按自己最快的观众节奏
       编码，格子的档位 1/8 秒最多编一次，其余帧直接跳过。
    """
    with _stream_lock:
        out: dict = {}
        for v in _stream_clients.values():
            if not isinstance(v, dict):
                continue
            s = round(float(v.get("scale", 0.0) or 0.0), 3)
            if not (0 < s < 1):
                continue
            fps = v.get("fps", 0) or ARGS.fps      # want=0 的老客户端按空闲档
            iv = 1.0 / max(1, min(60, int(fps)))
            if s not in out or iv < out[s]:        # 同档多客户端取最快节奏
                out[s] = iv
    return out


def _raise_timer_resolution() -> None:
    """把 Windows 时钟分辨率提到 1ms。

    ⛔ 不提的话 time.sleep(0.002) 实际睡 **15.6ms**（系统默认 64Hz 时钟）。
       采集循环里这一睡就是每圈白搭一整帧的时间，帧率直接被砍到 30 出头。
       浏览器/游戏都干这事；进程退出时 timeEndPeriod 还原。
    """
    try:
        import atexit
        from ctypes import windll
        windll.winmm.timeBeginPeriod(1)
        atexit.register(windll.winmm.timeEndPeriod, 1)
    except Exception:
        pass


def _wanted_full() -> bool:
    """有没有人真的需要全尺寸帧？

    全尺寸编码 9.8ms/帧，是采集循环里最大的一块。控制窗口按自己大小
    取 0.67/0.8 档、墙格子取 0.25/0.35 档时，全尺寸根本没人看 ——
    那就别编（实测这一项就决定了 45fps 和 60fps 的差别）。

    ⛔⛔ 2026-10-09：**没有任何观众时也不再编**（原来"没人连着=保持常规"，
       实测空闲态仍按 8fps 编全尺寸，py-spy 里 imencode 一家占 13% 样本）。
       /snapshot 现改为 HTTP 线程里现场抓一帧（见 _snapshot），不再依赖
       采集线程的 _frame_jpeg 保熟 —— 空闲态编码可以直接归零。
    """
    if time.time() - _last_snapshot_at < 5.0:
        return True                      # 有人正在截图，得给真图
    with _stream_lock:
        if not _stream_clients:
            return False                 # 没人连着：一张都别编（截图走现场抓）
        for v in _stream_clients.values():
            s = float((v.get("scale", 0.0) if isinstance(v, dict) else 0) or 0.0)
            if s <= 0 or s >= 1.0:       # 没带 scale（老客户端）或要原生分辨率
                return True
    return False


def _full_client_present() -> bool:
    """有没有「真全尺寸观众」（scale<=0 的老客户端 或 scale>=1 的原生档）。"""
    with _stream_lock:
        for v in _stream_clients.values():
            s = float((v.get("scale", 0.0) if isinstance(v, dict) else 0) or 0.0)
            if s <= 0 or s >= 1.0:
                return True
    return False


def _enc_refill(now: float) -> None:
    """按实际经过时间回填编码预算额度（采集循环每圈调一次）。"""
    global _enc_credit_ms, _enc_refill_at
    if _enc_refill_at > 0:
        _enc_credit_ms = min(ENC_BANK_MS,
                             _enc_credit_ms + (now - _enc_refill_at) * ENC_BUDGET_MS)
    _enc_refill_at = now


def _enc_take(kind: str, est_ms: float) -> bool:
    """预算够不够编这一帧？（只判不扣，真编完再用 _enc_spend 按实测耗时扣）。"""
    return _enc_credit_ms >= max(1.0, est_ms) * 0.6


def _enc_spend(kind: str, ms: float) -> None:
    """真编了一帧：扣额度 + 更新该类编码的耗时 EMA（供 /perf 与估算用）。"""
    global _enc_credit_ms
    _enc_credit_ms -= ms
    _enc_ema_ms[kind] = _enc_ema_ms[kind] * 0.9 + ms * 0.1


def _looks_changed(f) -> bool:
    """这一帧和上一帧内容是否不同 —— 降采样缩略图整体比对。

    ⛔ 存在的理由：2026-10-06「画面全卡但命令生效」的最后一层防线。
       采集器半死时 grab() 会不断返回**同一张**画面，采集循环照旧递增 seq，
       主控端收到 17fps 的同一张图 —— 看起来像网络卡/客户端卡，/perf 全绿，
       实际是「推送了 118 帧、内容哈希只有 1 个」。
       采集层不认这种假新帧，主控端就永远等不到那一次真正的更新。

    ⛔ 曾经用「16 个离散采样点求和」—— 实测漏检：采样点间距 270×480 像素，
       40×40 的小块变化正好落在两点之间，签名差 0，完全测不出来。
       现在改成**整体降采样成 16×16 缩略图再比**：覆盖全画面无死角，
       代价仍然可忽略（16×16×3 = 768 字节）。
    """
    global _probe_prev
    if f is None or _np is None:
        return True
    try:
        # ⛔⛔ 2026-10-07 补：**PIL 图像（GDI 降级路径）也必须走这道判据**。
        #    原来只有 numpy 快路径会调它，而 GDI 慢路径在 `_capture_loop` 里
        #    写死 `_pending_src = None` → 这道防线在降级后**完全失效**。
        #    后果正是用户报的「窗口明明卡住却还显示绿色」：降级 GDI 后采集循环
        #    每圈都判"出了帧"→ seq 一直递增 → 同一张冻结画面按 15fps 推给主控端
        #    → 主控端 `_on_decoded` 每次都点绿灯（它只判"解码成功"）。
        if not isinstance(f, _np.ndarray):
            arr = _np.asarray(f)          # PIL.Image -> ndarray
            if arr.ndim != 3 or arr.shape[2] < 3:
                return True
            f = arr[:, :, :3]
        # ⛔⛔ 2026-10-09 换判据实现：原来 `reshape(...).mean(axis=(1,3))`
        #    是 **float64 全图归约** —— 1080p 每帧 4~15ms，py-spy 实测它一家
        #    占整个进程 72% 的 Python 样本；有观众 30fps 时就是每秒 ~0.3 核
        #    纯算术。现在用 cv2 INTER_AREA 直接缩到 32×32（同样是块平均、
        #    无采样盲区），uint8 输出，实测 ~0.3ms，判据语义不变：
        #    「任一格差 >= 2 级，或整图平均差 > 0.5」原样保留。
        #    （1 级以内的微变两边都判"没变"——JPEG 噪声本就 <1 级，
        #    误推一帧的成本反而高于等下一次变化 + 2s 心跳兜底。）
        if cv2 is not None:
            small = cv2.resize(f, (32, 32), interpolation=cv2.INTER_AREA)
        else:
            h, w = f.shape[0], f.shape[1]
            n = 32
            gh, gw = max(1, h // n), max(1, w // n)
            small = f[:gh * n, :gw * n].reshape(n, gh, n, gw, 3).mean(axis=(1, 3))
        prev = _probe_prev
        # ⛔ 基准必须是「上次推送的帧」而不是「上一帧」：画面 A->B->A 时
        #    跟上一帧比会两次都判"变了"，白推一张和 A 一样的图。
        #    dtype/shape 哨兵保留：PIL 慢路径与 cv2 快路径的输出类型不同
        #    （float64 vs uint8），不同类型之间比较没有意义，必须重学基准。
        if (prev is None or getattr(prev, "dtype", None) != small.dtype
                or prev.shape != small.shape):
            _probe_prev = small
            return True
        if cv2 is not None:
            d = cv2.absdiff(small, prev)   # uint8，无溢出
        else:
            d = _np.abs(small - prev)
        # 判据：任一格差异 >= 2.0 级就算变了（灵敏），同时整体平均差 > 0.5 兜底。
        # 阈值取 2.0：JPEG 压缩噪声实测在 1 级以内，光标闪烁/时钟跳动能到 5+。
        changed = bool(d.max() >= 2.0 or d.mean() > 0.5)
        if changed:
            _probe_prev = small      # 只有真的变了才更新基准
        return changed
    except Exception:
        return True


def _abort_stuck_rebuild() -> None:
    """重建线程卡死 → 作废它并强制降级 GDI（宁可慢，不能冻）。

    ⛔⛔ 2026-12-04 实测根因：`dxcam.create()` / `release()` 在 DXGI 会话
       半死（锁屏、显卡驱动重启、切换独占全屏）时会**永久阻塞**。
       而 `_rebuild_capture` 跑在 daemon 线程里，`_rebuilding` 永远是 True
       → 之后每次重建请求都被 `if _rebuilding: return` 挡掉 →
       `_cam` 一直是 None → 采集永久不出帧：
         · 所有客户端每 3s 断流重连（现象「画面一直在连接中」）
         · 每断一次漏一个 handler 线程（它从不写 socket，写超时永不触发）
         · 线程越堆越多，最后和重建竞态一起把进程打成 0xc0000005
       GDI 慢 100 倍但**一定出帧**，且不碰 DXGI 会话。
    """
    global _rebuilding, _rebuild_started_at, _cam_epoch, _backend, _backend_note
    global _cam, _last_frame_at
    _cam_epoch += 1                   # 让那个卡死的线程醒来后无法再挂相机
    _rebuilding = False
    _rebuild_started_at = 0.0
    # ⛔ 锁序 _enc_lock → _cam_lock：先销毁编码器（它持有相机设备的裸指针），
    #    再摘相机。反过来就会留下悬空指针，下一帧 feed 直接 AV。
    with _enc_lock:
        _drop_encoder("重建卡死降级 GDI")
        with _cam_lock:
            dead = _cam
            _cam = None
    _backend = "gdi"
    _backend_note = "GDI BitBlt（dxgi 重建卡死，已强制降级）"
    _last_frame_at = time.time()
    print(f"[capture] ★重建超过 {REBUILD_HANG_SEC:.0f}s 未完成 —— "
          f"判定卡死，作废该线程并强制降级 GDI", flush=True)
    if dead is not None:
        # 释放本身也可能卡；扔进独立线程，绝不拖住采集循环
        threading.Thread(target=_safe_release, args=(dead,), daemon=True).start()


def _safe_release(obj) -> None:
    try:
        obj.release()
    except Exception:
        pass


def _capture_loop() -> None:
    global _frame_jpeg, _screen, _frame_seq, _backend, _cam
    global _cap_tick, _cap_at, _last_frame_at, _src_frame, _pending_src
    global _grab_none, _none_mark0
    # ⛔ 测试钩子（同 /fault 的思路：这类"采集整个不产帧"的故障极难自然复现，
    #    没有钩子就只能等它真的坏）。开启后采集线程直接退出，_frame_jpeg 永远
    #    是空 —— 正是「重建卡死」时的现场，用来验证流孤儿回收判据。
    if os.environ.get("CW_TEST_NO_CAPTURE") == "1":
        print("[capture] ★测试钩子：采集线程不启动（CW_TEST_NO_CAPTURE=1）",
              flush=True)
        return
    _backend = _init_backend()
    print(f"[capture] 采集后端：{_backend} —— {_backend_note}", flush=True)
    miss = 0
    _none_mark0 = _grab_none
    prev_t = 0.0
    while not _STOP.is_set():
        # ⛔⛔ 重建卡死看门狗：dxcam.create()/release() 会永久阻塞在 daemon
        #    线程里，`_rebuilding` 卡在 True 后所有重建请求都被挡掉 →
        #    `_cam` 永远 None → 采集永久不出帧。超时即作废、降级 GDI。
        if _rebuilding and _rebuild_started_at and \
                time.time() - _rebuild_started_at > REBUILD_HANG_SEC:
            _abort_stuck_rebuild()
        # 自适应帧率：3 秒内有输入 = 有人在操作 -> 高帧率；否则回到省带宽档。
        # 再取「控制窗口请求的帧率」的上限：只要在控制，就别掉回 8fps。
        # ⛔⛔ 2026-10-09 补第三态：**一个观众都没有时降到 2fps 保活探测**。
        #    RustDesk 同策略（无观看者时采集近乎停滞）：没人看画面，
        #    高频 grab+变化检测纯属白烧。看门狗的 None 频率判据用的是
        #    实测圈速（_cap_tick_rate），采集节奏变了它自动跟着准。
        with _stream_lock:
            _has_viewers = bool(_stream_clients)
        busy = (time.time() - _last_input_at) < 3.0
        if _has_viewers:
            if busy:
                # ⛔⛔ 2026-10-09：active_fps 是**上限**，不是下限。控制窗现在只
                #    请求 30fps，若采集还按 60fps 跑，就是每秒白抓 30 次
                #    （grab ~7ms × 30 = 2% 全机纯浪费）。采集速率卡在「最快客户端的
                #    实际需求」上：没人要 60fps 就别 60fps 抓，将来有客户端真填
                #    fps=60 时 _boost_fps()=60，这里照旧顶到 60。
                base = min(ARGS.active_fps, max(ARGS.fps, _boost_fps()))
            else:
                base = ARGS.fps
        else:
            base = IDLE_CAPTURE_FPS
        interval = 1.0 / max(1, max(base, _boost_fps()))
        t0 = time.time()
        if prev_t:
            _perf["lap"] += (t0 - prev_t) * 1000      # 上一圈的**实际**间隔（含 sleep）
            _perf["lap_n"] += 1
        prev_t = t0
        _cap_tick += 1
        _cap_at = t0
        _enc_refill(t0)                  # 编码预算回填（按上一圈实际时长）
        try:
            # 前 3 帧必编全尺寸：保证 /snapshot、老客户端（不带 scale）有图可给
            # ⛔ 编码预算：全尺寸编码只对「真全尺寸观众 / 截图」无条件放行——
            #    那一路跳了会推上一张旧图（假新帧）。其余（启动预热）超预算时
            #    跳过本帧全尺寸，小图照常编。
            snap_now = (time.time() - _last_snapshot_at) < 5.0
            full_cli = _full_client_present()
            want_full = full_cli or snap_now or _cap_tick <= 3
            if want_full and not full_cli and not snap_now:
                if not _enc_take("full", _enc_ema_ms["full"]):
                    want_full = False
            data, tried, g_ms, e_ms = _grab_jpeg(want_full)
            if not tried:
                img = _grab()                   # 慢路径（PIL / GDI）
                t1 = time.time()
                g_ms = (t1 - t0) * 1000
                data = None
                e_ms = 0.0
                if img is not None:
                    with _lock:
                        _screen = img.size
                    # ⛔⛔ 2026-10-07：GDI 降级路径**也要过内容变化判据**。
                    #    原来这里写死 `_pending_src = None`，于是降级 GDI 之后
                    #    `_looks_changed` 永远不被调用 → 采集循环每圈都判"出了帧"
                    #    → seq 一直递增 → 同一张冻结画面按 15fps 推给主控端，
                    #    而主控端 `_on_decoded` 只判"解码成功"→ 状态灯一直是绿的。
                    #    这就是用户报的「明明卡住却还显示绿色」。
                    #    现在把 PIL 图像交给 `_looks_changed`（它已支持 PIL 输入），
                    #    让这道防线在慢路径上同样生效。
                    #    注意 `_pending_src` 仍然保持 None：它是 numpy 快路径的
                    #    产物，慢路径的小图走 imdecode，不能混用。
                    if _looks_changed(img):
                        pass          # 变了：正常往下走（下面统一递增 seq）
                    else:
                        # 没变 = 屏幕没动。仍然要把 JPEG 留给 /snapshot 用，
                        # 但**不递增 seq**（不推给客户端）。
                        if ARGS.scale and 0 < ARGS.scale < 1.0:
                            img = _shrink(img,
                                          max(1, int(img.width * ARGS.scale)),
                                          max(1, int(img.height * ARGS.scale)))
                        buf = io.BytesIO()
                        img.save(buf, "JPEG", quality=ARGS.quality, subsampling=2)
                        with _lock:
                            _frame_jpeg = buf.getvalue()
                        _last_frame_at = time.time()
                        e_ms = (time.time() - t1) * 1000
                        dt = time.time() - t0
                        time.sleep(max(0.002, interval - dt))
                        continue
                    if ARGS.scale and 0 < ARGS.scale < 1.0:
                        img = _shrink(img,
                                      max(1, int(img.width * ARGS.scale)),
                                      max(1, int(img.height * ARGS.scale)))
                    buf = io.BytesIO()
                    img.save(buf, "JPEG", quality=ARGS.quality, subsampling=2)
                    data = buf.getvalue()
                    e_ms = (time.time() - t1) * 1000
                _pending_src = None     # 慢路径拿不到 numpy 原始帧，小图走 imdecode
            # 出帧判定：拿到 JPEG，或快路径抓到帧但故意跳过了全尺寸编码
            if data or (tried and _pending_src is not None):
                miss = 0
                _last_frame_at = time.time()
                # H.264 直播：有 h264 客户端时，把原始帧喂给硬编码器
                # ⛔ 放在 _pending_src 非 None 判定之后：GDI 慢路径没有
                #    numpy 原始帧（_pending_src=None），不能喂。
                if _h264_clients and _pending_src is not None:
                    _h264_feed(_pending_src)
                with _lock:
                    if data:
                        _frame_jpeg = data
                    _src_new = _pending_src
                    _src_frame = _pending_src    # 与 seq 同步换，小图就编这一帧
                # ⛔ 第三道防线：内容没变就不递增 seq。
                # 采集器半死时 grab() 会一直返回同一张画面（实测 118 帧哈希全同），
                # 递增 seq 等于告诉所有客户端「有新帧」，于是把同一张图按 17fps
                # 反复推 —— 主控端看起来就是画面冻住，但 /perf 一切正常。
                # 这里用 16 个采样点做廉价比对：静止桌面本来就该判定为「无变化」
                # （dxcam 正常时静止桌面会返回 None，根本走不到这里）。
                if _src_new is not None and not _looks_changed(_src_new):
                    _last_frame_at = time.time()   # 采集器活着，只是不用重编码
                    dt = time.time() - t0
                    time.sleep(max(0.002, interval - dt))
                    continue
                with _lock:
                    _frame_seq += 1
                _ts = time.time()
                _preset_small()                  # 各档小图一次编好（不在推送线程编）
                _perf["small"] += (time.time() - _ts) * 1000
                _perf["grab"] += g_ms
                _perf["rest"] += e_ms
                _perf["n"] += 1
                if e_ms > 0:
                    _enc_spend("full", e_ms)   # 真编了全尺寸才扣预算 + 更新 EMA
            else:
                miss += 1
                # ⛔ 原来是「连续 100 次无帧才重建」：60fps 下要 1.7 秒、8fps 下要 12.5 秒，
                #    而且 grab() 一卡住这个计数根本不涨 —— 画面就永久冻结在那儿了。
                #    改为按时间判定，并在独立线程里重建（重建函数自己也可能卡）。
                #
                # ⛔⛔ 但**不能只看 idle**（2026-10-06 故障注入实测抓到）：
                #    屏幕静止时 grab() 每圈都返回 None，idle 会无限增长，
                #    这里会无休止地重建（实测 14 秒内 rebuild=16 次），而重建
                #    本身要 CreateDuplication —— 越修越卡，画面还是不动。
                #    对照 RustDesk：WouldBlock（=我们的 None）走 try_gdi 计数，
                #    静止时**不重建**；只有真正的 access lost 才重建/降级。
                #    所以判据必须区分：None 频率跟得上采集圈数 = 屏幕没动。
                if _backend == "dxgi" and \
                        (time.time() - _last_frame_at) > NO_FRAME_SEC and \
                        _grab_none - _none_mark0 < _cap_tick_rate() * 0.5:
                    threading.Thread(
                        target=_rebuild_capture,
                        args=(f"{time.time() - _last_frame_at:.1f}s 没出帧"
                              f"（连续 {miss} 圈，None 频率"
                              f" {_grab_none - _none_mark0}/s 偏低）",),
                        daemon=True).start()
                    miss = 0
                    _none_mark0 = _grab_none
                    time.sleep(0.6)          # 给重建一点时间，别疯狂重建
                elif (time.time() - _last_frame_at) > NO_FRAME_SEC:
                    # 屏幕真的静止：给 idle 续命，别让看门狗/这里误判成卡死
                    _last_frame_at = time.time()
                    miss = 0
                    _none_mark0 = _grab_none
        except Exception:
            traceback.print_exc()
        dt = time.time() - t0
        time.sleep(max(0.002, interval - dt))


def _rebuild_capture(reason: str) -> None:
    """重建采集器（只在独立线程里调：dxcam 的销毁/创建自己也可能卡住）。

    ⛔⛔ 2026-10-06 二次真凶：原来这里写的是 `_cam.stop(); _cam.start()`。
    精读 dxcam 源码（site-packages/dxcam/dxcam.py:497）发现 **start() 会把
    camera 切进「后台线程 + ring buffer」模式**（is_capturing=True），此后
    `grab()` 走的是 `_peek_latest_buffered_frame()` —— **不再碰 Desktop
    Duplication，只是读内存里的旧帧**，而且永远不返回 None、永远不抛异常。
    实测（tools/_dxcam_startmode_test.py）：stop()+start() 后 is_capturing
    从 False 变 True，两次 grab 内容完全相同。

    后果是致命的：采集器一旦这样"坏掉"，
      · grab_none 不涨、grab_err 不涨   → 看门狗的异常率判据失效
      · 永远返回同一张旧帧              → 内容变化判据也失效
      · /perf 全部正常                   → 排查时完全看不出异常
    画面就永久冻结在最后一帧，而命令照常生效（走另一条线程的 InputSender）。

    ✅ 正确做法（对照 RustDesk src/server/video_service.rs）：
       RustDesk 恢复时是 **Capturer::new(display) 整个新建 capturer**
       （bail!("SWITCH") 后重建），绝不 stop/start 复用旧对象。
       这里照做：release 旧对象 → dxcam.create() 新建 → 预热验证。
    另外照抄它的三节刹车（DXGI_RECOVERY_*），我们之前**无限重建、永不降级**，
    重建本身又消耗 CreateDuplication，越修越卡：
       10 秒窗口内最多 3 次，超了直接降级 GDI（宁可慢，不能冻）。
    """
    global _backend, _cam, _backend_note, _rebuild_n, _rebuilding
    global _recov_attempts, _recov_window_start, _last_frame_at, _probe_prev
    global _screen, _last_rebuild_at, _cam_epoch, _rebuild_started_at
    if _rebuilding:
        return
    _rebuilding = True
    _rebuild_started_at = time.time()
    epoch = _cam_epoch          # 记住本次重建的代次（看门狗可作废它）
    try:
        now = time.time()
        # ⛔⛔ 限流必须**最先**做（在这之前不能碰任何计数器）。
        #    原来它排在 _recov_attempts / _rebuild_n 之后 —— 被限流挡住的调用
        #    照样把计数加上了，实测"12 秒重建 12 次"里有 9 次其实啥也没干，
        #    而且白白把恢复刹车的次数额度消耗掉，逼着系统过早降级 GDI。
        #    RustDesk 对应的是 DXGI_RECOVERY_FRAME_GRACE=2s（恢复期豁免）。
        if now - _last_rebuild_at < RECOV_MIN_INTERVAL_SEC:
            return
        _last_rebuild_at = now
        # ---- RustDesk 同款刹车：窗口 + 次数上限 ----
        # ⛔ 计数只在**窗口过期**时归零（RustDesk next_attempt 同款），
        #    重建成功不清零 —— "重建成功"≠"根因消失"。
        if _recov_window_start and now - _recov_window_start > RECOV_WINDOW_SEC:
            _recov_window_start = now
            _recov_attempts = 0
        _recov_attempts += 1
        if _recov_attempts > RECOV_MAX_ATTEMPTS:
            raise RuntimeError(
                f"{RECOV_WINDOW_SEC:.0f} 秒内已重建 {_recov_attempts} 次仍无效")
        _rebuild_n += 1
        print(f"[capture] {reason} —— 第 {_rebuild_n} 次重建采集器"
              f"（本窗口第 {_recov_attempts}/{RECOV_MAX_ATTEMPTS} 次）", flush=True)
        # 恢复窗口刚起步时给它一个缓冲，避免"重建还没完成就再判死"的抖动
        _last_frame_at = time.time()

        # ⛔⛔ 摘旧必须在锁内：等采集线程手上那次 grab 退出，
        #   然后 _cam=None，之后任何人再进 _grab_jpeg 都只会看到 None。
        #   出了锁再 release —— 这时已经不可能有人持有旧相机引用。
        #   ⛔ 锁序 _enc_lock → _cam_lock：先销毁编码器再摘相机（见 _enc_lock）。
        with _enc_lock:
            _drop_encoder("采集器重建")
            with _cam_lock:
                old = _cam
                _cam = None
        try:
            if old is not None:
                if getattr(old, "is_capturing", False):
                    old.stop()          # 理论上到不了这（我们从不 start），兜底
                old.release()
        except Exception as e:
            print(f"[capture] 旧采集器释放失败（忽略）：{e}", flush=True)

        if ARGS.backend == "gdi":
            raise RuntimeError("已要求只用 GDI")
        import dxcam
        cam = dxcam.create(output_idx=max(0, _mon_idx), output_color="BGR",
                           processor_backend="numpy")
        if cam is None:
            raise RuntimeError("dxcam.create 返回 None")
        f = None
        for _ in range(3):
            try:
                f = cam.grab()
            except Exception as e:
                cam.release()
                raise RuntimeError(f"新建采集器 grab 抛异常：{e}")
            if f is not None:
                break
            time.sleep(0.15)          # None = 这一瞬间屏幕没变化，不是不可用
        # ⛔ 关键判据：**不能因为 f is None 就判失败**。
        # dxcam 的 grab() 在屏幕静止时正常返回 None（DXGI 只是"没有新帧"），
        # _init_backend 的预热同样不检查返回值 —— 空帧不代表会话失效。
        # 真正说明 DXGI 废了的只有抛异常。所以这里只更新分辨率，不据此降级。
        if f is not None:
            with _lock:
                _screen = (int(f.shape[1]), int(f.shape[0]))
        # ⛔ 挂新也在锁内，并**核对代次**：如果这中间看门狗已判定本次重建卡死、
        #    把进程降级到 GDI，就丢弃这个新采集器 —— 否则它会把半死状态又挂回去。
        with _cam_lock:
            stale = epoch != _cam_epoch
            if not stale:
                _cam = cam
        if stale:
            try:
                cam.release()
            except Exception:
                pass
            print("[capture] 重建已完成但看门狗已降级 GDI，丢弃新采集器",
                  flush=True)
            return
        _probe_prev = None             # 新采集器的画面基准必须重学
        _backend = "dxgi"
        _backend_note = "DXGI Desktop Duplication（已自动重建恢复）"
        # ⛔ 这里**不能**清零 _recov_attempts（我原先写错了）。
        #    对照 RustDesk DxgiRecoveryState::next_attempt()：计数只在
        #    **窗口过期**时归零，重建成功不清零 —— 因为「重建成功」不等于
        #    「根因消失」。ring buffer 这类故障每帧都会再次判坏，清零等于
        #    让刹车永远不触发（实测 12 秒重建 87 次）。清零只在 _try_upgrade_dxgi
        #    那种"检测到真恢复"的路径做。
        print(f"[capture] 采集器重建成功（{_screen[0]}x{_screen[1]}）", flush=True)
    except Exception as e:
        with _enc_lock:
            _drop_encoder("降级 GDI")
            with _cam_lock:
                dead = _cam
                _cam = None
        try:
            if dead is not None:
                dead.release()
        except Exception:
            pass
        _backend = "gdi"
        _backend_note = f"GDI BitBlt（dxgi 失效已自动降级：{e}）"
        print(f"[capture] 已降级 GDI —— 画面会慢但不会停（{e}）", flush=True)
    finally:
        _rebuilding = False
        _rebuild_started_at = 0.0


def _try_upgrade_dxgi() -> None:
    """GDI 兜底期间定期把 dxgi 捡回来（解锁屏、退出全屏游戏之后）。"""
    global _backend, _cam, _backend_note, _probe_prev, _recov_attempts
    global _rebuilding, _screen, _recov_window_start, _last_rebuild_at
    global _cam_epoch, _rebuild_started_at
    if _backend != "gdi" or ARGS.backend == "gdi" or _rebuilding:
        return
    _rebuilding = True                    # 防与 _rebuild_capture 并发建采集器
    _rebuild_started_at = time.time()     # 与 _rebuild_capture 同一套卡死看门狗
    epoch = _cam_epoch
    try:
        import dxcam
        cam = dxcam.create(output_idx=max(0, _mon_idx), output_color="BGR",
                           processor_backend="numpy")
        if cam is None:
            return
        f = None
        for _ in range(3):
            try:
                f = cam.grab()
            except Exception:
                try:
                    cam.release()
                except Exception:
                    pass
                return                    # 抛异常才是真不可用
            if f is not None:
                break
            time.sleep(0.15)              # None = 屏幕静止，不是不可用
        if f is not None:
            with _lock:
                _screen = (int(f.shape[1]), int(f.shape[0]))
        # ⛔ 与 _rebuild_capture 同样的锁序与代次核对（见 _enc_lock / _cam_epoch）
        with _enc_lock:
            _drop_encoder("切回 DXGI")
            with _cam_lock:
                stale = epoch != _cam_epoch
                if not stale:
                    _cam = cam
                    _backend = "dxgi"
        if stale:
            try:
                cam.release()
            except Exception:
                pass
            return
        _probe_prev = None                # 新采集器必须重学画面基准
        _recov_attempts = 0               # 这里才是"确认恢复"，可以清零刹车
        _recov_window_start = time.time()
        _last_rebuild_at = time.time()
        _backend_note = "DXGI Desktop Duplication（已自动恢复）"
        print(f"[capture] dxcam 已恢复，切回 DXGI（{_screen[0]}x{_screen[1]}）",
              flush=True)
    except Exception:
        pass
    finally:
        _rebuilding = False
        _rebuild_started_at = 0.0


# 低分辨率副本缓存：墙上的格子只有巴掌大，却要为主控端付 10ms/帧的全额解码代价。
# 同一帧、同一个 scale 只编码一次，所有墙格子共用 —— 8 路也只有一份开销。
_small_cache: dict = {"map": {}}        # scale(3位小数) -> {"seq","data"}
_small_lock = threading.Lock()


def _small_jpeg(scale: float):
    """取本帧该档位的小图 —— **只读缓存，绝不当场编码**。

    ⛔ 以前让 8 个推送线程各自编码：并发 miss 时同一帧同一档被编 8 遍
       （imdecode+resize+encode，每遍 ~10ms，GIL 里全是串行），
       实测把 60fps 的流硬拖到 4.4fps。编码统一由采集线程的 _preset_small()
       做；这里没命中就返回 None，推送方跳过这一帧（下一帧 16ms 后就到）。
    """
    if not (0 < scale < 1):
        return None
    key = round(float(scale), 3)
    with _lock:
        seq = _frame_seq
    with _small_lock:
        e = _small_cache["map"].get(key)
        if e and e.get("seq") == seq and e.get("data"):
            return e["data"]
    return None


def _small_jpeg_now(scale: float):
    """缓存没命中时**当场**编一张小图（新连接首帧 / 静止画面的心跳兜底）。

    ⛔⛔ 为什么必须有（2026-12-04 实测）：`_preset_small` 只在「有新帧要推」
       时跑（采集循环里紧跟 `_frame_seq += 1`）。屏幕静止时 seq 不动，
       于是「刚连上、而这一档从没被谁要过」的客户端永远取不到
       `_small_jpeg`（返回 None）→ 推流线程一个字节都不写 → 客户端
       10 秒握手超时 → 断开重连 → 周而复始。审计日志现场：
       同一主控 IP 每隔 **10.0 秒** 开一次关一次（secs 全是 10.0），
       用户看到的就是「格子一直未连接 / 另一个主控端看到未连接」。
       这不是"网络不通"，是**我们没发首帧**。
    ⛔ 只给 miss 的那一次兜底用：编完写回缓存（带当前 seq），后续帧照旧命中，
       不会退化成"每个推送线程各自编码"的老路。
    """
    if cv2 is None or _np is None:
        return None
    if not (0 < scale < 1):
        return None
    key = round(float(scale), 3)
    with _lock:
        seq = _frame_seq
        raw = _src_frame
        full = _frame_jpeg
    try:
        if raw is not None:
            src = raw
        elif full:
            src = cv2.imdecode(_np.frombuffer(full, dtype=_np.uint8),
                               cv2.IMREAD_COLOR)
            if src is None:
                return None
        else:
            return None
        h, w = src.shape[0], src.shape[1]
        if h < 2 or w < 2:
            return None
        img = cv2.resize(src, (max(1, int(w * scale)), max(1, int(h * scale))),
                         interpolation=cv2.INTER_AREA)
        q = int(getattr(ARGS, "quality", 60) if ARGS is not None else 60)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        if not ok:
            return None
        data = buf.tobytes()
    except Exception:
        return None
    with _small_lock:
        m = _small_cache["map"]
        m[key] = {"seq": seq, "data": data, "t": time.time()}
        # ⛔ 和 _preset_small 同款闸：scale 来自 query 参数（谁都能传），
        #    只靠 round(,3) 也能凑出上千个键。档位数量异常就整体清空，
        #    宁可让下一帧重编，也不能让缓存无上限涨。
        if len(m) > 8:
            m.clear()
            m[key] = {"seq": seq, "data": data, "t": time.time()}
    return data


def _preset_small() -> None:
    """采集线程里把本帧**每种档位各编一次**，推送线程只取不编。

    ⛔⛔ 2026-10-09 按档限频（配合 _wanted_scales 返回的间隔）：距离该档
       上次编码不足 min_interval 时跳过 —— 该档观众（墙格子）本来也只按
       自己的帧率收帧，多编的帧没人消费。跳过时该档缓存 seq 落后，
       推送线程 _small_jpeg 取不到匹配 seq 会跳过这一帧，符合预期。
    """
    if cv2 is None or _np is None:
        return
    scales = _wanted_scales()
    if not scales:
        return
    with _lock:
        seq = _frame_seq
        raw = _src_frame
        full = _frame_jpeg
    if seq < 0:
        return
    if not full and raw is None:
        return                      # 既没有全尺寸 JPEG 也没有原始帧，编不了
    now = time.time()
    for s, min_iv in scales.items():
        with _small_lock:
            e = _small_cache["map"].get(s)
            if e and e.get("seq") == seq:
                continue                       # 本帧这档已经编好了
            if e and min_iv > 0 and now - e.get("t", 0.0) < min_iv - 0.002:
                continue                       # 该档还没到它自己的节奏，跳过
        # ⛔ 编码预算：超预算时跳过这一档本帧的编码（采集/检测照跑，
        #    该档观众少收一帧、下一帧补上——视觉上只是 fps 自适应封顶）。
        if not _enc_take("small", _enc_ema_ms["small"]):
            continue
        try:
            src = raw
            if src is None or not getattr(src, "size", 0):
                src = cv2.imdecode(_np.frombuffer(full, _np.uint8),
                                   cv2.IMREAD_COLOR)
            if src is None:
                continue
            t_s = time.time()
            small = cv2.resize(src, None, fx=s, fy=s,
                               interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(
                ".jpg", small,
                [int(cv2.IMWRITE_JPEG_QUALITY), int(ARGS.quality)])
            if not ok:
                continue
            out = buf.tobytes()
            _enc_spend("small", (time.time() - t_s) * 1000)
        except Exception:
            continue
        with _small_lock:
            m = _small_cache["map"]
            m[s] = {"seq": seq, "data": out, "t": time.time()}
            if len(m) > 8:                     # 档位异常膨胀时兜底清空
                m.clear()


def _cap_tick_rate() -> float:
    """采集循环每秒能跑多少圈（用来判断 grab 返回 None 的频率是否「正常」）。

    看门狗区分「屏幕静止」和「采集器死了」的依据：正常跑时 grab 每圈都会问一次，
    所以静止期间的 None 频率 ≈ 采集频率；卡死时频率会明显偏低。
    用采集循环实测的圈间隔（_perf["lap"]/lap_n）换算，比硬编码常数准 ——
    帧率被 /stream 的 fps 参数改过时依然成立。
    """
    n = _perf.get("lap_n", 0)
    if not n:
        return 15.0
    lap = _perf.get("lap", 0.0) / n          # 毫秒
    if lap <= 0.5:
        return 60.0
    return max(3.0, min(60.0, 1000.0 / lap))


def _capture_watchdog() -> None:
    """采集看门狗：三条独立判据，任一命中就重建采集器。

    a) **多久没出成功帧** —— grab() 长期返回 None（屏幕真静止 / Duplicate 失效）
    b) **grab 异常率** —— 2026-10-06 画面全卡的直接原因：grab() 抛异常时
       `_pending_src` 留着旧帧，出帧判定被蒙混成「成功」，_last_frame_at 一直刷新，
       判据 a 永远不触发，于是把同一张旧图反复推给主控端（实测 118 帧内容哈希
       完全相同、grab_err 每秒 +52、frame_age_s=0）。所以异常率必须单独盯着。
    c) **采集线程死了** —— tick 不再增长（/perf 可查）

    ⛔⛔ 2026-10-06 现场根因：函数体里写了 `_last_frame_at = time.time()`
       （给静止桌面续命），Python 据此把它当成**局部变量**，函数一进入就抛
       `UnboundLocalError` -> **看门狗线程当场死亡** -> 从此采集器半死无人救，
       画面永久冻结在最后一帧，而命令照常生效（用户报「画面全卡、重连无效、
       命令生效」），/perf 还能全绿。
       两道保险：① 顶部 global 声明 ② 整个循环体 try/except 兜底，
       **看门狗绝不允许自己死**（死了就再也没有自愈能力了）。
    """
    global _last_frame_at, _grab_none
    last_up = time.time()
    err_mark = 0
    none_mark = _grab_none
    try:
        _watchdog_loop(last_up, err_mark, none_mark)
    except Exception:
        traceback.print_exc()
        print("[capture] 看门狗异常退出 —— 重新拉起", flush=True)
        while not _STOP.is_set():          # 兜底：绝不让看门狗消失
            time.sleep(2.0)
            try:
                _watchdog_loop(time.time(), _grab_err, _grab_none)
                return
            except Exception:
                traceback.print_exc()


def _watchdog_loop(last_up: float, err_mark: int, none_mark: int) -> None:
    """看门狗主循环（单趟）。抽出来是为了外层能整体重试。

    ⛔ 这里必须 `global _last_frame_at`：函数体里会给静止桌面续命
       （`_last_frame_at = time.time()`），Python 一旦看到局部赋值就把名字
       判成局部变量，函数入口处 `idle = now - _last_frame_at` 直接抛
       UnboundLocalError，看门狗线程当场死 —— 2026-10-06 画面全卡的根因。
    """
    global _last_frame_at
    while not _STOP.is_set():
        try:
            time.sleep(1.0)
            now = time.time()
            idle = now - _last_frame_at
            if _backend != "dxgi":
                # ⛔⛔ 这里原来写的是「每 60 秒才尝试捡回 dxgi」——
                #    实测（故障注入）：降级 GDI 后画面就一直是慢 100 倍的
                #    BitBlt，用户要干等一分钟才可能恢复，体验上等于"没修"。
                #    GDI 只是兜底（保证有画面），DXGI 才是正常态，所以要勤试。
                #    代价：dxcam.create 在坏设备上很快返回失败，开销可忽略。
                if now - last_up > GDI_RETRY_SEC:
                    threading.Thread(target=_try_upgrade_dxgi,
                                     daemon=True).start()
                    last_up = now
                continue
            # 判据 b：这一秒里 grab 抛异常的次数
            err_1s = _grab_err - err_mark
            err_mark = _grab_err
            if err_1s >= 5:
                # 连续异常说明 Duplicate 会话已废。重建用「整个新建 capturer」
                # （对照 RustDesk Capturer::new），不用 stop/start —— start()
                # 会把 dxcam 切进 ring buffer 模式，之后 grab 只读旧帧。
                threading.Thread(target=_rebuild_capture,
                                 args=(f"每秒 {err_1s} 次 grab 异常",),
                                 daemon=True).start()
                time.sleep(2.0)          # 给重建留时间，别每秒都重建
                err_mark = _grab_err
                continue
            # 判据 a：出帧时间判定。必须区分「屏幕真静止」和「采集器死了」——
            #   静止：grab 持续返回 None（grab_none 每秒 ≈ 采集圈数）
            #   死了：要么抛异常（上面判据 b），要么被 ring buffer 化（返回 None
            #        但**频率低得多**，因为采集循环正卡在别处）
            if idle > NO_FRAME_SEC:
                none_1s = _grab_none - none_mark
                none_mark = _grab_none
                if none_1s >= _cap_tick_rate() * 0.5:
                    # None 频率跟得上采集圈数 = grab 在正常跑，只是屏幕没变
                    _last_frame_at = time.time()      # 静默期不计入卡死
                    continue
                none_mark = _grab_none
                threading.Thread(target=_rebuild_capture,
                                 args=(f"{idle:.1f}s 没出帧"
                                       f"（None 频率 {none_1s} 偏低）",),
                                 daemon=True).start()
                time.sleep(2.0)
        except Exception:
            # 单趟出错不能让看门狗死：记下来继续跑
            traceback.print_exc()


# ---------------------------------------------------------------- 键鼠注入
from pynput.keyboard import Controller as KbController, Key as KbKey
from pynput.mouse import Button as MouseButton, Controller as MouseController

MOUSE = MouseController()
KBD = KbController()


_KEYMAP = {
    "enter": KbKey.enter, "return": KbKey.enter, "esc": KbKey.esc, "escape": KbKey.esc,
    "space": KbKey.space, "backspace": KbKey.backspace, "tab": KbKey.tab,
    "delete": KbKey.delete, "del": KbKey.delete, "home": KbKey.home, "end": KbKey.end,
    "pageup": KbKey.page_up, "pagedown": KbKey.page_down,
    "up": KbKey.up, "down": KbKey.down, "left": KbKey.left, "right": KbKey.right,
    "win": KbKey.cmd, "cmd": KbKey.cmd, "super": KbKey.cmd,
    "ctrl": KbKey.ctrl_l, "control": KbKey.ctrl_l, "alt": KbKey.alt_l,
    "shift": KbKey.shift_l, "capslock": KbKey.caps_lock,
    "insert": KbKey.insert, "menu": KbKey.menu, "printscreen": KbKey.print_screen,
    "media_vol_up": KbKey.media_volume_up, "media_vol_down": KbKey.media_volume_down,
    "media_play": KbKey.media_play_pause, "media_next": KbKey.media_next,
    "media_prev": KbKey.media_previous,
}
for _i in range(1, 13):
    _KEYMAP[f"f{_i}"] = getattr(KbKey, f"f{_i}")

# ⛔ 回放端 _resolve_key 只认 _KEYMAP，而录制端 pynput 按**物理键**送来的是
#    带左右后缀的名字（ctrl_l/ctrl_r/shift_l/shift_r/alt_l/alt_r/alt_gr/cmd_r…），
#    以及拼写与别名不同的名字（caps_lock/page_up/page_down/print_screen/
#    media_*）。缺了这些名字，回放时 _resolve_key 抛 ValueError 被 _macro_inject
#    吞掉 —— **宏里的修饰键/特殊键静默丢失**（游戏连招 Ctrl/Shift 组合全废）。
#    最稳的修法：把 pynput 所有 Key 成员按它自己的 .name 直接映回自己，
#    一次补齐全部左右变体与命名差异；上面的友好别名（enter/return/esc/win…）
#    继续保留，不冲突。
for _k, _v in KbKey.__members__.items():
    _KEYMAP.setdefault(_k, _v)

# 上档字符 -> 它的下档键（要打出来必须同时按住 Shift）。
# 缺了这张表，'!' 会变成 '1'、'?' 会变成 '/'。
_SHIFTED = {"~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
            "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
            "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
            ":": ";", "\"": "'", "<": ",", ">": ".", "?": "/"}

_BUTTONMAP = {"left": MouseButton.left, "right": MouseButton.right,
              "middle": MouseButton.middle,
              # 鼠标侧键（后退/前进）：以前主控端把 XButton1/2 错发成 "left"，
              # 侧键一点等于左键一点 —— 游戏/浏览器后退前进全废
              "x1": MouseButton.x1, "back": MouseButton.x1,
              "x2": MouseButton.x2, "forward": MouseButton.x2}

_pressed = {"keys": set(), "buttons": set()}   # 看门狗记录（存键名字符串）
_last_input_at = time.time()   # 任意事件（含移动）——纯静默判定用
_last_press_at = _last_input_at  # 仅“按下类”事件——长按续命判定用

# 看门狗口径（秒）：
#   SILENCE   —— 完全失声：任何事件都没有，直接松（原来是 6s，保留）
#   HOLD_MAX  —— 一直有移动事件但按下后很久没再按过/没松开：也松
#     （修掉“拖出窗口丢 up + 鼠标持续移动 → 左键永远按住”的经典卡键）
SILENCE = 6.0        # 完全失声
HOLD_MAX = 10.0      # 按住 + 近 2s 无事件
KEY_HOLD_MAX = 20.0  # 按键按住上限（长按 20s 基本不可能是有意的）
MOUSE_HOLD_MAX = 30.0  # 鼠标键按住上限（连续拖 30s 同样不正常；正常拖动都在几秒内）


def _resolve_key(k) -> tuple:
    """键名 -> (pynput 键, 是否需要额外按住 Shift)。

    ⛔ 以前这里写 `k = str(k).lower()`，把 'H' 变成 'h'、'!' 变成 '1' ——
    于是远端打字**大小写和上档符号全丢**（实测：发 'Hello 世界 123!'，
    记事本里收到的是 'hello 世界 123!'）。现在上档字符显式补 Shift。
    """
    k = str(k)
    low = k.lower()
    if low in _KEYMAP:
        return _KEYMAP[low], False
    if len(k) == 1:
        if k in _SHIFTED:                  # !@#$%^&*()_+{}|:"<>? 等
            return _SHIFTED[k], True
        if k.isupper():                    # A~Z
            return low, True
        return k, False                    # 小写字母 / 数字 / 中文字符
    raise ValueError(f"unknown key: {k}")


# ---------------------------------------------------------------- 输入后端
# 两套实现，接口一致，运行时二选一：
#   SendInputBackend   —— pynput，用户态 API，装好即用，但带 LLMHF_INJECTED 标记
#   InterceptionInput  —— 内核过滤驱动，事件无注入标记，游戏/UAC 场景才认
# _pressed 里统一存“键名字符串”，两套后端都能凭名字松开。

# ---- 绝对移动必须直发 SendInput（2026-10-05 取证结论）----
# ⛔ pynput 的 MOUSE.position 底层是 SetCursorPos：
#   * 它绕过系统输入队列，**不产生 WM_INPUT（Raw Input）** —— 用 Raw Input
#     读鼠标的应用（多数游戏、部分专业软件）完全看不到光标移动；
#   * RustDesk(enigo win_impl.rs) 的所有鼠标事件一律 SendInput，绝对坐标
#     用 MOUSEEVENTF_MOVE|ABSOLUTE，映射公式 v*65535/extent —— 照抄。
# 按键/滚轮 pynput 本来就是 SendInput，只有移动是"二等公民"，这里补齐。
import ctypes as _ctypes
from ctypes import wintypes as _wintypes

user32_si = _ctypes.WinDLL("user32", use_last_error=True)


class _MOUSEINPUT(_ctypes.Structure):
    _fields_ = [("dx", _wintypes.LONG), ("dy", _wintypes.LONG),
                ("mouseData", _wintypes.DWORD), ("dwFlags", _wintypes.DWORD),
                ("time", _wintypes.DWORD), ("dwExtraInfo", _ctypes.c_size_t)]


class _INPUT_UNION(_ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]      # 键盘分支由 pynput 负责，这里只发鼠标


class _INPUT(_ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", _wintypes.DWORD), ("u", _INPUT_UNION)]


user32_si.SendInput.argtypes = (_ctypes.c_uint, _ctypes.POINTER(_INPUT),
                                _ctypes.c_int)
_MI_ABSOLUTE = 0x0001 | 0x8000         # MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE


def _send_mouse_abs(nx: float, ny: float) -> None:
    """归一化 0..1 -> 0..65535 绝对移动（主屏；与采集/坐标协议一致）。"""
    nx = 0.0 if nx < 0 else (1.0 if nx > 1 else float(nx))
    ny = 0.0 if ny < 0 else (1.0 if ny > 1 else float(ny))
    inp = _INPUT(type=0)
    inp.mi = _MOUSEINPUT(int(nx * 65535), int(ny * 65535), 0, _MI_ABSOLUTE, 0, 0)
    user32_si.SendInput(1, _ctypes.byref(inp), _ctypes.sizeof(_INPUT))


class SendInputBackend:
    name = "sendinput"
    note = "SendInput（用户态 API，带注入标记）"

    def move_abs(self, x: float, y: float) -> None:
        # 绝对坐标与屏幕分辨率无关，_screen 没就绪（首帧前）也能正确落点
        # （以前 _screen=(0,0) 时 `x*(sw or 1)` 会把光标摔到左上角）
        _send_mouse_abs(float(x), float(y))

    def mouse_down(self, name: str) -> None:
        MOUSE.press(_BUTTONMAP.get(str(name).lower(), MouseButton.left))

    def mouse_up(self, name: str) -> None:
        MOUSE.release(_BUTTONMAP.get(str(name).lower(), MouseButton.left))

    def wheel(self, dy: int = 0, dx: int = 0) -> None:
        MOUSE.scroll(dx, dy)

    def key_down(self, name: str) -> None:
        key, shift = _resolve_key(name)
        if shift:                 # 先按 Shift 再按键，否则 'A' 出来是 'a'
            KBD.press(KbKey.shift)
        KBD.press(key)

    def key_up(self, name: str) -> None:
        key, shift = _resolve_key(name)
        KBD.release(key)
        if shift:                 # 反序松开，别把 Shift 留在远端按住
            KBD.release(KbKey.shift)

    def type_text(self, text: str) -> None:
        KBD.type(str(text))

    def release_all(self) -> None:
        """松掉本后端记着的全部键钮（接口与 InterceptionBackend 对齐）。

        SendInput 本身靠 _pressed 记账，这里只做兜底清空 —— release_all()
        会先遍历 _pressed 再调本方法，所以不会漏、也不会重复松。
        """
        for b in list(_pressed["buttons"]):
            try: self.mouse_up(b)
            except Exception: pass
        for k in list(_pressed["keys"]):
            try: self.key_up(k)
            except Exception: pass

    def close(self) -> None:
        pass


IN = SendInputBackend()          # 占位，main() 里按探测结果替换
_input_note = SendInputBackend.note

# ---- Interception（内核驱动后端）----------------------------------------
# ⛔ 为什么**实时控制不走**它，只让宏走：
#   实时控制要求"点了立刻有反馈"，而 Interception 的鼠标**只支持相对移动**
#   （头文件里那个 INTERCEPTION_MOUSE_MOVE_ABSOLUTE 对真鼠标无意义），
#   要落到绝对位置必须读回光标位置做闭环校正 —— 每次 move 多 1~2 次
#   GetCursorPos 往返。远端拖拽/画图这类高频操作会明显变"黏"。
#   宏回放则是**离线批量按表走**，多花几十微秒完全无感，却能拿到无注入标记
#   的内核级事件 —— 这正是宏场景（防检测）真正需要的收益。
#   换句话说：两条路各取所长，不是"能用驱动就全换"。
#
#⚠️ 上面那段"只支持相对移动"是**当时的错判**，2026-10-06 实测已推翻：
#   flags=0x0001 + 0..65535 归一化覆盖虚拟桌面 = 真绝对定位，误差 0 像素。
#   详见 icp.move_abs 的注释。实时控制仍留 SendInput（延迟已被验证够低，
#   RTT 0.67ms / 光标真动 1.30ms），但现在**用户可以自己选**，不再写死。
MACRO_IN = None                  # 宏专用后端（默认 Interception）；None = 用 IN
MACRO_MODE = "auto"              # 宏注入通道选择（见 BACKEND_CHOICES）
_macro_inject_mode = "sendinput"  # 实时控制注入通道选择（低延迟优先）
_macro_in_note = ""


def _mode_from(name, default="auto") -> str:
    """把外部传入的通道名规整成合法值。未知值一律回落到 auto（不抛异常）。

    ⛔⛔ 这里踩过一个非常典型的静默失效：`BACKEND_CHOICES` 是**元组的元组**
    （值, 中文名, 要驱动, 说明），拿 `v in BACKEND_CHOICES` 去判断等于在比
    四元组，永远为 False —— 于是**任何**选择都被悄悄改成默认值。
    症状是"下拉框选了仅内核驱动，状态栏却还是 auto"，而且不报任何错。
    → 必须显式取第一列。判据一律用 `A._mode_from(x) == x` 这种往返断言。
    """
    v = str(name or "").strip().lower()
    return v if v in _MODE_VALUES else default


# ---- 后端注册表：一份"可选驱动"的目录 -------------------------------
# 每项 = (值, 中文名, 是否需要驱动, 说明)
# ⚠️ 顺序即 GUI 下拉框顺序，第一个是默认。
BACKEND_CHOICES = (
    ("auto", "自动（优先内核驱动）", False,
     "驱动已生效就用内核通道，否则用系统接口。推荐。"),
    ("interception", "仅内核驱动", True,
     "强制走 Interception。驱动缺失时宏拒绝播放并说明原因 —— "
     "绝不静默换回系统接口（静默降级会让人以为宏有内核级效果）。"),
    ("sendinput", "仅系统接口", False,
     "强制走 SendInput，不需要驱动。兼容性最好，但事件带注入标记。"),
)
_MODE_VALUES = tuple(c[0] for c in BACKEND_CHOICES)


def _interception_backend():
    """构造 Interception 后端；不可用返回 (None, 原因)。绝不抛异常。"""
    try:
        import icp as _icp_mod
    except Exception as e:                     # pragma: no cover
        return None, f"Interception 模块不可用（{e}）"
    b = _icp_mod.make_backend()
    if b is None:
        st = _icp_mod.driver_status()
        return None, f"Interception 未启用（{st.get('detail', '?')}）"
    return b, _icp_mod.InterceptionBackend.note


def _init_macro_backend(mode: str = None) -> None:
    """按 MACRO_MODE 决定宏回放走哪条注入通道。

    ⚠️ 三种模式的语义差别是**刻意的**，尤其 interception（强制）那一档：
       选了它又拿不到驱动时，必须让宏**拒绝播放**，而不是偷偷用 SendInput
       —— 否则用户以为"宏有内核级效果"，实际全是带注入标记的事件，
       这个错误会一直到他被反作弊拦下才发现。
    """
    global MACRO_IN, MACRO_MODE, _macro_in_note
    MACRO_MODE = _mode_from(mode if mode is not None else MACRO_MODE)
    MACRO_IN = None
    if MACRO_MODE == "sendinput":
        _macro_in_note = "已指定「仅系统接口」"
        return
    b, note = _interception_backend()
    if b is not None:
        MACRO_IN = b
        _macro_in_note = note
        return
    if MACRO_MODE == "interception":
        # 强制模式：明确失败，不降级
        _macro_in_note = f"不可用（{note}）"
    else:
        _macro_in_note = f"{note} → 已回落到系统接口"


def macro_backend_name() -> str:
    """宏回放当前实际走的后端（给 GUI/诊断显示）。"""
    return getattr(MACRO_IN, "name", None) or getattr(IN, "name", "sendinput")


def macro_backend_note() -> str:
    return _macro_in_note or getattr(IN, "note", "")


def macro_mode() -> str:
    return MACRO_MODE


def macro_backend_available(mode: str = None) -> bool:
    """某个通道当前能不能真跑起来（GUI 用来置灰不可选项）。

    ⚠️ 判据必须是"驱动能不能建出 context"，不能是"装没装"——
    装了没重启时 _driver_files() 有记录但建不出 context，宏一样跑不了。
    """
    m = _mode_from(mode if mode is not None else MACRO_MODE)
    if m == "sendinput":
        return True
    try:
        import icp as _icp_mod
        return bool(_icp_mod.driver_ready())
    except Exception:
        return False


def set_macro_mode(mode: str, apply_now: bool = True) -> str:
    """运行时切换宏注入通道（GUI 下拉框直接调它），返回给用户看的一句话。

    ⚠️ 切换前必须 release_all：旧通道上正按着的键（如 Interception 的 Shift）
    在新通道上是松不开的，不松就会卡键。
    """
    m = _mode_from(mode)
    try:
        release_all()
    except Exception:
        pass
    if apply_now:
        _init_macro_backend(m)
    else:
        global MACRO_MODE
        MACRO_MODE = m
    label = dict((v, n) for v, n, _x, _d in BACKEND_CHOICES).get(m, m)
    if m != "sendinput" and not macro_backend_available(m):
        return f"已选「{label}」，但驱动当前不可用 —— 宏会明确报错而不是偷偷降级"
    return f"宏注入通道：{label}（当前实际走 {macro_backend_name()}）"


def inject_mode() -> str:
    return _macro_inject_mode


def inject_backend_available(mode: str = None) -> bool:
    m = _mode_from(mode if mode is not None else _macro_inject_mode)
    if m == "sendinput":
        return True
    try:
        import icp as _icp_mod
        return bool(_icp_mod.driver_ready())
    except Exception:
        return False


def set_inject_mode(mode: str, apply_now: bool = True) -> str:
    """切换**实时控制**（主控端键鼠）的注入通道。

    与宏通道分开：远控要求低延迟（实测 SendInput RTT 0.67ms 已够快），
    而宏要求无注入标记 —— 两者诉求相反，所以给两个独立开关。
    """
    global IN, _input_note, _macro_inject_mode
    m = _mode_from(mode)
    try:
        release_all()
    except Exception:
        pass
    if m == "sendinput":
        IN = SendInputBackend()
        _input_note = SendInputBackend.note
    else:
        b, note = _interception_backend()
        if b is not None:
            IN = b
            _input_note = "内核通道" + note
        elif m == "interception":
            # 强制模式不可用 → 保持现状（SendInput），但明确告知，
            # 不能让远控静默走错通道还让用户以为是内核级。
            _input_note = f"强制内核通道不可用（{note}），实时控制仍走系统接口"
            _macro_inject_mode = "sendinput"
            return "强制内核通道不可用：" + note + " —— 实时控制已保持系统接口"
        else:
            IN = SendInputBackend()
            _input_note = f"{note} → 实时控制已回落到系统接口"
    _macro_inject_mode = m
    label = dict((v, n) for v, n, _x, _d in BACKEND_CHOICES).get(m, m)
    return f"实时控制注入：{label}（当前实际走 {getattr(IN, 'name', '?')}）"


def _init_input_backend(mode: str = None) -> None:
    """键鼠实时控制注入后端（默认 SendInput，可选 Interception）。

    曾经还有一条 Interception 内核过滤驱动分支（agent/icp.py），因为要管理员
    装驱动 + 重启、且未 WHQL 签名，项目定调不用，已整体删除。
    —— 2026-10-06 起该文件重新落地，宏与实时控制**都**可以选它，
    各自的取舍见 _init_macro_backend / set_inject_mode 的注释。
    """
    global IN, _input_note, _macro_inject_mode
    _macro_inject_mode = _mode_from(
        mode if mode is not None else _macro_inject_mode, "sendinput")
    IN = SendInputBackend()
    _input_note = SendInputBackend.note
    if _macro_inject_mode == "interception":
        b, note = _interception_backend()
        if b is not None:
            IN = b
            _input_note = "内核通道" + note
        else:
            _macro_inject_mode = "sendinput"
            _input_note = f"内核通道不可用（{note}）→ 用系统接口"


def _watchdog() -> None:
    """防卡键看门狗（双口径）。

    a) 完全失声 SILENCE(6s)                          -> 松（控制端崩溃/断网/关页面）
    b) 按住 HOLD_MAX(10s) 且近 2s 无事件              -> 松
    c) 按键按住 KEY_HOLD_MAX(20s) / 鼠标键 MOUSE_HOLD_MAX(30s)
                                                     -> 无条件松
       （b/c 专门修“丢了 mouseup/keyup 却还在发 move 续命”导致的永久按住）
    """
    while not _STOP.is_set():
        time.sleep(1.0)
        if not (_pressed["keys"] or _pressed["buttons"]):
            continue
        now = time.time()
        silence = now - _last_input_at
        held = now - _last_press_at
        fire = silence > SILENCE \
            or (held > HOLD_MAX and silence > 2.0) \
            or (_pressed["keys"] and held > KEY_HOLD_MAX) \
            or (_pressed["buttons"] and held > MOUSE_HOLD_MAX)
        if fire:
            n = len(_pressed["keys"]) + len(_pressed["buttons"])
            release_all()
            print(f"[watchdog] 已自动松开 {n} 个卡住的键/钮"
                  f"（失声 {silence:.1f}s / 按住 {held:.1f}s）", flush=True)


def handle_input(op: dict, peer: str = "", name: str = "") -> None:
    """网络入口：口令校验 + 时间戳 + 可选录制，然后交给 _apply 执行。

    peer/name：发起这条指令的主控端（IP + 自报名），用于「谁在控制我」。
    ⛔ 两者都是**展示信息**，绝不能拿来做任何权限判断（和 X-Client-Name 同口径）。
    """
    global _last_input_at, _last_press_at
    # 可选口令：启动时带 --token 则每条指令都必须携带，防止局域网内第三方劫持
    # ⚠️ ARGS 在模块级是 None（GUI 可直接 import 而不跑 parse_args），
    #    这里必须判空，否则 GUI/测试路径一收到指令就 AttributeError。
    if ARGS is not None and ARGS.token:
        # 口令之外再认一次性授权码（用完即废，不把长期口令透漏给别人）
        if str(op.get("token", "")) != ARGS.token and \
                not _otp_accept(op.get("token", "")):
            raise PermissionError("bad token")
    _last_input_at = time.time()
    # 「谁在控制我」：真实指令才算（ping/pad_ping 也算续命，但仍是这条链路活着）
    note_controller(peer, name)
    kind = op.get("op", "")
    if kind in ("down", "key") and op.get("down", True) is not False:
        _last_press_at = _last_input_at
    if kind == "macro":
        _macro_cmd(op)          # 主控只发一条触发指令，之后全在本地跑
        return
    # ⛔ 2026-10-08 全面审核发现的同类 BUG #2（与「画面太不稳定」同构）：
    #    主控端**按住键/钮不动就不发任何指令**（鼠标没有自动重复），而本端
    #    看门狗 SILENCE=6s「完全失声 → 松开一切」（防卡键，也是正确的）。
    #    两个正确设计打架 → 用户按住鼠标拖东西中途停 6 秒、或按住 W 走 6 秒
    #    （鼠标不动）就被自动松开（实测：注入 Ctrl 后沉默 8.5s 键被松开）。
    #    修法同视频心跳：**沉默侧必须主动证明自己活着** —— 主控端按住期间
    #    每 2s 发一条 ping，这里收到即续命（_last_input_at 已在上面更新）。
    #    ping 必须**零副作用**：不执行任何输入动作，也不进宏录制。
    if kind == "ping":
        return
    if kind == "pad_ping":
        _apply(op)              # 手柄保活要真的执行，但同样不该进宏录制
        return
    try:
        MACRO.push_remote(op)            # 录制源=remote 时把指令流记下来
    except Exception:
        pass
    _apply(op)


def _apply(op: dict) -> None:
    """执行一条指令 —— 本地宏回放也走这里，所以**不做** token 校验。

    `backend` 只影响**键鼠**通道：宏回放传 Interception（内核级、无注入标记），
    网络指令走默认的 IN（SendInput，实时性更好）。手柄永远走 ViGEmBus，不受影响。
    """
    _apply_with(op, IN)


def _apply_with(op: dict, backend) -> None:
    """_apply 的可指定注入后端版本（键鼠走 backend，手柄恒走 ViGEmBus）。"""
    kind = op.get("op", "")
    x, y = op.get("x"), op.get("y")
    if x is not None and y is not None:
        backend.move_abs(max(0.0, min(1.0, float(x))), max(0.0, min(1.0, float(y))))

    if kind == "move":
        pass
    elif kind in ("down", "up", "click", "rclick", "dblclick"):
        btn = str(op.get("button", "left") or "left").lower()
        if kind == "down":
            backend.mouse_down(btn); _pressed["buttons"].add(btn)
        elif kind == "up":
            backend.mouse_up(btn); _pressed["buttons"].discard(btn)
        elif kind == "click":
            backend.mouse_down(btn); backend.mouse_up(btn)
        elif kind == "dblclick":
            for _ in range(2):
                backend.mouse_down(btn); backend.mouse_up(btn)
        else:  # rclick
            backend.mouse_down("right"); backend.mouse_up("right")
    elif kind == "scroll":
        backend.wheel(int(float(op.get("dy", 0))), int(float(op.get("dx", 0))))
    elif kind == "key":
        name = str(op.get("key", ""))
        down = bool(op.get("down", True))
        if down:
            backend.key_down(name); _pressed["keys"].add(name)
        else:
            backend.key_up(name); _pressed["keys"].discard(name)
    elif kind == "text":
        backend.type_text(str(op.get("text", "")))
    elif kind == "hotkey":
        keys = [str(k) for k in op.get("keys", [])][:6]
        for k in keys:
            backend.key_down(k)
        for k in reversed(keys):
            backend.key_up(k)
    elif kind == "pad":
        # 整包状态：{buttons:["a","lb"], lt:0..1, rt, lx,ly,rx,ry:-1..1}
        _pad_apply(op)
    elif kind == "pad_btn":
        p = _pad()
        if p is None: return
        if not p.set_button(str(op.get("btn") or op.get("name") or ""),
                            bool(op.get("down", True))):
            raise ValueError(f"unknown pad button: {op.get('btn')}")
    elif kind == "pad_trigger":
        p = _pad()
        if p is None: return
        v = op.get("value")
        if v is None:
            v = 1.0 if op.get("down", True) else 0.0
        p.set_trigger(str(op.get("side", "lt")), float(v))
    elif kind == "pad_stick":
        p = _pad()
        if p is None: return
        p.set_stick(str(op.get("side", "left")),
                    float(op.get("x", 0.0)), float(op.get("y", 0.0)))
    elif kind == "pad_reset":
        p = _pad()
        if p is not None: p.neutral()
    elif kind == "pad_ping":
        p = _pad()
        if p is not None: p.keepalive()
    elif kind == "release_all":
        # 控制端失焦/退出时必须调用：松掉一切按住的键钮 + 手柄回中
        release_all()
    else:
        raise ValueError(f"unknown op: {kind}")


# ---------------------------------------------------------------- 本机宏
# 录制/回放全在被控端本地完成：主控最多发一条 "play" 触发（一次往返 ~1.5ms），
# 之后连招由本机 perf_counter 调度 —— 网络抖动/掉帧/断网都影响不到时序。


def macro_play_gate() -> str:
    """播放前的通道自检。返回空串=可以播；否则是拒绝理由。

    ⛔ 为什么必须有这道闸：选了「仅内核驱动」而驱动没生效时，如果照旧
    播完，用户会以为宏有内核级效果，实际每个事件都带注入标记 ——
    这个错误要等到被反 cheat 拦下才会暴露。所以**明确拒绝播放**。
    auto 模式不受影响（它的语义本来就包含降级）。
    """
    if MACRO_MODE == "interception" and MACRO_IN is None:
        return ("已选「仅内核驱动」，但驱动当前不可用"
                f"（{_macro_in_note}）—— 为避免宏悄悄退化成带注入标记的事件，"
                "已拒绝播放。请装好驱动并重启，或把通道改回「自动」。")
    return ""


def _macro_inject(op: dict) -> None:
    """宏回放的单步执行 —— **宏专用注入通道**。

    ⛔ 与网络指令的区别是刻意的：
      * 有 MACRO_IN（Interception 内核驱动）时，键鼠全走它 —— 事件在驱动层
        产生，应用侧读 Raw Input 看到的是普通硬件输入，没有 LLMHF_INJECTED
        标记。这是"宏要躲游戏检测"这个诉求真正需要的东西。
      * auto 模式下没有就回落 IN（SendInput），**绝不抛异常**。驱动缺失只该
        降级，不该让整个宏/主机失灵。
      * 「仅内核驱动」模式下没有则**不放行**（见 macro_play_gate）。
    手柄事件仍走 ViGEmBus（_apply_with 里 pad 分支与 backend 无关）。
    """
    be = MACRO_IN if MACRO_IN is not None else IN
    if kind_is_pad(op):
        _apply_with(op, IN)          # 手柄：跟后端无关，统一路径
        return
    if MACRO_MODE == "interception" and MACRO_IN is None:
        return                        # 已被 gate 拦下，这里只是兜底不误注入
    try:
        _apply_with(op, be)
    except Exception as e:
        # 单步失败只记一次，不中断整个连招（macro.play 的 finally 会兜底松键）
        print(f"[macro] 注入失败 {op.get('op')}：{e}", flush=True)


def macro_play(name: str, **kw) -> str:
    """宏播放的**唯一入口**（GUI 与主控端都走它），保证先过通道自检。

    ⚠️ 不要绕过它直接调 MACRO.play —— 那就绕掉了「仅内核驱动」的拒绝逻辑，
    用户会拿到一个"看起来播了、其实全走了 SendInput"的宏。
    """
    if MACRO is None:
        return "宏模块不可用"
    reason = macro_play_gate()
    if reason:
        return reason
    return MACRO.play(name, **kw)


def set_macro_hotkeys(combo_record: str = "", combo_play: str = "") -> str:
    """面板改热键后**即时重绑**（MacroEngine.bind_hotkeys 可重入：先解绑旧的）。

    ⛔ 别在面板里直接调 MACRO.bind_hotkeys 绕过这里 —— 万一日后这里加了
       「播放中禁止改热键」之类的守卫，绕过的人就静默失效了。
    """
    if MACRO is None:
        return "宏模块不可用"
    return MACRO.bind_hotkeys((combo_record or "").strip(),
                              (combo_play or "").strip())


def kind_is_pad(op: dict) -> bool:
    return str(op.get("op", "")).startswith("pad")


try:
    import macro as _macro_mod
    # inject 只给一个签名，回放线程按当时的 MACRO_IN 决定走哪条通道 ——
    # 这样"驱动在宏开始播放前才生效/失效"也能正确落位，不需要重启宏引擎。
    MACRO = _macro_mod.MacroEngine(inject=_macro_inject, screen_size_fn=lambda: _screen)
except Exception as e:                  # pragma: no cover
    print(f"[macro] 本机宏不可用：{e}", flush=True)
    _macro_mod = None
    MACRO = None


# ---------------------------------------------------------------- 局域网发现
# 应答主控端的 UDP 广播，主控端就不用手填 IP 了（详见 agent/discovery.py）。
try:
    import discovery as _discovery_mod
except Exception as e:                  # pragma: no cover
    _discovery_mod = None
    print(f"[discovery] 局域网发现不可用：{e}", flush=True)

_BEACON = None       # discovery.Beacon 实例（start_agent 建、stop_agent 收）
_LAN_IP_CACHE = ""
# 本进程唯一 ID：每次启动都不同。用来回答"这个端口后面是不是我"
# —— 见 _probe_self_instance（同机双开时Windows 允许同端口重复绑定，
#bind 不报错但请求会被先起的那个抢走，只能靠这个ID 认出来）。
_SELF_ID = ""


def _lan_ip(peer: str = "") -> str:
    """本机在局域网里的 IPv4（peer 给出时优先挑与它同网段的网卡）。

    ⛔ 踩过的坑：直接取「默认路由那张网卡」会拿到 WSL/Hyper-V/Docker 的
    虚拟网卡地址（如 172.18.0.1）。主控端拿到它去连，永远连不上 ——
    所以一律走 discovery.pick_ip()，它会排除虚拟网卡并按网段匹配。
    """
    if _discovery_mod is not None and not peer:
        return _discovery_mod.pick_ip("")
    if _discovery_mod is not None:
        return _discovery_mod.pick_ip(peer)
    global _LAN_IP_CACHE
    if _LAN_IP_CACHE:
        return _LAN_IP_CACHE
    ip = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))      # 不真发包，只为让内核挑一张出网网卡
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    if not ip or ip.startswith("127."):
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
    _LAN_IP_CACHE = ip
    return ip


# ------------------------------------------------------------ 本机 MAC（WOL）
# 远程唤醒要靠 MAC：主控端只能拿广播魔术包叫醒关机/睡眠的机器。
# ⛔ 缓存 10 分钟：ipconfig /all 一次约 200ms，而 beacon 可能每秒被问好几次，
#    每次现解析等于给机器加一个常驻负担（这是自己造的性能问题）。
_MAC_CACHE = {"mac": "", "at": 0.0}
_MAC_TTL = 600.0


def _local_mac(force: bool = False) -> str:
    """本机主网卡 MAC（带缓存）。拿不到返回空串（主控端据此提示"无法唤醒"）。"""
    now = time.time()
    if not force and _MAC_CACHE["mac"] and (now - _MAC_CACHE["at"]) < _MAC_TTL:
        return _MAC_CACHE["mac"]
    m = ""
    try:
        from . import wol as _WOL
        m = _WOL.primary_mac() or ""
    except Exception:
        m = ""
    _MAC_CACHE["mac"] = m
    _MAC_CACHE["at"] = now
    return m


def _discovery_info(peer: str = "") -> dict:
    """给 Beacon 的实时信息（主控扫描时看到的名称/分辨率/该连哪个 IP）。"""
    with _lock:
        sw, sh = _screen
    return {
        "name": device_name(),
        "host": socket.gethostname(),
        "ip": _lan_ip(peer),
        "port": ARGS.port if ARGS is not None else 27610,
        "screen": [sw, sh],
        "backend": _backend,
        "version": VERSION,
        # 远程唤醒用的 MAC（关机前最后一次应答会留在 hosts.json 里）
        "mac": _local_mac(),
    }


def _start_discovery() -> bool:
    """启动发现应答；失败只打印，绝不影响主服务。"""
    global _BEACON
    if _discovery_mod is None or ARGS is None or ARGS.no_discovery:
        return False
    try:
        _BEACON = _discovery_mod.Beacon(
            udp_port=ARGS.discovery_port,
            info_fn=_discovery_info,
            token=getattr(ARGS, "token", "") or "",
        )
        ok = _BEACON.start()
        if ok:
            print(f"  局域网发现: 已开启（UDP {ARGS.discovery_port}）—— "
                  f"主控端「被控机 → 扫描局域网」可自动找到本机", flush=True)
        else:
            print(f"  局域网发现: 未开启（{_BEACON.error}）—— 主控端需手填 IP", flush=True)
        return ok
    except Exception as e:
        print(f"  局域网发现: 启动失败（{e}）", flush=True)
        return False


def _stop_discovery() -> None:
    global _BEACON
    if _BEACON is not None:
        try:
            _BEACON.stop()
        except Exception:
            pass
        _BEACON = None


def _macro_cmd(op: dict) -> str:
    """宏控制指令（本地执行）。主控只负责"按一下开始"。"""
    if MACRO is None:
        return "宏模块不可用"
    act = str(op.get("action") or op.get("cmd") or "").lower()
    name = str(op.get("name") or "").strip()
    try:
        if act in ("record_start", "record", "rec"):
            return MACRO.record_start(str(op.get("source", "local")))
        if act in ("record_stop", "stop_record", "save"):
            return MACRO.record_stop(name)
        if act in ("play", "start", "run"):
            return macro_play(name or (MACRO._last or ""),
                              loop=int(op.get("loop", 1)),
                              speed=float(op.get("speed", 1.0)),
                              jitter=float(op.get("jitter", 0.2)),
                              humanize=bool(op.get("humanize", True)))
        if act in ("stop", "stop_play", "cancel"):
            return MACRO.stop()
        if act in ("delete", "del", "remove"):
            return MACRO.delete(name)
        if act in ("list", ""):
            return "宏：%s" % (", ".join(m["name"] for m in MACRO.list()) or "（空）")
        return f"未知宏动作：{act}"
    except Exception as e:
        return f"宏操作失败：{e}"


def _pad():
    """取虚拟手柄（未启用/驱动缺失时返回 None，绝不影响键鼠通道）。

    ⚠️⛔ `ARGS` 在模块级是None（为了让 GUI 能安全 import 而不跑 parse_args），
    只有 main()/parse_args() 之后才有值。这里**必须**判空：任何在
    parse_args 之前走到这里的路径（GUI 导入后直接用宏、单元测试、
    被控端被脚本调用）都会抛 AttributeError: 'NoneType' has no
    attribute 'no_pad' ——实测这条错误正是从宏回放收尾的 release_all
    里冒出来的，症状离病因很远，很容易误判成"手柄模块坏了"。
    """
    if _padmod is None:
        return None
    if ARGS is not None and ARGS.no_pad:
        return None
    return _padmod.get()


def _pad_apply(op: dict) -> None:
    """整包手柄状态（摇杆/扳机/按键一次到位）。"""
    p = _pad()
    if p is None:
        return
    p.neutral()
    for name in op.get("buttons", []) or []:
        p.set_button(name, True)
    if "lt" in op: p.set_trigger("lt", float(op["lt"]))
    if "rt" in op: p.set_trigger("rt", float(op["rt"]))
    if "lx" in op or "ly" in op:
        p.set_stick("left", float(op.get("lx", 0.0)), float(op.get("ly", 0.0)))
    if "rx" in op or "ry" in op:
        p.set_stick("right", float(op.get("rx", 0.0)), float(op.get("ry", 0.0)))
    p.keepalive()


def desktop_probe() -> dict:
    """读本机真实桌面状态：光标位置（含归一化）+ 前台窗口标题。

    为什么要有它：排障时最常见的争议是"指令到底生效了没有" —— 主控端说发了，
    被控端说没反应，两边都拿不出证据。这里让**被控端自证**：

        curl http://IP:27610/status     →  cursor / cursorN / foreground

    主控端发一个 move 到 (0.9, 0.9)，再查 /status，cursorN 就该接近 0.9。
    不动 = 指令没到或被拒；动了但主控端看不到 = 采集/画面那一侧的问题。
    一条命令就能把"没发到 / 发了没生效 / 生效了看不见"三种情况分开。
    """
    out = {"cursor": None, "cursorN": None, "foreground": ""}
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.WinDLL("user32", use_last_error=True)

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        p = POINT()
        if u.GetCursorPos(ctypes.byref(p)):
            out["cursor"] = [p.x, p.y]
            with _lock:
                sw, sh = _screen
            if sw > 0 and sh > 0:
                out["cursorN"] = [round(min(1.0, max(0.0, p.x / sw)), 4),
                                  round(min(1.0, max(0.0, p.y / sh)), 4)]
        h = u.GetForegroundWindow()
        if h:
            n = u.GetWindowTextLengthW(h)
            if n:
                b = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, b, n + 1)
                out["foreground"] = b.value
    except Exception:
        pass
    return out


def _commit_mb() -> float:
    """本进程提交内存（Commit Charge），MB；取不到返回 -1。

    ⛔ 2026-11-12 教训：COM 引用泄漏**不长在 Python 堆上**，长度、
       tracemalloc、/perf 的耗时字段全绿，只有提交内存一路涨到撑爆
       RAM+pagefile。/status 暴露它，主控端/排障脚本才能远程发现复发。
    ⛔⛔ 用 Windows API 直读，不 import psutil：第一版用 psutil 函数内
       延迟导入，打了 hiddenimports 真 exe 里依然回 -1.0（假开关，被
       tools/_t_exe_coldstart.py 抓到）。ctypes + psapi 是系统 DLL，
       frozen 下零依赖必然可用。两个导出名都试，跨 Windows 版本兜底。
    """
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD),
                        ("PageFaultCount", wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in (
                    "PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]

        p = _PMC()
        p.cb = ctypes.sizeof(p)
        k32 = ctypes.windll.kernel32.GetCurrentProcess
        k32.restype = wintypes.HANDLE
        for dll, fn in (("psapi", "GetProcessMemoryInfo"),
                        ("kernel32", "K32GetProcessMemoryInfo")):
            try:
                api = getattr(ctypes.windll[dll], fn)
                api.argtypes = [wintypes.HANDLE,
                                ctypes.POINTER(_PMC), wintypes.DWORD]
                api.restype = wintypes.BOOL
                if api(k32(), ctypes.byref(p), p.cb):
                    return round(p.PrivateUsage / 1048576.0, 1)
            except Exception:
                continue
    except Exception:
        pass
    return -1.0


def _threads() -> int:
    """本进程 Python 线程数；取不到返回 -1。

    ⛔ 2026-12-04 教训：keep-alive 空闲连接没有超时 → 对端静默消失时
       Handler 线程永久卡在 readline()，每个漏掉的连接漏一个线程。
       线程数一路涨到 listen backlog 占满 → 主控端彻底连不上，只能重启。
       /status 暴露它，巡检脚本能**提前**发现泄漏，不用等用户报「又断了」。
    ⛔⛔ 别用 Toolhelp 快照！第一版 `CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)`
       会遍历**全系统**所有线程（本机实测 3729 个）—— /status 是主控端
       每 2s 轮询的高频端点，被这一下从 10ms 拖到 **300~680ms**（实测）。
       TH32CS_SNAPTHREAD 的 pid 参数按 MSDN 必须为 0、不能按进程过滤。
       ✅ 改用 `threading.active_count()`：零开销、纯 Python、frozen 安全，
       而且泄漏的正是 socketserver 的 Python 线程，统计口径完全对得上。
    """
    try:
        import threading
        return threading.active_count()
    except Exception:
        return -1


def status_dict() -> dict:
    """进程内状态快照（被控端 GUI 直接调用，等价于 GET /status）。"""
    now = time.time()
    _cmb = _commit_mb()
    _th = _threads()
    p = _pad()
    if p is None:
        pad = {"available": False, "reason": (
            "已禁用" if (ARGS is not None and ARGS.no_pad) else
            (_padmod.error() if _padmod else "模块缺失"))}
    else:
        pad = {"available": True, "hz": getattr(_padmod, "DEFAULT_HZ", None)}
        pad.update(p.snapshot())
    with _lock:
        sw, sh = _screen
    # ⚠️ 同上：ARGS 可能还是 None（GUI 直接 import 的场景）。
    #status_dict 会被 GUI 定时调用，一次 AttributeError 就能让整个状态面板
    # 停止刷新，用户看到的是"面板不更新"而不是"配置没解析"。
    _fps = getattr(ARGS, "fps", 30) if ARGS is not None else 30
    _afps = getattr(ARGS, "active_fps", 60) if ARGS is not None else 60
    # ⛔ stream_clients 必须暴露：主控端休眠/断网却没发 FIN 时，推流线程会
    #    卡在 write() 上不注销 —— 采集循环就一直按它要的 60fps 白烧 CPU，
    #    /perf 其它字段全绿，只有这个数是 1。排障时第一件事就该看它。
    with _stream_lock:
        _n_cli = len(_stream_clients)
        _cli_fps = max([(v.get("fps", 0) if isinstance(v, dict) else 0)
                        for v in _stream_clients.values()] or [0])
        # 每客户端档位：用户报"卡"时看这里 —— 档位被压低 = 链路带宽不够
        # （拥塞降档生效中）；一直 1.0 却 fps 低 = 对端收不动或屏幕没变化。
        _cli_scales = sorted({round(float(v.get("scale", 0) or 0), 3)
                              for v in _stream_clients.values()
                              if isinstance(v, dict)})
    return {
        # 提交内存：>2048MB 视为异常（正常 Host 含 numpy/cv2/dxcam 约
        # 100~400MB，原画 60fps 也不该过 1GB）。泄漏时这个数单调上涨。
        "commit_mb": _cmb, "commit_warn": bool(_cmb > 2048.0),
        # 线程数（**Python 线程口径**，见 _threads 文档）：正常 Host 约
        # 15~30；keep-alive 连接泄漏时单调上涨。>200 = 明显异常，是
        # 「长时间断连」的先行指标。
        "threads": _th, "thread_warn": bool(_th > 200),
        "stream_clients": _n_cli, "stream_client_fps": _cli_fps,
        "stream_client_scales": _cli_scales,
        "name": device_name(), "host": socket.gethostname(),
        # 远程唤醒用：主控端连上后也可回读补齐 hosts.json 里缺的 MAC
        "mac": _local_mac(),
        "keys": len(_pressed["keys"]), "buttons": len(_pressed["buttons"]),
        "held": round(now - _last_press_at, 1),
        "silence": round(now - _last_input_at, 1),
        "token": bool(getattr(ARGS, "token", None)),
        "backend": _backend, "screen": [sw, sh],
        "fps": _afps if (now - _last_input_at) < 3.0 else _fps,
        "input_backend": getattr(IN, "name", "sendinput"),
        "macro_backend": macro_backend_name(),
        "macro_backend_note": macro_backend_note(),
        # 选择的通道 + 可选通道清单（GUI 下拉框与诊断都用它）。
        # ⛔ 字段与 /backend 端点**必须同源**：两处各拼一份时，加字段只改了
        #    一处，排障时就被另一份的旧值带偏（这个坑 /status 已经踩过一次）。
        "macro_backend_mode": macro_mode(),
        "inject_backend_mode": inject_mode(),
        "backend_choices": [{"value": v, "label": n, "needs_driver": d,
                             "detail": t, "available": macro_backend_available(v)}
                            for v, n, d, t in BACKEND_CHOICES],
        "macro_gate": macro_play_gate(),
        "pad": pad,
        # 多显示器 / 隐私模式 / 一次性码（2026-10-11 补）
        "monitors": _MON.list_monitors(),
        "monitor": _mon_idx, "privacy": _privacy, "monitor_note": _mon_note,
        "otp": (_otp_state() if getattr(ARGS, "token", None) else
                {"otp": "", "used": False, "left": 0}),
        # 安全与审计三件套（2026-10-12）：面板要显示"当前允许不允许 / 有没有在记"
        "exec_allowed": bool(getattr(ARGS, "allow_exec", False)),
        "ip_whitelist": bool(_ALLOWED_NETS),
        "audit": bool(ARGS is None or not getattr(ARGS, "no_audit", False)),
        "audit_path": audit_path(),
        # 连接可见性：面板直接拿，不用再绕一圈 HTTP
        "peers": peers_snapshot(),
        # 谁真的在控制本机（2026-12-04）：按「发过输入指令」判，
        # 不是 peers.kind 那个猜出来的标签。墙用它显示「谁在控制」，
        # 控制窗用它提示「还有别人在动这台机器」。
        "controls": controllers_snapshot(),
        # 版本与程序名（2026-10-22 墙「更新被控端」用：按 exe 名匹配要推的
        # 新包、按 build 识别新旧。加字段只改 status_dict 一处 —— 同源铁律）
        "build": _build_id(), "exe": _exe_name(),
        # 手机网页控制端的入口（2026-12-07）。放在 /status 里是为了
        # 「可发现」：被控端面板和墙都能直接把它显示成可点的地址，
        # 而不是让用户猜「手机上该输什么」。
        "mobile": "/m",
    } | desktop_probe()



def release_all() -> None:
    """松开所有按住的鼠标键与按键，并让虚拟手柄回中（防卡键/卡摇杆）。"""
    for b in list(_pressed["buttons"]):
        for be in _inject_backends():
            try: be.mouse_up(b)
            except Exception: pass
    _pressed["buttons"].clear()
    for kk in list(_pressed["keys"]):
        for be in _inject_backends():
            try: be.key_up(kk)
            except Exception: pass
    _pressed["keys"].clear()
    # ⛔ 宏走 Interception 时，宏按住的键记在**它自己**的 _kb_down 里，
    #    不在 _pressed 里。只清 _pressed 会留下真正的卡键（Shift/Ctrl 尤其明显）。
    #    release_all 自身必须整体兜底，不依赖调用方记得清哪一个后端。
    for be in _inject_backends():
        try: be.release_all()
        except Exception: pass
    p = _pad()
    if p is not None:
        p.neutral()


def _inject_backends() -> list:
    """当前所有键鼠注入后端（去重）。release_all 必须遍历全部，只松 IN 会漏宏的键。"""
    out = []
    for be in (IN, MACRO_IN):
        if be is not None and not any(be is x for x in out):
            out.append(be)
    return out


# ---------------------------------------------------------------- HTTP
# ------------------------------------------------------------- 剪贴板 / 文件 / 声音
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# ⛔ 64 位坑：GlobalAlloc/GlobalLock/GetClipboardData 返回的是 64 位句柄，
#    ctypes 默认 restype=c_int（32 位）会把它截断成非法指针 —— GlobalLock
#    必然失败。必须显式声明 restype/argtypes。
_k32 = ctypes.windll.kernel32
_k32.GlobalAlloc.restype = ctypes.c_void_p
_k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
_k32.GlobalLock.restype = ctypes.c_void_p
_k32.GlobalLock.argtypes = [ctypes.c_void_p]
_k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
_k32.GlobalSize.restype = ctypes.c_size_t
_k32.GlobalSize.argtypes = [ctypes.c_void_p]
_k32.GlobalFree.restype = ctypes.c_void_p
_k32.GlobalFree.argtypes = [ctypes.c_void_p]
_u32 = ctypes.windll.user32
_u32.GetClipboardData.restype = ctypes.c_void_p
_u32.GetClipboardData.argtypes = [ctypes.c_uint]
_u32.SetClipboardData.restype = ctypes.c_void_p
_u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]


def _open_clipboard(retries: int = 10) -> bool:
    """剪贴板是全局资源，被别的程序拿着时要重试（标准做法）。"""
    for i in range(retries):
        if _u32.OpenClipboard(0):
            return True
        time.sleep(0.03)
    try:
        last = ctypes.windll.kernel32.GetLastError()
    except Exception:
        last = -1
    print(f"[clipboard] OpenClipboard 失败 x{retries}，GetLastError={last}",
          flush=True)
    return False


def _clip_debug() -> dict:
    """分步自检：GUI 进程里剪贴板到底死在哪一步。"""
    d = {}
    d["open"] = bool(_u32.OpenClipboard(0))
    if not d["open"]:
        d["open_err"] = ctypes.windll.kernel32.GetLastError()
        return d
    try:
        d["empty"] = bool(_u32.EmptyClipboard())
        h = _k32.GlobalAlloc(GMEM_MOVEABLE, 64)
        d["alloc"] = bool(h)
        if h:
            p = _k32.GlobalLock(h)
            d["lock"] = bool(p)
            if p:
                ctypes.memmove(p, "诊断测试".encode("utf-16-le") + b"\x00\x00", 12)
                _k32.GlobalUnlock(h)
            if p:
                r = _u32.SetClipboardData(CF_UNICODETEXT, h)
                d["set"] = bool(r)
                d["set_err"] = 0 if r else ctypes.windll.kernel32.GetLastError()
            else:
                d["lock_err"] = ctypes.windll.kernel32.GetLastError()
        else:
            d["alloc_err"] = ctypes.windll.kernel32.GetLastError()
        return d
    finally:
        _u32.CloseClipboard()


def _clip_get() -> str:
    """读本机剪贴板文本（无文本/被占用返回空串，不抛异常）。"""
    if not _open_clipboard():
        return ""
    try:
        h = _u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        p = _k32.GlobalLock(h)
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p)
        finally:
            _k32.GlobalUnlock(h)
    finally:
        _u32.CloseClipboard()


def _clip_set(text: str) -> bool:
    """写本机剪贴板文本。"""
    if not _open_clipboard():
        return False
    try:
        _u32.EmptyClipboard()
        buf = text.encode("utf-16-le") + b"\x00\x00"
        h = _k32.GlobalAlloc(GMEM_MOVEABLE, len(buf))
        if not h:
            return False
        p = _k32.GlobalLock(h)
        if not p:
            return False
        try:
            ctypes.memmove(p, buf, len(buf))
        finally:
            _k32.GlobalUnlock(h)
        _u32.SetClipboardData(CF_UNICODETEXT, h)
        return True
    finally:
        _u32.CloseClipboard()


# ------------------------------------------------------- 剪贴板「图片」
#⛔ 为什么必须单独做：CF_UNICODETEXT 是**文本**格式。复制一张图片时
#   剪贴板里根本没有文本（GetClipboardData(CF_UNICODETEXT) 返回 NULL），
#   旧实现 `_clip_get()` 于是返回空串 —— 表现就是"图片永远复制不过来"，
#   而且不报任何错。图片走的是另外几种格式，必须单独读、单独写。
CF_DIB = 8
_u32.RegisterClipboardFormatW.restype = ctypes.c_uint
_u32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]


def _handle_bytes(h: int) -> bytes:
    """把剪贴板/内存句柄的**全部**内容读成 bytes。

    ⛔⛔ 铁律：这里绝不能写 `ctypes.string_at(p)`（不带 size）。
    `string_at` 默认按 **NUL 终止**读 —— PNG 签名后面紧跟的第一个字节
    就是 0x00，于是只读回 8 字节。后果极其阴险：写入返回 True、
    HTTP 200、`hasImage` 为真、图像尺寸全对，只有**像素内容是截断的**，
    而且不抛任何异常。裁剪/灰度/色彩类问题会一直查不到根因。
    统一用 GlobalSize 拿真实长度。
    """
    if not h:
        return b""
    p = _k32.GlobalLock(h)
    if not p:
        return b""
    try:
        n = _k32.GlobalSize(h)
        return ctypes.string_at(p, n) if n else b""
    finally:
        _k32.GlobalUnlock(h)


def _clip_png_fmt() -> int:
    """注册格式 "PNG"（Win10 1803+ 原生支持，浏览器/Office 都认它）。"""
    try:
        return int(_u32.RegisterClipboardFormatW("PNG"))
    except Exception:
        return 0


def _dib_to_png(dib: bytes) -> bytes:
    """CF_DIB 裸数据 -> PNG 字节。

    ⛔ 剪贴板给的 DIB **没有 14 字节 BMP 文件头**（只有 BITMAPINFOHEADER
    + 调色板 + 像素）。直接把这段丢给 PIL 必然报"not a BMP file"，
    所以要自己把文件头补回去，偏移量按 BITMAPINFOHEADER 的真实尺寸算
    （biSize 不总是 40，V4/V5 头更长，用 40 算会偏）。
    """
    if not dib or len(dib) < 8:
        return b""
    try:
        bi_size = struct.unpack_from("<I", dib, 0)[0]
        if bi_size < 12 or bi_size > len(dib):
            bi_size = 40
        file_header = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0,
                                          14 + bi_size)
        img = Image.open(io.BytesIO(file_header + dib))
        img.load()
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()
    except Exception as e:
        print(f"[clipboard] DIB->PNG 失败：{e}", flush=True)
        return b""


def _clip_get_image() -> bytes:
    """读本机剪贴板里的图片，返回 PNG 字节（没有图片返回空 bytes）。

    读取顺序按"格式覆盖面"排：先注册格式 PNG（无损、体积小、现代程序
    都放这个），再退回 CF_DIB（老程序、截图工具、画图板的通用格式）。
    """
    if not _open_clipboard():
        return b""
    try:
        fmt = _clip_png_fmt()
        if fmt:
            data = _handle_bytes(_u32.GetClipboardData(fmt))
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                return data
        png = _dib_to_png(_handle_bytes(_u32.GetClipboardData(CF_DIB)))
        return png or b""
    finally:
        _u32.CloseClipboard()


def _clip_set_image(png: bytes) -> bool:
    """把 PNG 写进本机剪贴板（图片格式）。

    ⛔ 必须 EmptyClipboard 之后**连续写两种格式**：只写 CF_DIB 时部分
    程序（浏览器、Office 2016 以前）读不到；只写注册格式 PNG 时老程序
    读不到。两种都放，才是"被控端 Ctrl+V 到处都能粘"。
    """
    if not png or not _open_clipboard():
        return False
    try:
        img = Image.open(io.BytesIO(png))
        img.load()
        bmp = io.BytesIO()
        img.convert("RGB").save(bmp, format="BMP")
        raw = bmp.getvalue()
        dib = raw[14:]                       # 去掉 14 字节 BMP 文件头
        _u32.EmptyClipboard()

        def _put(fmt: int, data: bytes) -> bool:
            h = _k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not h:
                return False
            p = _k32.GlobalLock(h)
            if not p:
                _k32.GlobalFree(h)
                return False
            try:
                ctypes.memmove(p, data, len(data))
            finally:
                _k32.GlobalUnlock(h)
            if not _u32.SetClipboardData(fmt, h):
                # 交出所有权失败：句柄还归我们，必须自己放掉，否则每次
                # 失败都泄漏一块内核内存。
                _k32.GlobalFree(h)
                return False
            return True

        ok = _put(CF_DIB, dib)
        fmt = _clip_png_fmt()
        if fmt:
            ok = _put(fmt, png) or ok         # 注册格式与 DIB 二选一成功即可
        return bool(ok)
    except Exception as e:
        print(f"[clipboard] 写图片失败：{e}", flush=True)
        return False
    finally:
        _u32.CloseClipboard()


def _clip_digest(png: bytes) -> str:
    return hashlib.sha1(png).hexdigest()[:16]


def _clip_snapshot() -> dict:
    """一次读齐剪贴板全貌：文本 + 图片（含摘要，供主控端判断变化）。

    ⚠️ 顺序有讲究：先读图片再读文本。反过来会在两次 OpenClipboard 之间
    留下窗口，别的程序趁机改剪贴板，读出来的文本和图片就不是同一份内容
    （用户会看到"贴出来的图和文字对不上"）。
    """
    img = _clip_get_image()
    return {"text": _clip_get(), "image_png_b64":
            base64.b64encode(img).decode("ascii") if img else "",
            "image_sha": _clip_digest(img) if img else "",
            "files": _clip_files()}


# ------------------------------------------------------- 剪贴板「文件」
# ⛔ 为什么必须单独做：资源管理器里 Ctrl+C 复制的是**文件**，剪贴板里
#    既没有 CF_UNICODETEXT 也没有图片 —— 用户在主控端看到的症状就是
#    "被控端复制了文件，这边一点反应都没有"。文件内容大，不走剪贴板
#    搬运；这里只把**路径清单**报给主控端，下载走 /file/get 通道。
CF_HDROP = 15


def _parse_hdrop(raw: bytes) -> "list[str]":
    """解析 CF_HDROP 裸数据（DROPFILES 结构 + 双 NUL 结尾的文件名列表）。

    DROPFILES = { DWORD pFiles; POINT pt; BOOL fNC; BOOL fWide; }，
    固定头 20 字节：pFiles 在 0（文件名区起始偏移），fWide 在 16。
    ⛔ 文件名区**必须用双 NUL 结尾**判断：单按 \x00 split 的话，
       多个文件会被读全，但最后一个名字后面还跟着一段空串 —— 无害；
       真正要防的是 pFiles 越界和 fWide=0 时的编码（ANSI 用 ACP，按 gbk 兜）。
    """
    if len(raw) < 20:
        return []
    try:
        p_files = struct.unpack_from("<I", raw, 0)[0]
        f_wide = struct.unpack_from("<I", raw, 16)[0]
    except Exception:
        return []
    if p_files < 20 or p_files >= len(raw):
        return []
    blob = raw[p_files:]
    out = []
    if f_wide:
        for part in blob.decode("utf-16-le", "ignore").split("\x00"):
            if part:
                out.append(part)
    else:
        for part in blob.decode("gbk", "ignore").split("\x00"):
            if part:
                out.append(part)
    return out


def _clip_files() -> "list[str]":
    """读本机剪贴板里的文件路径清单（没有文件返回空列表，不抛异常）。"""
    if not _open_clipboard():
        return []
    try:
        h = _u32.GetClipboardData(CF_HDROP)
        if not h:
            return []
        return _parse_hdrop(_handle_bytes(h))
    finally:
        _u32.CloseClipboard()


def _desktop_dir() -> str:
    d = os.path.join(os.path.expanduser("~"), "Desktop")
    if not os.path.isdir(d):
        d = os.path.expanduser("~")     # OneDrive 重定向等场景兜底
    return d


# ---------------------------------------------------------------- 审计日志
# 2026-10-12 补（对照 RustDesk「连接日志」）：被控端到底被谁连过、连了多久、
# 有没有人跑过命令 —— 坐在被控机前的人以前一概不知（只能看 /perf 里一个计数）。
# 追加式 JSONL，每行一个事件，永不覆盖；--no-audit 可关。
AUDIT_NAME = "connections.log"
AUDIT_MAX_BYTES = 2 * 1024 * 1024     # 超过就改名 .1，只留一份旧的


def _app_dir() -> str:
    """配置/日志目录：exe（或源码）旁边优先，写不进去退 LOCALAPPDATA。

    ⛔ 便携版常被丢在 Program Files / 只读目录里，直接往 exe 旁边写会
       抛 PermissionError —— 那会让「记一行日志」把 HTTP 线程带走
       （见 log_message 那条铁律）。所以这里先探测可写性再决定落点。
    """
    try:
        import sys
        base = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
                # 源码模式退到**项目根**（与 ControlWall-agent.ini 同级）：
                # 放 agent/ 里会把源码目录弄脏，还容易被当成"生成物"误提交。
                else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    except Exception:
        base = os.path.expanduser("~")
    for cand in (base, os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
            "ControlWall")):
        try:
            os.makedirs(cand, exist_ok=True)
            p = os.path.join(cand, AUDIT_NAME)
            with open(p, "a", encoding="utf-8"):
                pass
            return cand
        except Exception:
            continue
    return ""


_APP_DIR: "str | None" = None


def audit_path() -> str:
    """审计日志的绝对路径（首次调用时决定落点并缓存）。"""
    global _APP_DIR
    if _APP_DIR is None:
        _APP_DIR = _app_dir()
    return os.path.join(_APP_DIR, AUDIT_NAME) if _APP_DIR else ""


def audit_log(event: str, **kv) -> None:
    """追加一行审计日志。

    ⛔ 静默失败铁律：写不出去**必须留痕**（traceback 打 stderr），绝不能裸
       except pass —— 否则「审计在跑」是假的，真出事时查不到任何东西。
    ⛔ 绝不能因为写日志失败影响调用方（HTTP 线程、采集线程都在调它），
       所以整段包在 try 里，且只吞「日志自己的」异常。
    """
    try:
        if ARGS is not None and getattr(ARGS, "no_audit", False):
            return
        p = audit_path()
        if not p:
            return
        # ⛔ 无上限地追加会把自己撑爆：被控端常年开机，墙一分钟一次重连
        #    就是一天几千行。超了就把老的改名 .1（只留一份，够回溯）。
        try:
            if os.path.exists(p) and os.path.getsize(p) > AUDIT_MAX_BYTES:
                os.replace(p, p + ".1")
        except Exception:
            pass
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "event": event, "pid": os.getpid()}
        rec.update(kv)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        try:
            traceback.print_exc()
        except Exception:
            pass


def audit_tail(n: int = 200) -> "list[str]":
    """审计日志最后 n 行（面板里给用户看「最近谁连过」）。"""
    p = audit_path()
    if not p:
        return []
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return f.readlines()[-max(1, n):]
    except FileNotFoundError:
        return []
    except Exception:
        traceback.print_exc()
        return []


# ---------------------------------------------------------------- 来源白名单
_ALLOWED_NETS: list = []


def _parse_allow_ips(s: str) -> list:
    """把 "192.168.1.0/24, 10.0.0.5" 解析成 ip_network 列表。

    ⛔ 非法项**跳过并留痕**：ini 是纯文本、可以被手改坏，静默忽略一条
       就等于白名单比看上去更松（"我明明限制了"其实没生效）。
    """
    import ipaddress
    out = []
    for part in str(s or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except Exception:
            print(f"[agent] 忽略非法白名单项：{part!r}", file=sys.stderr)
    return out


def _ip_allowed(peer: str) -> bool:
    """来源 IP 是否放行。没配白名单 = 不限制（保持既有行为，别一升级就连不上）。"""
    if not _ALLOWED_NETS:
        return True
    if peer in ("127.0.0.1", "::1", ""):
        return True                      # 同机探测/自连永远放行
    try:
        import ipaddress
        ip = ipaddress.ip_address(peer)
    except Exception:
        return False                     # 看不懂的地址：白名单开着时保守拒绝
    return any(ip in n for n in _ALLOWED_NETS)


def _open_loopback():
    """打开默认输出设备的 WASAPI loopback。返回 (pa, stream, rate, ch)。

    ⛔ 两个实测踩过的坑：
    1. 机器可能有多块“扬声器 (3-…/4-…)”，loopback 必须**名字精确对应默认输出**，
       拿错一个就是永远静默（0 回调）。
    2. info['hostApi'] 是 int 不是 'WASAPI' 字符串，别拿它过滤。
    """
    import pyaudiowpatch as pyaudio
    pa = pyaudio.PyAudio()
    try:
        out = pa.get_default_output_device_info()
        loop = None
        for i in range(pa.get_device_count()):
            d = pa.get_device_info_by_index(i)
            if d.get("isLoopbackDevice") and out["name"] in d["name"]:
                loop = d
                break
        if loop is None:
            raise RuntimeError("找不到默认输出设备的 loopback 形态")
        rate = int(loop.get("defaultSampleRate") or 48000)
        ch = min(2, int(loop["maxInputChannels"]) or 2)
        q: "queue.Queue" = queue.Queue(maxsize=64)

        def cb(data, fc, ti, st):          # 回调模式：无声时 WASAPI 不回调
            try:
                q.put_nowait(bytes(data))
            except Exception:
                pass
            return (None, pyaudio.paContinue)

        stream = pa.open(format=pyaudio.paInt16, channels=ch, rate=rate,
                         input=True, input_device_index=loop["index"],
                         frames_per_buffer=960, stream_callback=cb)
        stream.start_stream()
        return pa, stream, q, rate, ch
    except Exception:
        pa.terminate()
        raise


def _mobile_page() -> bytes:
    """手机控制页（内嵌单文件 HTML，见 agent/mobile_web.py）。

    ⛔ 双路导入：agent.py 既被 exe 当包内模块加载（from . import），
       也会被 GUI/判据直接 import（此时没有父包）。缺哪条路都会让
       `/m` 变成 500，而手机用户只会看到一片白。
    ⛔ 这一页**只发 /input 的 op**，注入实现一份都不复制 —— 网页里另写
       一套"怎么点鼠标"必然和主控端走偏（同源铁律）。
    """
    try:
        from . import mobile_web as _MW
    except Exception:
        import mobile_web as _MW
    return _MW.render_html()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ⛔⛔ keep-alive 空闲超时（2026-12-04 修「长时间断连必须重启被控端」）
    #   根因：HTTP/1.1 默认 keep-alive，BaseHTTPRequestHandler 的 timeout 默认
    #   是 **None**（socket 永久阻塞）。对端"静默消失"（笔记本睡眠 / WiFi 断 /
    #   路由 NAT 表过期）时不发 FIN/RST，Handler 线程就永久卡在 rfile.readline()
    #   上 —— 一次网络抖动漏一个线程 + 一个 socket + 读缓冲。
    #   长时间累积 → 线程数上百、GIL 争用、listen backlog(默认5)被占满 →
    #   新连接 SYN 被丢 → 主控端连不上，**只有重启被控端**才能清掉僵尸线程。
    #   加 30s 上限后，空闲连接最多 30s 就被回收（socket.timeout →
    #   close_connection=True → 线程退出）。主控端 input.py::_post 有
    #   「断了自动重连一次」，用户下次操作无感。
    #   ⚠️ /stream 与文件传输会自行 settimeout 覆盖，不受本值影响。
    #   ⚠️ CW_HTTP_IDLE_SEC 仅供判据把窗口调小（tools/_t_conn_leak.py），
    #      生产不设即用 30s 默认；解析失败静默回落默认值。
    try:
        timeout = max(1.0, min(600.0, float(
            __import__("os").environ.get("CW_HTTP_IDLE_SEC", "30") or 30)))
    except (TypeError, ValueError):
        timeout = 30

    # ⛔ Nagle 必须关：局域网实测输入 RTT 69.4ms（回环只有 4.6ms）——
    #    小 POST（/input）被 Nagle 扣住等 ACK，Windows 延迟 ACK 又要等
    #    40~70ms 才回，正好是这个数。RustDesk/mJPEG 服务全都关 Nagle。
    disable_nagle_algorithm = True

    def log_message(self, fmt, *a):   # 安静模式：只打印非流请求
        # ⛔ 日志写不出去（控制台被关、stdout 被截断成管道…）绝不能把
        #    HTTP 线程一起带走 —— 否则表现为"被控端突然无视所有指令"。
        try:
            if "/stream" not in (a[0] if a else ""):
                super().log_message(fmt, *a)
        except Exception:
            pass

    def _peer_name(self) -> str:
        """读主控端上报的标识名（X-Client-Name 头）。

        「谁在连我」的对方名字：主控端连过来时带上自己的本机名/自定义名，
        被控端据此在 peers 列表里显示「是谁在连」，而不是只有一个冷冰冰的 IP。
        没带（旧版主控端/浏览器直连）就返回空串，上层回落到 IP。
        ⛔ 头里塞的是纯展示文本，绝不能拿它做任何权限/鉴权判断。
        """
        try:
            v = str(self.headers.get("X-Client-Name", "") or "").strip()
            return v[:64] if v else ""
        except Exception:
            return ""

    def _cors(self, extra=None):
        h = dict(CORS)
        if extra:
            h.update(extra)
        return h

    def do_OPTIONS(self):
        self.send_response(204)
        for k, v in self._cors().items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _tok_ok(self, tok) -> bool:
        """控制口令校验（与 /input、/power 同口径：本体口令 或 一次性码）。"""
        if ARGS is None or not getattr(ARGS, "token", ""):
            return True
        return str(tok) == ARGS.token or _otp_accept(tok)

    def _query(self) -> dict:
        """当前 URL 的查询参数（解析失败给空字典，绝不让 HTTP 线程炸在这里）。"""
        try:
            from urllib.parse import parse_qs, urlparse
            return parse_qs(urlparse(self.path).query)
        except Exception:
            return {}

    def _peers_get(self):
        """GET /peers —— 谁在连这台机器。

        ⛔ 设了口令就必须带 token（走 query，和 /file/list 同款）：
           连接清单本身也是信息，不能让局域网里任何人枚举「谁在看这台机器」。
        """
        if ARGS is not None and getattr(ARGS, "token", ""):
            if not self._tok_ok((self._query().get("token", [""])[0] or "")):
                self._json({"error": "bad token"}, 403)
                return
        self._json(peers_snapshot())

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        for k, v in self._cors({"Content-Type": "application/json; charset=utf-8"}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, body: bytes, code: int = 200) -> None:
        """吐一整页 HTML（手机控制页）。

        ⛔ 必须 Cache-Control: no-store：手机浏览器（尤其微信/UC 内置内核）
           对同地址页面缓存极凶，改了页面却还是旧版 —— 现场表现为
           "更新了被控端，手机还是老界面"。
        """
        self.send_response(code)
        for k, v in self._cors({"Content-Type": "text/html; charset=utf-8"}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        # 手机网页控制端：`/m` 是正式地址，`/` 和 `/mobile` 也给同一页。
        # ⛔ 给 `/` 是为了"少打几个字"：用户在手机浏览器里通常只会输
        #    http://192.168.1.111:27610 —— 不给页面的话他看到的是一段 404
        #    JSON，然后就来问"网页打不开"。这一页本身不含任何权限判断，
        #    真正的门禁在 handle_input 的 --token。
        if path in ("/m", "/m/", "/mobile", "/"):
            self._html(_mobile_page())
            return
        if path == "/stream":
            self._stream()
        elif path == "/snapshot":
            self._snapshot()
        elif path == "/selfid":
            # 同机双开探测用：这个端口后面到底是不是「我」。
            #⛔ 必须免口令：它只回一个随机 ID（每次进程启动都变），
            #    不泄露任何能力；不给口令的话第二个实例会因401
            #    误判成「探测失败」，反而看不出真问题。
            self._json({"id": _SELF_ID,
                        "tag": f"pid {os.getpid()}"})
        elif path == "/peers":
            self._peers_get()
        elif path == "/file/list":
            self._file_list()
        elif path == "/file/get":
            self._file_send()
        elif path == "/info":
            with _lock:
                sw, sh = _screen
            host = socket.gethostname()
            self._json({"host": host, "name": device_name(),
                        "screen": [sw, sh], "version": VERSION,
                        # 远程唤醒用的 MAC：主控端 TCP 探测这条腿扫到本机时，
                        # 也要能拿到（否则只在 UDP 广播那条腿有 MAC，跨网段
                        # 扫到的机器就永远"无法唤醒"）。
                        "mac": _local_mac(),
                        "fps": ARGS.fps, "active_fps": ARGS.active_fps,
                        "quality": ARGS.quality, "backend": _backend,
                        "backend_note": _backend_note,
                        "input_backend": getattr(IN, "name", "sendinput"),
                        "input_note": _input_note,
                        "macro_backend": macro_backend_name(),
                        "macro_backend_note": macro_backend_note(),
                        "macro_backend_mode": macro_mode(),
                        "inject_backend_mode": inject_mode(),
                        # 主控端扫描到本机时，据此提示「要口令」而不是静默连不上
                        "token_required": bool(getattr(ARGS, "token", "")),
                        # 显示器清单 + 当前采集第几块屏 + 是否隐私模式
                        "monitors": _MON.list_monitors(), "monitor": _mon_idx,
                        "privacy": _privacy,
                        "discovery": bool(_BEACON is not None and _BEACON.running)})
        elif path == "/status":
            # 诊断用：当前是否仍有按住的键/钮（验证防卡键是否真的生效）。
            # ⛔ 这里以前是内联手拼一份字典，和 status_dict() 重复 —— 加字段时
            #    只改了一处，HTTP 侧永远是旧的（排障时被误导过一次）。
            #    统一走 status_dict()：加字段一处生效，两边不会再不一致。
            self._json(status_dict())
        elif path == "/perf":
            # 分段耗时诊断：grab=抓屏 / rest=缩放+JPEG编码
            # + 采集健康度：画面"卡住"时先看这里 ——
            #   frame_age_s 一直涨 = 采集侧停了（本文件会自动重建/降级 GDI）
            #   tick 不涨       = 采集线程卡死在 grab() 里
            #   grab_err 涨     = dxcam 在抛异常
            n = max(1, _perf["n"])
            with _stream_lock:
                _n_cli = len(_stream_clients)
                _cli_fps = max([(v.get("fps", 0) if isinstance(v, dict) else 0)
                                for v in _stream_clients.values()] or [0])
            self._json({"frames": _perf["n"], "backend": _backend,
                        # ⛔ 主控端休眠/断网却没发 FIN 时，推流线程卡在 write()
                        #    不注销 —— 采集一直按它的 60fps 白烧 CPU，而本端点
                        #    其它字段全绿。画面卡排障时先看一眼这个数。
                        "stream_clients": _n_cli,
                        "stream_client_fps": _cli_fps,
                        "grab_ms": round(_perf["grab"] / n, 2),
                        "encode_ms": round(_perf["rest"] / n, 2),
                        "frame_ms": round((_perf["grab"] + _perf["rest"]) / n, 2),
                        # 各档小图的编码耗时（预编码；不计入 frame_ms，单独看）
                        "small_ms": round(_perf["small"] / n, 2),
                        # 编码预算（2026-10-09）：credit 掉到 0 = 编码被限流，
                        #   看 ema_full/ema_small 就知道每类编码实际多贵
                        "enc_credit_ms": round(_enc_credit_ms, 1),
                        "enc_ema_full": round(_enc_ema_ms["full"], 2),
                        "enc_ema_small": round(_enc_ema_ms["small"], 2),
                        # 采集循环每圈的实际间隔（含 sleep）——它能到多少 fps 全看这个
                        "lap_ms": round(_perf["lap"] / max(1, _perf["lap_n"]), 2),
                        "tick": _cap_tick,
                        "loop_age_s": round(time.time() - _cap_at, 1),
                        "frame_age_s": round(time.time() - _last_frame_at, 1),
                        "grab_none": _grab_none, "grab_err": _grab_err,
                        "rebuild": _rebuild_n,
                        # DXGI 恢复刹车状态（RustDesk 同款三节）：
                        #   recov  窗口内已重建次数（>=3 说明 dxgi 真的废了）
                        #   ringbuf 1 = dxcam 被误切进 ring buffer 模式（绝不该为 1，
                        #           为 1 时 grab 只读旧帧、画面静默冻结、/perf 其余全绿）
                        "recov": _recov_attempts,
                        "fault": _fault_kind or "off",
                        # H.264 硬编直播（「原画 60fps」）：排障先看这里。
                        #   h264_clients 有几个 h264 观众；h264_enc_ms/conv_ms
                        #   是 NVENC 编码与 D3D11 转换的分段耗时；h264_err 非空
                        #   = 编码器挂了（客户端会收到错误帧回落 JPEG）。
                        "h264_ok": _H264_OK,
                        "h264_clients": len(_h264_clients),
                        "h264_frames": _h264_stats["n"],
                        "h264_kbps": round(_h264_stats["bytes"] * 8
                                           / max(1.0, _h264_stats["n"]
                                                 * (1.0 / 60)) / 1000, 0),
                        "h264_conv_ms": _h264_stats["conv_ms"],
                        "h264_enc_ms": _h264_stats["enc_ms"],
                        "h264_gpu": bool(_h264_enc is not None
                                         and _h264_enc.using_gpu),
                        "h264_err": _h264_err,
                        "ringbuf": 1 if (_cam is not None and
                                         getattr(_cam, "is_capturing", False))
                                  else 0,
                        "seq": _frame_seq})
        elif path == "/macro":
            # 本机宏：列表 + 录制/播放状态
            self._json(MACRO.snapshot() if MACRO is not None
                       else {"available": False})
        elif path == "/backend":
            # 注入通道查询/切换。
            #   GET  /backend                -> 当前选择 + 可选清单 + 可用性
            #   POST /backend {"macro":"interception","inject":"sendinput"}
            #⛔ 切换会 release_all 并重建后端，属于**改变本机输入行为**的操作，
            #   所以 POST 必须校验 token（与 /input 同口径），否则局域网内
            #   任何人都能把被控端的宏通道悄悄改成带注入标记的那档。
            self._json(self._backend_state())
        elif path == "/audio":
            self._audio()
        elif path == "/clipboard":
            if "debug" in self.path:
                self._json(_clip_debug())
            elif "img" in self.path:
                #⛔ 只取图片（不带文本）：自动同步每 1.5s 轮询一次，
                #   文本+图片全量回传会把大图反复搬两遍。
                img = _clip_get_image()
                self._json({"image_png_b64":
                            base64.b64encode(img).decode("ascii") if img else "",
                            "image_sha": _clip_digest(img) if img else ""})
            else:
                self._json(_clip_snapshot())
        elif path == "/config":
            self._json({"quality": ARGS.quality, "fps": ARGS.fps,
                        "active_fps": ARGS.active_fps, "scale": ARGS.scale,
                        "screen": list(_screen), "backend": _backend,
                        "monitor": _mon_idx, "privacy": _privacy,
                        "monitors": _MON.list_monitors(),
                        "monitor_note": _mon_note})
        elif path == "/otp":
            # 一次性授权码（被控端设了口令时给主控端临时用一次）。
            # ⛔ 没设口令时返回空：这时本来就免验证，给个码只会让人误以为要填。
            self._json(_otp_state() if bool(getattr(ARGS, "token", ""))
                       else {"otp": "", "used": False, "left": 0,
                             "note": "这台没设控制口令，不需要授权码"})
        elif path == "/sas":
            # Ctrl+Alt+Del。这个组合键是 Windows 保留的安全序列，SendInput
            # 发不出去（内核只认 SAS）—— 所以做成一个独立端点。
            self._json(_send_sas())
        elif path == "/fault":
            # ⛔ 仅供自动化测试/现场排障：主动注入采集故障，验证自愈链路。
            #   kind=ringbuf -> 把 dxcam 误切进后台线程+ring buffer 模式
            #                 （2026-10-06 的二次真凶；修复前画面静默冻结）
            #   kind=graberr -> 让 grab() 每圈都抛异常（模拟 Duplicate 会话失效）
            #   kind=none   -> 让 grab() 永远返回 None（模拟屏幕无变化）
            #   kind=off    -> 解除注入
            # 这个端点会让画面短暂卡住，仅在明确请求时才生效，且可一键解除。
            self._fault()
        else:
            self._json({"error": "not found"}, 404)

    def _backend_state(self) -> dict:
        """注入通道状态（GET /backend 与 status 共用同一份，避免两处不一致）。"""
        return {
            "macro_mode": macro_mode(),
            "inject_mode": inject_mode(),
            "macro_backend": macro_backend_name(),
            "inject_backend": getattr(IN, "name", "sendinput"),
            "macro_note": macro_backend_note(),
            "inject_note": _input_note,
            "gate": macro_play_gate(),
            "choices": [{"value": v, "label": n, "needs_driver": d,
                         "detail": t, "available": macro_backend_available(v)}
                        for v, n, d, t in BACKEND_CHOICES],
        }

    def _backend_set(self, op: dict) -> None:
        """POST /backend {"macro": "...", "inject": "..."} —— 切换注入通道。

        ⛔ 必须校验 token：这是**改变本机输入行为**的接口，没有口令就等于
        让局域网内任何人都能把被控端宏通道改成带注入标记的那档。
        """
        if ARGS is not None and ARGS.token:
            if str(op.get("token", "")) != ARGS.token and \
                    not _otp_accept(op.get("token", "")):
                self._json({"error": "bad token"}, 403)
                return
        msg = []
        if "macro" in op:
            msg.append(set_macro_mode(str(op["macro"])))
        if "inject" in op:
            msg.append(set_inject_mode(str(op["inject"])))
        if not msg:
            self._json({"error": "nothing to change"}, 400)
            return
        self._json({"ok": True, "msg": "；".join(msg), **self._backend_state()})

    def _fault(self):
        """GET|POST /fault[?kind=..&sec=..] —— 注入采集故障，验证自愈链路。

        存在意义：2026-10-06 两次「画面全卡」的真凶（看门狗自身崩溃、
        dxcam 被误切进 ring buffer 模式）都属于**极难自然复现**的故障，
        没有注入端点就只能靠"等它再坏一次"来验证修复 —— 那是碰运气。
        """
        global _fault_kind, _fault_until
        from urllib.parse import unquote_plus
        kind = ""
        sec = 0.0
        if "?" in self.path:
            q = self.path.split("?", 1)[1]
            for part in q.split("&"):
                if not part:
                    continue
                k, _, v = part.partition("=")
                v = unquote_plus(v)
                if k == "kind":
                    kind = v.strip()
                elif k == "sec":
                    try:
                        sec = float(v or 0)
                    except ValueError:
                        sec = 0.0
        valid = ("ringbuf", "graberr", "none", "off")
        if not kind and self.command == "POST":
            # POST 也支持（body: {"kind":"graberr","sec":10}）
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
                op = json.loads(self.rfile.read(n).decode("utf-8") or "{}") \
                    if n else {}
                kind = str(op.get("kind", "") or "").strip()
                sec = float(op.get("sec", 0) or 0)
            except Exception:
                kind, sec = "", 0.0
        if kind not in valid:
            self._json({"error": f"kind 必须是 {valid} 之一"}, 400)
            return
        _fault_kind = "" if kind == "off" else kind
        _fault_until = (time.time() + sec) if sec else 0.0
        print(f"[fault] 注入={_fault_kind or 'off'} "
              f"时长={sec or '手动解除'}s", flush=True)
        self._json({"fault": _fault_kind or "off", "sec": sec})

    def _snapshot(self):
        global _last_snapshot_at
        _last_snapshot_at = time.time()       # 5 秒内恢复全尺寸编码（要给真图）
        with _lock:
            data = _frame_jpeg
        # ⛔⛔ 2026-10-09：空闲态（无观众）采集线程已不再编全尺寸，
        #    _frame_jpeg 可能是很旧的帧。截图是用户主动的低频动作，
        #    就地重抓一帧（grab ~5ms + encode ~8ms，HTTP 线程内可接受）。
        #    直接用 dxcam 的 multithread guard 并发 grab，**不碰**采集循环的
        #    共享状态（_pending_src/_frame_seq）—— 最坏拿不到帧，退回旧图。
        if _backend == "dxgi" and _cam is not None and cv2 is not None:
            try:
                f = _cam.grab()
                if f is not None:
                    ok, buf = cv2.imencode(
                        ".jpg", f, [int(cv2.IMWRITE_JPEG_QUALITY),
                                    int(ARGS.quality)])
                    if ok:
                        data = buf.tobytes()
            except Exception:
                pass                           # 退回 _frame_jpeg（哪怕旧一点）
        if not data:
            self._json({"error": "no frame yet"}, 503)
            return
        self.send_response(200)
        for k, v in self._cors({"Content-Type": "image/jpeg",
                                "Cache-Control": "no-cache"}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream(self):
        # multipart boundary 与 CameraWall 服务一致，方便服务端直接转发
        # 查询参数 ?fps=N：控制窗口要流畅，就带 fps=60；采集循环按最高请求跑
        want = 0
        scale = 0.0
        codec = ""
        try:
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            want = int(q.get("fps", ["0"])[0])
            # ?scale=0.5：只要半分辨率。墙上的格子就那么大，传全尺寸纯属浪费
            # ——主控端每帧要 10ms 解码，8 路就把 CPU 吃光了。
            scale = float(q.get("scale", ["0"])[0])
            # ?codec=h264：「原画 60fps」—— H.264 硬编直播（NVENC）。
            # 不带或带别的值 = 老 MJPEG 通道（零变化，老客户端无感）。
            codec = str(q.get("codec", [""])[0]).strip().lower()
        except Exception:
            pass
        if codec == "h264":
            self._stream_h264(want)
            return
        key = id(self)
        # 角色分类：控制窗要 fps>=20 且全尺寸；墙格子是 fps=8&scale=0.5。
        # ⛔ 这只是**给眼睛看的标签**，参数谁都能改 —— 绝不拿它做任何权限判断。
        s_eff = scale if 0 < scale <= 1 else 1.0
        kind = "control" if (want >= 20 and s_eff >= 1.0) else "view"
        peer = ""
        try:
            peer = (self.client_address or ("", 0))[0]
        except Exception:
            pass
        if want > 0 or scale > 0:
            # ⛔ 未带 scale（=0，全尺寸档）必须**归一化成 1.0** 再入册：
            #    否则 /status 的 stream_client_scales 报 0.0（诚实性坏了），
            #    拥塞降档写回的档位也和"原始档"对不上号。
            cid = _conn_register(key, {
                "fps": max(1, min(60, want)) if want > 0 else 0,
                "scale": s_eff,          # 采集线程据此预编码本档小图
                "scale0": s_eff,         # 客户端**原始**请求档（升档上限）
                # 以下仅供 /peers 与面板显示（连接可见性，2026-10-12）：
                "kind": kind, "peer": peer, "at": time.time(),
                "peer_name": self._peer_name(),
                "peer_port": (self.client_address or ("", 0))[1]
                if self.client_address else 0,
            })
            with _stream_lock:
                _stream_conns[key] = self       # 踢人时要能摸到底层 socket
            audit_log("stream_open", peer=peer, kind=kind, id=cid,
                      fps=max(1, min(60, want)) if want > 0 else 0,
                      scale=s_eff)
        # 推送节流：每个客户端按**自己**请求的帧率收帧。
        # ⛔ 原来所有客户端都跟着采集节拍走：只要有人开了控制窗（fps=60），
        #    墙上的每个格子也被灌 60fps —— 实测 8 路时每路只剩 9fps，
        #    主控端主线程被切包/解码吃满，墙和控制窗一起卡住。
        #    采集仍按全局最高帧率跑（省 CPU），但推给墙的只发基础档位。
        push_interval = (1.0 / want) if want > 0 else 1.0 / max(1, ARGS.fps)
        # ⛔ 多控制端优化（2026-10-09）：空转轮询间隔按帧率放宽 —— 控制窗
        #    （want>=20）才要 3ms 低延迟；墙格子/低帧率客户端 push_interval 本来
        #    就 60ms+，3ms 一次空转纯属白唤醒。N 个格子就把唤醒次数降到 1/3。
        _poll = 0.003 if want >= 20 else 0.010
        self.send_response(200)
        self.send_header("Content-Type",
                         "multipart/x-mixed-replace; boundary=camerawall")
        for k, v in CORS.items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        last = -1
        last_push = 0.0
        # ⛔⛔ 孤儿连接自清（2026-12-04）：客户端 abort（QNetworkReply 重连时
        #   就这动作）后不会发 FIN 过来，而这里**如果没有帧可发就一个字节都不写**
        #   （推送 paced、心跳要求 data 非空）—— write() 不执行，写超时永不触发，
        #   线程永远卡在 sleep/continue，`_stream_clients` 也不注销：
        #     · 线程数一路涨（实测 916 开 / 642 关，漏 274 个）
        #     · 每个孤儿都还登记着 fps=15，采集线程照旧 15fps 白烧
        #   所以必须有「多久没成功写过」这条绝对判据，与帧率/心跳都无关。
        last_io = time.time()
        # ⛔ 拥塞降档（判据说明见 SCALE_LADDER 上方 2026-12-07 那段）：
        #    带宽不够就沿梯子缩档（帧变小 → 同带宽跑更多帧），够用再升回去。
        eff = scale if 0 < scale <= 1 else 1.0
        scale0 = eff                    # 客户端原始请求档 = 升档上限
        # ⛔ 断流重连别又从满档灌：先看这台机器在这个请求档上上次稳定在哪。
        #    没有记忆 = 首次连接 → 从 0.67 起（slow start），别一上来灌满。
        if STREAM_SLOW_MBPS <= 0:
            eff = scale0            # 判据关闭 = 完全不干预（与旧行为一致）
        else:
            _memo = _scale_memo_get(peer, scale0)
            eff = min(scale0, max(_memo, SCALE_LADDER[-1])) if _memo > 0 \
                else min(scale0, COLD_START_SCALE)
        if eff != scale0:
            # 采集线程按这个档预编码小图。⛔ 不同步的话它只编 scale0 那一档，
            # 我们每帧都取不到缓存 → 每帧都现场缩放编码（白烧 CPU）。
            with _stream_lock:
                _c0 = _stream_clients.get(key)
                if _c0 is not None:
                    _c0["scale"] = eff
        cs = {"n": 0, "t0": time.time(), "good": 0, "cool": 0.0, "seq0": 0}
        with _lock:
            cs["seq0"] = _frame_seq
        # 目标帧率：客户端要的，但受采集侧实际能力约束（采集 30fps 时请求 60
        # 是永远达不到的，按 60 判"慢"会一路降到最低档 —— 必须取 min）。
        _tgt_fps = (1.0 / push_interval) if push_interval > 0 else float(ARGS.fps or 10)

        def _send(frame: bytes) -> float:
            nonlocal last_io
            t0 = time.time()
            head = (f"--camerawall\r\nContent-Type: image/jpeg\r\n"
                    f"Content-Length: {len(frame)}\r\n\r\n").encode()
            self.wfile.write(head + frame + b"\r\n")
            # ⛔ 记**写完**的时刻，不是写之前：一次抖动的 write 可能阻塞十几秒，
            #    记成 t0 会让「多久没成功写过」提前触发 —— 把一次正常的 TCP
            #    重传判成孤儿连接，等于自己制造断流。
            last_io = time.time()
            return (last_io - t0) * 1000.0

        def _judge(nbytes: int, wms: float = 0.0) -> None:
            """每个窗口结算：**实际发出去多少帧** vs 目标帧率 → 降/升档。

            ⛔ 为什么不用 wms（写耗时）：一帧比发送缓冲小时 write() 立即返回
               （数据还在本机内存里，一个字节都没上链路），wms≈0 → 被判"链路
               很快" → 升档 → 帧变大 → 真阻塞 → 又判"慢" → 降档。实测这是
               1 秒级的吞吐振荡，用户看到的就是"忽快忽慢地卡"。
               只有"窗口内真发出去几帧"骗不了：write 阻塞时它自然上不去。
            """
            nonlocal eff
            if STREAM_SLOW_MBPS <= 0:
                return                     # 显式关闭（运维开关 / 判据回退自证）
            cs["n"] += 1
            now2 = time.time()
            dt = now2 - cs["t0"]
            if dt < STREAM_JUDGE_WINDOW:
                return
            fps_now = cs["n"] / dt
            with _lock:
                seq_now = _frame_seq
            seq_rate = (seq_now - cs["seq0"]) / dt     # 采集侧实际出帧率
            cs["n"] = 0
            cs["t0"] = now2
            cs["seq0"] = seq_now
            # 静止桌面：seq 不增（只有 2s 心跳），没有带宽压力 —— 别拿心跳判慢
            if seq_rate < 2.0:
                cs["good"] = 0
                return
            ratio = fps_now / min(_tgt_fps, max(2.0, seq_rate))
            if ratio < STREAM_DOWN_RATIO and eff > SCALE_LADDER[-1]:
                cs["good"] = 0
                nxt = _ladder_next(eff, down=True, cap=scale0)
                if nxt < eff:
                    eff = nxt
                    cs["cool"] = now2 + STREAM_DOWN_COOLDOWN
                    _scale_memo_set(peer, scale0, eff)   # 记住：这档才跑得动
                    with _stream_lock:
                        c = _stream_clients.get(key)
                        if c is not None:
                            c["scale"] = eff   # 采集线程下一圈预编码新档
            elif (ratio >= STREAM_UP_RATIO and now2 >= cs["cool"]
                  and eff < scale0 - 0.01):
                cs["good"] += 1
                if cs["good"] >= STREAM_UP_WINDOWS:
                    cs["good"] = 0
                    nxt = _ladder_next(eff, down=False, cap=scale0)
                    if nxt > eff:
                        eff = nxt
                        _scale_memo_set(peer, scale0, eff)  # 这档能跑，重连直接来
                        with _stream_lock:
                            c = _stream_clients.get(key)
                            if c is not None:
                                c["scale"] = eff
            else:
                cs["good"] = 0
        try:
            # ⛔ 沉默兜底：主控端休眠/断网但没发 FIN 时，write() 会永久阻塞 ——
            #    这个线程不走 finally，_stream_clients 不注销，采集循环就一直
            #    按这个客户端请求的 60fps 白烧 CPU。设写超时让它能被回收。
            # ⛔ Nagle 在 MJPEG 上是纯亏：每帧 head+frame 一次 write 会被拆成上
            #    百个 MSS 包，Nagle 要等 ACK 才放下一批小包 —— 无线高 RTT 下
            #    每帧白多一个 RTT。输入通道（gui/input.py）早就关了，这里一直漏了。
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP,
                                           socket.TCP_NODELAY, 1)
            except Exception:
                pass
            try:
                self.connection.settimeout(STREAM_IDLE_SEC)
            except Exception:
                pass
            while True:
                with _lock:
                    seq = _frame_seq
                    data = _frame_jpeg
                now = time.time()
                # ⛔ 孤儿连接自清（见 last_io 定义处）：超过写超时窗口一个字节
                #    都没成功写过 = 对端早就走了，主动退出让 finally 注销。
                if now - last_io > STREAM_IDLE_SEC:
                    raise ConnectionAbortedError("stream idle: no write for "
                                                 f"{now - last_io:.0f}s")
                if seq == last:
                    # ⛔ 静止心跳：屏幕没变时 seq 不递增（省带宽的正确设计），
                    #    但不能让流彻底哑掉 —— 主控端 3s 没帧就断流重连。
                    #    每隔 STREAM_KEEPALIVE_SEC 重发当前帧：内容相同，
                    #    客户端显示无变化，_last_frame_ts 却持续刷新，不再误判。
                    if data and now - last_push >= STREAM_KEEPALIVE_SEC:
                        if 0 < eff < 1:
                            # 小图客户端就发小图；缓存没命中时现场编一张
                            # （否则这条流一个字节都发不出去，见 _small_jpeg_now）
                            hb = _small_jpeg(eff) or _small_jpeg_now(eff)
                        else:
                            hb = data
                        if hb:
                            last_push = now
                            wms = _send(hb)
                            _judge(len(hb), wms)
                    # 轮询间隔 20ms 会在 60fps 下白送一整帧的延迟（16.7ms/帧）。
                    # 降到 3ms：推送节奏基本跟着采集节拍走。
                    time.sleep(_poll)
                    continue
                if now - last_push < push_interval:
                    time.sleep(_poll)          # 这个客户端的帧率上限，跳过不推
                    continue
                if 0 < eff < 1:
                    # 取采集线程预编好的小图；还没编好就跳过这一帧，
                    # ⛔ 别回退全尺寸：那会在换档瞬间灌一帧 300KB，带宽尖峰 + 解码卡顿
                    data = _small_jpeg(eff)
                    if data is None:
                        # ⛔⛔ 但「一次都没发过」不能跳过：新连接 + 静止桌面 +
                        #    这一档从未被编过时，跳过 = 这条流永远 0 字节 →
                        #    客户端 10s 握手超时 → 用户看到「未连接」（见
                        #    _small_jpeg_now 的现场记录）。首帧必须现场编。
                        data = _small_jpeg_now(eff)
                    if data is None:
                        time.sleep(_poll)
                        continue
                else:
                    with _lock:
                        data = _frame_jpeg
                if not data:
                    time.sleep(_poll)
                    continue
                last = seq
                last_push = now
                wms = _send(data)
                _judge(len(data), wms)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            traceback.print_exc()
        finally:
            # 连接断了必须注销：否则采集循环一直按 60fps 跑，白烧 CPU 和带宽
            with _stream_lock:
                st = _stream_clients.pop(key, None)
                _stream_conns.pop(key, None)
            # ⛔ 审计的 close 事件必须在这里写（而不是 kick 里）：被踢的那一路
            #    也是走这条路径注销的，写两处就会漏记/重记。
            try:
                if isinstance(st, dict) and st.get("id"):
                    audit_log(
                        "stream_kicked" if getattr(self, "_cw_kicked", False)
                        else "stream_close",
                        peer=st.get("peer", ""), kind=st.get("kind", ""),
                        id=int(st.get("id", 0)),
                        secs=round(time.time() - float(st.get("at", time.time())), 1))
            except Exception:
                traceback.print_exc()

    def _stream_h264(self, want: int):
        """GET /stream?codec=h264 —— H.264 硬编直播（「原画 60fps」）。

        帧格式（小端）：[u8 flags][u32 len][payload]
          flags bit0 = 关键帧（IDR，新客户端据此起播）
          flags bit1 = 错误帧（payload 是 JSON，客户端应回落 JPEG 重连）
        与 MJPEG 通道并存：不带 codec 参数的老客户端零影响。
        ⛔ 采集循环按本连接的 fps 请求跑（复用 _boost_fps 机制），
           所以这里必须把 fps 登记进 _stream_clients。
        ⛔⛔ `_h264_want_key = True` 是**重绑定**，必须 global 声明——
           少了它改的是局部变量，采集线程永远看不到，编码器永不产
           IDR，客户端解码 0 帧（且双方都不报错，极难查）。
        """
        global _h264_want_key
        key = id(self)
        peer = ""
        try:
            peer = (self.client_address or ("", 0))[0]
        except Exception:
            pass
        if not _H264_OK:
            self._json({"error": "h264 unavailable",
                        "note": "本机没有可用的 H.264 编解码 MFT"}, 501)
            return
        # ⛔⛔ 等采集成形再发响应头：agent 刚启动（开机自启）或 DXGI 恢复中时
        #     `_screen` 还是 0x0（dxcam 没出帧），此刻发 200 就带不上
        #     X-Video-W/H → 客户端解码器初始化不了 → 回落还被误诊成
        #     "请更新被控端 exe"（实测：连跑 6 次 4 次中招，全是刚起动窗口）。
        #     等到有真实尺寸（上限 2.5s，必须赶在 _probe_h264 的 3s 读头
        #     超时之前）再发 200；等不到就 503 说清"采集未就绪，稍后重试"。
        #     ⛔ 必须放在客户端注册**之前**：提前 return 才不会泄漏
        #        _h264_clients/_stream_conns 登记（泄漏=编码器永动空转）。
        _sw = _sh = 0
        _rdl = time.time() + 2.5
        while time.time() < _rdl and not _STOP.is_set():
            with _lock:
                _sw, _sh = _screen
            if _sw >= 64 and _sh >= 64:
                break
            time.sleep(0.05)
        if not (_sw >= 64 and _sh >= 64):
            self._json({"error": "capture not ready",
                        "note": "采集尚未就绪（屏幕 0x0），请稍后重试"}, 503)
            return
        fps = max(1, min(60, want)) if want > 0 else 60
        cid = _conn_register(key, {
            "fps": fps,
            "scale": 1.0,               # H.264 只要全尺寸（硬编吃全尺寸）
            "scale0": 1.0,
            "kind": "control", "peer": peer, "at": time.time(),
            "codec": "h264",
            "peer_port": (self.client_address or ("", 0))[1]
            if self.client_address else 0,
        })
        with _stream_lock:
            _stream_conns[key] = self
        _h264_clients[key] = True
        _h264_want_key = True            # 强制 IDR，让解码器起播
        audit_log("stream_open", peer=peer, kind="control", id=cid,
                  fps=fps, scale=1.0, codec="h264")
        self.send_response(200)
        self.send_header("Content-Type", "application/x-camerawall-h264")
        for k, v in CORS.items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-cache")
        # ⛔ 把被控端实际采集分辨率告知主控端：它必须拿着 W/H 才能初始化
        #    H.264 解码器（否则解码器不知道输出尺寸 → 全程 0 帧、原画黑屏）。
        #    尺寸已在上面就绪等待时取到（走到这里 _sw/_sh 必有效）。
        self.send_header("X-Video-W", str(int(_sw)))
        self.send_header("X-Video-H", str(int(_sh)))
        self.end_headers()
        push_interval = 1.0 / fps
        last_pushed = None            # ⛔ 静止时 NVENC 不产新帧：同一个
        #    NAL 反复推是纯浪费（客户端解出来还是同一张图）。记下已推的
        #    对象身份，没换帧就跳过。
        try:
            # ⛔ 与 MJPEG 通道（_stream）同源：客户端静默掉线（拔网/休眠
            #    不发 FIN）时 wfile.write() 会永久阻塞 → finally 永不执行 →
            #    僵尸线程 + _h264_clients/_stream_clients/_stream_conns
            #    三项常驻，采集线程还按这个客户端的 fps 白烧。
            try:
                # ⛔ 同 _stream：Nagle 会让每帧多等一个 RTT，无线下是白加的延迟
                self.connection.setsockopt(socket.IPPROTO_TCP,
                                           socket.TCP_NODELAY, 1)
            except Exception:
                pass
            try:
                self.connection.settimeout(STREAM_IDLE_SEC)
            except Exception:
                pass
            while not _STOP.is_set():
                with _h264_lock:
                    frame = _h264_latest
                if frame is None:
                    if _h264_err:
                        # 编码器坏了：发错误帧让客户端回落 JPEG（别静默，
                        # 否则客户端干等到自己的读超时才知道）
                        payload = json.dumps(
                            {"error": "h264 encoder failed",
                             "note": _h264_err}).encode("utf-8")
                        try:
                            self.wfile.write(
                                struct.pack("<BI", 0x02, len(payload))
                                + payload)
                            self.wfile.flush()
                        except Exception:
                            pass
                        break
                    time.sleep(0.03)
                    continue
                if frame is last_pushed:
                    time.sleep(push_interval)
                    continue
                last_pushed = frame
                nal, is_key = frame
                flags = 1 if is_key else 0
                try:
                    self.wfile.write(struct.pack("<BI", flags, len(nal)) + nal)
                    self.wfile.flush()
                except (ConnectionAbortedError, ConnectionResetError,
                        BrokenPipeError):
                    break
                except Exception:
                    break
                time.sleep(push_interval)
        except Exception:
            traceback.print_exc()
        finally:
            _h264_clients.pop(key, None)
            with _h264_lock:
                st = _stream_clients.pop(key, None)
                _stream_conns.pop(key, None)
            try:
                if isinstance(st, dict) and st.get("id"):
                    audit_log("stream_close", peer=st.get("peer", ""),
                              kind="control", id=int(st.get("id", 0)),
                              secs=round(time.time()
                                         - float(st.get("at", time.time())), 1),
                              codec="h264")
            except Exception:
                pass

    def _audio(self):
        """系统声音流：PCM16 mono/stereo chunked 长连接。

        主控端拿到 X-Sample-Rate / X-Channels 后起播放器。
        无声时 WASAPI loopback 不产生回调 —— 超时就补一小段静音保持流活跃。
        """
        try:
            pa, stream, q, rate, ch = _open_loopback()
        except Exception as e:
            self._json({"error": f"audio open failed: {e}"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/pcm-int16-le")
        self.send_header("X-Sample-Rate", str(rate))
        self.send_header("X-Channels", str(ch))
        for k, v in CORS.items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        silent = b"\x00" * 960 * ch * 2          # 20ms 静音
        try:
            # ⛔ 沉默兜底（与 /stream 同理）：主控端休眠/断网不发 FIN 时
            #    write() 会永久阻塞，线程与 WASAPI 会话都释放不掉。
            try:
                self.connection.settimeout(STREAM_IDLE_SEC)
            except Exception:
                pass
            while not _STOP.is_set():
                try:
                    chunk = q.get(timeout=0.5)
                    if q.qsize() > 8:            # 追不上就丢旧的，听"现在"
                        try:
                            while True:
                                chunk = q.get_nowait()
                        except queue.Empty:
                            pass
                except queue.Empty:
                    chunk = silent               # 心跳：无声也保持流活着
                self.wfile.write(f"{len(chunk):X}\r\n".encode()
                                 + chunk + b"\r\n")
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            traceback.print_exc()
        finally:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
            pa.terminate()

    def _file_query(self) -> dict:
        from urllib.parse import parse_qs, urlparse
        return parse_qs(urlparse(self.path).query)

    def _file_token_ok(self, q: dict) -> bool:
        """文件浏览/下载的口令校验。

        ⛔ 刻意**不认 OTP**：浏览目录会连续调 /file/list（每进一层一次），
        OTP 一次就作废 —— 用户进第二层目录就被踢出去。这里只认
        控制口令本体；没设口令的机器沿用现状（与 /file 上传同口径）。
        """
        if ARGS is None or not getattr(ARGS, "token", ""):
            return True
        return (q.get("token", [""])[0] or "") == ARGS.token

    def _file_list(self):
        """GET /file/list?path=… —— 给主控端的迷你文件浏览器用。

        path 为空 → 列盘符；目录 → 子项（目录在前，按名字排序）。
        ⛔ 只读元数据，绝不跟符号链接兜圈子：os.stat 失败的项也照样
           回（size=0），别让一个删了一半的文件把整个目录列表弄 500。
        """
        from urllib.parse import unquote
        q = self._file_query()
        if not self._file_token_ok(q):
            self._json({"error": "bad token"}, 403)
            return
        raw = unquote(q.get("path", [""])[0] or "").strip()
        if not raw:
            drives = [f"{c}:\\" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                      if os.path.exists(f"{c}:\\")]
            self._json({"ok": True, "path": "", "entries":
                        [{"name": d, "dir": True, "size": 0, "mtime": 0}
                         for d in drives]})
            return
        p = os.path.abspath(raw)
        if not os.path.exists(p):
            self._json({"error": "路径不存在"}, 404)
            return
        if os.path.isfile(p):
            try:
                st = os.stat(p)
                self._json({"ok": True, "path": p, "file": True,
                            "size": st.st_size, "mtime": int(st.st_mtime)})
            except OSError as e:
                self._json({"error": str(e)}, 400)
            return
        entries = []
        try:
            for name in os.listdir(p):
                fp = os.path.join(p, name)
                is_dir = os.path.isdir(fp)
                size, mtime = 0, 0
                try:
                    st = os.stat(fp)
                    if not is_dir:
                        size = st.st_size
                    mtime = int(st.st_mtime)
                except OSError:
                    pass                    # 删了一半/权限不够：照常列出
                entries.append({"name": name, "dir": is_dir,
                                "size": size, "mtime": mtime})
        except OSError as e:
            self._json({"error": str(e)}, 400)
            return
        entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
        self._json({"ok": True, "path": p, "entries": entries})

    def _file_send(self):
        """GET /file/get?path=… —— 把被控端的一个文件流回主控端。

        ⛔ 必须带 Content-Length：主控端靠它做进度条和**完整性校验**
        （写完后核对字节数，不一致就删半截文件并报错 —— 与上传方向的
        端到端校验对称，绝不假成功）。
        ⛔ 客户端中途取消时 write() 会抛 BrokenPipeError：吞掉即可，
           连接马上就要关了；但要在日志里留一笔，别静默。
        """
        from urllib.parse import unquote
        q = self._file_query()
        if not self._file_token_ok(q):
            self._json({"error": "bad token"}, 403)
            return
        raw = unquote(q.get("path", [""])[0] or "").strip()
        p = os.path.abspath(raw) if raw else ""
        if not p or not os.path.isfile(p):
            self._json({"error": "文件不存在"}, 404)
            return
        try:
            size = os.path.getsize(p)
        except OSError as e:
            self._json({"error": str(e)}, 400)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Connection", "close")
            self.end_headers()
        except Exception:
            return
        sent = 0
        try:
            with open(p, "rb") as f:
                while sent < size:
                    b = f.read(1 << 20)
                    if not b:
                        break
                    self.wfile.write(b)
                    sent += len(b)
        except Exception:
            print(f"[file] 下载中断：{p} 只发了 {sent}/{size}", flush=True)
            return
        if sent != size:                    # 理论到不了（读不满才会）
            print(f"[file] 下载不完整：{p} {sent}/{size}", flush=True)

    def _file_upload(self, total: int):
        """收一个文件存到被控端桌面（同名自动加 (1)，不覆盖）。"""
        from urllib.parse import parse_qs, unquote, urlparse
        q = parse_qs(urlparse(self.path).query)
        name = os.path.basename(unquote(q.get("name", [""])[0] or "")).strip()
        if not name:
            self._json({"error": "missing ?name="}, 400)
            return
        if total <= 0 or total > 4 * 1024 ** 3:
            self._json({"error": f"bad size {total}"}, 400)
            return
        base, ext = os.path.splitext(os.path.join(_desktop_dir(), name))
        path, k = f"{base}{ext}", 1
        while os.path.exists(path):
            path = f"{base}({k}){ext}"
            k += 1
        done = 0
        try:
            # ⛔ 沉默兜底：对端传一半崩了/休眠（不发 FIN）时 read() 会永久阻塞，
            #    这个线程和 fd 就永远不释放。设一个极宽松的空闲上限。
            try:
                self.connection.settimeout(FILE_IDLE_SEC)
            except Exception:
                pass
            with open(path, "wb") as f:
                while done < total:
                    b = self.rfile.read(min(1 << 20, total - done))
                    if not b:
                        break
                    f.write(b)
                    done += len(b)
        except Exception as e:
            try:
                os.remove(path)
            except Exception:
                pass
            self._json({"error": str(e)}, 500)
            return
        finally:
            try:
                # ⛔ 必须恢复到 Handler.timeout（30s），**不能设 None**。
                #   设 None = 这条连接之后永久不超时 → 对端静默消失时
                #   线程永远卡在 readline()，正是「长时间断连」的泄漏源之一。
                self.connection.settimeout(self.timeout)
            except Exception:
                pass
        # ⛔ 必须在写完后核对实际字节数。客户端中途断线时 read() 返回空，
        # 上面循环正常退出 —— 旧代码不校验就返回 ok:True + size:0，
        # 主控端弹"已发送"，用户到桌面却发现是个 0 字节文件。
        # 宁可报错，也不能让"成功"与实际落盘不一致。
        if done != total:
            try:
                os.remove(path)
            except Exception:
                pass
            self._json({"error": f"只收到 {done}/{total} 字节，连接中断",
                        "size": done, "want": total}, 400)
            return
        self._json({"ok": True, "path": path, "size": done})

    def _update_upload(self, n: int) -> None:
        """远程自更新：收新 exe → 落盘 .new → 生成按 PID 精确替换的脚本
        → 应答 → 自退；脚本随后换文件并自动重启（读同一份 ini）。

        ⛔⛔ 安全三道闸，缺一不可：
          ① 必须设了控制口令 —— 没设口令时局域网任何人可推任意 exe
             （= 把机器送人），直接拒绝；
          ② 口令必须对（body 是 exe 裸字节，token 走 X-Token 头）；
          ③ 仅打包版 —— 开发模式下 sys.executable 是 python.exe，
             按它替换等于删掉 Python 本体。
        """
        if not (ARGS is not None and ARGS.token):
            self._json({"ok": False,
                        "error": "未设控制口令，拒绝远程更新"
                                 "（请先在被控端面板设置口令）"}, 403)
            return
        tok = str(self.headers.get("X-Token", ""))
        if tok != ARGS.token and not _otp_accept(tok):
            self._json({"ok": False, "error": "bad token"}, 403)
            return
        if not getattr(sys, "frozen", False):
            self._json({"ok": False,
                        "error": "仅打包版支持自更新（开发模式请手动替换）"},
                       403)
            return
        if not (10 * 1024 * 1024 < n <= _UPDATE_MAX):
            self._json({"ok": False,
                        "error": f"exe 体积不合理（{n} 字节）"}, 400)
            return
        data = self.rfile.read(n)
        if len(data) != n or not data.startswith(b"MZ"):
            self._json({"ok": False,
                        "error": "不是有效的 Windows 程序"}, 400)
            return
        sha = str(self.headers.get("X-SHA256", "")).lower()
        if sha and hashlib.sha256(data).hexdigest() != sha:
            self._json({"ok": False, "error": "校验和不符（传输损坏）"}, 400)
            return
        exe = os.path.abspath(sys.executable)
        try:
            with open(exe + ".new", "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except Exception as e:
            self._json({"ok": False, "error": f"落盘失败：{e}"}, 500)
            return
        bat_path = os.path.join(os.path.dirname(exe),
                                "ControlWall-selfupdate.bat")
        try:
            with open(bat_path, "w", encoding="mbcs") as f:
                f.write(_update_bat_text(exe, _same_image_pids()))
        except Exception as e:
            self._json({"ok": False, "error": f"写替换脚本失败：{e}"}, 500)
            return
        self._json({"ok": True, "action": "update",
                    "msg": "已接收，即将退出并自动替换重启"})
        import subprocess as _sp
        try:
            _sp.Popen(
                ["cmd", "/c", bat_path],
                cwd=os.path.dirname(exe),
                creationflags=(getattr(_sp, "DETACHED_PROCESS", 0)
                               | getattr(_sp, "CREATE_NEW_PROCESS_GROUP", 0)
                               | getattr(_sp, "CREATE_NO_WINDOW", 0)),
                close_fds=True)
        except Exception:
            pass
        _agent_exit_now(self.server)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/input", "/macro", "/config", "/clipboard", "/file",
                     "/fault", "/backend", "/sas", "/otp", "/power",
                     "/peers", "/exec", "/exit", "/update"):
            self._json({"error": "not found"}, 404)
            return
        try:
            if path == "/backend":
                n = int(self.headers.get("Content-Length", "0"))
                op = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                self._backend_set(op)
                return
            if path == "/fault":
                self._fault()
                return
            n = int(self.headers.get("Content-Length", "0"))
            if path == "/file":
                self._file_upload(n)
                return
            if path == "/update":
                # ⛔ 必须在公共 json 解析**之前**：body 是 exe 裸字节，
                #    不是 JSON（放后面会被 json.loads 400 掉）。
                self._update_upload(n)
                return
            op = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if path == "/macro":
                self._json({"ok": True, "msg": _macro_cmd(op)})
                return
            if path == "/config":
                # 实时画质：改 quality / fps / active_fps / scale，下一帧生效。
                # ARGS 是 argparse.Namespace，直接 setattr；类型不符的忽略。
                # 另加 monitor（切显示器）/ privacy（隐私模式黑屏）。
                changed = {}
                for k in ("quality", "fps", "active_fps", "scale"):
                    if k in op:
                        try:
                            v = type(getattr(ARGS, k))(op[k])
                            setattr(ARGS, k, v)
                            changed[k] = v
                        except (TypeError, ValueError):
                            pass
                if "monitor" in op:
                    r = set_monitor(op.get("monitor"))
                    changed["monitor"] = r.get("monitor", _mon_idx)
                    if r.get("note"):
                        changed["monitor_note"] = r["note"]
                    if not r.get("ok"):
                        changed["monitor_error"] = r.get("error", "")
                if "privacy" in op:
                    globals()["_privacy"] = bool(op.get("privacy"))
                    changed["privacy"] = bool(op.get("privacy"))
                self._json({"ok": True, **changed})
                return
            if path == "/otp":
                # {"refresh": true} = 换一个新的（旧码当场作废）
                self._json(_otp_state() if not op.get("refresh")
                           else dict(_otp_state(), **{"otp": _new_otp()}))
                return
            if path == "/sas":
                self._json(_send_sas())
                return
            if path == "/power":
                # ⛔ 会丢数据的接口：设了口令就必须带 token（和 /input 同口径），
                #    否则局域网里任何人发一个包就能把你机器关了。
                if ARGS is not None and ARGS.token:
                    if str(op.get("token", "")) != ARGS.token and \
                            not _otp_accept(op.get("token", "")):
                        self._json({"error": "bad token"}, 403)
                        return
                r = _power_do(op.get("action"), bool(op.get("force")),
                              op.get("delay", 0))
                self._json(r, 200 if r.get("ok") else 400)
                return
            if path == "/exit":
                # 退出被控端程序本体（升级/换 exe 前用）。
                # ⛔ 设了口令必须带 token（与 /power 同口径）——这是"能让服务
                #    当场消失"的敏感操作。幂等：已在退中就再回一次 ok。
                if ARGS is not None and ARGS.token:
                    if str(op.get("token", "")) != ARGS.token and \
                            not _otp_accept(op.get("token", "")):
                        self._json({"error": "bad token"}, 403)
                        return
                if _EXIT_REQ.is_set():
                    self._json({"ok": True, "action": "exit",
                                "msg": "退出已在进行"})
                    return
                self._json({"ok": True, "action": "exit",
                            "msg": "被控端程序将退出（画面离线属预期）"})
                if _EXIT_HOOK is not None:
                    try:
                        _EXIT_HOOK(self.server)
                    except Exception:
                        pass
                else:
                    threading.Thread(target=_agent_exit_now,
                                     args=(self.server,), daemon=True).start()
                return
            if path == "/peers":
                # 掐断某一路（或全部）。
                # ⛔ 必须过口令：这是**能掐断别人连接**的操作，比"看一眼"敏感得多。
                if not self._tok_ok(str(op.get("token", ""))):
                    self._json({"error": "bad token"}, 403)
                    return
                if str(op.get("op", "")) == "kick_all":
                    self._json({"ok": True, "kicked": kick_all_peers()})
                    return
                try:
                    cid = int(op.get("id", -1))
                except (TypeError, ValueError):
                    cid = -1
                ok = kick_peer(cid)
                self._json({"ok": True} if ok else
                           {"ok": False, "error": "没有这一路连接（可能已经断了）"})
                return
            if path == "/exec":
                # ⛔ 三道门，缺一不可：
                #   ① 被控端显式开过 --allow-exec（**默认关**）；
                #   ② 设了口令必须带 token（与 /power 同口径）；
                #   ③ 执行体内部：默认 exec 模式不经 shell（见 exec_cmd）。
                if not (ARGS is not None and getattr(ARGS, "allow_exec", False)):
                    audit_log("exec_denied", reason="disabled",
                              peer=(self.client_address or ("", 0))[0] or "")
                    self._json({"ok": False, "error": "远程命令行未开启",
                                "hint": "在被控端面板勾上「允许远程命令行」并重启服务"},
                               403)
                    return
                if not self._tok_ok(str(op.get("token", ""))):
                    self._json({"error": "bad token"}, 403)
                    return
                r = exec_cmd(op)
                # ⛔ 命令返回非 0 是**命令自己的结果**，不是 HTTP 错误：
                #    一律 200，成败看 ok/rc —— 否则主控端连 stdout 都收不到。
                self._json(r)
                return
            if path == "/clipboard":
                # 一次 EmptyClipboard 只能存一种内容，所以这里二选一：
                # 带 image 写图片（连文本一起带的话，被控端粘贴时
                # 图片格式会盖掉文本，Word/记事本表现各不相同），
                # 只有 text 才是纯文本搬运。
                if op.get("image_png_b64"):
                    try:
                        png = base64.b64decode(str(op["image_png_b64"]))
                    except Exception:
                        png = b""
                    self._json({"ok": bool(png) and _clip_set_image(png),
                                "image_sha": _clip_digest(png) if png else ""})
                    return
                ok = _clip_set(str(op.get("text", "")))
                self._json({"ok": ok})
                return
            handle_input(op,
                         peer=(self.client_address or ("", 0))[0],
                         name=self._peer_name())
            self._json({"ok": True})
        except Exception as e:
            self._json({"error": str(e)}, 400)


def _install_vigembus() -> str:
    """运行 vgamepad 自带的 ViGEmBus 安装包（需管理员，装完要重启）。"""
    import os
    import subprocess
    base = os.path.dirname(os.path.abspath(
        getattr(_padmod, "__file__", ""))) if _padmod else ""
    for rel in ("win/vigem/install/x64/ViGEmBusSetup_x64.msi",
                "win/vigem/install/x86/ViGEmBusSetup_x86.msi"):
        msi = os.path.join(base, *rel.split("/")) if base else ""
        if msi and os.path.exists(msi):
            try:
                rc = subprocess.run(["msiexec", "/i", msi, "/qn"],
                                    timeout=300).returncode
                return f"ViGEmBus 安装程序已执行（rc={rc}），请重启电脑后重开被控端"
            except Exception as e:
                return f"安装失败：{e}"
    return "未找到内置 ViGEmBus 安装包，请手动下载：https://github.com/ViGEm/ViGEmBus/releases"


def _port_owner_hint(port: int) -> str:
    """端口被占时，尽量报出「是谁占的」，别让用户自己猜。

    ⛔ 为什么值得做：同机双开被控端时，症状完全一样 —— 新起的那个
    什么都没发生。知道是「另一个 ControlWallHost.exe（pid 1234）」和
    不知道，是「我得逐个排查」和「10 秒解决」的差别。
    查不出来就返回空串，不影响报错本身。
    """
    try:
        import subprocess as _sp
        out = _sp.run(["netstat", "-ano", "-p", "TCP"],
                      capture_output=True, timeout=5,
                      creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0)).stdout
        txt = out.decode("gbk", "ignore") + out.decode("utf-8", "ignore")
    except Exception:
        return ""
    pids: set[str] = set()
    want = str(int(port))
    # ⚠ 同一个监听端口，netstat 会列好几行（0.0.0.0 / 127.0.0.1 / [::] / [::1]，
    #   各自一个 pid）。全收进来会让用户看到"占用者 pid A、pid B"，
    #   以为有两个程序 —— 实测确实会多报一个不相干的 pid。
    #   只留**通配地址**（0.0.0.0 或 [::]）那一行：agent 绑的就是它，
    #   它那一行的 pid 才是"谁真正占着这个端口"。
    wildcard_pid = ""
    other_pids: set[str] = set()
    for line in txt.splitlines():
        cols = line.split()
        if len(cols) < 5 or cols[0].upper() != "TCP":
            continue
        if cols[3].upper() not in ("LISTENING", "侦听"):
            continue
        addr = cols[1]
        if addr.rsplit(":", 1)[-1] != want:
            continue
        local = addr.rsplit(":", 1)[0]
        if local in ("0.0.0.0", "[::]", "*:*", "[::ffff:0.0.0.0]"):
            wildcard_pid = cols[4]
        else:
            other_pids.add(cols[4])
    if wildcard_pid:
        pids.add(wildcard_pid)
    else:
        pids = other_pids
    if not pids:
        return ""
    names: list[str] = []
    for pid in list(pids)[:3]:
        nm = ""
        try:
            import subprocess as _sp2
            o = _sp2.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                         capture_output=True, timeout=5,
                         creationflags=getattr(_sp2, "CREATE_NO_WINDOW", 0)).stdout
            line = o.decode("gbk", "ignore").strip()
            # ⛔ 三个坑（都实测踩过）：
            #   1) CSV 首字段带引号 "python.exe"  —— 不去掉会显示成
            #      `python.exe" (pid 1234)`，用户以为程序名真带引号。
            #   2) 进程已退出时 tasklist 返回「信息: 没有运行的任务匹配…」
            #      —— 它不是空串，直接 split(',')[0] 会把这句话
            #      当成进程名报给用户。
            #   3) 分隔符可能是半角也可能是全角（取决于代码页）。
            if line and line.startswith('"'):
                nm = line.split('"', 2)[1] if line.count('"') >= 2 else \
                    line.strip('"').split(",")[0]
            elif line and "," in line:
                nm = line.split(",")[0]
            if nm.startswith("信息") or nm.startswith("INFO"):
                nm = ""
            nm = nm.strip().strip('"')
        except Exception:
            nm = ""
        names.append(f"{nm}（pid {pid}）" if nm else f"pid {pid} 的进程")
    return "：占用者 " + "、".join(names)


def _probe_self_instance(port: int, timeout: float = 1.5) -> dict:
    """bind 之后探一次：连自己这个端口，回包是不是「我」。

    为什么要主动探（而不是等 bind 报错）：
    实测 Windows 上 SO_REUSEADDR 允许同端口重复绑定，第二个被控端
    bind 成功且零异常，但先绑定的那个会抢走所有连接。于是第二个实例
    变成一个"什么都正常、就是不干活"的幽灵 —— 界面正常、按钮能点、
    /perf 也正常（它自己那份采集器确实在跑），但主控端连到的永远是
    先开的那个。这种故障没有任何异常可抓，只能靠"对端是不是我"
    这个外部可观测判据发现。

    判据：GET /selfid 拿本进程启动时生成的唯一 ID。
    对得上 = 这个端口后面是我 → 正常。
    对不上 / 连不上 = 端口后面是别人 → 同机双开，必须明确报错。
    """
    import urllib.request as _ur
    mine = _SELF_ID
    op = _ur.build_opener(_ur.ProxyHandler({}))    # ⛔ 必须绕系统代理，否则 502
    try:
        with op.open(f"http://127.0.0.1:{int(port)}/selfid", timeout=timeout) as r:
            obj = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"ok": False, "reason": f"连不上自己刚绑定的端口（{type(e).__name__}）",
                "owner": ""}
    got = str(obj.get("id", ""))
    if got == mine:
        return {"ok": True, "reason": "", "owner": ""}
    return {"ok": False, "reason": "端口后面是另一个已运行的被控端",
            "owner": str(obj.get("tag", "") or "（未知实例）")}


class AgentHTTPServer(ThreadingHTTPServer):
    """HTTP 服务：在**接入层**做来源白名单。

    ⛔⛔⛔ verify_request 是 **Server 类**的方法，不是 Handler 的！
       我第一版把它写成 Handler.verify_request —— 代码看着对、跑起来不报错、
       单元测试式的调用也能过，但框架**永远不会调它**，白名单是个彻底的假开关
       （实测：配了 10.0.0.0/8，从 192.168.1.102 照样 200）。
       放在 Server 层还有个好处：对所有端点统一生效，漏判一个端点就是
       「白名单明明开了、那个口子还能进」—— 安全开关最怕这种假象。

    ⛔ 返回 False 时 socketserver 直接关连接、不给任何响应：白名单的语义是
       「不该让你知道这里有服务」，比回一个 403 更贴合。
    """

    # ⛔⛔ 线程/backlog 加固（2026-12-04，同「长时间断连」事故）：
    #   ① daemon_threads=True：进程退出时不再 join 每个 Handler 线程
    #      （默认 False + block_on_close=True 会卡在 join 上，退出变慢）。
    #   ② request_queue_size 默认只有 **5**（socketserver 的 listen backlog），
    #      主控端多开 + 画面流 + 输入并发时，瞬时 SYN 一多就溢出丢包 →
    #      表现为「偶发连不上」。提到 128，局域网内足够。
    daemon_threads = True
    request_queue_size = 128

    def verify_request(self, request, client_address):
        peer = (client_address or ("", 0))[0] if client_address else ""
        if _ip_allowed(peer):
            return True
        audit_log("ip_denied", peer=peer)
        return False


def _bind_http_server(port: int) -> "ThreadingHTTPServer":
    """绑定 HTTP 服务，并确认这个端口真的归我（防同机双开）。

    失败时抛 OSError，**消息里必须说清是谁占了**，让用户 10 秒内解决，
    而不是"界面正常但不干活"这种要靠猜的症状。
    """
    global _SELF_ID
    # ⛔⛔ 必须**每次绑定都换新 ID**，不能写成 `if not _SELF_ID`。
    #   同进程内先后起两个实例时（GUI「停止→启动」走热重启，
    #   或测试里连着 bind 两次），旧的 `if not` 会让第二个实例
    #   复用第一个的 ID —— 于是「端口后面是不是我」这个判据
    #   在同进程场景下**恒为真**，探测形同虚设。
    #   实测：Windows 上先绑定的实例拿走全部请求，第二个永远收不到，
    #   所以探测必须靠 ID 不同来识破，不能靠连接失败。
    try:
        srv = AgentHTTPServer(("0.0.0.0", int(port)), Handler)
    except OSError as e:
        if getattr(e, "errno", None) in (48, 10048, 98, 10098) or \
                getattr(e, "winerror", None) in (10048, 10098):
            who = _port_owner_hint(port)
            raise OSError(
                10048,
                f"端口 {port} 已被占用{who}。"
                f"同一台机器只能开一个被控端 —— "
                f"请先关掉已开着的那个（或改一个端口）。") from None
        raise
    _SELF_ID = (f"{os.getpid()}-{id(srv) & 0xFFFF:x}-"
                f"{int(time.time() * 1000) % 1000000}")
    #⛔⛔⛔ 探测必须在 serve_forever 线程起来**之后**做。
    #   我第一版把探测放在返回前 —— 结果在完全空闲的端口上必然失败：
    #   socket 绑好了但没人 accept，连接被拒/超时，于是每个实例
    #   一起来就报「已被另一个被控端占用」。
    #   顺序错了，报错内容还长得特别像真的（10048 + 中文说明），
    #   比不报错更坏 —— 用户会去 kill 一个不存在的进程。
    #   所以这里拆成两步：bind 交给调用方，verify 必须在起线程之后调。
    return srv


def _verify_port_is_mine(port: int) -> None:
    """serve_forever 起来之后再确认端口归我，否则抛 OSError 说清原因。"""
    pr = _probe_self_instance(port)
    if pr.get("ok"):
        return
    who = _port_owner_hint(port) or pr.get("owner", "")
    raise OSError(
        10048,
        f"端口 {port} 已被本机上另一个被控端占用（{who}）。"
        f"同一台机器只能开一个被控端 —— 两个实例会互相抢占请求和"
        f"桌面采集（画面会卡死），而且你控制的会是先启动的那个。"
        f"请先关掉已开着的那个，或把端口改成一个没被占用的。")


def start_agent() -> "ThreadingHTTPServer":
    """启动全部后台线程 + HTTP 服务（在 daemon 线程里 serve_forever）。

    被 GUI 进程内调用，也可被 main() 调用。返回 server 对象，方便单测/热重启。
    """
    global ARGS, _STOP
    if ARGS is None:
        parse_args()
    _raise_timer_resolution()     # sleep(2ms) 真睡 2ms，不然帧率被系统时钟砍半
    _STOP.clear()          # 允许多次「停止→启动」：上一轮的循环会在下一拍自己退出
    _start_background()    # 采集/看门狗/注入/宏/手柄（与 restart_agent 同源）

    # 关键：HTTP 服务必须先起，再跑任何可能打印 / 初始化的逻辑 ——
    # 否则一旦后续 print 在非 UTF-8 控制台抛 UnicodeEncodeError，server 就永远起不来。
    # ⛔⛔⛔ 同机双开被控端：靠 bind 报错是**抓不住的**，必须主动探测。
    #   实测（tools/_dualrole_test.py）：ThreadingHTTPServer 的
    #   allow_reuse_address=1，Windows 上 SO_REUSEADDR 允许同端口重复绑定 ——
    #   第二个实例 bind **成功、不抛任何异常**，但 Windows 上先绑定者优先，
    #   于是所有请求都被先起的那个服务应答。
    #   症状极具误导性：第二个实例界面一切正常、控制按钮能点，
    #   但你控制的其实是先开的那个进程；两边同时采集又各抢一个 dxcam
    #   （项目已知：双采集器抢 Desktop Duplication，画面直接卡死）。
    #   「同一台机器同时开普通版 + 静默版」是很容易犯的用法，所以在这里
    #   bind 之后立刻探一次：能不能真的连上自己，且对端是不是我。
    srv = _bind_http_server(ARGS.port)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    # 必须在 serve_forever 起来之后再验端口归属（见 _verify_port_is_mine）
    try:
        _verify_port_is_mine(ARGS.port)
    except OSError:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        raise

    # 局域网发现：起在 HTTP 之后 —— 它失败也不该拖累主服务
    _start_discovery()

    # 防火墙入站自愈（2026-10-25 事故：新机器首次运行的安全弹窗被点掉 →
    # 入站 TCP/UDP 全丢 → agent 进程活着但主控端永远「连接中…」）。
    # 仅管理员时静默 delete+add；非提权（注册表开机自启就是）加不了，
    # 由面板状态行 / Quiet 托盘气泡负责可见提示（agent/fwrule.py）。
    # ⛔ 异步跑：netsh 要几百 ms，不卡服务起来；CW_NO_FW_RULE=1 可关（测试）。
    # ⛔ 双形态导入：打包/包上下文走 agent.fwrule，脚本直跑
    #    （python agent/agent.py）时只有裸 fwrule —— 只写一种必有一边
    #    ImportError 被 except 吞掉、规则悄悄不加（_local_mac 的教训）。
    try:
        try:
            from agent import fwrule as _fwrule
        except Exception:
            import fwrule as _fwrule
        _fwrule.ensure_fw_rules_async(ARGS.port)
    except Exception:
        pass

    return srv


def stop_agent() -> None:
    """停掉本轮后台循环并回收虚拟手柄（GUI「停止服务」用）。

    HTTP server 由调用方自己 shutdown；这里只负责让采集/看门狗线程退出，
    否则每点一次「启动服务」就多一条采集线程，两个 dxcam 采集器互相抢帧，
    画面反而越来越卡。
    """
    _STOP.set()
    _stop_discovery()
    try:
        if _cam is not None:
            _cam.stop()
    except Exception:
        pass
    if _padmod is not None:
        try:
            _padmod.shutdown()
        except Exception:
            pass


def restart_agent(argv=None) -> None:
    """热重启后台（采集/看门狗/虚拟手柄），**不动 HTTP server**。

    供 GUI「重启服务」按钮调用：主控端正通过 HTTP/TCP 连着这台机器时，
    重启配置（端口/画质/虚拟手柄开关等）不能把这条连接打断 —— 一断，
    纯远程场景下主控端就再也连不回来，只能到机器前手动恢复。

    所以这里只做「停后台 → 重解析配置 → 再起后台」，HTTP server 对象和
    它 accept 到的所有连接原样保留（监听 socket 不 close）。端口改动是
    例外：端口变了没法原地换绑，仍得走「停止服务→启动服务」的全量路径
    （on_restart 里会先判断端口是否变化，变了就回退到全量重启）。

    与 stop_agent() 的区别：stop_agent 只停不启动；这里停完立刻再起。
    与 start_agent() 的区别：start_agent 会重新 bind HTTP server（端口
    被占用时会报 10048）；这里明确跳过 bind，复用已存在的 server。
    """
    global _STOP
    stop_agent()                       # 停采集/看门狗/手柄（_STOP.set + 回收）
    if argv is not None:
        parse_args(argv)               # 用新配置覆盖 ARGS（含 no_pad/画质等）
    _start_background()                # 再起采集/看门狗/手柄，不碰 HTTP
    _start_discovery()                 # stop_agent 里停了 UDP 发现，这里恢复


def _start_background() -> None:
    """起采集/看门狗/注入/宏/手柄等后台（start_agent 与 restart_agent 共用）。

    ⛔ 同源铁律：start_agent 里这段原本内联，现抽出来 —— 起后台只此一处。
    """
    global _STOP, _ATEXIT_PAD, _padmod
    _raise_timer_resolution()     # sleep(2ms) 真睡 2ms，不然帧率被系统时钟砍半
    _STOP.clear()          # 允许多次「停止→启动」：上一轮的循环会在下一拍自己退出
    threading.Thread(target=_capture_loop, daemon=True).start()
    threading.Thread(target=_capture_watchdog, daemon=True).start()
    threading.Thread(target=_watchdog, daemon=True).start()
    _init_input_backend(getattr(ARGS, "inject_backend", None)
                        if ARGS is not None else None)
    _init_macro_backend(getattr(ARGS, "macro_backend", None)
                        if ARGS is not None else None)
    print(f"[input] 实时控制注入：{getattr(IN, 'name', '?')} —— {_input_note}",
          flush=True)
    print(f"[input] 宏回放注入：{macro_backend_name()}（选择={MACRO_MODE}）"
          f" —— {macro_backend_note()}", flush=True)
    ip = _lan_ip()
    print(f"ControlWall Agent 已启动")
    print(f"  本机屏幕: {_screen[0]}x{_screen[1]}")
    print(f"  局域网流: http://{ip}:{ARGS.port}/stream")
    print(f"  控制端在屏幕墙添加桌面源: desktop://{ip}:{ARGS.port}")
    print(f"  口令保护: {'已启用（控制端须带 token）' if ARGS.token else '未启用（局域网免验证）'}", flush=True)
    # 装驱动（vgamepad 自带 ViGEmBus 安装包，需管理员，装完要重启）
    if ARGS.install_vigembus:
        print(_install_vigembus(), flush=True)
        return
    # 本机宏热键（可选）：完全脱离主控，在被控端自己录/放
    if MACRO is not None and ARGS.macro_hotkey:
        parts = [s.strip() for s in ARGS.macro_hotkey.split(",")]
        rec = parts[0] if parts else ""
        play = parts[1] if len(parts) > 1 else ""
        print("  " + MACRO.bind_hotkeys(rec, play), flush=True)

    # 虚拟手柄：会话一开始就建好（早于游戏启动，游戏才认得到这块柄）
    if not ARGS.no_pad and _padmod is not None:
        _padmod.DEFAULT_HZ = max(1, ARGS.pad_hz)
        p = _padmod.get()
        if p:
            print(f"  虚拟手柄: 就绪（Xbox360 玩家 {p.player}，真实 XInput 槽位 {p._slot}，"
                  f"心跳 {ARGS.pad_hz}Hz）", flush=True)
            if p.player != 1:
                print(f"    [警告] 玩家号是 {p.player} 而不是 1：多数游戏只认玩家 1。"
                      f"已自动清理残留幽灵节点并尝试重连抢槽位 0；"
                      f"若仍不是玩家 1，说明槽位 0 被其他设备占着（UU/Steam 虚拟手柄、"
                      f"物理手柄），或 ViGEmBus 驱动内部有残留 —— 请先关掉占位设备，"
                      f"仍不行则重启本机再试", flush=True)
    # 退出时尽量回收虚拟手柄设备节点：避免残留节点导致下次启动被分配到玩家 2
    # （正常关窗口已由 closeEvent / main() 清理；这里兜底覆盖异常退出等路径）
    if _padmod is not None and not _ATEXIT_PAD:
        _ATEXIT_PAD = True
        try:
            atexit.register(lambda: _padmod.shutdown())
        except Exception:
            pass


def main() -> None:
    # 启动行报版本（tools/build.py 写入 version.py）：日志/截图里能对上
    # "哪台机器跑的哪个包"，排查跨机器问题时不用再猜 exe 新旧。
    try:
        from version import BUILD_ID
    except Exception:
        BUILD_ID = "unknown"
    print(f"[build] ControlWallHost {BUILD_ID}", flush=True)
    # 自更新收尾：替换成功重启后删掉旧 exe（.old）。删除失败无妨（下次再删）。
    if getattr(sys, "frozen", False):
        try:
            os.remove(os.path.abspath(sys.executable) + ".old")
        except OSError:
            pass
    parse_args()
    srv = start_agent()
    if srv is None:           # --install-vigembus 模式已执行完
        return
    try:
        while not _EXIT_REQ.is_set():    # /exit 置位后自然退出（见 _agent_exit_now）
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if _padmod is not None:
            _padmod.shutdown()      # 退干净，不留幽灵手柄


if __name__ == "__main__":
    main()
