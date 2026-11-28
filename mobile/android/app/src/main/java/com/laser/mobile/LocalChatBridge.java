package com.laser.mobile;

import android.webkit.JavascriptInterface;
import android.webkit.WebView;

import org.json.JSONObject;

/**
 * 本机聊天页和 Java 之间的桥（M4 · 2026-11-28）。
 *
 * 页面不再自己维护一个扁平数组：所有会话、消息树、分支选择都走
 * LocalChatStore（SQLite）；流式增量由 LocalApi 的后台线程推回来。
 *
 * 网页只需要接住一个事件：
 *   window.LaserChatEvent(JSON.stringify({type, conversationId, messageId, delta, ...}))
 */
final class LocalChatBridge {

    private final MainActivity activity;
    private final WebView web;
    private final LocalChatStore store;

    private final Object lock = new Object();
    private LocalApi.StreamHandle stream;
    private String streamConvId = "";
    private String streamMsgId = "";
    private String streamAnswer = "";
    private String streamThinking = "";
    private long lastPersist;
    private int streamSeq;

    LocalChatBridge(MainActivity activity, WebView web) {
        this.activity = activity;
        this.web = web;
        this.store = LocalChatStore.get(activity);
        this.store.markStaleStreaming();
    }

    // ── 配置 ──────────────────────────────────────────────────

    @JavascriptInterface
    public String config() {
        return LocalApi.configJson(activity);
    }

    @JavascriptInterface
    public String saveConfig(String base, String model, String key) {
        String err = LocalApi.saveConfig(activity, base, model, key);
        if (err.isEmpty()) activity.onLocalConfigSaved();
        try {
            JSONObject o = new JSONObject();
            o.put("ok", err.isEmpty());
            o.put("error", err);
            return o.toString();
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"保存失败\"}";
        }
    }

    // ── 会话列表 / 打开 / 新建 / 置顶 / 改名 ─────────────────

    @JavascriptInterface
    public String listConversations() {
        return store.listJson();
    }

    @JavascriptInterface
    public String ensureConversation() {
        try {
            JSONObject o = new JSONObject();
            o.put("id", store.ensureConversation());
            return o.toString();
        } catch (Exception e) {
            return "{}";
        }
    }

    @JavascriptInterface
    public String newConversation() {
        try {
            JSONObject o = new JSONObject();
            o.put("id", store.createConversation(""));
            return o.toString();
        } catch (Exception e) {
            return "{}";
        }
    }

    @JavascriptInterface
    public String openConversation(String id) {
        return store.openJson(id);
    }

    @JavascriptInterface
    public void renameConversation(String id, String title) {
        store.renameConversation(id, title);
    }

    @JavascriptInterface
    public void pinConversation(String id, boolean pinned) {
        store.pinConversation(id, pinned);
    }

    // ── 发送 / 重新生成 / 编辑重发 / 撤回 / 切版本 ────────────

    @JavascriptInterface
    public String send(String convId, String parentId, String text) {
        String body = text == null ? "" : text.trim();
        if (body.isEmpty()) return err("内容不能为空");
        synchronized (lock) {
            if (busyLocked()) return err("上一条还在生成，先等它结束或点停止。");
        }
        String parent = parentId;
        if (parent == null || parent.isEmpty()) parent = store.leafId(convId);
        String userId = store.appendMessage(convId, parent, "user", body, "done",
                LocalApi.model(activity));
        String assistantId = store.appendMessage(convId, userId, "assistant", "", "pending",
                LocalApi.model(activity));
        JSONObject out = new JSONObject();
        try {
            out.put("ok", true);
            out.put("conversationId", convId);
            out.put("userMessageId", userId);
            out.put("assistantMessageId", assistantId);
        } catch (Exception ignored) { }
        startStream(convId, assistantId, store.contextJson(convId, userId));
        return out.toString();
    }

    @JavascriptInterface
    public String regenerate(String convId, String assistantId) {
        LocalChatStore.Message old = store.message(convId, assistantId);
        if (old == null || !"assistant".equals(old.role)) return err("找不到这条回答");
        synchronized (lock) {
            if (busyLocked()) return err("上一条还在生成，先等它结束或点停止。");
        }
        String userParent = old.parentId;
        String assistant = store.appendMessage(convId, userParent, "assistant", "", "pending",
                LocalApi.model(activity));
        JSONObject out = new JSONObject();
        try {
            out.put("ok", true);
            out.put("assistantMessageId", assistant);
        } catch (Exception ignored) { }
        startStream(convId, assistant, store.contextJson(convId, userParent));
        return out.toString();
    }

    @JavascriptInterface
    public String editAndResend(String convId, String userId, String text) {
        String body = text == null ? "" : text.trim();
        if (body.isEmpty()) return err("内容不能为空");
        LocalChatStore.Message old = store.message(convId, userId);
        if (old == null || !"user".equals(old.role)) return err("找不到这条提问");
        synchronized (lock) {
            if (busyLocked()) return err("上一条还在生成，先等它结束或点停止。");
        }
        String newUser = store.appendMessage(convId, old.parentId, "user", body, "done",
                LocalApi.model(activity));
        String assistant = store.appendMessage(convId, newUser, "assistant", "", "pending",
                LocalApi.model(activity));
        JSONObject out = new JSONObject();
        try {
            out.put("ok", true);
            out.put("userMessageId", newUser);
            out.put("assistantMessageId", assistant);
        } catch (Exception ignored) { }
        startStream(convId, assistant, store.contextJson(convId, newUser));
        return out.toString();
    }

