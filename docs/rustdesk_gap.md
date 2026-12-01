# RustDesk 功能对照：已对齐 / 缺失 / 刻意不做

> 盘点日期：2026-10-12
> 参照：RustDesk 1.4.x（AGPL-3.0，客户端 + 自建 hbbs/hbbr）
> 方法：全仓 grep 代码与路由，不靠记忆。缺口结论都落到具体文件/行号。

## 0. 定位差异（先说清楚，别拿错尺子）

| | RustDesk | 我们 |
|---|---|---|
| 场景 | 跨公网、异地、有人值守/无人值守运维 | **一个局域网内 1 台主控 ↔ N 台被控** |
| 拓扑 | ID 服务器 + 中继，P2P 优先 | **直连，无中间服务器** |
| 连接凭据 | 随机 ID + 临时/固定密码 | 手动添加 IP:端口（+ 可选 token / OTP） |

结论：RustDesk 的「ID 直连 / 中继穿越 / 账号地址簿」这套是**公网场景的产物，我们不该抄**。
真正值得抄的是「单条会话里还能干多少事」和「被控端的可见性与可控性」这两块。

---

## 1. 已经对齐（甚至更强）

| RustDesk 能力 | 我们的实现 | 位置 |
|---|---|---|
| 键鼠全接管、滚轮、快捷键透传 | 有，**且更强**：`WH_KEYBOARD_LL` 低级钩子掐断系统热键（Win/Alt+Tab/Alt+F4/Esc 全归被控端） | `gui/kbhook.py`、`gui/remote.py:19` |
| 多显示器切换 | `POST /config {"monitor":N}`，-1=全部屏，越界报错 | `agent/monitors.py` |
| 画质 / 帧率 / 分辨率档位 | 清晰度 4 档 + 流畅度 15/30/60fps + 按显示尺寸降档 | `gui/remote.py:1188-1215`、`gui/view.py:366` |
| 隐私模式（黑屏） | 只推纯黑帧 | `gui/remote.py:1267` |
| 远程锁屏/注销/重启/关机 | `POST /power`，强制/倒计时/二次确认 | `agent/agent.py` `_power_do` |
| 剪贴板双向（文本+图片） | `CF_UNICODETEXT` + `CF_DIB` + `PNG` | `GET/POST /clipboard` |
| 文件传输 | 拖拽上传 + 进度/速度/剩余时间/可取消 + **被控端核对实收字节** | `POST /file` |
| 反向取文件 | 有（浏览远端目录后拉取） | `/file/list`、`/file/get` |
| 会话录制 | MJPEG 直写 AVI，不二次编码 | `gui/recorder.py` |
| 远程声音 | WASAPI loopback → `/audio` → PortAudio | `agent/agent.py:2953` |
| 无人值守 / 开机自启 / 后台托盘 | Run 键 + `--startup` 静默 + 路径自愈 | `agent/autostart.py` |
| Ctrl+Alt+Del | `sas.dll!SendSAS`，失败退回安全界面并如实回执 | `POST /sas` |
| WOL 远程唤醒 | MAC 上报 + 跨网段广播 + 二次过滤虚拟网卡 | `agent/wol.py`、`gui/wol.py` |
| 一次性授权码 | 6 位 OTP，用完即废 | `POST /otp` |

---

## 2. 缺失（按优先级排）

### P0 — 局域网 1 控 N 的日常会真撞到

**① 远程命令行（跑一条命令 / 拿回回显）**
- 现状：`agent/agent.py:3497-3558` 的 POST 路由只有 `/backend /fault /file /macro /config /otp /sas /power /clipboard`，**没有任何执行入口**。
- 痛点：想在 3 台机器上跑 `ipconfig` 或重启某个服务，现在只能开 3 个控制窗手动敲。
- 建议：`POST /exec {"cmd": [...], "shell": "cmd"|"ps", "timeout": 30}` → 返回 `{"rc", "stdout", "stderr", "truncated"}`。
  - 走 `subprocess.run(..., capture_output=True, timeout=..., creationflags=CREATE_NO_WINDOW)`；
  - ⛔ **必须复用 `/input` 的 token 校验口径**，且**默认关闭**（cfg `allow_exec=false`），被控端面板显式开关；
  - ⛔ 禁止 shell=True 拼字符串（用参数数组）；超时后 `kill()` 整棵进程树；输出截断上限（如 64KB）。
- 判据（照本项目铁律）：**系统 API 全换成记录器**，断言"收到什么命令 + 回了什么"，绝不在判据里真跑 `shutdown` 之类。

