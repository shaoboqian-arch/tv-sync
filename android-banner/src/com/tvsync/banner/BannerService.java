package com.tvsync.banner;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.PixelFormat;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Base64;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;

import java.nio.charset.StandardCharsets;

public class BannerService extends Service {
    public static final String ACTION_SHOW = "com.tvsync.banner.SHOW";
    public static final String ACTION_HIDE = "com.tvsync.banner.HIDE";

    private static final String CHANNEL_ID = "tvsync_banner";
    private static final int NOTIF_ID = 1001;

    private WindowManager wm;
    private MarqueeBannerView bannerView;
    private boolean attached = false;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable hideTask = new Runnable() {
        @Override
        public void run() {
            removeOverlay();
            stopForeground(true);
            stopSelf();
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        wm = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
        ensureForeground();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        ensureForeground();
        if (intent == null) {
            return START_NOT_STICKY;
        }
        String action = intent.getAction();
        if (ACTION_HIDE.equals(action)) {
            handler.removeCallbacks(hideTask);
            removeOverlay();
            stopForeground(true);
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_SHOW.equals(action) || action == null) {
            String text = decodeText(intent);
            if (text.isEmpty()) {
                handler.removeCallbacks(hideTask);
                removeOverlay();
                stopForeground(true);
                stopSelf();
                return START_NOT_STICKY;
            }
            int sizeSp = clamp(intent.getIntExtra("size", 26), 14, 56);
            int durationSec = Math.max(0, intent.getIntExtra("duration", 0));
            String speed = intent.getStringExtra("speed");
            showOverlay(text, sizeSp, speed);
            handler.removeCallbacks(hideTask);
            if (durationSec > 0) {
                handler.postDelayed(hideTask, durationSec * 1000L);
            }
        }
        return START_NOT_STICKY;
    }

    private static int clamp(int val, int lo, int hi) {
        return Math.max(lo, Math.min(hi, val));
    }

    private static String decodeText(Intent intent) {
        String b64 = intent.getStringExtra("text_b64");
        if (b64 != null && !b64.isEmpty()) {
            try {
                byte[] bytes = Base64.decode(b64, Base64.DEFAULT);
                return new String(bytes, StandardCharsets.UTF_8).replace('\r', ' ').replace('\n', ' ').trim();
            } catch (IllegalArgumentException ignored) {
            }
        }
        String raw = intent.getStringExtra("text");
        return raw == null ? "" : raw.replace('\r', ' ').replace('\n', ' ').trim();
    }

    @SuppressWarnings("deprecation")
    private void ensureForeground() {
        Notification.Builder builder;
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null && nm.getNotificationChannel(CHANNEL_ID) == null) {
                NotificationChannel ch = new NotificationChannel(
                        CHANNEL_ID, "TVSync Banner", NotificationManager.IMPORTANCE_MIN);
                ch.setSound(null, null);
                ch.enableVibration(false);
                nm.createNotificationChannel(ch);
            }
            builder = new Notification.Builder(this, CHANNEL_ID);
        } else {
            builder = new Notification.Builder(this);
        }
        Notification notif = builder
                .setContentTitle("电视弹幕")
                .setContentText("顶部文字提示运行中")
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setOngoing(true)
                .build();
        try {
            startForeground(NOTIF_ID, notif);
        } catch (Throwable ignored) {
        }
    }

    @SuppressWarnings("deprecation")
    private void showOverlay(String text, int sizeSp, String speed) {
        if (wm == null) {
            return;
        }
        if (bannerView == null) {
            bannerView = new MarqueeBannerView(this);
        }
        bannerView.update(text, sizeSp, speed);
        if (!attached) {
            int type = Build.VERSION.SDK_INT >= 26
                    ? WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                    : WindowManager.LayoutParams.TYPE_SYSTEM_OVERLAY;
            int flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                    | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                    | WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL
                    | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN;
            WindowManager.LayoutParams lp = new WindowManager.LayoutParams(
                    WindowManager.LayoutParams.MATCH_PARENT,
                    WindowManager.LayoutParams.WRAP_CONTENT,
                    type,
                    flags,
                    PixelFormat.TRANSLUCENT);
            lp.gravity = Gravity.TOP | Gravity.START;
            lp.x = 0;
            lp.y = 0;
            try {
                wm.addView(bannerView, lp);
                attached = true;
            } catch (Throwable ignored) {
            }
        } else {
            bannerView.requestLayout();
            bannerView.invalidate();
        }
    }

    private void removeOverlay() {
        if (wm != null && bannerView != null && attached) {
            try {
                wm.removeViewImmediate(bannerView);
            } catch (Throwable ignored) {
            }
        }
        attached = false;
    }

    @Override
    public void onDestroy() {
        handler.removeCallbacks(hideTask);
        removeOverlay();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private static final class MarqueeBannerView extends View {
        private final Paint bgPaint = new Paint();
        private final Paint linePaint = new Paint();
        private final Paint textPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final float density;
        private final float scaledDensity;
        private String text = "";
        private float textWidth = 0f;
        private float speedPxPerSec = 140f;
        private long startMs = SystemClock.uptimeMillis();

        MarqueeBannerView(Context context) {
            super(context);
            density = context.getResources().getDisplayMetrics().density;
            scaledDensity = context.getResources().getDisplayMetrics().scaledDensity;
            bgPaint.setColor(0xCC121218);
            linePaint.setColor(0x33FFFFFF);
            textPaint.setColor(0xFFF8F8FA);
            textPaint.setShadowLayer(4f * density, 0f, 1.5f * density, 0xE0000000);
        }

        void update(String newText, int sizeSp, String speed) {
            text = newText;
            textPaint.setTextSize(sizeSp * scaledDensity);
            textWidth = textPaint.measureText(text);
            float dpPerSec = "slow".equals(speed) ? 85f : ("fast".equals(speed) ? 210f : 140f);
            speedPxPerSec = dpPerSec * density;
            startMs = SystemClock.uptimeMillis();
        }

        @Override
        protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
            int w = MeasureSpec.getSize(widthMeasureSpec);
            Paint.FontMetrics fm = textPaint.getFontMetrics();
            int padV = Math.round(10f * density);
            int h = Math.round(fm.descent - fm.ascent) + padV * 2;
            setMeasuredDimension(w, Math.max(h, Math.round(36f * density)));
        }

        @Override
        protected void onDraw(Canvas canvas) {
            int w = getWidth();
            int h = getHeight();
            canvas.drawRect(0, 0, w, h, bgPaint);
            canvas.drawRect(0, Math.max(0, h - 1), w, h, linePaint);
            if (text.isEmpty() || w <= 0) {
                return;
            }
            Paint.FontMetrics fm = textPaint.getFontMetrics();
            float baseline = (h - (fm.descent + fm.ascent)) / 2f;
            float gap = Math.max(w * 0.35f, 160f * density);
            float cycle = textWidth + gap;
            float elapsedSec = (SystemClock.uptimeMillis() - startMs) / 1000f;
            float offset = (elapsedSec * speedPxPerSec) % cycle;
            float x = w - offset;
            while (x < w) {
                if (x + textWidth >= 0) {
                    canvas.drawText(text, x, baseline, textPaint);
                }
                x += cycle;
            }
            postInvalidateOnAnimation();
        }
    }
}
