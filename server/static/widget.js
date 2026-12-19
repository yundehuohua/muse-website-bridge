/* muse-website-bridge embeddable Shadow-DOM floating blog widget.
 * Usage on any blog (Hexo / Hugo / WordPress / Halo / Astro / Typecho / HTML):
 *   <script src="https://muse.example.com/widget.js" defer></script>
 * Optional attributes:
 *   data-server="https://muse.example.com"  (or https://blog.example.com/muse)
 *   data-title="Muse"
 *   data-position="right" | "left"
 */
(() => {
  "use strict";
  if (window.__MUSE_WIDGET_LOADED__) return;
  window.__MUSE_WIDGET_LOADED__ = true;

  const scriptEl = document.currentScript;
  const defaultBase = __MUSE_BASE_PATH_JSON__;
  let serverBase = (scriptEl && scriptEl.getAttribute("data-server")) || "";
  if (!serverBase && scriptEl && scriptEl.src) {
    try {
      const u = new URL(scriptEl.src, window.location.href);
      const p = u.pathname.replace(/\/widget\.js$/, "");
      serverBase = `${u.origin}${p}`;
    } catch (_) {
      serverBase = defaultBase || "";
    }
  }
  serverBase = serverBase.replace(/\/+$/, "");
  const titleOverride = (scriptEl && scriptEl.getAttribute("data-title")) || "";
  const position = (scriptEl && scriptEl.getAttribute("data-position")) === "left" ? "left" : "right";
  const STORE_KEY = `mwb_visitor_tok:${serverBase}`;

  const state = {
    open: false,
    config: null,
    visitorToken: "",
    csrf: "",
    sessionId: null,
    seenIds: new Set(),
    lastSeq: 0,
    unread: 0,
    includePageCtx: true,
    includeSelection: false,
    sse: null,
    sseReconnectTimer: null,
    typingTimer: null,
  };

  try {
    state.visitorToken = sessionStorage.getItem(STORE_KEY) || "";
  } catch (_) {}

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function simpleMd(raw) {
    let s = escapeHtml(raw || "");
    s = s.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>'
    );
    return s.replace(/\r?\n/g, "<br/>");
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (state.visitorToken) headers["X-Web-Session"] = state.visitorToken;
    if (state.csrf && (opts.method || "GET").toUpperCase() !== "GET") {
      headers["X-CSRF-Token"] = state.csrf;
    }
    const res = await fetch(
      `${serverBase}${path}`,
      Object.assign({ credentials: "include" }, opts, { headers })
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  // Mount Shadow DOM
  const host = document.createElement("div");
  host.id = "muse-website-bridge-widget";
  const shadow = host.attachShadow({ mode: "open" });

  const sideCss = position === "left" ? "left: 20px;" : "right: 20px;";
  shadow.innerHTML = `
    <style>
      :host { all: initial; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; }
      * { box-sizing: border-box; }
      .fab {
        position: fixed; bottom: 20px; ${sideCss} z-index: 2147483000;
        width: 54px; height: 54px; border-radius: 50%; border: none; cursor: pointer;
        background: linear-gradient(135deg, #2563eb, #7c3aed); color: #fff;
        box-shadow: 0 10px 28px rgba(37, 99, 235, 0.35);
        font-size: 20px; font-weight: 700; display: flex; align-items: center; justify-content: center;
      }
      .badge {
        position: absolute; top: -4px; right: -4px; min-width: 20px; height: 20px;
        padding: 0 5px; border-radius: 999px; background: #ef4444; color: #fff;
        font-size: 11px; font-weight: 700; display: none; align-items: center; justify-content: center;
      }
      .badge.show { display: flex; }
      .panel {
        position: fixed; bottom: 86px; ${sideCss} z-index: 2147483000;
        width: 370px; max-width: calc(100vw - 24px); height: 540px; max-height: calc(100vh - 110px);
        background: #ffffff; color: #141923; border: 1px solid #dfe5ee;
        border-radius: 16px; box-shadow: 0 18px 48px rgba(15, 23, 42, 0.18);
        display: none; flex-direction: column; overflow: hidden;
      }
      .panel.open { display: flex; }
      .hdr {
        padding: 12px 14px; background: linear-gradient(135deg, #2563eb, #4f46e5); color: #fff;
        display: flex; align-items: center; justify-content: space-between;
      }
      .hdr-title { font-weight: 700; font-size: 15px; }
      .hdr-sub { font-size: 11px; opacity: 0.9; }
      .hdr-actions { display: flex; gap: 6px; }
      .hdr-btn {
        border: none; background: rgba(255,255,255,0.18); color: #fff; border-radius: 8px;
        padding: 4px 8px; font-size: 12px; cursor: pointer;
      }
      .body { flex: 1; overflow-y: auto; padding: 12px; background: #f5f7fb; display: flex; flex-direction: column; gap: 10px; }
      .auth { padding: 16px; display: flex; flex-direction: column; gap: 10px; }
      .auth input { padding: 9px 10px; border: 1px solid #d5dce6; border-radius: 8px; font: inherit; font-size: 13px; }
      .auth button { padding: 9px 12px; border: none; border-radius: 8px; background: #2563eb; color: #fff; font-weight: 600; cursor: pointer; }
      .auth .alt { background: #eef2f7; color: #141923; }
      .err { color: #dc2626; font-size: 12px; }
      .msg { max-width: 85%; padding: 9px 12px; border-radius: 12px; font-size: 13.5px; line-height: 1.5; word-break: break-word; }
      .msg.u { align-self: flex-end; background: #2563eb; color: #fff; border-bottom-right-radius: 3px; }
      .msg.b { align-self: flex-start; background: #fff; color: #141923; border: 1px solid #e2e8f0; border-bottom-left-radius: 3px; }
      .msg code { background: rgba(127,127,127,0.16); padding: 1px 4px; border-radius: 4px; font-family: monospace; }
      .msg a { color: inherit; text-decoration: underline; }
      .typing { padding: 4px 12px; font-size: 11.5px; color: #64748b; background: #f5f7fb; display: none; }
      .typing.show { display: block; }
      .ctx-bar {
        padding: 5px 10px; background: #fff; border-top: 1px solid #e2e8f0;
        font-size: 11.5px; color: #475569; display: flex; flex-direction: column; gap: 4px;
      }
      .ctx-row { display: flex; align-items: center; gap: 6px; }
      .ctx-row span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      .composer {
        display: flex; gap: 6px; padding: 8px 10px; background: #fff; border-top: 1px solid #e2e8f0;
      }
      .composer input {
        flex: 1; padding: 8px 10px; border: 1px solid #d5dce6; border-radius: 8px; font: inherit; font-size: 13px;
      }
      .composer button {
        border: none; border-radius: 8px; background: #2563eb; color: #fff; padding: 0 14px; font-weight: 600; cursor: pointer;
      }
      .hidden { display: none !important; }
    </style>
    <button class="fab" id="fab" aria-label="打开 Muse 对话">
      <span>M</span>
      <span class="badge" id="badge">0</span>
    </button>
    <div class="panel" id="panel">
      <div class="hdr">
        <div>
          <div class="hdr-title" id="w-title">Muse</div>
          <div class="hdr-sub" id="w-sub">正在连接...</div>
        </div>
        <div class="hdr-actions">
          <button class="hdr-btn" id="w-full" title="打开独立聊天页">↗</button>
          <button class="hdr-btn" id="w-close">✕</button>
        </div>
      </div>
      <div class="auth hidden" id="w-auth">
        <div id="w-owner-same" class="hidden" style="display:flex;flex-direction:column;gap:8px">
          <div style="font-size:13px;color:#475569">登录主人账号与你的 Muse 对话</div>
          <input type="password" id="w-pwd" placeholder="输入 OWNER_PASSWORD" />
          <button id="w-login">主人登录</button>
        </div>
        <div id="w-owner-cross" class="hidden" style="display:flex;flex-direction:column;gap:8px">
          <div style="font-size:13px;color:#475569">为保障隐私，主人私聊需在独立域打开：</div>
          <button id="w-open-owner">在新窗口打开主人私聊 ↗</button>
        </div>
        <div id="w-v-wrap" class="hidden" style="display:flex;flex-direction:column;gap:8px;margin-top:6px;padding-top:10px;border-top:1px solid #e2e8f0">
          <input type="text" id="w-vnick" placeholder="访客昵称（可选）" />
          <input type="text" id="w-vinv" class="hidden" placeholder="访客邀请码" />
          <button class="alt" id="w-vstart">以访客身份提问</button>
        </div>
        <div class="err hidden" id="w-err"></div>
      </div>
      <div class="body hidden" id="w-body"></div>
      <div class="typing" id="w-typing">Muse 正在输入...</div>
      <div class="ctx-bar hidden" id="w-ctx-bar">
        <label class="ctx-row">
          <input type="checkbox" id="w-ctx-chk" checked />
          <span id="w-ctx-label">附带当前页面标题与路径</span>
        </label>
        <label class="ctx-row">
          <input type="checkbox" id="w-sel-chk" />
          <span>同时附带页面划选文字</span>
        </label>
      </div>
      <form class="composer hidden" id="w-form">
        <input type="text" id="w-input" placeholder="问点什么..." autocomplete="off" />
        <button type="submit">发送</button>
      </form>
    </div>
  `;

  const el = (id) => shadow.getElementById(id);

  function updateBadge() {
    const b = el("badge");
    if (state.unread > 0 && !state.open) {
      b.textContent = String(state.unread > 99 ? "99+" : state.unread);
      b.classList.add("show");
    } else {
      b.classList.remove("show");
    }
  }

  function addMsg(m) {
    if (!m || !m.message_id || state.seenIds.has(m.message_id)) return;
    if (state.sessionId && m.session_id && m.session_id !== state.sessionId) return;
    state.seenIds.add(m.message_id);
    if (typeof m.seq === "number" && m.seq > state.lastSeq) {
      state.lastSeq = m.seq;
    }
    const body = el("w-body");
    const div = document.createElement("div");
    div.className = `msg ${m.direction === "inbound" ? "u" : "b"}`;
    div.innerHTML = simpleMd(m.text || (m.media ? `[附件: ${m.media.filename}]` : ""));
    body.appendChild(div);
    body.scrollTop = body.scrollHeight;
    if (m.direction === "outbound" && !state.open) {
      state.unread += 1;
      updateBadge();
    }
  }

  async function reconcileMissed() {
    if (!state.sessionId) return;
    try {
      const mData = await api(
        `/api/web/messages?session_id=${encodeURIComponent(state.sessionId)}&after=${state.lastSeq}&limit=50`
      );
      (mData.messages || []).forEach(addMsg);
    } catch (_) {}
  }

  async function connectSse() {
    clearTimeout(state.sseReconnectTimer);
    if (state.sse) { state.sse.close(); state.sse = null; }
    if (!state.sessionId) return;
    let url = `${serverBase}/api/web/events?session_id=${encodeURIComponent(state.sessionId)}`;
    if (state.visitorToken) {
      // Request a short-lived, single-use SSE ticket instead of putting session credentials in URLs
      const tk = await api("/api/web/sse-ticket", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: state.sessionId }),
      });
      url += `&ticket=${encodeURIComponent(tk.ticket)}`;
    }
    const es = new EventSource(url, { withCredentials: true });
    es.addEventListener("open", () => {
      reconcileMissed();
    });
    es.addEventListener("resync", () => {
      reconcileMissed();
    });
    es.addEventListener("message", (ev) => {
      try {
        const m = JSON.parse(ev.data);
        if (m.direction === "outbound") el("w-typing").classList.remove("show");
        addMsg(m);
      } catch (_) {}
    });
    es.addEventListener("typing", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        clearTimeout(state.typingTimer);
        if (d.status === "start") {
          el("w-typing").classList.add("show");
          state.typingTimer = setTimeout(() => el("w-typing").classList.remove("show"), 35000);
        } else {
          el("w-typing").classList.remove("show");
        }
      } catch (_) {}
    });
    es.addEventListener("bridge_status", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        el("w-sub").textContent = d.online ? "在线 · 已连接 Muse" : "离线 · 等待 Muse 上线";
      } catch (_) {}
    });
    es.addEventListener("auth_expired", () => {
      es.close();
      state.visitorToken = "";
      try { sessionStorage.removeItem(STORE_KEY); } catch (_) {}
      init().catch(() => {});
    });
    es.addEventListener("error", () => {
      if (state.visitorToken) {
        // Tickets are single-use, so obtain a fresh ticket before reconnecting
        es.close();
        state.sse = null;
        state.sseReconnectTimer = setTimeout(() => connectSse().catch(() => {}), 3000);
      }
    });
    state.sse = es;
  }

  async function enterChat(cfg) {
    state.csrf = cfg.csrf_token || "";
    el("w-auth").classList.add("hidden");
    el("w-body").classList.remove("hidden");
    el("w-ctx-bar").classList.remove("hidden");
    el("w-form").classList.remove("hidden");
    el("w-ctx-label").textContent = `附带当前页：${(document.title || location.pathname).slice(0, 28)}`;

    const sData = await api("/api/web/sessions");
    const sessions = sData.sessions || [];
    if (sessions.length > 0) {
      state.sessionId = sessions[0].id;
      const mData = await api(`/api/web/messages?session_id=${encodeURIComponent(state.sessionId)}&limit=50`);
      el("w-body").innerHTML = "";
      state.seenIds.clear();
      state.lastSeq = 0;
      const msgs = mData.messages || [];
      if (msgs.length === 0 && cfg.welcome_message) {
        addMsg({ message_id: "_welcome", direction: "outbound", text: cfg.welcome_message });
      } else {
        msgs.forEach(addMsg);
      }
      await connectSse();
    }
  }

  async function init() {
    try {
      const cfg = await api("/api/web/config");
      state.config = cfg;
      el("w-title").textContent = titleOverride || cfg.bot_name || "Muse";
      el("w-sub").textContent = cfg.bridge_online ? "在线 · 已连接 Muse" : "离线 · 等待 Muse 上线";
      if (cfg.authenticated) {
        await enterChat(cfg);
      } else {
        el("w-auth").classList.remove("hidden");
        el("w-owner-same").classList.toggle("hidden", !cfg.same_origin);
        el("w-owner-cross").classList.toggle("hidden", Boolean(cfg.same_origin));
        el("w-v-wrap").classList.toggle("hidden", !cfg.visitor_enabled);
        el("w-vinv").classList.toggle("hidden", !cfg.visitor_invite_required);
      }
    } catch (_) {
      el("w-sub").textContent = "无法连接到 Muse 服务";
    }
  }

  el("fab").addEventListener("click", () => {
    state.open = !state.open;
    el("panel").classList.toggle("open", state.open);
    if (state.open) {
      state.unread = 0;
      updateBadge();
      if (!state.config) init();
    }
  });
  el("w-close").addEventListener("click", () => {
    state.open = false;
    el("panel").classList.remove("open");
  });
  const openStandalone = () => window.open(serverBase || "/", "_blank", "noopener,noreferrer");
  el("w-full").addEventListener("click", openStandalone);
  el("w-open-owner").addEventListener("click", openStandalone);
  el("w-ctx-chk").addEventListener("change", (e) => {
    state.includePageCtx = Boolean(e.target.checked);
  });
  el("w-sel-chk").addEventListener("change", (e) => {
    state.includeSelection = Boolean(e.target.checked);
  });

  el("w-login").addEventListener("click", async () => {
    el("w-err").classList.add("hidden");
    try {
      await api("/api/web/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: el("w-pwd").value }),
      });
      el("w-pwd").value = "";
      await init();
    } catch (err) {
      el("w-err").textContent = err.message === "invalid_password" ? "密码错误" : err.message;
      el("w-err").classList.remove("hidden");
    }
  });

  el("w-vstart").addEventListener("click", async () => {
    el("w-err").classList.add("hidden");
    try {
      const data = await api("/api/web/visitor/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          nickname: el("w-vnick").value.trim(),
          invite_code: el("w-vinv").value.trim(),
        }),
      });
      if (data.web_session_token) {
        state.visitorToken = data.web_session_token;
        try { sessionStorage.setItem(STORE_KEY, state.visitorToken); } catch (_) {}
      }
      await init();
    } catch (err) {
      el("w-err").textContent = err.message;
      el("w-err").classList.remove("hidden");
    }
  });

  el("w-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const inp = el("w-input");
    const text = inp.value.trim();
    if (!text || !state.sessionId) return;
    let pageCtx = null;
    if (state.includePageCtx) {
      const cleanUrl = `${window.location.origin}${window.location.pathname}`;
      const sel = state.includeSelection && window.getSelection
        ? String(window.getSelection()).trim().slice(0, 300)
        : "";
      pageCtx = {
        url: cleanUrl,
        title: document.title || "",
        excerpt: sel,
      };
    }
    inp.value = "";
    try {
      const data = await api("/api/web/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: state.sessionId, text, page_context: pageCtx }),
      });
      if (data.message) addMsg(data.message);
    } catch (err) {
      inp.value = text;
      alert(`发送失败：${err.message}`);
    }
  });

  const mount = () => {
    document.body.appendChild(host);
    init().catch(() => {});
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();
