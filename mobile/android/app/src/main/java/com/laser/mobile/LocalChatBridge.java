package com.laser.mobile;

import android.webkit.JavascriptInterface;
import android.webkit.WebView;

import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * 本机聊天页和 Java 之间的桥（M4 · 2026-11-28）。
 *
 * 页面不再自己维护一个扁平数组：所有会话、消息树、分支选择都走
 * LocalChatStore（SQLite）；流式增量由 LocalApi 的后台线程推回来。
 *
 * 2026-12-02：从“一个全局 stream”改成“每个会话一个 stream”。
 * 不同会话可以并行生成；同一会话仍然串行（和桌面端一致）。
 * 网页只接一个事件：
 *   window.LaserChatEvent(JSON.stringify({type, conversationId, messageId, delta, ...}))
 */
final class LocalChatBridge {

    private final MainActivity activity;
    private final WebView web;
    private final LocalChatStore store;

    private final Object lock = new Object();
    /** conversationId -> 这一轮的状态；不同会话互不影响。 */
    private final Map<String, StreamState> streams = new HashMap<>();
    private final java.util.Set<String> starting = new java.util.HashSet<>();
    private final java.util.Set<String> stoppedStarting = new java.util.HashSet<>();

    /** 一次流式生成的私有状态；不能再用一组全局字段。 */
    private static final class StreamState {
        final String convId;
        final String msgId;
        final StringBuilder answer = new StringBuilder();
        final StringBuilder thinking = new StringBuilder();
        final StringBuilder pendingReason = new StringBuilder();
        final StringBuilder pendingAnswer = new StringBuilder();
        LocalApi.StreamHandle handle;
        long thinkingStart;
        long thinkingMs;
        long lastPersist;
        long lastEmit;

        StreamState(String convId, String msgId) {
            this.convId = convId;
            this.msgId = msgId;
        }
    }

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