**② 被控端「谁在连我」的可见性 + 连接审计日志**
- 现状：`_stream_clients`（`agent.py:826`）只暴露一个计数（`/perf` 的 `stream_clients`），**UI 上看不到来源 IP、看不到谁在控制**。
- 痛点：被控端 27610 常年被墙拉流（memory 里就有"测空闲 CPU 要先 netstat"的坑），但被控机面前的人完全不知道有几路、从哪来。
- 建议：
  - `/status` 或新 `/peers` 返回每路 `{id, peer_ip, kind: stream|control, since, fps, monitor}`；
  - 被控端面板/托盘 tooltip 显示「N 路观看 · M 路控制」，可一键踢掉某路；
  - 追加式审计日志 `logs/connections.log`（时间、来源 IP、动作、时长），可关。
- 判据：起两路流 → 断言 `/peers` 里两条且 peer_ip 与来源一致；踢掉一路 → 断言只剩一条且对端真的断开。

### P1 — 安全与可控，值得有

**③ 来源 IP 白名单**
- 现状：只有 token 一道，没有来源限制。任何人扫到 27610 就能「看」画面（`/stream` 是否要 token？需确认口径）。
- 建议：cfg `allow_ips`（支持 CIDR），不匹配直接 403；与 token 是**两道独立的门**，别互相替代。

**④ 屏蔽被控端本机输入（照 RustDesk「输入锁定」）**
- 建议：`BlockInput(True)`，需要管理员权限，且 **Ctrl+Alt+Del 可解除**（Windows 保证的逃生门）。
- ⛔ 风险：和我们踩过的"卡键"是同一类 —— 必须保证**异常路径一定解锁**（try/finally + 退出时 + 断流时 + 看门狗兜底），否则把被控机的人锁死在机器外面。
- 判据：开启后断言 `GetAsyncKeyState` 对本机按键无响应；**异常注入后必须处于已解锁态**。

**⑤ 反向取文件的开关**
- RustDesk 有 host 侧「禁止从被控端拷回文件」的权限位。我们有 `从被控端取文件…`，但没有开关。
- 建议：cfg `allow_fetch=false` 默认关，需要时开；关掉时 `/file/get` 返回 403 且 UI 置灰并写明原因（照 WOL 没 MAC 时置灰的写法）。

### P2 — 锦上添花

| 项 | 说明 |
|---|---|
| 文件夹传输 | 现在只能多文件；建议主控端打包 zip 再走同一条 `/file` 通道，被控端可选自动解压 |
| 断点续传 | `/file` 加 `?offset=`，失败后续传而非重头来 |
| 双窗格文件管理器 | 现在是「浏览远端目录 → 下载」，没有本地↔远程对照 |
| 文字聊天窗 | RustDesk 有。局域网自用场景价值低，优先级最低 |
| 关被控端显示器 | `SendMessage(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)`，省电+隐私；和隐私模式（只黑帧但屏还亮）不是一回事 |

---

## 3. 架构差异，刻意不做（别当缺口）

| RustDesk 有 | 我们不做 | 理由 |
|---|---|---|
| 随机 ID + 公网直连 | ❌ | 我们无中间服务器、纯局域网，这是**优势**（也是不会被反诈误伤的原因） |
| 中继穿越 NAT | ❌ | 超出定位 |
| 账号 / 地址簿云同步 | ❌ | hosts.json 导入导出已够 |
| UAC 与安全桌面下可操作 | ❌ | 需内核驱动（SendInput 是用户态，到不了安全桌面）。README「已知边界」已明确 |
| H.264 / AV1 硬件编码 | ❌ | 我们是 MJPEG：延迟低、可直接写 AVI、CPU 可控。千兆局域网下换编码是重写采集+解码链路，收益不抵风险 |

---

## 4. 另附：RustDesk 的工程做法里，有两处我们还没对齐

1. **版本协商**：我们 `VERSION = 1`（`agent/agent.py:189`）只是报个数，**没有主控端/被控端版本不匹配的提示**。
   三台机器 exe 升级不同步是现实坑（新版调了旧版没有的 API 会静默失败）。
   建议：`/info` 带回 `min_client_version`，主控端握手时比对，不匹配就在状态栏提示「被控端版本过旧，建议升级」——
   别直接拒绝连接（局域网里"能看"比"版本一致"重要）。
2. **被控端主动断开 / 踢人**：被控机面前的人现在只能整个退出程序，不能只掐掉某一路。
   和 ② 是同一块工作，一起做。
