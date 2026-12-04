package com.laser.mobile;

import android.content.ContentValues;
import android.content.Context;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.database.sqlite.SQLiteOpenHelper;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;

/**
 * 本机对话的 SQLite 数据层（M4 · 2026-11-28）。
 *
 * 消息不是一条条直线，而是一棵树：
 *   messages.parent_id          这条消息挂在哪条消息下面
 *   messages.selected_child_id  当前路径选中的下一条
 *   conversations.root_message_id 当前路径的根
 *
 * 可见路径 = 从 root 开始，沿 selected_child_id 一直走。重新生成 / 编辑重发都
 * 只是新建兄弟节点并切换 selected_child_id，旧分支永远留在表里 —— 撤回也
 * 只把选择退回父节点，不删数据。
 *
 * 旧版本把最多 80 条消息塞在 SharedPreferences 的 history 里；第一次打开这个
 * 数据层时自动迁成一条会话，旧 key 保留，迁移失败也不会丢。
 */
final class LocalChatStore extends SQLiteOpenHelper {

    private static final String DB_NAME = "laser_chat.db";
    private static final int DB_VERSION = 2;

    private static final String T_CONV = "conversations";
    private static final String T_MSG = "messages";
    private static final String T_META = "meta";

    private static volatile LocalChatStore INSTANCE;
    private static volatile boolean STALE_MARKED;
    private final Context app;
    private final Object lock = new Object();

    static LocalChatStore get(Context c) {
        if (INSTANCE == null) {
            synchronized (LocalChatStore.class) {
                if (INSTANCE == null) {
                    INSTANCE = new LocalChatStore(c.getApplicationContext());
                }
            }
        }
        return INSTANCE;
    }

    private LocalChatStore(Context c) {
        super(c, DB_NAME, null, DB_VERSION);
        app = c;
    }

    @Override
    public void onCreate(SQLiteDatabase db) {
        db.execSQL("CREATE TABLE " + T_CONV + " ("
                + "id TEXT PRIMARY KEY,"
                + "title TEXT NOT NULL DEFAULT '',"
                + "created_at INTEGER NOT NULL,"
                + "updated_at INTEGER NOT NULL,"
                + "pinned INTEGER NOT NULL DEFAULT 0,"
                + "root_message_id TEXT,"
                + "deleted_at INTEGER"
                + ")");
        db.execSQL("CREATE TABLE " + T_MSG + " ("
                + "id TEXT PRIMARY KEY,"
                + "conversation_id TEXT NOT NULL,"
                + "parent_id TEXT,"
                + "selected_child_id TEXT,"
                + "role TEXT NOT NULL,"
                + "content TEXT NOT NULL DEFAULT '',"
                + "thinking TEXT NOT NULL DEFAULT '',"
                + "thinking_ms INTEGER NOT NULL DEFAULT 0,"
                + "status TEXT NOT NULL DEFAULT 'done',"
                + "error TEXT,"
                + "model TEXT,"
                + "created_at INTEGER NOT NULL,"
                + "updated_at INTEGER NOT NULL"
                + ")");
        db.execSQL("CREATE INDEX idx_msg_conv ON " + T_MSG + "(conversation_id, created_at)");
        db.execSQL("CREATE INDEX idx_msg_parent ON " + T_MSG + "(conversation_id, parent_id)");
        db.execSQL("CREATE TABLE " + T_META + "(k TEXT PRIMARY KEY, v TEXT)");
    }

    @Override
    public void onOpen(SQLiteDatabase db) {
        super.onOpen(db);
        // 旧版本异常升级可能留下 version=2 但缺 thinking_ms 的库；
        // 在打开时补列，避免只有 openJson 能读、发送/分支查询却崩。
        try {
            if (!hasColumn(db, T_MSG, "thinking_ms")) {
                db.execSQL("ALTER TABLE " + T_MSG
                        + " ADD COLUMN thinking_ms INTEGER NOT NULL DEFAULT 0");
            }
            THINKING_COL = 1;
        } catch (Exception e) {
            Log.e("LAserChat", "onOpen 补 thinking_ms 失败", e);
        }
    }

