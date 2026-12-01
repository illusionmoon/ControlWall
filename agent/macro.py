# -*- coding: utf-8 -*-
"""本机宏引擎 —— 录制与回放**全部在被控端本地完成**。

设计要点（对应"不要被游戏检测到"这一诉求）：

1. 宏存在被控端自己磁盘上（%APPDATA%\\ControlWall\\macros\\*.json），
   主控至多发一条 "play" 触发指令（一次往返 ~1.5ms），
   之后所有动作由本机时钟调度 —— 网络抖动、掉帧、断网都影响不到连招时序。

2. 录制源默认是**本机真实键鼠**（pynput listener 本地挂钩），
   全程不需要主控参与；也可以录主控发来的指令流（source=remote）。

3. **拟人化**（关键）：LanRemote 的实战结论是——风险不在"设备类型"，
   而在"输入行为特征"（等间隔、零抖动、轨迹重复 = 机器指纹）。
   所以回放默认加抖：
     * 每一步间隔 ±jitter 随机（默认 ±20%）
     * 按键按下时长随机 40~120ms
     * 长距离鼠标移动拆成多步插值 + 垂直微抖（不是瞬移）
   关掉 humanize 就是严格的等间隔脚本（默认不建议）。

4. 定时器用 timeBeginPeriod(1) 把 Windows 时钟分辨率提到 1ms，
   配合 perf_counter 忙等，实测回放偏差 <1ms（见 tools/_macro_test.py）。
"""
from __future__ import annotations

import ctypes
import json
import os
import random
import threading
import time
from pathlib import Path

try:
    _winmm = ctypes.WinDLL("winmm")
    _winmm.timeBeginPeriod(1)          # 把 sleep/定时器分辨率从默认 15.6ms 提到 1ms
except Exception:
    _winmm = None


def _dir() -> Path:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    p = Path(base) / "ControlWall" / "macros"
    p.mkdir(parents=True, exist_ok=True)
    return p


# vk -> pynput 键名（KeyCode 无 char 时反向查，避免 chr(vk) 把 F10 的
#    0x79 误当成字母 'y'；查不到就返回 ''，让上层干脆不录，绝不录垃圾）。
_KEYCODE_VK_MAP: dict | None = None


def _keycode_name(vk) -> str:
    global _KEYCODE_VK_MAP
    if _KEYCODE_VK_MAP is None:
        _KEYCODE_VK_MAP = {}
        try:
            from pynput.keyboard import Key as _K
            for _m in _K.__members__.values():
                _v = getattr(getattr(_m, "value", None), "vk", None)
                if _v is not None:
                    _KEYCODE_VK_MAP.setdefault(_v, _m.name)
        except Exception:
            pass
    return _KEYCODE_VK_MAP.get(vk, "")


