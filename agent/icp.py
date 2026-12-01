# -*- coding: utf-8 -*-
"""Interception 内核过滤驱动注入后端（键鼠硬件级）。

与 SendInput 的本质区别，也是这个模块存在的全部理由：

  SendInput   —— 走用户态 API 进系统输入队列，事件带 LLMHF_INJECTED 标记，
                  任何用 Raw Input 的程序（多数游戏）都能一眼看出"这不是人打的"。
  Interception—— 事件在**内核过滤驱动层**产生，和真实 HID 设备走同一条路，
                  应用侧读 Raw Input 看到的就是普通硬件输入，没有注入标记。

⚠ 三条必须知道的现实约束（都是实测/查证来的，不是推测）：

1. **驱动需要管理员 + 重启**。未签名驱动在 Secure Boot 打开的机器上装不上
   （本机已确认 Secure Boot=关闭、HVCI=未启用，所以能装）。安装命令：
       install-interception.exe /install     → 提示 "You must reboot"
   重启前 `interception_create_context()` 仍返回 NULL —— 所以**驱动没生效时
   必须优雅降级**，绝不能让被控端因为缺驱动就起不来（那等于主机失联）。

2. **它支持真正的绝对定位**（2026-10-06 实测推翻原判断）。`flags` 里
   `INTERCEPTION_MOUSE_MOVE_ABSOLUTE(0x0001)` + x/y 用 0..65535 归一化覆盖
   **整个虚拟桌面**，7 个点（含四角）**落点误差全部 0 像素**，一次发送即到位。
   相对移动反而不靠谱：会被鼠标加速曲线放大（实测发 60 走 240 ≈ 4 倍）。
   → 所以"移到屏幕 0.9,0.9"直接用绝对定位，不要再写读回闭环那一套。

3. **inject 需要一个已打开的设备号**。`interception_send(ctx, device, ...)`
   的 device **拿不到也没关系**：设备号按设备类注册顺序分配，是稳定的固定小整数
   （键盘 1..10，鼠标 11 起），用标准号注入实测可用。枚举线程只作"用户真动了
   设备时拿真实号"的锦上添花，绝不是前置条件（原因见 _DeviceFinder 的注释）。

键名表（scancode set 1）必须覆盖 agent.py 的 _KEYMAP 全部键名，否则宏回放
遇到一个没映射的键就抛异常中断整个连招 —— 所以这里比 SendInput 的键名表
更全，并提供 pynput 同名别名。
"""
from __future__ import annotations

import ctypes
import threading
import time

# ---------------------------------------------------------------- 设备号
MAX_KEYBOARD = 10           # INTERCEPTION_MAX_KEYBOARD，头文件常量（lib 上没暴露）

# ---------------------------------------------------------------- scancode set 1
# 键名 -> (scancode, need_shift, e0)
# need_shift：上档字符（! @ # …）必须同时按 Shift，否则打出来是下档符号。
# e0：扩展键前缀（方向键/Insert/Delete/Home/End/PageUp/PageDown/右Ctrl/左右Win…）
_SC = {
    # ---- 字母
    "a": 0x1E, "b": 0x30, "c": 0x2E, "d": 0x20, "e": 0x12, "f": 0x21,
    "g": 0x22, "h": 0x23, "i": 0x17, "j": 0x24, "k": 0x25, "l": 0x26,
    "m": 0x32, "n": 0x31, "o": 0x18, "p": 0x19, "q": 0x10, "r": 0x13,
    "s": 0x1F, "t": 0x14, "u": 0x16, "v": 0x2F, "w": 0x11, "x": 0x2D,
    "y": 0x15, "z": 0x2C,
    # ---- 数字（上档符号在下面 _SHIFTED 里处理）
    "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05, "5": 0x06,
    "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A, "0": 0x0B,
    # ---- 主键区
    "enter": 0x1C, "return": 0x1C, "esc": 0x01, "escape": 0x01,
    "space": 0x39, "backspace": 0x0E, "tab": 0x0F, "capslock": 0x3A,
    # ---- 功能键
    "f1": 0x3B, "f2": 0x3C, "f3": 0x3D, "f4": 0x3E, "f5": 0x3F, "f6": 0x40,
    "f7": 0x41, "f8": 0x42, "f9": 0x43, "f10": 0x44, "f11": 0x57, "f12": 0x58,
    # ---- 修饰键（左/右分开，宏里混用要能分辨）
    "shift": 0x2A, "shift_l": 0x2A, "lshift": 0x2A,
    "shift_r": 0x36, "rshift": 0x36,
    "ctrl": 0x1D, "ctrl_l": 0x1D, "lctrl": 0x1D, "control": 0x1D,
    "ctrl_r": (0x1D, False, True), "rctrl": (0x1D, False, True),
    "alt": 0x38, "alt_l": 0x38, "lalt": 0x38, "altgr": (0x38, False, True),
    "alt_r": (0x38, False, True), "ralt": (0x38, False, True),
    # ---- 导航（全部 E0）
    "up": (0x48, False, True), "down": (0x50, False, True),
    "left": (0x4B, False, True), "right": (0x4D, False, True),
    "insert": (0x52, False, True), "delete": (0x53, False, True), "del": (0x53, False, True),
    "home": (0x47, False, True), "end": (0x4F, False, True),
    "pageup": (0x49, False, True), "page_down": (0x51, False, True),
    "pagedown": (0x51, False, True), "page_up": (0x49, False, True),
    # ---- Win / 菜单 / 打印键
    "win": (0x5B, False, True), "cmd": (0x5B, False, True), "super": (0x5B, False, True),
    "meta": (0x5B, False, True), "win_l": (0x5B, False, True), "lwin": (0x5B, False, True),
    "win_r": (0x5C, False, True), "rwin": (0x5C, False, True), "rmeta": (0x5C, False, True),
    "menu": (0x5D, False, True), "apps": (0x5D, False, True), "appskey": (0x5D, False, True),
    "printscreen": (0x37, False, True), "prtsc": (0x37, False, True),
    # ---- 数字小键盘（宏里常有，写全省得踩坑）
    "num0": 0x52, "num1": 0x4F, "num2": 0x50, "num3": 0x51, "num4": 0x4B,
    "num5": 0x4C, "num6": 0x4D, "num7": 0x47, "num8": 0x48, "num9": 0x49,
    "numadd": 0x4E, "numsub": 0x4A, "nummul": 0x37, "numdiv": 0x35,
    "numdec": 0x53, "enter_kp": (0x1C, False, True),
    # ---- 媒体键（E0 + 不可打印键码）
    "media_vol_up": (0x90, False, True), "media_vol_down": (0xAE, False, True),
    "media_play": (0xB3, False, True), "media_play_pause": (0xB3, False, True),
    "media_next": (0xB0, False, True), "media_prev": (0xB1, False, True),
    "media_previous": (0xB1, False, True),
}