    @Override
    public void onUpgrade(SQLiteDatabase db, int oldVersion, int newVersion) {
        // v1 是初始版本；以后只在这里加迁移，不要重建表（会丢历史）。
        // v2：记录思考用时，供手机端标题显示「已思考（用时 N 秒）」。
        if (oldVersion < 2) {
            try {
                db.execSQL("ALTER TABLE " + T_MSG
                        + " ADD COLUMN thinking_ms INTEGER NOT NULL DEFAULT 0");
            } catch (Exception e) {
                // 列已存在可以继续；如果列真的没加上，绝不能把版本号静默写成 2。
                if (!hasColumn(db, T_MSG, "thinking_ms")) {
                    Log.e("LAserChat", "upgrade: thinking_ms 添加失败", e);
                    throw new IllegalStateException("数据库升级失败：thinking_ms 未创建", e);
                }
            }
            THINKING_COL = 1;
        }
    }

    /** 0=未检测，1=有，2=没有；避免每次 openJson 都跑 PRAGMA table_info。 */
    private static volatile int THINKING_COL = 0;

    private static boolean thinkingColumn(SQLiteDatabase db) {
        int known = THINKING_COL;
        if (known == 1) return true;
        if (known == 2) return false;
        boolean has = hasColumn(db, T_MSG, "thinking_ms");
        THINKING_COL = has ? 1 : 2;
        return has;
    }

    private static boolean hasColumn(SQLiteDatabase db, String table, String column) {
        try (Cursor c = db.rawQuery("PRAGMA table_info(" + table + ")", null)) {
            int idx = c.getColumnIndex("name");
            if (idx < 0) return false;
            while (c.moveToNext()) {
                if (column.equalsIgnoreCase(c.getString(idx))) return true;
            }
        } catch (Exception e) {
            Log.e("LAserChat", "PRAGMA table_info 失败", e);
        }
        return false;
    }

    // ── 会话 ──────────────────────────────────────────────────

    /** App 进程刚起来时把上次没结束的流标成 stopped，避免永久转圈。 */
    void markStaleStreaming() {
        if (STALE_MARKED) return;
        synchronized (lock) {
            if (STALE_MARKED) return;
            try {
                ContentValues v = new ContentValues();
                v.put("status", "stopped");
                v.put("updated_at", System.currentTimeMillis());
                getWritableDatabase().update(T_MSG, v,
                        "status IN ('pending','streaming')", null);
                // 只有更新成功才记“已处理”；DB locked/磁盘错误时下次启动还能再试。
                STALE_MARKED = true;
            } catch (Exception e) {
                Log.e("LAserChat", "清理残留 streaming 失败，启动时重试", e);
            }
        }
    }

    /** 会话列表：置顶在前，其余按更新时间倒序。 */
    String listJson() {
        synchronized (lock) {
            migrateLegacyLocked();
            SQLiteDatabase db = getWritableDatabase();
            JSONArray out = new JSONArray();
            try (Cursor c = db.rawQuery(
                    "SELECT c.id, c.title, c.created_at, c.updated_at, c.pinned"
                            + " FROM " + T_CONV + " c WHERE c.deleted_at IS NULL"
                            + " ORDER BY c.pinned DESC, c.updated_at DESC", null)) {
                while (c.moveToNext()) {
                    JSONObject o = new JSONObject();
                    try {
                        o.put("id", c.getString(0));
                        o.put("title", c.getString(1));
                        o.put("createdAt", c.getLong(2));
                        o.put("updatedAt", c.getLong(3));
                        o.put("pinned", c.getInt(4) != 0);
                    } catch (Exception ignored) { }
                    out.put(o);
                }
            }
            return out.toString();
        }
    }

