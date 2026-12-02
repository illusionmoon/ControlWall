# -*- coding: utf-8 -*-
"""pad.py 槽位自愈的 AST + 逻辑判据（2026-12-02）。

验证「虚拟手柄拿不到玩家1」根因修复：清理幽灵节点 + XInputGetState 探测真实
槽位 + 断开重连抢槽位 0。纯 AST + 逻辑，不依赖真实 ViGEmBus 驱动，可挂 smoke。
"""
import ast
import sys
import textwrap

PASS, FAIL = [], []


def check(name, ok, extra=""):
    (PASS if ok else FAIL).append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {extra}", flush=True)


def seg(src, node):
    try:
        return textwrap.dedent(ast.get_source_segment(src, node) or "")
    except Exception:
        return ""


def main() -> int:
    path = "agent/pad.py"
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)

    funcs = {n.name: n for n in ast.walk(tree)
             if isinstance(n, ast.FunctionDef)}

    # 1. 关键方法存在
    check("有 _cleanup_ghost_nodes（清理幽灵节点）", "_cleanup_ghost_nodes" in funcs)
    check("有 _probe_real_slot（探测真实槽位）", "_probe_real_slot" in funcs)
    check("有 _reclaim_slot_zero（断开重连抢槽位0）", "_reclaim_slot_zero" in funcs)
    check("有 xinput_occupied_slots（XInput 遍历）", "xinput_occupied_slots" in funcs)
    # ⛔ 2026-12-02：notification 回调是 0xc000001d 崩溃根源，已彻底删除。
    #   必须断言它**不存在**，防止将来有人又加回来。
    check("没有 _bind_slot_notification（已删，防 0xc000001d）",
          "_bind_slot_notification" not in funcs)
    check("有 _wait_xinput_empty（remove 后等槽位清空）",
          "_wait_xinput_empty" in funcs)

    # 2. 探测用 XInputGetState（唯一可信依据），绝不用 get_index/get_user_index
    if "_probe_real_slot" in funcs:
        s = seg(src, funcs["_probe_real_slot"])
        check("_probe_real_slot 用 XInputGetState 遍历",
              "XInputGetState" in s)
        check("_probe_real_slot 遍历 4 个槽位",
              "range(4)" in s and "wButtons" in s)

    # 3. 探测不用不可信的 get_index / get_user_index
    probe_src = seg(src, funcs.get("_probe_real_slot", ast.Module(body=[])))
    check("_probe_real_slot 不用 get_index()",
          "get_index" not in probe_src)
    check("_probe_real_slot 不用 vigem_target_x360_get_user_index",
          "get_user_index" not in probe_src)

    # 4. reclaim 断开重连
    if "_reclaim_slot_zero" in funcs:
        s = seg(src, funcs["_reclaim_slot_zero"])
        check("_reclaim_slot_zero 断开（vigem_target_remove）",
              "vigem_target_remove" in s)
        check("_reclaim_slot_zero 释放（vigem_target_free）",
              "vigem_target_free" in s)
        check("_reclaim_slot_zero 重连（重新 VX360Gamepad）",
              "VX360Gamepad()" in s)

    # 5. 清理幽灵节点：只删 Unknown，绝不动 OK
    if "_cleanup_ghost_nodes" in funcs:
        s = seg(src, funcs["_cleanup_ghost_nodes"])
        check("_cleanup_ghost_nodes 匹配 VID_045E&PID_028E",
              "VID_045E" in s)
        check("_cleanup_ghost_nodes 只删 Unknown 状态",
              "Unknown" in s and "Status" in s)
        check("_cleanup_ghost_nodes 用 pnputil /remove-device",
              "remove-device" in s)

    # 6. ⛔ 2026-12-02：notification 回调已删（0xc000001d 根源）。
    #   改为断言：probe 带重试 + get() 有锁（防线程竞态双占漂移）。
    if "_probe_real_slot" in funcs:
        s = seg(src, funcs["_probe_real_slot"])
        check("_probe_real_slot 带重试（覆盖 XInput 异步注册）",
              "retries" in s and "delay" in s)
    if "_reclaim_slot_zero" in funcs:
        s = seg(src, funcs["_reclaim_slot_zero"])
        check("_reclaim_slot_zero 重建前等槽位清空（_wait_xinput_empty）",
              "_wait_xinput_empty" in s)
    # get()/shutdown() 必须有锁：并发 get()（后台线程 + /status handler）会
    # check-then-act 竞态，无锁必创建多个手柄 → 槽位 [0,1] 双占漂移（2026-12-02 实锤）
    check("get()/shutdown() 有 _PAD_LOCK 锁（防并发双建）",
          "_PAD_LOCK" in src and "with _PAD_LOCK" in src)

    # 7. player = slot + 1 换算
    cls = next(n for n in ast.walk(tree)
               if isinstance(n, ast.ClassDef) and n.name == "VirtualPad")
    init = next((n for n in cls.body
                 if isinstance(n, ast.FunctionDef) and n.name == "__init__"), None)
    if init is not None:
        s = seg(src, init)
        check("__init__ player = slot + 1 换算",
              "self._slot + 1" in s and "self.player" in s)

    # 8. snapshot 暴露真实槽位 slot
    snap = next((n for n in cls.body
                 if isinstance(n, ast.FunctionDef) and n.name == "snapshot"), None)
    if snap is not None:
        s = seg(src, snap)
        check("snapshot 暴露 slot 字段", '"slot"' in s)

    # 9. get() 创建前清理幽灵节点（只清一次）
    get_fn = funcs.get("get")
    if get_fn is not None:
        s = seg(src, get_fn)
        check("get() 创建前调 _cleanup_ghost_nodes",
              "_cleanup_ghost_nodes" in s)
        check("get() 幽灵清理只清一次（标志位）",
              "_ghost_cleaned" in s)

    print(f"== 结果: {len(PASS)} pass / {len(FAIL)} fail ==", flush=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
