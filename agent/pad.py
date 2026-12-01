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


class VirtualPad:
    """一块 Xbox360 虚拟手柄 + 心跳线程。"""

    def __init__(self, hz: int = 0) -> None:
        import vgamepad as vg                      # 惰性导入：没装也能 import 本模块
        self.hz = max(1, int(hz or DEFAULT_HZ))    # 运行时读取，允许外部调频
        self._vg = vg
        self.pad = vg.VX360Gamepad()
        self.player: int = -1
        try:
            self.player = int(self.pad.get_index())   # XInput 玩家号；多数游戏只认 1
        except Exception:
            pass
        # 摘掉震动回调（我们用不到，且它是"幽灵手柄"引用环的源头）
        try:
            self.pad.unregister_notification()
        except Exception:
            pass
        try:
            self.pad.cmp_func = None
        except Exception:
            pass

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
            return {"player": self.player, "buttons": sorted(k for k, v in self._btns.items() if v),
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


def get(create: bool = True) -> Optional[VirtualPad]:
    """取全局手柄；驱动不可用时返回 None（degraded，不影响键鼠通道）。"""
    global _PAD, _PAD_ERR
    if _PAD is not None or not create:
        return _PAD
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
    if _PAD is not None:
        _PAD.destroy()
        _PAD = None
