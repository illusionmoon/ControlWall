# -*- coding: utf-8 -*-
"""虚拟手柄（ViGEm / Xbox360）—— 让被控机"插着一块手柄"。

为什么必须做成独立模块 + 为什么必须心跳
----------------------------------------
这块代码的能力来自 LanRemote 的 `host/gamepad_sink.py`（vgamepad + ViGEmBus），
移植时保留了它三条用血换来的结论（它的开发日志里都是实锤）：

1. **必须有恒定心跳重写状态**（默认 125Hz）。
   否则表现为"Steam/游戏认得到手柄，但游戏完全没反应"——驱动报告只在 update()
   时提交，长时间不提交驱动会认为设备静止/掉线。
   ⛔ 别做"只在变化时写"的优化：按住不放的场景下差值优化必翻车。
2. **摇杆真 API 是 `left_joystick_float(x_value_float=, y_value_float=)`**
   （右同理 right_joystick_float）。不存在 `left_stick/right_stick`；
   写错会被 try/except 吞掉半个月，表现为"摇杆从来就是坏的"。
3. **销毁必须显式 remove/free，不能靠 GC**。vgamepad 只在 `__del__` 里删设备，
   而震动回调持有 self 引用 → 引用环 → 永不回收 → joy.cpl 里留"幽灵手柄"。
   这里：先摘回调断环 → 归零 → 显式 vigem_target_remove + vigem_target_free
   → 指针置 None（__`__del__` 会二次 free 导致进程硬崩__）。

另外补了一条它们没有的：**摇杆/按键卡住看门狗**。
手柄的"按键劫持"比键鼠更狠——摇杆推满不回中，被控机上的角色会一直跑下去。
控制端失声超过 PAD_IDLE 秒 → 自动回中（控制端活着时会周期性重发状态续命）。
"""
from __future__ import annotations

import ctypes
import gc
import threading
import time
from typing import Any, Dict, Optional

DEFAULT_HZ = 125          # LanRemote 实测：125Hz 足够保活且省 CPU（250 无必要）
PAD_IDLE = 10.0           # 控制端失声多久后自动回中（防摇杆/按键卡住）
STICK_DEADZONE = 0.06     # 摇杆死区，防漂移

# 键名 -> vgamepad XUSB_BUTTON 属性名（与 XInput 位序一致）
_BTN_ATTR = {
    "dpad_up": "XUSB_GAMEPAD_DPAD_UP", "dpad_down": "XUSB_GAMEPAD_DPAD_DOWN",
    "dpad_left": "XUSB_GAMEPAD_DPAD_LEFT", "dpad_right": "XUSB_GAMEPAD_DPAD_RIGHT",
    "start": "XUSB_GAMEPAD_START", "back": "XUSB_GAMEPAD_BACK",
    "guide": "XUSB_GAMEPAD_GUIDE",
    "ls": "XUSB_GAMEPAD_LEFT_THUMB", "rs": "XUSB_GAMEPAD_RIGHT_THUMB",
    "lb": "XUSB_GAMEPAD_LEFT_SHOULDER", "rb": "XUSB_GAMEPAD_RIGHT_SHOULDER",
    "a": "XUSB_GAMEPAD_A", "b": "XUSB_GAMEPAD_B",
    "x": "XUSB_GAMEPAD_X", "y": "XUSB_GAMEPAD_Y",
}
# 常用俗称（与 LanRemote 的键名表思路一致，大小写不敏感）
_ALIAS = {
    "up": "dpad_up", "down": "dpad_down", "left": "dpad_left", "right": "dpad_right",
    "select": "back", "view": "back", "menu": "start", "options": "start",
    "xbox": "guide", "l3": "ls", "r3": "rs", "lthumb": "ls", "rthumb": "rs",
    "l1": "lb", "r1": "rb",
}


def norm_btn(name: str) -> Optional[str]:
    k = str(name or "").strip().lower()
    k = _ALIAS.get(k, k)
    return k if k in _BTN_ATTR else None


# ---------------------------------------------------------------- 槽位诊断
# ⛔ ViGEm 虚拟手柄落在 XInput 哪个槽位，唯一可信依据是 XInputGetState 遍历
#   （游戏真正读的层）。vigem_target_x360_get_user_index / get_index() 都不可信：
#   前者实测恒返回 0，后者是 ViGEm 内部 target 索引，两者都与真实槽位对不上。
#   2026-12-02 实测定案：真凶是「谁先插谁占低位」——之前 taskkill 强杀/异常退出
#   残留的 Unknown 幽灵节点占住槽位 0，新手柄只能落到槽位 1（玩家2）→ 游戏不认。

