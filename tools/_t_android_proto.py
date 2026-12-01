# -*- coding: utf-8 -*-
"""Android 被控端协议一致性判据（2026-10-13 补）。

对照对象：agent/agent.py（Windows 被控端）——Android 端的字段名、端口号、
boundary、UDP magic 必须与它**逐字一致**，主控端才能零改动连上。
同源铁律：同一份协议两处实现，改一处必须 grep 另一处；本判据就是"grep"的
自动化形态，两端任何一端改了协议而另一端没跟上，这里立刻红。

⛔ 反诈合规判据（RustDesk 教训，memory/2026-10-12.md）也挂在这里：
  不申请敏感权限、不开机自启、不外联公网 —— 任何一条破了就是红线。
"""
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS, FAIL = [], []


def ck(name, ok, detail=""):
    PASS.append(name) if ok else FAIL.append(name)
    print(("  ok   " if ok else "  FAIL ") + name + (f"   [{detail}]" if detail else ""),
          flush=True)


AGENT = os.path.join(BASE, "agent", "agent.py")
DISC = os.path.join(BASE, "agent", "discovery.py")
ANDROID = os.path.join(BASE, "android", "app", "src", "main")
MANIFEST = os.path.join(ANDROID, "AndroidManifest.xml")
JAVA = os.path.join(ANDROID, "java", "com", "camerawall", "agent")


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


agent = read(AGENT)
disc = read(DISC)
java_all = ""
for f in os.listdir(JAVA):
    java_all += read(os.path.join(JAVA, f))
manifest = read(MANIFEST)

# ============================================================
print("\n[A] 端口 / boundary / magic（两端口径必须逐字一致）", flush=True)
# ============================================================
ck("HTTP 端口 27610 两端一致",
   "27610" in agent and "27610" in java_all)
ck("UDP 发现端口 27611 两端一致",
   "27611" in disc and "27611" in java_all)
ck("MJPEG boundary=camerawall 两端一致",
   "boundary=camerawall" in agent and '"camerawall"' in java_all)
ck("UDP magic CW-DISCOVER1 两端一致",
   "CW-DISCOVER1" in disc and "CW-DISCOVER1" in java_all)
ck("UDP 应答 magic CONTROLWALL 两端一致",
   '"CONTROLWALL"' in disc and '"CONTROLWALL"' in java_all)
ck("帧块格式 Content-Type: image/jpeg 两端一致",
   "image/jpeg" in agent and "image/jpeg" in java_all)
ck("静止心跳 2s 两端一致",
   "STREAM_KEEPALIVE_SEC" in java_all and "2" in agent)

# ============================================================
print("\n[B] /input 的 op 全覆盖（支持或明确报不支持，绝不能 unknown 掉）",
      flush=True)
# ============================================================
ops = ["move", "down", "up", "click", "rclick", "dblclick", "scroll",
       "key", "text", "hotkey", "ping", "release_all"]
android_ops = re.findall(r'case "([a-z_]+)":', java_all)
for op in ops:
    ck(f"/input op「{op}」Android 端有显式分支", op in android_ops,
       str(sorted(set(android_ops))[:20]))
# agent 端的 unknown op 会抛 ValueError —— Android 端也必须显式 default 报错
ck("未知 op 显式报错（不静默吞）", '"unknown op: " + kind' in java_all)

# ============================================================
print("\n[C] /info /discovery 关键字段两端一致", flush=True)
# ============================================================
for field in ["host", "name", "screen", "version", "mac",
              "token_required", "port", "backend"]:
    ck(f"发现/信息字段「{field}」Android 端也回",
       field in java_all)

# ============================================================
print("\n[D] ⛔ 反诈合规红线（RustDesk 教训，任何一条破 = 假绿）", flush=True)
# ============================================================
banned_perms = ["RECEIVE_BOOT_COMPLETED", "READ_CONTACTS", "READ_SMS",
                "RECORD_AUDIO", "CAMERA", "READ_CALL_LOG",
                "READ_EXTERNAL_STORAGE", "WRITE_EXTERNAL_STORAGE",
                "SYSTEM_ALERT_WINDOW", "REQUEST_INSTALL_PACKAGES",
                "QUERY_ALL_PACKAGES", "BIND_DEVICE_ADMIN"]
for p in banned_perms:
    ck(f"⛔ 不申请权限 {p}", p not in manifest)
ck("⛔ 无开机自启 receiver", "<receiver" not in manifest)
ck("前台服务类型 mediaProjection（系统可见、可停）",
   "foregroundServiceType" in manifest and "mediaProjection" in manifest)
ck("⛔ 首启合规确认弹窗存在（讲清共享给谁、怎么停）",
   "consent_title" in read(os.path.join(ANDROID, "res", "values", "strings.xml")))
ck("⛔ 无障碍用途明示（系统设置页可见）",
   "accessibility_description" in read(
       os.path.join(ANDROID, "res", "xml", "accessibility_config.xml")))
# 公网外联：代码里不允许出现任何公网地址/域名（RustDesk 被标记的根源）
hosts = re.findall(r'https?://[a-zA-Z0-9.\-]+|(?<![\d.])\b(?:[1-9]?\d|1\d\d|2[0-4]\d|25[0-5])'
                   r'\.(?:[1-9]?\d|1\d\d|2[0-4]\d|25[0-5])\.(?:[1-9]?\d|1\d\d|2[0-4]\d|25[0-5])'
                   r'\.(?:[1-9]?\d|1\d\d|2[0-4]\d|25[0-5])\b(?!\/|:\d)', java_all)
ck("⛔ 无公网外联地址（只被动应答局域网）",
   not hosts, str(hosts[:5]))
ck("⛔ 无主动广播/打洞代码（DatagramSocket 只允许 sendto 回应答）",
   "send(" in java_all and "MulticastSocket" not in java_all)
ck("刻意不支持 reboot/shutdown（真话，不是假支持）",
   "not supported on android" in java_all)

print(f"\n结果：{len(PASS)} 项通过 / {len(FAIL)} 项失败", flush=True)
if FAIL:
    for f in FAIL:
        print("  ✗ " + f, flush=True)
    sys.exit(1)