    String createConversation(String title) {
        synchronized (lock) {
            SQLiteDatabase db = getWritableDatabase();
            String id = "c-" + UUID.randomUUID();
            long now = System.currentTimeMillis();
            ContentValues v = new ContentValues();
            v.put("id", id);
            v.put("title", safeTitle(title));
            v.put("created_at", now);
            v.put("updated_at", now);
            v.put("pinned", 0);
            db.insertOrThrow(T_CONV, null, v);
            return id;
        }
    }

    /** 没有任何会话时建一条，返回 id；否则返回最近一条。 */
    String ensureConversation() {
        synchronized (lock) {
            migrateLegacyLocked();
            SQLiteDatabase db = getWritableDatabase();
            try (Cursor c = db.rawQuery(
                    "SELECT id FROM " + T_CONV
                            + " WHERE deleted_at IS NULL ORDER BY pinned DESC, updated_at DESC LIMIT 1",
                    null)) {
                if (c.moveToFirst()) return c.getString(0);
            }
            return createConversation("");
        }
    }

    void renameConversation(String id, String title) {
        synchronized (lock) {
            if (id == null || id.isEmpty()) return;
            ContentValues v = new ContentValues();
            v.put("title", safeTitle(title));
            getWritableDatabase().update(T_CONV, v, "id=?", new String[]{id});
        }
    }

    void pinConversation(String id, boolean pinned) {
        synchronized (lock) {
            if (id == null || id.isEmpty()) return;
            ContentValues v = new ContentValues();
            v.put("pinned", pinned ? 1 : 0);
            // 置顶不改 updated_at：会话内容没有变化，列表分组靠 pinned 决定。
            getWritableDatabase().update(T_CONV, v, "id=?", new String[]{id});
        }
    }

    /** 删除会话：软删除，列表/打开都不再返回；消息仍留在库里，避免误删后无法恢复。 */
    void deleteConversation(String id) {
        synchronized (lock) {
            if (id == null || id.isEmpty()) return;
            ContentValues v = new ContentValues();
            v.put("deleted_at", System.currentTimeMillis());
            v.put("pinned", 0);
            getWritableDatabase().update(T_CONV, v, "id=? AND deleted_at IS NULL",
                    new String[]{id});
        }
    }

    /** 打开一条会话：完整消息树 + 当前选中路径。 */
    String openJson(String id) {
        synchronized (lock) {
            SQLiteDatabase db = getWritableDatabase();
            JSONObject out = new JSONObject();
            String rootId = "";
            try (Cursor c = db.rawQuery(
                    "SELECT id, title, created_at, updated_at, pinned, root_message_id"
                            + " FROM " + T_CONV + " WHERE id=? AND deleted_at IS NULL",
                    new String[]{id})) {
                if (!c.moveToFirst()) return "{}";
                out.put("id", c.getString(0));
                out.put("title", c.getString(1));
                out.put("createdAt", c.getLong(2));
                out.put("updatedAt", c.getLong(3));
                out.put("pinned", c.getInt(4) != 0);
                out.put("rootMessageId", c.isNull(5) ? JSONObject.NULL : c.getString(5));
                rootId = c.isNull(5) ? "" : c.getString(5);
            } catch (Exception e) {
                return "{}";
            }
            JSONArray arr = new JSONArray();
            boolean streaming = false;
            String thinkingCol = thinkingColumn(db)
                    ? "thinking_ms" : "0 AS thinking_ms";
            try (Cursor c = db.rawQuery(
                    "SELECT id, parent_id, selected_child_id, role, content, thinking,"
                            + " " + thinkingCol + ", status, error, model, created_at, updated_at"
                            + " FROM " + T_MSG + " WHERE conversation_id=? ORDER BY created_at, id",
                    new String[]{id})) {
                while (c.moveToNext()) {
                    JSONObject m = new JSONObject();
                    m.put("id", c.getString(0));
                    m.put("parentId", c.isNull(1) ? JSONObject.NULL : c.getString(1));
                    m.put("selectedChildId", c.isNull(2) ? JSONObject.NULL : c.getString(2));
                    m.put("role", c.getString(3));
                    m.put("content", c.getString(4));
                    m.put("thinking", c.getString(5));
                    m.put("thinkingMs", c.getLong(6));
                    m.put("status", c.getString(7));
                    m.put("error", c.isNull(8) ? "" : c.getString(8));
                    m.put("model", c.isNull(9) ? "" : c.getString(9));
                    m.put("createdAt", c.getLong(10));
                    m.put("updatedAt", c.getLong(11));
                    arr.put(m);
                }
            } catch (Exception e) {
                Log.e("LAserChat", "openJson 读取消息失败", e);
                try {
                    out.put("loadError", "读取消息失败：" + e.getMessage());
                } catch (Exception ignored) { }
            }
            streaming = pathStreaming(arr, rootId);
            try {
                out.put("messages", arr);
                out.put("streaming", streaming);
            } catch (Exception ignored) { }
            return out.toString();
        }
    }

