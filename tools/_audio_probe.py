# -*- coding: utf-8 -*-
"""实测被控端 WASAPI loopback 采集系统声音 3 秒：
验证 ① 找得到默认输出设备的 loopback 版本 ② 采到的不是全零（机器正在出声时）。
"""
import pyaudiowpatch as pyaudio
import time

pa = pyaudio.PyAudio()

# 找默认输出设备，然后找它的 WASAPI loopback 形态
dev = pa.get_default_output_device_info()
print("默认输出:", dev["name"], dev["index"])

loop = None
# 必须精确对应默认输出设备：机器可能有多块"扬声器 (3-…/4-…)"，
# 拿错一个就是静默的（实测踩过：0 个回调）。
# ⛔ info['hostApi'] 是 int 不是 'WASAPI' 字符串，别拿它过滤。
for i in range(pa.get_device_count()):
    info = pa.get_device_info_by_index(i)
    if info.get("isLoopbackDevice") and dev["name"] in info["name"]:
        loop = info
        break

if loop is None:
    print("没找到 loopback 设备！")
    raise SystemExit(1)
print("loopback:", loop["name"], "channels", loop["maxInputChannels"],
      "rate", loop["defaultSampleRate"])

CH = 2
RATE = 48000
CHUNK = 960            # 20ms
total = 0
peak = 0
frames = 0


def cb(data, frame_count, time_info, status):
    global total, peak, frames
    total += len(data)
    frames += 1
    b = abs(max(data[:800])) if data else 0
    try:
        m = max(abs(int.from_bytes(data[i:i + 2], "little", signed=True))
                for i in range(0, min(len(data), 4000), 8))
        peak = max(peak, m)
    except Exception:
        pass
    return (data, pyaudio.paContinue)


stream = pa.open(format=pyaudio.paInt16, channels=CH, rate=RATE, input=True,
                 input_device_index=loop["index"], frames_per_buffer=CHUNK,
                 stream_callback=cb)
stream.start_stream()
t0 = time.time()


def beep():
    time.sleep(0.3)
    for f in (880, 1175, 880):
        if time.time() - t0 > 3.0:
            return
        import winsound
        winsound.Beep(f, 400)


import threading
threading.Thread(target=beep, daemon=True).start()
while time.time() - t0 < 3.0:
    time.sleep(0.1)
stream.stop_stream()
stream.close()
pa.terminate()
print(f"3 秒采集：{frames} 个回调，{total} 字节，峰值样本 {peak}")
print("结论：", "有声（正常）" if peak > 100 else
      "全零/极小 —— 系统当前没在放声音，或采集失败")
