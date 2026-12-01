# -*- coding: utf-8 -*-
"""验证：不靠 wait 枚举，直接用标准设备号能否让 interception_send 生效。

背景（全部实测结论）：
  · 驱动已生效，UpperFilters=[keyboard, kbdclass]，服务 RUNNING
  · SendInput 光标真动了（+216px），说明桌面正常
  · 但 interception_wait 永不返回设备 —— 因为 SendInput 走 win32k 直接进
    class driver 的 service callback，**绕过 class upper filter**，
    所以拿它当"物理输入"去测枚举是测不出来的。
  → 枚举依赖**真实硬件事件**，静止桌面上永远为空 = 宏永远降级。这是真 bug。

修法假设：Interception 的设备号是按设备类注册顺序分配的固定小整数
（键盘=1，鼠标=MAX_KEYBOARD+1=11）。若成立，就不必等枚举。
本脚本用「真实可观测的光标位移」验证 send 是否真生效。
"""
import ctypes
import time

from interception import ffi, lib

KS = ffi.new("InterceptionKeyStroke *")
MS = ffi.new("InterceptionMouseStroke *")
user32 = ctypes.windll.user32
INTERCEPTION_MOUSE_MOVE_RELATIVE = 0x0001


def cursor():
    class P(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = P()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def send_rel_mouse(dev, dx, dy):
    ms = ffi.new("InterceptionMouseStroke *")
    ms.state = INTERCEPTION_MOUSE_MOVE_RELATIVE
    ms.x = dx
    ms.y = dy
    ms.rolling = 0
    r = lib.interception_send(ctx, dev, ms, 1)
    return r


ctx = lib.interception_create_context()
print("ctx =", ctx)
lib.interception_set_filter(ctx, lib.interception_is_keyboard,
                            lib.INTERCEPTION_FILTER_KEY_ALL)
lib.interception_set_filter(ctx, lib.interception_is_mouse,
                            lib.INTERCEPTION_FILTER_MOUSE_ALL)

print()
print("=== 逐个试候选鼠标设备号（用光标位移当判据）===")
MAX_KB = 10
found = None
for dev in range(MAX_KB + 1, MAX_KB + 6):
    a = cursor()
    ok = 0
    for _ in range(4):
        try:
            r = send_rel_mouse(dev, 25, 15)
        except Exception as e:
            print(f"   dev={dev:>2}  异常: {str(e)[:70]}")
            break
        ok += 1 if r else 0
        time.sleep(0.06)
    time.sleep(0.25)
    b = cursor()
    dx, dy = b[0] - a[0], b[1] - a[1]
    moved = abs(dx) + abs(dy) > 10
    print(f"   dev={dev:>2}  send 返回成功 {ok}/4  位移=({dx:+d},{dy:+d})  "
          f"{'✔ 生效' if moved else '· 无效果'}")
    if moved and found is None:
        found = dev

print()
print("=== 候选键盘设备号（用 shift 状态当判据）===")
SC_LSHIFT, VK_LSHIFT = 0x2A, 0xA0
kb_found = None
for dev in range(1, MAX_KB + 1):
    ks = ffi.new("InterceptionKeyStroke *")
    ks.scan = SC_LSHIFT
    ks.state = lib.INTERCEPTION_KEY_DOWN
    try:
        r = lib.interception_send(ctx, dev, ks, 1)
    except Exception as e:
        print(f"   dev={dev:>2}  异常 {str(e)[:60]}")
        continue
    time.sleep(0.12)
    # 松开（无论是否生效都要松，否则会卡住 Shift）
    ks2 = ffi.new("InterceptionKeyStroke *")
    ks2.scan = SC_LSHIFT
    ks2.state = lib.INTERCEPTION_KEY_UP
    try:
        lib.interception_send(ctx, dev, ks2, 1)
    except Exception:
        pass
    time.sleep(0.1)
    # GetAsyncKeyState 观测（对 Interception 注入可能同样观测不到，
    # 只作为参考打印，不作判据）
    st = user32.GetAsyncKeyState(VK_LSHIFT) & 0x8000
    print(f"   dev={dev:>2}  send 返回 {r}  shift_down={bool(st)}")

print()
print(f"=== 结论 ===")
print(f"  鼠标设备号 = {found}  (MAX_KEYBOARD+1 = {MAX_KB + 1})")
if found == MAX_KB + 1:
    print("  ✔ 假设成立：设备号 = 键盘1 / 鼠标11，无需枚举")
else:
    print("  ✘ 假设不成立，需要继续查真实设备号分配规则")
lib.interception_destroy_context(ctx)