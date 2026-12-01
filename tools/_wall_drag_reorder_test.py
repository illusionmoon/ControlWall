# -*- coding: utf-8 -*-
"""屏幕墙拖拽排序 —— 重排核心逻辑单测（不依赖 Qt，脱离 UI 跑）。

直接加载 gui/_ordering.py（避开 gui 包的 PySide6 依赖），验证：
  * reorder_hosts：往前/往后/到末尾/原地/越界 各场景都正确
  * find_index_by_url：重排后仍能凭 url 找回同一台（选中项不掉）
回退自证：所有「不该改」的场景必须原样返回。
"""
from __future__ import annotations

import importlib.util
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "_ordering", os.path.join(_HERE, "..", "gui", "_ordering.py"))
ordering = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ordering)


def mk(names):
    return [{"name": n, "ip": f"10.0.0.{i + 1}", "port": 27610}
            for i, n in enumerate(names)]


def names(lst):
    return [d["name"] for d in lst]


def test_reorder() -> None:
    h = mk(["A", "B", "C", "D"])
    # 把 A(0) 拖到 C(2) 的位置 → [B, C, A, D]（机器身份/IP 不变，只看顺序）
    assert names(ordering.reorder_hosts(h, 0, 2)) == ["B", "C", "A", "D"], \
        names(ordering.reorder_hosts(h, 0, 2))
    # 把 D(3) 拖到 A(0) 的位置 → [D, A, B, C]
    assert names(ordering.reorder_hosts(h, 3, 0)) == ["D", "A", "B", "C"]
    # 把 B(1) 拖到末尾(3) → [A, C, D, B]
    assert names(ordering.reorder_hosts(h, 1, 3)) == ["A", "C", "D", "B"]
    # 原地拖（src==tgt）必须原样返回
    assert ordering.reorder_hosts(h, 1, 1) == h
    # 越界必须原样返回（不写盘、不崩）
    assert ordering.reorder_hosts(h, 0, 99) == h
    assert ordering.reorder_hosts(h, 99, 0) == h
    # 非原地操作必须返回新列表对象（不原地改 hosts）
    out = ordering.reorder_hosts(h, 0, 2)
    assert out is not h
    print("PASS test_reorder")


def test_sel_by_url() -> None:
    h = mk(["A", "B", "C"])
    assert ordering.find_index_by_url(h, "http://10.0.0.2:27610") == 1
    assert ordering.find_index_by_url(h, "http://10.0.0.9:27610") == -1
    assert ordering.find_index_by_url(h, None) == -1
    # 重排后凭 url 仍能找回同一台（选中项不丢）
    reordered = ordering.reorder_hosts(h, 0, 2)   # [B, C, A]
    assert ordering.find_index_by_url(reordered, "http://10.0.0.1:27610") == 2
    print("PASS test_sel_by_url")


if __name__ == "__main__":
    test_reorder()
    test_sel_by_url()
    print("ALL PASS")
