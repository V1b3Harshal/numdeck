(() => {
  "use strict";

  const state = {
    page: 1,
    perPage: 50,
    total: 0,
    lastPage: 1,
    items: [],
    selectedId: null,
    selectedNumber: null,
    messages: [],
    messagesLoading: false,
    messageTimer: null,
    stats: null,
    numbersSeq: 0,
    refreshDebounce: null,
    eventSource: null,
    connected: false,
    recent: [],
  };

  const $ = (id) => document.getElementById(id);
  const grid = $("grid");
  const modalBackdrop = $("modalBackdrop");
  const modalBody = $("modalBody");

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }

  function fmtNum(value) {
    const n = Number(value || 0);
    return Number.isFinite(n) ? n.toLocaleString() : "0";
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString([], {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
  }

  function fmtRelative(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    const diff = Math.max(0, Date.now() - d.getTime());
    const mins = Math.floor(diff / 60000);
    if (mins < 1) return "just now";
    if (mins < 60) return `${mins}m ago`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    return `${days}d ago`;
  }

  function truncate(text, length) {
    const s = String(text ?? "").replace(/\s+/g, " ").trim();
    return s.length > length ? s.slice(0, length - 1) + "…" : s;
  }

  function flagUrl(flag) {
    let base = String(flag || "").toLowerCase().replace(/\.(png|jpg|jpeg|webp)$/i, "").trim();
    const aliases = { uk: "gb", en: "gb", el: "gr" };
    base = aliases[base] || base;
    if (!/^[a-z]{2}$/.test(base)) return "";
    return `https://flagcdn.com/w40/${base}.png`;
  }

  function flagImg(flag, extraClass = "") {
    const url = flagUrl(flag);
    if (!url) return "";
    return `<img class="flag ${extraClass}" src="${esc(url)}" alt="" loading="lazy" onerror="this.classList.add('broken')">`;
  }

  function copyIcon() {
    return `<svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>`;
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { Accept: "application/json", ...(options.headers || {}) },
      ...options,
    });
    let data = null;
    try {
      data = await res.json();
    } catch (_) {
      data = null;
    }
    if (!res.ok) {
      const message = (data && data.error) || `HTTP ${res.status}`;
      throw new Error(message);
    }
    return data;
  }

  // ---------- toasts ----------

  function toast({ title, body, watch = false, numberId = null }) {
    const wrap = $("toasts");
    const el = document.createElement("div");
    el.className = "toast" + (watch ? " watch" : "");
    el.innerHTML = `<div class="t-title">${esc(title)}</div>` +
      (body ? `<div class="t-body">${esc(body)}</div>` : "");
    if (numberId) {
      el.addEventListener("click", () => {
        openNumber(Number(numberId));
        el.remove();
      });
    }
    wrap.appendChild(el);
    while (wrap.children.length > 5) wrap.firstElementChild.remove();
    setTimeout(() => el.remove(), watch ? 10000 : 4500);
  }

  function flashCopied(el) {
    if (!el || !el.classList) return;
    el.classList.add("copied");
    clearTimeout(el._copyTimer);
    el._copyTimer = setTimeout(() => el.classList.remove("copied"), 1100);
  }

  async function copyText(text, label = "Copied", triggerEl = null) {
    const value = String(text ?? "");
    if (!value) return;
    let ok = false;
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(value);
        ok = true;
      } catch (_) {
        ok = false;
      }
    }
    if (!ok) {
      try {
        const area = document.createElement("textarea");
        area.value = value;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.top = "-1000px";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.focus();
        area.select();
        area.setSelectionRange(0, value.length);
        ok = document.execCommand("copy");
        area.remove();
      } catch (_) {
        ok = false;
      }
    }
    if (ok) {
      flashCopied(triggerEl);
      toast({ title: label, body: truncate(value, 80) });
    } else {
      toast({ title: "Copy failed", body: "Clipboard not available" });
    }
  }

  function handleCopyClick(event) {
    const target = event.target instanceof Element ? event.target : event.target?.parentElement;
    if (!target) return false;
    const numBtn = target.closest("[data-copy-number]");
    if (numBtn) {
      event.stopPropagation();
      copyText(numBtn.dataset.copyNumber, "Number copied", numBtn);
      return true;
    }
    const codeBtn = target.closest("[data-copy-code]");
    if (codeBtn) {
      event.stopPropagation();
      copyText(codeBtn.dataset.copyCode, "Code copied", codeBtn);
      return true;
    }
    const msgBtn = target.closest("[data-copy-msg]");
    if (msgBtn) {
      event.stopPropagation();
      const msg = state.messages[Number(msgBtn.dataset.copyMsg)];
      if (msg) copyText(msg.body || "", "SMS copied", msgBtn);
      return true;
    }
    const recentBtn = target.closest("[data-copy-recent]");
    if (recentBtn) {
      event.stopPropagation();
      const m = state.recent[Number(recentBtn.dataset.copyRecent)];
      if (m) copyText(m.body || "", "SMS copied", recentBtn);
      return true;
    }
    const smsBtn = target.closest("[data-copy-sms]");
    if (smsBtn) {
      event.stopPropagation();
      const n = itemById(Number(smsBtn.dataset.copySms));
      if (n && n.last_message_body) copyText(n.last_message_body, "SMS copied", smsBtn);
      return true;
    }
    return false;
  }

  // ---------- countries & filters ----------

  async function loadCountries() {
    try {
      const data = await api("/api/countries");
      const select = $("country");
      const current = select.value;
      const options = ['<option value="">All countries</option>'];
      for (const c of data.countries || []) {
        const value = `${c.code}|${c.name}`;
        const count = c.active_count > 0 ? c.active_count : c.public_numbers_count;
        const hot = c.trending ? "★ " : "";
        options.push(
          `<option value="${esc(value)}">${hot}${esc(c.name)} (${esc(c.code)}) · ${fmtNum(count)}</option>`
        );
      }
      select.innerHTML = options.join("");
      if ([...select.options].some((o) => o.value === current)) select.value = current;
    } catch (err) {
      console.error("countries", err);
    }
  }

  function filterParams(includePage = true) {
    const params = new URLSearchParams();
    const country = $("country").value;
    if (country) {
      const idx = country.indexOf("|");
      if (idx > 0) {
        params.set("country_code", country.slice(0, idx));
        params.set("country_name", country.slice(idx + 1));
      }
    }
    const q = $("q").value.trim();
    if (q) params.set("q", q);
    params.set("sort", $("sort").value);
    params.set("status", $("status").value);
    if ($("onlySms").checked) params.set("only_with_sms", "1");
    if ($("onlyNew").checked) params.set("only_new", "1");
    if ($("onlyCode").checked) params.set("only_code", "1");
    if ($("watchedOnly").checked) params.set("watched_only", "1");
    if (includePage) {
      params.set("page", state.page);
      params.set("per_page", state.perPage);
    }
    return params;
  }

  // ---------- stats ----------

  async function loadStats() {
    try {
      const s = await api("/api/stats");
      state.stats = s;
      $("statNumbers").textContent = fmtNum(s.numbers);
      $("statNumbersSub").textContent = `${fmtNum(s.active_numbers)} active · ${fmtNum(s.messages_synced_numbers)} synced`;
      $("statMessages").textContent = fmtNum(s.messages);
      $("statMessagesSub").textContent = `${fmtNum(s.messages_24h)} in 24h · ${fmtNum(s.codes)} codes`;
      $("statCountries").textContent = fmtNum(s.countries);
      const top = (s.top_countries && s.top_countries[0]) ? s.top_countries[0].country_name : "—";
      $("statCountriesSub").textContent = `top: ${top}`;
      $("statAdded").textContent = fmtNum(s.added_24h);
      $("statAddedSub").textContent = `${fmtNum(s.new_flagged)} flagged new`;
      $("statSms24").textContent = fmtNum(s.messages_24h);
      $("statSms24Sub").textContent = `synced ${fmtRelative(s.last_message_fetch)}`;
      $("statWatch").textContent = fmtNum(s.watched);
      const unread = Number(s.unread || 0);
      $("statWatchSub").textContent = unread > 0 ? `${unread} unread SMS` : "no unread";
      $("watchStat").classList.toggle("has-unread", unread > 0);

      const chips = [];
      chips.push(`<span class="chip">Numbers <b>${fmtNum(s.numbers)}</b></span>`);
      chips.push(`<span class="chip">Active <b>${fmtNum(s.active_numbers)}</b></span>`);
      chips.push(`<span class="chip">SMS <b>${fmtNum(s.messages)}</b></span>`);
      chips.push(`<span class="chip">List refresh <b>${esc(fmtRelative(s.last_list_refresh))}</b></span>`);
      if (s.full_refresh_running) {
        chips.push(`<span class="chip warn">Full refresh <b>${s.full_refresh_page}/${s.full_refresh_last_page}</b></span>`);
      } else {
        chips.push(`<span class="chip">Full refresh <b>${esc(fmtRelative(s.last_full_refresh))}</b></span>`);
      }
      chips.push(`<span class="chip">Queue <b>${fmtNum(s.queue_size)}</b></span>`);
      chips.push(`<span class="chip">API calls <b>${fmtNum(s.request_count)}</b></span>`);
      if (s.uptime_seconds != null) {
        const mins = Math.floor(s.uptime_seconds / 60);
        chips.push(`<span class="chip">Uptime <b>${mins < 60 ? mins + "m" : Math.floor(mins / 60) + "h " + (mins % 60) + "m"}</b></span>`);
      }
      const err = s.last_api_error || s.last_error;
      if (err) chips.push(`<span class="chip err">Error <b>${esc(truncate(err, 80))}</b></span>`);
      $("statusLine").innerHTML = chips.join("");
    } catch (err) {
      $("statusLine").innerHTML = `<span class="chip err">Status error <b>${esc(err.message || err)}</b></span>`;
    }
  }

  // ---------- recent SMS ----------

  async function loadRecent() {
    try {
      const data = await api("/api/messages/recent?limit=4");
      const items = data.items || [];
      state.recent = items;
      $("recentMeta").textContent = items.length
        ? `newest first · click to open number`
        : "no messages fetched yet";
      if (!items.length) {
        $("recentList").innerHTML = '<div class="loading">No SMS stored yet. The backfill is running.</div>';
        return;
      }
      $("recentList").innerHTML = items.map((m, index) => `
        <div class="recent-item" role="button" tabindex="0" data-open-number="${m.number_id}">
          <div class="recent-top">
            ${flagImg(m.country_flag)}
            <span class="recent-phone">${esc(m.phone_number || "")}</span>
            <button class="copy-btn" type="button" data-copy-number="${esc(m.phone_number || "")}" title="Copy number" aria-label="Copy number">${copyIcon()}</button>
            <span class="recent-from">${esc(m.from_number || "Unknown")}</span>
            <span class="recent-time">${esc(fmtRelative(m.received_at))}</span>
          </div>
          <div class="recent-body-row">
            <div class="recent-body">${m.code ? `<button class="code-chip" type="button" data-copy-code="${esc(m.code)}" title="Copy code">${esc(m.code)}${copyIcon()}</button> ` : ""}${esc(m.body || "")}</div>
            <button class="copy-btn" type="button" data-copy-recent="${index}" title="Copy SMS" aria-label="Copy SMS">${copyIcon()}</button>
          </div>
        </div>`).join("");
    } catch (err) {
      console.error("recent", err);
    }
  }

  $("recentList").addEventListener("click", (event) => {
    if (handleCopyClick(event)) return;
    const item = event.target.closest("[data-open-number]");
    if (item) openNumber(Number(item.dataset.openNumber));
  });

  $("recentList").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    if (event.target.closest("button")) return;
    const item = event.target.closest(".recent-item");
    if (!item) return;
    event.preventDefault();
    openNumber(Number(item.dataset.openNumber));
  });

  // ---------- number grid ----------

  async function loadNumbers() {
    const seq = ++state.numbersSeq;
    try {
      const data = await api(`/api/numbers?${filterParams(true).toString()}`);
      if (seq !== state.numbersSeq) return;
      state.items = data.items || [];
      state.total = data.total || 0;
      state.lastPage = data.last_page || 1;
      if (state.page > state.lastPage) {
        state.page = state.lastPage;
        return loadNumbers();
      }
      renderNumbers();
      renderPager();
      const sortLabel = $("sort").selectedOptions[0]?.textContent || "";
      $("summary").textContent =
        `${fmtNum(state.total)} numbers · page ${state.page} of ${state.lastPage} · sorted by ${sortLabel.toLowerCase()}`;
    } catch (err) {
      if (seq !== state.numbersSeq) return;
      $("summary").textContent = `Failed to load numbers: ${err.message || err}`;
      grid.innerHTML = `<div class="empty">Failed to load numbers: ${esc(err.message || err)}</div>`;
    }
  }

  function renderNumbers() {
    if (!state.items.length) {
      grid.innerHTML = '<div class="empty">No numbers match the current filters.</div>';
      return;
    }
    grid.innerHTML = state.items.map((n) => {
      const inactive = n.status && n.status !== "Active";
      const sms = n.last_message_at
        ? `<div class="line1">
             <span class="from">${esc(n.last_message_from || "Unknown")}</span>
             <span class="time">${esc(fmtRelative(n.last_message_at))}</span>
             <button class="copy-btn" type="button" data-copy-sms="${n.id}" title="Copy SMS" aria-label="Copy SMS">${copyIcon()}</button>
           </div>
           <div class="body">${esc(n.last_message_body || "")}</div>
           ${n.last_message_code ? `<div class="sms-code-row"><button class="code-chip" type="button" data-copy-code="${esc(n.last_message_code)}" title="Copy code">${esc(n.last_message_code)}${copyIcon()}</button></div>` : ""}`
        : `<div class="empty-line">Last SMS not fetched yet — open to load.</div>`;
      return `
        <article class="card ${n.watched ? "watched" : ""} ${n.unread > 0 ? "unread" : ""}" data-id="${n.id}" tabindex="0">
          <div class="card-top">
            ${flagImg(n.country_flag)}
            <div class="phone">${esc(n.phone_number)}</div>
            ${n.unread > 0 ? `<span class="unread-badge">${n.unread} new</span>` : ""}
            <button class="copy-btn card-copy" type="button" data-copy-number="${esc(n.phone_number)}" title="Copy number" aria-label="Copy number">${copyIcon()}</button>
            <button class="star-btn ${n.watched ? "active" : ""}" type="button"
                    data-watch="${n.id}" title="${n.watched ? "Remove from watchlist" : "Add to watchlist"}">
              ${n.watched ? "★" : "☆"}
            </button>
          </div>
          <div class="meta">
            ${n.is_new ? '<span class="badge new">NEW</span>' : ""}
            ${inactive ? `<span class="badge off">${esc(n.status)}</span>` : ""}
            ${n.messages_synced_at ? "" : '<span class="badge off">unsynced</span>'}
            <span>${esc(n.country_name || "")} ${esc(n.country_code || "")}</span>
            <span class="dot">${fmtNum(n.messages_count)} SMS</span>
            <span class="dot">Listed ${esc(fmtRelative(n.listed_at))}</span>
          </div>
          <div class="sms-preview">${sms}</div>
        </article>`;
    }).join("");
  }

  grid.addEventListener("click", (event) => {
    if (handleCopyClick(event)) return;
    const watchBtn = event.target.closest("[data-watch]");
    if (watchBtn) {
      event.stopPropagation();
      toggleWatch(Number(watchBtn.dataset.watch));
      return;
    }
    const card = event.target.closest(".card");
    if (card) openNumber(Number(card.dataset.id));
  });

  grid.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const card = event.target.closest(".card");
    if (!card || event.target.closest("button")) return;
    event.preventDefault();
    openNumber(Number(card.dataset.id));
  });

  function renderPager() {
    const pager = $("pager");
    if (state.lastPage <= 1) {
      pager.innerHTML = "";
      return;
    }
    pager.innerHTML = `
      <button class="secondary" id="firstPage" ${state.page <= 1 ? "disabled" : ""}>« First</button>
      <button class="secondary" id="prevPage" ${state.page <= 1 ? "disabled" : ""}>Prev</button>
      <span>Page ${state.page} / ${state.lastPage}</span>
      <button class="secondary" id="nextPage" ${state.page >= state.lastPage ? "disabled" : ""}>Next</button>
      <button class="secondary" id="lastPage" ${state.page >= state.lastPage ? "disabled" : ""}>Last »</button>`;
    $("firstPage").addEventListener("click", () => { state.page = 1; loadNumbers(); });
    $("prevPage").addEventListener("click", () => { state.page = Math.max(1, state.page - 1); loadNumbers(); });
    $("nextPage").addEventListener("click", () => { state.page = Math.min(state.lastPage, state.page + 1); loadNumbers(); });
    $("lastPage").addEventListener("click", () => { state.page = state.lastPage; loadNumbers(); });
  }

  // ---------- watchlist ----------

  function itemById(id) {
    return state.items.find((n) => n.id === id) || null;
  }

  async function toggleWatch(id) {
    const item = itemById(id);
    const isModal = state.selectedNumber && state.selectedNumber.id === id;
    const currently = item ? item.watched : isModal ? state.selectedNumber.watched : false;
    try {
      if (currently) {
        await api(`/api/watchlist/${id}`, { method: "DELETE" });
      } else {
        await api(`/api/watchlist/${id}`, { method: "POST" });
      }
      const next = !currently;
      if (item) {
        item.watched = next;
        item.unread = 0;
      }
      if (state.selectedNumber && state.selectedNumber.id === id) {
        state.selectedNumber.watched = next;
        state.selectedNumber.unread = 0;
      }
      if ($("watchedOnly").checked && !next) {
        loadNumbers();
      } else {
        renderNumbers();
      }
      updateModalHeader();
      loadStats();
      toast({
        title: next ? "Watching number" : "Removed from watchlist",
        body: (item || state.selectedNumber || {}).phone_number || String(id),
      });
    } catch (err) {
      toast({ title: "Watchlist error", body: err.message || String(err) });
    }
  }

  // ---------- modal / messages ----------

  function setModalHeader() {
    const n = state.selectedNumber;
    if (!n) return;
    $("modalTitle").textContent = n.phone_number || `Number ${n.id}`;
    const parts = [];
    if (n.country_name) parts.push(`${n.country_name} ${n.country_code || ""}`.trim());
    if (n.status) parts.push(n.status);
    if (n.messages_count != null) parts.push(`${fmtNum(n.messages_count)} SMS on server`);
    if (n.listed_at) parts.push(`listed ${fmtRelative(n.listed_at)}`);
    $("modalSub").textContent = parts.join(" · ");
    const flag = $("modalFlag");
    const url = flagUrl(n.country_flag);
    if (url) {
      flag.src = url;
      flag.style.display = "";
    } else {
      flag.style.display = "none";
    }
    updateModalHeader();
  }

  function updateModalHeader() {
    const n = state.selectedNumber;
    if (!n) return;
    const btn = $("modalWatch");
    btn.textContent = n.watched ? "★" : "☆";
    btn.classList.toggle("active", !!n.watched);
    btn.title = n.watched ? "Remove from watchlist" : "Add to watchlist";
  }

  function setModalStatus(text, warn = false) {
    const el = $("modalStatus");
    if (!text) {
      el.className = "modal-status";
      el.textContent = "";
      return;
    }
    el.className = "modal-status show" + (warn ? " warn" : "");
    el.textContent = text;
  }

  function renderMessages() {
    if ($("modalCopyAll")) $("modalCopyAll").disabled = !state.messages.length;
    if (!state.messages.length) {
      modalBody.innerHTML = '<div class="empty">No messages stored for this number yet. Try Refresh.</div>';
      return;
    }
    modalBody.innerHTML = state.messages.map((m, index) => `
      <div class="msg">
        <div class="msg-head">
          <span class="from">${esc(m.from_number || "Unknown")}</span>
          <span>${esc(fmtTime(m.received_at))}</span>
          <span>${esc(m.channel || "")}</span>
          <button class="copy-btn msg-copy" type="button" data-copy-msg="${index}" title="Copy SMS" aria-label="Copy SMS">${copyIcon()}<span>Copy</span></button>
        </div>
        <div class="msg-body">${esc(m.body || "")}</div>
        ${m.code ? `<div class="msg-code-row">
          <span class="code-chip">${esc(m.code)}</span>
          <button class="copy-code" type="button" data-copy-code="${esc(m.code)}" title="Copy code">${copyIcon()}<span>Copy code</span></button>
        </div>` : ""}
      </div>`).join("");
  }

  modalBody.addEventListener("click", (event) => {
    if (handleCopyClick(event)) return;
  });

  async function loadMessages(id, { refresh = false, seen = false } = {}) {
    if (!id) return;
    if (state.messagesLoading && !refresh) return;
    state.messagesLoading = true;
    if (refresh) {
      setModalStatus("Refreshing from upstream…");
      if (!state.messages.length) {
        modalBody.innerHTML = '<div class="loading">Loading messages…</div>';
      }
    }
    try {
      const params = new URLSearchParams({
        refresh: refresh ? "1" : "0",
        seen: seen ? "1" : "0",
        per_page: "100",
      });
      const data = await api(`/api/numbers/${id}/messages?${params.toString()}`);
      if (state.selectedId !== id) return;
      state.messages = data.items || [];
      if (data.number) {
        state.selectedNumber = data.number;
        const item = itemById(id);
        if (item) {
          item.watched = data.number.watched;
          item.unread = 0;
        }
      }
      setModalHeader();
      renderMessages();
      const loaded = state.messages.length;
      const total = data.total != null ? data.total : loaded;
      let status = `Showing ${loaded} of ${total} stored · updated ${new Date().toLocaleTimeString()}`;
      if (data.warning) {
        setModalStatus(`${status} · ${data.warning}`, true);
      } else {
        setModalStatus(status);
      }
      if (seen) loadStats();
    } catch (err) {
      if (state.selectedId !== id) return;
      setModalStatus(`Load failed: ${err.message || err}`, true);
      if (!state.messages.length) {
        modalBody.innerHTML = `<div class="empty">Could not load messages: ${esc(err.message || err)}</div>`;
      }
    } finally {
      state.messagesLoading = false;
    }
  }

  function setHash(id) {
    const target = id ? `#number=${id}` : "";
    if (location.hash === target) return;
    if (id) history.pushState(null, "", target);
    else history.pushState(null, "", location.pathname + location.search);
  }

  function openNumber(id, updateHash = true) {
    if (!id) return;
    if (updateHash) setHash(id);
    state.selectedId = id;
    state.messages = [];
    state.selectedNumber = itemById(id);
    modalBackdrop.classList.add("open");
    modalBackdrop.setAttribute("aria-hidden", "false");
    document.body.style.overflow = "hidden";
    if (state.selectedNumber) {
      setModalHeader();
    } else {
      $("modalTitle").textContent = `Number ${id}`;
      $("modalSub").textContent = "";
    }
    modalBody.innerHTML = '<div class="loading">Loading messages…</div>';
    if ($("modalCopyAll")) $("modalCopyAll").disabled = true;
    setModalStatus("");
    loadMessages(id, { refresh: true, seen: true });
    if (state.messageTimer) clearInterval(state.messageTimer);
    state.messageTimer = setInterval(() => {
      if (state.selectedId && modalBackdrop.classList.contains("open")) {
        loadMessages(state.selectedId, { refresh: false, seen: true });
      }
    }, 10000);
  }

  function closeModal(updateHash = true) {
    if (updateHash) setHash(null);
    modalBackdrop.classList.remove("open");
    modalBackdrop.setAttribute("aria-hidden", "true");
    document.body.style.overflow = "";
    state.selectedId = null;
    state.selectedNumber = null;
    state.messages = [];
    if (state.messageTimer) {
      clearInterval(state.messageTimer);
      state.messageTimer = null;
    }
    loadNumbers();
    loadStats();
  }

  function syncHash() {
    const match = location.hash.match(/^#number=(\d+)$/);
    if (match) {
      const id = Number(match[1]);
      if (state.selectedId !== id) openNumber(id, false);
    } else if (state.selectedId) {
      closeModal(false);
    }
  }

  $("modalClose").addEventListener("click", () => closeModal());
  $("modalBackdrop").addEventListener("click", (event) => {
    if (event.target === modalBackdrop) closeModal();
  });
  $("modalWatch").addEventListener("click", () => {
    if (state.selectedId) toggleWatch(state.selectedId);
  });
  $("modalCopy").addEventListener("click", (event) => {
    const n = state.selectedNumber;
    if (n) copyText(n.phone_number, "Number copied", event.currentTarget);
  });
  if ($("modalCopyAll")) {
    $("modalCopyAll").addEventListener("click", (event) => {
      if (!state.messages.length) return;
      const text = state.messages
        .map((m) => `${m.from_number || "Unknown"} · ${fmtTime(m.received_at)}\n${m.body || ""}`)
        .join("\n\n");
      copyText(text, `Copied ${state.messages.length} SMS`, event.currentTarget);
    });
  }
  $("modalExport").addEventListener("click", () => {
    if (state.selectedId) {
      window.location.assign(`/api/export/numbers/${state.selectedId}/messages.csv`);
    }
  });
  $("modalRefresh").addEventListener("click", () => {
    if (state.selectedId) loadMessages(state.selectedId, { refresh: true, seen: true });
  });

  // ---------- controls ----------

  let searchTimer = null;
  $("country").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("sort").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("status").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("perPage").addEventListener("change", () => {
    state.perPage = Number($("perPage").value) || 50;
    state.page = 1;
    loadNumbers();
  });
  $("onlySms").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("onlyNew").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("onlyCode").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("watchedOnly").addEventListener("change", () => { state.page = 1; loadNumbers(); });
  $("q").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { state.page = 1; loadNumbers(); }, 260);
  });
  $("refreshBtn").addEventListener("click", async () => {
    const btn = $("refreshBtn");
    btn.disabled = true;
    btn.textContent = "Queued…";
    try {
      await api("/api/refresh", { method: "POST" });
      toast({ title: "Refresh queued", body: "Top pages will be checked now." });
      setTimeout(loadStats, 2500);
    } catch (err) {
      toast({ title: "Refresh failed", body: err.message || String(err) });
    } finally {
      setTimeout(() => { btn.disabled = false; btn.textContent = "Refresh now"; }, 1200);
    }
  });
  $("exportBtn").addEventListener("click", () => {
    window.location.assign(`/api/export/numbers.csv?${filterParams(false).toString()}`);
  });
  $("watchStat").addEventListener("click", () => {
    $("watchedOnly").checked = true;
    state.page = 1;
    loadNumbers();
    grid.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && modalBackdrop.classList.contains("open")) {
      closeModal();
      return;
    }
    if (event.key === "/" && !modalBackdrop.classList.contains("open")) {
      const tag = (document.activeElement?.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      event.preventDefault();
      $("q").focus();
    }
  });

  window.addEventListener("popstate", syncHash);

  // ---------- live events ----------

  function setLive(online) {
    state.connected = online;
    const pill = $("livePill");
    pill.classList.toggle("online", online);
    pill.classList.toggle("offline", !online);
    $("liveText").textContent = online ? "live" : "reconnecting";
  }

  function scheduleRefresh() {
    if (document.hidden) return;
    if (state.refreshDebounce) clearTimeout(state.refreshDebounce);
    state.refreshDebounce = setTimeout(() => {
      state.refreshDebounce = null;
      loadNumbers();
      loadStats();
      loadRecent();
    }, 900);
  }

  function connectEvents() {
    if (!window.EventSource) {
      setLive(false);
      return;
    }
    const source = new EventSource("/api/stream");
    state.eventSource = source;
    source.onopen = () => setLive(true);
    source.onerror = () => setLive(false);
    source.addEventListener("refresh", scheduleRefresh);
    source.addEventListener("countries", () => loadCountries());
    source.addEventListener("watch", scheduleRefresh);
    source.addEventListener("messages", (event) => {
      let data = null;
      try { data = JSON.parse(event.data); } catch (_) { return; }
      if (!data) return;
      scheduleRefresh();
      if (state.selectedId === data.number_id && modalBackdrop.classList.contains("open")) {
        loadMessages(state.selectedId, { refresh: false, seen: true });
      }
      if (
        data.watched_new > 0 &&
        !(state.selectedId === data.number_id && modalBackdrop.classList.contains("open"))
      ) {
        toast({
          title: `Watchlist SMS · ${data.phone_number || "number"}`,
          body: `${data.from || "Unknown"}: ${truncate(data.body || "", 120)}`,
          watch: true,
          numberId: data.number_id,
        });
      }
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      loadNumbers();
      loadStats();
      loadRecent();
    }
  });

  // ---------- init ----------

  (async function init() {
    await Promise.allSettled([loadCountries(), loadNumbers(), loadStats(), loadRecent()]);
    connectEvents();
    syncHash();
    setInterval(() => {
      if (document.hidden) return;
      loadStats();
      loadNumbers();
      loadRecent();
    }, 12000);
    setInterval(() => {
      if (document.hidden || modalBackdrop.classList.contains("open")) return;
      loadCountries();
    }, 60000);
  })();
})();
