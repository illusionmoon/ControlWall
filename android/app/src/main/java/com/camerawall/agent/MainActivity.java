package com.camerawall.agent;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Gravity;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

/**
 * 主界面：首启合规确认 + 状态面板。
 *
 * ⛔ 反诈合规流程（顺序固定，别打乱）：
 *   1. 首次启动弹合规确认框（讲清"屏幕共享给谁、怎么停"），用户确认才往下走；
 *   2. "开启共享"走系统 MediaProjection 授权弹窗（系统级、每次都要点）；
 *   3. 前台服务常驻通知 + 一键停止。
 * 没有开机自启、没有静默启动 —— 全部显式。
 */
public class MainActivity extends Activity {
    private static final int REQ_PROJECTION = 1;
    private static final int REQ_NOTIF = 2;
    private static final String PREF = "cw_agent";
    private static final String KEY_CONSENTED = "consented";

    private TextView mTvStatus;
    private TextView mTvA11y;
    private Button mBtnStart;
    private Button mBtnStop;
    private String mDeviceName = "";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (!getSharedPreferences(PREF, MODE_PRIVATE)
                .getBoolean(KEY_CONSENTED, false)) {
            showConsentDialog();
        }
        buildUi();
        maybeAskNotificationPermission();
    }

    @Override
    protected void onResume() {
        super.onResume();
        refresh();
    }

    private void buildUi() {
        ScrollView sc = new ScrollView(this);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (16 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad, pad, pad);

        TextView title = new TextView(this);
        title.setText(R.string.app_name);
        title.setTextSize(22);
        root.addView(title);

        mTvStatus = new TextView(this);
        mTvStatus.setTextSize(16);
        mTvStatus.setPadding(0, pad, 0, pad);
        root.addView(mTvStatus);

        mBtnStart = new Button(this);
        mBtnStart.setText(R.string.btn_start);
        mBtnStart.setOnClickListener(v -> startSharing());
        root.addView(mBtnStart);

        mBtnStop = new Button(this);
        mBtnStop.setText(R.string.btn_stop);
        mBtnStop.setOnClickListener(v -> stopSharing());
        root.addView(mBtnStop);

        mTvA11y = new TextView(this);
        mTvA11y.setTextSize(15);
        mTvA11y.setPadding(0, pad, 0, pad / 2);
        root.addView(mTvA11y);

        Button btnA11y = new Button(this);
        btnA11y.setText(R.string.btn_open_a11y);
        btnA11y.setOnClickListener(v -> startActivity(new Intent(
                Settings.ACTION_ACCESSIBILITY_SETTINGS)));
        root.addView(btnA11y);

        TextView name = new TextView(this);
        name.setHint("设备名称（可留空）");
        name.setId(R.id.ed_name);
        name.setPadding(0, pad, 0, pad / 2);
        name.setText(getSharedPreferences(PREF, MODE_PRIVATE)
                .getString("name", ""));
        name.setFocusable(true);
        name.setFocusableInTouchMode(true);
        root.addView(name);
        mDeviceName = "";

        TextView privacy = new TextView(this);
        privacy.setText(R.string.tv_privacy);
        privacy.setTextSize(13);
        privacy.setPadding(0, pad, 0, 0);
        root.addView(privacy);

        sc.addView(root);
        setContentView(sc);
    }

    private void showConsentDialog() {
        android.app.AlertDialog d = new android.app.AlertDialog.Builder(this)
                .setTitle(R.string.consent_title)
                .setMessage(R.string.consent_message)
                .setPositiveButton(R.string.consent_confirm,
                        (dlg, w) -> getSharedPreferences(PREF, MODE_PRIVATE)
                                .edit().putBoolean(KEY_CONSENTED, true).apply())
                .setNegativeButton(R.string.consent_cancel,
                        (dlg, w) -> finishAndRemoveTask())
                .setCancelable(false)
                .create();
        d.show();
    }

    private void maybeAskNotificationPermission() {
        if (Build.VERSION.SDK_INT >= 33 &&
                checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS},
                    REQ_NOTIF);
        }
    }

    private void startSharing() {
        if (isSharing()) { Toast.makeText(this, "已在共享中", Toast.LENGTH_SHORT).show(); return; }
        // ⛔ 授权结果必须来自用户亲手在系统弹窗里点"开始"，
        //    MediaProjection 的 token 一次一授权、不给后台复用
        MediaProjectionManager pm = (MediaProjectionManager)
                getSystemService(MEDIA_PROJECTION_SERVICE);
        startActivityForResult(pm.createScreenCaptureIntent(), REQ_PROJECTION);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_PROJECTION) {
            if (resultCode != RESULT_OK || data == null) {
                Toast.makeText(this, "未授权屏幕共享", Toast.LENGTH_SHORT).show();
                return;
            }
            Intent svc = new Intent(this, ScreenService.class)
                    .setAction(ScreenService.ACTION_START)
                    .putExtra("result_code", resultCode)
                    .putExtra("data", data)
                    .putExtra("name", deviceName());
            if (Build.VERSION.SDK_INT >= 26) startForegroundService(svc);
            else startService(svc);
            refresh();
        }
    }

    private String deviceName() {
        TextView ed = findViewById(R.id.ed_name);
        String s = ed != null ? ed.getText().toString().trim() : "";
        getSharedPreferences(PREF, MODE_PRIVATE).edit()
                .putString("name", s).apply();
        return s;
    }

    private boolean isSharing() {
        return serviceRunning();
    }

    private void stopSharing() {
        startService(new Intent(this, ScreenService.class)
                .setAction(ScreenService.ACTION_STOP));
        refresh();
    }

    private void refresh() {
        boolean on = serviceRunning();
        mTvStatus.setText(on
                ? getString(R.string.tv_status_on, "局域网 27610")
                : getString(R.string.tv_status_off));
        boolean a11y = InputAccessibilityService.available();
        mTvA11y.setText(a11y ? R.string.tv_a11y_state_on : R.string.tv_a11y_state_off);
        mTvA11y.setTextColor(a11y ? 0xFF2E7D32 : 0xFFB71C1C);
        mBtnStart.setEnabled(!on);
        mBtnStop.setEnabled(on);
    }

    private boolean serviceRunning() {
        android.app.ActivityManager am = (android.app.ActivityManager)
                getSystemService(ACTIVITY_SERVICE);
        if (am == null) return false;
        for (android.app.ActivityManager.RunningServiceInfo si : am.getRunningServices(200)) {
            if (si.service.getClassName().equals(ScreenService.class.getName())) return true;
        }
        return false;
    }

    // suppressed
    @SuppressWarnings("unused")
    private static int touch(ViewGroup v) { return Gravity.CENTER; }
}