    /** 只看当前 selected_child_id 路径上的最后状态，别让旧分支的 pending 卡住整个会话。 */
    private static boolean pathStreaming(JSONArray arr, String rootId) {
        if (arr == null || rootId == null || rootId.isEmpty()) return false;
        java.util.Map<String, JSONObject> byId = new java.util.HashMap<>();
        for (int i = 0; i < arr.length(); i++) {
            JSONObject m = arr.optJSONObject(i);
            if (m != null) byId.put(m.optString("id", ""), m);
        }
        java.util.Set<String> seen = new java.util.HashSet<>();
        String cur = rootId;
        while (cur != null && !cur.isEmpty() && seen.add(cur)) {
            JSONObject m = byId.get(cur);
            if (m == null) break;
            String status = m.optString("status", "");
            if ("assistant".equals(m.optString("role", ""))
                    && ("streaming".equals(status) || "pending".equals(status))) {
                return true;
            }
            cur = m.isNull("selectedChildId") ? "" : m.optString("selectedChildId", "");
        }
        return false;
    }

    // ── 消息 / 分支 ───────────────────────────────────────────

    String appendMessage(String convId, String parentId, String role, String content,
                         String status, String model) {
        synchronized (lock) {
            SQLiteDatabase db = getWritableDatabase();
            String id = "m-" + UUID.randomUUID();
            long now = System.currentTimeMillis();
            ContentValues v = new ContentValues();
            v.put("id", id);
            v.put("conversation_id", convId);
            if (parentId == null || parentId.isEmpty()) v.putNull("parent_id");
            else v.put("parent_id", parentId);
            v.put("role", role);
            v.put("content", content == null ? "" : content);
            v.put("thinking", "");
            v.put("status", status == null ? "done" : status);
            v.put("model", model == null ? "" : model);
            v.put("created_at", now);
            v.put("updated_at", now);
            db.beginTransaction();
            try {
                db.insertOrThrow(T_MSG, null, v);
                if (parentId == null || parentId.isEmpty()) {
                    ContentValues cv = new ContentValues();
                    cv.put("root_message_id", id);
                    cv.put("updated_at", now);
                    if ("user".equals(role)) {
                        String title = titleFrom(content);
                        if (!title.isEmpty() && conversationTitle(db, convId).isEmpty()) {
                            cv.put("title", title);
                        }
                    }
                    db.update(T_CONV, cv, "id=?", new String[]{convId});
                } else {
                    ContentValues pv = new ContentValues();
                    pv.put("selected_child_id", id);
                    db.update(T_MSG, pv, "id=? AND conversation_id=?",
                            new String[]{parentId, convId});
                    ContentValues cv = new ContentValues();
                    cv.put("updated_at", now);
                    db.update(T_CONV, cv, "id=?", new String[]{convId});
                }
                db.setTransactionSuccessful();
            } finally {
                db.endTransaction();
            }
            return id;
        }
    }