# 上档字符 -> (下档键名, 是否需要 Shift)。和 agent.py 的 _SHIFTED 同源，
# 但给出键名而非字符，便于直接查 _SC。
_SHIFTED = {
    "~": ("`", True), "!": ("1", True), "@": ("2", True), "#": ("3", True),
    "$": ("4", True), "%": ("5", True), "^": ("6", True), "&": ("7", True),
    "*": ("8", True), "(": ("9", True), ")": ("0", True),
    "_": ("-", True), "+": ("=", True), "{": ("[", True), "}": ("]", True),
    "|": ("\\", True), ":": (";", True), "\"": ("'", True),
    "<": (",", True), ">": (".", True), "?": ("/", True),
}
# 反引号/减号/等号/方括号等直接键
for _p in ("-", "=", "[", "]", "\\", ";", "'", ",", ".", "/", "`"):
    _SC.setdefault(_p, ord(_p.upper()) if False else {
        "-": 0x0C, "=": 0x0D, "[": 0x1A, "]": 0x1B, "\\": 0x2B,
        ";": 0x27, "'": 0x28, ",": 0x33, ".": 0x34, "/": 0x35, "`": 0x29,
    }[_p])

_MB = {   # 鼠标键名 -> (DOWN 状态, UP 状态)
    "left": (0x001, 0x002),
    "right": (0x004, 0x008),
    "middle": (0x010, 0x020),
    "x1": (0x040, 0x080), "back": (0x040, 0x080),
    "x2": (0x100, 0x200), "forward": (0x100, 0x200),
}

_u32 = ctypes.WinDLL("user32", use_last_error=True)

# ---- Interception 鼠标 stroke 常量（实测确认，勿凭头文件想当然）----
_MOUSE_RELATIVE = 0x0000        # flags: 0=RELATIVE
_MOUSE_ABSOLUTE = 0x0001        # flags: 1=ABSOLUTE（0..65535 归一化虚拟桌面）
_MOUSE_WHEEL = 0x0400
_MOUSE_HWHEEL = 0x0800
_ABS_MAX = 65535

# 所有被 destroy 过的 context 地址（用于检测地址复用，见 _InjectCtx.get）。
_destroyed_ctx_addrs = set()

# driver_ready 的短 TTL 缓存：(结果, 时间戳)。驱动状态不会毫秒级变化，
# 而 GUI 每 1.2s 就问一次 —— 不缓存等于每秒泄漏一个内核句柄。
_READY_TTL = 1.0
_ready_cache = (False, 0.0)


def _handle_addr(ctx):
    """cffi 的 void* 句柄取真实地址（返回 int；失败返回 None）。

    ⚠️ ctypes.cast 对 cffi 句柄**不可用**（TypeError: _CDataBase cannot be
    interpreted as ctypes.c_void_p），int() 也不行（不支持 void*）。
    唯一稳的办法是 `ffi.cast("size_t", ctx)`。
    踩过的坑：用 ctypes 取址会得到 None/0，于是"两个句柄相等"恒为真 ——
    防重逻辑变成永远命中、或者永远不命中，反正都不对。
    """
    if ctx is None:
        return None
    try:
        return int(_ffi.cast("size_t", ctx))
    except Exception:
        return None


