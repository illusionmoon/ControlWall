package com.camerawall.agent;

import org.json.JSONObject;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.SocketException;
import java.util.Enumeration;

/**
 * UDP 27611 发现应答 —— 被动应答，绝不主动广播/打洞/上报。
 * 协议与 agent/discovery.py 一致：
 *   主控发  b"CW-DISCOVER1\n<token>"
 *   被控回  {"magic":"CONTROLWALL","name":..,"host":..,"ip":..,"port":27610,
 *            "screen":[w,h],"backend":"android","version":1,"mac":..}
 *   带口令的机器口令不对时只回 {"magic":"CONTROLWALL","token_required":true,...}
 */
final class DiscoveryResponder {
    private static final String TAG = "CW-Discovery";
    private DatagramSocket mSock;
    private Thread mThread;
    private volatile boolean mRunning;
    private final ScreenService mSvc;

    DiscoveryResponder(ScreenService svc) { mSvc = svc; }

    synchronized boolean start() {
        if (mRunning) return true;
        try {
            mSock = new DatagramSocket(null);
            mSock.setReuseAddress(true);
            mSock.bind(new InetSocketAddress(Proto.UDP_PORT));
        } catch (Exception e) {
            android.util.Log.w(TAG, "bind 27611 failed: " + e);
            return false;
        }
        mRunning = true;
        mThread = new Thread(this::loop, "cw-discovery");
        mThread.setDaemon(true);
        mThread.start();
        return true;
    }

    synchronized void stop() {
        mRunning = false;
        if (mSock != null) { mSock.close(); mSock = null; }
        mThread = null;
    }

    boolean running() { return mRunning; }

    private void loop() {
        byte[] buf = new byte[512];
        while (mRunning) {
            DatagramPacket pkt = new DatagramPacket(buf, buf.length);
            try {
                mSock.receive(pkt);
            } catch (Exception e) {
                break;   // socket closed
            }
            try {
                String req = new String(pkt.getData(), pkt.getOffset(),
                        pkt.getLength(), "UTF-8");
                if (!req.startsWith("CW-DISCOVER1")) continue;
                String tok = req.length() > "CW-DISCOVER1".length()
                        ? req.substring("CW-DISCOVER1".length())
                        .replace("\n", "").trim() : "";
                JSONObject body = mSvc.discoveryReply(pkt.getAddress().getHostAddress(),
                        tok);
                byte[] out = body.toString().getBytes("UTF-8");
                mSock.send(new DatagramPacket(out, out.length,
                        pkt.getAddress(), pkt.getPort()));
            } catch (Exception e) {
                // 单包失败继续收，不让发现线程死掉
            }
        }
    }

    /** 取一块非回环 IPv4 的 MAC（主控端 WOL 用）。 */
    static String localMac() {
        try {
            Enumeration<NetworkInterface> nis = NetworkInterface.getNetworkInterfaces();
            while (nis.hasMoreElements()) {
                NetworkInterface ni = nis.nextElement();
                if (ni.isLoopback() || ni.isVirtual() || !ni.isUp()) continue;
                byte[] mac = ni.getHardwareAddress();
                if (mac == null || mac.length != 6) continue;
                StringBuilder sb = new StringBuilder();
                for (byte b : mac) sb.append(String.format("%02x:", b));
                return sb.substring(0, sb.length() - 1);
            }
        } catch (SocketException ignored) {}
        return "";
    }

    static String lanIp() {
        try {
            Enumeration<NetworkInterface> nis = NetworkInterface.getNetworkInterfaces();
            while (nis.hasMoreElements()) {
                NetworkInterface ni = nis.nextElement();
                if (ni.isLoopback() || !ni.isUp()) continue;
                Enumeration<InetAddress> addrs = ni.getInetAddresses();
                while (addrs.hasMoreElements()) {
                    InetAddress a = addrs.nextElement();
                    if (!a.isLoopbackAddress() && a.getAddress().length == 4) {
                        return a.getHostAddress();
                    }
                }
            }
        } catch (Exception ignored) {}
        return "";
    }
}
