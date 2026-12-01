package com.camerawall.agent;

import org.json.JSONObject;

import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 观看者注册表 —— 对齐 agent/agent.py 的 _stream_clients + /peers 语义：
 *  - 每一路连接登记：自增 id、来源 IP、请求的 fps/scale、接入时间
 *  - /peers GET 返回快照；POST {"op":"kick","id":N} 踢单路
 *  - 踢单路的实现：close 那一路的 socket，写循环 write() 抛 IOException
 *    自然退出并注销（跟 agent 的语义一致）
 */
final class PeerRegistry {
    static final class Peer {
        final int id;
        final String ip;
        final long at = System.currentTimeMillis();
        volatile int fps;
        volatile double scale;
        /** 踢单路后写循环立刻退出；置位即可，不必动 socket。 */
        volatile boolean kicked;
        Peer(int id, String ip, int fps, double scale) {
            this.id = id; this.ip = ip; this.fps = fps; this.scale = scale;
        }
    }

    private final Map<Integer, Peer> mPeers = new ConcurrentHashMap<>();
    private final AtomicInteger mNextId = new AtomicInteger(1);

    Peer register(String ip, int fps, double scale) {
        Peer p = new Peer(mNextId.getAndIncrement(), ip, fps, scale);
        mPeers.put(p.id, p);
        return p;
    }

    void unregister(Peer p) {
        if (p != null) mPeers.remove(p.id);
    }

    int count() { return mPeers.size(); }

    JSONObject snapshot(boolean tokenRequired) {
        JSONObject o = new JSONObject();
        try {
            o.put("token_required", tokenRequired);
            o.put("n", mPeers.size());
            org.json.JSONArray arr = new org.json.JSONArray();
            for (Peer p : mPeers.values()) {
                JSONObject e = new JSONObject();
                e.put("id", p.id);
                e.put("peer", p.ip);
                e.put("kind", "view");
                e.put("fps", p.fps);
                e.put("scale", p.scale);
                e.put("secs", (System.currentTimeMillis() - p.at) / 1000);
                arr.put(e);
            }
            o.put("peers", arr);
        } catch (Exception ignored) {}
        return o;
    }

    /** 踢单路。返回被踢的条目，没有这个 id 返回 null。 */
    Peer kick(int id) {
        Peer p = mPeers.get(id);
        if (p != null) p.kicked = true;
        return p;
    }
}