# 所有被 destroy 过的 context 地址（用于检测驱动复用地址，见 _InjectCtx.get）。
# ⚠️ 必须是**集合**而不是"最近一个"：枚举线程与注入线程各建各的 context，
#    谁先退出谁 destroy，撞上的可能是**更早**那个的地址。
_destroyed_ctx_addrs = set()


def _remember_destroyed(ctx) -> None:
    a = _handle_addr(ctx)
    if a:
        _destroyed_ctx_addrs.add(a)
        # 只留最近 64 个，防无限增长（地址空间有限，复用只可能撞最近的）
        if len(_destroyed_ctx_addrs) > 64:
            for k in list(_destroyed_ctx_addrs)[:-64]:
                _destroyed_ctx_addrs.discard(k)


def _is_destroyed_addr(ctx) -> bool:
    a = _handle_addr(ctx)
    return a is not None and a in _destroyed_ctx_addrs


def _same_handle(a, b) -> bool:
    """两个 context 句柄是否指向同一地址。"""
    if a is None or b is None:
        return False
    try:
        return a == b              # cffi 同地址句柄可直接比较
    except Exception:
        pass
    aa, ba = _handle_addr(a), _handle_addr(b)
    return aa is not None and aa == ba

# 绝对坐标的归一化基准：整个虚拟桌面（多显示器时含负偏移）
def _virtual_screen():
    """返回 (x0, y0, w, h)：虚拟桌面原点与尺寸。失败退化为主屏。"""
    try:
        SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
        SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
        x0 = _u32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        y0 = _u32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        w = _u32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        h = _u32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        if w > 0 and h > 0:
            return x0, y0, w, h
    except Exception:
        pass
    return 0, 0, 1920, 1080


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _cursor_pos() -> tuple:
    p = _POINT()
    if _u32.GetCursorPos(ctypes.byref(p)):
        return int(p.x), int(p.y)
    return 0, 0


def _screen_size() -> tuple:
    try:
        return _u32.GetSystemMetrics(0), _u32.GetSystemMetrics(1)   # SM_CXSCREEN / SM_CYSCREEN
    except Exception:
        return 1920, 1080


def _norm_to_sc(n: float, extent: int) -> int:
    """归一化 0..1 -> 像素。用 round 而不是 int(v*extent)：后者最大偏 extent-1 像素。"""
    n = 0.0 if n < 0 else (1.0 if n > 1 else float(n))
    return int(round(n * (extent - 1)))


def resolve_scancode(key: str) -> tuple:
    """键名 -> (scancode, need_shift, e0_prefix)。找不到抛 KeyError。"""
    k = str(key)
    if len(k) == 1:
        if k in _SHIFTED:
            base, sh = _SHIFTED[k]
            v = _SC[base]
        elif k.isupper():
            v = _SC[k.lower()]
            sh = True
        else:
            v = _SC[k]
            sh = False
    else:
        v = _SC.get(k.lower())
        sh = False
        if v is None:
            raise KeyError(key)
    if isinstance(v, tuple):
        code, need, e0 = v
        return code, need or sh, e0
    return v, sh, False


# ---------------------------------------------------------------- 驱动封装
_lib = None
_ffi = None
_load_err = ""


def _load():
    """加载 interception 包。失败返回 False，原因写 _load_err。"""
    global _lib, _ffi, _load_err
    if _lib is not None:
        return True
    try:
        from interception import ffi as _f, lib as _l
        _ffi, _lib = _f, _l
        return True
    except Exception as e:                     # pragma: no cover
        _load_err = f"interception 包不可用：{e}"
        return False


def driver_ready() -> bool:
    """驱动是否已加载（不抛异常）。装了包但没重启 -> False。

    ⛔⛔ 这里原先 create 了 context 之后**直接 return，从不 destroy** ——
    一个内核句柄的纯泄漏。而这个函数被调用的频率很高：make_backend、
    driver_status、GUI 每 1.2s 刷一次的可用性标注、set_macro_mode…。

    后果不是"慢慢变卡"这么温和：句柄耗尽后驱动开始**复用刚释放的地址**，
    于是别处（枚举线程 / 注入线程）create 出来的 context 会拿到一个
    已被销毁的地址 —— send 正常返回、零报错，事件却被驱动丢弃，
    光标一动不动。曾为此误判成"宏没注入"，真因是句柄悬空。

    → 现在建完立刻 destroy，并记入已释放地址集合。
    → 再加一个短 TTL 缓存：1 秒内重复问直接复用结论（驱动状态不会
       毫秒级变化，而 GUI 每次刷新都问一遍）。
    """
    global _load_err, _ready_cache
    if not _load():
        return False
    now = time.time()
    if _ready_cache[1] and (now - _ready_cache[1]) < _READY_TTL:
        return _ready_cache[0]
    try:
        ctx = _lib.interception_create_context()
        if not ctx:
            # ⛔ 别在这里清 _load_err：make_backend() 可能"驱动就绪但设备枚举失败"，
            #    提前清掉就会报成"驱动已就绪"——实测踩过（未生效时文案自相矛盾）。
            _load_err = "Interception 驱动未加载（装了驱动包但还没重启？）"
            _ready_cache = (False, now)
            return False
        try:
            _lib.interception_destroy_context(ctx)
            _remember_destroyed(ctx)
        except Exception:
            pass
        _ready_cache = (True, now)
        return True
    except Exception as e:                     # pragma: no cover
        _load_err = f"驱动调用失败：{e}"
        _ready_cache = (False, now)
        return False


