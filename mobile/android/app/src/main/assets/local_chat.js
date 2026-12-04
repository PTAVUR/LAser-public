(function () {
  "use strict";

  var bridge = window.LaserLocal;
  var $ = function (id) { return document.getElementById(id); };
  var threadEl = $("thread");
  var streamEl = $("stream");
  var emptyEl = $("empty");
  var emptyHint = $("emptyHint");
  var inputEl = $("input");
  var sendBtn = $("sendBtn");
  var stopBtn = $("stopBtn");
  var modelChip = $("modelChip");
  var modelName = $("modelName");
  var chatTitle = $("chatTitle");
  var chatMeta = $("chatMeta");
  var pinBtn = $("pinBtn");
  var drawer = $("drawer");
  var drawerMask = $("drawerMask");
  var drawerList = $("drawerList");

  var state = {
    conv: null,
    convId: "",
    drafts: {},
    visible: [],
    versions: new Map(),
    cfg: { base_url: "", model: "", has_key: false, prompt: "", prompt_sync: true },
    streaming: false,
    thinkOpenIds: {},
    sticky: true,
    lastTop: 0,
    lastEventAt: 0,
    pollTimer: null,
    pollDelay: 700,
    promptDirty: false,
    renderTimers: new Map(),
    actionMsgId: "",
    branchMsgId: "",
    editingMsgId: "",
    renameConvId: "",
    deleteConvId: ""
  };

  function parse(s, fallback) {
    try {
      var v = JSON.parse(s);
      return v == null ? fallback : v;
    } catch (e) { return fallback; }
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function toast(text) {
    var el = $("toast");
    if (!el) return;
    el.textContent = text || "";
    el.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { el.classList.remove("show"); }, 1900);
  }

  function md(text) {
    var t = String(text == null ? "" : text);
    if (!t) return "";
    try {
      if (window.marked && window.DOMPurify) {
        var html = window.marked.parse(t, { gfm: true, breaks: true });
        return window.DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
      }
    } catch (e) {}
    return esc(t).replace(/\n/g, "<br>");
  }

  function timeText(ms) {
    var d = new Date(ms || Date.now());
    var now = new Date();
    var hm = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    if (d.toDateString() === now.toDateString()) return hm;
    return (d.getMonth() + 1) + "月" + d.getDate() + "日 " + hm;
  }

  function msgById(id) {
    if (!state.conv || !state.conv.messages) return null;
    for (var i = 0; i < state.conv.messages.length; i++) {
      if (state.conv.messages[i].id === id) return state.conv.messages[i];
    }
    return null;
  }

  // ── 配置 ──────────────────────────────────────────────────

  function refreshConfig() {
    if (!bridge) return;
    try {
      state.cfg = parse(bridge.config() || "{}", { base_url: "", model: "", has_key: false, prompt: "", prompt_sync: true });
    } catch (e) {
      state.cfg = { base_url: "", model: "", has_key: false, prompt: "", prompt_sync: true };
    }
    var cfg = state.cfg || {};
    var configured = !!(cfg.base_url && cfg.model);
    modelName.textContent = cfg.model || "未配置";
    modelChip.className = "model-chip" + (configured ? "" : " off");
    if (emptyHint) {
      emptyHint.innerHTML = configured
        ? "电脑 APP 关闭时，手机直接连网关问答。<br>读取电脑文件或执行任务需连接电脑。"
        : "先点「设置」填接口地址和模型，<br>电脑关掉后也能直接问答。";
    }
    // 电脑端同步下来时，如果设置弹层正开着，把提示词字段也刷新；
    // 但用户正在编辑时不能覆盖输入（否则他打了一半的字会被同步值顶掉）。
    var mask = $("settingsMask");
    if (mask && !mask.classList.contains("hidden") && !state.promptDirty) {
      if ($("customPrompt")) $("customPrompt").value = cfg.prompt || "";
      if ($("promptSync")) $("promptSync").checked = cfg.prompt_sync !== false;
    }
    if (state.conv) updateHeader();
  }

  function updateHeader() {
    if (!state.conv) return;
    chatTitle.textContent = state.conv.title || "新对话";
    var meta = state.visible.length + " 条消息";
    if (state.conv.pinned) meta += " · 已置顶";
    chatMeta.textContent = meta;
    pinBtn.classList.toggle("on", !!state.conv.pinned);
    pinBtn.setAttribute("aria-label", state.conv.pinned ? "取消置顶" : "置顶对话");
  }

  // ── 会话列表 / 抽屉 ────────────────────────────────────────

  function loadConversations() {
    if (!bridge) return [];
    var rows = parse(bridge.listConversations() || "[]", []);
    renderDrawer(rows);
    return rows;
  }

  function renderDrawer(rows) {
    drawerList.innerHTML = "";
    if (!rows || !rows.length) {
      var empty = document.createElement("div");
      empty.className = "drawer-sec";
      empty.textContent = "还没有对话";
      drawerList.appendChild(empty);
      return;
    }
    var pinned = rows.filter(function (r) { return r.pinned; });
    var others = rows.filter(function (r) { return !r.pinned; });
    if (pinned.length) addConvSection("置顶", pinned);
    var buckets = { "今天": [], "昨天": [], "更早": [] };
    others.forEach(function (r) {
      var d = new Date(Number(r.updatedAt) || 0);
      var now = new Date();
      var start = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
      var yesterday = start - 86400000;
      var key = "更早";
      if (d.getTime() >= start) key = "今天";
      else if (d.getTime() >= yesterday) key = "昨天";
      buckets[key].push(r);
    });
    ["今天", "昨天", "更早"].forEach(function (k) {
      addConvSection(k, buckets[k]);
    });
  }

  function pinIcon() {
    return '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" '
      + 'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" '
      + 'stroke-linejoin="round"><path d="M6.2 2.2h3.6l-.6 4.1 2.1 2.1H4.7l2.1-2.1z"/>'
      + '<path d="M8 8.4v5.4"/></svg>';
  }

  function moreIcon() {
    return '<svg viewBox="0 0 24 24" width="17" height="17" fill="currentColor">'
      + '<circle cx="5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/>'
      + '<circle cx="19" cy="12" r="1.6"/></svg>';
  }

  function addConvSection(title, rows) {
    if (!rows.length) return;
    var h = document.createElement("div");
    h.className = "drawer-sec";
    h.textContent = title;
    drawerList.appendChild(h);
    rows.forEach(function (r) {
      var row = document.createElement("div");
      row.className = "conv-row" + (r.id === state.convId ? " on" : "");
      var pin = document.createElement("span");
      pin.className = "pinmark";
      if (r.pinned) pin.innerHTML = pinIcon();
      var ct = document.createElement("span");
      ct.className = "ct";
      ct.textContent = r.title || "新对话";
      var more = document.createElement("button");
      more.className = "more";
      more.type = "button";
      more.innerHTML = moreIcon();
      more.setAttribute("aria-label", "对话操作");
      more.onclick = function (e) {
        e.stopPropagation();
        openConvActions(r, more);
      };
      row.appendChild(pin);
      row.appendChild(ct);
      row.appendChild(more);
      row.onclick = function () { closeDrawer(); openConversation(r.id, true); };
      drawerList.appendChild(row);
    });
  }

  function closeDrawer() {
    hideConvMenu();
    drawer.classList.remove("open");
    drawerMask.classList.remove("on");
  }

  function openDrawer() {
    hideConvMenu();
    loadConversations();
    drawer.classList.add("open");
    drawerMask.classList.add("on");
  }

  // ── 打开会话 / 路径 / 版本 ────────────────────────────────

  function computePath(conv) {
    var out = [];
    if (!conv || !conv.messages || !conv.rootMessageId) return out;
    var byId = new Map();
    conv.messages.forEach(function (m) { byId.set(m.id, m); });
    var cur = conv.rootMessageId;
    var seen = new Set();
    while (cur && !seen.has(cur)) {
      seen.add(cur);
      var m = byId.get(cur);
      if (!m) break;
      out.push(m);
      cur = m.selectedChildId;
    }
    return out;
  }

  function computeVersions(conv) {
    var groups = new Map();
    (conv.messages || []).forEach(function (m) {
      var key = m.parentId == null ? "__root__" : m.parentId;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(m.id);
    });
    var versions = new Map();
    groups.forEach(function (ids) {
      ids.forEach(function (id, i) {
        versions.set(id, { ids: ids, index: i });
      });
    });
    return versions;
  }

  function openConversation(id, forceBottom, internal) {
    if (!bridge || !id) return;
    // 不同会话可以并行：切走不打断当前那条，回来时由 openJson 的
    // streaming 状态重新接上。同一会话的发送仍由 Java 侧串行保护。
    var data = parse(bridge.openConversation(id) || "{}", {});
    if (!data || !data.id) {
      toast("会话读不出来");
      return;
    }
    if (data.loadError) {
      toast("会话读取失败：" + data.loadError);
    }
    state.conv = data;
    var switchingConv = state.convId !== data.id;
    if (switchingConv && state.convId) {
      // 每个会话各自保留草稿；切走时不清空，回来原样恢复。
      state.drafts[state.convId] = inputEl.value;
    }
    state.convId = data.id;
    inputEl.value = state.drafts[data.id] || "";
    inputEl.style.height = "auto";
    state.visible = computePath(data);
    state.versions = computeVersions(data);
    state.streaming = !!data.streaming;
    state.lastEventAt = 0;
    state.pollDelay = 700;
    if (forceBottom) state.sticky = true;
    if (switchingConv) state.thinkOpenIds = {};
    try { localStorage.setItem("laser_last_conv", data.id); } catch (e) {}
    var lastAssistant = null;
    for (var i = state.visible.length - 1; i >= 0; i--) {
      if (state.visible[i].role === "assistant") { lastAssistant = state.visible[i]; break; }
    }
    // 切走期间 Java 仍在生成；事件只发给了当时打开的会话。这里用 Java
    // 内存里的完整快照补齐，避免 DB 750ms 持久化窗口留下缺口。
    if (lastAssistant && bridge.messageSnapshot) {
      try {
        var snap = parse(bridge.messageSnapshot(data.id, lastAssistant.id) || "{}", {});
        if (snap && snap.streaming) {
          lastAssistant.content = snap.content || "";
          lastAssistant.thinking = snap.thinking || "";
          if (snap.thinkingMs) lastAssistant.thinkingMs = snap.thinkingMs;
          lastAssistant.status = "streaming";
        }
      } catch (e) {}
    }
    renderAll();
    updateHeader();
    updateStreamUi();
    if (forceBottom) scrollBottom(true);
    else if (state.sticky) scrollBottom(false);
    loadConversations();
    schedulePoll();
  }

  function renderAll() {
    threadEl.innerHTML = "";
    var lastId = state.visible.length ? state.visible[state.visible.length - 1].id : "";
    state.visible.forEach(function (m) {
      var row = buildMessage(m, m.id === lastId);
      threadEl.appendChild(row);
      syncThink(row, m);
    });
    emptyEl.style.display = state.visible.length ? "none" : "flex";
    updateHeader();
  }

  function buildMessage(m, isLast) {
    var row = document.createElement("div");
    row.className = "msg " + (m.role === "user" ? "user" : "assistant") + (isLast ? " last" : "");
    row.dataset.id = m.id;

    var bubble = document.createElement("div");
    bubble.className = "bubble" + (m.role === "assistant" ? " md" : "");
    row.appendChild(bubble);

    var err = document.createElement("div");
    err.className = "msg-err hidden";
    row.appendChild(err);

    var foot = document.createElement("div");
    foot.className = "msg-foot";
    row.appendChild(foot);

    fillMessage(row, m, bubble, err, foot, isLast);
    return row;
  }

  function syncThink(row, m) {
    var box = row.querySelector(".think-inline");
    if (!m.thinking) {
      if (box) box.remove();
      return;
    }
    if (!box) {
      box = document.createElement("div");
      box.className = "think-inline";
      box.dataset.thinkId = m.id;
      box.innerHTML =
        '<button class="think-head" type="button" aria-expanded="false">'
        + '<span class="think-ico"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" '
        + 'stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        + '<path d="M12 3a6 6 0 00-3.6 10.8V17h7.2v-3.2A6 6 0 0012 3z"/>'
        + '<path d="M9 21h6"/></svg></span>'
        + '<span class="think-title">正在思考</span>'
        + '<span class="think-action">收起</span>'
        + '<span class="think-chev"><svg viewBox="0 0 12 12" width="11" height="11" fill="none" '
        + 'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        + '<path d="M2.5 4.5L6 8l3.5-3.5"/></svg></span>'
        + '</button><div class="think-window"><div class="think-content md"></div></div>';
      row.insertBefore(box, row.firstChild);
      var win = box.querySelector(".think-window");
      win.dataset.stick = "1";
      win.addEventListener("scroll", function () {
        var near = win.scrollHeight - win.scrollTop - win.clientHeight < 24;
        win.dataset.stick = near ? "1" : "0";
      }, { passive: true });
      box.querySelector(".think-head").onclick = function () {
        var cur = msgById(m.id);
        if (!cur) return;
        var opening = box.classList.contains("collapsed");
        state.thinkOpenIds[m.id] = opening;
        win.dataset.stick = "1";
        syncThink(row, cur);
      };
    }
    var wasOpen = !box.classList.contains("collapsed");
    var active = (m.status === "streaming" || m.status === "pending") && !m.content;
    var open = state.thinkOpenIds[m.id];
    if (open === undefined) open = active;
    box.classList.toggle("collapsed", !open);
    box.classList.toggle("active", active);
    box.querySelector(".think-head").setAttribute("aria-expanded", open ? "true" : "false");
    var title = active ? "正在思考" : "已思考";
    if (!active && m.thinkingMs > 0) {
      title += "（用时 " + Math.max(1, Math.round(m.thinkingMs / 1000)) + " 秒）";
    }
    box.querySelector(".think-title").textContent = title;
    box.querySelector(".think-action").textContent = open ? "收起" : "展开";
    box.querySelector(".think-chev").style.transform = open ? "" : "rotate(-90deg)";
    var content = box.querySelector(".think-content");
    var src = m.thinking || "";
    // 只在 thinking 真正变化时解析 Markdown；answer 增量不该把整段思考重解析一遍。
    if (content.__src !== src) {
      content.__src = src;
      content.innerHTML = md(src);
    }
    var win = box.querySelector(".think-window");
    if (open && !wasOpen && !active) {
      // 用户手动展开一段已经结束的思考：从开头看，不要停在末尾
      win.dataset.stick = "1";
      win.scrollTop = 0;
    } else if (open && active && win.dataset.stick !== "0") {
      // 正在思考：贴着底部实时滚动，但用户往上翻时不要抢
      win.scrollTop = win.scrollHeight;
    } else if (!open && win.dataset.stick !== "0") {
      // 收起时露出最后一段，和参考视频一致
      win.scrollTop = win.scrollHeight;
    }
  }

  function fillMessage(row, m, bubble, err, foot, isLast) {
    if (m.role === "user") {
      bubble.textContent = m.content || "";
    } else {
      bubble.innerHTML = m.content ? md(m.content) : "";
      bubble.classList.toggle("streaming", m.status === "streaming" || m.status === "pending");
      if (!m.content && (m.status === "streaming" || m.status === "pending")) {
        bubble.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
      }
    }
    if (m.role === "assistant" && m.error) {
      err.textContent = m.error;
      err.classList.remove("hidden");
    } else {
      err.classList.add("hidden");
      err.textContent = "";
    }
    renderFoot(foot, m, isLast);
  }

  function renderFoot(foot, m, isLast) {
    foot.innerHTML = "";
    var v = state.versions.get(m.id);
    if (v && v.ids.length > 1) {
      var ver = document.createElement("span");
      ver.className = "ver";
      var prev = document.createElement("button");
      prev.type = "button";
      prev.className = "prev";
      prev.disabled = v.index <= 0 || state.streaming;
      prev.innerHTML = '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M5 2.5L10 7l-5 4.5"/></svg>';
      prev.onclick = function () { selectVersion(v.ids[v.index - 1], m.parentId || m.id); };
      var count = document.createElement("span");
      count.textContent = (v.index + 1) + " / " + v.ids.length;
      var next = document.createElement("button");
      next.type = "button";
      next.disabled = v.index >= v.ids.length - 1 || state.streaming;
      next.innerHTML = '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M5 2.5L10 7l-5 4.5"/></svg>';
      next.onclick = function () { selectVersion(v.ids[v.index + 1], m.parentId || m.id); };
      ver.appendChild(prev); ver.appendChild(count); ver.appendChild(next);
      foot.appendChild(ver);
    }
    var more = document.createElement("button");
    more.type = "button";
    more.className = "ta";
    more.textContent = "⋯";
    more.setAttribute("aria-label", "消息操作");
    more.onclick = function () { openActions(m); };
    foot.appendChild(more);
  }

  function updateMessageDom(m) {
    var row = threadEl.querySelector('[data-id="' + cssesc(m.id) + '"]');
    if (!row) return;
    var bubble = row.querySelector(".bubble");
    var err = row.querySelector(".msg-err");
    var foot = row.querySelector(".msg-foot");
    if (!bubble || !foot) return;
    if (m.role === "user") {
      bubble.textContent = m.content || "";
    } else {
      bubble.innerHTML = m.content ? md(m.content) : "";
      bubble.classList.toggle("streaming", m.status === "streaming" || m.status === "pending");
      if (!m.content && (m.status === "streaming" || m.status === "pending")) {
        bubble.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
      }
    }
    if (m.error) {
      err.textContent = m.error;
      err.classList.remove("hidden");
    } else {
      err.textContent = "";
      err.classList.add("hidden");
    }
    renderFoot(foot, m, row.classList.contains("last"));
    syncThink(row, m);
  }

  function scheduleAnswerRender(id) {
    if (state.renderTimers.has(id)) return;
    var t = setTimeout(function () {
      state.renderTimers.delete(id);
      var m = msgById(id);
      if (m) updateMessageDom(m);
      followBottom();
    }, 100);
    state.renderTimers.set(id, t);
  }

  function cssesc(s) {
    return String(s).replace(/["\\]/g, "\\$&");
  }

  // ── 消息操作 / 分支 / 重命名 ──────────────────────────────

  function hideAllSheets() {
    ["actionMask", "branchMask", "renameMask", "editMask", "settingsMask", "deleteMask"].forEach(function (id) {
      var el = $(id);
      if (el) el.classList.add("hidden");
    });
  }

  function showSheet(id) {
    hideAllSheets();
    var el = $(id);
    if (el) el.classList.remove("hidden");
  }

  function openActions(m) {
    state.actionMsgId = m.id;
    var title = $("actionTitle");
    var body = $("actionBody");
    title.textContent = m.role === "user" ? "这条提问" : "这条回答";
    body.innerHTML = "";
    function add(label, fn, sub, danger) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "act" + (danger ? " danger" : "");
      b.textContent = label;
      if (sub) {
        var small = document.createElement("small");
        small.textContent = sub;
        b.appendChild(small);
      }
      b.onclick = function () { hideAllSheets(); fn(); };
      body.appendChild(b);
    }
    if (m.role === "user") {
      add("编辑并重发", function () { openEdit(m); }, "从这条提问开一条新分支，旧回答保留");
      add("撤回这轮", function () { doRetract(m.id); }, "不删除，之后可从上一轮的分支恢复");
    } else {
      add("重新生成", function () { doRegenerate(m.id); }, "开一条新的回答分支");
      if (m.thinking) {
        add("查看思考过程", function () {
          state.thinkOpenIds[m.id] = true;
          var row = threadEl.querySelector('[data-id="' + cssesc(m.id) + '"]');
          if (row) {
            syncThink(row, m);
            var box = row.querySelector(".think-inline");
            if (box) box.scrollIntoView({ block: "center" });
          }
        });
      }
      add("撤回这条回答", function () { doRetract(m.id); }, "保留提问，旧回答可从分支恢复");
    }
    add("复制内容", function () { copyText(m.content || ""); });
    var v = state.versions.get(m.id);
    var children = (state.conv.messages || []).filter(function (x) { return x.parentId === m.id; });
    if ((v && v.ids.length > 1) || children.length) {
      add("分支 / 切换版本", function () { openBranches(m.id); }, "查看同一父节点的其它版本");
    }
    showSheet("actionMask");
  }

  function openConvActions(r, anchor) {
    var menu = $("convMenu");
    menu.innerHTML = "";
    function icon(kind) {
      if (kind === "pin") {
        return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
          + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
          + '<path d="M9 3h6l-1 7 4 4H6l4-4z"/><path d="M12 14v7"/></svg>';
      }
      if (kind === "edit") {
        return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
          + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
          + '<path d="M4 20h4l11-11-4-4L4 16z"/><path d="M13 5l4 4"/></svg>';
      }
      return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        + '<path d="M4 7h16M9 7V4h6v3M7 7l1 13h8l1-13"/></svg>';
    }
    function add(label, kind, danger, fn) {
      var b = document.createElement("button");
      b.type = "button";
      if (danger) b.className = "danger";
      b.innerHTML = icon(kind) + "<span></span>";
      b.lastChild.textContent = label;
      b.onclick = function (e) {
        e.stopPropagation();
        hideConvMenu();
        fn();
      };
      menu.appendChild(b);
    }
    add(r.pinned ? "取消置顶" : "置顶", "pin", false, function () {
      bridge.pinConversation(r.id, !r.pinned);
      if (state.conv && state.convId === r.id) {
        state.conv.pinned = !r.pinned;
        updateHeader();
      }
      loadConversations();
    });
    add("重命名", "edit", false, function () {
      state.renameConvId = r.id;
      $("renameInput").value = r.title || "";
      showSheet("renameMask");
      setTimeout(function () { $("renameInput").focus(); }, 80);
    });
    add("删除", "trash", true, function () { openDeleteConv(r); });
    menu.classList.remove("hidden");
    var rect = anchor.getBoundingClientRect();
    var mw = menu.offsetWidth || 150;
    var mh = menu.offsetHeight || 130;
    var left = Math.max(8, Math.min(window.innerWidth - mw - 8, rect.right - mw));
    var top = rect.bottom + 6;
    if (top + mh > window.innerHeight - 8) {
      top = Math.max(8, rect.top - mh - 6);
    }
    menu.style.left = left + "px";
    menu.style.top = top + "px";
  }

  function hideConvMenu() {
    var menu = $("convMenu");
    if (!menu) return;
    menu.classList.add("hidden");
    menu.innerHTML = "";
  }

  function openDeleteConv(r) {
    state.deleteConvId = r.id;
    $("deleteSub").textContent = "确定删除「" + (r.title || "新对话")
      + "」？删除后会从对话列表里移除。";
    showSheet("deleteMask");
  }

  function doDeleteConv() {
    var id = state.deleteConvId;
    if (!id) return;
    var stream = state.streaming && state.convId === id;
    if (!stream && bridge.streamState) {
      try {
        stream = !!parse(bridge.streamState(id) || "{}", {}).streaming;
      } catch (e) {}
    }
    if (stream) {
      hideAllSheets();
      toast("这条对话还在生成，先停止再删除");
      return;
    }
    var wasCurrent = state.convId === id;
    bridge.deleteConversation(id);
    state.deleteConvId = "";
    hideAllSheets();
    var rows = loadConversations();
    if (wasCurrent) {
      if (rows && rows.length) {
        closeDrawer();
        openConversation(rows[0].id, true, true);
      } else {
        newConversation();
      }
    } else {
      toast("已删除对话");
    }
  }

  function openEdit(m) {
    state.editingMsgId = m.id;
    $("editText").value = m.content || "";
    showSheet("editMask");
    setTimeout(function () { $("editText").focus(); }, 80);
  }

  function openBranches(messageId) {
    state.branchMsgId = messageId;
    var m = msgById(messageId);
    if (!m) return;
    var siblings = (state.conv.messages || []).filter(function (x) {
      return (x.parentId == null ? null : x.parentId) === (m.parentId == null ? null : m.parentId);
    });
    var children = (state.conv.messages || []).filter(function (x) { return x.parentId === m.id; });
    $("branchTitle").textContent = "分支";
    $("branchSub").textContent = "同一父节点的其它回答，或这条消息下面尚未选中的分支。点一下切换。";
    var body = $("branchBody");
    body.innerHTML = "";
    if (siblings.length > 1) addBranchGroup("同一层版本", siblings, m.parentId);
    if (children.length) addBranchGroup("从这条往下", children, m.id);
    if (!body.children.length) {
      var p = document.createElement("p");
      p.className = "sub";
      p.textContent = "这条消息还没有其它分支。";
      body.appendChild(p);
    }
    showSheet("branchMask");
  }

  function addBranchGroup(title, rows, parentId) {
    var body = $("branchBody");
    var h = document.createElement("div");
    h.className = "drawer-sec";
    h.textContent = title;
    body.appendChild(h);
    rows.forEach(function (x) {
      var b = document.createElement("button");
      b.type = "button";
      var active = parentId == null
        ? state.conv.rootMessageId === x.id
        : (msgById(parentId) && msgById(parentId).selectedChildId === x.id);
      b.className = "branch-item" + (active ? " on" : "");
      var label = (x.role === "user" ? "提问" : "回答") + " · " + timeText(x.createdAt);
      b.textContent = label;
      var small = document.createElement("small");
      small.textContent = (x.content || "（空）").slice(0, 90);
      b.appendChild(small);
      b.onclick = function () {
        hideAllSheets();
        selectVersion(x.id, parentId || x.id);
      };
      body.appendChild(b);
    });
  }

  function selectVersion(messageId, anchorId) {
    if (state.streaming) { toast("正在生成，先停止再切换分支"); return; }
    var anchor = threadEl.querySelector('[data-id="' + cssesc(anchorId || messageId) + '"]');
    var boxTop = streamEl.getBoundingClientRect().top;
    var oldOffset = anchor ? anchor.getBoundingClientRect().top - boxTop : 0;
    var data = parse(bridge.selectVersion(state.convId, messageId) || "{}", {});
    if (!data || !data.id) { toast("切换分支失败"); return; }
    state.sticky = false;
    applyConversation(data);
    var now = threadEl.querySelector('[data-id="' + cssesc(anchorId || messageId) + '"]');
    if (now && anchor) {
      var newOffset = now.getBoundingClientRect().top - streamEl.getBoundingClientRect().top;
      streamEl.scrollTop += newOffset - oldOffset;
    }
  }

  function applyConversation(data) {
    state.conv = data;
    state.convId = data.id;
    state.visible = computePath(data);
    state.versions = computeVersions(data);
    state.streaming = !!data.streaming;
    var lastAssistant = null;
    for (var i = state.visible.length - 1; i >= 0; i--) {
      if (state.visible[i].role === "assistant") { lastAssistant = state.visible[i]; break; }
    }
    renderAll();
    updateHeader();
    updateStreamUi();
    loadConversations();
  }

  function doRegenerate(assistantId) {
    if (state.streaming) { toast("正在生成，先停止"); return; }
    var r = parse(bridge.regenerate(state.convId, assistantId) || "{}", {});
    if (!r.ok) { toast(r.error || "重新生成失败"); return; }
    openConversation(state.convId, true);
  }

  function doRetract(messageId) {
    if (state.streaming) { toast("正在生成，先停止再撤回"); return; }
    var m = msgById(messageId);
    if (m && m.parentId == null) {
      toast("第一条提问请用「编辑并重发」开新分支，撤回会没有父节点可回退");
      return;
    }
    var data = parse(bridge.retract(state.convId, messageId) || "{}", {});
    if (!data || !data.id) { toast("撤回失败"); return; }
    state.sticky = true;
    applyConversation(data);
    scrollBottom(true);
    toast("已撤回；旧分支还在，可从上一轮「分支」恢复");
  }

  // ── 发送 / 停止 / 流事件 ─────────────────────────────────

  function updateStreamUi() {
    var busy = state.streaming;
    sendBtn.classList.toggle("hidden", busy);
    stopBtn.classList.toggle("hidden", !busy);
    sendBtn.disabled = busy;
    inputEl.disabled = false;
  }

  function updateStreamingFlag(on) {
    state.streaming = !!on;
    updateStreamUi();
  }

  function send() {
    if (!bridge) return;
    var text = inputEl.value.trim();
    if (!text) return;
    if (state.streaming) { toast("正在生成，先停止或等它结束"); return; }
    if (!state.cfg.base_url || !state.cfg.model) {
      openSettings("先填接口地址和模型。");
      return;
    }
    var convId = state.convId;
    if (!convId) {
      var c = parse(bridge.ensureConversation() || "{}", {});
      convId = c.id || "";
    }
    if (!convId) { toast("会话还没准备好"); return; }
    var parent = state.visible.length ? state.visible[state.visible.length - 1].id : "";
    var r = parse(bridge.send(convId, parent, text) || "{}", {});
    if (!r.ok) { toast(r.error || "发送失败"); return; }
    delete state.drafts[convId];
    inputEl.value = "";
    inputEl.style.height = "auto";
    state.sticky = true;
    updateStreamingFlag(true);
    openConversation(convId, true, true);
  }

  function stop() {
    if (!bridge) return;
    if (bridge.stopConversation && state.convId) {
      bridge.stopConversation(state.convId);
    } else {
      bridge.stop();
    }
    state.streaming = false;
    updateStreamUi();
    if (state.convId) openConversation(state.convId, false);
    toast("已停止");
  }

  window.LaserChatEvent = function (raw) {
    var e = parse(raw || "{}", {});
    if (!e || e.conversationId !== state.convId) {
      // 后台会话结束：列表里的状态/时间要更新，但不要把内容画到当前会话。
      if (e && (e.type === "done" || e.type === "error" || e.type === "stopped")) {
        loadConversations();
      }
      return;
    }
    state.lastEventAt = Date.now();
    var m = e.messageId ? msgById(e.messageId) : null;
    if (e.type === "start") {
      updateStreamingFlag(true);
      if (m) { m.status = "streaming"; scheduleAnswerRender(m.id); }
      return;
    }
    if (e.type === "reasoning") {
      if (!m) return;
      m.thinking = (m.thinking || "") + (e.delta || "");
      m.status = "streaming";
      scheduleAnswerRender(m.id);
      updateStreamingFlag(true);
      return;
    }
    if (e.type === "answer") {
      if (!m) return;
      if (e.thinkingMs) m.thinkingMs = e.thinkingMs;
      m.content = (m.content || "") + (e.delta || "");
      m.status = "streaming";
      scheduleAnswerRender(m.id);
      updateStreamingFlag(true);
      return;
    }
    if (e.type === "done") {
      if (m) {
        if (typeof e.content === "string") m.content = e.content;
        if (typeof e.thinking === "string") m.thinking = e.thinking;
        if (e.thinkingMs) m.thinkingMs = e.thinkingMs;
        m.status = "done";
        m.error = "";
        updateMessageDom(m);
      }
      updateStreamingFlag(false);
      if (state.conv) state.conv.streaming = false;
      loadConversations();
      return;
    }
    if (e.type === "error") {
      if (m) {
        if (typeof e.content === "string") m.content = e.content;
        if (typeof e.thinking === "string") m.thinking = e.thinking;
        if (e.thinkingMs) m.thinkingMs = e.thinkingMs;
        m.status = "error";
        m.error = e.error || "请求失败";
        updateMessageDom(m);
      }
      updateStreamingFlag(false);
      if (state.conv) state.conv.streaming = false;
      toast(e.error || "请求失败");
      return;
    }
    if (e.type === "stopped") {
      if (m) {
        if (typeof e.content === "string") m.content = e.content;
        if (typeof e.thinking === "string") m.thinking = e.thinking;
        if (e.thinkingMs) m.thinkingMs = e.thinkingMs;
        m.status = "stopped";
        updateMessageDom(m);
      }
      updateStreamingFlag(false);
      if (state.conv) state.conv.streaming = false;
      return;
    }
  };

  // ── 滚动：用户上滑后绝不拽回底部 ──────────────────────────

  function nearBottom() {
    return streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight < 40;
  }

  function scrollBottom(force) {
    if (force) state.sticky = true;
    if (state.sticky) streamEl.scrollTop = streamEl.scrollHeight;
  }

  function followBottom() {
    if (state.sticky) streamEl.scrollTop = streamEl.scrollHeight;
  }

  streamEl.addEventListener("scroll", function () {
    var near = nearBottom();
    if (near) state.sticky = true;
    else if (streamEl.scrollTop < state.lastTop) state.sticky = false;
    state.lastTop = streamEl.scrollTop;
  }, { passive: true });

  if (window.ResizeObserver) {
    var ro = new ResizeObserver(function () { followBottom(); });
    ro.observe(threadEl);
  }
  window.addEventListener("resize", function () { followBottom(); });

  // ── 流恢复轮询（WebView 重载/切页后仍能看到结果）──────────

  function schedulePoll(delay) {
    clearTimeout(state.pollTimer);
    if (!state.conv || !state.conv.streaming) return;
    var wait = Math.max(300, Number(delay) || 700);
    state.pollTimer = setTimeout(function () {
      if (!state.convId) return;
      if (Date.now() - state.lastEventAt < 1200) {
        schedulePoll(700);
        return;
      }
      var cid = state.convId;
      var data = parse(bridge.openConversation(cid) || "{}", {});
      // 空响应/读失败：不要停掉轮询（否则界面永远停在“正在生成”），
      // 继续退避重试；切了会话就交给新会话自己的 poll。
      if (!data || !data.id) {
        if (cid === state.convId && state.conv.streaming) {
          state.pollDelay = Math.min(8000, Math.max(700, (state.pollDelay || 700) * 1.7));
          schedulePoll(state.pollDelay);
        }
        return;
      }
      if (data.id !== cid) { return; }
      state.pollDelay = 700;
      var wasStreaming = state.conv.streaming;
      state.conv = data;
      state.visible = computePath(data);
      state.streaming = !!data.streaming;
      updateHeader();
      updateStreamUi();
      // 只更新最后一条助手消息，避免整页重绘影响滚动位置。
      var last = null;
      for (var i = state.visible.length - 1; i >= 0; i--) {
        if (state.visible[i].role === "assistant") { last = state.visible[i]; break; }
      }
      if (last) {
        // DB 750ms 才落一次盘；轮询到旧快照时用 Java 内存里的完整内容补齐。
        if (data.streaming && bridge.messageSnapshot) {
          try {
            var snap = parse(bridge.messageSnapshot(data.id, last.id) || "{}", {});
            if (snap && snap.streaming) {
              last.content = snap.content || last.content || "";
              last.thinking = snap.thinking || last.thinking || "";
              if (snap.thinkingMs) last.thinkingMs = snap.thinkingMs;
            }
          } catch (e) {}
        }
        var dom = msgById(last.id);
        if (dom) updateMessageDom(dom);
      }
      if (state.streaming) schedulePoll();
      else if (wasStreaming) { loadConversations(); }
    }, wait);
  }

  // ── 设置 ──────────────────────────────────────────────────

  function openSettings(msg) {
    if (!bridge) return;
    state.promptDirty = false;          // 重新打开：允许用最新配置回填
    refreshConfig();
    $("base").value = state.cfg.base_url || "";
    $("model").value = state.cfg.model || "";
    $("key").value = "";
    $("key").placeholder = state.cfg.has_key ? "已保存，留空不改" : "填写网关的 API Key";
    $("customPrompt").value = state.cfg.prompt || "";
    $("promptSync").checked = state.cfg.prompt_sync !== false;
    $("cfgmsg").textContent = msg || "";
    showSheet("settingsMask");
    setTimeout(function () {
      var target = !$("base").value ? $("base") : (!$("model").value ? $("model") : $("key"));
      try { target.focus(); } catch (e) {}
    }, 220);
  }

  function saveSettings() {
    var b = $("base").value.trim();
    var m = $("model").value.trim();
    var k = $("key").value.trim();
    var oldBase = state.cfg.base_url || "";
    var trimSlash = function (s) { return String(s || "").replace(/\/+$/, ""); };
    // 桥接层在地址变化且 Key 留空时会自动清掉旧 Key（防止旧 Key 被发到新地址）。
    // 这是有损操作，保存前必须让用户知道并确认。
    var willClearKey = !!(oldBase && b && trimSlash(b) !== trimSlash(oldBase)
                           && !k && state.cfg.has_key);
    if (willClearKey) {
      var okClear = window.confirm(
        "接口地址已改变，Key 留空会清空本机已保存的 Key。\n\n"
        + "继续保存后需要重新填写新地址的 Key；取消则回到设置补填。");
      if (!okClear) {
        $("cfgmsg").textContent = "地址已改但 Key 留空：保存会清空旧 Key，请先填写新 Key。";
        try { $("key").focus(); } catch (e) {}
        return;
      }
    }
    var r = parse(bridge.saveConfig(b, m, k) || "{}", { ok: false, error: "保存失败" });
    if (!r.ok) { $("cfgmsg").textContent = r.error || "保存失败"; return; }
    var p = $("customPrompt").value.trim();
    var ps = $("promptSync").checked;
    var pr = parse(bridge.savePrompt(p, ps) || "{}", { ok: false, error: "保存失败" });
    if (!pr.ok) { $("cfgmsg").textContent = pr.error || "提示词保存失败"; return; }
    state.promptDirty = false;
    refreshConfig();
    hideAllSheets();
    toast(willClearKey ? "已保存；接口地址已改，旧 Key 已清空，请重新填写"
                       : "已保存");
    try { inputEl.focus(); } catch (e) {}
  }

  // ── 其他事件 ──────────────────────────────────────────────

  function copyText(text) {
    if (!text) { toast("没有可复制的内容"); return; }
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      toast("已复制");
    } catch (e) { toast("复制失败"); }
  }

  function autoGrow() {
    inputEl.style.height = "auto";
    inputEl.style.height = Math.min(inputEl.scrollHeight, Math.max(80, window.innerHeight * 0.3)) + "px";
  }

  $("menuBtn").onclick = openDrawer;
  $("drawerMask").onclick = closeDrawer;
  $("drawerClose").onclick = closeDrawer;
  $("drawerNew").onclick = newConversation;
  $("drawerGear").onclick = function () { closeDrawer(); openSettings(""); };
  $("deleteCancel").onclick = hideAllSheets;
  $("deleteConfirm").onclick = doDeleteConv;
  document.addEventListener("click", function (e) {
    var menu = $("convMenu");
    if (!menu || menu.classList.contains("hidden")) return;
    if (e.target.closest("#convMenu") || e.target.closest(".more")) return;
    hideConvMenu();
  });
  window.addEventListener("scroll", hideConvMenu, true);
  $("newBtn").onclick = newConversation;
  $("gear").onclick = function () { openSettings(""); };
  modelChip.onclick = function () { openSettings(""); };
  sendBtn.onclick = send;
  stopBtn.onclick = stop;
  $("pinBtn").onclick = function () {
    if (!state.conv) return;
    bridge.pinConversation(state.conv.id, !state.conv.pinned);
    state.conv.pinned = !state.conv.pinned;
    updateHeader();
    loadConversations();
    toast(state.conv.pinned ? "已置顶" : "已取消置顶");
  };
  $("actionCancel").onclick = hideAllSheets;
  $("branchCancel").onclick = hideAllSheets;
  $("renameCancel").onclick = hideAllSheets;
  $("editCancel").onclick = hideAllSheets;
  $("cfgCancel").onclick = hideAllSheets;
  $("cfgSave").onclick = saveSettings;
  $("renameSave").onclick = function () {
    var id = state.renameConvId;
    var title = $("renameInput").value.trim();
    if (!id || !title) { hideAllSheets(); return; }
    bridge.renameConversation(id, title);
    if (state.conv && state.conv.id === id) { state.conv.title = title; updateHeader(); }
    hideAllSheets();
    loadConversations();
  };
  $("editSave").onclick = function () {
    var id = state.editingMsgId;
    var text = $("editText").value.trim();
    if (!id || !text) return;
    var r = parse(bridge.editAndResend(state.convId, id, text) || "{}", {});
    if (!r.ok) { toast(r.error || "重发失败"); return; }
    hideAllSheets();
    state.sticky = true;
    updateStreamingFlag(true);
    openConversation(state.convId, true, true);
  };

  inputEl.addEventListener("keydown", function (e) {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  });
  inputEl.addEventListener("input", autoGrow);

  // 用户动过提示词/同步开关后，晚到的电脑同步不能覆盖正在编辑的内容。
  if ($("customPrompt")) {
    $("customPrompt").addEventListener("input", function () { state.promptDirty = true; });
  }
  if ($("promptSync")) {
    $("promptSync").addEventListener("change", function () { state.promptDirty = true; });
  }
  // 旋转/改窗口尺寸后菜单的 fixed 坐标不再对应锚点，直接收起。
  window.addEventListener("orientationchange", function () {
    hideConvMenu();
  });
  var _resizeTimer = 0;
  window.addEventListener("resize", function () {
    clearTimeout(_resizeTimer);
    _resizeTimer = setTimeout(hideConvMenu, 120);
  });

  // Android 返回键先关浮层，再交给 native 决定退出。
  window._localBack = function () {
    if (!$("settingsMask").classList.contains("hidden")
        || !$("editMask").classList.contains("hidden")
        || !$("renameMask").classList.contains("hidden")
        || !$("branchMask").classList.contains("hidden")
        || !$("actionMask").classList.contains("hidden")
        || !$("deleteMask").classList.contains("hidden")) {
      hideAllSheets();
      return "1";
    }
    if (drawer.classList.contains("open")) {
      closeDrawer();
      return "1";
    }
    var cm = $("convMenu");
    if (cm && !cm.classList.contains("hidden")) {
      hideConvMenu();
      return "1";
    }
    return "0";
  };
  window._openSettings = function () { openSettings(""); };
  window._refreshConfig = refreshConfig;

  function newConversation() {
    // 新建不打断旧会话的后台生成；不同会话可以并行。
    if (state.convId) state.drafts[state.convId] = inputEl.value;
    closeDrawer();
    var c = parse(bridge.newConversation() || "{}", {});
    if (!c.id) { toast("新建会话失败"); return; }
    state.sticky = true;
    openConversation(c.id, true);
    loadConversations();
  }

  // ── 启动 ──────────────────────────────────────────────────

  if (!bridge) {
    emptyHint.textContent = "请在 LAser 手机 App 里打开。";
    sendBtn.disabled = true;
    toast("浏览器里没有本机 API 桥");
    return;
  }
  try { window.marked && window.marked.setOptions({ gfm: true, breaks: true }); } catch (e) {}
  refreshConfig();
  var last = "";
  try { last = localStorage.getItem("laser_last_conv") || ""; } catch (e) {}
  var rows = loadConversations();
  var initial = "";
  if (last && rows.some(function (r) { return r.id === last; })) initial = last;
  if (!initial && rows.length) initial = rows[0].id;
  if (!initial) {
    var c = parse(bridge.ensureConversation() || "{}", {});
    initial = c.id || "";
  }
  if (initial) openConversation(initial, true);
  else toast("会话初始化失败");
  if (!state.cfg.base_url || !state.cfg.model) {
    setTimeout(function () { openSettings("手机还没有本机 API 配置。"); }, 350);
  }
})();