# XInput 结构（与 tools/_pad_xinput_check.py 同源，但这里只做探测、不注入）
class _XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]


class _XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", _XINPUT_GAMEPAD)]


_XINPUT = None


def _load_xinput():
    global _XINPUT
    if _XINPUT is not None:
        return _XINPUT
    for dll in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
        try:
            lib = ctypes.WinDLL(dll)
            lib.XInputGetState.argtypes = [ctypes.c_uint,
                                           ctypes.POINTER(_XINPUT_STATE)]
            lib.XInputGetState.restype = ctypes.c_uint
            _XINPUT = lib
            return lib
        except OSError:
            continue
    return None


def xinput_occupied_slots() -> list:
    """返回当前有设备的 XInput 槽位列表（0=玩家1）。游戏真正读的层。"""
    lib = _load_xinput()
    if lib is None:
        return []
    out = []
    for i in range(4):
        st = _XINPUT_STATE()
        if lib.XInputGetState(i, ctypes.byref(st)) == 0:  # ERROR_SUCCESS
            out.append(i)
    return out


def _wait_xinput_empty(timeout: float = 2.0) -> None:
    """等 XInput 槽位全部空出（remove 后 Windows 异步回收节点）。

    reclaim 断开重连时，旧 ViGEm 设备的 XnaComposite 节点在 Windows 层是
    异步消失的；立刻重建会在旧节点还占着槽位时又占一个新槽位 → [0,1] 双占。
    这里轮询等槽位清空（最多 timeout 秒），清空才返回。
    """
    lib = _load_xinput()
    if lib is None:
        time.sleep(0.3)
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        occupied = False
        for i in range(4):
            st = _XINPUT_STATE()
            if lib.XInputGetState(i, ctypes.byref(st)) == 0:
                occupied = True
                break
        if not occupied:
            return
        time.sleep(0.1)


def _cleanup_ghost_nodes() -> int:
    """清理 ViGEm 残留的 Unknown 幽灵手柄节点（占槽位 0 的真凶）。

    只删 Status=Unknown 的 VID_045E&PID_028E 节点，绝不动 OK 的真实手柄
    （真实 Xbox 360 有线手柄与 ViGEm 虚拟手柄同 VID:PID，唯一区别是 Status：
    OK=真插着，Unknown=断开的残留）。需要管理员权限；非提权/失败时优雅跳过
    （不致命，reclaim 机制 + 玩家号警告兜底）。
    """
    import subprocess
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$n=0;"
        "Get-PnpDevice | Where-Object { $_.InstanceId -match 'VID_045E&PID_028E' "
        "-and $_.Status -eq 'Unknown' } | ForEach-Object { "
        "pnputil /remove-device $_.InstanceId | Out-Null; $n++ };"
        "Write-Output $n"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            timeout=30, capture_output=True)
        n = int((r.stdout or b"").decode("utf-8", "replace").strip() or "0")
        if n:
            print(f"[pad] 已清理 {n} 个残留幽灵手柄节点（占槽位 0 的真凶）", flush=True)
        return n
    except Exception as e:
        print(f"[pad] 幽灵节点清理跳过（非管理员或无权限）：{e}", flush=True)
        return 0