def driver_status() -> dict:
    """给 GUI/诊断用的一行状态。"""
    ok = driver_ready()
    return {"ready": ok, "detail": "驱动已就绪" if ok else (_load_err or "不可用")}


class _DeviceFinder(threading.Thread):
    """后台收集键/鼠设备号（**仅作校正**，不是设备号的唯一来源）。

    ⛔⛔ 曾经把"枚举到设备"当作注入的前置条件，结果驱动明明生效了宏却一直
    降级到 SendInput。实测根因（Windows 10 22H2 / build 19045）：

      interception_wait 只能等到**真实硬件**产生的事件。而 SendInput /
      pynput 注入的输入是在 win32k 层直接进 class driver 的 service
      callback，**绕过 class upper filter** —— 所以拿程序注入当"物理输入"
      去喂 wait，永远等不到（实测 5 组配置、含 30 次鼠标移动 + 12 次按键，
      收到 0 个事件；同一时刻 SendInput 确实生效：光标 +216px）。

      静止桌面上没有硬件事件 -> kb/mouse 列表恒空 -> make_backend 判定
      "未枚举到设备" -> 永久降级。**这是设计错误，不是环境问题。**

    正确做法（实测 dev=11/12/13 相对移动都能推动真实光标 +94~+122px）：
      设备号按设备类注册顺序分配，是稳定的固定小整数 ——
      键盘 1..MAX_KEYBOARD，鼠标 MAX_KEYBOARD+1 起。直接用标准号注入，
      这个线程继续跑着：一旦用户真的动鼠标/敲键盘，拿到真实枚举值就用它，
      相当于免费的正确性校验与多设备支持。

    ⚠️⚠️ **枚举线程必须能重建，且失败不许泄漏 context**（2026-10-06 实测）：
      `threading.Thread` 的实例**只能 start() 一次**。这个类原先是模块级
      单例，于是「切一次通道」（close → 再 make_backend）就撞上：

        close()            -> stop()，线程退出并 destroy 自己的 ctx
        make_backend()     -> start_if_needed() -> self.start()
                           -> RuntimeError: threads can only be started once
      异常被 `except Exception` 吞掉，只留下一枚**泄漏的 context**
      （`_ctx` 已被覆盖，新值没人 destroy），枚举线程则永远起不来。

      最阴的后果（实测踩到）：驱动刚释放的地址会被下一次 create 复用，
      于是 `_INJECT` 惰性建出来的 context **恰好等于**枚举线程已销毁的
      那个 —— `interception_send` 照常返回，事件却被驱动丢掉：
      光标一动不动，**全程零报错**。曾为此误判"宏没注入"，实际是句柄悬空。

      现在：每次需要时**新建**一个 _DeviceFinder 实例（旧的不复用）；
      start 失败时把刚建的 ctx 立刻销毁，不泄漏。
    """

    daemon = True

    def __init__(self):
        super().__init__(name="icp-devices")
        self.kb: list = []
        self.mouse: list = []
        self._ctx = None
        self._stop = threading.Event()
        # ⚠️⚠️ 名字必须避开 `_started` —— threading.Thread 内部**已经**有一个
        #    同名属性 `_started`，而且它是 threading.Event。给它赋 True 会让
        #    父类的 is_alive() 变成 `True.is_set()` -> AttributeError，
        #    整个后端直接建不起来（实测踩过：'bool' object has no attribute
        #    'is_set'）。改用 _ever_started。
        self._ever_started = False       # Thread 只能 start 一次，记住

    def start_if_needed(self) -> bool:
        if not driver_ready():
            return False
        if self.is_alive():
            return True
        if self._ever_started:               # ⛔ 二次 start 会抛 RuntimeError
            return False
        ctx = None
        try:
            ctx = _lib.interception_create_context()
            if not ctx:
                return False
            _lib.interception_set_filter(ctx, _lib.interception_is_keyboard,
                                         _lib.INTERCEPTION_FILTER_KEY_ALL)
            _lib.interception_set_filter(ctx, _lib.interception_is_mouse,
                                         _lib.INTERCEPTION_FILTER_MOUSE_ALL)
            self._ctx = ctx
            self._stop.clear()
            self._ever_started = True
            self.start()
            return True
        except Exception as e:                 # pragma: no cover
            _load_err = f"设备枚举失败：{e}"
            # ⛔ 失败必须把刚建的 context 销毁掉。漏掉就是内核句柄泄漏，
            #    而泄漏地址会被后续 create 复用 -> 变成"注入静默失效"。
            if ctx:
                try:
                    _lib.interception_destroy_context(ctx)
                except Exception:
                    pass
                if self._ctx is not None:
                    self._ctx = None
            return False

    def run(self):
        ctx = self._ctx
        kb_stroke = _ffi.new("InterceptionKeyStroke *")
        ms_stroke = _ffi.new("InterceptionMouseStroke *")
        while not self._stop.is_set():
            try:
                dev = _lib.interception_wait_with_timeout(ctx, 200)
            except Exception:
                break
            if not dev:
                continue
            try:
                # ⛔ 用 int(dev) 而不是直接比较：dev 是 cdata 指针，与 int
                #    混算的行为依赖 cffi 版本，别在热路径上赌它。
                d = int(dev)
                if 0 < d <= MAX_KEYBOARD:
                    if d not in self.kb:
                        self.kb.append(d)
                    _lib.interception_receive(ctx, dev, kb_stroke, 1)
                elif d > MAX_KEYBOARD:
                    if d not in self.mouse:
                        self.mouse.append(d)
                    _lib.interception_receive(ctx, dev, ms_stroke, 1)
            except Exception:
                pass
        try:
            if ctx:
                _lib.interception_destroy_context(ctx)
                # 记下来：驱动会把这个地址原样复用给下一次 create，
                # _InjectCtx.get() 靠它避开"申请到已销毁句柄"这个坑。
                _remember_destroyed(ctx)
        except Exception:
            pass

    def stop(self):
        # ⚠️ 只置标志，**不 destroy ctx** —— run() 退出时自己会 destroy。
        # 在这里 destroy 会与仍在 wait 的线程抢同一个句柄。
        self._stop.set()


