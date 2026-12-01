package com.camerawall.agent;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketException;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * HTTP 27610 —— 端点与字段名对齐 agent/agent.py，主控端零改动可连：
 *
 *   GET  /stream?fps=N&scale=X&token=  multipart/x-mixed-replace; boundary=camerawall
 *   GET  /info   /status   /peers
 *   POST /input   /config   /peers(kick)   /power   /clipboard
 *
 * token 口径与 agent 一致：GET 走 query、POST 走 JSON 体 token 字段。
 */
final class HttpServer {
    private static final String TAG = "CW-Http";

    /** CORS 与 agent/agent.py 同款（省得主控端浏览器侧调用被拦）。 */
    private static final Map<String, String> CORS = new HashMap<>();
    static {
        CORS.put("Access-Control-Allow-Origin", "*");
        CORS.put("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
        CORS.put("Access-Control-Allow-Headers", "Content-Type");
    }

    private ServerSocket mSock;
    private ExecutorService mPool;
    /** 所有在途连接，stop() 时统一关闭。按 socket 身份登记（Set），
     *  避免拿远端端口当 key 导致不同连接碰撞、漏关 socket。 */
    private final Set<Socket> mConns = ConcurrentHashMap.newKeySet();
    private volatile boolean mRunning;
    private final ScreenService mSvc;

    HttpServer(ScreenService svc) { mSvc = svc; }

    synchronized boolean start() {
        if (mRunning) return true;
        try {
            mSock = new ServerSocket();
            mSock.setReuseAddress(true);
            mSock.bind(new InetSocketAddress(Proto.HTTP_PORT), 16);
        } catch (Exception e) {
            android.util.Log.e(TAG, "bind 27610 failed", e);
            return false;
        }
        mRunning = true;
        mPool = Executors.newCachedThreadPool(r -> {
            Thread t = new Thread(r, "cw-http");
            t.setDaemon(true);
            return t;
        });
        Thread acc = new Thread(() -> {
            while (mRunning) {
                try {
                    Socket s = mSock.accept();
                    s.setTcpNoDelay(true);          // ⛔ 两端关 Nagle（agent 铁律）
                    mPool.execute(() -> serve(s));
                } catch (Exception e) {
                    if (mRunning) android.util.Log.w(TAG, "accept: " + e);
                }
            }
        }, "cw-accept");
        acc.setDaemon(true);
        acc.start();
        return true;
    }

    synchronized void stop() {
        mRunning = false;
        for (Socket s : mConns) tryClose(s);
        mConns.clear();
        if (mSock != null) try { mSock.close(); } catch (Exception ignored) {}
        mSock = null;
        if (mPool != null) { mPool.shutdownNow(); mPool = null; }
    }

    // ------------------------------------------------------------ 请求解析
    private static final class Req {
        String method, path;
        Map<String, String> query = new HashMap<>();
        Map<String, String> headers = new HashMap<>();
        byte[] body = new byte[0];
    }

    private void serve(Socket s) {
        mConns.add(s);
        try {
            s.setSoTimeout(15000);                    // 读超时：死连接 15s 内回收
            InputStream in = s.getInputStream();
            Req rq = parse(in);
            if (rq == null) { tryClose(s); return; }
            switch (rq.path) {
                case "/stream":
                    if (!tokOk(rq)) { json(s, err("bad token"), 403); break; }
                    stream(s, rq);
                    break;
                case "/info":
                    json(s, mSvc.infoJson(), 200);
                    break;
                case "/status":
                    if (!tokOk(rq)) { json(s, err("bad token"), 403); break; }
                    json(s, mSvc.statusJson(), 200);
                    break;
                case "/peers":
                    if (rq.method.equals("GET")) {
                        if (!tokOk(rq)) { json(s, err("bad token"), 403); break; }
                        json(s, mSvc.peersJson(), 200);
                    } else {
                        JSONObject op = bodyJson(rq);
                        if (!mSvc.tokOk(op.optString("token", ""))) {
                            json(s, err("bad token"), 403); break;
                        }
                        json(s, mSvc.kickPeer(op), 200);
                    }
                    break;
                case "/input":
                case "/config":
                case "/power":
                case "/clipboard": {
                    if (rq.method.equals("OPTIONS")) { json(s, ok(), 200); break; }
                    JSONObject op = bodyJson(rq);
                    if (!mSvc.tokOk(op.optString("token", ""))) {
                        json(s, err("bad token"), 403); break;
                    }
                    switch (rq.path) {
                        case "/input":     json(s, mSvc.handleInput(op), 200); break;
                        case "/config":    json(s, mSvc.handleConfig(op), 200); break;
                        case "/power":     json(s, mSvc.handlePower(op), 200); break;
                        case "/clipboard": json(s, mSvc.handleClipboard(op), 200); break;
                    }
                    break;
                }
                default:
                    // /file /exec /audio 等 Windows 端才有：明确说没有，别 404
                    json(s, err("not supported on android"), 501);
            }
        } catch (IOException ignored) {   // SocketException 是其子类，一个 catch 就够
        } catch (Exception e) {
            android.util.Log.w(TAG, "serve: " + e);
        } finally {
            mConns.remove(s);
            tryClose(s);
        }
    }

    private Req parse(InputStream in) throws IOException {
        String line = readLine(in);
        if (line == null || line.isEmpty()) return null;
        String[] parts = line.split(" ");
        if (parts.length < 2) return null;
        Req rq = new Req();
        rq.method = parts[0].toUpperCase(Locale.US);
        String uri = parts[1];
        int q = uri.indexOf('?');
        rq.path = q >= 0 ? uri.substring(0, q) : uri;
        if (q >= 0) {
            for (String kv : uri.substring(q + 1).split("&")) {
                int e = kv.indexOf('=');
                if (e > 0) rq.query.put(URLDecoder.decode(kv.substring(0, e), "UTF-8"),
                        URLDecoder.decode(kv.substring(e + 1), "UTF-8"));
            }
        }
        String h;
        int contentLen = 0;
        while ((h = readLine(in)) != null && !h.isEmpty()) {
            int c = h.indexOf(':');
            if (c > 0) {
                String k = h.substring(0, c).trim().toLowerCase(Locale.US);
                String v = h.substring(c + 1).trim();
                rq.headers.put(k, v);
                if (k.equals("content-length")) {
                    try { contentLen = Integer.parseInt(v); } catch (NumberFormatException ignored) {}
                }
            }
        }
        if (contentLen > 0 && contentLen < 4 * 1024 * 1024) {
            rq.body = new byte[contentLen];
            int off = 0;
            while (off < contentLen) {
                int n = in.read(rq.body, off, contentLen - off);
                if (n < 0) break;
                off += n;
            }
        }
        return rq;
    }

    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream(64);
        int c;
        while ((c = in.read()) >= 0) {
            if (c == '\n') break;
            if (c != '\r') b.write(c);
        }
        return new String(b.toByteArray(), StandardCharsets.UTF_8);
    }

