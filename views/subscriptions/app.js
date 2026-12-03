(function () {
  "use strict";

  const state = {
    activeTab: "overview",
    overview: null,
    subscriptions: [],
    selectedSubIds: new Set(),
    history: [],
    targets: { platforms: [], sessions: [] },
    targetMode: "preset",
    candidates: [],
    pickedCandidate: null,
  };

  function escapeHtml(raw) {
    return String(raw ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeHttpUrl(raw) {
    const str = String(raw ?? "").trim();
    if (!str) return "";
    try {
      const parsed = new URL(str);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch (_err) {
      return "";
    }
    return "";
  }

  function formatTime(ts) {
    const num = Number(ts || 0);
    if (!num) return "—";
    const d = new Date(num * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function formatRelativeTime(ts) {
    const num = Number(ts || 0);
    if (!num) return "从未";
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - num);
    if (diff < 60) return `${diff} 秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    return `${Math.floor(diff / 86400)} 天前`;
  }

  function showToast(message, kind = "success") {
    const box = document.getElementById("toastContainer");
    if (!box) return;
    const el = document.createElement("div");
    el.className = `toast toast-${kind === "error" ? "error" : "success"}`;
    el.textContent = message;
    box.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3600);
  }

  async function getBridge() {
    for (let i = 0; i < 60; i += 1) {
      const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
      if (bridge) {
        await bridge.ready();
        return bridge;
      }
      await new Promise((r) => setTimeout(r, 80));
    }
    throw new Error("未检测到 AstrBotPluginView 桥接环境，请从 AstrBot 管理面板打开此页面。");
  }

  async function apiGet(endpoint, params = {}) {
    const bridge = await getBridge();
    return await bridge.apiGet(endpoint, params);
  }

  async function apiPost(endpoint, body = {}) {
    const bridge = await getBridge();
    return await bridge.apiPost(endpoint, body);
  }

  function sourceTagHtml(source, sourceName, pinned = false) {
    const cls =
      source === "copymanga"
        ? "src-copymanga"
        : source === "komiic"
          ? "src-komiic"
          : "src-zaimanhua";
    const pin = pinned ? " 📌" : "";
    return `<span class="src-tag ${cls}">${escapeHtml(sourceName || source)}${pin}</span>`;
  }

  function pushModeLabel(overrideMode, effectiveMode) {
    const effText = effectiveMode === "text_only" ? "仅文字提醒" : "整话合并转发";
    if (!overrideMode || overrideMode === "inherit") {
      return `跟随全局（${effText}）`;
    }
    return overrideMode === "text_only" ? "仅文字提醒" : "整话合并转发";
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;
    const st = ov.stats || {};
    const cfg = ov.settings || {};

    document.getElementById("kpiTotal").textContent = st.total_subscriptions ?? 0;
    document.getElementById("kpiActive").textContent = st.active_subscriptions ?? 0;
    document.getElementById("kpiPaused").textContent = st.paused_subscriptions ?? 0;
    document.getElementById("kpiMangas").textContent = st.distinct_mangas ?? 0;
    document.getElementById("kpiSessions").textContent = st.distinct_sessions ?? 0;
    document.getElementById("kpi24hOk").textContent = st.pushes_24h_success ?? 0;
    document.getElementById("kpi24hFail").textContent = st.pushes_24h_failed ?? 0;
    document.getElementById("kpiErrors").textContent = st.error_subscriptions ?? 0;
    document.getElementById("kpiLastPoll").textContent = st.last_poll_at
      ? formatRelativeTime(st.last_poll_at)
      : "等待首轮检查";
    document.getElementById("tabSubCount").textContent = st.total_subscriptions ?? 0;

    const pill = document.getElementById("pollStatusBadge");
    if (st.is_polling) {
      pill.className = "status-pill status-idle";
      pill.textContent = "🔄 正在巡检更新…";
    } else if (cfg.enabled) {
      pill.className = "status-pill status-ok";
      pill.textContent = `● 定时巡检运行中 · 每 ${cfg.check_interval_min || 30} 分钟`;
    } else {
      pill.className = "status-pill status-paused";
      pill.textContent = "⏸ 定时巡检已暂停";
    }

    // 分布图
    const distBox = document.getElementById("sourceDistBox");
    const dist = ov.source_distribution || [];
    const total = Math.max(1, st.total_subscriptions || 0);
    if (!dist.length) {
      distBox.innerHTML = `<div class="empty-state">暂无订阅数据，点击右上角「＋ 新增订阅」开始追更</div>`;
    } else {
      distBox.innerHTML = `<div class="dist-list">${dist
        .map((d) => {
          const cnt = Number(d.count) || 0;
          const pct = Math.min(100, Math.round((cnt / total) * 100));
          return `<div>
            <div class="dist-row-head">
              <strong>${escapeHtml(d.name)}</strong>
              <span>${cnt} 条 (${pct}%)</span>
            </div>
            <div class="dist-bar-bg"><div class="dist-bar-fill" style="width:${pct}%"></div></div>
          </div>`;
        })
        .join("")}</div>`;
    }

    // 最近推送动态
    const recBox = document.getElementById("recentHistoryBox");
    const recent = ov.recent_history || [];
    if (!recent.length) {
      recBox.innerHTML = `<div class="empty-state">尚无推送记录</div>`;
    } else {
      recBox.innerHTML = `<div class="mini-hist-list">${recent
        .map((r) => {
          const badge =
            r.status === "success"
              ? `<span class="badge badge-ok">成功</span>`
              : `<span class="badge badge-err">失败</span>`;
          return `<div class="mini-hist-item">
            <div>
              <strong>《${escapeHtml(r.manga_title)}》 ${escapeHtml(r.chapter_title)}</strong>
              <div class="sub-meta">${escapeHtml(r.session_label)} · ${formatTime(r.timestamp)}</div>
            </div>
            ${badge}
          </div>`;
        })
        .join("")}</div>`;
    }

    // 同步设置表单
    document.getElementById("cfgEnabled").checked = Boolean(cfg.enabled);
    document.getElementById("cfgInterval").value = cfg.check_interval_min ?? 30;
    document.getElementById("cfgCatchup").value = cfg.max_catchup_chapters ?? 0;
    document.getElementById("cfgPushMode").value = cfg.push_mode || "full_chapter";
    document.getElementById("cfgNotice").checked = Boolean(cfg.send_update_notice);
    document.getElementById("cfgAdminOnly").checked = Boolean(cfg.group_admin_only);
  }

  function updateBatchButtons() {
    const count = state.selectedSubIds.size;
    document.getElementById("selectedCount").textContent = count;
    document.getElementById("btnBatchEnable").disabled = count === 0;
    document.getElementById("btnBatchDisable").disabled = count === 0;
    document.getElementById("btnBatchDelete").disabled = count === 0;

    const allChk = document.getElementById("chkSelectAll");
    allChk.checked =
      state.subscriptions.length > 0 &&
      state.subscriptions.every((s) => state.selectedSubIds.has(s.sub_id));
  }

  function renderSubscriptionsTable() {
    const wrap = document.getElementById("subsTableContainer");
    const items = state.subscriptions;
    if (!items.length) {
      wrap.innerHTML = `<div class="empty-state">
        <div class="empty-state-icon">📚</div>
        <div>当前筛选条件下没有漫画订阅记录</div>
      </div>`;
      updateBatchButtons();
      return;
    }

    wrap.innerHTML = `<table class="data-table">
      <thead>
        <tr>
          <th style="width:36px"></th>
          <th>ID</th>
          <th>漫画信息</th>
          <th>推送目标会话</th>
          <th>最新章节水位</th>
          <th>推送方式</th>
          <th>状态</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        ${items
          .map((s) => {
            const subId = Number(s.sub_id) || 0;
            const checked = state.selectedSubIds.has(subId) ? "checked" : "";
            const safeUrl = safeHttpUrl(s.manga_url);
            const titleNode = safeUrl
              ? `<a class="manga-cell-title" href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">《${escapeHtml(s.manga_title)}》</a>`
              : `<span class="manga-cell-title">《${escapeHtml(s.manga_title)}》</span>`;
            const authors =
              s.authors && s.authors.length ? ` · ${escapeHtml(s.authors.join(" / "))}` : "";

            let statusHtml = s.enabled
              ? `<span class="badge badge-ok">● 启用中</span>`
              : `<span class="badge badge-paused">⏸ 已暂停</span>`;
            if (s.enabled && s.last_error) {
              const failCnt = Number(s.consecutive_failures) || 0;
              statusHtml = `<span class="badge badge-err">⚠️ 异常 (${failCnt})</span>
                <div class="err-reason">${escapeHtml(s.last_error)}</div>`;
            }

            return `<tr>
              <td><input type="checkbox" class="row-select-chk" data-sub-id="${subId}" ${checked} /></td>
              <td><code>#${subId}</code></td>
              <td>
                <div>${titleNode}</div>
                <div class="sub-meta">${sourceTagHtml(s.source, s.source_name, s.pinned_source)}${authors}</div>
              </td>
              <td>
                <div><strong>${escapeHtml(s.session_label)}</strong></div>
                <div class="sub-meta"><code>${escapeHtml(s.umo)}</code></div>
              </td>
              <td>
                <div><strong>${escapeHtml(s.last_chapter_title || "待首轮对齐")}</strong></div>
                <div class="sub-meta">检查：${formatRelativeTime(s.last_checked_at)}</div>
              </td>
              <td>${escapeHtml(pushModeLabel(s.push_mode_override, s.effective_push_mode))}</td>
              <td>${statusHtml}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn-sm btn-secondary" data-action="toggle" data-sub-id="${subId}">
                    ${s.enabled ? "暂停" : "启用"}
                  </button>
                  <button type="button" class="btn btn-sm btn-secondary" data-action="test" data-sub-id="${subId}">
                    🚀 测试推送
                  </button>
                  <button type="button" class="btn btn-sm btn-secondary" data-action="poll-one" data-sub-id="${subId}">
                    检查更新
                  </button>
                  <button type="button" class="btn btn-sm btn-secondary" data-action="edit" data-sub-id="${subId}">
                    编辑
                  </button>
                  <button type="button" class="btn btn-sm btn-danger" data-action="delete" data-sub-id="${subId}">
                    删除
                  </button>
                </div>
              </td>
            </tr>`;
          })
          .join("")}
      </tbody>
    </table>`;

    updateBatchButtons();
  }

  function renderHistoryTable() {
    const wrap = document.getElementById("histTableContainer");
    const items = state.history;
    if (!items.length) {
      wrap.innerHTML = `<div class="empty-state">
        <div class="empty-state-icon">📜</div>
        <div>暂无符合条件的推送历史记录</div>
      </div>`;
      return;
    }

    const triggerLabels = {
      auto: "定时/手动巡检",
      test: "测试推送",
      retry: "手动重试",
    };

    wrap.innerHTML = `<table class="data-table">
      <thead>
        <tr>
          <th>时间</th>
          <th>漫画与章节</th>
          <th>来源</th>
          <th>目标会话</th>
          <th>触发类型</th>
          <th>模式</th>
          <th>结果</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        ${items
          .map((r) => {
            const histId = Number(r.history_id) || 0;
            const subId = Number(r.sub_id) || 0;
            const stHtml =
              r.status === "success"
                ? `<span class="badge badge-ok">✅ 成功</span>`
                : `<span class="badge badge-err">❌ 失败</span><div class="err-reason">${escapeHtml(r.error)}</div>`;
            return `<tr>
              <td>${formatTime(r.timestamp)}</td>
              <td>
                <div><strong>《${escapeHtml(r.manga_title)}》 ${escapeHtml(r.chapter_title)}</strong></div>
                <div class="sub-meta">订阅 #${subId}</div>
              </td>
              <td>${sourceTagHtml(r.source, r.source_name, false)}</td>
              <td>
                <div>${escapeHtml(r.session_label)}</div>
                <div class="sub-meta"><code>${escapeHtml(r.umo)}</code></div>
              </td>
              <td>${escapeHtml(triggerLabels[r.trigger] || r.trigger)}</td>
              <td>${r.push_mode === "text_only" ? "文字提醒" : "整话转发"}</td>
              <td>${stHtml}</td>
              <td>
                <button type="button" class="btn btn-sm btn-secondary" data-hist-retry="${histId}">
                  ↻ 重试推送
                </button>
              </td>
            </tr>`;
          })
          .join("")}
      </tbody>
    </table>`;
  }

  async function loadOverview() {
    state.overview = await apiGet("overview");
    renderOverview();
  }

  async function loadSubscriptions() {
    const keyword = document.getElementById("subKeyword").value.trim();
    const source = document.getElementById("subSourceFilter").value;
    const stateFilter = document.getElementById("subStateFilter").value;
    const res = await apiGet("subscriptions", {
      keyword,
      source,
      state: stateFilter,
    });
    state.subscriptions = res.items || [];
    const validIds = new Set(state.subscriptions.map((s) => s.sub_id));
    for (const sid of Array.from(state.selectedSubIds)) {
      if (!validIds.has(sid)) state.selectedSubIds.delete(sid);
    }
    renderSubscriptionsTable();
  }

  async function loadHistory() {
    const keyword = document.getElementById("histKeyword").value.trim();
    const status = document.getElementById("histStatusFilter").value;
    const res = await apiGet("history", { keyword, status, limit: 120 });
    state.history = res.items || [];
    renderHistoryTable();
  }

  async function loadTargets() {
    const res = await apiGet("targets");
    state.targets = res || { platforms: [], sessions: [] };

    const pfSelect = document.getElementById("addPlatformId");
    pfSelect.innerHTML = (state.targets.platforms || [])
      .map((p) => {
        const extra = p.bot_nickname ? ` (${p.bot_nickname})` : p.bot_uin ? ` (${p.bot_uin})` : "";
        return `<option value="${escapeHtml(p.platform_id)}" data-uin="${escapeHtml(p.bot_uin || "")}">
          ${escapeHtml(p.platform_id + extra)}
        </option>`;
      })
      .join("");

    const presetSelect = document.getElementById("addTargetPreset");
    const sessions = state.targets.sessions || [];
    if (!sessions.length) {
      presetSelect.innerHTML = `<option value="">（暂未发现已连接群聊，请切换至「手动填写群号 / QQ 号」）</option>`;
      setTargetInputMode("manual");
    } else {
      presetSelect.innerHTML = sessions
        .map(
          (s) =>
            `<option value="${escapeHtml(s.umo)}" data-label="${escapeHtml(s.label)}" data-uin="${escapeHtml(s.bot_uin || "")}">
              ${escapeHtml(s.label)}  [${escapeHtml(s.umo)}]
            </option>`,
        )
        .join("");
      setTargetInputMode("preset");
    }
  }

  async function refreshAll() {
    try {
      await Promise.all([loadOverview(), loadSubscriptions(), loadHistory()]);
    } catch (err) {
      showToast(err.message || "加载订阅数据失败", "error");
    }
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `panel-${tabName}`);
    });
  }

  function setTargetInputMode(mode) {
    state.targetMode = mode;
    document.querySelectorAll("#targetInputMode .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.targetMode === mode);
    });
    document.getElementById("targetPresetBox").classList.toggle("hidden", mode !== "preset");
    document.getElementById("targetManualBox").classList.toggle("hidden", mode !== "manual");
  }

  function openModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove("hidden");
  }

  function closeModal(id) {
    const el = document.getElementById(id);
    if (el) el.classList.add("hidden");
  }

  function renderCandidates() {
    const box = document.getElementById("candidateListBox");
    if (!state.candidates.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = state.candidates
      .map((c, idx) => {
        const isSel =
          state.pickedCandidate &&
          state.pickedCandidate.source === c.source &&
          state.pickedCandidate.manga_id === c.manga_id;
        const authors = c.authors && c.authors.length ? ` · ${escapeHtml(c.authors.join("/"))}` : "";
        return `<div class="candidate-item ${isSel ? "selected" : ""}" data-cand-idx="${idx}">
          <div>
            <strong>${idx + 1}. 《${escapeHtml(c.title)}》</strong>
            <div class="sub-meta">${sourceTagHtml(c.source, c.source_name)}${authors}</div>
          </div>
          <span class="badge ${isSel ? "badge-ok" : "badge-paused"}">${isSel ? "已选定" : "点击选择"}</span>
        </div>`;
      })
      .join("");
  }

  function bindEvents() {
    // 顶部导航切换
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
    document.querySelectorAll("[data-goto-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.gotoTab));
    });

    // 关闭弹窗
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });

    // 刷新与立即全量巡检
    document.getElementById("btnRefresh").addEventListener("click", async () => {
      await refreshAll();
      showToast("数据已刷新");
    });

    document.getElementById("btnPollAll").addEventListener("click", async (ev) => {
      const btn = ev.currentTarget;
      btn.disabled = true;
      btn.textContent = "⏳ 巡检中…";
      try {
        const res = await apiPost("subscriptions/poll", {});
        const sum = res.summary || {};
        const errs = Array.isArray(sum.errors) ? sum.errors : [];
        const failedCnt = Number(sum.pushed_failed) || 0;
        if (errs.length > 0 || failedCnt > 0) {
          const errHint = errs.length > 0 ? `；异常：${errs[0]}` : "";
          showToast(
            `检查完成：共检查 ${sum.checked_mangas || 0} 部漫画，成功推送 ${sum.pushed_success || 0} 次，失败 ${failedCnt} 次${errHint}`,
            "error",
          );
        } else {
          showToast(
            `检查完成：共检查 ${sum.checked_mangas || 0} 部漫画，发现新章节 ${sum.updates_detected || 0} 话，成功推送 ${sum.pushed_success || 0} 次`,
          );
        }
        await refreshAll();
      } catch (err) {
        showToast(err.message || "巡检失败", "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "⚡ 立即检查更新";
      }
    });

    // 打开新增弹窗
    document.getElementById("btnOpenAdd").addEventListener("click", async () => {
      state.candidates = [];
      state.pickedCandidate = null;
      document.getElementById("addSubForm").reset();
      renderCandidates();
      openModal("addModal");
      try {
        await loadTargets();
      } catch (err) {
        const pfSelect = document.getElementById("addPlatformId");
        if (pfSelect && !pfSelect.options.length) {
          pfSelect.innerHTML = `<option value="aiocqhttp">aiocqhttp</option>`;
        }
        setTargetInputMode("manual");
        showToast(err.message || "加载会话列表失败，已切换为手动填写模式", "error");
      }
    });

    document.querySelectorAll("#targetInputMode .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => setTargetInputMode(btn.dataset.targetMode));
    });

    function clearPickedCandidates() {
      state.pickedCandidate = null;
      state.candidates = [];
      renderCandidates();
    }

    document.getElementById("addMangaQuery").addEventListener("input", clearPickedCandidates);
    document.getElementById("addSourceSelect").addEventListener("change", clearPickedCandidates);

    async function fetchAndShowTop5Candidates() {
      const query = document.getElementById("addMangaQuery").value.trim();
      const source = document.getElementById("addSourceSelect").value;
      if (!query) {
        showToast("请先输入漫画名称", "error");
        return false;
      }
      const btn = document.getElementById("btnSearchCandidates");
      btn.disabled = true;
      btn.textContent = "检索中…";
      try {
        const res = await apiPost("subscriptions/search", { query, source });
        state.candidates = (res.items || []).slice(0, 5);
        state.pickedCandidate = state.candidates[0] || null;
        renderCandidates();
        if (!state.candidates.length) {
          showToast("未检索到匹配词条，请检查名称或切换漫画源", "error");
          return false;
        }
        return true;
      } catch (err) {
        showToast(err.message || "检索失败", "error");
        return false;
      } finally {
        btn.disabled = false;
        btn.textContent = "🔍 搜索前5项";
      }
    }

    document.getElementById("btnSearchCandidates").addEventListener("click", () => {
      fetchAndShowTop5Candidates();
    });

    document.getElementById("candidateListBox").addEventListener("click", (ev) => {
      const item = ev.target.closest("[data-cand-idx]");
      if (!item) return;
      const idx = Number(item.dataset.candIdx);
      const picked = state.candidates[idx];
      if (!picked) return;
      state.pickedCandidate = picked;
      renderCandidates();
    });

    // 提交新增订阅（若尚未选择具体候选条目，先列出前 5 个结果供用户确认具体条目）
    document.getElementById("addSubForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (!state.pickedCandidate) {
        const ok = await fetchAndShowTop5Candidates();
        if (ok) {
          showToast(`已列出最靠前的 ${state.candidates.length} 个候选条目，请确认选定条目后再次点击「确认添加订阅」`);
        }
        return;
      }

      const btn = document.getElementById("btnSubmitAdd");
      const query = state.pickedCandidate.title || document.getElementById("addMangaQuery").value.trim();
      const pushMode = document.getElementById("addPushMode").value;
      let sessionLabel = document.getElementById("addSessionLabel").value.trim();

      const payload = {
        query,
        source: state.pickedCandidate.source,
        manga_id: state.pickedCandidate.manga_id,
        manga_title: state.pickedCandidate.title || "",
        authors: Array.isArray(state.pickedCandidate.authors) ? state.pickedCandidate.authors : [],
        cover_url: state.pickedCandidate.cover_url || "",
        manga_url: safeHttpUrl(state.pickedCandidate.url || ""),
        pinned_source: document.getElementById("addSourceSelect").value !== "auto",
        push_mode_override: pushMode,
      };

      if (state.targetMode === "preset") {
        const sel = document.getElementById("addTargetPreset");
        const opt = sel.options[sel.selectedIndex];
        if (!sel.value) {
          showToast("请选择一个推送目标会话，或切换至「手动填写」", "error");
          return;
        }
        payload.umo = sel.value;
        payload.bot_self_id = opt ? opt.dataset.uin || "" : "";
        if (!sessionLabel && opt && opt.dataset.label) {
          sessionLabel = opt.dataset.label;
        }
      } else {
        const pfSel = document.getElementById("addPlatformId");
        const pfOpt = pfSel.options[pfSel.selectedIndex];
        payload.platform_id = pfSel.value;
        payload.session_type = document.getElementById("addSessionType").value;
        payload.target_id = document.getElementById("addTargetId").value.trim();
        payload.bot_self_id = pfOpt ? pfOpt.dataset.uin || "" : "";
      }
      payload.session_label = sessionLabel;

      btn.disabled = true;
      btn.textContent = "绑定中…";
      try {
        const res = await apiPost("subscriptions/add", payload);
        const sub = res.subscription || {};
        closeModal("addModal");
        showToast(
          `${res.created ? "新增订阅成功" : "已更新现有订阅"}：《${sub.manga_title}》（基准水位：${sub.last_chapter_title || "暂无章节"}）`,
        );
        switchTab("subscriptions");
        await refreshAll();
      } catch (err) {
        showToast(err.message || "添加订阅失败", "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "确认添加订阅";
      }
    });

    // 订阅筛选与批量操作
    document.getElementById("btnFilterSubs").addEventListener("click", () => loadSubscriptions());
    document.getElementById("subKeyword").addEventListener("keydown", (e) => {
      if (e.key === "Enter") loadSubscriptions();
    });
    document.getElementById("subSourceFilter").addEventListener("change", () => loadSubscriptions());
    document.getElementById("subStateFilter").addEventListener("change", () => loadSubscriptions());

    document.getElementById("chkSelectAll").addEventListener("change", (ev) => {
      if (ev.target.checked) {
        state.subscriptions.forEach((s) => state.selectedSubIds.add(s.sub_id));
      } else {
        state.selectedSubIds.clear();
      }
      renderSubscriptionsTable();
    });

    async function runBatch(action, confirmMsg) {
      const ids = Array.from(state.selectedSubIds);
      if (!ids.length) return;
      if (confirmMsg && !window.confirm(confirmMsg)) return;
      try {
        const res = await apiPost("subscriptions/batch", { action, sub_ids: ids });
        state.selectedSubIds.clear();
        showToast(`批量操作完成（影响 ${res.affected || 0} 条记录）`);
        await refreshAll();
      } catch (err) {
        showToast(err.message || "批量操作失败", "error");
      }
    }

    document.getElementById("btnBatchEnable").addEventListener("click", () => runBatch("enable"));
    document.getElementById("btnBatchDisable").addEventListener("click", () => runBatch("disable"));
    document.getElementById("btnBatchDelete").addEventListener("click", () =>
      runBatch("delete", `确认删除已勾选的 ${state.selectedSubIds.size} 条漫画订阅吗？`),
    );

    // 订阅表格行内操作
    document.getElementById("subsTableContainer").addEventListener("change", (ev) => {
      if (ev.target.classList.contains("row-select-chk")) {
        const sid = Number(ev.target.dataset.subId);
        if (ev.target.checked) state.selectedSubIds.add(sid);
        else state.selectedSubIds.delete(sid);
        updateBatchButtons();
      }
    });

    document.getElementById("subsTableContainer").addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-action]");
      if (!btn) return;
      const action = btn.dataset.action;
      const subId = Number(btn.dataset.subId);
      const sub = state.subscriptions.find((x) => x.sub_id === subId);
      if (!sub) return;

      if (action === "toggle") {
        try {
          await apiPost("subscriptions/update", { sub_id: subId, enabled: !sub.enabled });
          showToast(`已${!sub.enabled ? "启用" : "暂停"}《${sub.manga_title}》`);
          await refreshAll();
        } catch (err) {
          showToast(err.message || "状态切换失败", "error");
        }
      } else if (action === "test") {
        btn.disabled = true;
        const oldText = btn.textContent;
        btn.textContent = "推送中…";
        try {
          const res = await apiPost("subscriptions/test", { sub_id: subId });
          const rec = res.record || {};
          showToast(`测试推送成功：《${rec.manga_title}》 ${rec.chapter_title}`);
          await refreshAll();
        } catch (err) {
          showToast(err.message || "测试推送失败", "error");
          await refreshAll();
        } finally {
          btn.disabled = false;
          btn.textContent = oldText;
        }
      } else if (action === "poll-one") {
        btn.disabled = true;
        try {
          const res = await apiPost("subscriptions/poll", { sub_id: subId });
          const sum = res.summary || {};
          const errs = Array.isArray(sum.errors) ? sum.errors : [];
          const failedCnt = Number(sum.pushed_failed) || 0;
          if (errs.length > 0) {
            showToast(`检查异常：${errs[0]}`, "error");
          } else if (failedCnt > 0) {
            showToast(
              `发现 ${sum.updates_detected || 0} 话新章节，成功推送 ${sum.pushed_success || 0} 次，失败 ${failedCnt} 次`,
              "error",
            );
          } else {
            showToast(
              sum.updates_detected > 0
                ? `发现并处理 ${sum.updates_detected} 话新章节`
                : `《${sub.manga_title}》暂无新章节更新`,
            );
          }
          await refreshAll();
        } catch (err) {
          showToast(err.message || "检查失败", "error");
        } finally {
          btn.disabled = false;
        }
      } else if (action === "edit") {
        document.getElementById("editSubId").value = sub.sub_id;
        document.getElementById("editModalTitle").textContent = `编辑订阅 #${sub.sub_id} · 《${sub.manga_title}》`;
        document.getElementById("editSessionLabel").value = sub.session_label || sub.umo;
        document.getElementById("editPushMode").value = sub.push_mode_override || "inherit";
        document.getElementById("editEnabled").checked = Boolean(sub.enabled);
        document.getElementById("editResetLatest").checked = false;
        openModal("editModal");
      } else if (action === "delete") {
        if (!window.confirm(`确认删除订阅 #${sub.sub_id}《${sub.manga_title}》（${sub.session_label}）吗？`)) {
          return;
        }
        try {
          await apiPost("subscriptions/delete", { sub_id: subId });
          state.selectedSubIds.delete(subId);
          showToast(`已删除订阅 #${subId}`);
          await refreshAll();
        } catch (err) {
          showToast(err.message || "删除失败", "error");
        }
      }
    });

    // 编辑提交
    document.getElementById("editSubForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const subId = Number(document.getElementById("editSubId").value);
      const btn = document.getElementById("btnSubmitEdit");
      btn.disabled = true;
      try {
        await apiPost("subscriptions/update", {
          sub_id: subId,
          session_label: document.getElementById("editSessionLabel").value.trim(),
          push_mode_override: document.getElementById("editPushMode").value,
          enabled: document.getElementById("editEnabled").checked,
          reset_to_latest: document.getElementById("editResetLatest").checked,
        });
        closeModal("editModal");
        showToast("订阅修改已保存");
        await refreshAll();
      } catch (err) {
        showToast(err.message || "保存失败", "error");
      } finally {
        btn.disabled = false;
      }
    });

    // 历史筛选、重试与清理
    document.getElementById("btnFilterHist").addEventListener("click", () => loadHistory());
    document.getElementById("histStatusFilter").addEventListener("change", () => loadHistory());
    document.getElementById("histKeyword").addEventListener("keydown", (e) => {
      if (e.key === "Enter") loadHistory();
    });

    document.getElementById("histTableContainer").addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-hist-retry]");
      if (!btn) return;
      const hid = Number(btn.dataset.histRetry);
      btn.disabled = true;
      const oldText = btn.textContent;
      btn.textContent = "重试中…";
      try {
        const res = await apiPost("history/retry", { history_id: hid });
        const rec = res.record || {};
        showToast(`重试推送成功：《${rec.manga_title}》 ${rec.chapter_title}`);
        await refreshAll();
      } catch (err) {
        showToast(err.message || "重试推送失败", "error");
        await loadHistory();
      } finally {
        btn.disabled = false;
        btn.textContent = oldText;
      }
    });

    document.getElementById("btnClearFailedHist").addEventListener("click", async () => {
      if (!window.confirm("确认清理所有失败的推送历史记录吗？")) return;
      try {
        const res = await apiPost("history/clear", { status: "failed" });
        showToast(`已清理 ${res.removed || 0} 条失败记录`);
        await refreshAll();
      } catch (err) {
        showToast(err.message || "清理失败", "error");
      }
    });

    document.getElementById("btnClearAllHist").addEventListener("click", async () => {
      if (!window.confirm("确认清空全部推送历史记录吗？")) return;
      try {
        const res = await apiPost("history/clear", { status: "all" });
        showToast(`已清空 ${res.removed || 0} 条历史记录`);
        await refreshAll();
      } catch (err) {
        showToast(err.message || "清空失败", "error");
      }
    });

    // 保存全局订阅设置
    document.getElementById("settingsForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const btn = document.getElementById("btnSaveSettings");
      const rawCatchup = document.getElementById("cfgCatchup").value.trim();
      btn.disabled = true;
      try {
        await apiPost("settings/save", {
          enabled: document.getElementById("cfgEnabled").checked,
          check_interval_min: Number(document.getElementById("cfgInterval").value || 30),
          max_catchup_chapters: rawCatchup === "" ? 0 : Math.max(0, Number(rawCatchup)),
          push_mode: document.getElementById("cfgPushMode").value,
          send_update_notice: document.getElementById("cfgNotice").checked,
          group_admin_only: document.getElementById("cfgAdminOnly").checked,
        });
        showToast("订阅全局设置已保存并立即生效");
        await refreshAll();
      } catch (err) {
        showToast(err.message || "保存设置失败", "error");
      } finally {
        btn.disabled = false;
      }
    });
  }

  async function init() {
    bindEvents();
    try {
      const bridge = await getBridge();
      bridge.onContext((ctx) => {
        if (ctx && typeof ctx.isDark === "boolean") {
          document.documentElement.setAttribute("data-theme", ctx.isDark ? "dark" : "light");
        }
      });
      await refreshAll();
    } catch (err) {
      showToast(err.message || "初始化失败", "error");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