class MacroEngine:
    """录制 / 存储 / 回放。inject 回调直接复用 agent 的 handle_input。"""

    def __init__(self, inject, screen_size_fn):
        self.inject = inject                 # fn(op: dict)
        self.screen = screen_size_fn         # fn() -> (w, h)
        self.recording = False
        self._rec: list = []
        self._rec_t0 = 0.0
        self._rec_lock = threading.Lock()
        self.playing: str | None = None
        self._stop = threading.Event()
        self._listener = None
        self._hotkeys = None
        self._hk_keys: set = set()           # 热键键名集合（录制时过滤，防热键进宏）
        self._last = None                    # 最后一次录制/播放的名字（热键用）

    # ------------------------------------------------------------ 录制（本机）
    def record_start(self, source: str = "local") -> str:
        if self.recording:
            return "已经在录制"
        self._rec = []
        self._rec_source = source
        self._rec_t0 = time.perf_counter()
        self.recording = True
        if source == "local":
            self._start_local_listener()
        return "开始录制（源：%s）" % source

    def record_stop(self, name: str = "") -> str:
        if not self.recording:
            return "当前没有在录制"
        self.recording = False
        self._stop_local_listener()
        name = (name or "").strip() or time.strftime("宏_%m%d_%H%M%S")
        ev = sorted(self._rec, key=lambda e: e["t"])
        self.save(name, ev, getattr(self, "_rec_source", "local"))
        self._last = name
        return f"已保存 {name}（{len(ev)} 个事件，{ev[-1]['t']/1000:.2f}s）" if ev else name

    def _start_local_listener(self) -> None:
        """挂本机键鼠监听，把**真实**操作录成宏（与主控无关）。"""
        try:
            from pynput import keyboard as _kb, mouse as _ms
        except Exception:
            print("[macro] 本机录制需要 pynput，已跳过本地监听", flush=True)
            return

        def stamp():
            return round((time.perf_counter() - self._rec_t0) * 1000, 2)

        def norm(x, y):
            w, h = self.screen()
            return [round(x / max(1, w), 5), round(y / max(1, h), 5)]

        def on_move(x, y):
            if self.recording:
                self._push({"t": stamp(), "op": {"op": "move", "x": norm(x, y)[0],
                                                 "y": norm(x, y)[1]}})

        def on_click(x, y, button, pressed):
            if self.recording:
                nx, ny = norm(x, y)
                self._push({"t": stamp(), "op": {"op": "down" if pressed else "up",
                                                 "x": nx, "y": ny,
                                                 "button": getattr(button, "name", "left")}})

        def on_scroll(x, y, dx, dy):
            if self.recording:
                nx, ny = norm(x, y)
                self._push({"t": stamp(), "op": {"op": "scroll", "x": nx, "y": ny,
                                                 "dy": dy, "dx": dx}})

        def on_key(key, pressed):
            if not self.recording:
                return
            try:
                from pynput.keyboard import Key, KeyCode
                if isinstance(key, KeyCode):
                    k = key.char
                    if not k and key.vk:
                        # ⛔ 不能 chr(key.vk)：F10 的 vk=0x79 会被当成字母 'y'。
                        #    反向查 pynput 自己的 Key 枚举，查不到就不录
                        #    （绝不录垃圾字符，否则回放把 F10 打成字母）。
                        k = _keycode_name(key.vk)
                else:
                    k = getattr(key, "name", str(key))
            except Exception:
                k = str(key)
            if not k:
                return
            # ⛔ 热键自身不进宏：否则「按热键停止录制」会在宏尾部留下
            #    热键的 down/up 事件，回放结束时莫名其妙按一下热键
            #    （如 Ctrl+Alt+F9 会在游戏里触发一次）。
            if k in self._hk_keys:
                return
            self._push({"t": stamp(), "op": {"op": "key", "key": k,
                                             "down": bool(pressed)}})

        self._listener = (_ms.Listener(on_move=on_move, on_click=on_click,
                                       on_scroll=on_scroll),
                          _kb.Listener(on_press=on_key, on_release=on_key))
        for l in self._listener:
            l.daemon = True
            l.start()

    def _stop_local_listener(self) -> None:
        for l in (self._listener or ()):
            try:
                l.stop()
            except Exception:
                pass
        self._listener = None

    def _push(self, ev: dict) -> None:
        with self._rec_lock:
            if len(self._rec) < 20000:        # 上限保护
                self._rec.append(ev)

    def push_remote(self, op: dict) -> None:
        """录制源=remote 时，把主控发来的指令也记下来。"""
        if self.recording and getattr(self, "_rec_source", "local") == "remote":
            # 续命心跳 pad_ping 是无关事件，不录进宏（否则回放一堆空操作）
            if str(op.get("op")) == "pad_ping":
                return
            self._push({"t": round((time.perf_counter() - self._rec_t0) * 1000, 2),
                        "op": op})

    # ------------------------------------------------------------ 存储
    def save(self, name: str, events: list, source: str = "local") -> None:
        p = _dir() / (name if name.endswith(".json") else name + ".json")
        p.write_text(json.dumps({"name": name, "source": source,
                                 "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "events": events}, ensure_ascii=False),
                     encoding="utf-8")

    def load(self, name: str) -> list:
        p = _dir() / (name if name.endswith(".json") else name + ".json")
        if not p.exists():
            raise FileNotFoundError(name)
        return json.loads(p.read_text(encoding="utf-8")).get("events", [])

    def load_meta(self, name: str) -> dict:
        """宏编辑器用：返回完整 JSON（name/source/created/events），保存时要原样回写。"""
        p = _dir() / (name if name.endswith(".json") else name + ".json")
        if not p.exists():
            raise FileNotFoundError(name)
        d = json.loads(p.read_text(encoding="utf-8"))
        return {"name": d.get("name", p.stem),
                "source": d.get("source", "local"),
                "created": d.get("created", ""),
                "events": d.get("events") or []}

    def list(self) -> list:
        out = []
        for p in sorted(_dir().glob("*.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            # ⚠️⛔ 这两段必须各自兜住异常。原来 `ev[-1]["t"]` 直接下标取值，
            #    任何一条事件缺 "t"（手工构造的宏、从旧版本存的宏、被外部
            #    写坏的宏）都会抛 KeyError，然后被外层 `except: continue`
            #    吞掉 —— **整个宏从列表里凭空消失**，用户看到"宏不见了"，
            #    而 list() 静默返回空列表，完全没有线索。
            #    现在：时间字段用 .get 兜底，只有 JSON 解析失败才跳过文件。
            ev = d.get("events") or []
            ms = 0.0
            for e in reversed(ev):
                if isinstance(e, dict) and "t" in e:
                    try:
                        ms = round(float(e["t"]), 1)
                    except (TypeError, ValueError):
                        ms = 0.0
                    break
            out.append({"name": p.stem, "events": len(ev),
                        "ms": ms,
                        "source": d.get("source", "?"),
                        "created": d.get("created", "")})
        return out

    def delete(self, name: str) -> str:
        p = _dir() / (name if name.endswith(".json") else name + ".json")
        if p.exists():
            p.unlink()
            return f"已删除 {name}"
        return f"没有 {name}"

    # ------------------------------------------------------------ 回放
    def _expand(self, events, jitter: float, humanize: bool, speed: float):
        """展开成"带抖动 + 鼠标插值"的执行列表（本地一次性算好，回放线程只管按表走）。"""
        out = []
        prev = 0.0
        for idx, ev in enumerate(events):
            # ⚠️⛔ "t" 必须用 .get 兜底。原来 `ev["t"]` 硬下标：任何缺时间戳
            #    的事件（手工/外部生成的宏）会直接 KeyError 把play() 整个炸掉，
            #    用户看到的是"宏播不了"而不是"这条事件没时间戳"。
            #    缺 t 时按"紧接上一条"处理（gap=0），语义最自然。
            try:
                t = float(ev.get("t", prev))
            except (TypeError, ValueError):
                t = prev
            gap = max(0.0, t - prev)
            if jitter > 0 and gap > 0:
                gap *= (1.0 + random.uniform(-jitter, jitter))
            prev_t = (out[-1]["t"] if out else 0.0) + gap / max(0.01, speed)
            # 事件结构是 {"t":毫秒, "op":{指令}}。缺 "op" 的条目直接跳过，
            # 免得整条链断在这里（原来下面直接 dict(ev["op"]) 会KeyError）。
            if not isinstance(ev.get("op"), dict):
                continue
            op = dict(ev["op"])

            if humanize and op.get("op") == "move" and out:
                # 长距离移动拆步：避免"瞬移"这种典型机器人特征
                last_move = None
                for e in reversed(out):
                    if e["op"].get("op") == "move":
                        last_move = e["op"]
                        break
                if last_move:
                    dx = op.get("x", 0) - last_move.get("x", 0)
                    dy = op.get("y", 0) - last_move.get("y", 0)
                    dist = (dx * dx + dy * dy) ** 0.5
                    if dist > 0.08:                       # 归一化距离 >8% 屏宽
                        steps = min(24, max(3, int(dist * 100)))
                        # 窗口起点 = 上一事件时刻（prev_t 本身已含一个 gap/speed，
                        #   不能再叠加，否则整段相对应有位置多偏移一个 gap）。
                        base = prev_t - gap / max(0.01, speed)
                        for i in range(1, steps + 1):
                            f = i / steps
                            jx = random.uniform(-0.003, 0.003)
                            jy = random.uniform(-0.003, 0.003)
                            out.append({"t": base + (gap / steps) * i / max(0.01, speed),
                                        "op": {"op": "move",
                                               "x": round(last_move.get("x", 0) + dx * f + jx, 5),
                                               "y": round(last_move.get("y", 0) + dy * f + jy, 5)}})
                        # 末步精确落点（去掉抖动），时间落在窗口**末尾** = prev_t
                        #    （本事件应有的时刻），与不走插值的事件时间口径一致。
                        out.append({"t": prev_t,
                                    "op": {"op": "move",
                                           "x": op.get("x"), "y": op.get("y")}})
                        prev = t   # ⛔ 时间连续性：下一事件的 gap 以本移动为基准，否则漂移累积
                        continue
            if humanize and op.get("op") == "key" and not op.get("down", True):
                # 松开延迟一点（真人不会 0ms 抬起）
                prev_t += random.uniform(0.04, 0.12)
            out.append({"t": prev_t, "op": op})
            prev = t
        return sorted(out, key=lambda e: e["t"])

    def play(self, name: str, loop: int = 1, speed: float = 1.0,
             jitter: float = 0.2, humanize: bool = True) -> str:
        if self.playing:
            return f"正在播放 {self.playing}，先停再播"
        events = self.load(name)
        if not events:
            return f"{name} 是空的"
        plan = self._expand(events, jitter, humanize, speed)
        self._stop.clear()
        self.playing = name
        self._last = name

        def run():
            try:
                n = 0
                while not self._stop.is_set() and (loop <= 0 or n < loop):
                    n += 1
                    t0 = time.perf_counter()
                    for ev in plan:
                        if self._stop.is_set():
                            break
                        due = t0 + ev["t"] / 1000.0     # 宏里的 t 是毫秒
                        while True:
                            rest = due - time.perf_counter()
                            if rest <= 0:
                                break
                            if rest > 0.002:
                                time.sleep(rest - 0.001)
                        self.inject(ev["op"])
            finally:
                self.playing = None
                try:
                    self.inject({"op": "release_all"})   # 收尾必清，杜绝卡键
                except Exception:
                    pass
                print(f"[macro] {name} 播放结束", flush=True)

        threading.Thread(target=run, daemon=True).start()
        return f"开始播放 {name}（{len(plan)} 步，loop={loop}，speed={speed}，抖动±{int(jitter*100)}%）"

    def stop(self) -> str:
        if not self.playing:
            return "没有在播放"
        self._stop.set()
        return f"已停止 {self.playing}"

    # ------------------------------------------------------------ 本地热键
    def _hk_key_set(self, *combos: str) -> set:
        """解析 pynput 热键组合里的键名集合（'ctrl'/'f9'/'a'…）。

        用途：本机录制时把这些键**从宏里过滤掉** —— 否则「按热键停止录制」
        这个动作本身会被录成宏的最后两个 key 事件，回放时莫名其妙按一下热键。
        """
        names: set = set()
        if not combos:
            return names
        try:
            from pynput import keyboard as _kb
        except Exception:
            return names
        for combo in combos:
            if not combo:
                continue
            try:
                for k in _kb.HotKey.parse(combo.strip()):
                    nm = getattr(k, "name", None)
                    if nm:
                        names.add(nm)
                        continue
                    char = getattr(k, "char", None)
                    if char:
                        names.add(char)
                        continue
                    # ⛔ '<f8>' 这类功能键 parse 出的是 KeyCode(vk=0x77)（F8 的
                    #    虚拟键码，热键照常能用），但没有 name/char —— 绝不能
                    #    chr(vk)（0x79 是 F10 的 vk，却会被当成字母 'y'），
                    #    必须用 Key 枚举反查回键名。
                    vk = getattr(k, "vk", None)
                    if vk is not None:
                        # Key 枚举成员的 value 是 KeyCode 对象（不是 int），
                        # 它的 .value 才是 vk int
                        for kk in _kb.Key:
                            try:
                                if getattr(getattr(kk, "value", None),
                                           "vk", None) == vk:
                                    names.add(kk.name)
                                    break
                            except Exception:
                                pass
            except Exception:
                pass
        return names

    def bind_hotkeys(self, combo_record: str = "", combo_play: str = "") -> str:
        """完全脱离主控：被控端自己用热键录/放。传空串=不启用。

        ⛔ 可重入：先无条件解绑旧热键再绑新的（面板上改热键要即时生效，
           反复调用不能叠挂多个 GlobalHotKeys，否则按一次热键触发 N 次）。
        """
        # 先解绑旧的：哪怕这次传的是空串（=用户把热键清空了，也要真解绑）
        old = self._hotkeys
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
            self._hotkeys = None
        if not (combo_record or combo_play):
            self._hk_keys = set()
            return "已停用本地热键"
        try:
            from pynput import keyboard
        except Exception:
            return "热键需要 pynput"

        # 记录热键键名集合：录制 on_key 过滤用（停止热键不进宏）
        self._hk_keys = self._hk_key_set(combo_record, combo_play)

        def _rec():
            if self.recording:
                print("[macro]", self.record_stop(), flush=True)
            else:
                print("[macro]", self.record_start("local"), flush=True)

        def _play():
            if self.playing:
                print("[macro]", self.stop(), flush=True)
            elif self._last:
                print("[macro]", self.play(self._last), flush=True)

        m = {}
        if combo_record:
            m[combo_record] = _rec
        if combo_play:
            m[combo_play] = _play
        try:
            self._hotkeys = keyboard.GlobalHotKeys(m)
            self._hotkeys.daemon = True
            self._hotkeys.start()
            return f"本地热键已启用：{combo_record or '-'} 录 / {combo_play or '-'} 播"
        except Exception as e:
            self._hotkeys = None
            return f"热键注册失败：{e}"

    def snapshot(self) -> dict:
        return {"recording": self.recording, "playing": self.playing,
                "last": self._last, "dir": str(_dir()), "macros": self.list()}