    private static JSONObject bodyJson(Req rq) {
        try {
            return new JSONObject(new String(rq.body, StandardCharsets.UTF_8));
        } catch (Exception e) {
            return new JSONObject();
        }
    }

    private boolean tokOk(Req rq) {
        return mSvc.tokOk(rq.query.getOrDefault("token", ""));
    }

    // ------------------------------------------------------------ 响应工具
    private static void json(Socket s, JSONObject o, int code) throws IOException {
        byte[] body = o.toString().getBytes(StandardCharsets.UTF_8);
        OutputStream out = s.getOutputStream();
        out.write(("HTTP/1.1 " + code + " OK\r\n").getBytes(StandardCharsets.US_ASCII));
        out.write("Content-Type: application/json; charset=utf-8\r\n".getBytes(StandardCharsets.US_ASCII));
        for (Map.Entry<String, String> e : CORS.entrySet())
            out.write((e.getKey() + ": " + e.getValue() + "\r\n").getBytes(StandardCharsets.US_ASCII));
        out.write(("Content-Length: " + body.length + "\r\n\r\n")
                .getBytes(StandardCharsets.US_ASCII));
        out.write(body);
        out.flush();
    }

    private static JSONObject ok() { return new JSONObject(); }
    private static JSONObject err(String msg) {
        JSONObject o = new JSONObject();
        try { o.put("error", msg); } catch (Exception ignored) {}
        return o;
    }

    // ------------------------------------------------------------ /stream
    private void stream(Socket s, Req rq) throws IOException {
        CaptureEngine cap = mSvc.capture();
        PeerRegistry.Peer peer = mSvc.registerPeer(
                s.getInetAddress().getHostAddress(), rq.query);
        if (peer == null) { json(s, err("capture not started"), 503); return; }
        mSvc.audit("stream_open", peer);
        OutputStream out = s.getOutputStream();
        StringBuilder head = new StringBuilder("HTTP/1.1 200 OK\r\n")
                .append("Content-Type: multipart/x-mixed-replace; boundary=")
                .append(Proto.BOUNDARY).append("\r\n")
                .append("Cache-Control: no-cache\r\n");
        for (Map.Entry<String, String> e : CORS.entrySet())
            head.append(e.getKey()).append(": ").append(e.getValue()).append("\r\n");
        head.append("\r\n");
        out.write(head.toString().getBytes(StandardCharsets.US_ASCII));
        out.flush();
        mConns.add(s);

        long interval = peer.fps > 0 ? 1000L / peer.fps : 125L;
        long lastPush = System.currentTimeMillis();
        int last = -1;
        try {
            while (mSvc.isSharing()) {
                if (peer.kicked) { mSvc.audit("stream_kicked", peer); break; }
                long now = System.currentTimeMillis();
                int seq = cap.seq();
                byte[] f = cap.latestJpeg();
                if (f == null || (seq == last && now - lastPush < Proto.STREAM_KEEPALIVE_SEC * 1000L)) {
                    Thread.sleep(Proto.STREAM_POLL_MS);
                    continue;
                }
                // 新帧受该客户端的 fps 限速；心跳(静止重发)不受
                if (seq != last && now - lastPush < interval) {
                    Thread.sleep(Proto.STREAM_POLL_MS);
                    continue;
                }
                last = seq;
                lastPush = now;
                StringBuilder blk = new StringBuilder("--").append(Proto.BOUNDARY)
                        .append("\r\nContent-Type: image/jpeg\r\nContent-Length: ")
                        .append(f.length).append("\r\n\r\n");
                out.write(blk.toString().getBytes(StandardCharsets.US_ASCII));
                out.write(f);
                out.write("\r\n".getBytes(StandardCharsets.US_ASCII));
                out.flush();
            }
        } catch (InterruptedException ignored) {
        } catch (IOException e) {
            // 主控端断开 —— 正常路径
        } finally {
            mSvc.unregisterPeer(peer);
            mSvc.audit("stream_close", peer);
        }
    }

    static void tryClose(Socket s) {
        try { s.close(); } catch (Exception ignored) {}
    }

    // suppressed: JSONArray 只在此类用到，防未使用告警
    @SuppressWarnings("unused")
    private static void touch(JSONArray a) { }
}