class VirtualPad:
    """一块 Xbox360 虚拟手柄 + 心跳线程。"""

    def __init__(self, hz: int = 0) -> None:
        import vgamepad as vg                      # 惰性导入：没装也能 import 本模块
        self.hz = max(1, int(hz or DEFAULT_HZ))    # 运行时读取，允许外部调频
        self._vg = vg
        self._slot: int = -1                       # 真实 XInput 槽位（0=玩家1），-1=未知
        self.pad = vg.VX360Gamepad()

        # ⛔⛔ 主动探测真实槽位（按 A 键 + XInputGetState 遍历，游戏真正读的层）。
        #   之前这里还注册了 ViGEm notification 回调读 led_number，但那个回调
        #   在 ViGEm 通知线程里做 CPython 属性赋值 → 0xc000001d 非法指令崩溃
        #   （2026-12-02 真机：ControlWallHost.exe "unknown software exception
        #    (0xc000001d)"，进程反复崩）。weakref 隔离闭包也救不了——回调函数
        #   体在通知线程里碰任何 CPython 对象都可能触发。彻底删掉 notification，
        #   槽位只信 _probe_real_slot()（XInputGetState 是游戏唯一读的层）。
        self._slot = self._probe_real_slot()

        # 没落在槽位 0（玩家1）就断开重连抢回 —— 多数游戏只认玩家1。
        # 前提是槽位 0 已空（get() 已先清理幽灵节点）；若仍被外部设备占着
        # （UU/Steam 虚拟手柄、真物理手柄），重连也抢不到，此时只能靠用户先
        # 关掉占位设备或 HidHide 隐藏，这里重试 2 次后如实上报、不强求。
        if self._slot != 0:
            self._slot = self._reclaim_slot_zero()
        self.player = self._slot + 1 if self._slot >= 0 else -1

        self._lock = threading.Lock()
        self._btns: Dict[str, bool] = {}            # 键名 -> 是否按下
        self._lt = 0.0                              # 0..1
        self._rt = 0.0
        self._lx = self._ly = 0.0                   # -1..1
        self._rx = self._ry = 0.0
        self._last_event_at = time.time()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._beat, name="pad-beat", daemon=True)
        self._t.start()
        self.pad.update()

    # ---------------------------------------------------------------- 槽位
    def _probe_real_slot(self, retries: int = 12, delay: float = 0.2) -> int:
        """按 A 键 + XInputGetState 遍历，定位这块手柄的真实 XInput 槽位。

        这是唯一可信的判据：游戏读的就是 XInputGetState，不是 ViGEm 的任何
        自报 API。返回 0..3（0=玩家1），失败返回 -1。

        ⛔ 必须带重试：ViGEm 设备 create 后，XInput 层注册是**异步**的，可能
        要几十~几百 ms 才出现在 XInputGetState 里。一次性探测（按 A 键 + 单次
        遍历）会在这个窗口期扑空 → 误判"没落槽位 0" → 误触发 reclaim → 旧节点
        未消失时重建 → XInput 槽位 [0,1] 双占、手柄漂到玩家2（2026-12-02 实锤）。
        这里最多重试 retries 次、每次 delay 秒，读到 A 键立即返回。
        """
        lib = _load_xinput()
        if lib is None:
            return -1
        A = None
        try:
            A = self._vg.XUSB_BUTTON.XUSB_GAMEPAD_A
            self.pad.press_button(button=A)
            self.pad.update()
        except Exception:
            return -1
        try:
            for _ in range(max(1, retries)):
                for i in range(4):
                    st = _XINPUT_STATE()
                    if lib.XInputGetState(i, ctypes.byref(st)) == 0 and \
                            st.Gamepad.wButtons & 0x1000:
                        return i
                time.sleep(delay)
            return -1
        finally:
            try:
                self.pad.release_button(button=A)
                self.pad.update()
            except Exception:
                pass

    def _reclaim_slot_zero(self, attempts: int = 2) -> int:
        """断开重连，让 ViGEmBus 抢空出的槽位 0（照抄 GamePadStudio）。

        ViGEmBus 槽位分配是「谁先插谁占低位」：断开本手柄后槽位让出，重连时
        若槽位 0 已空就会落到 0。返回重连后的真实槽位（0..3），失败 -1。
        """
        from vgamepad.win.vigem_client import vigem_target_remove, vigem_target_free
        for _ in range(max(1, attempts)):
            try:
                busp = getattr(self.pad, "_busp", None)
                devp = getattr(self.pad, "_devicep", None)
                if busp is not None and devp is not None:
                    try:
                        vigem_target_remove(busp, devp)
                    except Exception:
                        pass
                    try:
                        vigem_target_free(devp)
                    except Exception:
                        pass
                try:
                    self.pad._devicep = None
                    self.pad._busp = None   # 旧 pad 被 GC 时 __del__ 别去碰共享 bus
                except Exception:
                    pass
            except Exception:
                pass
            # ⛔ remove 后 XInput/XnaComposite 节点在 Windows 层是**异步消失**的，
            #   立刻重建会在旧节点还没让出槽位时又占一个新槽位 → 槽位 [0,1] 双占、
            #   手柄漂到玩家2（2026-12-02 实锤）。这里等旧节点从 XInput 消失再重建。
            _wait_xinput_empty(timeout=2.0)
            # 重连：复用同一 VBUS（bus 不 disconnect），重新 alloc target + add
            try:
                self.pad = self._vg.VX360Gamepad()
                time.sleep(0.3)
                slot = self._probe_real_slot()
                if slot == 0:
                    print("[pad] 断开重连已抢回 XInput 槽位 0（玩家1）", flush=True)
                    return 0
                if slot >= 0:
                    print(f"[pad] 重连后落在槽位 {slot}（玩家{slot+1}），"
                          f"槽位 0 仍被外部设备占用", flush=True)
                    return slot
            except Exception as e:
                print(f"[pad] 重连失败：{e}", flush=True)
        return -1

    # ---------------------------------------------------------------- 状态写入
    def set_button(self, name: str, down: bool) -> bool:
        k = norm_btn(name)
        if not k:
            return False
        with self._lock:
            self._btns[k] = bool(down)
            self._last_event_at = time.time()
        return True

    def set_trigger(self, side: str, value: float) -> bool:
        v = max(0.0, min(1.0, float(value)))
        with self._lock:
            if str(side).lower().startswith("l"):
                self._lt = v
            else:
                self._rt = v
            self._last_event_at = time.time()
        return True

    def set_stick(self, side: str, x: float, y: float) -> bool:
        x = max(-1.0, min(1.0, float(x)))
        y = max(-1.0, min(1.0, float(y)))
        if abs(x) < STICK_DEADZONE:
            x = 0.0
        if abs(y) < STICK_DEADZONE:
            y = 0.0
        with self._lock:
            if str(side).lower().startswith("l"):
                self._lx, self._ly = x, y
            else:
                self._rx, self._ry = x, y
            self._last_event_at = time.time()
        return True

    def keepalive(self) -> None:
        """控制端活着但状态没变化时的续命（防被看门狗回中）。"""
        with self._lock:
            self._last_event_at = time.time()

    def neutral(self) -> None:
        with self._lock:
            self._btns.clear()
            self._lt = self._rt = 0.0
            self._lx = self._ly = self._rx = self._ry = 0.0
            self._last_event_at = time.time()

    def is_neutral(self) -> bool:
        with self._lock:
            return self._neutral_locked()

    def _neutral_locked(self) -> bool:
        return (not any(self._btns.values()) and self._lt == 0 and self._rt == 0
                and self._lx == 0 and self._ly == 0 and self._rx == 0 and self._ry == 0)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {"player": self.player,
                    "slot": self._slot,          # 真实 XInput 槽位（0=玩家1，-1=未知）
                    "buttons": sorted(k for k, v in self._btns.items() if v),
                    "lt": round(self._lt, 3), "rt": round(self._rt, 3),
                    "lx": round(self._lx, 3), "ly": round(self._ly, 3),
                    "rx": round(self._rx, 3), "ry": round(self._ry, 3),
                    "idle": round(time.time() - self._last_event_at, 1)}

    # ---------------------------------------------------------------- 心跳
    def _apply(self) -> None:
        """把当前状态完整写进驱动报告（每帧全量，不做差值优化）。"""
        with self._lock:
            btns = dict(self._btns)
            lt, rt = self._lt, self._rt
            lx, ly, rx, ry = self._lx, self._ly, self._rx, self._ry
        XB = self._vg.XUSB_BUTTON
        for k, attr in _BTN_ATTR.items():
            btn = getattr(XB, attr)
            if btns.get(k):
                self.pad.press_button(button=btn)
            else:
                self.pad.release_button(button=btn)
        self.pad.left_trigger(value=int(lt * 255))
        self.pad.right_trigger(value=int(rt * 255))
        # ⛔ 摇杆真 API：*_joystick_float(x_value_float=, y_value_float=)
        self.pad.left_joystick_float(x_value_float=lx, y_value_float=ly)
        self.pad.right_joystick_float(x_value_float=rx, y_value_float=ry)
        self.pad.update()

    def _beat(self) -> None:
        interval = 1.0 / self.hz
        # ⛔ 2026-10-09 中立静默降频：手柄没人碰（距最后事件超过 PAD_IDLE 且
        #    已回中）时，把心跳降到 ≤30Hz。125Hz 的空转心跳实测常驻 ~1 个
        #    worker 线程的 ctypes/enum 开销（py-spy：_apply 全家占 9% 样本）。
        #    语义不破铁律：30Hz 仍是**恒定全量心跳**（绝不只写变化），驱动
        #    侧"设备插着、状态持续上报"的契约不变；事件一来立即恢复满频。
        idle_interval = 1.0 / max(1, min(self.hz, 30))
        step = interval
        next_t = time.perf_counter()
        while not self._stop.is_set():
            try:
                # 看门狗：控制端失声且手柄不在中立态 -> 回中（防角色一直跑）
                if not self.is_neutral() and \
                        time.time() - self._last_event_at > PAD_IDLE:
                    self.neutral()
                    print("[pad] 控制端失声，虚拟手柄已自动回中", flush=True)
                self._apply()
            except Exception as e:
                print(f"[pad] 心跳异常: {e}", flush=True)
            step = interval if \
                (time.time() - self._last_event_at) <= PAD_IDLE else idle_interval
            next_t += step
            delay = next_t - time.perf_counter()
            if delay < -step * 4:
                next_t = time.perf_counter()
                delay = 0.0
            if delay > 0:
                self._stop.wait(delay)

    # ---------------------------------------------------------------- 销毁
    def destroy(self) -> None:
        """显式销毁：断引用环 → 归零 → remove/free → 指针置 None。"""
        self._stop.set()
        try:
            self.neutral()
            self._apply()
        except Exception:
            pass
        try:
            self.pad.unregister_notification()
        except Exception:
            pass
        try:
            self.pad.cmp_func = None
        except Exception:
            pass
        # 驱动调用期间禁 GC：vgamepad.__del__ 会裸调 remove/free，
        # 若此刻 GC 回收另一个正在销毁的 pad，驱动层会互踩（堆损坏）
        was = gc.isenabled()
        gc.disable()
        try:
            try:
                from vgamepad.win.vigem_client import vigem_target_remove, vigem_target_free
                busp = getattr(self.pad, "_busp", None)
                devp = getattr(self.pad, "_devicep", None)
                if busp is not None and devp is not None:
                    try:
                        vigem_target_remove(busp, devp)
                    except Exception:
                        pass
                    try:
                        vigem_target_free(devp)
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                self.pad._devicep = None
                self.pad._busp = None
            except Exception:
                pass
        finally:
            if was:
                gc.enable()
        print("[pad] 虚拟手柄已显式销毁（设备从 joy.cpl 移除）", flush=True)


