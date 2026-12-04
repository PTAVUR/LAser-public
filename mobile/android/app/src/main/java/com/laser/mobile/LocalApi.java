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
    private static final String K_MODEL_DIRTY = "model_dirty";
    private static final String K_PROMPT = "custom_prompt";
    private static final String K_PROMPT_SYNC = "prompt_sync";
    private static final String K_PROMPT_DIRTY = "prompt_dirty";

    private static final int MAX_CONTEXT = 24;               // 每次最多带这么多轮上下文
    private static final int MAX_CONTEXT_CHARS = 60_000;
    private static final int MAX_MSG_CHARS = 12_000;

    /** 超长消息保留头+尾：末尾往往才是真正的问题/指令。 */
    private static String clipForModel(String content) {
        if (content == null || content.length() <= MAX_MSG_CHARS) return content;
        int head = 7_000;
        int tail = MAX_MSG_CHARS - head;
        return content.substring(0, head) + "\n…（中间省略）…\n"
                + content.substring(content.length() - tail);
    }
    private static final int MAX_PROMPT_CHARS = 8_000;
    // 手机本机问答没有 .env 可调，固定给一组温和的复读抑制参数。
    private static final double FREQUENCY_PENALTY = 0.3;
    private static final double PRESENCE_PENALTY = 0.2;
    private static final int CONNECT_TIMEOUT_MS = 15_000;
    private static final int READ_TIMEOUT_MS = 120_000;

    // 默认只做普通问答，不主动声明"我是手机/本地模式"。
    // 只有用户明确要碰电脑文件、电脑程序或电脑端才有的功能时，才说明限制。
    private static final String SYSTEM_PROMPT =
            "你是 LAser 的问答助手。默认像普通助手一样直接回答，不要主动说明运行环境。"
            + "只有当用户明确要求读取/修改电脑上的文件、运行电脑程序、或调用只有电脑端 LAser "
            + "才有的功能时，才说明当前是手机本机模式：读不到电脑文件、不能执行电脑任务，"
            + "并建议连接电脑端。没有这类要求时，不要在回答里提“手机”“本地模式”“电脑端”。"
            + "不要重复上一句或上一段；如果发现自己在复读，立刻停止重复，继续新内容或收尾。"
            + "用简体中文回答，直接、准确；不确定就说明不确定，"
            + "不要假装已经操作了电脑。";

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
        return ApiKeyStore.load(c);
    }

    static String customPrompt(Context c) {
        String s = prefs(c).getString(K_PROMPT, "");
        return s == null ? "" : s.trim();
    }

    static boolean promptSync(Context c) {
        return prefs(c).getBoolean(K_PROMPT_SYNC, true);
    }

    static boolean isPromptDirty(Context c) {
        return prefs(c).getBoolean(K_PROMPT_DIRTY, false);
    }

    static void clearPromptDirty(Context c) {
        prefs(c).edit().putBoolean(K_PROMPT_DIRTY, false).apply();
    }

    /** 手机本机对话实际发送的系统提示词：固定规则 + 用户长期偏好。 */
    static String systemPrompt(Context c) {
        String extra = customPrompt(c);
        if (extra.isEmpty()) return SYSTEM_PROMPT;
        return SYSTEM_PROMPT
                + "\n\n# 用户的个性化要求\n"
                + "下面这些是用户长期偏好；在不违反上面的规则的前提下优先遵守：\n"
                + extra;
    }

    /** 手机本机界面保存提示词。sync=true 时标记 dirty，连上电脑后推回去。 */
    static String savePrompt(Context c, String rawPrompt, boolean sync,
                             boolean fromLocalUser) {
        String p = rawPrompt == null ? "" : rawPrompt.trim();
        if (p.length() > MAX_PROMPT_CHARS) {
            return "个性化提示词最多 " + MAX_PROMPT_CHARS + " 个字符";
        }
        String old = customPrompt(c);
        boolean oldSync = promptSync(c);
        SharedPreferences.Editor e = prefs(c).edit()
                .putString(K_PROMPT, p)
                .putBoolean(K_PROMPT_SYNC, sync);
        if (!fromLocalUser) {
            e.putBoolean(K_PROMPT_DIRTY, false);
        } else if (sync && (!p.equals(old) || (!oldSync && !p.isEmpty()))) {
            e.putBoolean(K_PROMPT_DIRTY, true);
        } else if (!sync) {
            e.putBoolean(K_PROMPT_DIRTY, false);
        }
        e.apply();
        return "";
    }

    /** 电脑页面同步下来的提示词；只在手机端开着同步时采用。 */
    static void setPromptFromPc(Context c, String rawPrompt, boolean sync) {
        String p = rawPrompt == null ? "" : rawPrompt.trim();
        if (p.length() > MAX_PROMPT_CHARS) p = p.substring(0, MAX_PROMPT_CHARS);
        prefs(c).edit()
                .putString(K_PROMPT, p)
                .putBoolean(K_PROMPT_SYNC, sync)
                .putBoolean(K_PROMPT_DIRTY, false)
                .apply();
    }

    static void setPromptSyncFromPc(Context c, boolean sync) {
        SharedPreferences.Editor e = prefs(c).edit().putBoolean(K_PROMPT_SYNC, sync);
        if (!sync) e.putBoolean(K_PROMPT_DIRTY, false);
        e.apply();
    }

    static String configJson(Context c) {
        try {
            JSONObject o = new JSONObject();
            o.put("base_url", base(c));
            o.put("model", model(c));
            o.put("has_key", !key(c).isEmpty());
            o.put("prompt", customPrompt(c));
            o.put("prompt_sync", promptSync(c));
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
        String oldBase = base(c);
        SharedPreferences.Editor e = prefs(c).edit()
                .putString(K_BASE, b)
                .putString(K_MODEL, m);
        if (!k.isEmpty()) {
            ApiKeyStore.save(c, k);
        } else if (!b.equals(oldBase)) {
            // 地址变了但 Key 留空：本机/电脑都一样，不能让旧 Key 跟着发到新地址。
            ApiKeyStore.clear(c);
        }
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

    /** 同步阻塞调用；只从后台线程调用。成功返回助手正文，失败抛 LocalApiException。 */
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
                String sysText = systemPrompt(c);
                int total = sysText.length();
                for (int i = input.length() - 1; i >= 0 && picked.size() < MAX_CONTEXT; i--) {
                    JSONObject src = input.optJSONObject(i);
                    if (src == null) continue;
                    String role = src.optString("role", "");
                    if (!"user".equals(role) && !"assistant".equals(role)) continue;
                    String content = src.optString("content", "").trim();
                    if (content.isEmpty()) continue;
                    if (content.length() > MAX_MSG_CHARS) {
                        content = clipForModel(content);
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
                put(sys, "content", sysText);
                messages.put(sys);
                for (JSONObject msg : picked) messages.put(msg);

                JSONObject payload = new JSONObject();
                put(payload, "model", m);
                put(payload, "messages", messages);
                put(payload, "temperature", 0.7);
                put(payload, "frequency_penalty", FREQUENCY_PENALTY);
                put(payload, "presence_penalty", PRESENCE_PENALTY);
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
                    conn.setInstanceFollowRedirects(false);
                    conn.setDoOutput(true);
                    conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                    conn.setRequestProperty("Accept", "text/event-stream, application/json");
                    conn.setRequestProperty("User-Agent", "LAser-Mobile/0.3.7");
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