    @JavascriptInterface
    public String retract(String convId, String messageId) {
        return store.retract(convId, messageId);
    }

    @JavascriptInterface
    public String selectVersion(String convId, String messageId) {
        return store.selectVersion(convId, messageId);
    }

    @JavascriptInterface
    public String stop() {
        synchronized (lock) {
            if (stream == null) return "{\"ok\":true}";
            LocalApi.StreamHandle h = stream;
            streamSeq++;
            stream = null;
            h.cancel();
            if (!streamMsgId.isEmpty()) {
                store.updateMessage(streamMsgId, streamAnswer, streamThinking, "stopped", "");
            }
            post(event("stopped", streamConvId, streamMsgId));
            streamConvId = "";
            streamMsgId = "";
            streamAnswer = "";
            streamThinking = "";
        }
        return "{\"ok\":true}";
    }

    /** 页面切换/重载时查询某条会话是否还在流；返回状态，不阻塞。 */
    @JavascriptInterface
    public String streamState(String convId) {
        try {
            JSONObject o = new JSONObject();
            synchronized (lock) {
                o.put("streaming", stream != null && convId != null
                        && convId.equals(streamConvId));
                o.put("messageId", stream != null ? streamMsgId : "");
            }
            return o.toString();
        } catch (Exception e) {
            return "{\"streaming\":false,\"messageId\":\"\"}";
        }
    }

    // ── 流式任务 ──────────────────────────────────────────────

    private boolean busyLocked() {
        return stream != null;
    }

    private void startStream(String convId, String assistantId, String contextJson) {
        final int seq;
        synchronized (lock) {
            streamSeq++;
            seq = streamSeq;
            streamConvId = convId;
            streamMsgId = assistantId;
            streamAnswer = "";
            streamThinking = "";
            lastPersist = 0L;
        }
        LocalApi.StreamHandle h = LocalApi.streamChat(activity, contextJson,
                new LocalApi.StreamListener() {
                    @Override
                    public void onStart() {
                        synchronized (lock) {
                            if (seq != streamSeq) return;
                        }
                        post(event("start", convId, assistantId));
                    }

                    @Override
                    public void onDelta(boolean reasoning, String text) {
                        if (text == null || text.isEmpty()) return;
                        synchronized (lock) {
                            if (seq != streamSeq) return;
                            if (reasoning) streamThinking += text;
                            else streamAnswer += text;
                            long now = System.currentTimeMillis();
                            if (now - lastPersist > 500 || streamAnswer.length() + streamThinking.length() > 12000) {
                                lastPersist = now;
                                store.updateMessage(assistantId, streamAnswer, streamThinking,
                                        "streaming", "");
                            }
                            JSONObject o = event(reasoning ? "reasoning" : "answer", convId, assistantId);
                            try {
                                o.put("delta", text);
                            } catch (Exception ignored) { }
                            post(o);
                        }
                    }

                    @Override
                    public void onDone(String usageJson) {
                        synchronized (lock) {
                            if (seq != streamSeq) return;
                            String answer = streamAnswer;
                            String thinking = streamThinking;
                            boolean empty = answer.trim().isEmpty() && thinking.trim().isEmpty();
                            store.updateMessage(assistantId, answer, thinking,
                                    empty ? "error" : "done",
                                    empty ? "接口没有返回内容。" : "");
                            JSONObject o = event(empty ? "error" : "done", convId, assistantId);
                            try {
                                if (empty) o.put("error", "接口没有返回内容。");
                                if (usageJson != null && !usageJson.isEmpty()) {
                                    o.put("usage", new JSONObject(usageJson));
                                }
                            } catch (Exception ignored) { }
                            post(o);
                            clearLocked();
                        }
                    }

                    @Override
                    public void onError(String message) {
                        synchronized (lock) {
                            if (seq != streamSeq) return;
                            String msg = message == null || message.isEmpty() ? "请求失败。" : message;
                            store.updateMessage(assistantId, streamAnswer, streamThinking, "error", msg);
                            JSONObject o = event("error", convId, assistantId);
                            try {
                                o.put("error", msg);
                            } catch (Exception ignored) { }
                            post(o);
                            clearLocked();
                        }
                    }
                });
        synchronized (lock) {
            if (seq == streamSeq) stream = h;
        }
    }

    private void clearLocked() {
        streamSeq++;
        stream = null;
        streamConvId = "";
        streamMsgId = "";
        streamAnswer = "";
        streamThinking = "";
    }

    private JSONObject event(String type, String convId, String messageId) {
        JSONObject o = new JSONObject();
        try {
            o.put("type", type);
            o.put("conversationId", convId);
            o.put("messageId", messageId);
        } catch (Exception ignored) { }
        return o;
    }

    private void post(JSONObject payload) {
        final String json = payload == null ? "{}" : payload.toString();
        activity.runOnUiThread(() -> {
            if (!activity.isLocalWeb(web)) return;
            try {
                web.evaluateJavascript(
                        "if(window.LaserChatEvent){window.LaserChatEvent(" + JSONObject.quote(json) + ");}",
                        null);
            } catch (Exception ignored) { }
        });
    }

    private String err(String message) {
        try {
            JSONObject o = new JSONObject();
            o.put("ok", false);
            o.put("error", message == null ? "请求失败" : message);
            return o.toString();
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"请求失败\"}";
        }
    }

    // ── 旧的扫码/连接入口（保留给设置页）─────────────────────

    @JavascriptInterface
    public void retryRemote() {
        activity.retryRemote();
    }

    @JavascriptInterface
    public void openSetup() {
        activity.onConnectionSetupFromBridge();
    }
}
