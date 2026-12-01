package com.camerawall.agent;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.IBinder;
import android.util.DisplayMetrics;
import android.view.WindowManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.Map;

/**
 * 屏幕共享前台服务：采集 + HTTP + UDP 发现都由它串起。
 *
 * ⛔ 反诈合规（必须保持的三条，改代码别破坏）：
 *  1. 服务只能由用户在 MainActivity 里显式点"开启"启动（bind 着
 *     MediaProjection 的系统授权结果）—— 没有开机自启、没有静默启动；
 *  2. 前台通知常驻、点按直达停止按钮 —— 用户随时可见随时可停；
 *  3. 只监听局域网（UDP 27611 被动应答 + TCP 27610），无公网 ID / 中继 / 穿透。
 */
public class ScreenService extends Service {
    private static final String TAG = "CW-Service";
    static final String ACTION_START = "com.camerawall.agent.START";
    static final String ACTION_STOP = "com.camerawall.agent.STOP";
    private static final String CHANNEL_ID = "sharing";

    private CaptureEngine mCapture;
    private HttpServer mHttp;
    private DiscoveryResponder mDiscovery;
    private PeerRegistry mPeers;
    private volatile boolean mSharing;
    private volatile String mToken = "";
    private volatile String mName = "";

    @Override
    public IBinder onBind(Intent intent) { return null; }

    @Override
    public void onCreate() {
        super.onCreate();
        mCapture = new CaptureEngine();
        mPeers = new PeerRegistry();
        mHttp = new HttpServer(this);
        mDiscovery = new DiscoveryResponder(this);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : "";
        if (ACTION_STOP.equals(action)) {
            stopSharing();
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_START.equals(action)) {
            mToken = intent.getStringExtra("token") == null ? "" : intent.getStringExtra("token");
            mName = intent.getStringExtra("name") == null ? "" : intent.getStringExtra("name");
            android.content.Intent data = intent.getParcelableExtra("data");
            if (data == null) { stopSelf(); return START_NOT_STICKY; }
            MediaProjectionManager pm = (MediaProjectionManager)
                    getSystemService(Context.MEDIA_PROJECTION_SERVICE);
            MediaProjection mp = pm.getMediaProjection(
                    intent.getIntExtra("result_code", 0), data);
            if (mp == null) { stopSelf(); return START_NOT_STICKY; }
            DisplayMetrics dm = new DisplayMetrics();
            WindowManager w = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
            w.getDefaultDisplay().getRealMetrics(dm);
            // scale=0.5 起步：手机全尺寸 JPEG 单帧太大，局域网 WiFi 吃力
            int vw = Math.max(320, dm.widthPixels / 2);
            int vh = Math.max(240, dm.heightPixels / 2);
            if (!mCapture.start(mp, vw, vh)) {
                stopSelf();
                return START_NOT_STICKY;
            }
            mSharing = true;
            mHttp.start();
            mDiscovery.start();
            startForegroundInternal();
        }
        return START_NOT_STICKY;
    }

