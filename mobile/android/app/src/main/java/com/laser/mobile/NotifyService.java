package com.laser.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.webkit.CookieManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.HashSet;
import java.util.Set;

/**
 * 任务完成通知（M2 · 2026-11-26）。
 *
 * 为什么用前台服务轮询而不是推送：LAser 跑在自家电脑上，没有推送基础设施；
 * WebView 关掉后页面的 SSE 就断了。每 30 秒问一次
 * `{server}/api/conversations`（带会话 Cookie）成本可以忽略，
 * 换来"锁屏也能收到任务完成"。
 *
 * 判断口径：上一轮还在 running、这一轮不在了 → 发通知说"那一轮结束了"。
 * 不猜成功失败 —— status 要看详情，留给打开 App 后自己看。
 */
public class NotifyService extends Service {

    public static final String ACTION_START = "com.laser.mobile.START";
    public static final String ACTION_STOP = "com.laser.mobile.STOP";

    private static final String CH_BG = "laser_bg";
    private static final String CH_TASK = "laser_task";
    private static final int NOTIFY_BG = 1;
    private static final int NOTIFY_TASK = 2;
    private static final int NOTIFY_CONFIRM = 3;
    private static final long INTERVAL_MS = 30_000;

    private Handler handler;
    private Runnable loop;
    private volatile String baseUrl = "";
    private final java.util.concurrent.atomic.AtomicBoolean polling =
            new java.util.concurrent.atomic.AtomicBoolean(false);
    private final Set<String> running = new HashSet<>();
    private final Set<String> pending = new HashSet<>();
    private boolean primed = false;
    private volatile boolean alive = false;

    @Override
    public void onCreate() {
        super.onCreate();
        handler = new Handler(Looper.getMainLooper());
        createChannels();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? ACTION_START : intent.getAction();
        if (ACTION_STOP.equals(action)) {
            stopSelf();
            return START_NOT_STICKY;
        }
        SharedPreferences sp = getSharedPreferences("laser", MODE_PRIVATE);
        baseUrl = sp.getString("server", "");
        if (baseUrl.isEmpty()) {
            stopSelf();
            return START_NOT_STICKY;
        }
        startForeground(NOTIFY_BG, buildPersistent());
        if (!alive) {
            alive = true;
            loop = new Runnable() {
                @Override public void run() {
                    pollOnce();
                    if (alive) handler.postDelayed(this, INTERVAL_MS);
                }
            };
            handler.post(loop);
        }
        return START_STICKY;
    }

    private void pollOnce() {
        if (!polling.compareAndSet(false, true)) return;
        // 服务启动后电脑地址可能被重新生成（端口/IP/机器名变化），每轮都重读；
        // 只认 onStartCommand 那一刻的地址会一直轮询旧机器。
        String target = getSharedPreferences("laser", MODE_PRIVATE).getString("server", "");
        if (target.isEmpty()) {
            polling.set(false);
            stopSelf();
            return;
        }
        if (!target.equals(baseUrl)) {
            // 换了一台电脑/一个端口：旧地址的 running/pending 不能带过来。
            running.clear();
            pending.clear();
            primed = false;
        }
        baseUrl = target;
        final String base = target;
        new Thread(() -> {
            try {
                String cookie = CookieManager.getInstance().getCookie(base);
                if (cookie == null || cookie.isEmpty()) return;   // 还没登录，别发请求
                HttpURLConnection c = (HttpURLConnection)
                        new URL(base + "/api/conversations?limit=20").openConnection();
                c.setInstanceFollowRedirects(false);
                c.setRequestProperty("Cookie", cookie);
                c.setConnectTimeout(5000);
                c.setReadTimeout(8000);
                int code = c.getResponseCode();
                if (code == 401 || code == 403) {
                    // 会话失效：继续轮询只会每 30 秒撞一次 401。
                    stopSelf();
                    return;
                }
                if (code != 200) return;
                StringBuilder sb = new StringBuilder();
                try (BufferedReader br = new BufferedReader(
                        new InputStreamReader(c.getInputStream()))) {
                    String line;
                    while ((line = br.readLine()) != null) sb.append(line);
                }
                JSONArray items = new JSONObject(sb.toString()).optJSONArray("conversations");
                if (items == null) return;
                Set<String> now = new HashSet<>();
                Set<String> nowPending = new HashSet<>();
                for (int i = 0; i < items.length(); i++) {
                    JSONObject it = items.optJSONObject(i);
                    if (it == null) continue;
                    String id = it.optString("id");
                    JSONObject run = it.optJSONObject("running");
                    if (run != null && !id.isEmpty()) {
                        now.add(id);
                        if (run.optJSONObject("pending") != null) {
                            nowPending.add(id);
                            if (primed && !pending.contains(id)) {
                                notifyConfirm(it.optString("title", "一段对话"), id);
                            }
                        }
                        if (primed && !running.contains(id)) {
                            // 新起的一轮（别的窗口/电脑上点的）：只登记，不打扰
                        }
                    } else if (primed && running.contains(id)) {
                        // 上一轮还在跑，这一轮不在了 → 任务结束
                        String title = it.optString("title", "一段对话");
                        notifyTaskDone(title, id);
                    }
                }
                running.clear();
                running.addAll(now);
                pending.clear();
                pending.addAll(nowPending);
                primed = true;
            } catch (Exception ignored) {
                // 电脑关机 / 断网 / 服务重启：静默，下一轮再试
            } finally {
                polling.set(false);
            }
        }).start();
    }