# 实测可用的标准设备号（见上面类注释）。枚举到真实值时优先用它。
STD_KB_DEVICE = 1
STD_MOUSE_DEVICE = MAX_KEYBOARD + 1        # = 11


# 设备枚举线程默认**关闭**。它会把驱动仅有的 ~3 个 context 槽位占掉一个，
# 导致注入主链路静默失效（详见 _FinderHolder.start_if_needed 的实测记录）。
# 设备号已有标准号兜底，枚举只是锦上添花 —— 需要时用 enable_finder() 开。
ENABLE_FINDER = False


class _FinderHolder:
    """枚举线程的持有者：**每次需要时新建** _DeviceFinder，不复用旧实例。

    ⛔ 为什么不能是模块级单例：Thread 实例只能 start() 一次（实测
       RuntimeError: threads can only be started once）。而"切一次注入通道"
       必然是 close(旧) → make_backend(新)，单例必然撞上二次 start。
    """

    def __init__(self):
        self.finder = None

    @property
    def kb(self) -> list:
        return self.finder.kb if self.finder else []

    @property
    def mouse(self) -> list:
        return self.finder.mouse if self.finder else []

    def enable_finder(self) -> bool:
        """显式开启设备枚举（默认关，理由见 ENABLE_FINDER）。"""
        global ENABLE_FINDER
        ENABLE_FINDER = True
        return self.start_if_needed()

    def start_if_needed(self) -> bool:
        """启动枚举线程。**默认不启动** —— 见 ENABLE_FINDER 的说明。

        ⛔⛔ 实测（本项目最隐蔽的一个坑）：只要这个线程活着，注入就失灵。
          二分定位过程：
            finder 存活时注入        -> 正常
            stop_and_wait 之后注入   -> 正常（连发 4 次都对）
            一 start_if_needed()     -> 立刻失效，且**永久**失效
          原因：驱动只有约 3 个 context 槽位，create 总是复用同一批地址
          （连续 10 次 create，命中"已释放地址集合"10/10）。枚举线程一
          建 context 就把注入那一格抢走，`interception_send` 仍返回成功、
          零报错，但事件被驱动丢弃 —— 光标一动不动。

          而枚举线程本身**可有可无**：设备号已有实测可靠的标准号兜底
          （键盘 1 / 鼠标 11，见 STD_*），枚举只是在用户真的动鼠标时
          多一份"真实设备号"信息。为了一个可有可无的增益，赔上注入主链路
          不可接受 → 默认关闭，需要时用 enable_finder() 显式开。
        """
        if not ENABLE_FINDER:
            return False
        if self.finder is not None and self.finder.is_alive():
            return True
        f = _DeviceFinder()
        if not f.start_if_needed():
            return False
        self.finder = f           # 只有真起来了才替换，失败不留残骸
        return True

    def stop(self):
        if self.finder is not None:
            self.finder.stop()

    def stop_and_wait(self, timeout: float = 1.0) -> bool:
        """停枚举线程并**等它真的退出**（返回是否已退出）。

        ⛔⛔ 必须等：驱动只有约 3 个 context 槽位，create 总复用同一批地址。
        枚举线程的 destroy 是**异步**发生的 —— stop() 只是置标志，它要到
        下一次 wait_with_timeout(200ms) 超时后才 destroy。
        若不等，迟到的 destroy 可能落在注入刚申请到的同一个地址上，
        注入句柄变悬空：send 正常返回、零报错，事件全被丢弃。
        """
        f = self.finder
        if f is None:
            return True
        f.stop()
        if f.is_alive():
            f.join(timeout)
        alive = f.is_alive()
        if not alive:
            self.finder = None
        return not alive