    private void startForegroundInternal() {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26) {
            nm.createNotificationChannel(new NotificationChannel(CHANNEL_ID,
                    getString(R.string.notif_channel),
                    NotificationManager.IMPORTANCE_LOW));
        }
        Intent open = new Intent(this, MainActivity.class);
        PendingIntent pOpen = PendingIntent.getActivity(this, 1, open,
                PendingIntent.FLAG_IMMUTABLE);
        Intent stop = new Intent(this, ScreenService.class).setAction(ACTION_STOP);
        PendingIntent pStop = PendingIntent.getService(this, 2, stop,
                PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        b.setSmallIcon(R.drawable.ic_fg)
                .setContentTitle(getString(R.string.notif_title))
                .setContentText(getString(R.string.notif_text_idle))
                .setContentIntent(pOpen)
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null,
                        getString(R.string.btn_stop), pStop).build());
        Notification n = b.build();
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION);
        } else {
            startForeground(1, n);
        }
    }

    private void updateNotification() {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        // 重新发一条同 id 的通知（系统会替换），文本随观看数变化
        Intent open = new Intent(this, MainActivity.class);
        PendingIntent pOpen = PendingIntent.getActivity(this, 1, open,
                PendingIntent.FLAG_IMMUTABLE);
        Intent stop = new Intent(this, ScreenService.class).setAction(ACTION_STOP);
        PendingIntent pStop = PendingIntent.getService(this, 2, stop,
                PendingIntent.FLAG_IMMUTABLE);
        String text = mPeers.count() > 0
                ? String.format(getString(R.string.notif_text), mPeers.count())
                : getString(R.string.notif_text_idle);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        b.setSmallIcon(R.drawable.ic_fg)
                .setContentTitle(getString(R.string.notif_title))
                .setContentText(text)
                .setContentIntent(pOpen)
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null,
                        getString(R.string.btn_stop), pStop).build());
        nm.notify(1, b.build());
    }

    void stopSharing() {
        mSharing = false;
        mDiscovery.stop();
        mHttp.stop();
        mCapture.stop();
        mPeers = new PeerRegistry();
    }

    @Override
    public void onDestroy() {
        stopSharing();
        super.onDestroy();
    }

    // ------------------------------------------------------------ 供 HttpServer 调
    boolean isSharing() { return mSharing; }
    CaptureEngine capture() { return mCapture; }
    boolean tokOk(String tok) {
        return mToken.isEmpty() || mToken.equals(tok);
    }

    PeerRegistry.Peer registerPeer(String ip, Map<String, String> q) {
        if (!mSharing) return null;
        int fps;
        try { fps = Integer.parseInt(q.getOrDefault("fps", "8")); }
        catch (Exception e) { fps = Proto.DEFAULT_FPS; }
        fps = Math.max(1, Math.min(Proto.MAX_FPS, fps));
        double scale;
        try { scale = Double.parseDouble(q.getOrDefault("scale", "0.5")); }
        catch (Exception e) { scale = 0.5; }
        scale = Math.max(0.1, Math.min(1.0, scale <= 0 ? 1.0 : scale));
        PeerRegistry.Peer p = mPeers.register(ip, fps, scale);
        updateNotification();
        return p;
    }

    void unregisterPeer(PeerRegistry.Peer p) {
        mPeers.unregister(p);
        updateNotification();
    }

    JSONObject kickPeer(JSONObject op) {
        JSONObject r = new JSONObject();
        try {
            PeerRegistry.Peer p = mPeers.kick(op.optInt("id", -1));
            r.put("ok", p != null);
            r.put("kicked", p != null ? p.id : 0);
            if (p == null) r.put("error", "no such id");
        } catch (Exception ignored) {}
        return r;
    }

    JSONObject peersJson() { return mPeers.snapshot(mToken.isEmpty()); }

    void audit(String event, PeerRegistry.Peer p) {
        // 简单审计：logcat 可查（谁在连、什么时候踢的）。Android 上没有
        // 方便的用户可读日志目录，先落 logcat，面板上展示连接列表。
        android.util.Log.i(TAG, "audit " + event + " peer=" + p.ip
                + " id=" + p.id + " fps=" + p.fps + " scale=" + p.scale);
    }

    JSONObject infoJson() {
        JSONObject o = new JSONObject();
        try {
            o.put("host", android.os.Build.MODEL);
            o.put("name", mName.isEmpty() ? ("Android:" + android.os.Build.MODEL) : mName);
            o.put("screen", new JSONArray()
                    .put(mCapture.width()).put(mCapture.height()));
            o.put("version", Proto.VERSION);
            o.put("mac", DiscoveryResponder.localMac());
            o.put("fps", Proto.DEFAULT_FPS);
            o.put("active_fps", Proto.DEFAULT_FPS);
            o.put("quality", mCapture.quality());
            o.put("backend", "android-mediaprojection");
            o.put("backend_note", "MediaProjection 采集（JPEG 编码在应用内）");
            o.put("input_backend", InputAccessibilityService.available()
                    ? "accessibility" : "none");
            o.put("input_note", InputAccessibilityService.available()
                    ? "无障碍手势注入" : "无障碍未开启：只能看不能控");
            o.put("token_required", !mToken.isEmpty());
            JSONArray mons = new JSONArray();
            JSONObject mon = new JSONObject();
            mon.put("index", 0);
            mon.put("w", mCapture.width());
            mon.put("h", mCapture.height());
            mons.put(mon);
            o.put("monitors", mons);
            o.put("monitor", 0);
            o.put("privacy", false);
            o.put("discovery", mDiscovery.running());
        } catch (Exception ignored) {}
        return o;
    }

    JSONObject statusJson() {
        JSONObject o = infoJson();
        try {
            o.put("sharing", mSharing);
            o.put("stream_clients", mPeers.count());
            o.put("frames", mCapture.frameCount());
        } catch (Exception ignored) {}
        return o;
    }

    JSONObject handleConfig(JSONObject op) {
        JSONObject r = new JSONObject();
        try {
            if (op.has("quality")) mCapture.setQuality(op.getInt("quality"));
            // fps 的变化下次 /stream 连接时按 query 生效（与 agent 的
            // /config+重连语义一致，主控端 set_fps 会自己重连）
            r.put("ok", true);
            r.put("quality", mCapture.quality());
            r.put("fps_note", "fps applies on next stream connection");
        } catch (Exception e) {
            try { r.put("ok", false); r.put("error", "" + e); } catch (Exception ignored) {}
        }
        return r;
    }

    JSONObject handleInput(JSONObject op) {
        InputAccessibilityService in = InputAccessibilityService.get();
        if (in == null) {
            JSONObject r = new JSONObject();
            try { r.put("ok", false);
                  r.put("error", "accessibility service off"); } catch (Exception ignored) {}
            return r;
        }
        return in.apply(op);
    }

    JSONObject handlePower(JSONObject op) {
        JSONObject r = new JSONObject();
        try {
            String action = op.optString("action", "");
            switch (action) {
                case "lock":
                    boolean ok = false;
                    InputAccessibilityService in = InputAccessibilityService.get();
                    if (in != null) ok = in.lockScreen();
                    r.put("ok", ok);
                    if (!ok) r.put("error", "锁屏需要先开启无障碍服务");
                    break;
                case "reboot":
                case "shutdown":
                case "logoff":
                    // ⛔ 刻意不支持：手机上重启/关机是高危操作，且没有
                    //    非root的正规通道。别做假支持。
                    r.put("ok", false);
                    r.put("error", "not supported on android: " + action);
                    break;
                default:
                    r.put("ok", false);
                    r.put("error", "unknown action: " + action);
            }
        } catch (Exception ignored) {}
        return r;
    }

    JSONObject handleClipboard(JSONObject op) {
        // Android 10+ 后台进程不能读剪贴板（系统限制），如实告知
        JSONObject r = new JSONObject();
        try {
            r.put("ok", false);
            r.put("error", "clipboard not available in background (android 10+ limit)");
        } catch (Exception ignored) {}
        return r;
    }

    JSONObject discoveryReply(String peer, String tok) {
        JSONObject o = new JSONObject();
        try {
            if (!mToken.isEmpty() && !mToken.equals(tok)) {
                o.put("magic", "CONTROLWALL");
                o.put("token_required", true);
                o.put("name", "");
                o.put("ip", "");
                o.put("port", JSONObject.NULL);
                return o;
            }
            o.put("magic", "CONTROLWALL");
            o.put("name", mName.isEmpty() ? ("Android:" + android.os.Build.MODEL) : mName);
            o.put("host", android.os.Build.MODEL);
            o.put("ip", DiscoveryResponder.lanIp());
            o.put("port", Proto.HTTP_PORT);
            o.put("screen", new JSONArray()
                    .put(mCapture.width()).put(mCapture.height()));
            o.put("backend", "android-mediaprojection");
            o.put("version", Proto.VERSION);
            o.put("mac", DiscoveryResponder.localMac());
        } catch (Exception ignored) {}
        return o;
    }
}