    private PendingIntent openIntent(String convId, int baseId) {
        Intent i = new Intent(this, MainActivity.class);
        if (convId != null && !convId.isEmpty()) {
            i.putExtra(MainActivity.EXTRA_CONVERSATION, convId);
        }
        return PendingIntent.getActivity(
                this, baseId + Math.abs((convId == null ? "" : convId).hashCode() % 1000),
                i, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private void notifyTaskDone(String title, String convId) {
        PendingIntent open = openIntent(convId, 2000);
        Notification n = new Notification.Builder(this, CH_TASK)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("LAser 任务结束")
                .setContentText("「" + title + "」那一轮跑完了，点开看结果")
                .setContentIntent(open)
                .setAutoCancel(true)
                .build();
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        nm.notify(NOTIFY_TASK * 10000
                + Math.abs((convId == null ? "" : convId).hashCode() % 10000), n);
    }

    private void notifyConfirm(String title, String convId) {
        PendingIntent open = openIntent(convId, 3000);
        Notification n = new Notification.Builder(this, CH_TASK)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("LAser 在等你确认")
                .setContentText("「" + title + "」需要允许/拒绝，点开处理（120 秒后按拒绝）")
                .setContentIntent(open)
                .setAutoCancel(true)
                .build();
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        nm.notify(NOTIFY_CONFIRM * 10000
                + Math.abs((convId == null ? "" : convId).hashCode() % 10000), n);
    }

    private Notification buildPersistent() {
        PendingIntent open = PendingIntent.getActivity(
                this, 0, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Intent stop = new Intent(this, NotifyService.class).setAction(ACTION_STOP);
        PendingIntent stopPi = PendingIntent.getService(
                this, 1, stop, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, CH_BG)
                .setSmallIcon(android.R.drawable.stat_sys_upload)
                .setContentTitle("LAser 正在监视任务")
                .setContentText("跑完会在这里提醒你")
                .setContentIntent(open)
                .addAction(new Notification.Action.Builder(
                        null, "停止监视", stopPi).build())
                .setOngoing(true)
                .build();
    }

    private void createChannels() {
        if (Build.VERSION.SDK_INT < 26) return;
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        NotificationChannel bg = new NotificationChannel(
                CH_BG, "后台监视", NotificationManager.IMPORTANCE_MIN);
        bg.setDescription("LAser 连接电脑期间常驻");
        nm.createNotificationChannel(bg);
        NotificationChannel task = new NotificationChannel(
                CH_TASK, "任务完成", NotificationManager.IMPORTANCE_DEFAULT);
        task.setDescription("电脑上的 LAser 跑完一轮时提醒");
        nm.createNotificationChannel(task);
    }

    @Override
    public void onDestroy() {
        alive = false;
        if (handler != null && loop != null) handler.removeCallbacks(loop);
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
