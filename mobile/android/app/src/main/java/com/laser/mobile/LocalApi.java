package com.laser.mobile;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * 手机本机 API 配置、离线对话与聊天记录（2026-11-27）。
 *
 * 为什么单独一个类：电脑 APP 关掉后 WebView 里的 LAser 就没了，但手机既然
 * 存了网关 / 模型 / Key，就应该还能直接问答。这里只做 OpenAI 兼容的
 * `/chat/completions`，不跑工具、不碰电脑文件 —— 和桌面端的完整能力分开。
 *
 * Key 存在应用私有 SharedPreferences（`allowBackup=false`）。不上传到别处，
 * 也不写日志；错误信息里会把它替换掉。
 */
final class LocalApi {

    private static final String PREFS = "laser_local";
    private static final String K_BASE = "base_url";
    private static final String K_MODEL = "model";
    private static final String K_KEY = "api_key";
    private static final String K_HISTORY = "history";
    private static final String K_MODEL_DIRTY = "model_dirty";

    private static final int MAX_HISTORY = 80;              // 本机最多留这么多条
    private static final int MAX_HISTORY_CHARS = 240_000;
    private static final int MAX_CONTEXT = 24;               // 每次最多带这么多轮上下文
    private static final int MAX_CONTEXT_CHARS = 60_000;
    private static final int MAX_MSG_CHARS = 12_000;
    private static final int CONNECT_TIMEOUT_MS = 15_000;
    private static final int READ_TIMEOUT_MS = 120_000;

    private static final String SYSTEM_PROMPT =
            "你是 LAser 的手机本机问答模式。电脑端当前没有连接，你不能读取电脑文件、"
            + "不能执行工具或命令，只能根据对话做纯文本问答。用简体中文回答，直接、准确；"
            + "不确定就说明不确定，不要假装已经操作了电脑。";

    private LocalApi() { }