_FINDER = _FinderHolder()


class _InjectCtx:
    """注入专用的 context。

    ⛔⛔ 不能复用 _FINDER 的 ctx：枚举线程的 run() 退出时会 destroy_context，
    一旦它意外结束（驱动卸载、线程被 stop），**所有注入会静默失败** ——
    send 仍返回 1，但一个键都发不出去，且不报任何错。
    注入是主链路，必须自己持有 context，且惰性重建。
    """

    def __init__(self):
        self._ctx = None

    def get(self):
        if self._ctx:
            return self._ctx
        try:
            ctx = _lib.interception_create_context()
            if not ctx:
                return None
            _lib.interception_set_filter(ctx, _lib.interception_is_keyboard,
                                         _lib.INTERCEPTION_FILTER_KEY_ALL)
            _lib.interception_set_filter(ctx, _lib.interception_is_mouse,
                                         _lib.INTERCEPTION_FILTER_MOUSE_ALL)
            self._ctx = ctx
        except Exception as e:                 # pragma: no cover
            _load_err = f"注入 context 创建失败：{e}"
            self._ctx = None
        return self._ctx

    def close(self):
        ctx, self._ctx = self._ctx, None
        if ctx:
            try:
                _lib.interception_destroy_context(ctx)
                _remember_destroyed(ctx)
            except Exception:
                pass


_INJECT = _InjectCtx()


def _resolve_device(want_mouse: bool):
    """取一个可用的设备号。

    顺序：真实枚举值（多设备时取第一个）→ 标准号兜底。
    ⛔ 绝不返回 None —— 实测标准号一定可注入，返回 None 等于把整条宏链
       静默掐断，那正是这次踩的坑。
    """
    lst = _FINDER.mouse if want_mouse else _FINDER.kb
    if lst:
        return lst[0]
    return STD_MOUSE_DEVICE if want_mouse else STD_KB_DEVICE