    void updateMessage(String id, String content, String thinking, String status, String error) {
        synchronized (lock) {
            if (id == null || id.isEmpty()) return;
            ContentValues v = new ContentValues();
            if (content != null) v.put("content", content);
            if (thinking != null) v.put("thinking", thinking);
            if (status != null) v.put("status", status);
            if (error != null) v.put("error", error);
            v.put("updated_at", System.currentTimeMillis());
            getWritableDatabase().update(T_MSG, v, "id=?", new String[]{id});
        }
    }

    /** 思考用时只写一次；不碰 updated_at，避免一条旧回答因为补时长跳到会话列表顶部。 */
    void updateThinkingMs(String id, long ms) {
        synchronized (lock) {
            if (id == null || id.isEmpty() || ms <= 0) return;
            ContentValues v = new ContentValues();
            v.put("thinking_ms", ms);
            getWritableDatabase().update(T_MSG, v, "id=?", new String[]{id});
        }
    }

    Message message(String id) {
        synchronized (lock) {
            try (Cursor c = getWritableDatabase().rawQuery(
                    "SELECT id, conversation_id, parent_id, selected_child_id, role, content,"
                            + " thinking, thinking_ms, status, error, model, created_at"
                            + " FROM " + T_MSG + " WHERE id=?", new String[]{id})) {
                if (c.moveToFirst()) return readMessage(c);
            }
            return null;
        }
    }

    /** 当前可见路径的叶子；空会话返回 null。 */
    String leafId(String convId) {
        synchronized (lock) {
            List<Message> path = pathLocked(convId);
            return path.isEmpty() ? null : path.get(path.size() - 1).id;
        }
    }

    /** 当前可见路径（只含 content，不含 thinking；思考不回传模型）。 */
    List<Message> path(String convId) {
        synchronized (lock) {
            return pathLocked(convId);
        }
    }

    private List<Message> pathLocked(String convId) {
        SQLiteDatabase db = getWritableDatabase();
        List<Message> all = messagesLocked(db, convId);
        String root = rootId(db, convId);
        List<Message> out = new ArrayList<>();
        if (root == null) return out;
        java.util.Map<String, Message> byId = new java.util.HashMap<>();
        for (Message m : all) byId.put(m.id, m);
        Set<String> seen = new HashSet<>();
        String cur = root;
        while (cur != null && !seen.contains(cur)) {
            seen.add(cur);
            Message m = byId.get(cur);
            if (m == null) break;
            out.add(m);
            cur = m.selectedChildId;
        }
        return out;
    }

    /** 给模型用的上下文：当前路径，最多最后 24 条，去掉 thinking。 */
    String contextJson(String convId, String uptoMessageId) {
        List<Message> path = path(convId);
        int end = path.size();
        if (uptoMessageId != null && !uptoMessageId.isEmpty()) {
            for (int i = 0; i < path.size(); i++) {
                if (path.get(i).id.equals(uptoMessageId)) {
                    end = i + 1;
                    break;
                }
            }
        }
        int start = Math.max(0, end - 24);
        JSONArray arr = new JSONArray();
        for (int i = start; i < end; i++) {
            Message m = path.get(i);
            if (!"user".equals(m.role) && !"assistant".equals(m.role)) continue;
            if (m.content == null || m.content.trim().isEmpty()) continue;
            try {
                JSONObject o = new JSONObject();
                o.put("role", m.role);
                o.put("content", m.content);
                arr.put(o);
            } catch (Exception ignored) { }
        }
        return arr.toString();
    }

    /** 切换当前版本：只改父节点的 selected_child_id。 */
    String selectVersion(String convId, String messageId) {
        synchronized (lock) {
            SQLiteDatabase db = getWritableDatabase();
            Message m = message(convId, messageId);
            if (m == null) return openJson(convId);
            if (m.parentId == null || m.parentId.isEmpty()) {
                ContentValues cv = new ContentValues();
                cv.put("root_message_id", m.id);
                db.update(T_CONV, cv, "id=?", new String[]{convId});
            } else {
                ContentValues pv = new ContentValues();
                pv.put("selected_child_id", m.id);
                db.update(T_MSG, pv, "id=? AND conversation_id=?",
                        new String[]{m.parentId, convId});
            }
            return openJson(convId);
        }
    }

