# -*- coding: utf-8 -*-
"""被控端列表重排的纯逻辑（不依赖 Qt，便于脱离 UI 单测）。

屏幕墙拖拽排序的本质 = 把 self.hosts 这个顺序列表按下标重排后写回
CameraWall-hosts.json。这部分逻辑抽出来，既能让 wall.py 保持干净，
也能在没有 PySide6 的环境里直接跑单测（见 tools/_wall_drag_reorder_test.py）。
"""
from __future__ import annotations

from typing import Dict, List, Optional


def host_url(h: Dict) -> str:
    """被控端 HTTP 根地址，用于跨重排后凭 url 找回「还是那台机器」。

    ⛔ 必须和 gui/wall.py 里 self.cams[i]["url"] 的生成方式一致
       （f"http://{ip}:{port}"），否则重排后选中项会对不上。
    """
    return f"http://{h.get('ip')}:{h.get('port', 27610)}"


def reorder_hosts(hosts: List[Dict], src: int, tgt: int) -> List[Dict]:
    """把下标 src 的机器移动到下标 tgt 的位置，返回新列表（不原地改）。

    语义同常见「拖 A 丢到 B 上」：A 占据 B 原来的位置，其余顺序顺移。
    src/tgt 越界或相等时原样返回（不动 hosts.json，避免无谓写盘）。
    """
    n = len(hosts)
    if not (0 <= src < n) or not (0 <= tgt < n) or src == tgt:
        return list(hosts)
    new = list(hosts)
    item = new.pop(src)
    new.insert(tgt, item)
    return new


def find_index_by_url(hosts: List[Dict], url: Optional[str]) -> int:
    """在重排后的 hosts 里凭 url 找回某台的下标；找不到返回 -1。"""
    if not url:
        return -1
    for i, h in enumerate(hosts):
        if host_url(h) == url:
            return i
    return -1
