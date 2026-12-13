(() => {
  // Anonymous per-browser Client ID for task isolation
  function getClientId() {
    let cid = localStorage.getItem("clipdock_client_id");
    if (!cid || !/^[a-zA-Z0-9_-]{8,64}$/.test(cid)) {
      cid = "cd_" + Math.random().toString(36).slice(2) + Date.now().toString(36);
      localStorage.setItem("clipdock_client_id", cid);
    }
    return cid;
  }

  const CLIENT_ID = getClientId();
  const HISTORY_KEY = "clipdock_browser_history_v1";

  function loadLocalHistory() {
    try {
      const raw = localStorage.getItem(HISTORY_KEY);
      return raw ? JSON.parse(raw) : [];
    } catch {
      return [];
    }
  }

  function saveLocalHistory(list) {
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, 100)));
    } catch {}
  }

  const state = {
    activeTab: "video",
    batchMode: "video",
    quality: "best",
    historyFilter: "all",
    historySearch: "",
    tasks: new Map(),
    taskOrder: [],
    history: loadLocalHistory(),
    preview: null,
  };

  const $ = (id) => document.getElementById(id);

  const singleBar = $("single-bar");
  const batchBox = $("batch-box");
  const singleUrlInput = $("single-url-input");
  const batchUrlInput = $("batch-url-input");
  const btnClearSingle = $("btn-clear-single");
  const btnPasteSingle = $("btn-paste-single");
  const btnPrimaryAction = $("btn-primary-action");
  const primaryActionLabel = $("primary-action-label");
  const btnPasteBatch = $("btn-paste-batch");
  const btnClearBatch = $("btn-clear-batch");
  const btnBatchDownload = $("btn-batch-download");
  const batchCountBadge = $("batch-count-badge");
  const qualityRow = $("quality-row");
  const btnInspect = $("btn-inspect");

  const previewCard = $("preview-card");
  const previewThumb = $("preview-thumb");
  const previewPlatform = $("preview-platform");
  const previewDuration = $("preview-duration");
  const previewUploader = $("preview-uploader");
  const previewTitle = $("preview-title");
  const previewQualities = $("preview-qualities");
  const btnSaveCover = $("btn-save-cover");
  const btnClosePreview = $("btn-close-preview");

  const queueList = $("queue-list");
  const queueCount = $("queue-count");
  const btnClearQueue = $("btn-clear-queue");
  const historyList = $("history-list");
  const historyCount = $("history-count");
  const historySearch = $("history-search");
  const btnClearHistory = $("btn-clear-history");
  const envStatus = $("env-status");
  const envBanner = $("env-banner");
  const btnTheme = $("btn-theme");
  const iconSun = $("icon-sun");
  const iconMoon = $("icon-moon");
  const toastContainer = $("toast-container");

  function toast(message) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = message;
    toastContainer.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, 2600);
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function extractUrls(text) {
    const matches = String(text || "").match(/https?:\/\/[^\s<>"'\]）】》]+/gi) || [];
    const seen = new Set();
    const result = [];
    for (const m of matches) {
      const clean = m.replace(/[.,;:!?，。；：！？)）\]】》"']+$/, "");
      if (clean && !seen.has(clean)) {
        seen.add(clean);
        result.push(clean);
      }
    }
    return result;
  }

  // Theme
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("clipdock_theme", theme);
    const isDark = theme === "dark";
    iconSun.classList.toggle("hidden", !isDark);
    iconMoon.classList.toggle("hidden", isDark);
  }

  const savedTheme =
    localStorage.getItem("clipdock_theme") ||
    (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  applyTheme(savedTheme);

  btnTheme.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme");
    applyTheme(current === "dark" ? "light" : "dark");
  });

  // API helper with X-Client-ID
  async function api(path, options = {}) {
    const res = await fetch(path, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        "X-Client-ID": CLIENT_ID,
        ...(options.headers || {}),
      },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  async function loadStatus() {
    try {
      const data = await api("/api/status");
      envStatus.classList.remove("ok", "warn", "err");
      const textEl = envStatus.querySelector(".status-text");

      if (data.ytdlp_ready && data.ffmpeg_ready) {
        envStatus.classList.add("ok");
        textEl.textContent = "服务在线";
        envBanner.classList.add("hidden");
      } else if (data.ytdlp_ready && !data.ffmpeg_ready) {
        envStatus.classList.add("warn");
        textEl.textContent = "基础模式";
        envBanner.innerHTML =
          '当前服务器未安装 <code>ffmpeg</code>，仅支持常见单流 MP4。使用 Docker 部署将自动内置 <code>ffmpeg</code> 以支持 1080P/4K 合并与 MP3 转换。';
        envBanner.classList.remove("hidden");
      } else {
        envStatus.classList.add("err");
        textEl.textContent = "引擎未就绪";
        envBanner.innerHTML =
          '当前环境未检测到 <code>yt-dlp</code>。通过 <code>docker compose up</code> 或 <code>./start.sh</code> 运行即可自动配置。';
        envBanner.classList.remove("hidden");
      }
    } catch {
      envStatus.classList.add("err");
      envStatus.querySelector(".status-text").textContent = "服务离线";
    }
  }

  async function loadTasks() {
    try {
      const data = await api("/api/tasks");
      state.tasks.clear();
      state.taskOrder = [];
      (data.tasks || []).forEach((t) => {
        state.tasks.set(t.id, t);
        state.taskOrder.push(t.id);
      });
      renderQueue();
    } catch {}
  }

  function recordHistory(task) {
    if (!task || task.status !== "done") return;
    const exists = state.history.some((h) => h.id === task.id);
    if (exists) return;
    state.history.unshift({
      id: task.id,
      url: task.url,
      platform: task.platform,
      mode: task.mode,
      quality: task.quality,
      title: task.title,
      filesize: task.filesize,
      duration: task.duration,
      created_at: task.updated_at || task.created_at,
    });
    saveLocalHistory(state.history);
    renderHistory();
  }

  // Tab Switching
  const CTA_LABELS = {
    video: "提取并下载",
    audio: "提取 MP3",
    subtitle: "下载字幕",
  };

  function setTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll("[data-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });

    const isBatch = tab === "batch";
    singleBar.classList.toggle("hidden", isBatch);
    batchBox.classList.toggle("hidden", !isBatch);
    btnInspect.classList.toggle("hidden", isBatch);

    const showQuality = tab === "video" || (isBatch && state.batchMode === "video");
    qualityRow.classList.toggle("hidden", !showQuality);

    if (!isBatch) {
      primaryActionLabel.textContent = CTA_LABELS[tab] || "提取并下载";
    } else {
      hidePreview();
    }
  }

  document.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => setTab(btn.dataset.tab));
  });

  document.querySelectorAll("[data-batch-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-batch-mode]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.batchMode = btn.dataset.batchMode;
      qualityRow.classList.toggle("hidden", state.batchMode !== "video");
    });
  });

  document.querySelectorAll("[data-quality]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-quality]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.quality = btn.dataset.quality;
    });
  });

  // Single Input Events
  singleUrlInput.addEventListener("input", () => {
    const val = singleUrlInput.value.trim();
    btnClearSingle.classList.toggle("hidden", !val);
    if (state.preview && !val.includes(state.preview.url)) {
      hidePreview();
    }
  });

  singleUrlInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitSingle();
    }
  });

  btnClearSingle.addEventListener("click", () => {
    singleUrlInput.value = "";
    btnClearSingle.classList.add("hidden");
    hidePreview();
    singleUrlInput.focus();
  });

  btnPasteSingle.addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) return toast("剪贴板为空");
      const urls = extractUrls(text);
      if (urls.length > 1) {
        setTab("batch");
        batchUrlInput.value = text.trim();
        updateBatchCount();
        toast(`检测到 ${urls.length} 条链接，已切换至批量模式`);
      } else {
        singleUrlInput.value = text.trim();
        btnClearSingle.classList.remove("hidden");
        singleUrlInput.focus();
      }
    } catch {
      toast("浏览器未授权读取剪贴板，请直接按 ⌘V / Ctrl+V 粘贴");
    }
  });

  // Batch Input Events
  function updateBatchCount() {
    const urls = extractUrls(batchUrlInput.value);
    if (urls.length > 0) {
      batchCountBadge.textContent = `已识别 ${urls.length} 条链接`;
      batchCountBadge.classList.remove("hidden");
    } else {
      batchCountBadge.classList.add("hidden");
    }
  }

  batchUrlInput.addEventListener("input", updateBatchCount);

  btnPasteBatch.addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) return toast("剪贴板为空");
      batchUrlInput.value = batchUrlInput.value.trim()
        ? `${batchUrlInput.value.trim()}\n${text.trim()}`
        : text.trim();
      updateBatchCount();
    } catch {
      toast("请直接按 ⌘V / Ctrl+V 粘贴");
    }
  });

  btnClearBatch.addEventListener("click", () => {
    batchUrlInput.value = "";
    updateBatchCount();
  });

  // Preview Card
  function showPreview(meta) {
    state.preview = meta;
    previewPlatform.textContent = meta.platform || "Web";
    previewDuration.textContent = meta.duration || "";
    previewUploader.textContent = meta.uploader || "";
    previewTitle.textContent = meta.title || meta.url;

    if (meta.thumbnail) {
      previewThumb.src = meta.thumbnail;
      previewThumb.classList.remove("hidden");
      const coverHref = `/api/cover?url=${encodeURIComponent(meta.thumbnail)}&title=${encodeURIComponent(meta.title || "cover")}`;
      btnSaveCover.href = coverHref;
      btnSaveCover.classList.remove("hidden");
    } else {
      previewThumb.classList.add("hidden");
      btnSaveCover.classList.add("hidden");
    }

    const chips = (meta.available_qualities || []).map(
      (q) => `<button type="button" class="quality-chip" data-pick-quality="${q}">可选 ${q}</button>`
    );
    previewQualities.innerHTML = chips.join("");
    previewQualities.querySelectorAll("[data-pick-quality]").forEach((chip) => {
      chip.addEventListener("click", () => {
        const q = chip.dataset.pickQuality;
        const targetBtn = document.querySelector(`[data-quality="${q}"]`);
        if (targetBtn) targetBtn.click();
        toast(`已切换画质为 ${q}`);
      });
    });

    previewCard.classList.remove("hidden");
  }

  function hidePreview() {
    state.preview = null;
    previewCard.classList.add("hidden");
  }

  btnClosePreview.addEventListener("click", hidePreview);

  btnInspect.addEventListener("click", async () => {
    const urls = extractUrls(singleUrlInput.value);
    if (!urls.length) {
      toast("请先粘贴包含视频链接的文本");
      singleUrlInput.focus();
      return;
    }
    btnInspect.disabled = true;
    const labelSpan = btnInspect.querySelector("span");
    const oldText = labelSpan.textContent;
    labelSpan.textContent = "正在解析视频信息…";
    try {
      const meta = await api("/api/inspect", {
        method: "POST",
        body: JSON.stringify({ url: urls[0] }),
      });
      showPreview(meta);
    } catch (err) {
      toast(err.message);
    } finally {
      btnInspect.disabled = false;
      labelSpan.textContent = oldText;
    }
  });

  // Download Submission
  async function submitSingle() {
    const urls = extractUrls(singleUrlInput.value);
    if (!urls.length) {
      toast("未识别到有效链接，请检查后重试");
      singleUrlInput.focus();
      return;
    }
    btnPrimaryAction.disabled = true;
    try {
      const payload = {
        urls,
        mode: state.activeTab,
        quality: state.quality,
      };
      if (urls.length === 1 && state.preview && state.preview.url === urls[0]) {
        payload.title = state.preview.title;
        payload.thumbnail = state.preview.thumbnail;
        payload.duration = state.preview.duration;
      }
      const data = await api("/api/downloads", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      (data.tasks || []).forEach((t) => {
        state.tasks.set(t.id, t);
        if (!state.taskOrder.includes(t.id)) state.taskOrder.unshift(t.id);
      });
      renderQueue();
      singleUrlInput.value = "";
      btnClearSingle.classList.add("hidden");
      hidePreview();
      toast(urls.length > 1 ? `已加入 ${urls.length} 个任务` : "已加入队列，完成后点击保存文件");
    } catch (err) {
      toast(err.message);
    } finally {
      btnPrimaryAction.disabled = false;
    }
  }

  async function submitBatch() {
    const urls = extractUrls(batchUrlInput.value);
    if (!urls.length) {
      toast("未识别到有效链接，请粘贴至少一条链接");
      batchUrlInput.focus();
      return;
    }
    btnBatchDownload.disabled = true;
    try {
      const data = await api("/api/downloads", {
        method: "POST",
        body: JSON.stringify({
          urls,
          mode: state.batchMode,
          quality: state.quality,
        }),
      });
      (data.tasks || []).forEach((t) => {
        state.tasks.set(t.id, t);
        if (!state.taskOrder.includes(t.id)) state.taskOrder.unshift(t.id);
      });
      renderQueue();
      batchUrlInput.value = "";
      updateBatchCount();
      toast(`已批量加入 ${urls.length} 个任务`);
    } catch (err) {
      toast(err.message);
    } finally {
      btnBatchDownload.disabled = false;
    }
  }

  btnPrimaryAction.addEventListener("click", submitSingle);
  btnBatchDownload.addEventListener("click", submitBatch);

  // Rendering Queue & History
  const STATUS_LABELS = {
    queued: "排队中",
    preparing: "解析中",
    downloading: "准备文件中",
    merging: "合并封装中",
    done: "可保存",
    error: "失败",
    cancelled: "已取消",
  };

  function modeDisplay(item) {
    if (item.mode === "audio") return "MP3 音频";
    if (item.mode === "subtitle") return "SRT 字幕";
    return `MP4 · ${item.quality === "best" ? "最佳" : item.quality}`;
  }

  function renderQueue() {
    const items = state.taskOrder.map((id) => state.tasks.get(id)).filter(Boolean);
    queueCount.textContent = String(items.length);

    if (!items.length) {
      queueList.innerHTML = '<div class="empty-state">暂无进行中的任务，粘贴链接即可开始解析并生成下载文件</div>';
      return;
    }

    queueList.innerHTML = items
      .map((t) => {
        const isActive = ["queued", "preparing", "downloading", "merging"].includes(t.status);
        const pct = Math.max(0, Math.min(100, Number(t.progress || 0)));

        const metaParts = [
          `<span class="state-badge state-${escapeHtml(t.status)}">${STATUS_LABELS[t.status] || t.status}</span>`,
        ];
        if (t.status === "downloading") {
          metaParts.push(`<span>${pct.toFixed(1)}%</span>`);
          if (t.speed) metaParts.push(`<span>${escapeHtml(t.speed)}</span>`);
          if (t.eta) metaParts.push(`<span>剩余 ${escapeHtml(t.eta)}</span>`);
        }
        if (t.filesize) metaParts.push(`<span>${escapeHtml(t.filesize)}</span>`);
        if (t.duration) metaParts.push(`<span>${escapeHtml(t.duration)}</span>`);
        if (t.status === "done" && t.expires_at) metaParts.push(`<span>${escapeHtml(t.expires_at)}</span>`);

        const actions = [];
        if (isActive) {
          actions.push(`<button class="ghost-btn danger-text" data-action="cancel" data-id="${t.id}">取消</button>`);
        } else if (t.status === "done" && t.file_ready && t.download_url) {
          const href = `${t.download_url}?cid=${encodeURIComponent(CLIENT_ID)}`;
          actions.push(`<a class="btn btn-primary btn-xs" href="${escapeHtml(href)}" download="${escapeHtml(t.filename || "")}">保存文件</a>`);
        } else if (t.status === "error" || t.status === "cancelled" || (t.status === "done" && !t.file_ready)) {
          actions.push(`<button class="ghost-btn" data-action="retry" data-id="${t.id}">重新生成</button>`);
        }

        const showProgress = isActive || t.status === "done";

        return `
          <article class="task-card">
            <div class="task-row">
              <div class="task-main">
                <div class="task-title-line">
                  <span class="platform-pill">${escapeHtml(t.platform)}</span>
                  <span class="mode-pill">${escapeHtml(modeDisplay(t))}</span>
                  <span class="task-title" title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</span>
                </div>
                <div class="task-meta">${metaParts.join("")}</div>
              </div>
              <div class="task-actions">${actions.join("")}</div>
            </div>
            ${
              showProgress
                ? `<div class="progress-track"><div class="progress-fill ${t.status === "done" ? "done" : ""}" style="width: ${pct}%"></div></div>`
                : ""
            }
            ${t.error && t.status === "error" ? `<div class="error-text">${escapeHtml(t.error)}</div>` : ""}
          </article>
        `;
      })
      .join("");
  }

  function formatDate(iso) {
    return iso ? iso.replace("T", " ").slice(0, 16) : "";
  }

  function renderHistory() {
    const q = state.historySearch.trim().toLowerCase();
    const filtered = state.history.filter((item) => {
      if (state.historyFilter !== "all" && item.mode !== state.historyFilter) return false;
      if (!q) return true;
      return (
        (item.title || "").toLowerCase().includes(q) ||
        (item.platform || "").toLowerCase().includes(q) ||
        (item.url || "").toLowerCase().includes(q)
      );
    });

    historyCount.textContent = String(filtered.length);

    if (!filtered.length) {
      historyList.innerHTML = state.history.length
        ? '<div class="empty-state">没有匹配的记录</div>'
        : '<div class="empty-state">解析完成的任务会自动记录在当前浏览器中，方便随时复制链接或重新下载</div>';
      return;
    }

    historyList.innerHTML = filtered
      .map((item) => {
        const meta = [
          `<span>${escapeHtml(formatDate(item.created_at))}</span>`,
          item.filesize ? `<span>${escapeHtml(item.filesize)}</span>` : "",
          item.duration ? `<span>${escapeHtml(item.duration)}</span>` : "",
        ].filter(Boolean);

        return `
          <article class="task-card">
            <div class="task-row">
              <div class="task-main">
                <div class="task-title-line">
                  <span class="platform-pill">${escapeHtml(item.platform)}</span>
                  <span class="mode-pill">${escapeHtml(modeDisplay(item))}</span>
                  <span class="task-title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</span>
                </div>
                <div class="task-meta">${meta.join("")}</div>
              </div>
              <div class="task-actions">
                <button class="ghost-btn" data-action="copy-url" data-url="${escapeHtml(item.url)}">复制链接</button>
                <button class="ghost-btn" data-action="redownload" data-url="${escapeHtml(item.url)}" data-mode="${escapeHtml(item.mode)}" data-quality="${escapeHtml(item.quality)}">重新下载</button>
                <button class="ghost-btn danger-text" data-action="delete-history" data-id="${escapeHtml(item.id)}">删除</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  // Delegated actions
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    const action = btn.dataset.action;

    try {
      if (action === "cancel") {
        await api(`/api/tasks/${btn.dataset.id}/cancel`, { method: "POST", body: "{}" });
      } else if (action === "retry") {
        await api(`/api/tasks/${btn.dataset.id}/retry`, { method: "POST", body: "{}" });
        toast("已重新加入队列");
      } else if (action === "copy-url") {
        await navigator.clipboard.writeText(btn.dataset.url || "");
        toast("已复制原始链接");
      } else if (action === "redownload") {
        await api("/api/downloads", {
          method: "POST",
          body: JSON.stringify({
            url: btn.dataset.url,
            mode: btn.dataset.mode,
            quality: btn.dataset.quality,
          }),
        });
        toast("已重新加入下载队列");
      } else if (action === "delete-history") {
        state.history = state.history.filter((h) => h.id !== btn.dataset.id);
        saveLocalHistory(state.history);
        renderHistory();
      }
    } catch (err) {
      toast(err.message);
    }
  });

  btnClearQueue.addEventListener("click", async () => {
    try {
      await api("/api/tasks/clear", { method: "POST", body: "{}" });
      loadTasks();
    } catch (err) {
      toast(err.message);
    }
  });

  btnClearHistory.addEventListener("click", () => {
    if (!state.history.length) return;
    state.history = [];
    saveLocalHistory([]);
    renderHistory();
    toast("已清空本地记录");
  });

  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-filter]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.historyFilter = btn.dataset.filter;
      renderHistory();
    });
  });

  historySearch.addEventListener("input", () => {
    state.historySearch = historySearch.value;
    renderHistory();
  });

  // SSE live updates scoped to CLIENT_ID
  function connectEvents() {
    const es = new EventSource(`/api/events?cid=${encodeURIComponent(CLIENT_ID)}`);
    es.addEventListener("task", (ev) => {
      try {
        const task = JSON.parse(ev.data);
        state.tasks.set(task.id, task);
        if (!state.taskOrder.includes(task.id)) state.taskOrder.unshift(task.id);
        renderQueue();
        if (task.status === "done") {
          recordHistory(task);
        }
      } catch {}
    });
    es.addEventListener("tasks_cleared", () => loadTasks());
    es.onerror = () => {
      es.close();
      setTimeout(connectEvents, 3000);
    };
  }

  // Init
  setTab("video");
  loadStatus();
  loadTasks();
  renderHistory();
  connectEvents();
})();
