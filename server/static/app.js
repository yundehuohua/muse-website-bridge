(() => {
  "use strict";

  const BASE = (window.__MUSE_BASE_PATH__ || "").replace(/\/+$/, "");
  const apiUrl = (p) => `${BASE}${p}`;

  const state = {
    config: null,
    csrf: "",
    sessions: [],
    activeSessionId: null,
    activeSession: null,
    selectGen: 0,
    messages: [],
    seenIds: new Set(),
    lastSeq: 0,
    drafts: new Map(),
    replyToBySession: new Map(),
    pendingMediaBySession: new Map(),
    sse: null,
    typingTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderMarkdown(raw) {
    const src = String(raw || "");
    const blocks = [];
    let work = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_m, lang, code) => {
      const idx = blocks.length;
      const safeCode = escapeHtml(code.replace(/\n$/, ""));
      const label = lang ? ` data-lang="${escapeHtml(lang)}"` : "";
      blocks.push(
        `<pre${label}><button type="button" class="code-copy-btn">复制</button><code>${safeCode}</code></pre>`
      );
      return `\u0000BLOCK_${idx}\u0000`;
    });

    work = escapeHtml(work);

    const inlines = [];
    work = work.replace(/`([^`\n]+)`/g, (_m, code) => {
      const idx = inlines.length;
      inlines.push(`<code>${code}</code>`);
      return `\u0000INLINE_${idx}\u0000`;
    });

    work = work.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label, url) => {
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });

    work = work.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    work = work.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
    work = work.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");

    const lines = work.split(/\r?\n/);
    const html = [];
    let inUl = false;
    let inOl = false;
    const closeLists = () => {
      if (inUl) { html.push("</ul>"); inUl = false; }
      if (inOl) { html.push("</ol>"); inOl = false; }
    };

    for (const line of lines) {
      if (/^\u0000BLOCK_\d+\u0000$/.test(line.trim())) {
        closeLists();
        html.push(line.trim());
      } else if (/^#{1,4}\s+/.test(line)) {
        closeLists();
        const lvl = Math.min(4, line.match(/^#+/)[0].length);
        html.push(`<h${lvl + 1}>${line.replace(/^#{1,4}\s+/, "")}</h${lvl + 1}>`);
      } else if (/^&gt;\s?/.test(line)) {
        closeLists();
        html.push(`<blockquote>${line.replace(/^&gt;\s?/, "")}</blockquote>`);
      } else if (/^[-*]\s+/.test(line)) {
        if (inOl) { html.push("</ol>"); inOl = false; }
        if (!inUl) { html.push("<ul>"); inUl = true; }
        html.push(`<li>${line.replace(/^[-*]\s+/, "")}</li>`);
      } else if (/^\d+\.\s+/.test(line)) {
        if (inUl) { html.push("</ul>"); inUl = false; }
        if (!inOl) { html.push("<ol>"); inOl = true; }
        html.push(`<li>${line.replace(/^\d+\.\s+/, "")}</li>`);
      } else if (!line.trim()) {
        closeLists();
      } else {
        closeLists();
        html.push(`<p>${line}</p>`);
      }
    }
    closeLists();

    let out = html.join("");
    out = out.replace(/\u0000INLINE_(\d+)\u0000/g, (_m, i) => inlines[Number(i)] || "");
    out = out.replace(/\u0000BLOCK_(\d+)\u0000/g, (_m, i) => blocks[Number(i)] || "");
    return out || "<p></p>";
  }

  async function apiFetch(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (state.csrf && (opts.method || "GET").toUpperCase() !== "GET") {
      headers["X-CSRF-Token"] = state.csrf;
    }
    const res = await fetch(apiUrl(path), Object.assign({ credentials: "include" }, opts, { headers }));
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try { localStorage.setItem("mwb_theme", theme); } catch (_) {}
  }

  function initTheme() {
    let saved = null;
    try { saved = localStorage.getItem("mwb_theme"); } catch (_) {}
    if (saved === "dark" || saved === "light") {
      applyTheme(saved);
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      applyTheme("dark");
    }
  }

  function fmtTime(epoch) {
    if (!epoch) return "";
    const d = new Date(epoch * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function updateBridgeStatus(online, lastSeen) {
    const dot = $("bridge-dot");
    const txt = $("bridge-status-text");
    dot.className = `dot ${online ? "online" : "offline"}`;
    if (online) {
      txt.textContent = "Muse 桥接在线";
    } else if (lastSeen) {
      txt.textContent = `离线 · 上次 ${fmtTime(lastSeen)}`;
    } else {
      txt.textContent = "等待 Muse 接入";
    }
  }

  function setTyping(active) {
    clearTimeout(state.typingTimer);
    const bar = $("typing-bar");
    if (active) {
      $("typing-label").textContent = `${state.config?.bot_name || "Muse"} 正在输入...`;
      bar.classList.remove("hidden");
      state.typingTimer = setTimeout(() => bar.classList.add("hidden"), 35000);
    } else {
      bar.classList.add("hidden");
    }
  }

  function isReadOnlyActiveSession() {
    const cfg = state.config;
    const sess = state.activeSession;
    if (!cfg || !sess) return true;
    return sess.role !== cfg.role || sess.user_id !== cfg.user_id;
  }

  function updateComposerState() {
    const readOnly = isReadOnlyActiveSession();
    const input = $("message-input");
    const sendBtn = $("send-btn");
    const attachBtn = $("attach-btn");
    const canUpload = !readOnly && (state.config?.role === "owner" || Boolean(state.config?.visitor_allow_uploads));
    input.disabled = readOnly;
    sendBtn.disabled = readOnly;
    attachBtn.classList.toggle("hidden", !canUpload);
    input.placeholder = readOnly
      ? "当前为只读访客会话视图（不可在此发送主人消息）"
      : "给 Muse 发消息（Enter 发送，Shift+Enter 换行）...";
    renderComposerMeta();
  }

  function showAuth(cfg) {
    if (state.sse) { state.sse.close(); state.sse = null; }
    $("auth-screen").classList.remove("hidden");
    $("chat-screen").classList.add("hidden");
    $("auth-title").textContent = cfg.site_title || "Muse Blog Chat";
    $("auth-subtitle").textContent = `连接 ${cfg.bot_name || "Muse"}`;
    const vBtn = $("tab-visitor-btn");
    if (cfg.visitor_enabled) {
      vBtn.classList.remove("hidden");
      $("visitor-invite-wrap").classList.toggle("hidden", !cfg.visitor_invite_required);
    } else {
      vBtn.classList.add("hidden");
    }
  }

  async function enterChat(cfg) {
    state.config = cfg;
    state.csrf = cfg.csrf_token || "";
    document.title = cfg.site_title || "Muse Blog Chat";
    $("sidebar-title").textContent = cfg.bot_name || "Muse";
    $("role-badge").textContent = cfg.role === "owner" ? "Owner" : "Visitor";
    $("new-session-btn").classList.toggle("hidden", cfg.role !== "owner");
    $("show-visitors-wrap").classList.toggle("hidden", cfg.role !== "owner");
    $("admin-btn").classList.toggle("hidden", cfg.role !== "owner");
    updateBridgeStatus(cfg.bridge_online, cfg.bridge_last_seen);

    $("auth-screen").classList.add("hidden");
    $("chat-screen").classList.remove("hidden");

    await loadSessions();
    if (state.sessions.length > 0) {
      await selectSession(state.sessions[0].id);
    }
  }

  async function loadSessions() {
    const inc = $("show-visitors-chk").checked ? "1" : "0";
    const data = await apiFetch(`/api/web/sessions?include_visitors=${inc}`);
    state.sessions = data.sessions || [];
    renderSessions();
  }

  function renderSessions() {
    const list = $("session-list");
    list.innerHTML = "";
    for (const s of state.sessions) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `session-item${s.id === state.activeSessionId ? " active" : ""}`;
      const badge = s.role === "visitor" ? " [访客·只读]" : "";
      btn.innerHTML =
        `<div class="session-item-top"><span>${escapeHtml(s.title || s.id)}${badge}</span>` +
        `<span class="muted tiny">${fmtTime(s.updated_at)}</span></div>` +
        `<div class="session-item-preview">${escapeHtml(s.last_text || "暂无消息")}</div>`;
      btn.addEventListener("click", () => {
        selectSession(s.id);
        $("sidebar").classList.remove("open");
      });
      list.appendChild(btn);
    }
  }

  async function reconcileMessages(sid, gen) {
    if (!sid || gen !== state.selectGen || sid !== state.activeSessionId) return;
    try {
      const data = await apiFetch(
        `/api/web/messages?session_id=${encodeURIComponent(sid)}&after=${state.lastSeq}&limit=100`
      );
      if (gen !== state.selectGen || sid !== state.activeSessionId) return;
      for (const m of data.messages || []) {
        appendMessage(m, true);
      }
    } catch (_) {}
  }

  async function selectSession(sid) {
    if (state.activeSessionId) {
      state.drafts.set(state.activeSessionId, $("message-input").value);
    }
    const gen = ++state.selectGen;
    state.activeSessionId = sid;
    state.activeSession = null;
    state.messages = [];
    state.seenIds.clear();
    state.lastSeq = 0;
    setTyping(false);
    renderSessions();
    $("message-input").value = state.drafts.get(sid) || "";
    updateComposerState();

    const data = await apiFetch(`/api/web/messages?session_id=${encodeURIComponent(sid)}&limit=100`);
    if (gen !== state.selectGen) return;

    const sess = data.session || {};
    state.activeSession = sess;
    $("active-session-title").textContent = sess.title || "对话";
    $("active-session-meta").textContent =
      sess.role === "visitor" && state.config?.role === "owner"
        ? `访客会话（只读）· ${sess.user_id}`
        : `会话 ID: ${sid}`;
    updateComposerState();

    const box = $("messages-container");
    box.innerHTML = "";
    const msgs = data.messages || [];
    if (msgs.length === 0) {
      const welcome = state.config?.welcome_message || "发送一条消息开始和 Muse 聊天。";
      box.innerHTML = `<div class="empty-state"><p>${escapeHtml(welcome)}</p></div>`;
    } else {
      for (const m of msgs) appendMessage(m, false);
      box.scrollTop = box.scrollHeight;
    }
    connectSSE(sid, gen);
  }

  function appendMessage(msg, scroll = true) {
    if (!msg || !msg.message_id || state.seenIds.has(msg.message_id)) return;
    if (msg.session_id && msg.session_id !== state.activeSessionId) {
      loadSessions().catch(() => {});
      return;
    }
    state.seenIds.add(msg.message_id);
    state.messages.push(msg);
    if (typeof msg.seq === "number" && msg.seq > state.lastSeq) {
      state.lastSeq = msg.seq;
    }

    const box = $("messages-container");
    const empty = box.querySelector(".empty-state");
    if (empty) empty.remove();

    const isUser = msg.direction === "inbound";
    const row = document.createElement("div");
    row.className = `msg-row ${isUser ? "user" : "bot"}`;

    let inner = "";
    if (msg.quoted_text) {
      inner += `<div class="msg-quote">引用：${escapeHtml(msg.quoted_text)}</div>`;
    }
    if (msg.page_context && msg.page_context.title) {
      const pUrl = msg.page_context.url || "";
      const safeLink = /^https?:\/\//.test(pUrl)
        ? `<a href="${escapeHtml(pUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(msg.page_context.title)}</a>`
        : escapeHtml(msg.page_context.title);
      inner += `<div class="msg-page-ctx">📄 来自文章：${safeLink}</div>`;
    }
    if (msg.media) {
      const mUrl = apiUrl(msg.media.download_path);
      if (msg.kind === "image" || /^image\/(png|jpeg|gif|webp|avif)$/.test(msg.media.content_type || "")) {
        inner += `<img class="msg-media-img" src="${escapeHtml(mUrl)}" alt="${escapeHtml(msg.media.filename)}" />`;
      } else {
        inner += `<a class="msg-media-file" href="${escapeHtml(mUrl)}" target="_blank" rel="noopener noreferrer">📎 ${escapeHtml(msg.media.filename)} (${Math.max(1, Math.round((msg.media.size_bytes || 0) / 1024))} KB)</a>`;
      }
    }
    if (msg.text) {
      inner += `<div class="msg-body">${isUser ? `<p>${escapeHtml(msg.text).replace(/\n/g, "<br/>")}</p>` : renderMarkdown(msg.text)}</div>`;
    }

    const canQuote = !isReadOnlyActiveSession();
    row.innerHTML =
      `<div class="msg-bubble">${inner}</div>` +
      `<div class="msg-meta"><span>${fmtTime(msg.created_at)}</span>` +
      (canQuote ? `<button type="button" class="quote-trigger">引用</button>` : "") +
      `</div>`;

    const qBtn = row.querySelector(".quote-trigger");
    if (qBtn) {
      qBtn.addEventListener("click", () => {
        if (!state.activeSessionId || isReadOnlyActiveSession()) return;
        state.replyToBySession.set(state.activeSessionId, {
          id: msg.message_id,
          preview: (msg.text || (msg.media ? `[${msg.media.filename}]` : "")).slice(0, 60),
        });
        renderComposerMeta();
        $("message-input").focus();
      });
    }

    const img = row.querySelector(".msg-media-img");
    if (img) {
      img.addEventListener("click", () => {
        $("lightbox-img").src = img.src;
        $("lightbox").classList.remove("hidden");
      });
    }

    row.querySelectorAll(".code-copy-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const code = btn.parentElement.querySelector("code")?.textContent || "";
        navigator.clipboard?.writeText(code).then(() => {
          btn.textContent = "已复制";
          setTimeout(() => (btn.textContent = "复制"), 1500);
        });
      });
    });

    box.appendChild(row);
    if (scroll) box.scrollTop = box.scrollHeight;
  }

  function renderComposerMeta() {
    const sid = state.activeSessionId;
    const replyTo = sid ? state.replyToBySession.get(sid) : null;
    const pendingMedia = sid ? state.pendingMediaBySession.get(sid) : null;
    const meta = $("composer-meta");
    const qp = $("quote-preview");
    const ap = $("attachment-preview");
    if (replyTo && !isReadOnlyActiveSession()) {
      $("quote-preview-text").textContent = `引用：${replyTo.preview}`;
      qp.classList.remove("hidden");
    } else {
      qp.classList.add("hidden");
    }
    if (pendingMedia && !isReadOnlyActiveSession()) {
      $("attachment-preview-text").textContent = `附件：${pendingMedia.filename}`;
      ap.classList.remove("hidden");
    } else {
      ap.classList.add("hidden");
    }
    meta.classList.toggle("hidden", isReadOnlyActiveSession() || (!replyTo && !pendingMedia));
  }

  function connectSSE(sid, gen) {
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    const url = apiUrl(`/api/web/events?session_id=${encodeURIComponent(sid)}`);
    const es = new EventSource(url, { withCredentials: true });
    es.addEventListener("open", () => {
      reconcileMessages(sid, gen);
    });
    es.addEventListener("resync", () => {
      reconcileMessages(sid, gen);
    });
    es.addEventListener("message", (ev) => {
      if (gen !== state.selectGen) return;
      try {
        const msg = JSON.parse(ev.data);
        if (msg.direction === "outbound") setTyping(false);
        appendMessage(msg, true);
      } catch (_) {}
    });
    es.addEventListener("typing", (ev) => {
      if (gen !== state.selectGen) return;
      try {
        const data = JSON.parse(ev.data);
        if (!data.session_id || data.session_id === state.activeSessionId) {
          setTyping(data.status === "start");
        }
      } catch (_) {}
    });
    es.addEventListener("bridge_status", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        updateBridgeStatus(Boolean(data.online), data.bridge_last_seen);
      } catch (_) {}
    });
    es.addEventListener("auth_expired", () => {
      es.close();
      bootstrap().catch(() => {});
    });
    state.sse = es;
  }

  async function uploadFile(file) {
    if (!file || !state.activeSessionId || isReadOnlyActiveSession()) return;
    const sid = state.activeSessionId;
    const headers = {
      "Content-Type": file.type || "application/octet-stream",
      "X-Filename": encodeURIComponent(file.name || "file.bin"),
      "X-Session-Id": sid,
    };
    const data = await apiFetch("/api/web/media/upload", {
      method: "POST",
      headers,
      body: file,
    });
    state.pendingMediaBySession.set(sid, data);
    renderComposerMeta();
  }

  async function openAdminModal() {
    $("admin-modal").classList.remove("hidden");
    const serverOrigin = `${window.location.origin}${BASE}`;
    $("embed-snippet").textContent =
      `<script src="${serverOrigin}/widget.js" data-server="${serverOrigin}" defer></script>`;
    const stats = await apiFetch("/api/web/admin/status");
    $("admin-stats").innerHTML =
      `<div class="stat-box"><div class="muted tiny">桥接状态</div><strong>${stats.bridge_online ? "在线" : "离线"}</strong></div>` +
      `<div class="stat-box"><div class="muted tiny">已提交游标</div><strong>${stats.bridge_cursor}</strong></div>` +
      `<div class="stat-box"><div class="muted tiny">待拉取消息</div><strong>${stats.pending_inbound}</strong></div>` +
      `<div class="stat-box"><div class="muted tiny">总消息数</div><strong>${stats.messages}</strong></div>`;
    $("set-visitor-enabled").checked = Boolean(stats.visitor_enabled);
    $("set-invite-code").value = stats.visitor_invite_code || "";
    $("set-bot-name").value = stats.bot_name || "Muse";
    $("set-welcome").value = stats.welcome_message || "";
    $("settings-saved-msg").textContent = "";
  }

  function bindEvents() {
    $("theme-btn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyTheme(cur);
    });
    $("menu-btn").addEventListener("click", () => $("sidebar").classList.add("open"));
    $("close-sidebar-btn").addEventListener("click", () => $("sidebar").classList.remove("open"));
    $("lightbox").addEventListener("click", () => $("lightbox").classList.add("hidden"));

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const isOwner = btn.dataset.tab === "owner";
        $("owner-login-form").classList.toggle("hidden", !isOwner);
        $("visitor-login-form").classList.toggle("hidden", isOwner);
        $("auth-error").classList.add("hidden");
      });
    });

    $("owner-login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("auth-error").classList.add("hidden");
      try {
        await apiFetch("/api/web/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: $("owner-password").value }),
        });
        $("owner-password").value = "";
        await bootstrap();
      } catch (err) {
        $("auth-error").textContent = err.message === "invalid_password" ? "密码错误，请重试。" : `登录失败：${err.message}`;
        $("auth-error").classList.remove("hidden");
      }
    });

    $("visitor-login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("auth-error").classList.add("hidden");
      try {
        await apiFetch("/api/web/visitor/session", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            nickname: $("visitor-nickname").value.trim(),
            invite_code: $("visitor-invite").value.trim(),
          }),
        });
        await bootstrap();
      } catch (err) {
        $("auth-error").textContent = err.message === "invalid_invite_code" ? "邀请码不正确。" : `无法进入：${err.message}`;
        $("auth-error").classList.remove("hidden");
      }
    });

    $("logout-btn").addEventListener("click", async () => {
      if (state.sse) { state.sse.close(); state.sse = null; }
      await apiFetch("/api/web/logout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      }).catch(() => {});
      await bootstrap();
    });

    $("new-session-btn").addEventListener("click", async () => {
      const title = `对话 ${new Date().toLocaleDateString()} ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
      const data = await apiFetch("/api/web/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title }),
      });
      await loadSessions();
      if (data.session) await selectSession(data.session.id);
    });

    $("show-visitors-chk").addEventListener("change", () => loadSessions().catch(() => {}));
    $("clear-quote-btn").addEventListener("click", () => {
      if (state.activeSessionId) state.replyToBySession.delete(state.activeSessionId);
      renderComposerMeta();
    });
    $("clear-attachment-btn").addEventListener("click", () => {
      if (state.activeSessionId) state.pendingMediaBySession.delete(state.activeSessionId);
      renderComposerMeta();
    });

    $("attach-btn").addEventListener("click", () => $("file-input").click());
    $("file-input").addEventListener("change", async (e) => {
      const f = e.target.files?.[0];
      e.target.value = "";
      if (f) {
        try { await uploadFile(f); } catch (err) { alert(`上传失败：${err.message}`); }
      }
    });

    const input = $("message-input");
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        $("composer-form").requestSubmit();
      }
    });
    input.addEventListener("paste", async (e) => {
      if (isReadOnlyActiveSession()) return;
      const item = Array.from(e.clipboardData?.items || []).find((i) => i.kind === "file");
      if (item) {
        const f = item.getAsFile();
        if (f) {
          e.preventDefault();
          try { await uploadFile(f); } catch (err) { alert(`粘贴上传失败：${err.message}`); }
        }
      }
    });

    $("composer-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (isReadOnlyActiveSession()) return;
      const sid = state.activeSessionId;
      const text = input.value.trim();
      const pendingMedia = sid ? state.pendingMediaBySession.get(sid) : null;
      const replyTo = sid ? state.replyToBySession.get(sid) : null;
      if ((!text && !pendingMedia) || !sid) return;
      const sendBtn = $("send-btn");
      sendBtn.disabled = true;
      try {
        const payload = {
          session_id: sid,
          text,
          reply_to_id: replyTo ? replyTo.id : null,
          media_id: pendingMedia ? pendingMedia.media_id : null,
        };
        const data = await apiFetch("/api/web/messages", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        input.value = "";
        state.drafts.delete(sid);
        state.replyToBySession.delete(sid);
        state.pendingMediaBySession.delete(sid);
        renderComposerMeta();
        if (data.message) appendMessage(data.message, true);
      } catch (err) {
        alert(`发送失败：${err.message}`);
      } finally {
        sendBtn.disabled = isReadOnlyActiveSession();
        if (!sendBtn.disabled) input.focus();
      }
    });

    $("admin-btn").addEventListener("click", () => openAdminModal().catch((err) => alert(err.message)));
    $("close-admin-btn").addEventListener("click", () => $("admin-modal").classList.add("hidden"));
    $("admin-modal").addEventListener("click", (e) => {
      if (e.target === $("admin-modal")) $("admin-modal").classList.add("hidden");
    });

    $("gen-pair-btn").addEventListener("click", async () => {
      const data = await apiFetch("/api/web/admin/pair-code", { method: "POST" });
      const serverOrigin = `${window.location.origin}${BASE}`;
      const box = $("pair-output");
      box.textContent =
        `配对码（10 分钟内有效，单次使用）：${data.pair_code}\n\n` +
        `Muse 端执行：\npython3 bridge.py pair ${serverOrigin} ${data.pair_code}`;
      box.classList.remove("hidden");
    });

    $("copy-embed-btn").addEventListener("click", () => {
      navigator.clipboard?.writeText($("embed-snippet").textContent || "").then(() => {
        $("copy-embed-btn").textContent = "已复制！";
        setTimeout(() => ($("copy-embed-btn").textContent = "复制嵌入代码"), 1500);
      });
    });

    $("admin-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      await apiFetch("/api/web/admin/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          visitor_enabled: $("set-visitor-enabled").checked,
          visitor_invite_code: $("set-invite-code").value.trim(),
          bot_name: $("set-bot-name").value.trim(),
          welcome_message: $("set-welcome").value.trim(),
        }),
      });
      $("settings-saved-msg").textContent = "已保存";
      const cfg = await apiFetch("/api/web/config");
      state.config = cfg;
      $("sidebar-title").textContent = cfg.bot_name || "Muse";
    });
  }

  async function bootstrap() {
    const cfg = await apiFetch("/api/web/config");
    state.config = cfg;
    if (cfg.authenticated) {
      await enterChat(cfg);
    } else {
      showAuth(cfg);
    }
  }

  initTheme();
  bindEvents();
  bootstrap().catch((err) => {
    document.body.innerHTML = `<div style="padding:32px;font-family:sans-serif">无法加载配置：${escapeHtml(err.message)}</div>`;
  });
})();
