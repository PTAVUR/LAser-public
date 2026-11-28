package com.laser.mobile;

import android.Manifest;
import android.content.pm.PackageManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebView;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * 远程页的麦克风桥（M4 · 2026-11-28）。
 *
 * 手机只负责录音，不做识别；WAV 传到电脑的 /api/asr/transcribe，
 * 电脑用本地 Gemma 4 E2B 的音频塔转成文字，再回传网页填入输入框。
 *
 * 只在「连接电脑」的 WebView 上挂这个桥；本机对话页没有麦克风。
 */
final class RemoteVoice {

    private static final int RATE = 16000;
    private static final int MAX_MS = 20_000;
    private static final int MAX_BYTES = 8 * 1024 * 1024;

    private final MainActivity activity;
    private final WebView web;

    private volatile boolean recording = false;
    private volatile boolean stopRequested = false;
    private volatile boolean canceled = false;
    private volatile AudioRecord recorder;
    private volatile HttpURLConnection uploadConn;
    private Thread worker;

    RemoteVoice(MainActivity activity, WebView web) {
        this.activity = activity;
        this.web = web;
    }

    @JavascriptInterface
    public void start() {
        activity.runOnUiThread(activity::requestVoiceStart);
    }

    @JavascriptInterface
    public void stop() {
        stopRequested = true;
    }

    @JavascriptInterface
    public void cancel() {
        canceled = true;
        stopRequested = true;
        HttpURLConnection c = uploadConn;
        if (c != null) {
            try { c.disconnect(); } catch (Exception ignored) { }
        }
    }

    /** 权限已经由 Activity 确认后调用。 */
    void startNow() {
        if (recording) {
            postResult("", "正在录音");
            return;
        }
        recording = true;
        stopRequested = false;
        canceled = false;
        worker = new Thread(this::recordLoop, "laser-voice");
        worker.start();
    }

    void fail(String message) {
        postResult("", message == null ? "语音输入失败" : message);
    }

    void shutdown() {
        cancel();
    }

    private void recordLoop() {
        AudioRecord rec = null;
        ByteArrayOutputStream pcm = new ByteArrayOutputStream();
        try {
            int min = AudioRecord.getMinBufferSize(RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (min <= 0) min = RATE * 2;
            if (android.os.Build.VERSION.SDK_INT >= 23
                    && activity.checkSelfPermission(Manifest.permission.RECORD_AUDIO)
                    != PackageManager.PERMISSION_GRANTED) {
                fail("没有麦克风权限");
                return;
            }
            rec = new AudioRecord(MediaRecorder.AudioSource.MIC, RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
                    Math.max(min, RATE));
            if (rec.getState() != AudioRecord.STATE_INITIALIZED) {
                fail("麦克风打不开");
                return;
            }
            recorder = rec;
            rec.startRecording();
            byte[] buf = new byte[Math.max(2048, min)];
            long started = System.currentTimeMillis();
            while (!stopRequested && !canceled
                    && System.currentTimeMillis() - started < MAX_MS
                    && pcm.size() < MAX_BYTES) {
                int n = rec.read(buf, 0, buf.length);
                if (n > 0) pcm.write(buf, 0, n);
            }
        } catch (Exception e) {
            if (!canceled) fail("录音失败：" + e.getClass().getSimpleName());
            return;
        } finally {
            try {
                if (rec != null) {
                    if (rec.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) {
                        rec.stop();
                    }
                    rec.release();
                }
            } catch (Exception ignored) { }
            recorder = null;
            recording = false;
        }
        if (canceled) return;
        if (pcm.size() == 0) {
            fail("没有录到声音，靠近麦克风再说一次");
            return;
        }
        upload(wav(pcm.toByteArray()));
    }

    private void upload(byte[] wav) {
        String base = activity.currentBaseUrl();
        if (base == null || base.isEmpty()) {
            fail("还没有连接电脑");
            return;
        }
        HttpURLConnection conn = null;
        try {
            URL url = new URL(base + "/api/asr/transcribe");
            conn = (HttpURLConnection) url.openConnection();
            uploadConn = conn;
            if (canceled) return;
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(10_000);
            conn.setReadTimeout(240_000);
            conn.setDoOutput(true);
            conn.setFixedLengthStreamingMode(wav.length);
            conn.setRequestProperty("Content-Type", "audio/wav");
            conn.setRequestProperty("Accept", "application/json");
            String cookie = CookieManager.getInstance().getCookie(base);
            if (cookie != null && !cookie.isEmpty()) {
                conn.setRequestProperty("Cookie", cookie);
            }
            try (OutputStream os = conn.getOutputStream()) {
                os.write(wav);
            }
            int code = conn.getResponseCode();
            InputStream is = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
            String body = readAll(is);
            if (canceled) return;
            JSONObject j;
            try {
                j = new JSONObject(body);
            } catch (Exception e) {
                j = new JSONObject();
            }
            if (code < 200 || code >= 300 || !j.optBoolean("ok", false)) {
                String msg = j.optString("error", "");
                if (msg.isEmpty()) msg = j.optString("detail", "转写失败");
                fail(msg + "（HTTP " + code + "）");
                return;
            }
            String text = j.optString("text", "").trim();
            if (text.isEmpty()) {
                fail("电脑没有听清，再说一次");
                return;
            }
            if (canceled) return;
            postResult(text, "");
        } catch (Exception e) {
            if (!canceled) fail("转写请求失败：" + e.getClass().getSimpleName());
        } finally {
            uploadConn = null;
            if (conn != null) conn.disconnect();
        }
    }

    private void postResult(String text, String error) {
        activity.runOnUiThread(() -> {
            if (!activity.isRemoteWeb(web)) return;
            try {
                String js = "if(window.onLaserVoice){window.onLaserVoice("
                        + JSONObject.quote(text == null ? "" : text) + ","
                        + JSONObject.quote(error == null ? "" : error) + ");}";
                web.evaluateJavascript(js, null);
            } catch (Exception ignored) { }
        });
    }

    private static byte[] wav(byte[] pcm) {
        int dataLen = pcm.length;
        byte[] out = new byte[44 + dataLen];
        writeAscii(out, 0, "RIFF");
        writeInt(out, 4, 36 + dataLen);
        writeAscii(out, 8, "WAVE");
        writeAscii(out, 12, "fmt ");
        writeInt(out, 16, 16);
        writeShort(out, 20, 1);             // PCM
        writeShort(out, 22, 1);             // mono
        writeInt(out, 24, RATE);
        writeInt(out, 28, RATE * 2);
        writeShort(out, 32, 2);
        writeShort(out, 34, 16);
        writeAscii(out, 36, "data");
        writeInt(out, 40, dataLen);
        System.arraycopy(pcm, 0, out, 44, dataLen);
        return out;
    }

    private static void writeAscii(byte[] b, int off, String s) {
        for (int i = 0; i < s.length(); i++) b[off + i] = (byte) s.charAt(i);
    }

    private static void writeInt(byte[] b, int off, int v) {
        b[off] = (byte) (v & 0xff);
        b[off + 1] = (byte) ((v >> 8) & 0xff);
        b[off + 2] = (byte) ((v >> 16) & 0xff);
        b[off + 3] = (byte) ((v >> 24) & 0xff);
    }

    private static void writeShort(byte[] b, int off, int v) {
        b[off] = (byte) (v & 0xff);
        b[off + 1] = (byte) ((v >> 8) & 0xff);
    }

    private static String readAll(InputStream is) throws Exception {
        if (is == null) return "";
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        try (InputStream in = is) {
            byte[] buf = new byte[4096];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        }
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }
}
