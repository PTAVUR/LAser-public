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
  var thinkDock = $("thinkDock");
  var thinkToggle = $("thinkToggle");
  var thinkLabel = $("thinkLabel");
  var thinkTime = $("thinkTime");
  var thinkPanel = $("thinkPanel");
  var thinkBody = $("thinkBody");
  var drawer = $("drawer");
  var drawerMask = $("drawerMask");
  var drawerList = $("drawerList");

  var state = {
    conv: null,
    convId: "",
    visible: [],
    versions: new Map(),
    cfg: { base_url: "", model: "", has_key: false },
    streaming: false,
    currentAssistantId: "",
    selectedThinkId: "",
    thinkOpen: false,
    thinkUserToggled: false,
    thinkAutoOpened: false,
    sticky: true,
    lastTop: 0,
    lastEventAt: 0,
    pollTimer: null,
    renderTimers: new Map(),
    actionMsgId: "",
    branchMsgId: "",
    editingMsgId: "",
    renameConvId: ""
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
      state.cfg = parse(bridge.config() || "{}", { base_url: "", model: "", has_key: false });
    } catch (e) {
      state.cfg = { base_url: "", model: "", has_key: false };
    }
    var cfg = state.cfg || {};
    var configured = !!(cfg.base_url && cfg.model);
    modelName.textContent = cfg.model || "未配置";
    modelChip.className = "model-chip" + (configured ? "" : " off");
    if (emptyHint) {
      emptyHint.innerHTML = configured
        ? "电脑 APP 关闭时，手机直接连网关问答。<br>不能读电脑文件，也不能执行任务。"
        : "先点「设置」填接口地址和模型，<br>电脑关掉后也能直接问答。";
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
    addConvSection(pinned.length ? "全部对话" : "对话", others);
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
      pin.textContent = r.pinned ? "●" : "";
      var ct = document.createElement("span");
      ct.className = "ct";
      ct.textContent = r.title || "新对话";
      var more = document.createElement("button");
      more.className = "more";
      more.type = "button";
      more.textContent = "⋯";
      more.setAttribute("aria-label", "对话操作");
      more.onclick = function (e) {
        e.stopPropagation();
        openConvActions(r);
      };
      row.appendChild(pin);
      row.appendChild(ct);
      row.appendChild(more);
      row.onclick = function () { closeDrawer(); openConversation(r.id, true); };
      drawerList.appendChild(row);
    });
  }

  function closeDrawer() {
    drawer.classList.remove("open");
    drawerMask.classList.remove("on");
  }

  function openDrawer() {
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
    if (!internal && state.streaming && id !== state.convId) {
      toast("正在生成，先停止或等它结束再切换对话");
      return;
    }
    var data = parse(bridge.openConversation(id) || "{}", {});
    if (!data || !data.id) {
      toast("会话读不出来");
      return;
    }
    state.conv = data;
    state.convId = data.id;
    state.visible = computePath(data);
    state.versions = computeVersions(data);
    state.streaming = !!data.streaming;
    state.lastEventAt = 0;
    state.sticky = true;
    state.thinkUserToggled = false;
    state.thinkAutoOpened = false;
    try { localStorage.setItem("laser_last_conv", data.id); } catch (e) {}
    var lastAssistant = null;
    for (var i = state.visible.length - 1; i >= 0; i--) {
      if (state.visible[i].role === "assistant") { lastAssistant = state.visible[i]; break; }
    }
    state.currentAssistantId = lastAssistant ? lastAssistant.id : "";
    state.selectedThinkId = lastAssistant && lastAssistant.thinking ? lastAssistant.id : "";
    state.thinkOpen = false;
    renderAll();
    updateHeader();
    updateStreamUi();
    renderThink();
    if (forceBottom) scrollBottom(true);
    else if (state.sticky) scrollBottom(true);
    loadConversations();
    schedulePoll();
  }

  function renderAll() {
    threadEl.innerHTML = "";
    var lastId = state.visible.length ? state.visible[state.visible.length - 1].id : "";
    state.visible.forEach(function (m) {
      threadEl.appendChild(buildMessage(m, m.id === lastId));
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
      prev.onclick = function () { selectVersion(v.ids[v.index - 1], m.id); };
      var count = document.createElement("span");
      count.textContent = (v.index + 1) + " / " + v.ids.length;
      var next = document.createElement("button");
      next.type = "button";
      next.disabled = v.index >= v.ids.length - 1 || state.streaming;
      next.innerHTML = '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M5 2.5L10 7l-5 4.5"/></svg>';
      next.onclick = function () { selectVersion(v.ids[v.index + 1], m.id); };
      ver.appendChild(prev); ver.appendChild(count); ver.appendChild(next);
      foot.appendChild(ver);
    }
    if (m.role === "assistant" && m.thinking) {
      var th = document.createElement("button");
      th.type = "button";
      th.className = "ta";
      th.textContent = "思考";
      th.onclick = function () {
        state.selectedThinkId = m.id;
        state.thinkUserToggled = true;
        state.thinkOpen = true;
        renderThink();
      };
      foot.appendChild(th);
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
  }

  function scheduleAnswerRender(id) {
    if (state.renderTimers.has(id)) return;
    var t = setTimeout(function () {
      state.renderTimers.delete(id);
      var m = msgById(id);
      if (m) updateMessageDom(m);
      followBottom();
    }, 60);
    state.renderTimers.set(id, t);
  }

  function cssesc(s) {
    return String(s).replace(/["\\]/g, "\\$&");
  }

  // ── 消息操作 / 分支 / 重命名 ──────────────────────────────

  function hideAllSheets() {
    ["actionMask", "branchMask", "renameMask", "editMask", "settingsMask"].forEach(function (id) {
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
          state.selectedThinkId = m.id;
          state.thinkUserToggled = true;
          state.thinkOpen = true;
          renderThink();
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

  function openConvActions(r) {
    state.renameConvId = r.id;
    var body = $("actionBody");
    $("actionTitle").textContent = r.title || "新对话";
    body.innerHTML = "";
    function add(label, fn) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "act";
      b.textContent = label;
      b.onclick = function () { hideAllSheets(); fn(); };
      body.appendChild(b);
    }
    add(r.pinned ? "取消置顶" : "置顶对话", function () {
      bridge.pinConversation(r.id, !r.pinned);
      if (state.conv && state.convId === r.id) {
        state.conv.pinned = !r.pinned;
        updateHeader();
      }
      loadConversations();
    });
    add("重命名", function () {
      state.renameConvId = r.id;
      $("renameInput").value = r.title || "";
      showSheet("renameMask");
      setTimeout(function () { $("renameInput").focus(); }, 80);
    });
    add("打开", function () { closeDrawer(); openConversation(r.id, true); });
    showSheet("actionMask");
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
        selectVersion(x.id, state.branchMsgId || x.id);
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
    state.currentAssistantId = lastAssistant ? lastAssistant.id : "";
    state.selectedThinkId = lastAssistant && lastAssistant.thinking ? lastAssistant.id : "";
    renderAll();
    updateHeader();
    updateStreamUi();
    renderThink();
    loadConversations();
  }

  function doRegenerate(assistantId) {
    if (state.streaming) { toast("正在生成，先停止"); return; }
    var r = parse(bridge.regenerate(state.convId, assistantId) || "{}", {});
    if (!r.ok) { toast(r.error || "重新生成失败"); return; }
    state.selectedThinkId = r.assistantMessageId || assistantId;
    state.thinkUserToggled = false;
    state.thinkOpen = false;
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
    inputEl.value = "";
    inputEl.style.height = "auto";
    state.sticky = true;
    state.thinkUserToggled = false;
    state.thinkOpen = false;
    state.thinkAutoOpened = false;
    state.selectedThinkId = r.assistantMessageId || "";
    updateStreamingFlag(true);
    openConversation(convId, true, true);
  }

  function stop() {
    if (!bridge) return;
    bridge.stop();
    state.streaming = false;
    state.currentAssistantId = "";
    updateStreamUi();
    if (state.convId) openConversation(state.convId, false);
    toast("已停止");
  }

  window.LaserChatEvent = function (raw) {
    var e = parse(raw || "{}", {});
    if (!e || e.conversationId !== state.convId) return;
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
      state.selectedThinkId = m.id;
      if (!state.thinkUserToggled && !state.thinkOpen) {
        state.thinkOpen = true;
        state.thinkAutoOpened = true;
      }
      renderThink();
      updateStreamingFlag(true);
      return;
    }
    if (e.type === "answer") {
      if (!m) return;
      var had = !!m.content;
      m.content = (m.content || "") + (e.delta || "");
      m.status = "streaming";
      if (!had && state.thinkAutoOpened && !state.thinkUserToggled) {
        state.thinkOpen = false;
        renderThink();
      }
      scheduleAnswerRender(m.id);
      updateStreamingFlag(true);
      return;
    }
    if (e.type === "done") {
      if (m) { m.status = "done"; m.error = ""; updateMessageDom(m); }
      updateStreamingFlag(false);
      state.currentAssistantId = "";
      state.thinkAutoOpened = false;
      renderThink();
      loadConversations();
      return;
    }
    if (e.type === "error") {
      if (m) { m.status = "error"; m.error = e.error || "请求失败"; updateMessageDom(m); }
      updateStreamingFlag(false);
      state.currentAssistantId = "";
      state.thinkAutoOpened = false;
      renderThink();
      toast(e.error || "请求失败");
      return;
    }
    if (e.type === "stopped") {
      if (m) { m.status = "stopped"; updateMessageDom(m); }
      updateStreamingFlag(false);
      state.currentAssistantId = "";
      state.thinkAutoOpened = false;
      renderThink();
      return;
    }
  };

  // ── 思考窗口 ──────────────────────────────────────────────

  function thinkMessage() {
    if (state.selectedThinkId) {
      var chosen = msgById(state.selectedThinkId);
      return chosen && chosen.thinking ? chosen : null;
    }
    for (var i = state.visible.length - 1; i >= 0; i--) {
      if (state.visible[i].role === "assistant" && state.visible[i].thinking) {
        state.selectedThinkId = state.visible[i].id;
        return state.visible[i];
      }
    }
    return null;
  }

  function renderThink() {
    var m = thinkMessage();
    var has = !!(m && m.thinking);
    if (!has) {
      thinkDock.classList.add("hidden");
      thinkPanel.classList.add("hidden");
      state.thinkOpen = false;
      return;
    }
    thinkDock.classList.remove("hidden");
    var active = m && (m.status === "streaming" || m.status === "pending") && !m.content;
    thinkToggle.classList.toggle("active", !!active);
    thinkToggle.classList.toggle("open", state.thinkOpen);
    thinkToggle.setAttribute("aria-expanded", state.thinkOpen ? "true" : "false");
    thinkLabel.textContent = active ? "正在思考" : "思考过程";
    thinkTime.textContent = active ? "" : "";
    thinkBody.innerHTML = m && m.thinking ? md(m.thinking) : "";
    thinkPanel.classList.toggle("hidden", !state.thinkOpen);
    if (state.thinkOpen) {
      requestAnimationFrame(function () {
        thinkBody.scrollTop = thinkBody.scrollHeight;
      });
    }
  }

  thinkToggle.onclick = function () {
    state.thinkUserToggled = true;
    state.thinkOpen = !state.thinkOpen;
    renderThink();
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

  // 思考窗口自己的滚动：用户上翻时不拽底。
  var thinkStick = true;
  var thinkLastTop = 0;
  var thinkWasOpen = false;
  thinkBody.addEventListener("scroll", function () {
    var near = thinkBody.scrollHeight - thinkBody.scrollTop - thinkBody.clientHeight < 24;
    if (near) thinkStick = true;
    else if (thinkBody.scrollTop < thinkLastTop) thinkStick = false;
    thinkLastTop = thinkBody.scrollTop;
  }, { passive: true });
  // 增量重绘时保持思考窗口的跟随状态。
  var _renderThink = renderThink;
  renderThink = function () {
    _renderThink();
    if (state.thinkOpen && !thinkWasOpen) thinkStick = true;
    thinkWasOpen = state.thinkOpen;
    if (state.thinkOpen && thinkStick) thinkBody.scrollTop = thinkBody.scrollHeight;
  };

  // ── 流恢复轮询（WebView 重载/切页后仍能看到结果）──────────

  function schedulePoll() {
    clearTimeout(state.pollTimer);
    if (!state.conv || !state.conv.streaming) return;
    state.pollTimer = setTimeout(function () {
      if (!state.convId) return;
      if (Date.now() - state.lastEventAt < 1200) {
        schedulePoll();
        return;
      }
      var data = parse(bridge.openConversation(state.convId) || "{}", {});
      if (!data || !data.id) return;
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
        state.selectedThinkId = last.thinking ? last.id : state.selectedThinkId;
        var dom = msgById(last.id);
        if (dom) updateMessageDom(dom);
        renderThink();
      }
      if (state.streaming) schedulePoll();
      else if (wasStreaming) { loadConversations(); }
    }, 700);
  }

  // ── 设置 ──────────────────────────────────────────────────

  function openSettings(msg) {
    if (!bridge) return;
    refreshConfig();
    $("base").value = state.cfg.base_url || "";
    $("model").value = state.cfg.model || "";
    $("key").value = "";
    $("key").placeholder = state.cfg.has_key ? "已保存，留空不改" : "填写网关的 API Key";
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
    var r = parse(bridge.saveConfig(b, m, k) || "{}", { ok: false, error: "保存失败" });
    if (!r.ok) { $("cfgmsg").textContent = r.error || "保存失败"; return; }
    refreshConfig();
    hideAllSheets();
    toast("已保存");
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
  $("drawerNew").onclick = newConversation;
  $("drawerGear").onclick = function () { closeDrawer(); openSettings(""); };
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
    state.thinkUserToggled = false;
    state.thinkOpen = false;
    state.thinkAutoOpened = false;
    state.selectedThinkId = r.assistantMessageId || "";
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

  // Android 返回键先关浮层，再交给 native 决定退出。
  window._localBack = function () {
    if (!$("settingsMask").classList.contains("hidden")
        || !$("editMask").classList.contains("hidden")
        || !$("renameMask").classList.contains("hidden")
        || !$("branchMask").classList.contains("hidden")
        || !$("actionMask").classList.contains("hidden")) {
      hideAllSheets();
      return "1";
    }
    if (drawer.classList.contains("open")) {
      closeDrawer();
      return "1";
    }
    return "0";
  };
  window._openSettings = function () { openSettings(""); };
  window._refreshConfig = refreshConfig;

  function newConversation() {
    if (state.streaming) { toast("正在生成，先停止再新建对话"); return; }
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