    /** 非破坏性撤回：把选择退回这条消息的父节点，消息和分支都留在表里。 */
    String retract(String convId, String messageId) {
        synchronized (lock) {
            SQLiteDatabase db = getWritableDatabase();
            Message m = message(convId, messageId);
            if (m == null) return openJson(convId);
            long now = System.currentTimeMillis();
            if (m.parentId == null || m.parentId.isEmpty()) {
                ContentValues cv = new ContentValues();
                cv.putNull("root_message_id");
                cv.put("updated_at", now);
                db.update(T_CONV, cv, "id=?", new String[]{convId});
            } else {
                ContentValues pv = new ContentValues();
                pv.putNull("selected_child_id");
                db.update(T_MSG, pv, "id=? AND conversation_id=?",
                        new String[]{m.parentId, convId});
                ContentValues cv = new ContentValues();
                cv.put("updated_at", now);
                db.update(T_CONV, cv, "id=?", new String[]{convId});
            }
            return openJson(convId);
        }
    }

    Message message(String convId, String id) {
        synchronized (lock) {
            try (Cursor c = getWritableDatabase().rawQuery(
                    "SELECT id, conversation_id, parent_id, selected_child_id, role, content,"
                            + " thinking, thinking_ms, status, error, model, created_at"
                            + " FROM " + T_MSG + " WHERE id=? AND conversation_id=?",
                    new String[]{id, convId})) {
                if (c.moveToFirst()) return readMessage(c);
            }
            return null;
        }
    }

    private List<Message> messagesLocked(SQLiteDatabase db, String convId) {
        List<Message> out = new ArrayList<>();
        try (Cursor c = db.rawQuery(
                "SELECT id, conversation_id, parent_id, selected_child_id, role, content,"
                        + " thinking, thinking_ms, status, error, model, created_at"
                        + " FROM " + T_MSG + " WHERE conversation_id=? ORDER BY created_at, id",
                new String[]{convId})) {
            while (c.moveToNext()) out.add(readMessage(c));
        }
        return out;
    }

    private String rootId(SQLiteDatabase db, String convId) {
        try (Cursor c = db.rawQuery(
                "SELECT root_message_id FROM " + T_CONV + " WHERE id=?", new String[]{convId})) {
            if (c.moveToFirst() && !c.isNull(0)) return c.getString(0);
        }
        return null;
    }

    private String conversationTitle(SQLiteDatabase db, String convId) {
        try (Cursor c = db.rawQuery(
                "SELECT title FROM " + T_CONV + " WHERE id=?", new String[]{convId})) {
            if (c.moveToFirst()) return c.getString(0) == null ? "" : c.getString(0);
        }
        return "";
    }

    private Message readMessage(Cursor c) {
        Message m = new Message();
        m.id = c.getString(0);
        m.conversationId = c.getString(1);
        m.parentId = c.isNull(2) ? null : c.getString(2);
        m.selectedChildId = c.isNull(3) ? null : c.getString(3);
        m.role = c.getString(4);
        m.content = c.getString(5);
        m.thinking = c.getString(6);
        m.thinkingMs = c.getLong(7);
        m.status = c.getString(8);
        m.error = c.isNull(9) ? "" : c.getString(9);
        m.model = c.isNull(10) ? "" : c.getString(10);
        m.createdAt = c.getLong(11);
        return m;
    }

    // ── 旧数据迁移 ────────────────────────────────────────────