    @JavascriptInterface
    public String savePrompt(String prompt, boolean sync) {
        String err = LocalApi.savePrompt(activity, prompt, sync, true);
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

    @JavascriptInterface
    public void deleteConversation(String id) {
        store.deleteConversation(id);
    }

    // ── 发送 / 重新生成 / 编辑重发 / 撤回 / 切版本 ────────────

    @JavascriptInterface
    public String send(String convId, String parentId, String text) {
        String body = text == null ? "" : text.trim();
        if (body.isEmpty()) return err("内容不能为空");
        synchronized (lock) {
            if (!claimStartingLocked(convId)) {
                return err("这段对话还在生成，先等它结束或点停止。");
            }
        }
        try {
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
        } finally {
            releaseStarting(convId);
        }
    }

    @JavascriptInterface
    public String regenerate(String convId, String assistantId) {
        LocalChatStore.Message old = store.message(convId, assistantId);
        if (old == null || !"assistant".equals(old.role)) return err("找不到这条回答");
        synchronized (lock) {
            if (!claimStartingLocked(convId)) {
                return err("这段对话还在生成，先等它结束或点停止。");
            }
        }
        try {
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
        } finally {
            releaseStarting(convId);
        }
    }

    @JavascriptInterface
    public String editAndResend(String convId, String userId, String text) {
        String body = text == null ? "" : text.trim();
        if (body.isEmpty()) return err("内容不能为空");
        LocalChatStore.Message old = store.message(convId, userId);
        if (old == null || !"user".equals(old.role)) return err("找不到这条提问");
        synchronized (lock) {
            if (!claimStartingLocked(convId)) {
                return err("这段对话还在生成，先等它结束或点停止。");
            }
        }
        try {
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
        } finally {
            releaseStarting(convId);
        }
    }

    @JavascriptInterface
    public String retract(String convId, String messageId) {
        return store.retract(convId, messageId);
    }

    @JavascriptInterface
    public String selectVersion(String convId, String messageId) {
        return store.selectVersion(convId, messageId);
    }

    /** 兼容旧页面：不传会话 = 停掉全部。 */
    @JavascriptInterface
    public String stop() {
        return stop(null);
    }

    /** 新页面：只停当前会话，别的会话继续跑。 */
    @JavascriptInterface
    public String stopConversation(String convId) {
        return stop(convId);
    }

    private String stop(String convId) {
        List<StreamState> targets = new ArrayList<>();
        synchronized (lock) {
            if (convId == null || convId.isEmpty()) {
                targets.addAll(streams.values());
                streams.clear();
                stoppedStarting.addAll(starting);
                starting.clear();
            } else {
                StreamState st = streams.remove(convId);
                if (st != null) targets.add(st);
                if (starting.remove(convId)) stoppedStarting.add(convId);
            }
        }
        for (StreamState st : targets) {
            if (st.handle != null) {
                try { st.handle.cancel(); } catch (Exception ignored) { }
            }
            flushPendingLocked(st);
            finishThinkingLocked(st, System.currentTimeMillis());
            store.updateMessage(st.msgId, st.answer.toString(), st.thinking.toString(),
                    "stopped", "");
            JSONObject o = event("stopped", st.convId, st.msgId);
            try {
                o.put("content", st.answer.toString());
                o.put("thinking", st.thinking.toString());
                if (st.thinkingMs > 0) o.put("thinkingMs", st.thinkingMs);
            } catch (Exception ignored) { }
            post(o);
        }
        return "{\"ok\":true}";
    }

    /** Activity/WebView 销毁时调用：取消所有网络、把未完成消息落成 stopped。 */
    void shutdown() {
        List<StreamState> targets = new ArrayList<>();
        synchronized (lock) {
            targets.addAll(streams.values());
            streams.clear();
        }
        for (StreamState st : targets) {
            if (st.handle != null) {
                try { st.handle.cancel(); } catch (Exception ignored) { }
            }
            flushPendingLocked(st);
            finishThinkingLocked(st, System.currentTimeMillis());
            store.updateMessage(st.msgId, st.answer.toString(), st.thinking.toString(),
                    "stopped", "");
        }
    }

    @JavascriptInterface
    public String streamState(String convId) {
        try {
            JSONObject o = new JSONObject();
            synchronized (lock) {
                StreamState st = streams.get(convId);
                o.put("streaming", st != null);
                o.put("messageId", st != null ? st.msgId : "");
            }
            return o.toString();
        } catch (Exception e) {
            return "{\"streaming\":false,\"messageId\":\"\"}";
        }
    }

    /** 切换回正在生成的会话时，用它补齐切走期间没画到 DOM 的增量。 */
    @JavascriptInterface
    public String messageSnapshot(String convId, String messageId) {
        try {
            JSONObject o = new JSONObject();
            synchronized (lock) {
                StreamState st = streams.get(convId);
                boolean hit = st != null && messageId != null
                        && messageId.equals(st.msgId);
                o.put("streaming", hit);
                o.put("content", hit ? st.answer.toString() : "");
                o.put("thinking", hit ? st.thinking.toString() : "");
                o.put("thinkingMs", hit ? st.thinkingMs : 0);
            }
            return o.toString();
        } catch (Exception e) {
            return "{}";
        }
    }

    // ── 流式任务 ──────────────────────────────────────────────

    private boolean busyLocked(String convId) {
        return convId != null
                && (streams.containsKey(convId) || starting.contains(convId));
    }

    /** 占住会话，避免“检查 busy → 写消息 → startStream”之间被第二个请求插队。 */
    private boolean claimStartingLocked(String convId) {
        if (busyLocked(convId)) return false;
        starting.add(convId);
        return true;
    }

    private void releaseStarting(String convId) {
        synchronized (lock) {
            starting.remove(convId);
            // 启动前异常时也要清掉“停止”标记，否则这段对话以后一发就停。
            stoppedStarting.remove(convId);
        }
    }

    private void startStream(String convId, String assistantId, String contextJson) {
        final StreamState st = new StreamState(convId, assistantId);
        synchronized (lock) {
            if (stoppedStarting.remove(convId)) {
                // 用户在“检查 busy → 写消息 → 启动流”之间点了停止：
                // 消息已经落库，这里补一个 stopped，不要再发请求。
                store.updateMessage(assistantId, "", "", "stopped", "");
                post(event("stopped", convId, assistantId));
                return;
            }
            streams.put(convId, st);
        }
        LocalApi.StreamHandle h;
        try {
            h = LocalApi.streamChat(activity, contextJson,
                new LocalApi.StreamListener() {
                    @Override
                    public void onStart() {
                        synchronized (lock) {
                            if (streams.get(convId) != st) return;
                            post(event("start", convId, assistantId));
                        }
                    }

                    @Override
                    public void onDelta(boolean reasoning, String text) {
                        if (text == null || text.isEmpty()) return;
                        synchronized (lock) {
                            if (streams.get(convId) != st) return;
                            if (reasoning) st.thinking.append(text);
                            else st.answer.append(text);
                            long now = System.currentTimeMillis();
                            if (reasoning) {
                                if (st.thinkingStart == 0L) st.thinkingStart = now;
                            } else {
                                finishThinkingLocked(st, now);
                            }
                            if (now - st.lastPersist > 750) {
                                st.lastPersist = now;
                                store.updateMessage(assistantId, st.answer.toString(),
                                        st.thinking.toString(), "streaming", "");
                            }
                            if (reasoning) st.pendingReason.append(text);
                            else st.pendingAnswer.append(text);
                            if (now - st.lastEmit >= 80) {
                                st.lastEmit = now;
                                flushPendingLocked(st);
                            }
                        }
                    }

                    @Override
                    public void onDone(String usageJson) {
                        synchronized (lock) {
                            if (streams.get(convId) != st) return;
                            flushPendingLocked(st);
                            String answer = st.answer.toString();
                            String thinking = st.thinking.toString();
                            boolean empty = answer.trim().isEmpty() && thinking.trim().isEmpty();
                            finishThinkingLocked(st, System.currentTimeMillis());
                            store.updateMessage(assistantId, answer, thinking,
                                    empty ? "error" : "done",
                                    empty ? "接口没有返回内容。" : "");
                            streams.remove(convId);
                            JSONObject o = event(empty ? "error" : "done", convId, assistantId);
                            try {
                                if (empty) o.put("error", "接口没有返回内容。");
                                o.put("content", answer);
                                o.put("thinking", thinking);
                                if (st.thinkingMs > 0) o.put("thinkingMs", st.thinkingMs);
                                if (usageJson != null && !usageJson.isEmpty()) {
                                    o.put("usage", new JSONObject(usageJson));
                                }
                            } catch (Exception ignored) { }
                            post(o);
                        }
                    }

                    @Override
                    public void onError(String message) {
                        synchronized (lock) {
                            if (streams.get(convId) != st) return;
                            flushPendingLocked(st);
                            String msg = message == null || message.isEmpty() ? "请求失败。" : message;
                            finishThinkingLocked(st, System.currentTimeMillis());
                            store.updateMessage(assistantId, st.answer.toString(),
                                    st.thinking.toString(), "error", msg);
                            streams.remove(convId);
                            JSONObject o = event("error", convId, assistantId);
                            try {
                                o.put("error", msg);
                                o.put("content", st.answer.toString());
                                o.put("thinking", st.thinking.toString());
                                if (st.thinkingMs > 0) o.put("thinkingMs", st.thinkingMs);
                            } catch (Exception ignored) { }
                            post(o);
                        }
                    }
                });
            synchronized (lock) {
                if (streams.get(convId) == st) st.handle = h;
                else if (h != null) {
                    // 这一轮在拿到 handle 之前就被停止/替换了：别把网络请求漏在后台。
                    try { h.cancel(); } catch (Exception ignored) { }
                }
            }
        } catch (Exception e) {
            synchronized (lock) {
                if (streams.get(convId) == st) streams.remove(convId);
            }
            store.updateMessage(assistantId, "", "", "error", "启动失败：" + e.getMessage());
            JSONObject o = event("error", convId, assistantId);
            try { o.put("error", "启动失败：" + e.getMessage()); } catch (Exception ignored) { }
            post(o);
        }
    }

    private void flushPendingLocked(StreamState st) {
        if (st.pendingReason.length() > 0) {
            JSONObject o = event("reasoning", st.convId, st.msgId);
            try {
                o.put("delta", st.pendingReason.toString());
            } catch (Exception ignored) { }
            post(o);
            st.pendingReason.setLength(0);
        }
        if (st.pendingAnswer.length() > 0) {
            JSONObject o = event("answer", st.convId, st.msgId);
            try {
                o.put("delta", st.pendingAnswer.toString());
                if (st.thinkingMs > 0) o.put("thinkingMs", st.thinkingMs);
            } catch (Exception ignored) { }
            post(o);
            st.pendingAnswer.setLength(0);
        }
    }

    private void finishThinkingLocked(StreamState st, long now) {
        if (st.thinkingStart <= 0L || st.thinkingMs > 0L) return;
        st.thinkingMs = Math.max(1L, now - st.thinkingStart);
        store.updateThinkingMs(st.msgId, st.thinkingMs);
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