class InterceptionBackend:
    """与 SendInputBackend 同接口的 Interception 实现。"""

    name = "interception"
    note = "Interception（内核过滤驱动，无注入标记；需管理员+重启）"

    def __init__(self):
        self._lock = threading.RLock()
        self._kb_down: set = set()
        self._mb_down: set = set()
        self._stroke_k = _ffi.new("InterceptionKeyStroke *") if _ffi else None
        self._stroke_m = _ffi.new("InterceptionMouseStroke *") if _ffi else None
        self._closed = False
        # Shift 单独记账。⛔⛔ 之前 Shift 混在 _kb_down 里，而 _kb_down 存的是
        # (code, e0) 元组 —— 于是"判断还有没有键按着"永远看不到那个字符串
        # "shift"，release_all 的兜底又先 clear() 再 in（恒为假），
        # 结果是：宏里打任意上档字符（! @ A …）之后 **Shift 永久按住**，
        # 后面所有输入全变成上档。实测判据见 tools/_icp_shift_test.py。
        self._shift_held = False

    # ------------------------------------------------ 低层发送
    def _dev(self, want_mouse: bool):
        return _resolve_device(want_mouse)

    def _send_key(self, code: int, down: bool, e0: bool) -> bool:
        ctx = _INJECT.get()
        if not ctx:
            return False
        dev = self._dev(False)
        if dev is None:
            return False
        st = 0x01 if not down else 0x00          # KEY_DOWN=0 / KEY_UP=1
        if e0:
            st |= 0x02                          # INTERCEPTION_KEY_E0
        self._stroke_k.code = code
        self._stroke_k.state = st
        self._stroke_k.information = 0
        _lib.interception_send(ctx, dev, self._stroke_k, 1)
        return True

    def _send_mouse_raw(self, flags: int = 0, x: int = 0, y: int = 0,
                        rolling: int = 0, state: int = 0) -> bool:
        """发一个鼠标 stroke（flags = 移动模式/滚轮位，state = 按键位）。

        ⛔ 语义实测（tools/_icp_mouse_semantics.py，6 组组合逐一验证）：
           · `state` = **按键位**（0x0001 左键按下 / 0x0002 左键抬起 / …）
           · `flags` = **移动模式与滚轮**（0x0001=MOVE_ABSOLUTE、
             0x0400=WHEEL、0x0800=HWHEEL）
           · `rolling` = 滚轮格数，一格 = 120
        之前把 state 当"移动模式"、flags 固定 0，等于**永远在发 RELATIVE
        却把按键状态写进了移动字段** —— 鼠标键与滚轮功能形同虚设。
        """
        ctx = _INJECT.get()
        if not ctx:
            return False
        dev = self._dev(True)
        if dev is None:
            return False
        self._stroke_m.state = state
        self._stroke_m.flags = flags
        self._stroke_m.rolling = rolling
        self._stroke_m.x = x
        self._stroke_m.y = y
        self._stroke_m.information = 0
        _lib.interception_send(ctx, dev, self._stroke_m, 1)
        return True

    def _send_mouse(self, state: int = 0, x: int = 0, y: int = 0,
                    rolling: int = 0) -> bool:
        """相对移动 + 可选按键（state）。等价 raw(RELATIVE, state=state)。"""
        return self._send_mouse_raw(_MOUSE_RELATIVE, x=x, y=y,
                                    rolling=rolling, state=state)

    # ------------------------------------------------ 对外接口
    def move_abs(self, x: float, y: float) -> None:
        """归一化 -> 像素目标点。

        ⛔⛔ 重大修正：Interception **支持真正的绝对定位**，之前误以为只能
        相对移动，于是写了一套「读回位置 + 闭环逼近」的方案，结果全错：

          实测（Windows 10 22H2，本机 1920x1080）：
            flags=INTERCEPTION_MOUSE_MOVE_ABSOLUTE(0x0001)，
            x/y 用 0..65535 归一化覆盖**整个虚拟桌面**
              目标 (0,0)      -> 落点 (0,0)      误差 0
              目标 (1919,1079)-> 落点 (1919,1079)误差 0
              目标 (960,540)  -> 落点 (960,540)  误差 0
              共 7 个点（含四角）**最大误差 0 像素**
            而闭环相对移动同一批点最大误差 15 像素，且会因鼠标加速曲线
            （实测发 60 走 240 ≈ 4 倍）把光标推到 (0,0)。

        所以：一次发送即到位，不需要读回、不需要迭代、也不受用户鼠标
        灵敏度/加速设置影响。这既更准又快一个数量级。
        """
        vx0, vy0, vw, vh = _virtual_screen()
        # 归一化 0..1 -> 主屏像素（用主屏尺寸，与 _screen_size 保持一致）
        sw, sh = _screen_size()
        px = _norm_to_sc(x, sw)
        py = _norm_to_sc(y, sh)
        # 主屏像素 -> 虚拟桌面像素 -> 0..65535
        ax = int(round((px + vx0) * _ABS_MAX / max(1, vw - 1)))
        ay = int(round((py + vy0) * _ABS_MAX / max(1, vh - 1)))
        # ⛔⛔ 边界坑（实测扫描 0..8 与 65520..65535 得到）：
        #    发送 (0,0) 会被驱动**当无效包丢弃** —— 光标完全不动，稳定停在
        #    上一次的位置。而 (1,0)/(0,1) 一切正常，65535 侧也没问题。
        #    症状极具迷惑性：其余 7 个测试点误差全是 0px，只有目标 (0,0)
        #    差出"上一次落点"的距离，看起来像随机误差，实际是"这一包丢了"。
        #    修法：任一轴为 0 就抬到 1。1/65535 归一化 = 0.03 像素，
        #    肉眼与取整都无差别。
        if ax == 0:
            ax = 1
        if ay == 0:
            ay = 1
        self._send_mouse_raw(_MOUSE_ABSOLUTE, x=ax, y=ay)

    def hotkey(self, keys) -> None:
        """一组键同时按下（与 SendInputBackend 同接口）。"""
        names = [str(k) for k in keys][:6]
        for k in names:
            self.key_down(k)
            time.sleep(0.012)
        for k in reversed(names):
            self.key_up(k)
            time.sleep(0.012)

    def mouse_down(self, name: str) -> None:
        s = _MB.get(str(name).lower())
        if s:
            self._send_mouse(s[0])
            self._mb_down.add(str(name).lower())

    def mouse_up(self, name: str) -> None:
        n = str(name).lower()
        s = _MB.get(n)
        if s:
            self._send_mouse(s[1])
            self._mb_down.discard(n)

    def wheel(self, dy: int = 0, dx: int = 0) -> None:
        # Interception 用 rolling 表示滚轮格数，一格 = 120。
        # ⚠ 滚轮标志在 flags 里，不在 state 里（实测确认的语义）。
        # 这里需要绕过 _send_mouse 的固定 flags，直接构造 stroke。
        if dx:
            self._send_mouse_raw(_MOUSE_HWHEEL, rolling=int(dx) * 120)
        if dy:
            self._send_mouse_raw(_MOUSE_WHEEL, rolling=int(dy) * 120)

    def key_down(self, name: str) -> None:
        code, shift, e0 = resolve_scancode(name)
        if shift and not self._shift_held:
            self._send_key(0x2A, True, False)     # 左 Shift
            self._shift_held = True
        if self._send_key(code, True, e0):
            self._kb_down.add((code, e0))

    def key_up(self, name: str) -> None:
        code, _shift, e0 = resolve_scancode(name)
        self._send_key(code, False, e0)
        self._kb_down.discard((code, e0))
        # 上档键抬起时**必须把 Shift 一起松开**，否则 Shift 会一直按住 ——
        # 症状是宏跑完之后本机键盘"卡在上档"，此后手动打字全是 ! @ A。
        # 这里不能看 _kb_down 还有没有键：Shift 是为"这一次 key_down"加的，
        # 配对的 key_up 就该无条件回收（真要按住 Shift 打字请用 hotkey）。
        if _shift:
            self._send_key(0x2A, False, False)
            self._shift_held = False

    def type_text(self, text: str) -> None:
        for ch in str(text):
            if ch == "\n":
                self.key_down("enter"); self.key_up("enter")
                continue
            if ch == "\t":
                self.key_down("tab"); self.key_up("tab")
                continue
            try:
                self.key_down(ch)
                self.key_up(ch)
            except KeyError:
                pass            # 中文等无对应 scancode 的字符直接跳过
            finally:
                # 双保险：任何异常路径都不能把 Shift 留下
                if self._shift_held:
                    self._send_key(0x2A, False, False)
                    self._shift_held = False

    def release_all(self) -> None:
        """把本后端按住的全部键/钮松开（杜绝宏中途停止造成卡键）。"""
        for name in list(self._mb_down):
            self.mouse_up(name)
        for code, e0 in list(self._kb_down):
            self._send_key(code, False, e0)
        self._kb_down.clear()
        # ⛔ 顺序很重要：先按 _shift_held 判断再清标志。
        #    原来写成 clear() 之后 `if "shift" in self._kb_down` ——
        #    而 _kb_down 装的是 (code, e0) 元组、且已被清空，
        #    条件恒为 False，这段兜底是**死代码**，Shift 永远漏掉。
        if self._shift_held:
            self._send_key(0x2A, False, False)
        self._shift_held = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.release_all()
        except Exception:
            pass
        # ⚠️ 顺序：先停枚举并**等它退出**，最后才关注入 context。
        #    反过来的话，枚举线程迟到的 destroy 会落在注入刚拿到的地址上，
        #    句柄悬空 -> send 正常返回但事件全被驱动丢弃（零报错）。
        #    详见 make_backend 的注释。
        _FINDER.stop_and_wait()
        # 注入 context 是独立持有的，必须自己关（枚举线程只管它自己那个）
        _INJECT.close()


