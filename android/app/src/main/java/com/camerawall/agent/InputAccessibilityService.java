package com.camerawall.agent;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.graphics.Path;
import android.graphics.Rect;
import android.os.Build;
import android.os.Bundle;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import org.json.JSONObject;

/**
 * 输入注入 —— 把局域网主控端发来的鼠标/手势指令注入本机。
 *
 * 能力与边界（README 已写明，别做假支持）：
 *   支持：move(跟随点击)、click / rclick(=长按) / dblclick、down+up 的
 *         短按序列、scroll、text(写入聚焦输入框)、部分 key(esc/back/home)
 *   不支持：任意 key/hotkey（系统级按键注入要 root 或 Shizuku，
 *           刻意不做 —— 那是反诈引擎重点盯的行为特征）
 *
 * 手势必须由无障碍服务分发：dispatchGesture 是 Google 官方认可的
 * 非root输入通道，其注入事件带 isAccessibility 标记，系统设置里
 * 用户随时能看到并关掉 —— 可见性本身就是反诈合规的一部分。
 */
public class InputAccessibilityService extends AccessibilityService {
    private static final String TAG = "CW-Input";
    private static volatile InputAccessibilityService sInstance;

    public static InputAccessibilityService get() { return sInstance; }
    public static boolean available() { return sInstance != null; }

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        sInstance = this;
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        // 刻意不订阅内容事件：canRetrieveWindowContent=false，我们不需要
    }

    @Override
    public void onInterrupt() { }

    @Override
    public boolean onUnbind(android.content.Intent intent) {
        sInstance = null;
        return super.onUnbind(intent);
    }

    @Override
    public void onDestroy() {
        sInstance = null;
        super.onDestroy();
    }

    // ------------------------------------------------------------ 手势
    private static GestureDescription stroke(float x0, float y0, float x1, float y1, long ms) {
        Path p = new Path();
        p.moveTo(x0, y0);
        if (x1 != x0 || y1 != y0) p.lineTo(x1, y1);
        GestureDescription.Builder b = new GestureDescription.Builder();
        b.addStroke(new GestureDescription.StrokeDescription(p, 0, Math.max(1, ms)));
        return b.build();
    }

    /** 处理一条 /input 指令。返回值直接作为 HTTP 响应体。 */
    JSONObject apply(JSONObject op) {
        JSONObject r = new JSONObject();
        try {
            r.put("ok", true);
            String kind = op.optString("op", "");
            float x = (float) op.optDouble("x", -1);
            float y = (float) op.optDouble("y", -1);
            boolean hasXY = x >= 0 && y >= 0;
            switch (kind) {
                case "ping":
                    break;   // 零副作用保活（与 agent 语义一致）
                case "move":
                    // Android 没有指针悬停：纯 move 不注入，点击自带坐标
                    break;
                case "click":
                    requireXY(hasXY, r);
                    if (hasXY) tap(x, y, 30);
                    break;
                case "rclick":
                    // Android 上右键 ≈ 长按
                    requireXY(hasXY, r);
                    if (hasXY) tap(x, y, 600);
                    break;
                case "dblclick":
                    requireXY(hasXY, r);
                    if (hasXY) { tap(x, y, 20); tap(x, y, 20); }
                    break;
                case "down":
                    // down/up 的按下阶段：短 stroke 起手，松开靠 click 语义补
                    // ⛔ 完整拖拽（按住移动）需要 willContinue 手势，v1 不做
                    requireXY(hasXY, r);
                    if (hasXY) tap(x, y, 60);
                    break;
                case "up":
                    break;   // down 已补 up，避免序列错乱
                case "scroll": {
                    int dy = op.optInt("dy", 0);
                    requireXY(hasXY, r);
                    if (hasXY && dy != 0) swipe(x, y, x, y + dy * 60, 120);
                    break;
                }
                case "text":
                    typeText(op.optString("text", ""), r);
                    break;
                case "key":
                    keyName(op.optString("key", ""), r);
                    break;
                case "hotkey":
                case "macro":
                case "pad":
                case "pad_btn":
                case "pad_trigger":
                case "pad_stick":
                case "pad_reset":
                case "pad_ping":
                    r.put("ok", false);
                    r.put("error", "not supported on android: " + kind);
                    break;
                case "release_all":
                    break;   // 无按住状态可松
                default:
                    r.put("ok", false);
                    r.put("error", "unknown op: " + kind);
            }
        } catch (Exception e) {
            try { r.put("ok", false); r.put("error", "" + e); } catch (Exception ignored) {}
        }
        return r;
    }

    private static void requireXY(boolean has, JSONObject r) {
        if (!has) {
            try { r.put("ok", false); r.put("error", "missing x/y"); } catch (Exception ignored) {}
        }
    }

    private void tap(float x, float y, long ms) {
        dispatchGesture(stroke(x, y, x, y, ms), null, null);
    }

    private void swipe(float x0, float y0, float x1, float y1, long ms) {
        dispatchGesture(stroke(x0, y0, x1, y1, ms), null, null);
    }

    private void typeText(String text, JSONObject r) {
        try {
            if (text.isEmpty()) return;
            AccessibilityNodeInfo focus = findFocus();
            if (focus == null || !focus.isEditable()) {
                r.put("ok", false);
                r.put("error", "no focused editable field");
                return;
            }
            Bundle args = new Bundle();
            args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                    text);
            if (!focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
                r.put("ok", false);
                r.put("error", "setText rejected");
            }
        } catch (Exception e) {
            try { r.put("ok", false); r.put("error", "" + e); } catch (Exception ignored) {}
        }
    }

    private AccessibilityNodeInfo findFocus() {
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root == null) return null;
        AccessibilityNodeInfo f = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
        if (f != null && f.isEditable()) return f;
        return firstEditable(root);
    }

    private static AccessibilityNodeInfo firstEditable(AccessibilityNodeInfo n) {
        if (n == null) return null;
        if (n.isEditable()) return n;
        for (int i = 0; i < n.getChildCount(); i++) {
            AccessibilityNodeInfo c = firstEditable(n.getChild(i));
            if (c != null) return c;
        }
        return null;
    }

    /** 只支持少数有明确全局语义的键；其它的如实报不支持，绝不假执行。 */
    private void keyName(String name, JSONObject r) {
        try {
            switch (name) {
                case "esc":
                    performGlobalAction(GLOBAL_ACTION_BACK);
                    break;
                case "home":
                    performGlobalAction(GLOBAL_ACTION_HOME);
                    break;
                case "recents":
                    performGlobalAction(GLOBAL_ACTION_RECENTS);
                    break;
                case "notification":
                    if (Build.VERSION.SDK_INT >= 28)
                        performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS);
                    else { r.put("ok", false); r.put("error", "needs api 28"); }
                    break;
                case "enter":
                    // IME action 需要 API 30+ 的 AccessibilityAction
                    if (Build.VERSION.SDK_INT >= 30) {
                        AccessibilityNodeInfo f = findFocus();
                        if (f != null && f.performAction(
                                AccessibilityNodeInfo.AccessibilityAction
                                        .ACTION_IME_ENTER.getId())) {
                            break;
                        }
                    }
                    r.put("ok", false);
                    r.put("error", "enter not available (needs api 30 and a focused editable field)");
                    break;
                default:
                    r.put("ok", false);
                    r.put("error", "key not supported on android: " + name);
            }
        } catch (Exception e) {
            try { r.put("ok", false); r.put("error", "" + e); } catch (Exception ignored) {}
        }
    }

    /** 锁屏（/power action=lock 的实现；API 28+）。 */
    boolean lockScreen() {
        if (Build.VERSION.SDK_INT < 28) return false;
        performGlobalAction(GLOBAL_ACTION_LOCK_SCREEN);
        return true;
    }

    // suppressed: Rect 由 findFocus 扩展用
    @SuppressWarnings("unused")
    private static Rect touch(Rect r) { return r; }
}
