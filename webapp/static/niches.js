/* ==========================================================================
   YouTube Niche Intelligence Dashboard — niches.js
   ========================================================================== */
(function () {
  const MONTHS_EN = {
    "01": "January", "02": "February", "03": "March", "04": "April",
    "05": "May", "06": "June", "07": "July", "08": "August",
    "09": "September", "10": "October", "11": "November", "12": "December"
  };

  const state = {
    initialized: false,
    mode: "format_only",
    month: "",
    defaultMonth: "",
    availableMonths: [],
    search: "",
    activeLang: "all",
    sort: "score",
    includeHidden: false,
    adminToken: sessionStorage.getItem("nf_admin_token") || "",
    clusters: [],
    languages: [],
    loading: false,
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatMonth(ym) {
    if (!ym || ym === "all") return "All months";
    const [y, m] = ym.split("-");
    return `${MONTHS_EN[m] || m} ${y}`;
  }

  function formatNum(n) {
    const num = Number(n || 0);
    if (num >= 1_000_000) return (num / 1_000_000).toFixed(1).replace(/\.0$/, "") + "M";
    if (num >= 1_000) return (num / 1_000).toFixed(1).replace(/\.0$/, "") + "k";
    return String(Math.round(num));
  }

  function getThumbs(cluster) {
    const urls = [];
    for (const m of cluster.members || []) {
      const vid = m.best_video_id || (m.recent_video_ids && m.recent_video_ids[0]);
      if (vid) {
        urls.push(`https://i.ytimg.com/vi/${encodeURIComponent(vid)}/mqdefault.jpg`);
      } else if (m.channel_thumbnail_url) {
        urls.push(m.channel_thumbnail_url);
      }
      if (urls.length >= 4) break;
    }
    while (urls.length < 4) urls.push(null);
    return urls;
  }

  async function apiFetch(url, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (state.adminToken) {
      headers["X-Admin-Token"] = state.adminToken;
      headers["X-Admin-Key"] = state.adminToken;
    }
    const res = await fetch(url, Object.assign({}, options, { headers }));
    if (!res.ok) {
      const err = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
      throw new Error(err.error || `HTTP ${res.status}`);
    }
    return res.json();
  }

  async function loadMeta() {
    const data = await apiFetch(`/api/niches/meta?mode=${encodeURIComponent(state.mode)}`);
    state.defaultMonth = data.default_month || "";
    state.availableMonths = data.available_months || [];
    state.languages = data.languages || [];
    if (!state.month) state.month = state.defaultMonth || "all";
  }

  async function loadClusters() {
    state.loading = true;
    render();
    try {
      const qs = new URLSearchParams({
        mode: state.mode,
        month: state.month || "",
        search: state.search,
        active_lang: state.activeLang,
        sort: state.sort,
        include_isolated: "0",
        include_hidden: state.adminToken && state.includeHidden ? "1" : "0",
      });
      const data = await apiFetch(`/api/niches?${qs.toString()}`);
      state.clusters = data.clusters || [];
      if (data.default_month) state.defaultMonth = data.default_month;
    } catch (e) {
      console.error("Error loading niches:", e);
      state.clusters = [];
    } finally {
      state.loading = false;
      render();
    }
  }

  async function toggleHide(clusterId, hide) {
    if (!state.adminToken) return;
    const action = hide ? "hide" : "restore";
    try {
      await apiFetch(`/api/niches/admin/${encodeURIComponent(clusterId)}/${action}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: state.mode }),
      });
      await loadClusters();
    } catch (e) {
      alert("Admin action denied: check your Admin key.\n" + e.message);
    }
  }

  async function deleteNiche(clusterId, name) {
    if (!state.adminToken) return;
    if (!confirm(`Permanently delete the niche "${name}"?`)) return;
    try {
      await apiFetch(`/api/niches/admin/${encodeURIComponent(clusterId)}?mode=${encodeURIComponent(state.mode)}`, {
        method: "DELETE",
      });
      await loadClusters();
    } catch (e) {
      alert("Failed to delete niche: " + e.message);
    }
  }

  async function removeChannelFromNiche(clusterId, channelId, title) {
    if (!state.adminToken) return;
    if (!confirm(`Remove "${title}" from this niche?`)) return;
    try {
      await apiFetch(
        `/api/niches/admin/${encodeURIComponent(clusterId)}/channels/${encodeURIComponent(channelId)}?mode=${encodeURIComponent(state.mode)}`,
        { method: "DELETE" }
      );
      await loadClusters();
      const updated = state.clusters.find((c) => c.cluster_id === clusterId);
      if (updated) openModal(updated);
      else {
        const old = document.getElementById("n-modal-backdrop");
        if (old) old.remove();
      }
    } catch (e) {
      alert("Failed to remove channel: " + e.message);
    }
  }

  async function deleteChannelGlobally(clusterId, channelId, title) {
    if (!state.adminToken) return;
    if (!confirm(`Permanently delete "${title}" from the ENTIRE database?`)) return;
    try {
      await apiFetch(`/api/channels/${encodeURIComponent(channelId)}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "admin_delete_from_niche" }),
      });
      await loadClusters();
      const updated = state.clusters.find((c) => c.cluster_id === clusterId);
      if (updated) openModal(updated);
      else {
        const old = document.getElementById("n-modal-backdrop");
        if (old) old.remove();
      }
    } catch (e) {
      alert("Failed to delete channel: " + e.message);
    }
  }

  function promptAdmin() {
    if (state.adminToken) {
      if (confirm("Disable Admin Mode on this device?")) {
        state.adminToken = "";
        state.includeHidden = false;
        sessionStorage.removeItem("nf_admin_token");
        loadClusters();
      }
      return;
    }
    const token = prompt("Enter your Admin Key:");
    if (token && token.trim()) {
      state.adminToken = token.trim();
      sessionStorage.setItem("nf_admin_token", state.adminToken);
      loadClusters();
    }
  }

  function openModal(cluster) {
    const old = document.getElementById("n-modal-backdrop");
    if (old) old.remove();

    const membersHtml = (cluster.members || []).map((m) => {
      const vid = m.best_video_id || (m.recent_video_ids && m.recent_video_ids[0]);
      const img = vid
        ? `https://i.ytimg.com/vi/${encodeURIComponent(vid)}/mqdefault.jpg`
        : (m.channel_thumbnail_url || "");
      const url = m.channel_url || `https://www.youtube.com/channel/${m.channel_id}`;
      const adminActions = state.adminToken
        ? `<div style="display:flex;gap:6px;margin-top:8px;">
             <button class="n-btn" data-maction="remove" data-cid="${esc(m.channel_id)}" data-title="${esc(m.channel_title || "Channel")}">Remove</button>
             <button class="n-btn n-btn-danger" data-maction="delete" data-cid="${esc(m.channel_id)}" data-title="${esc(m.channel_title || "Channel")}">Delete</button>
           </div>`
        : "";
      return `
        <div class="n-member-card" style="display:flex;flex-direction:column;">
          <a href="${esc(url)}" target="_blank" rel="noopener" style="text-decoration:none;color:inherit;display:flex;gap:10px;align-items:center;">
            ${img ? `<img src="${esc(img)}" loading="lazy" alt="${esc(m.channel_title)}">` : ""}
            <div class="n-member-info">
              <div class="n-member-name">${esc(m.channel_title || "Channel")}</div>
              <div class="n-member-meta">
                ${formatNum(m.subscriber_count)} subs · ${(m.detected_language || "?").toUpperCase()} · ${formatNum(m.strong_video_count)} strong
              </div>
            </div>
          </a>
          ${adminActions}
        </div>
      `;
    }).join("");

    const wrap = document.createElement("div");
    wrap.id = "n-modal-backdrop";
    wrap.className = "n-modal-backdrop";
    wrap.innerHTML = `
      <div class="n-modal" role="dialog" aria-modal="true">
        <div class="n-modal-header">
          <div>
            <h3 class="n-modal-title">${esc(cluster.name || cluster.format_label || "Niche")}</h3>
            <p class="n-subtitle">
              ${cluster.channel_count || 0} channels · Score ${Math.round(cluster.opportunity_score || 0)} · ${formatNum(cluster.total_strong_views)} strong views
            </p>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            ${state.adminToken ? `<button class="n-btn n-btn-danger" id="n-modal-delete">Delete Niche</button>` : ""}
            <button class="n-btn" id="n-modal-close">Close</button>
          </div>
        </div>
        ${cluster.summary ? `<p style="font-size:13.5px;color:#d1d5db;margin-top:0">${esc(cluster.summary)}</p>` : ""}
        <div class="n-members-grid">${membersHtml}</div>
      </div>
    `;
    document.body.appendChild(wrap);
    wrap.addEventListener("click", (e) => { if (e.target === wrap) wrap.remove(); });
    wrap.querySelector("#n-modal-close").addEventListener("click", () => wrap.remove());

    const delBtn = wrap.querySelector("#n-modal-delete");
    if (delBtn) {
      delBtn.addEventListener("click", async () => {
        await deleteNiche(cluster.cluster_id, cluster.name || cluster.cluster_id);
        wrap.remove();
      });
    }

    wrap.querySelectorAll("[data-maction]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (btn.dataset.maction === "remove") {
          removeChannelFromNiche(cluster.cluster_id, btn.dataset.cid, btn.dataset.title);
        } else if (btn.dataset.maction === "delete") {
          deleteChannelGlobally(cluster.cluster_id, btn.dataset.cid, btn.dataset.title);
        }
      });
    });
  }

  function render() {
    const root = document.getElementById("page-niches");
    if (!root) return;

    const monthsSet = new Set([state.defaultMonth, ...state.availableMonths].filter(Boolean));
    const monthsList = Array.from(monthsSet).sort().reverse();

    const today = new Date();
    const currentYM = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}`;
    const showCollectingBanner = today.getDate() < 10 && state.defaultMonth !== currentYM;

    const totalChannels = state.clusters.reduce((acc, c) => acc + (c.channel_count || 0), 0);

    const cardsHtml = state.loading
      ? `<div class="n-empty">Loading niches...</div>`
      : state.clusters.length === 0
        ? `<div class="n-empty">No niches found for <strong>${esc(formatMonth(state.month))}</strong>. Try another month or broaden your search.</div>`
        : state.clusters.map((cl) => {
            const thumbs = getThumbs(cl);
            const langs = Object.keys(cl.active_languages || {}).slice(0, 6);
            const hiddenClass = cl.is_hidden ? "is-hidden" : "";
            const adminBtns = state.adminToken
              ? `<div style="position:absolute;top:8px;right:8px;display:flex;gap:6px;z-index:2;">
                   <button class="n-btn ${cl.is_hidden ? "n-btn-restore" : ""}" data-action="${cl.is_hidden ? "restore" : "hide"}" data-id="${esc(cl.cluster_id)}">${cl.is_hidden ? "Restore" : "Hide"}</button>
                   <button class="n-btn n-btn-danger" data-action="delete" data-id="${esc(cl.cluster_id)}" data-name="${esc(cl.name || cl.cluster_id)}">Delete</button>
                 </div>`
              : "";
            return `
              <article class="n-card ${hiddenClass}" data-cluster="${esc(cl.cluster_id)}">
                <div class="n-mosaic">
                  ${thumbs.map((u) => (u ? `<img src="${esc(u)}" loading="lazy" alt="">` : `<div class="n-thumb-empty"></div>`)).join("")}
                  <span class="n-score-badge">Score ${Math.round(cl.opportunity_score || 0)}</span>
                  ${adminBtns}
                </div>
                <div class="n-card-body">
                  <h3 class="n-card-title">${esc(cl.name || cl.format_label || "Untitled Niche")}</h3>
                  <div class="n-metrics">
                    <div class="n-metric">
                      <span class="n-metric-val">${cl.channel_count || 0}</span>
                      <span class="n-metric-lbl">Channels</span>
                    </div>
                    <div class="n-metric">
                      <span class="n-metric-val">${formatNum(cl.total_strong_views)}</span>
                      <span class="n-metric-lbl">Strong views</span>
                    </div>
                    <div class="n-metric">
                      <span class="n-metric-val">${formatNum(cl.median_subscribers)}</span>
                      <span class="n-metric-lbl">Median subs</span>
                    </div>
                  </div>
                  <div class="n-langs">
                    ${langs.map((l) => `<span class="n-lang-badge">${esc(l)}</span>`).join("")}
                  </div>
                </div>
              </article>
            `;
          }).join("");

    root.innerHTML = `
      <div class="n-header">
        <div>
          <h2 class="n-title">Niches & Formats</h2>
          <p class="n-subtitle">Multi-language visual grouping — automatic monthly sorting (switches on the 10th)</p>
        </div>
        <div class="n-admin-bar">
          ${state.adminToken ? `<button class="n-btn ${state.includeHidden ? "active" : ""}" id="n-toggle-hidden">${state.includeHidden ? "Hidden visible" : "Show hidden"}</button>` : ""}
          
        </div>
      </div>

      ${showCollectingBanner ? `
        <div class="n-banner">
          <span><strong>${esc(formatMonth(currentYM))}</strong> is currently collecting (automatically shown on the 10th).</span>
          <button class="n-btn" id="n-preview-current">Preview anyway</button>
        </div>
      ` : ""}

      <div class="n-toolbar">
        <input class="n-input" id="n-search" type="search" placeholder="Search a niche or channel..." value="${esc(state.search)}">
        <select class="n-select" id="n-month">
          ${monthsList.map((m) => `<option value="${esc(m)}" ${state.month === m ? "selected" : ""}>${esc(formatMonth(m))}${m === state.defaultMonth ? " (current)" : ""}</option>`).join("")}
          <option value="all" ${state.month === "all" ? "selected" : ""}>All months</option>
        </select>
        <select class="n-select" id="n-lang">
          <option value="all" ${state.activeLang === "all" ? "selected" : ""}>All languages</option>
          ${state.languages.map((l) => `<option value="${esc(l)}" ${state.activeLang === l ? "selected" : ""}>${esc(l.toUpperCase())}</option>`).join("")}
        </select>
        <select class="n-select" id="n-sort">
          <option value="size" ${state.sort === "size" ? "selected" : ""}>Most channels</option>
          <option value="score" ${state.sort === "score" ? "selected" : ""}>Opportunity (High to Low)</option>
          <option value="langs" ${state.sort === "langs" ? "selected" : ""}>Multi-language</option>
        </select>
      </div>

      <div class="n-stats">
        <div class="n-stat-pill"><strong>${state.clusters.length}</strong> niches</div>
        <div class="n-stat-pill"><strong>${totalChannels}</strong> grouped channels</div>
        <div class="n-stat-pill">Period: <strong>${esc(formatMonth(state.month))}</strong></div>
      </div>

      <div class="n-grid">${cardsHtml}</div>
    `;

    const ab = root.querySelector("#n-admin-btn"); if (ab) ab.addEventListener("click", promptAdmin);
    const th = root.querySelector("#n-toggle-hidden");
    if (th) th.addEventListener("click", () => { state.includeHidden = !state.includeHidden; loadClusters(); });

    const prevBtn = root.querySelector("#n-preview-current");
    if (prevBtn) prevBtn.addEventListener("click", () => { state.month = currentYM; loadClusters(); });

    const searchInput = root.querySelector("#n-search");
    let timer;
    searchInput.addEventListener("input", (e) => {
      clearTimeout(timer);
      timer = setTimeout(() => { state.search = e.target.value; loadClusters(); }, 260);
    });

    root.querySelector("#n-month").addEventListener("change", (e) => { state.month = e.target.value; loadClusters(); });
    root.querySelector("#n-lang").addEventListener("change", (e) => { state.activeLang = e.target.value; loadClusters(); });
    root.querySelector("#n-sort").addEventListener("change", (e) => { state.sort = e.target.value; loadClusters(); });

    root.querySelectorAll(".n-card").forEach((card) => {
      card.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-action]");
        if (btn) {
          e.stopPropagation();
          if (btn.dataset.action === "delete") {
            deleteNiche(btn.dataset.id, btn.dataset.name);
          } else {
            toggleHide(btn.dataset.id, btn.dataset.action === "hide");
          }
          return;
        }
        const cl = state.clusters.find((c) => c.cluster_id === card.dataset.cluster);
        if (cl) openModal(cl);
      });
    });
  }

  window.nichesOpen = async function () {
    state.adminToken = sessionStorage.getItem("nf_admin_token") || "";
    if (!state.adminToken) state.includeHidden = false;
    if (!state.initialized) {
      state.initialized = true;
      await loadMeta();
    }
    await loadClusters();
  };
})();
