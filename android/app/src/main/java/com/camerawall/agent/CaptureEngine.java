package com.camerawall.agent;

import android.graphics.Bitmap;
import android.graphics.PixelFormat;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.Image;
import android.media.ImageReader;
import android.media.projection.MediaProjection;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

/**
 * 屏幕采集 + JPEG 编码。
 *
 * 对齐 agent/agent.py 的行为约定：
 *  - 只有新帧才编码：seq 递增；画面静止时 seq 不动（带宽侧的正确设计），
 *    "静止心跳"由 /stream 写循环负责，本类不管。
 *  - 缩放不开后采：客户端要 scale=0.5 就把 ImageReader/VirtualDisplay
 *    直接开成半尺寸 —— 采集即缩放，没有"全尺寸采集再缩"的双份内存，
 *    这比 Windows 端的"预编码小图"还省一截。
 *  - 隐私模式：Android 上没有可切的桌面，/config 收到 privacy 只回显 no-op。
 *
 * 已知边界（README 同步）：屏幕旋转后画面比例不跟随 —— 旋转场景先停共享
 * 再开；虚拟屏固定按启动时的方向与尺寸创建。
 */
final class CaptureEngine {
    static final String TAG = "CW-Capture";

    private MediaProjection mProjection;
    private VirtualDisplay mDisplay;
    private ImageReader mReader;
    private HandlerThread mThread;
    private Handler mHandler;
    /** 单槽帧队列：采集线程放最新帧，编码线程取走编码。容量 1，
     *  放之前先 poll 掉未消费的旧帧（旧帧由采集线程拥有，可安全回收），
     *  保证任一时刻每帧只有一个线程持有，杜绝双释放 / 用后释放。 */
    private final LinkedBlockingQueue<Bitmap> mQueue = new LinkedBlockingQueue<>(1);
    /** 最新一帧 JPEG（编码线程产出，写循环消费）。 */
    private final AtomicReference<byte[]> mJpeg = new AtomicReference<>();
    private final AtomicInteger mSeq = new AtomicInteger();
    private volatile int mWidth, mHeight;
    private volatile int mQuality = Proto.DEFAULT_QUALITY;
    private volatile boolean mRunning;
    private long mFrameCount;

    int width()  { return mWidth; }
    int height() { return mHeight; }
    int quality() { return mQuality; }
    long frameCount() { return mFrameCount; }

    /** 用系统授权结果启动采集。返回 false = 启动失败（回调里会带异常信息）。 */
    synchronized boolean start(MediaProjection projection, int targetW, int targetH) {
        stop();
        mProjection = projection;
        mWidth = Math.max(64, targetW);
        mHeight = Math.max(64, targetH);
        mThread = new HandlerThread("cw-capture");
        mThread.start();
        mHandler = new Handler(mThread.getLooper());
        mReader = ImageReader.newInstance(mWidth, mHeight, PixelFormat.RGBA_8888, 3);
        mReader.setOnImageAvailableListener(this::onImage, mHandler);
        try {
            mDisplay = projection.createVirtualDisplay(
                    "ControlWall", mWidth, mHeight,
                    Math.max(160, android.content.res.Resources.getSystem()
                            .getDisplayMetrics().densityDpi),
                    DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                    mReader.getSurface(), null, mHandler);
        } catch (Exception e) {
            Log.e(TAG, "createVirtualDisplay failed", e);
            stop();
            return false;
        }
        mRunning = true;
        startEncoder();
        return true;
    }

    private void onImage(ImageReader reader) {
        Image img = null;
        try {
            img = reader.acquireLatestImage();   // 只留最新，旧帧直接丢
            if (img == null) return;
            Image.Plane p = img.getPlanes()[0];
            int rowStride = p.getRowStride();
            int rowPad = rowStride - mWidth * 4;
            Bitmap full = Bitmap.createBitmap(rowStride / 4, mHeight,
                    Bitmap.Config.ARGB_8888);
            full.copyPixelsFromBuffer(p.getBuffer());
            Bitmap bmp = rowPad > 0
                    ? Bitmap.createBitmap(full, 0, 0, mWidth, mHeight)
                    : full;
            // 单槽队列：丢掉还没被编码线程取走的旧帧（那帧由本线程拥有，回收安全）
            Bitmap stale = mQueue.poll();
            if (stale != null && stale != bmp) stale.recycle();
            if (!mQueue.offer(bmp)) bmp.recycle();  // 极端情况队列仍满则丢弃本帧
            mSeq.incrementAndGet();
        } catch (Exception e) {
            Log.w(TAG, "grab: " + e);
        } finally {
            if (img != null) img.close();
        }
    }

    private void startEncoder() {
        Thread t = new Thread(() -> {
            while (mRunning) {
                Bitmap b;
                try {
                    // 阻塞等下一帧；静止时队列空，编码线程让出 CPU（不再空转重编码同一帧）
                    b = mQueue.poll(100, TimeUnit.MILLISECONDS);
                } catch (InterruptedException e) {
                    break;
                }
                if (b == null) continue;
                try {
                    ByteArrayOutputStream out = new ByteArrayOutputStream(1 << 16);
                    b.compress(Bitmap.CompressFormat.JPEG, mQuality, out);
                    mJpeg.set(out.toByteArray());
                    mFrameCount++;
                } catch (Exception e) {
                    Log.w(TAG, "encode: " + e);
                } finally {
                    b.recycle();   // 编码完即回收：所有权明确归编码线程
                }
            }
        }, "cw-encode");
        t.setDaemon(true);
        t.start();
    }

    /** 当前最新 JPEG；还没有帧返回 null。 */
    byte[] latestJpeg() { return mJpeg.get(); }
    /** 最新帧序号（静止时不递增）。 */
    int seq() { return mSeq.get(); }

    void setQuality(int q) {
        mQuality = Math.max(Proto.MIN_QUALITY, Math.min(Proto.MAX_QUALITY, q));
    }

    synchronized void stop() {
        mRunning = false;
        if (mReader != null) { try { mReader.close(); } catch (Exception ignored) {} mReader = null; }
        if (mDisplay != null) { try { mDisplay.release(); } catch (Exception ignored) {} mDisplay = null; }
        if (mProjection != null) { try { mProjection.stop(); } catch (Exception ignored) {} mProjection = null; }
        if (mThread != null) { try { mThread.quitSafely(); } catch (Exception ignored) {} mThread = null; }
        Bitmap qb;
        while ((qb = mQueue.poll()) != null) qb.recycle();  // 丢弃未消费的帧
        mJpeg.set(null);
    }
}
