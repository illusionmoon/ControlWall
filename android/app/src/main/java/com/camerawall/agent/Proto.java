package com.camerawall.agent;

/**
 * 协议常量 —— 字段名/端口号/boundary 必须与 agent/agent.py 完全一致，
 * 改这里之前先 grep agent/agent.py 里的同名值（同源铁律）。
 */
final class Proto {
    private Proto() {}

    /** 控制端口（HTTP），与 Windows 被控端一致。 */
    static final int HTTP_PORT = 27610;
    /** 发现端口（UDP 广播应答），与 Windows 被控端一致。 */
    static final int UDP_PORT = 27611;
    /** MJPEG multipart boundary，与 agent.py /stream 一致。 */
    static final String BOUNDARY = "camerawall";
    /** 协议版本号（主控端据此提示版本不匹配）。 */
    static final int VERSION = 1;
    /** UDP 发现请求的 magic，与 agent/discovery.py 一致。 */
    static final byte[] DISCOVER_MAGIC = "CW-DISCOVER1".getBytes();
    /** 静止心跳间隔（秒）：画面没变时定期重发当前帧，主控端 3s 没帧会判死。 */
    static final int STREAM_KEEPALIVE_SEC = 2;
    /** 推流写循环的空闲检查间隔（秒）：踢人/停止共享后最多这时长内退出。 */
    static final int STREAM_POLL_MS = 10;
    /** 默认画质（JPEG 质量）与帧率，与 agent 默认一致。 */
    static final int DEFAULT_FPS = 8;
    static final int DEFAULT_QUALITY = 75;
    static final int MIN_QUALITY = 40;
    static final int MAX_QUALITY = 95;
    /** 帧率上限：手机 CPU 编码吃紧，别让一个客户端把设备拖垮。 */
    static final int MAX_FPS = 30;
}