    private void migrateLegacyLocked() {
        try {
            SharedPreferences sp = app.getSharedPreferences("laser_local", Context.MODE_PRIVATE);
            if (sp.getBoolean("legacy_migrated", false)) return;
            int count = 0;
            try (Cursor c = getWritableDatabase().rawQuery(
                    "SELECT COUNT(*) FROM " + T_CONV + " WHERE deleted_at IS NULL", null)) {
                if (c.moveToFirst()) count = c.getInt(0);
            }
            if (count > 0) {
                sp.edit().putBoolean("legacy_migrated", true).apply();
                return;
            }
            String raw = sp.getString("history", "[]");
            JSONArray old = new JSONArray(raw == null ? "[]" : raw);
            if (old.length() == 0) {
                sp.edit().putBoolean("legacy_migrated", true).apply();
                return;
            }
            String conv = null;
            String parent = null;
            boolean committed = false;
            SQLiteDatabase db = getWritableDatabase();
            db.beginTransaction();
            try {
                // 会话创建也放进事务：迁移中途失败时回滚，不会留下一个空会话
                // 让下次启动误判“已有数据，已经迁移过”。
                conv = createConversation("");
                for (int i = 0; i < old.length(); i++) {
                    JSONObject o = old.optJSONObject(i);
                    if (o == null) continue;
                    String role = o.optString("role", "");
                    String content = o.optString("content", "");
                    if (!"user".equals(role) && !"assistant".equals(role)) continue;
                    if (content.trim().isEmpty()) continue;
                    String id = appendMessageLocked(db, conv, parent, role, content, "done", "");
                    parent = id;
                }
                db.setTransactionSuccessful();
                committed = true;
            } catch (Exception e) {
                Log.e("LAserChat", "旧 history 迁移失败，下次启动重试", e);
            } finally {
                db.endTransaction();
                // 事务真正提交后再记“已迁移”，否则磁盘错误会把历史永久跳过。
                if (committed) {
                    // 迁移成功后再删明文旧历史，避免数据库里明明已有一份还长期留明文。
                    sp.edit().putBoolean("legacy_migrated", true)
                            .remove("history").apply();
                }
            }
        } catch (Exception e) {
            Log.e("LAserChat", "旧 history 迁移入口失败", e);
        }
    }

    /** 迁移时不能递归进 synchronized 的 appendMessage，单独给一个事务内的版本。 */
    private String appendMessageLocked(SQLiteDatabase db, String convId, String parentId,
                                       String role, String content, String status, String model) {
        String id = "m-" + UUID.randomUUID();
        long now = System.currentTimeMillis();
        ContentValues v = new ContentValues();
        v.put("id", id);
        v.put("conversation_id", convId);
        if (parentId == null) v.putNull("parent_id"); else v.put("parent_id", parentId);
        v.put("role", role);
        v.put("content", content);
        v.put("thinking", "");
        v.put("status", status);
        v.put("model", model);
        v.put("created_at", now);
        v.put("updated_at", now);
        db.insertOrThrow(T_MSG, null, v);
        if (parentId == null) {
            ContentValues cv = new ContentValues();
            cv.put("root_message_id", id);
            cv.put("updated_at", now);
            if ("user".equals(role)) cv.put("title", titleFrom(content));
            db.update(T_CONV, cv, "id=?", new String[]{convId});
        } else {
            ContentValues pv = new ContentValues();
            pv.put("selected_child_id", id);
            db.update(T_MSG, pv, "id=? AND conversation_id=?", new String[]{parentId, convId});
            ContentValues cv = new ContentValues();
            cv.put("updated_at", now);
            db.update(T_CONV, cv, "id=?", new String[]{convId});
        }
        return id;
    }

    private String safeTitle(String raw) {
        String t = raw == null ? "" : raw.replace('\n', ' ').replace('\r', ' ').trim();
        if (t.length() > 40) t = t.substring(0, 40);
        return t;
    }

    private String titleFrom(String content) {
        if (content == null) return "";
        return safeTitle(content);
    }

    static final class Message {
        String id, conversationId, parentId, selectedChildId, role, content, thinking,
                status, error, model;
        long createdAt;
        long thinkingMs;
    }
}