_PAD: Optional[VirtualPad] = None
_PAD_ERR = ""
_PAD_LOCK = threading.Lock()   # ⛔ get()/shutdown() 的创建竞态锁（见 get() 注释）


def get(create: bool = True) -> Optional[VirtualPad]:
    """取全局手柄；驱动不可用时返回 None（degraded，不影响键鼠通道）。

    ⛔⛔ 必须加锁：`_start_background()`（起手柄的线程）与 `/status` 端点
    （主控端连上后并发调 _pad()->get()）会**同时**进入这里。无锁时两个线程
    都看到 `_PAD is None`，都执行 `VirtualPad()` → 创建**两个** ViGEm 手柄，
    第一个占槽位 0、第二个被挤到槽位 1，`_PAD` 被后创建的覆盖、先创建的成
    孤儿永远占着槽位 0 → XInput [0,1] 双占、手柄漂到玩家2（2026-12-02 实锤，
    之前误判成"槽位0被外部设备占用"）。
    """
    global _PAD, _PAD_ERR
    with _PAD_LOCK:
        if _PAD is not None or not create:
            return _PAD
        # 创建前先清理残留的 Unknown 幽灵节点：它们占着 XInput 槽位 0，是
        # 「虚拟手柄落到玩家2、游戏不认」的真凶（2026-12-02 实测）。只在首次
        # 创建时清一次；非管理员环境清理失败则跳过，reclaim 机制兜底。
        if not getattr(get, "_ghost_cleaned", False):
            setattr(get, "_ghost_cleaned", True)
            try:
                _cleanup_ghost_nodes()
            except Exception:
                pass
        try:
            _PAD = VirtualPad()
            return _PAD
        except Exception as e:
            _PAD_ERR = f"{type(e).__name__}: {e}"
            print(f"[pad] 虚拟手柄不可用：{_PAD_ERR}", flush=True)
            return None


def error() -> str:
    return _PAD_ERR


def shutdown() -> None:
    global _PAD
    with _PAD_LOCK:
        if _PAD is not None:
            _PAD.destroy()
            _PAD = None