def make_backend():
    """探测通过就返回 Interception 后端，否则 None（调用方降级到 SendInput）。

    ⛔⛔ 这里曾经有一处会导致**驱动明明生效、宏却一直走 SendInput** 的逻辑：
    等 1.5 秒去枚举设备，枚举不到就 return None。而枚举只能等真实硬件事件
    （SendInput 绕过 upper filter，实测永远等不到），静止桌面上必然枚举失败。
    → 现在只判驱动本身，设备号由 _resolve_device() 用实测标准号兜底。

    ⚠️⚠️ 顺序有讲究：**先停枚举线程并等它真的退出，再让注入建 context**。
    实测驱动只有约 3 个 context 槽位，且 create 总会复用同一批地址
    （连续 10 次 create，地址命中"已释放集合"10/10）。
    如果枚举线程还活着、稍后才 destroy 它的 context，那么这个迟到的
    destroy 很可能落在**注入刚拿到手**的同一个地址上 —— 注入句柄变悬空：
    `interception_send` 照常返回、零报错，事件却被驱动全部丢弃，
    光标一动不动。这个故障极难定位，因为一切"看起来都正常"。
    """
    global _load_err
    if not _load():
        return None
    if not driver_ready():
        return None
    try:
        b = InterceptionBackend()
        # 先停旧的枚举线程（同步等待退出），确保不会再来迟到的 destroy
        _FINDER.stop_and_wait()
        # 后台枚举继续跑：用户真动鼠标/敲键盘时能拿到真实设备号，
        # 既是多设备支持也是对标准号的一次真实校验。失败也不影响注入。
        _FINDER.start_if_needed()
        _load_err = ""
        return b
    except Exception as e:                     # pragma: no cover
        _load_err = f"后端初始化失败：{e}"
        return None


if __name__ == "__main__":
    ok = driver_ready()
    print("driver_ready:", ok, "|", _load_err or "-")
    b = make_backend()
    if b is None:
        print("make_backend -> None（会降级到 SendInput）")
        raise SystemExit(0)
    print("kb devices:", _FINDER.kb, "mouse devices:", _FINDER.mouse)
    print("move_abs(0.5,0.5):", end=" ")
    b.move_abs(0.5, 0.5)
    print("cursor =", _cursor_pos())
    b.key_down("a"); b.key_up("a")
    print("键 a 已发一次")
    b.release_all()
    b.close()