    static SharedPreferences prefs(Context c) {
        return c.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static String base(Context c) {
        return prefs(c).getString(K_BASE, "");
    }

    static String model(Context c) {
        return prefs(c).getString(K_MODEL, "");
    }

    static String key(Context c) {
        return prefs(c).getString(K_KEY, "");
    }

    static String configJson(Context c) {
        try {
            JSONObject o = new JSONObject();
            o.put("base_url", base(c));
            o.put("model", model(c));
            o.put("has_key", !key(c).isEmpty());
            return o.toString();
        } catch (Exception e) {
            return "{}";
        }
    }

    /** 本机界面保存：模型变了就标记 dirty，等连上电脑后推回去。 */
    static String saveConfig(Context c, String rawBase, String rawModel, String rawKey) {
        return writeConfig(c, rawBase, rawModel, rawKey, true);
    }

    /** 电脑页面明确保存过来：地址/模型/Key 一起落盘，并清掉 dirty。 */
    static String saveFromPc(Context c, String rawBase, String rawModel, String rawKey) {
        return writeConfig(c, rawBase, rawModel, rawKey, false);
    }

    private static String writeConfig(Context c, String rawBase, String rawModel,
                                      String rawKey, boolean fromLocalUser) {
        String b = rawBase == null ? "" : rawBase.trim();
        String m = rawModel == null ? "" : rawModel.trim();
        String k = rawKey == null ? "" : rawKey.trim();
        if (b.isEmpty()) return "接口地址不能为空";
        if (!b.contains("://")) b = "https://" + b;
        while (b.endsWith("/")) b = b.substring(0, b.length() - 1);
        if (b.length() > 500) return "接口地址太长";
        if (b.indexOf('?') >= 0 || b.indexOf('#') >= 0) return "接口地址不要带 ? 或 #";
        for (int i = 0; i < b.length(); i++) {
            char ch = b.charAt(i);
            if (ch <= 0x20 || ch == 0x7f) return "接口地址里不能有空格或控制字符";
        }
        try {
            URL u = new URL(b);
            String scheme = u.getProtocol();
            if (!"http".equalsIgnoreCase(scheme) && !"https".equalsIgnoreCase(scheme)) {
                return "接口地址要以 http:// 或 https:// 开头";
            }
            if (u.getHost() == null || u.getHost().isEmpty()) return "接口地址里没有主机名";
        } catch (Exception e) {
            return "接口地址格式不对，例如 https://api.example.com/v1";
        }
        if (m.isEmpty()) return "模型名不能为空";
        if (m.length() > 120) return "模型名太长";
        for (int i = 0; i < m.length(); i++) {
            char ch = m.charAt(i);
            if (ch < 0x20 || ch == 0x7f) return "模型名里有控制字符";
        }
        if (k.length() > 500) return "API Key 太长";
        for (int i = 0; i < k.length(); i++) {
            char ch = k.charAt(i);
            if (ch == '\r' || ch == '\n') return "API Key 里不能有换行";
        }
        String oldModel = model(c);
        SharedPreferences.Editor e = prefs(c).edit()
                .putString(K_BASE, b)
                .putString(K_MODEL, m);
        if (!k.isEmpty()) e.putString(K_KEY, k);   // 留空 = 不改原来那把
        if (!fromLocalUser) {
            e.putBoolean(K_MODEL_DIRTY, false);
        } else if (!m.equals(oldModel)) {
            e.putBoolean(K_MODEL_DIRTY, true);
        }
        e.apply();
        return "";
    }

    static boolean isModelDirty(Context c) {
        return prefs(c).getBoolean(K_MODEL_DIRTY, false);
    }

    static void clearModelDirty(Context c) {
        prefs(c).edit().putBoolean(K_MODEL_DIRTY, false).apply();
    }

    /** 电脑页面加载时同步过来的模型；只动模型，不动本机网关/Key。 */
    static void setModelFromPc(Context c, String rawModel) {
        String m = rawModel == null ? "" : rawModel.trim();
        if (m.isEmpty() || m.length() > 120) return;
        prefs(c).edit()
                .putString(K_MODEL, m)
                .putBoolean(K_MODEL_DIRTY, false)
                .apply();
    }

    /** 本机还没填过网关时，把电脑的地址抄过来；已填过就不覆盖。 */
    static void setBaseIfEmpty(Context c, String rawBase) {
        if (!base(c).isEmpty()) return;
        String b = rawBase == null ? "" : rawBase.trim();
        if (b.isEmpty()) return;
        if (!b.contains("://")) b = "https://" + b;
        while (b.endsWith("/")) b = b.substring(0, b.length() - 1);
        if (b.length() > 500 || b.indexOf('?') >= 0 || b.indexOf('#') >= 0) return;
        try {
            URL u = new URL(b);
            String scheme = u.getProtocol();
            if (!"http".equalsIgnoreCase(scheme) && !"https".equalsIgnoreCase(scheme)) return;
            if (u.getHost() == null || u.getHost().isEmpty()) return;
        } catch (Exception e) {
            return;
        }
        prefs(c).edit().putString(K_BASE, b).apply();
    }

    static String history(Context c) {
        String raw = prefs(c).getString(K_HISTORY, "[]");
        try {
            JSONArray a = new JSONArray(raw);
            trimHistory(a);
            return a.toString();
        } catch (Exception e) {
            return "[]";
        }
    }

    static void saveHistory(Context c, String raw) {
        if (raw == null) return;
        try {
            JSONArray in = new JSONArray(raw);
            JSONArray out = new JSONArray();
            int start = Math.max(0, in.length() - MAX_HISTORY);
            int total = 0;
            for (int i = start; i < in.length(); i++) {
                JSONObject m = in.optJSONObject(i);
                if (m == null) continue;
                String role = m.optString("role", "");
                if (!"user".equals(role) && !"assistant".equals(role)) continue;
                String content = m.optString("content", "");
                if (content.isEmpty()) continue;
                if (content.length() > MAX_MSG_CHARS) {
                    content = content.substring(content.length() - MAX_MSG_CHARS);
                }
                while (out.length() > 0 && total + content.length() > MAX_HISTORY_CHARS) {
                    JSONObject old = out.optJSONObject(0);
                    total -= old == null ? 0 : old.optString("content", "").length();
                    out.remove(0);
                }
                if (total + content.length() > MAX_HISTORY_CHARS) continue;
                out.put(new JSONObject().put("role", role).put("content", content));
                total += content.length();
            }
            prefs(c).edit().putString(K_HISTORY, out.toString()).apply();
        } catch (Exception ignored) {
            // 坏历史不阻塞聊天：下一次 saveHistory 会覆盖它
        }
    }

    private static void trimHistory(JSONArray a) {
        try {
            while (a.length() > MAX_HISTORY) a.remove(0);
            int total = 0;
            List<JSONObject> keep = new ArrayList<>();
            for (int i = a.length() - 1; i >= 0; i--) {
                JSONObject m = a.optJSONObject(i);
                if (m == null) continue;
                String role = m.optString("role", "");
                if (!"user".equals(role) && !"assistant".equals(role)) continue;
                String content = m.optString("content", "");
                if (content.isEmpty()) continue;
                if (content.length() > MAX_MSG_CHARS) {
                    content = content.substring(content.length() - MAX_MSG_CHARS);
                }
                if (total + content.length() > MAX_HISTORY_CHARS && !keep.isEmpty()) break;
                m.put("content", content);
                keep.add(m);
                total += content.length();
            }
            Collections.reverse(keep);
            for (int i = a.length() - 1; i >= 0; i--) a.remove(i);
            for (JSONObject m : keep) a.put(m);
        } catch (Exception ignored) { }
    }

    /** 同步阻塞调用；只从后台线程调用。成功返回助手正文，失败抛 LocalApiException。 */
    static String chat(Context c, String messagesJson) throws LocalApiException {
        String b = base(c).trim();
        String m = model(c).trim();
        String k = key(c).trim();
        if (b.isEmpty() || m.isEmpty()) {
            throw new LocalApiException("还没有配置接口地址或模型，点右上角「设置」填一下。");
        }

        JSONArray input;
        try {
            input = new JSONArray(messagesJson == null ? "[]" : messagesJson);
        } catch (Exception e) {
            throw new LocalApiException("对话内容格式不对，重开一次试试。");
        }

        List<JSONObject> picked = new ArrayList<>();
        int total = SYSTEM_PROMPT.length();
        for (int i = input.length() - 1; i >= 0 && picked.size() < MAX_CONTEXT; i--) {
            JSONObject src = input.optJSONObject(i);
            if (src == null) continue;
            String role = src.optString("role", "");
            if (!"user".equals(role) && !"assistant".equals(role)) continue;
            String content = src.optString("content", "").trim();
            if (content.isEmpty()) continue;
            if (content.length() > MAX_MSG_CHARS) {
                content = content.substring(0, MAX_MSG_CHARS);
            }
            if (total + content.length() > MAX_CONTEXT_CHARS && !picked.isEmpty()) break;
            JSONObject msg = new JSONObject();
            put(msg, "role", role);
            put(msg, "content", content);
            picked.add(msg);
            total += content.length();
        }
        Collections.reverse(picked);
        if (picked.isEmpty()) throw new LocalApiException("没有要发送的内容。");

        JSONArray messages = new JSONArray();
        JSONObject sys = new JSONObject();
        put(sys, "role", "system");
        put(sys, "content", SYSTEM_PROMPT);
        messages.put(sys);
        for (JSONObject msg : picked) messages.put(msg);

        JSONObject payload = new JSONObject();
        put(payload, "model", m);
        put(payload, "messages", messages);
        put(payload, "temperature", 0.7);
        put(payload, "max_tokens", 2400);
        put(payload, "stream", false);

        HttpURLConnection conn = null;
        try {
            URL url = new URL(endpoint(b));
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(CONNECT_TIMEOUT_MS);
            conn.setReadTimeout(READ_TIMEOUT_MS);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            conn.setRequestProperty("Accept", "application/json");
            conn.setRequestProperty("User-Agent", "LAser-Mobile/0.2");
            if (!k.isEmpty()) conn.setRequestProperty("Authorization", "Bearer " + k);

            byte[] body = payload.toString().getBytes(StandardCharsets.UTF_8);
            conn.setFixedLengthStreamingMode(body.length);
            try (OutputStream os = conn.getOutputStream()) {
                os.write(body);
            }

            int code = conn.getResponseCode();
            InputStream is = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
            String text = readAll(is);
            if (code < 200 || code >= 300) {
                throw new LocalApiException("接口返回 " + code + "：" + redact(errorDetail(text), k));
            }

            JSONObject j = new JSONObject(text);
            JSONArray choices = j.optJSONArray("choices");
            if (choices == null || choices.length() == 0) {
                throw new LocalApiException("接口没有返回 choices。");
            }
            JSONObject choice = choices.optJSONObject(0);
            if (choice == null) throw new LocalApiException("接口返回的 choices 是空的。");
            JSONObject message = choice.optJSONObject("message");
            Object contentObj = message != null ? message.opt("content") : choice.opt("text");
            String content = textOf(contentObj).trim();
            if (content.isEmpty()) throw new LocalApiException("接口返回了空内容。");
            if ("length".equals(choice.optString("finish_reason", ""))) {
                content += "\n\n（回答达到长度上限，被截断了。）";
            }
            return content;
        } catch (LocalApiException e) {
            throw e;
        } catch (java.net.SocketTimeoutException e) {
            throw new LocalApiException("接口超时了。网关或电脑可能没响应，稍后再试。");
        } catch (javax.net.ssl.SSLException e) {
            throw new LocalApiException("HTTPS 证书校验失败：" + clip(safe(e.getMessage()), 120));
        } catch (java.net.UnknownHostException e) {
            throw new LocalApiException("找不到接口主机：" + clip(safe(e.getMessage()), 120));
        } catch (Exception e) {
            throw new LocalApiException("连接接口失败：" + clip(safe(e.getMessage()), 160));
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /**
     * 流式调用。事件在后台线程回调，调用方负责切到 UI 线程。
     * 用户取消时不再回调 error，半截内容由 bridge/Store 标记为 stopped。
     */
    static StreamHandle streamChat(Context c, String messagesJson, StreamListener listener) {
        final Context ctx = c.getApplicationContext();
        final StreamHandle handle = new StreamHandle();
        new Thread(() -> {
            String b = base(ctx).trim();
            String m = model(ctx).trim();
            String k = key(ctx).trim();
            if (b.isEmpty() || m.isEmpty()) {
                listener.onError("还没有配置接口地址或模型，点右上角「设置」填一下。");
                return;
            }
            JSONArray input;
            try {
                input = new JSONArray(messagesJson == null ? "[]" : messagesJson);
            } catch (Exception e) {
                listener.onError("对话内容格式不对，重开一次试试。");
                return;
            }
            try {
                List<JSONObject> picked = new ArrayList<>();
                int total = SYSTEM_PROMPT.length();
                for (int i = input.length() - 1; i >= 0 && picked.size() < MAX_CONTEXT; i--) {
                    JSONObject src = input.optJSONObject(i);
                    if (src == null) continue;
                    String role = src.optString("role", "");
                    if (!"user".equals(role) && !"assistant".equals(role)) continue;
                    String content = src.optString("content", "").trim();
                    if (content.isEmpty()) continue;
                    if (content.length() > MAX_MSG_CHARS) {
                        content = content.substring(0, MAX_MSG_CHARS);
                    }
                    if (total + content.length() > MAX_CONTEXT_CHARS && !picked.isEmpty()) break;
                    JSONObject msg = new JSONObject();
                    put(msg, "role", role);
                    put(msg, "content", content);
                    picked.add(msg);
                    total += content.length();
                }
                Collections.reverse(picked);
                if (picked.isEmpty()) {
                    listener.onError("没有要发送的内容。");
                    return;
                }

                JSONArray messages = new JSONArray();
                JSONObject sys = new JSONObject();
                put(sys, "role", "system");
                put(sys, "content", SYSTEM_PROMPT);
                messages.put(sys);
                for (JSONObject msg : picked) messages.put(msg);

                JSONObject payload = new JSONObject();
                put(payload, "model", m);
                put(payload, "messages", messages);
                put(payload, "temperature", 0.7);
                put(payload, "max_tokens", 2400);
                put(payload, "stream", true);

                HttpURLConnection conn = null;
                try {
                    URL url = new URL(endpoint(b));
                    conn = (HttpURLConnection) url.openConnection();
                    handle.conn = conn;
                    conn.setRequestMethod("POST");
                    conn.setConnectTimeout(CONNECT_TIMEOUT_MS);
                    conn.setReadTimeout(180_000);
                    conn.setDoOutput(true);
                    conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                    conn.setRequestProperty("Accept", "text/event-stream, application/json");
                    conn.setRequestProperty("User-Agent", "LAser-Mobile/0.2");
                    if (!k.isEmpty()) conn.setRequestProperty("Authorization", "Bearer " + k);

                    byte[] body = payload.toString().getBytes(StandardCharsets.UTF_8);
                    conn.setFixedLengthStreamingMode(body.length);
                    try (OutputStream os = conn.getOutputStream()) {
                        os.write(body);
                    }

                    int code = conn.getResponseCode();
                    if (handle.canceled) return;
                    if (code < 200 || code >= 300) {
                        String text = readAll(code >= 400 ? conn.getErrorStream() : conn.getInputStream());
                        throw new LocalApiException("接口返回 " + code + "：" + redact(errorDetail(text), k));
                    }
                    listener.onStart();

                    boolean sawData = false;
                    String usage = "";
                    StringBuilder raw = new StringBuilder();
                    try (BufferedReader br = new BufferedReader(
                            new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8))) {
                        String line;
                        while ((line = br.readLine()) != null) {
                            if (handle.canceled) return;
                            raw.append(line).append('\n');
                            if (!line.startsWith("data:")) continue;
                            sawData = true;
                            String data = line.substring(5).trim();
                            if (data.isEmpty()) continue;
                            if ("[DONE]".equals(data)) break;
                            JSONObject j;
                            try {
                                j = new JSONObject(data);
                            } catch (Exception ignored) {
                                continue;
                            }
                            JSONObject u = j.optJSONObject("usage");
                            if (u != null) usage = u.toString();
                            JSONObject err = j.optJSONObject("error");
                            if (err != null) {
                                String msg = err.optString("message", "接口返回错误");
                                throw new LocalApiException(redact(msg, k));
                            }
                            JSONArray choices = j.optJSONArray("choices");
                            if (choices == null || choices.length() == 0) continue;
                            JSONObject choice = choices.optJSONObject(0);
                            if (choice == null) continue;
                            JSONObject delta = choice.optJSONObject("delta");
                            if (delta == null) delta = choice.optJSONObject("message");
                            if (delta == null) {
                                String text = choice.optString("text", "");
                                if (!text.isEmpty()) listener.onDelta(false, text);
                                continue;
                            }
                            String reasoning = delta.optString("reasoning_content",
                                    delta.optString("reasoning", ""));
                            String content = textOf(delta.opt("content"));
                            if (!reasoning.isEmpty()) listener.onDelta(true, reasoning);
                            if (!content.isEmpty()) listener.onDelta(false, content);
                        }
                    }
                    if (handle.canceled) return;
                    if (!sawData) {
                        // 网关不支持 SSE 时可能直接回一整段 JSON；按非流式收尾。
                        String all = raw.toString().trim();
                        if (!all.isEmpty()) {
                            try {
                                JSONObject j = new JSONObject(all);
                                JSONObject u = j.optJSONObject("usage");
                                if (u != null) usage = u.toString();
                                JSONArray choices = j.optJSONArray("choices");
                                JSONObject choice = choices == null ? null : choices.optJSONObject(0);
                                JSONObject message = choice == null ? null : choice.optJSONObject("message");
                                String content = textOf(message != null
                                        ? message.opt("content")
                                        : (choice == null ? null : choice.opt("text")));
                                if (!content.isEmpty()) listener.onDelta(false, content);
                            } catch (Exception ignored) {
                                // 真的不是 JSON 就不猜
                            }
                        }
                    }
                    listener.onDone(usage);
                } catch (LocalApiException e) {
                    if (!handle.canceled) listener.onError(e.getMessage());
                } catch (java.net.SocketTimeoutException e) {
                    if (!handle.canceled) listener.onError("接口超时了。网关或电脑可能没响应，稍后再试。");
                } catch (javax.net.ssl.SSLException e) {
                    if (!handle.canceled) listener.onError("HTTPS 证书校验失败：" + clip(safe(e.getMessage()), 120));
                } catch (java.net.UnknownHostException e) {
                    if (!handle.canceled) listener.onError("找不到接口主机：" + clip(safe(e.getMessage()), 120));
                } catch (Exception e) {
                    if (!handle.canceled) listener.onError("连接接口失败：" + clip(safe(e.getMessage()), 160));
                } finally {
                    handle.done = true;
                    if (conn != null) conn.disconnect();
                }
            } catch (LocalApiException e) {
                listener.onError(e.getMessage());
            } catch (Exception e) {
                listener.onError("本机请求失败：" + clip(safe(e.getMessage()), 160));
            }
        }, "laser-chat-stream").start();
        return handle;
    }

    interface StreamListener {
        void onStart();
        void onDelta(boolean reasoning, String text);
        void onDone(String usageJson);
        void onError(String message);
    }

    static final class StreamHandle {
        volatile boolean canceled;
        volatile boolean done;
        volatile HttpURLConnection conn;

        void cancel() {
            canceled = true;
            HttpURLConnection c = conn;
            if (c != null) {
                try { c.disconnect(); } catch (Exception ignored) { }
            }
        }
    }

    private static String endpoint(String base) {
        String b = base.trim();
        while (b.endsWith("/")) b = b.substring(0, b.length() - 1);
        if (b.endsWith("/chat/completions")) return b;
        return b + "/chat/completions";
    }

    private static void put(JSONObject obj, String key, Object value) throws LocalApiException {
        try {
            obj.put(key, value);
        } catch (Exception e) {
            throw new LocalApiException("构造请求失败，重开一次试试。");
        }
    }

    private static String textOf(Object o) {
        if (o == null || o == JSONObject.NULL) return "";
        if (o instanceof String) return (String) o;
        if (o instanceof JSONArray) {
            StringBuilder sb = new StringBuilder();
            JSONArray a = (JSONArray) o;
            for (int i = 0; i < a.length(); i++) {
                Object it = a.opt(i);
                if (it instanceof JSONObject) {
                    JSONObject jo = (JSONObject) it;
                    String t = jo.optString("text", jo.optString("content", ""));
                    if (!t.isEmpty()) {
                        if (sb.length() > 0) sb.append('\n');
                        sb.append(t);
                    }
                } else if (it != null && it != JSONObject.NULL) {
                    if (sb.length() > 0) sb.append('\n');
                    sb.append(String.valueOf(it));
                }
            }
            return sb.toString();
        }
        return String.valueOf(o);
    }

    private static String errorDetail(String body) {
        if (body == null || body.trim().isEmpty()) return "没有返回错误详情";
        try {
            JSONObject j = new JSONObject(body);
            JSONObject err = j.optJSONObject("error");
            if (err != null) {
                String msg = err.optString("message", "");
                if (!msg.isEmpty()) return msg;
            }
            String d = j.optString("detail", "");
            if (!d.isEmpty()) return d;
            String m = j.optString("message", "");
            if (!m.isEmpty()) return m;
        } catch (Exception ignored) { }
        return body.trim();
    }

    private static String redact(String text, String key) {
        String out = clip(safe(text), 400);
        if (key != null && !key.isEmpty()) out = out.replace(key, "***");
        return out.replaceAll("sk-[A-Za-z0-9_\\-]{8,}", "sk-***");
    }

    private static String readAll(InputStream is) throws Exception {
        if (is == null) return "";
        StringBuilder sb = new StringBuilder();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(is, StandardCharsets.UTF_8))) {
            char[] buf = new char[4096];
            int n;
            while ((n = br.read(buf)) > 0) sb.append(buf, 0, n);
        }
        return sb.toString();
    }

    private static String safe(String s) {
        return s == null ? "" : s;
    }

    private static String clip(String s, int n) {
        String t = safe(s).trim();
        return t.length() <= n ? t : t.substring(0, n) + "…";
    }

    static final class LocalApiException extends Exception {
        LocalApiException(String message) {
            super(message);
        }
    }
}
