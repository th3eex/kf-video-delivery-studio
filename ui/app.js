/* K&F Video Delivery Studio — Minimalist Desktop Frontend Controller */

const state = {
  versionInfo: null,
  settings: null,
  project: null,
  history: [],
  sampleDetected: {},
  inputs: { video: "", timeline: "", table: "" },
  selectedPresetIds: new Set(),
  activeJobId: null,
  jobStartedAt: null,
  jobPollTimer: null,
  // Logs & update state
  logsLevel: "ALL",
  logsPollTimer: null,
  logsDir: "",
  lastDiagnostics: null,
  lastLogs: [],
  latestUpdate: null,
  updatePollTimer: null,
  // Review state
  reviewLang: "CN",
  reviewRatio: "16:9",
  reviewSubId: null,
  selectedSubIds: new Set(),
  lastSubAnchorId: null,
  reviewShotId: null,
  confirmedVersions: new Set(),
  selectedShotIds: new Set(),
  lastShotAnchorId: null,
  suppressNextShotClick: false,
  syncLayoutAllLangs: true,
  syncShotRatios: true,
  verticalWatermark: true,
  verticalEnding: true,
  onlyWarnings: false,
  activeView: "workspace",
  previewTs: 10.0,
  previewZoom: 1.0,
  previewPanX: 0,
  previewPanY: 0,
  shotPanelCollapsed: false,
  pickPosMode: false,
  previewTimer: null,
  uiSaveTimer: null,
};

const LANGS = ["CN", "US", "DE", "JP", "ES", "IT", "FR"];
const MODE_LABELS = {
  crop: "满屏裁切",
  fit_blur: "完整+模糊底",
  lr_to_tb: "左右→上下分屏",
  custom_scale: "自由缩放",
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

/* Native macOS Swift WKWebView Bridge (gracefully degrades in normal browser) */
const nativeCallbacks = {};
window.__nativeCallback = (cbId, result) => {
  if (nativeCallbacks[cbId]) {
    nativeCallbacks[cbId](result);
    delete nativeCallbacks[cbId];
  }
};

window.__onNativeDrop = async (paths) => {
  if (!paths || !paths.length) return;
  await handleDroppedPaths(paths);
};

function callNative(action, payload = {}) {
  if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.native) {
    return new Promise((resolve) => {
      const cbId = "cb_" + Math.random().toString(36).slice(2, 10);
      nativeCallbacks[cbId] = resolve;
      window.webkit.messageHandlers.native.postMessage({ action, payload, cbId });
    });
  }
  return Promise.resolve(null);
}

async function pickPath(options = {}) {
  const res = await callNative("pickFile", options);
  if (res && res.paths && res.paths.length) return res.paths;
  // Browser fallback prompt
  const manual = window.prompt(options.title || "请输入本地文件或文件夹的绝对路径：");
  return manual ? [manual.trim()] : [];
}

function showToast(msg, duration = 2600) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), duration);
}

async function api(path, body = null) {
  const opts = body !== null
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : { method: "GET" };
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function basename(p) {
  if (!p) return "";
  return p.replace(/\/+$/, "").split("/").pop();
}

function updateUndoButtons(undoMeta) {
  if (!undoMeta) return;
  const uBtn = $("#btn-undo");
  const rBtn = $("#btn-redo");
  if (uBtn) {
    uBtn.disabled = !undoMeta.can_undo;
    uBtn.title = undoMeta.can_undo ? `撤销：${undoMeta.undo_label} (Cmd+Z)` : "暂无可撤销操作";
  }
  if (rBtn) {
    rBtn.disabled = !undoMeta.can_redo;
    rBtn.title = undoMeta.can_redo ? `重做：${undoMeta.redo_label} (Cmd+Shift+Z)` : "暂无可重做操作";
  }
}

async function performUndo() {
  if (!state.project) return;
  try {
    const res = await api("/api/project/undo", {});
    updateUndoButtons(res.undo);
    if (!res.ok) {
      showToast("没有可撤销的步骤");
      return;
    }
    state.project = res.project;
    if (res.saved_at) markAutoSaved(res.saved_at);
    renderProjectSummary();
    renderReviewStage();
    requestPreview(true);
    showToast(`已撤销：${res.action_label}`);
  } catch (e) {
    showToast("撤销失败: " + e.message);
  }
}

async function performRedo() {
  if (!state.project) return;
  try {
    const res = await api("/api/project/redo", {});
    updateUndoButtons(res.undo);
    if (!res.ok) {
      showToast("没有可重做的步骤");
      return;
    }
    state.project = res.project;
    if (res.saved_at) markAutoSaved(res.saved_at);
    renderProjectSummary();
    renderReviewStage();
    requestPreview(true);
    showToast(`已重做：${res.action_label}`);
  } catch (e) {
    showToast("重做失败: " + e.message);
  }
}

function markAutoSaved(ts) {
  const el = $("#autosave-pill");
  if (!el) return;
  el.textContent = ts ? `✓ 已自动保存 ${ts}` : "✓ 已自动保存";
  el.classList.remove("hidden");
}

function persistUiState() {
  clearTimeout(state.uiSaveTimer);
  state.uiSaveTimer = setTimeout(async () => {
    try {
      const res = await api("/api/session/save-ui", {
        activeView: state.activeView,
        reviewLang: state.reviewLang,
        reviewRatio: state.reviewRatio,
        reviewSubId: state.reviewSubId,
        reviewShotId: state.reviewShotId,
        previewTs: state.previewTs,
        syncLayoutAllLangs: state.syncLayoutAllLangs,
        syncShotRatios: state.syncShotRatios,
        verticalWatermark: state.verticalWatermark,
        verticalEnding: state.verticalEnding,
        selectedPresetIds: Array.from(state.selectedPresetIds),
        confirmedVersions: Array.from(state.confirmedVersions),
      });
      if (res && res.saved_at) markAutoSaved(res.saved_at);
    } catch (_) {}
  }, 300);
}

/* Navigation */
function switchView(name, skipPersist = false) {
  state.activeView = name;
  $$(".nav-item[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${name}`));
  const titles = {
    workspace: "素材输入",
    review: "人工校对台",
    queue: "交付与渲染",
    library: "品牌与预设库",
    history: "历史与质检",
  };
  $("#view-title").textContent = titles[name] || "素材输入";
  if (name === "review" && state.project) {
    renderReviewStage();
  }
  if (name === "history") {
    refreshHistory();
  }
  if (!skipPersist) persistUiState();
}

/* Input Slots & Auto Detection */
function updateInputSlotsUI() {
  const map = [
    ["video", "4K 16:9 无字幕母版", "点击选择或拖入 .mp4 / .mov"],
    ["timeline", "FCPXML 工程时间轴", "点击选择或拖入 .fcpxmld / .fcpxml / .srt"],
    ["table", "多语言字幕需求表", "点击选择或拖入 .csv / .xlsx"],
  ];
  let readyCount = 0;
  for (const [k, , placeholder] of map) {
    const val = state.inputs[k];
    const slotEl = $(`.input-slot[data-slot="${k}"]`);
    const valEl = $(`#slot-${k}-val`);
    const tagEl = $(`#slot-${k}-tag`);
    if (val) {
      readyCount++;
      slotEl.classList.add("filled");
      valEl.textContent = basename(val);
      valEl.title = val;
      tagEl.textContent = "已就绪";
    } else {
      slotEl.classList.remove("filled");
      valEl.textContent = placeholder;
      valEl.title = "";
      tagEl.textContent = "待选择";
    }
  }
  $("#btn-parse-project").disabled = readyCount < 3;
}

async function handleDroppedPaths(paths) {
  try {
    const { detected } = await api("/api/detect-inputs", { paths });
    let updated = 0;
    for (const k of ["video", "timeline", "table"]) {
      if (detected[k]) {
        state.inputs[k] = detected[k];
        updated++;
      }
    }
    updateInputSlotsUI();
    if (updated > 0) {
      showToast(`已自动识别 ${updated} 项素材`);
      if (state.inputs.video && state.inputs.timeline && state.inputs.table) {
        await loadProject();
      }
    } else {
      showToast("未在拖入路径中识别到母版、FCPXML 或字幕表");
    }
  } catch (e) {
    showToast("识别失败: " + e.message);
  }
}

async function loadProject(forceFresh = false) {
  const btn = $("#btn-parse-project");
  btn.disabled = true;
  btn.textContent = "解析中...";
  try {
    const prevSig = state.project
      ? `${state.project.video?.path || ""}|${state.project.timeline?.path || ""}|${state.project.table?.path || ""}`
      : "";
    const { project, undo } = await api("/api/project/load", { ...state.inputs, force_fresh: forceFresh });
    const nextSig = `${project.video?.path || ""}|${project.timeline?.path || ""}|${project.table?.path || ""}`;
    state.project = project;
    if (forceFresh || prevSig !== nextSig) {
      state.confirmedVersions = new Set();
    }
    state.reviewSubId = project.subtitles[0]?.id || null;
    state.selectedSubIds = new Set(state.reviewSubId ? [state.reviewSubId] : []);
    state.lastSubAnchorId = state.reviewSubId;
    state.reviewShotId = project.shots[0]?.id || null;
    state.previewTs = project.subtitles[0] ? (project.subtitles[0].start + 0.6) : 5.0;
    syncModePresetSelection(project);
    clampReviewLangToRatio();
    updateUndoButtons(undo);
    renderProjectSummary();
    renderPresetMatrix();
    updateConfirmationUI();
    updateActionBar();
    markAutoSaved();
    persistUiState();
    const modeNote = project.project_mode === "vertical_native"
      ? `（原生竖版 ${project.video.width}×${project.video.height} 直出模式）`
      : "";
    if (forceFresh) {
      showToast(`已从源文件全新重新解析${modeNote}（${project.subtitles.length} 条字幕 · 已清除旧误改缓存）`, 3600);
    } else if (project.draft_restored) {
      showToast(`已自动恢复该项目的历史校对草稿${modeNote}（${project.subtitles.length} 条字幕 · ${project.shots.length} 个镜头）`, 3600);
    } else {
      showToast(`解析完成${modeNote}：${project.subtitles.length} 条字幕 · ${project.shots.length} 个镜头`);
    }
  } catch (e) {
    showToast("解析失败: " + e.message, 4000);
  } finally {
    btn.disabled = !(state.inputs.video && state.inputs.timeline && state.inputs.table);
    btn.textContent = state.project ? "重新解析" : "解析并加载";
  }
}

function isNativeVerticalProject(p = state.project) {
  return Boolean(p && p.project_mode === "vertical_native");
}

function getVisibleLangsForRatio(ratio, p = state.project) {
  if (isNativeVerticalProject(p)) {
    return LANGS;
  }
  if (ratio === "3:4") return ["CN", "US"];
  if (ratio === "9:16") return ["US"];
  return LANGS;
}

function getRequiredReviewVersions(p = state.project) {
  if (!p) return [];
  if (isNativeVerticalProject(p)) {
    const r = p.native_ratio || "9:16";
    return LANGS.map((lang) => ({ key: `${r}:${lang}`, ratio: r, lang, label: `${r} ${lang}` }));
  }
  const items = [];
  for (const ratio of ["16:9", "3:4", "9:16"]) {
    for (const lang of getVisibleLangsForRatio(ratio, p)) {
      items.push({ key: `${ratio}:${lang}`, ratio, lang, label: `${ratio} ${lang}` });
    }
  }
  return items;
}

function getReviewConfirmStatus(p = state.project) {
  const required = getRequiredReviewVersions(p);
  const validKeys = new Set(required.map((x) => x.key));
  let confirmedCount = 0;
  let nextUnconfirmed = null;
  for (const item of required) {
    if (state.confirmedVersions.has(item.key)) {
      confirmedCount++;
    } else if (!nextUnconfirmed) {
      nextUnconfirmed = item;
    }
  }
  // Prune any stale keys from another mode/project
  for (const k of Array.from(state.confirmedVersions)) {
    if (!validKeys.has(k)) state.confirmedVersions.delete(k);
  }
  const total = required.length;
  return {
    required,
    total,
    confirmedCount,
    allConfirmed: total > 0 && confirmedCount === total,
    nextUnconfirmed,
  };
}

function clampReviewLangToRatio() {
  const allowed = getVisibleLangsForRatio(state.reviewRatio);
  if (!allowed.includes(state.reviewLang)) {
    state.reviewLang = allowed[0] || "US";
  }
}

function jumpToReviewVersion(ratio, lang) {
  state.reviewRatio = ratio;
  state.reviewLang = lang;
  clampReviewLangToRatio();
  $$("#preview-ratio-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.ratio === state.reviewRatio));
  switchView("review");
  renderReviewStage();
  requestPreview(true);
  persistUiState();
}

function updateConfirmationUI() {
  const status = getReviewConfirmStatus();
  const curKey = `${state.reviewRatio}:${state.reviewLang}`;
  const curConfirmed = state.confirmedVersions.has(curKey);
  const curLabel = `${state.reviewRatio} ${state.reviewLang}`;

  // 1. Update per-version confirm toggle button
  const verBtn = $("#btn-confirm-version");
  if (verBtn) {
    verBtn.disabled = !state.project;
    verBtn.classList.toggle("confirmed", curConfirmed);
    if (!state.project) {
      verBtn.textContent = "✓ 确认当前版本";
    } else if (curConfirmed) {
      verBtn.textContent = `✓ 已确认 (${curLabel})`;
      verBtn.title = "当前版本已确认，点击可取消确认状态";
    } else {
      const hasMoreAfter = status.total - status.confirmedCount > 1;
      verBtn.textContent = hasMoreAfter ? `✓ 确认 ${curLabel} 并下一项` : `✓ 确认最后一项 (${curLabel})`;
      verBtn.title = "确认当前画幅与语种版本已校对无误";
    }
  }

  // 2. Update "Review Done -> Export" gate button
  const doneBtn = $("#btn-confirm-review");
  if (doneBtn) {
    doneBtn.disabled = !state.project || !status.allConfirmed;
    if (!state.project) {
      doneBtn.textContent = "校对完成 → 去交付导出";
    } else if (status.allConfirmed) {
      doneBtn.textContent = `✓ 全部已确认 (${status.total}/${status.total}) → 去交付导出`;
      doneBtn.title = "所有版本均已人工确认，点击前往交付与渲染";
    } else {
      doneBtn.textContent = `需确认全部版本 (${status.confirmedCount}/${status.total})`;
      doneBtn.title = `还有 ${status.total - status.confirmedCount} 个版本未确认，请逐一确认后再导出`;
    }
  }

  // 3. Update ratio switcher tab progress counters (landscape mode)
  const ratioLabels = {
    "16:9": "16:9 横屏",
    "3:4": "3:4 竖屏",
    "9:16": "9:16 TikTok",
  };
  $$("#preview-ratio-tabs .seg-btn").forEach((btn) => {
    const r = btn.dataset.ratio;
    const langs = getVisibleLangsForRatio(r);
    const done = langs.filter((lg) => state.confirmedVersions.has(`${r}:${lg}`)).length;
    const isComplete = langs.length > 0 && done === langs.length;
    const progHtml = state.project
      ? `<span class="seg-prog ${isComplete ? "done" : ""}">${isComplete ? "✓" : `${done}/${langs.length}`}</span>`
      : "";
    btn.innerHTML = `${ratioLabels[r] || r}${progHtml}`;
  });
}

function getActiveModePresets() {
  if (isNativeVerticalProject()) {
    const raw = state.project.vertical_presets || [];
    return raw.map((p) => ({
      ...p,
      watermark_enabled: state.verticalWatermark,
      ending_enabled: state.verticalEnding,
    }));
  }
  return state.settings?.presets || [];
}

function syncModePresetSelection(project) {
  const isVert = isNativeVerticalProject(project);
  const pool = isVert ? (project.vertical_presets || []) : (state.settings?.presets || []);
  const validIds = new Set(pool.map((p) => p.id));
  const kept = Array.from(state.selectedPresetIds).filter((id) => validIds.has(id));
  if (!kept.length) {
    state.selectedPresetIds = new Set(pool.filter((p) => p.enabled !== false).map((p) => p.id));
  } else {
    state.selectedPresetIds = new Set(kept);
  }
  if (isVert) {
    state.reviewRatio = project.native_ratio || "9:16";
  } else if (state.reviewRatio !== "16:9" && state.reviewRatio !== "3:4" && state.reviewRatio !== "9:16") {
    state.reviewRatio = "16:9";
  }
}

function renderProjectSummary() {
  const p = state.project;
  if (!p) return;

  const isVert = isNativeVerticalProject(p);
  const modeTag = isVert ? ` · 原生竖版 (${p.native_ratio || "9:16"})` : "";
  $("#project-pill").textContent = `${p.video.width}×${p.video.height} · ${p.video.fps}fps · ${p.video.duration}s${modeTag}`;
  $("#project-pill").classList.remove("hidden");
  $("#btn-clear-project").classList.remove("hidden");
  $("#btn-parse-project").textContent = "重新解析";
  $("#btn-parse-project").title = "丢弃旧字幕误改缓存，直接从磁盘上的最新字幕表与 FCPXML 全新重新解析";

  $("#project-meta-bar").classList.remove("hidden");
  $("#input-base-name").value = p.base_name;
  const modePill = $("#meta-mode-pill");
  if (modePill) {
    modePill.textContent = isVert
      ? `原生竖版 7 国直出 (${p.video.width}×${p.video.height} · ${p.native_ratio || "9:16"})`
      : "横版 12 版本交付模式 (16:9 / 3:4 / 9:16)";
  }

  const endTxt = p.timeline.ending_start != null ? `片尾入点 ${p.timeline.ending_start}s` : "片尾自动衔接";
  const wmT = p.timeline.watermark_timing || {};
  const endT = p.timeline.ending_timing || {};
  const fadeNotes = [];
  if (wmT.fade_in > 0.01) fadeNotes.push(`角标渐入${wmT.fade_in}s`);
  if (wmT.fade_out > 0.01) fadeNotes.push(`角标渐出${wmT.fade_out}s`);
  if (endT.fade_in > 0.01) fadeNotes.push(`片尾渐入${endT.fade_in}s`);
  if (endT.fade_out > 0.01) fadeNotes.push(`片尾渐出${endT.fade_out}s`);
  const fadeTxt = fadeNotes.length ? ` · ${fadeNotes.join("/")}` : "";
  const aiTxt = p.has_ai_content
    ? ` · 检测到 AI 标识（自动写入 contains-synthetic-performer）`
    : "";
  $("#meta-stats-text").textContent =
    `${p.subtitles.length} 条字幕 · ${p.shots.length} 个镜头 · ${endTxt}${fadeTxt}${aiTxt}`;

  const errs = p.risk.summary.errors;
  const warns = p.risk.summary.warnings;
  const badge = $("#nav-review-badge");
  const totalAlerts = errs + warns;
  if (totalAlerts > 0) {
    badge.textContent = totalAlerts;
    badge.classList.remove("hidden");
    badge.classList.toggle("error", errs > 0);
  } else {
    badge.classList.add("hidden");
  }

  const riskText = `校对提示：${errs} 个超长/缺译，${warns} 个建议预览`;
  for (const el of [$("#action-risk-hint"), $("#meta-risk-pill")]) {
    if (!el) continue;
    if (totalAlerts > 0) {
      el.textContent = riskText;
      el.classList.remove("hidden");
    } else {
      el.classList.add("hidden");
    }
  }
}

/* Delivery Preset Matrix (12-Version Landscape OR 7-Language Native Vertical) */
function renderPresetMatrix() {
  const isVert = isNativeVerticalProject();
  const presets = getActiveModePresets();
  const titleEl = $("#matrix-card-title");
  const descEl = $("#matrix-card-desc");
  const vertToggles = $("#vertical-global-toggles");

  if (vertToggles) vertToggles.classList.toggle("hidden", !isVert);
  if (isVert) {
    const w = state.project.video.width;
    const h = state.project.video.height;
    const r = state.project.native_ratio || "9:16";
    if (titleEl) titleEl.textContent = `② 原生竖版 7 国交付矩阵（${w}×${h} 原画幅直出）`;
    if (descEl) descEl.textContent = `分辨率与导入竖版母版 100% 一致（${r} 资产自动匹配），严格 < 100MB 自动拉满最高画质；右侧开关一键控制角标与片尾`;
  } else {
    if (titleEl) titleEl.textContent = "② 12 版本交付矩阵";
    if (descEl) descEl.textContent = "默认全选 12 套标准版本；7 国 4K 严格 < 100MB（自动拉满 100MB 内最高画质），自动按语系/画幅匹配角标、片尾及 AI 标识";
  }

  const groups = isVert
    ? [
        {
          key: "native_vertical",
          title: `A. 原生竖版多语言交付（7 国 · ${state.project.video.width}×${state.project.video.height} · < 100MB 最高画质）`,
        },
      ]
    : [
        { key: "4k_multilang", title: "A. 多语言 4K 标准交付版（7 个 · 严格 < 100MB 最高画质）" },
        { key: "b2b", title: "B. B2B 商务版（2 个 · 1080P 英语）" },
        { key: "vertical_3x4", title: "C. 3:4 竖屏社媒版（2 个 · 1500×2000）" },
        { key: "vertical_9x16", title: "D. 9:16 竖屏纯净版（1 个 · 无角标无片尾）" },
      ];
  const wrap = $("#preset-groups-container");
  wrap.innerHTML = "";

  for (const g of groups) {
    const items = presets.filter((x) => x.category === g.key);
    if (!items.length) continue;
    const gEl = document.createElement("div");
    gEl.innerHTML = `<div class="preset-group-title">${g.title}</div><div class="preset-cards"></div>`;
    const cardsEl = gEl.querySelector(".preset-cards");

    for (const p of items) {
      const checked = state.selectedPresetIds.has(p.id);
      const card = document.createElement("label");
      card.className = `preset-chip ${checked ? "checked" : ""}`;
      const tags = [];
      if (p.max_size_mb) tags.push(`<span class="mini-tag limit">&lt; ${p.max_size_mb}MB</span>`);
      tags.push(`<span class="mini-tag">${p.watermark_enabled ? "含角标" : "无角标"}</span>`);
      tags.push(`<span class="mini-tag">${p.ending_enabled ? "含片尾" : "无片尾"}</span>`);
      card.innerHTML = `
        <input type="checkbox" data-pid="${p.id}" ${checked ? "checked" : ""} />
        <div class="preset-info">
          <div class="preset-name">${p.name}</div>
          <div class="preset-sub">${p.width}×${p.height} · ${p.lang}</div>
          <div class="preset-tags">${tags.join("")}</div>
        </div>
      `;
      card.querySelector("input").addEventListener("change", (ev) => {
        if (ev.target.checked) state.selectedPresetIds.add(p.id);
        else state.selectedPresetIds.delete(p.id);
        card.classList.toggle("checked", ev.target.checked);
        updateActionBar();
        persistUiState();
      });
      cardsEl.appendChild(card);
    }
    wrap.appendChild(gEl);
  }
  updateActionBar();
}

function setCardCollapsed(selector, collapsed) {
  const card = $(selector);
  if (!card) return;
  card.classList.toggle("collapsed", Boolean(collapsed));
}

function updateOutputDirDisplay() {
  const root = state.settings?.output_root || "";
  const el = $("#dock-output-path");
  if (el) {
    el.textContent = basename(root) || "未设置";
    el.title = root;
  }
  const btn = $("#btn-pick-output");
  if (btn) {
    btn.title = root ? `当前输出目录：${root}（点击直接更改）` : "点击选择成品输出目录";
  }
}

function updateActionBar() {
  const total = getActiveModePresets().length;
  const n = state.selectedPresetIds.size;
  const hasProj = Boolean(state.project);
  const confirmStatus = getReviewConfirmStatus();
  const badge = $("#matrix-selected-badge");
  if (badge) {
    badge.textContent = `已选 ${n}/${total}`;
    badge.classList.toggle("muted", n === 0);
  }
  updateOutputDirDisplay();

  const renderBtn = $("#btn-start-render");
  const confirmHint = $("#action-confirm-hint");
  if (!hasProj) {
    renderBtn.disabled = true;
    renderBtn.textContent = "▶ 一键批量生成所选版本";
    $("#action-summary").textContent = "请先在「素材输入」拖入 3 个素材文件并解析";
    if (confirmHint) confirmHint.classList.add("hidden");
  } else if (!confirmStatus.allConfirmed) {
    const remaining = confirmStatus.total - confirmStatus.confirmedCount;
    renderBtn.disabled = true;
    renderBtn.textContent = `🔒 需先确认全部版本 (${confirmStatus.confirmedCount}/${confirmStatus.total})`;
    $("#action-summary").textContent = `已选 ${n}/${total} 个交付版本`;
    if (confirmHint) {
      const nxt = confirmStatus.nextUnconfirmed;
      confirmHint.textContent = `⚠ 尚有 ${remaining} 个版本未校对确认（点击前往：${nxt ? nxt.label : "人工校对台"}）`;
      confirmHint.classList.remove("hidden", "ok");
    }
  } else {
    renderBtn.disabled = n === 0;
    renderBtn.textContent = "▶ 一键批量生成所选版本";
    $("#action-summary").textContent = `已选 ${n}/${total} 个交付版本`;
    if (confirmHint) {
      confirmHint.textContent = `✓ 全部 ${confirmStatus.total} 个版本已校对确认`;
      confirmHint.classList.remove("hidden");
      confirmHint.classList.add("ok");
    }
  }
}

/* Batch Render & Live Queue Polling */
async function startRenderJob() {
  const ids = Array.from(state.selectedPresetIds);
  if (!ids.length || !state.project) return;
  const confirmStatus = getReviewConfirmStatus();
  if (!confirmStatus.allConfirmed) {
    const nxt = confirmStatus.nextUnconfirmed;
    showToast(`请先在人工校对台确认全部 ${confirmStatus.total} 个版本（当前已完成 ${confirmStatus.confirmedCount}/${confirmStatus.total}）`, 3600);
    if (nxt) jumpToReviewVersion(nxt.ratio, nxt.lang);
    return;
  }
  const baseName = $("#input-base-name").value.trim() || state.project.base_name;

  try {
    $("#btn-start-render").disabled = true;
    const { job } = await api("/api/jobs/start", {
      preset_ids: ids,
      base_name: baseName,
      output_dir: state.settings.output_root,
      vertical_watermark: state.verticalWatermark,
      vertical_ending: state.verticalEnding,
    });
    state.activeJobId = job.job_id;
    state.jobStartedAt = Date.now();
    renderJobQueue(job);
    // Smart auto-collapse: fold the preset matrix to a compact summary row and expand the live queue!
    setCardCollapsed("#matrix-collapse-card", true);
    setCardCollapsed("#queue-collapse-card", false);
    if (state.activeView !== "queue") switchView("queue");
    const qView = $("#view-queue");
    if (qView) qView.scrollTo({ top: 0, behavior: "smooth" });
    showToast(`已启动 ${job.total} 个版本并发渲染`);
    startPollingJob(job.job_id);
  } catch (e) {
    showToast("启动渲染失败: " + e.message, 4000);
    updateActionBar();
  }
}

function startPollingJob(jobId) {
  clearInterval(state.jobPollTimer);
  state.jobPollTimer = setInterval(async () => {
    try {
      const { job } = await api(`/api/jobs?job_id=${jobId}`);
      renderJobQueue(job);
      if (job.status !== "running") {
        clearInterval(state.jobPollTimer);
        updateActionBar();
        let aiSummary = "";
        if (job.ai_tag_required) {
          aiSummary = job.ai_tag_failed_count === 0
            ? ` · AI 标签 ${job.ai_tag_verified_count}/${job.completed} 验证成功`
            : ` · ⚠ AI 标签 ${job.ai_tag_failed_count} 个写入失败`;
        }
        const msg = job.failed === 0
          ? `全部 ${job.completed} 个版本交付完成${aiSummary}`
          : `交付完成：成功 ${job.completed} 个，失败 ${job.failed} 个${aiSummary}`;
        showToast(msg, 5000);
        callNative("notify", { title: "K&F Video Delivery Studio", body: msg });
      }
    } catch (_) {}
  }, 600);
}

function renderJobQueue(job) {
  $("#queue-empty").classList.add("hidden");
  $("#queue-body").classList.remove("hidden");

  const doneCount = job.completed + job.failed;
  const sumPct = job.task_order.reduce((acc, pid) => acc + (job.tasks[pid]?.progress || 0), 0);
  const overallPct = Math.round(sumPct / Math.max(1, job.total));

  // Sidebar live progress badge
  const qBadge = $("#nav-queue-badge");
  qBadge.classList.remove("hidden", "done", "error");
  qBadge.textContent = `${job.completed}/${job.total}`;
  if (job.status === "done") qBadge.classList.add("done");
  else if (job.status === "done_with_errors") qBadge.classList.add("error");

  const statusText = job.status === "running"
    ? `③ 渲染队列 · 正在并发渲染`
    : (job.failed === 0 ? `③ 渲染队列 · 全部交付完成` : `③ 渲染队列 · 交付结束`);
  $("#queue-title").textContent = statusText;
  const qPill = $("#queue-status-pill");
  if (qPill) {
    qPill.classList.remove("muted", "ok", "err");
    if (job.status === "running") {
      qPill.textContent = `进行中 ${job.completed}/${job.total} · ${overallPct}%`;
    } else if (job.failed === 0) {
      qPill.textContent = `✓ 已完成 ${job.completed}/${job.total}`;
      qPill.classList.add("ok");
    } else {
      qPill.textContent = `成功 ${job.completed} / 失败 ${job.failed}`;
      qPill.classList.add("err");
    }
  }
  let descExtra = "";
  if (job.ai_tag_required) {
    descExtra = job.ai_tag_failed_count > 0
      ? `  |  ⚠ AI 元数据标签：成功 ${job.ai_tag_verified_count}，失败 ${job.ai_tag_failed_count}`
      : `  |  ✓ AI 元数据标签 (contains-synthetic-performer)：${job.ai_tag_verified_count}/${job.total} 已验证`;
  }
  $("#queue-desc").textContent = `输出目录：${job.output_dir}${descExtra}`;

  const fill = $("#queue-overall-fill");
  fill.style.width = `${overallPct}%`;
  fill.classList.toggle("done", job.status === "done");
  fill.classList.toggle("failed", job.status === "done_with_errors");
  $("#queue-overall-pct").textContent = `${overallPct}% · 已完成 ${doneCount}/${job.total}`;

  if (state.jobStartedAt) {
    const elapsedSec = Math.floor((Date.now() - state.jobStartedAt) / 1000);
    const mm = String(Math.floor(elapsedSec / 60)).padStart(2, "0");
    const ss = String(elapsedSec % 60).padStart(2, "0");
    $("#queue-overall-time").textContent = job.status === "running" ? `已用 ${mm}:${ss}` : `总耗时 ${mm}:${ss}`;
  }

  const openDirBtn = $("#btn-open-job-dir");
  const openQaBtn = $("#btn-open-qa-csv");
  openDirBtn.classList.remove("hidden");
  openDirBtn.onclick = () => openInFinder(job.output_dir);
  if (job.report_path) {
    openQaBtn.classList.remove("hidden");
    openQaBtn.onclick = () => openInFinder(job.report_path);
  } else {
    openQaBtn.classList.add("hidden");
  }

  const list = $("#queue-list");
  list.innerHTML = "";
  for (const pid of job.task_order) {
    const t = job.tasks[pid];
    const row = document.createElement("div");
    row.className = "queue-row";
    const fillCls = t.status === "done" ? "done" : (t.status === "failed" ? "failed" : "");
    let sizeHtml = "—";
    let sizeCls = "";
    if (t.size_mb != null) {
      sizeHtml = `${t.size_mb} MB`;
      sizeCls = t.qa_passed ? "ok" : "err";
    } else if (t.status === "failed") {
      sizeHtml = "失败";
      sizeCls = "err";
    }
    let aiPill = `<span class="ai-pill muted">—</span>`;
    if (t.ai_metadata) {
      if (t.ai_metadata.required) {
        aiPill = t.ai_metadata.verified
          ? `<span class="ai-pill ok" title="${escapeHtml(t.ai_metadata.message)}">AI标签 ✓</span>`
          : `<span class="ai-pill err" title="${escapeHtml(t.ai_metadata.message)}">AI标签 失败</span>`;
      } else {
        aiPill = `<span class="ai-pill muted" title="无需写入">无AI</span>`;
      }
    } else if (job.ai_tag_required && t.status !== "failed") {
      aiPill = `<span class="ai-pill muted">待写AI标</span>`;
    }
    const locateBtn = t.output_path
      ? `<button class="btn btn-ghost btn-xs" data-locate>定位</button>`
      : `<span></span>`;
    row.innerHTML = `
      <div>
        <div class="q-name">${t.name}</div>
        <div class="q-res">${t.resolution}${t.max_size_mb ? ` · 限 ${t.max_size_mb}MB` : ""}</div>
      </div>
      <div class="progress-track"><div class="progress-fill ${fillCls}" style="width:${t.progress}%"></div></div>
      <div class="q-stage" title="${escapeHtml(t.error || (t.qa_issues || []).join('; '))}">${t.stage}</div>
      ${aiPill}
      <div class="q-size ${sizeCls}">${sizeHtml}</div>
      ${locateBtn}
    `;
    const btn = row.querySelector("[data-locate]");
    if (btn) btn.onclick = () => openInFinder(t.output_path);
    list.appendChild(row);
  }
}

/* ============================================================
   VIEW 2: HUMAN REVIEW & REAL-TIME PREVIEW + PER-SHOT REFRAME
   ============================================================ */
function getSelectedSubIds() {
  const subs = state.project?.subtitles || [];
  const valid = new Set(subs.map((s) => s.id));
  const list = Array.from(state.selectedSubIds).filter((id) => valid.has(id));
  if (list.length) return list;
  return state.reviewSubId && valid.has(state.reviewSubId) ? [state.reviewSubId] : [];
}

function getEffectiveSubAlign(sub, rl, ratio) {
  if (rl && rl.align) return rl.align;
  if (rl && rl.snap_preset) {
    if (rl.snap_preset.endsWith("-left")) return "left";
    if (rl.snap_preset.endsWith("-right")) return "right";
    return "center";
  }
  if (ratio === "3:4" || ratio === "9:16") {
    return isNativeVerticalProject() ? (sub.align || "left") : "center";
  }
  return sub.align || "left";
}

function getRatioLayoutOverride(sub, lang, ratio) {
  const ov = sub?.overrides?.[lang] || {};
  if (ov.layouts && typeof ov.layouts === "object") {
    return ov.layouts[ratio] || {};
  }
  // Backward compat for legacy flat overrides: apply strictly to 16:9 only
  return ratio === "16:9" ? ov : {};
}

function renderReviewStage() {
  const p = state.project;
  if (!p) {
    $("#review-empty").classList.remove("hidden");
    $("#review-body").classList.add("hidden");
    return;
  }
  $("#review-empty").classList.add("hidden");
  $("#review-body").classList.remove("hidden");

  // 1. Language tabs filtered by active ratio (3:4 -> CN/US only; 9:16 -> US only; 16:9 / native vertical -> all 7)
  clampReviewLangToRatio();
  const visibleLangs = getVisibleLangsForRatio(state.reviewRatio);
  const tabsEl = $("#review-lang-tabs");
  tabsEl.innerHTML = "";
  for (const lg of visibleLangs) {
    const cnt = p.risk.summary.per_lang[lg] || { safe: 0, warn: 0, error: 0 };
    const level = cnt.error > 0 ? "error" : (cnt.warn > 0 ? "warn" : "safe");
    const alerts = cnt.error + cnt.warn;
    const isConfirmed = state.confirmedVersions.has(`${state.reviewRatio}:${lg}`);
    const btn = document.createElement("button");
    btn.className = `lang-tab ${state.reviewLang === lg ? "active" : ""} ${isConfirmed ? "confirmed" : ""}`;
    const checkHtml = isConfirmed ? `<span class="ver-check" title="该版本已确认">✓</span>` : "";
    btn.innerHTML = `<span class="dot ${level}"></span><span>${lg}</span>${alerts ? `<span>(${alerts})</span>` : ""}${checkHtml}`;
    btn.onclick = () => {
      state.reviewLang = lg;
      renderReviewStage();
      requestPreview(true);
      persistUiState();
    };
    tabsEl.appendChild(btn);
  }
  updateConfirmationUI();
  updateActionBar();

  // 2. Subtitle items list (supports Cmd+Click multi-select, Shift+Click range select, Select All)
  const listEl = $("#review-sub-list");
  listEl.innerHTML = "";
  const lg = state.reviewLang;
  const visibleSubs = p.subtitles.filter((s) => {
    if (!state.onlyWarnings) return true;
    const r = p.risk.matrix[s.id]?.[lg];
    return r && r.risk_level !== "safe";
  });

  // Keep selectedSubIds valid; always at least active reviewSubId selected when project has subtitles
  const allSubIds = new Set(p.subtitles.map((s) => s.id));
  state.selectedSubIds = new Set(Array.from(state.selectedSubIds).filter((id) => allSubIds.has(id)));
  if (!state.selectedSubIds.size && state.reviewSubId && allSubIds.has(state.reviewSubId)) {
    state.selectedSubIds.add(state.reviewSubId);
  } else if (!state.selectedSubIds.size && p.subtitles.length) {
    state.reviewSubId = p.subtitles[0].id;
    state.selectedSubIds.add(state.reviewSubId);
  }
  const subSelCount = state.selectedSubIds.size;
  const isMultiSub = subSelCount > 1;

  const selSummaryEl = $("#sub-sel-summary");
  if (selSummaryEl) {
    selSummaryEl.classList.toggle("multi", isMultiSub);
    selSummaryEl.textContent = isMultiSub
      ? `已多选 ${subSelCount} 条 · 批量模式`
      : `共 ${visibleSubs.length} 条 · Cmd/Shift 多选`;
  }
  const allSubBtn = $("#btn-select-all-subs");
  if (allSubBtn) {
    allSubBtn.textContent = visibleSubs.length > 1 && visibleSubs.every((s) => state.selectedSubIds.has(s.id))
      ? "取消全选"
      : "全选";
  }
  const clearSubSelBtn = $("#btn-clear-sub-sel");
  if (clearSubSelBtn) clearSubSelBtn.classList.toggle("hidden", !isMultiSub);

  if (!visibleSubs.length) {
    listEl.innerHTML = `<div style="padding:28px;text-align:center;color:var(--text-2)">当前语种全部字幕均为 🟢 安全状态，无预警项</div>`;
  }

  for (const sub of visibleSubs) {
    const r = p.risk.matrix[sub.id]?.[lg] || { wrapped_text: sub.texts[lg] || "", risk_level: "safe", risk_reasons: [] };
    const isEnabled = sub.enabled !== false;
    const isSel = state.selectedSubIds.has(sub.id);
    const item = document.createElement("div");
    item.className = `sub-item ${state.reviewSubId === sub.id ? "active" : ""} ${isMultiSub && isSel ? "multi-selected" : ""} ${isEnabled ? "" : "disabled-sub"}`;
    const coTag = (sub.concurrent_count || 1) >= 2
      ? `<span class="co-badge" title="分屏同屏双字幕，将同时保留显示">同屏×${sub.concurrent_count}</span>`
      : "";
    const fi = Number(sub.fade_in || 0);
    const fo = Number(sub.fade_out || 0);
    const fadeParts = [];
    if (fi > 0.01) fadeParts.push(`入${fi.toFixed(2)}s`);
    if (fo > 0.01) fadeParts.push(`出${fo.toFixed(2)}s`);
    const fadeTag = fadeParts.length
      ? `<span class="fade-badge" title="已自动保留 FCPXML 字幕淡入淡出">${fadeParts.join("/")}</span>`
      : "";
    const noteHtml = isEnabled && r.risk_reasons.length
      ? `<div class="sub-risk-note ${r.risk_level}">${r.risk_reasons.join(" · ")}</div>`
      : "";
    const multiMark = isMultiSub && isSel ? `<span class="ver-check" style="margin-right:4px">✓</span>` : "";
    item.innerHTML = `
      <div class="sub-item-head">
        <span>${multiMark}#${sub.index} · ${sub.start.toFixed(2)}s - ${sub.end.toFixed(2)}s ${coTag}${fadeTag}</span>
        <span>${isEnabled ? `<span class="dot ${r.risk_level}"></span> ${r.line_count || 1}行 · ${r.auto_scale_pct || 100}%` : "已跳过"}</span>
      </div>
      <div class="sub-item-text">${escapeHtml(r.wrapped_text || "(空)")}</div>
      ${noteHtml}
    `;
    item.onmousedown = (ev) => {
      if (ev.shiftKey || ev.metaKey || ev.ctrlKey) {
        ev.preventDefault();
      }
    };
    item.onclick = (ev) => {
      if (ev.shiftKey && state.lastSubAnchorId) {
        const aIdx = visibleSubs.findIndex((x) => x.id === state.lastSubAnchorId);
        const bIdx = visibleSubs.findIndex((x) => x.id === sub.id);
        if (aIdx >= 0 && bIdx >= 0) {
          const lo = Math.min(aIdx, bIdx);
          const hi = Math.max(aIdx, bIdx);
          if (!ev.metaKey && !ev.ctrlKey) state.selectedSubIds.clear();
          for (let k = lo; k <= hi; k++) state.selectedSubIds.add(visibleSubs[k].id);
        } else {
          state.selectedSubIds = new Set([sub.id]);
        }
        state.reviewSubId = sub.id;
      } else if (ev.metaKey || ev.ctrlKey) {
        if (state.selectedSubIds.has(sub.id) && state.selectedSubIds.size > 1) {
          state.selectedSubIds.delete(sub.id);
          if (state.reviewSubId === sub.id) {
            state.reviewSubId = Array.from(state.selectedSubIds)[0];
          }
        } else {
          state.selectedSubIds.add(sub.id);
          state.reviewSubId = sub.id;
        }
        state.lastSubAnchorId = sub.id;
      } else {
        state.selectedSubIds = new Set([sub.id]);
        state.lastSubAnchorId = sub.id;
        state.reviewSubId = sub.id;
      }
      const focusSub = p.subtitles.find((s) => s.id === state.reviewSubId) || sub;
      state.previewTs = Math.min(p.video.duration - 0.1, focusSub.start + Math.min(0.6, focusSub.duration / 2));
      $("#rng-timeline").value = state.previewTs.toFixed(1);
      syncActiveShotToTs(state.previewTs);
      renderReviewStage();
      requestPreview(true);
      persistUiState();
    };
    listEl.appendChild(item);
  }

  // 3. Populate selected subtitle editor (supports single & multi-select batch editing!)
  const curSub = p.subtitles.find((s) => s.id === state.reviewSubId) || p.subtitles[0];
  if (curSub) {
    state.reviewSubId = curSub.id;
    $("#sub-editor-panel").classList.remove("hidden");
    const ov = curSub.overrides?.[lg] || {};
    const rl = getRatioLayoutOverride(curSub, lg, state.reviewRatio);
    const riskEntry = p.risk.matrix[curSub.id]?.[lg];
    $("#editor-sub-label").textContent = isMultiSub
      ? `批量编辑 · 已选 ${subSelCount} 条 (${lg} · ${state.reviewRatio})`
      : `第 ${curSub.index} 条 (${lg} · ${state.reviewRatio})${curSub.table_row_index ? ` · 表第${curSub.table_row_index}行` : " · 独立项"}`;
    $("#chk-sub-enabled").checked = curSub.enabled !== false;
    $("#inp-sub-start").value = curSub.start.toFixed(2);
    $("#inp-sub-end").value = curSub.end.toFixed(2);
    $("#inp-sub-start").disabled = isMultiSub;
    $("#inp-sub-end").disabled = isMultiSub;
    $("#inp-sub-fi").value = Number(curSub.fade_in || 0).toFixed(2);
    $("#inp-sub-fo").value = Number(curSub.fade_out || 0).toFixed(2);
    const edText = $("#editor-text");
    edText.disabled = isMultiSub;
    edText.value = isMultiSub
      ? `已多选 ${subSelCount} 条字幕：下方文字对齐、贴齐安全框、字号/微调、淡入淡出、启用与一键继承将批量生效`
      : (ov.text !== undefined ? ov.text : (riskEntry?.wrapped_text || curSub.texts[lg] || ""));
    const fScale = rl.font_scale ?? 1.0;
    $("#rng-font-scale").value = fScale;
    $("#lbl-font-scale").textContent = `${Math.round(fScale * 100)}%`;
    const ox = rl.offset_x_pct ?? 0.0;
    const oy = rl.offset_y_pct ?? 0.0;
    $("#rng-off-x").value = ox;
    $("#lbl-off-x").textContent = `${Math.round(ox * 100)}%`;
    $("#rng-off-y").value = oy;
    $("#lbl-off-y").textContent = `${Math.round(oy * 100)}%`;

    // Update follow-16:9 toggle bar (visible in 3:4 / 9:16 landscape reframe mode)
    const isVertReframe = !isNativeVerticalProject() && (state.reviewRatio === "3:4" || state.reviewRatio === "9:16");
    const f16Bar = $("#follow-16x9-bar");
    const f16Btn = $("#btn-follow-16x9");
    if (f16Bar) f16Bar.classList.toggle("hidden", !isVertReframe);
    if (f16Btn && isVertReframe) {
      const selSubsForF16 = p.subtitles.filter((s) => state.selectedSubIds.has(s.id));
      const allFollow = selSubsForF16.length > 0 && selSubsForF16.every((s) => Boolean(getRatioLayoutOverride(s, lg, state.reviewRatio).follow_16x9));
      f16Btn.classList.toggle("active", allFollow);
      const scopeTxt = state.reviewRatio === "3:4"
        ? (state.syncShotRatios ? "3:4→9:16 同步" : "仅 3:4")
        : "仅 9:16，不影响 3:4";
      if (isMultiSub) {
        f16Btn.textContent = allFollow
          ? `✓ 已批量跟随 16:9 位置与比例（${subSelCount} 条 · 点击取消）`
          : `📐 批量让 ${subSelCount} 条跟随 16:9 位置与比例（${scopeTxt}）`;
      } else {
        f16Btn.textContent = allFollow
          ? "✓ 已跟随 16:9 位置与比例（点击恢复默认）"
          : `📐 跟随 16:9 位置与比例（${scopeTxt}）`;
      }
    }

    // Update alignment buttons highlight
    const selSubs = p.subtitles.filter((s) => state.selectedSubIds.has(s.id));
    const selAligns = selSubs.map((s) => getEffectiveSubAlign(s, getRatioLayoutOverride(s, lg, state.reviewRatio), state.reviewRatio));
    const activeAlign = selAligns.length && selAligns.every((a) => a === selAligns[0]) ? selAligns[0] : "";
    $("#btn-follow-16x9").onclick = () => {
    if (!state.project) return;
    const targetIds = getSelectedSubIds();
    if (!targetIds.length) return;
    const lg = state.reviewLang;
    const selSubs = state.project.subtitles.filter((s) => targetIds.includes(s.id));
    const allFollow = selSubs.length > 0 && selSubs.every((s) => Boolean(getRatioLayoutOverride(s, lg, state.reviewRatio).follow_16x9));
    const nextVal = !allFollow;
    $("#rng-font-scale").value = "1";
    $("#lbl-font-scale").textContent = "100%";
    $("#rng-off-x").value = "0";
    $("#lbl-off-x").textContent = "0%";
    $("#rng-off-y").value = "0";
    $("#lbl-off-y").textContent = "0%";
    const syncTo916 = state.reviewRatio === "3:4" && state.syncShotRatios;
    saveCurrentSubtitleEdit({ follow_16x9: nextVal, sync_vertical_ratios: syncTo916 });
    const countTxt = targetIds.length > 1 ? `已选 ${targetIds.length} 条字幕` : "当前字幕";
    const ratioNote = syncTo916 ? "已同步至 9:16" : `仅作用于 ${state.reviewRatio}，不影响 3:4`;
    showToast(
      nextVal
        ? `📐 ${countTxt}已按 16:9 画面精确位置与比例等比缩放（${ratioNote}，可继续微调）`
        : `${countTxt}已取消跟随 16:9（${ratioNote}）`,
      3000
    );
  };

  $$("#align-preset-btns .align-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.align === activeAlign);
    });

    const activeSnap = isMultiSub ? "" : (rl.snap_preset || "");
    $$("#snap-preset-btns .snap-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.snap === activeSnap);
    });
    const multiAlignBar = $("#multi-align-bar");
    if (multiAlignBar) multiAlignBar.classList.toggle("hidden", !isMultiSub);

    const inhIntl = $("#btn-inherit-intl");
    const inhAll = $("#btn-inherit-all");
    if (inhIntl) inhIntl.textContent = isMultiSub ? `批量同步 ${subSelCount} 条至海外 6 语种` : "同步至海外 6 语种";
    if (inhAll) inhAll.textContent = isMultiSub ? `批量同步 ${subSelCount} 条至全 7 语种` : "同步至全 7 语种";
  }

  // 4. Scrubber range & Per-Shot Vertical Filmstrip
  const maxDur = (p.timeline.ending_start != null ? p.timeline.ending_start + 4.0 : p.video.duration + 2.5);
  $("#rng-timeline").max = maxDur.toFixed(1);
  $("#rng-timeline").value = state.previewTs.toFixed(1);
  $("#preview-ts-label").textContent = formatTs(state.previewTs);

  renderShotPanel();
  requestPreview(false);
}

function syncActiveShotToTs(ts) {
  if (!state.project) return;
  const hit = state.project.shots.find((s) => ts >= s.start && ts <= s.end);
  if (hit) {
    state.reviewShotId = hit.id;
    if (state.selectedShotIds.size <= 1) {
      state.selectedShotIds = new Set([hit.id]);
      state.lastShotAnchorId = hit.id;
    }
  }
}

function getSelectedShotIds() {
  const shots = state.project?.shots || [];
  const validIds = new Set(shots.map((s) => s.id));
  const cleaned = Array.from(state.selectedShotIds).filter((id) => validIds.has(id));
  if (cleaned.length) return cleaned;
  if (state.reviewShotId && validIds.has(state.reviewShotId)) return [state.reviewShotId];
  return shots[0] ? [shots[0].id] : [];
}

function getShotCfgForRatio(sh, ratio = state.reviewRatio) {
  const rk = ratio === "9:16" ? "9:16" : "3:4";
  const rmap = sh?.ratios;
  if (rmap && typeof rmap === "object" && rmap[rk] && typeof rmap[rk] === "object") {
    const c = rmap[rk];
    return {
      mode: c.mode || sh.mode || "crop",
      offset_x: Number(c.offset_x ?? sh.offset_x ?? 0),
      scale: Number(c.scale ?? sh.scale ?? 1),
    };
  }
  return {
    mode: sh?.mode || "crop",
    offset_x: Number(sh?.offset_x ?? 0),
    scale: Number(sh?.scale ?? 1),
  };
}

function isShotIndependent(sh) {
  const a = getShotCfgForRatio(sh, "3:4");
  const b = getShotCfgForRatio(sh, "9:16");
  return a.mode !== b.mode
    || Math.abs(a.offset_x - b.offset_x) > 0.005
    || Math.abs(a.scale - b.scale) > 0.005;
}

function renderShotPanel() {
  const panel = $("#shot-reframe-panel");
  const isNativeVert = isNativeVerticalProject();
  const ratioTabs = $("#preview-ratio-tabs");
  const nativePill = $("#native-ratio-pill");
  if (ratioTabs) ratioTabs.classList.toggle("hidden", isNativeVert);
  if (nativePill) {
    nativePill.classList.toggle("hidden", !isNativeVert);
    if (isNativeVert) {
      nativePill.textContent = `原生竖版 ${state.project.video.width}×${state.project.video.height} (${state.project.native_ratio || "9:16"})`;
    }
  }
  const isVert = !isNativeVert && (state.reviewRatio === "3:4" || state.reviewRatio === "9:16");
  const rightCard = $(".review-right");
  panel.classList.toggle("hidden", !isVert);
  panel.classList.toggle("collapsed", Boolean(state.shotPanelCollapsed));
  if (rightCard) {
    rightCard.classList.toggle("has-open-shots", isVert && !state.shotPanelCollapsed);
  }
  const toggleBtn = $("#btn-toggle-shot-panel");
  if (toggleBtn) {
    toggleBtn.textContent = state.shotPanelCollapsed ? "▸ 展开镜头" : "▾ 收起镜头";
  }
  if (!isVert || !state.project) return;

  const shots = state.project.shots || [];
  let activeShot = shots.find((s) => s.id === state.reviewShotId) || shots[0];
  if (!activeShot) return;
  state.reviewShotId = activeShot.id;

  // Keep selectedShotIds valid; always at least activeShot selected
  const validSet = new Set(shots.map((s) => s.id));
  state.selectedShotIds = new Set(Array.from(state.selectedShotIds).filter((id) => validSet.has(id)));
  if (!state.selectedShotIds.size) state.selectedShotIds.add(activeShot.id);
  const selCount = state.selectedShotIds.size;
  const isMulti = selCount > 1;

  const curRatio = state.reviewRatio === "9:16" ? "9:16" : "3:4";
  const is916 = curRatio === "9:16";
  const syncWrap = $("#sync-shot-chip-wrap");
  const syncChk = $("#chk-sync-shot-ratios");
  const indepPill = $("#shot-916-indep-pill");
  const inheritBtn = $("#btn-inherit-shot-3x4");
  if (syncWrap) syncWrap.classList.toggle("hidden", is916);
  if (indepPill) indepPill.classList.toggle("hidden", !is916);
  if (inheritBtn) inheritBtn.classList.toggle("hidden", !is916);
  if (syncChk) {
    syncChk.checked = state.syncShotRatios;
    if (syncWrap) syncWrap.classList.toggle("unlinked", !state.syncShotRatios);
  }

  const titleEl = $(".shot-panel-title");
  if (titleEl) {
    const selHtml = isMulti ? `<span class="shot-sel-pill">已选 ${selCount} 个 · 批量操作</span>` : "";
    const linkDesc = is916
      ? "继承自 3:4 · 单独修改不影响 3:4"
      : (state.syncShotRatios ? "3:4 自动同步至 9:16" : "仅修改 3:4");
    titleEl.innerHTML = `按 FCPXML 镜头分段构图（共 ${shots.length} 个镜头 · ${linkDesc}）${selHtml}`;
  }
  const allBtn = $("#btn-select-all-shots");
  if (allBtn) {
    allBtn.textContent = selCount >= shots.length && shots.length > 1 ? "取消全选" : "全选镜头";
  }

  // Update mode buttons (highlight when all selected shots share the same mode in current ratio)
  const activeCfg = getShotCfgForRatio(activeShot, curRatio);
  const selectedShots = shots.filter((s) => state.selectedShotIds.has(s.id));
  const selectedCfgs = selectedShots.map((s) => getShotCfgForRatio(s, curRatio));
  const allSameMode = selectedCfgs.length > 0 && selectedCfgs.every((c) => c.mode === selectedCfgs[0].mode);
  const displayMode = allSameMode ? selectedCfgs[0].mode : (isMulti ? "" : activeCfg.mode);
  $$("#active-shot-controls .mode-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === displayMode);
  });

  // Update shot slider (offset_x for crop, scale for custom_scale, hidden for fit_blur & lr_to_tb)
  const sliderRow = $("#shot-slider-row");
  const slider = $("#rng-shot-val");
  const targetPrefix = isMulti ? `已选 ${selCount} 个镜头 ` : `镜头 #${activeShot.index} `;
  if (activeCfg.mode === "crop") {
    sliderRow.classList.remove("hidden");
    slider.min = "-1";
    slider.max = "1";
    slider.step = "0.05";
    slider.value = activeCfg.offset_x;
    $("#shot-slider-label").innerHTML = `${targetPrefix}水平焦点偏移（左←中→右）：<span id="lbl-shot-val" class="resettable-val" title="双击归零 (0%)">${Math.round(activeCfg.offset_x * 100)}%</span>`;
  } else if (activeCfg.mode === "custom_scale") {
    sliderRow.classList.remove("hidden");
    slider.min = "0.55";
    slider.max = "1.0";
    slider.step = "0.03";
    slider.value = activeCfg.scale;
    $("#shot-slider-label").innerHTML = `${targetPrefix}画面缩放比例：<span id="lbl-shot-val" class="resettable-val" title="双击恢复默认 (100%)">${Math.round(activeCfg.scale * 100)}%</span>`;
  } else {
    sliderRow.classList.add("hidden");
  }

  // Render filmstrip cards
  const strip = $("#shot-filmstrip");
  strip.innerHTML = "";
  for (const sh of shots) {
    const isSel = state.selectedShotIds.has(sh.id);
    const isAct = sh.id === activeShot.id;
    const scfg = getShotCfgForRatio(sh, curRatio);
    const indepHtml = isShotIndependent(sh)
      ? `<span class="shot-indep-tag" title="该镜头在 3:4 与 9:16 中使用了独立构图">独立</span>`
      : "";
    const card = document.createElement("div");
    card.className = `shot-card${isSel ? " selected" : ""}${isAct ? " active" : ""}`;
    card.dataset.shotId = sh.id;
    card.innerHTML = `
      <span class="shot-check">✓</span>
      <img class="shot-thumb" draggable="false" src="${sh.thumb_url}" alt="${escapeHtml(sh.name)}" />
      <div class="shot-card-meta">
        <div class="shot-card-time">#${sh.index} · ${sh.start.toFixed(1)}-${sh.end.toFixed(1)}s</div>
        <div class="shot-card-mode"><span>${MODE_LABELS[scfg.mode] || scfg.mode}</span>${indepHtml}</div>
      </div>
    `;
    card.onclick = (ev) => {
      if (state.suppressNextShotClick) {
        state.suppressNextShotClick = false;
        return;
      }
      if (ev.shiftKey && state.lastShotAnchorId) {
        const aIdx = shots.findIndex((x) => x.id === state.lastShotAnchorId);
        const bIdx = shots.findIndex((x) => x.id === sh.id);
        if (aIdx >= 0 && bIdx >= 0) {
          const lo = Math.min(aIdx, bIdx);
          const hi = Math.max(aIdx, bIdx);
          if (!(ev.metaKey || ev.ctrlKey)) state.selectedShotIds.clear();
          for (let i = lo; i <= hi; i++) state.selectedShotIds.add(shots[i].id);
        }
      } else if (ev.metaKey || ev.ctrlKey) {
        if (state.selectedShotIds.has(sh.id)) {
          if (state.selectedShotIds.size > 1) state.selectedShotIds.delete(sh.id);
        } else {
          state.selectedShotIds.add(sh.id);
        }
        state.lastShotAnchorId = sh.id;
      } else {
        state.selectedShotIds = new Set([sh.id]);
        state.lastShotAnchorId = sh.id;
      }
      state.reviewShotId = sh.id;
      state.previewTs = (sh.start + sh.end) / 2.0;
      $("#rng-timeline").value = state.previewTs.toFixed(1);
      renderShotPanel();
      requestPreview(true);
    };
    strip.appendChild(card);
  }
}

function requestPreview(immediate = false) {
  if (!state.project) return;
  clearTimeout(state.previewTimer);
  const run = async () => {
    $("#preview-spinner").classList.remove("hidden");
    $("#preview-ts-label").textContent = formatTs(state.previewTs);
    try {
      const isNativeVert = isNativeVerticalProject();
      const effRatio = isNativeVert ? (state.project.native_ratio || "9:16") : state.reviewRatio;
      const res = await api("/api/preview", {
        ratio: effRatio,
        lang: state.reviewLang,
        timestamp: state.previewTs,
        watermark_enabled: state.verticalWatermark,
        ending_enabled: state.verticalEnding,
      });
      $("#preview-img").src = res.image_url;
      const guides = $("#preview-guides");
      guides.classList.remove("ratio-3x4", "ratio-9x16");
      if (effRatio === "3:4") guides.classList.add("ratio-3x4");
      if (effRatio === "9:16") guides.classList.add("ratio-9x16");
      const resMap = { "16:9": "3840×2160", "3:4": "1500×2000", "9:16": "1080×1920" };
      const resLbl = $("#preview-res-label");
      if (resLbl) {
        resLbl.textContent = isNativeVert
          ? `${state.project.video.width}×${state.project.video.height}`
          : (resMap[effRatio] || `${res.width}×${res.height}`);
      }
    } catch (e) {
      showToast("预览渲染失败: " + e.message);
    } finally {
      $("#preview-spinner").classList.add("hidden");
    }
  };
  if (immediate) run();
  else state.previewTimer = setTimeout(run, 180);
}

async function saveCurrentSubtitleEdit(extra = {}) {
  if (!state.project || !state.reviewSubId) return;
  const targetIds = getSelectedSubIds();
  const payload = {
    sub_id: state.reviewSubId,
    sub_ids: targetIds,
    lang: state.reviewLang,
    ratio: state.reviewRatio,
    sync_layout_all_langs: state.syncLayoutAllLangs,
    sync_vertical_ratios: state.reviewRatio === "3:4" && state.syncShotRatios,
    ...extra,
  };
  // Only send text override when user actually edited text (and never in multi-select mode)
  if (extra.includeText) {
    if (targetIds.length <= 1) {
      payload.text = $("#editor-text").value;
    }
    delete payload.includeText;
  }
  try {
    const { project, saved_at, undo } = await api("/api/project/update-subtitle", payload);
    state.project = project;
    if (saved_at) markAutoSaved(saved_at);
    updateUndoButtons(undo);
    renderProjectSummary();
    renderReviewStage();
    requestPreview(true);
  } catch (e) {
    showToast("更新字幕失败: " + e.message);
  }
}

/* ============================================================
   VIEW 3: BRAND ASSET LIBRARY & PRESETS EDITOR
   ============================================================ */
function renderLibraryView() {
  const s = state.settings;
  if (!s) return;

  // Brand 4 slots
  const slotsWrap = $("#brand-slots-editor");
  slotsWrap.innerHTML = "";
  for (const [slotId, slot] of Object.entries(s.brand_assets.slots)) {
    const box = document.createElement("div");
    box.className = "asset-box";
    box.innerHTML = `
      <div class="asset-box-title">${slot.label}</div>
      <div class="form-row">
        <label>角标 PNG</label>
        <div class="input-with-btn">
          <input type="text" data-slot-wm="${slotId}" value="${escapeHtml(slot.watermark || "")}" />
          <button class="btn btn-secondary btn-xs" data-browse-wm="${slotId}">选择</button>
        </div>
      </div>
      <div class="form-row">
        <label>片尾动画 MOV（带透明通道）</label>
        <div class="input-with-btn">
          <input type="text" data-slot-end="${slotId}" value="${escapeHtml(slot.ending || "")}" />
          <button class="btn btn-secondary btn-xs" data-browse-end="${slotId}">选择</button>
        </div>
      </div>
    `;
    box.querySelector(`[data-browse-wm="${slotId}"]`).onclick = async () => {
      const ps = await pickPath({ title: "选择角标 PNG", allowFiles: true, allowDirs: false });
      if (ps[0]) box.querySelector(`[data-slot-wm="${slotId}"]`).value = ps[0];
    };
    box.querySelector(`[data-browse-end="${slotId}"]`).onclick = async () => {
      const ps = await pickPath({ title: "选择片尾 MOV", allowFiles: true, allowDirs: false });
      if (ps[0]) box.querySelector(`[data-slot-end="${slotId}"]`).value = ps[0];
    };
    slotsWrap.appendChild(box);
  }

  // AI badges
  const aiWrap = $("#ai-badges-editor");
  aiWrap.innerHTML = "";
  for (const ratio of ["16:9", "3:4", "9:16"]) {
    const val = s.brand_assets.ai_badges?.[ratio] || "";
    const box = document.createElement("div");
    box.className = "asset-box";
    box.innerHTML = `
      <div class="asset-box-title">${ratio} AI 标识 PNG</div>
      <div class="input-with-btn">
        <input type="text" data-ai-ratio="${ratio}" value="${escapeHtml(val)}" />
        <button class="btn btn-secondary btn-xs" data-browse-ai="${ratio}">选择</button>
      </div>
    `;
    box.querySelector(`[data-browse-ai="${ratio}"]`).onclick = async () => {
      const ps = await pickPath({ title: `选择 ${ratio} AI 标识 PNG`, allowFiles: true, allowDirs: false });
      if (ps[0]) box.querySelector(`[data-ai-ratio="${ratio}"]`).value = ps[0];
    };
    aiWrap.appendChild(box);
  }

  // Presets table
  const tblWrap = $("#presets-table-wrap");
  const rows = s.presets.map((p) => `
    <tr>
      <td><strong>${p.name}</strong></td>
      <td>${p.width}×${p.height} (${p.ratio})</td>
      <td>${p.lang}</td>
      <td><input type="checkbox" data-p-wm="${p.id}" ${p.watermark_enabled ? "checked" : ""} /></td>
      <td><input type="checkbox" data-p-end="${p.id}" ${p.ending_enabled ? "checked" : ""} /></td>
      <td><input type="number" style="width:76px" data-p-max="${p.id}" value="${p.max_size_mb || ""}" placeholder="不限" /></td>
      <td><input type="text" style="width:210px" data-p-pat="${p.id}" value="${escapeHtml(p.filename_pattern)}" /></td>
    </tr>
  `).join("");
  tblWrap.innerHTML = `
    <table class="clean-table">
      <thead>
        <tr>
          <th>版本</th><th>分辨率</th><th>语种</th><th>角标</th><th>片尾</th><th>上限(MB)</th><th>文件名模板</th>
        </tr>
      </thead>
      <tbody>${rows}</tbody>
    </table>
  `;
}

async function saveLibraryChanges() {
  const s = JSON.parse(JSON.stringify(state.settings));
  for (const slotId of Object.keys(s.brand_assets.slots)) {
    s.brand_assets.slots[slotId].watermark = $(`[data-slot-wm="${slotId}"]`).value.trim();
    s.brand_assets.slots[slotId].ending = $(`[data-slot-end="${slotId}"]`).value.trim();
  }
  for (const ratio of ["16:9", "3:4", "9:16"]) {
    s.brand_assets.ai_badges[ratio] = $(`[data-ai-ratio="${ratio}"]`).value.trim();
  }
  for (const p of s.presets) {
    p.watermark_enabled = $(`[data-p-wm="${p.id}"]`).checked;
    p.ending_enabled = $(`[data-p-end="${p.id}"]`).checked;
    const maxV = $(`[data-p-max="${p.id}"]`).value.trim();
    p.max_size_mb = maxV ? Number(maxV) : null;
    p.filename_pattern = $(`[data-p-pat="${p.id}"]`).value.trim() || p.filename_pattern;
  }
  const { settings } = await api("/api/settings/save", s);
  state.settings = settings;
  renderPresetMatrix();
  showToast("品牌资产与预设配置已保存");
}

/* ============================================================
   VIEW 4: HISTORY & QA
   ============================================================ */
async function refreshHistory() {
  try {
    const { history } = await api("/api/history");
    state.history = history || [];
    const list = $("#history-list");
    if (!state.history.length) {
      list.innerHTML = `<div style="padding:30px;text-align:center;color:var(--text-2)">暂无历史交付记录</div>`;
      return;
    }
    list.innerHTML = "";
    for (const h of state.history) {
      const el = document.createElement("div");
      el.className = "history-item";
      el.innerHTML = `
        <div>
          <div class="h-title">${escapeHtml(h.base_name)} · ${h.completed}/${h.total} 完成</div>
          <div class="h-meta">${h.created_at} · 输出目录：${escapeHtml(h.output_dir)}</div>
        </div>
        <div class="card-actions">
          <button class="btn btn-secondary btn-sm" data-open-dir>打开目录</button>
          ${h.report_path ? `<button class="btn btn-ghost btn-sm" data-open-qa>QA 报表</button>` : ""}
        </div>
      `;
      el.querySelector("[data-open-dir]").onclick = () => openInFinder(h.output_dir);
      const qaBtn = el.querySelector("[data-open-qa]");
      if (qaBtn) qaBtn.onclick = () => openInFinder(h.report_path);
      list.appendChild(el);
    }
  } catch (_) {}
}

async function openInFinder(path) {
  const nativeRes = await callNative("openInFinder", { path });
  if (!nativeRes) {
    await api("/api/open-finder", { path });
  }
}

/* Logs & Diagnostics Console + Version Changelog Modal */
async function refreshLogsAndDiagnostics(includeDiag = false) {
  try {
    if (includeDiag || !state.lastDiagnostics) {
      const diag = await api("/api/diagnostics");
      state.lastDiagnostics = diag;
      state.logsDir = diag.system?.logs_dir || "";
      $("#logs-sys-meta").textContent = `${diag.system?.os || ""} (${diag.system?.arch || ""}) · v${diag.version_info?.version || "1.0.0"}`;
      const bar = $("#diag-checks-bar");
      bar.innerHTML = "";
      for (const c of diag.checks || []) {
        const chip = document.createElement("span");
        chip.className = `diag-chip ${c.ok ? "ok" : "fail"}`;
        chip.title = c.ok ? `${c.path}\n${c.detail}` : `${c.detail}\n建议：${c.hint}`;
        chip.textContent = `${c.ok ? "✓" : "✕"} ${c.name}`;
        bar.appendChild(chip);
      }
    }
    const q = encodeURIComponent($("#logs-search").value.trim());
    const data = await api(`/api/logs?level=${state.logsLevel}&q=${q}&limit=400`);
    state.lastLogs = data.logs || [];
    state.logsDir = data.logs_dir || state.logsDir;
    const box = $("#logs-console");
    if (!state.lastLogs.length) {
      box.innerHTML = `<div style="color:#767d8c;padding:20px;text-align:center">暂无匹配日志记录</div>`;
      return;
    }
    const atBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 40;
    box.innerHTML = state.lastLogs.map((e) => `
      <div class="log-line">
        <span class="log-t">${e.time}</span>
        <span class="log-lvl ${e.level}">${e.level}</span>
        <span class="log-mod">[${escapeHtml(e.module)}]</span>
        <span class="log-msg">${escapeHtml(e.message)}</span>
      </div>
    `).join("");
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (e) {
    showToast("读取日志失败: " + e.message);
  }
}

function openLogsModal() {
  $("#logs-modal").classList.remove("hidden");
  refreshLogsAndDiagnostics(true);
  clearInterval(state.logsPollTimer);
  state.logsPollTimer = setInterval(() => {
    if (!$("#logs-modal").classList.contains("hidden") && $("#chk-logs-auto").checked) {
      refreshLogsAndDiagnostics(false);
    }
  }, 1500);
}

function closeLogsModal() {
  $("#logs-modal").classList.add("hidden");
  clearInterval(state.logsPollTimer);
}

function renderUpdateBox(info = state.latestUpdate) {
  const box = $("#update-banner");
  const titleEl = $("#update-status-title");
  const subEl = $("#update-status-sub");
  const installBtn = $("#btn-install-update");
  const notesEl = $("#update-remote-notes");
  const pill = $("#btn-open-version");
  const pillLbl = $("#sidebar-update-label");

  const repoConfigured = Boolean((state.settings?.update_repo_url || "").trim());
  if (!info) {
    box.classList.remove("available");
    installBtn.classList.add("hidden");
    notesEl.classList.add("hidden");
    titleEl.textContent = repoConfigured ? "在线更新就绪" : "尚未配置 Gitee / GitHub 更新源";
    subEl.textContent = repoConfigured
      ? `更新源：${state.settings.update_repo_url}`
      : "请在左下角「偏好设置」填入你们的 Gitee / GitHub 仓库地址";
    return;
  }

  if (info.has_update) {
    box.classList.add("available");
    pill.classList.add("has-update");
    pillLbl.textContent = `新版 v${info.remote_version}`;
    titleEl.textContent = `发现新版本 v${info.remote_version}（当前 v${info.local_version}）`;
    const sz = info.asset_size_mb ? ` · ${info.asset_size_mb} MB` : "";
    subEl.textContent = `${info.release_date || ""} ${info.asset_name || ""}${sz}`.trim();
    installBtn.classList.toggle("hidden", !info.download_url);
    if (info.changelog && info.changelog.length) {
      notesEl.innerHTML = info.changelog.map((x) => `<li>${escapeHtml(x)}</li>`).join("");
      notesEl.classList.remove("hidden");
    } else {
      notesEl.classList.add("hidden");
    }
  } else {
    box.classList.remove("available");
    pill.classList.remove("has-update");
    pillLbl.textContent = "检查更新";
    installBtn.classList.add("hidden");
    notesEl.classList.add("hidden");
    titleEl.textContent = `当前已是最新版本 (v${info.local_version})`;
    subEl.textContent = `已连接 ${info.provider.toUpperCase()} · 远端最新 v${info.remote_version}`;
  }
}

function showUpdateResultModal(mode, info = null, errorMsg = "") {
  const modal = $("#update-result-modal");
  const icon = $("#upd-res-icon");
  const title = $("#upd-res-title");
  const sub = $("#upd-res-sub");
  const desc = $("#upd-res-desc");
  const notes = $("#upd-res-notes");
  const progWrap = $("#upd-res-progress-wrap");
  const retryBtn = $("#btn-upd-res-retry");
  const closeBtn = $("#btn-upd-res-close");
  const installBtn = $("#btn-upd-res-install");

  icon.className = "upd-res-icon";
  progWrap.classList.add("hidden");
  notes.classList.add("hidden");
  retryBtn.classList.add("hidden");
  installBtn.classList.add("hidden");
  installBtn.disabled = false;
  closeBtn.textContent = "知道了";

  if (mode === "available" && info) {
    icon.classList.add("update");
    icon.textContent = "↑";
    title.textContent = `发现新版本 v${info.remote_version}`;
    const sz = info.asset_size_mb ? ` · ${info.asset_size_mb} MB` : "";
    sub.textContent = `当前 v${info.local_version} → 最新 v${info.remote_version}${sz}`;
    desc.textContent = "检测到线上有新的正式版本发布，更新将自动保留您的品牌素材、个人设置与校对草稿：";
    if (info.changelog && info.changelog.length) {
      notes.innerHTML = info.changelog.map((x) => `<li>${escapeHtml(x)}</li>`).join("");
      notes.classList.remove("hidden");
    }
    closeBtn.textContent = "稍后再说";
    if (info.download_url) installBtn.classList.remove("hidden");
  } else if (mode === "latest" && info) {
    icon.classList.add("ok");
    icon.textContent = "✓";
    title.textContent = "当前已是最新版本";
    sub.textContent = `v${info.local_version} · 已连接 ${(info.provider || "github").toUpperCase()}`;
    desc.textContent = `您的软件已是最新正式版本（v${info.remote_version}），暂无需要安装的新更新。`;
  } else {
    icon.classList.add("error");
    icon.textContent = "!";
    title.textContent = "检查更新失败";
    sub.textContent = (state.settings?.update_repo_url || "未配置更新源");
    desc.textContent = errorMsg || "无法连接到更新服务器，请检查网络或代理设置后重试。";
    retryBtn.classList.remove("hidden");
  }

  modal.classList.remove("hidden");
}

async function runCheckUpdate(silent = false) {
  const repoUrl = (state.settings?.update_repo_url || "").trim();
  if (!repoUrl) {
    if (!silent) {
      renderUpdateBox(null);
      showUpdateResultModal("error", null, "尚未配置 Gitee / GitHub 更新仓库地址，请先在左下角「偏好设置」中填写。");
    }
    return;
  }
  const btn = $("#btn-check-update");
  const sideBtn = $("#btn-open-version");
  const sideLbl = $("#sidebar-update-label");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "检查中...";
  }
  if (!silent && sideBtn) {
    sideBtn.disabled = true;
    if (sideLbl) sideLbl.textContent = "检查中...";
  }
  try {
    const { update } = await api("/api/update/check", {});
    state.latestUpdate = update;
    renderUpdateBox(update);
    if (update.has_update) {
      // Always notify via modal when a newer version is found (both silent startup & manual click)
      showUpdateResultModal("available", update);
    } else if (!silent) {
      showUpdateResultModal("latest", update);
    }
  } catch (e) {
    if (!silent) showUpdateResultModal("error", null, e.message);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "检查更新";
    }
    if (sideBtn) {
      sideBtn.disabled = false;
      if (sideLbl) {
        sideLbl.textContent = state.latestUpdate?.has_update
          ? `新版 v${state.latestUpdate.remote_version}`
          : "检查更新";
      }
    }
  }
}

async function startInstallUpdate() {
  if (!state.latestUpdate?.download_url) return;
  const installBtns = [$("#btn-install-update"), $("#btn-upd-res-install")].filter(Boolean);
  const checkBtn = $("#btn-check-update");
  const progWraps = [$("#update-progress-wrap"), $("#upd-res-progress-wrap")].filter(Boolean);
  const progFills = [$("#update-progress-fill"), $("#upd-res-progress-fill")].filter(Boolean);
  const progMsgs = [$("#update-progress-msg"), $("#upd-res-progress-msg")].filter(Boolean);

  installBtns.forEach((b) => (b.disabled = true));
  if (checkBtn) checkBtn.disabled = true;
  progWraps.forEach((w) => w.classList.remove("hidden"));
  progFills.forEach((f) => { f.classList.remove("done", "failed"); f.style.width = "4%"; });
  progMsgs.forEach((m) => (m.textContent = "正在启动在线下载..."));

  try {
    await api("/api/update/install", {
      download_url: state.latestUpdate.download_url,
      sha256: state.latestUpdate.sha256 || "",
    });
    clearInterval(state.updatePollTimer);
    state.updatePollTimer = setInterval(async () => {
      try {
        const st = await api("/api/update/status");
        progFills.forEach((f) => (f.style.width = `${st.progress || 0}%`));
        progMsgs.forEach((m) => (m.textContent = st.message || ""));
        if (st.state === "ready_restart") {
          clearInterval(state.updatePollTimer);
          progFills.forEach((f) => f.classList.add("done"));
          showToast("更新完成！正在自动重启软件...", 3000);
          setTimeout(() => callNative("relaunchApp", {
            app_bundle: st.app_bundle || "",
            hot_reload: Boolean(st.hot_reload),
          }), 600);
        } else if (st.state === "error") {
          clearInterval(state.updatePollTimer);
          progFills.forEach((f) => f.classList.add("failed"));
          installBtns.forEach((b) => (b.disabled = false));
          if (checkBtn) checkBtn.disabled = false;
          showToast("更新失败: " + st.message, 5000);
        }
      } catch (_) {}
    }, 450);
  } catch (e) {
    installBtns.forEach((b) => (b.disabled = false));
    if (checkBtn) checkBtn.disabled = false;
    progMsgs.forEach((m) => (m.textContent = "启动更新失败: " + e.message));
    showToast("更新失败: " + e.message, 4500);
  }
}

function openVersionModal() {
  const v = state.versionInfo || { app_name: "K&F Video Delivery Studio", version: "1.1.0", build: "", release_date: "", changelog: [] };
  $("#ver-app-name").textContent = v.app_name || "K&F Video Delivery Studio";
  $("#ver-meta-line").textContent = `版本 v${v.version} · Build ${v.build || "-"} · ${v.release_date || ""}`;
  renderUpdateBox(state.latestUpdate);
  const list = $("#ver-changelog-list");
  list.innerHTML = (v.changelog || []).map((rel) => `
    <div class="cl-release">
      <div class="cl-head">
        <span>v${escapeHtml(rel.version)}</span>
        <span class="muted-sm mono">${escapeHtml(rel.date)}</span>
      </div>
      <ul class="cl-items">
        ${(rel.highlights || []).map((h) => `<li>${escapeHtml(h)}</li>`).join("")}
      </ul>
    </div>
  `).join("");
  $("#version-modal").classList.remove("hidden");
}

/* Utilities */
function escapeHtml(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatTs(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const m = Math.floor(s / 60);
  const rem = (s - m * 60).toFixed(1).padStart(4, "0");
  return `${String(m).padStart(2, "0")}:${rem}`;
}

/* Event Wiring & Bootstrap */
function bindEvents() {
  // Native macOS window drag on topbar & sidebar title strip (ignore clicks on interactive controls)
  const isInteractive = (el) => Boolean(el && el.closest("button, input, textarea, select, a, label, .output-chip"));
  for (const dragEl of [$(".topbar"), $(".sidebar-traffic-spacer"), $(".brand-header")]) {
    if (!dragEl) continue;
    dragEl.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || isInteractive(e.target)) return;
      callNative("startDrag", {});
    });
    dragEl.addEventListener("dblclick", (e) => {
      if (isInteractive(e.target)) return;
      callNative("toggleZoom", {});
    });
  }

  $$(".nav-item[data-view]").forEach((btn) => {
    btn.onclick = () => switchView(btn.dataset.view);
  });
  $$("[data-jump]").forEach((btn) => {
    btn.onclick = () => switchView(btn.dataset.jump);
  });

  // Slot clicks
  $$(".input-slot").forEach((slotEl) => {
    slotEl.onclick = async () => {
      const k = slotEl.dataset.slot;
      const titles = {
        video: "选择 4K 16:9 无字幕母版视频",
        timeline: "选择 FCPXML / .fcpxmld 或 SRT 文件",
        table: "选择多语言字幕需求表 (.csv / .xlsx)",
      };
      const ps = await pickPath({
        title: titles[k],
        allowFiles: true,
        allowDirs: k === "timeline",
      });
      if (ps[0]) {
        state.inputs[k] = ps[0];
        updateInputSlotsUI();
        if (state.inputs.video && state.inputs.timeline && state.inputs.table) {
          await loadProject();
        }
      }
    };
  });

  $("#btn-clear-project").onclick = async () => {
    await api("/api/session/clear", {});
    state.project = null;
    state.inputs = { video: "", timeline: "", table: "" };
    state.reviewSubId = null;
    state.selectedSubIds = new Set();
    state.lastSubAnchorId = null;
    state.reviewShotId = null;
    state.confirmedVersions = new Set();
    $("#project-pill").classList.add("hidden");
    $("#autosave-pill").classList.add("hidden");
    $("#project-meta-bar").classList.add("hidden");
    $("#btn-clear-project").classList.add("hidden");
    $("#nav-review-badge").classList.add("hidden");
    $("#action-risk-hint").classList.add("hidden");
    if ($("#action-confirm-hint")) $("#action-confirm-hint").classList.add("hidden");
    if ($("#meta-risk-pill")) $("#meta-risk-pill").classList.add("hidden");
    $("#input-base-name").value = "";
    $("#btn-parse-project").textContent = "解析并加载";
    syncModePresetSelection(null);
    renderPresetMatrix();
    updateInputSlotsUI();
    updateConfirmationUI();
    updateActionBar();
    showToast("已清空当前会话（历史项目草稿仍安全保留）");
  };

  $("#btn-pick-folder").onclick = async () => {
    const ps = await pickPath({ title: "选择包含母版、FCPXML 与字幕表的项目文件夹", allowFiles: false, allowDirs: true });
    if (ps.length) await handleDroppedPaths(ps);
  };

  // Clicking the primary Parse/Reparse button forces a fresh reload from disk (ignoring old draft overrides)
  $("#btn-parse-project").onclick = () => loadProject(Boolean(state.project));
  $("#btn-go-review").onclick = () => switchView("review");
  $("#btn-go-export").onclick = () => switchView("queue");
  const jumpToReviewWarnings = () => {
    state.onlyWarnings = true;
    $("#chk-only-warnings").checked = true;
    switchView("review");
  };
  $("#action-risk-hint").onclick = jumpToReviewWarnings;
  if ($("#meta-risk-pill")) $("#meta-risk-pill").onclick = jumpToReviewWarnings;
  if ($("#action-confirm-hint")) {
    $("#action-confirm-hint").onclick = () => {
      const st = getReviewConfirmStatus();
      if (!st.allConfirmed && st.nextUnconfirmed) {
        jumpToReviewVersion(st.nextUnconfirmed.ratio, st.nextUnconfirmed.lang);
      }
    };
  }

  // Collapsible card headers in Delivery & Render view
  const bindCollapse = (toggleSel, cardSel) => {
    const head = $(toggleSel);
    const card = $(cardSel);
    if (!head || !card) return;
    const toggle = () => card.classList.toggle("collapsed");
    head.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-no-collapse]")) return;
      toggle();
    });
    head.addEventListener("keydown", (ev) => {
      if (ev.target.closest("[data-no-collapse]")) return;
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        toggle();
      }
    });
  };
  bindCollapse("#matrix-collapse-toggle", "#matrix-collapse-card");
  bindCollapse("#queue-collapse-toggle", "#queue-collapse-card");

  $("#btn-load-sample").onclick = async () => {
    const d = state.sampleDetected;
    if (!d) return;
    state.inputs = { video: d.video || "", timeline: d.timeline || "", table: d.table || "" };
    updateInputSlotsUI();
    await loadProject();
  };

  $("#input-base-name").addEventListener("change", async (ev) => {
    if (!state.project) return;
    await api("/api/project/update-meta", { base_name: ev.target.value.trim() });
    state.project.base_name = ev.target.value.trim();
  });

  $("#btn-select-all").onclick = () => {
    getActiveModePresets().forEach((p) => state.selectedPresetIds.add(p.id));
    renderPresetMatrix();
    persistUiState();
  };
  $("#btn-select-none").onclick = () => {
    state.selectedPresetIds.clear();
    renderPresetMatrix();
    persistUiState();
  };
  $("#chk-vert-watermark").onchange = (ev) => {
    state.verticalWatermark = ev.target.checked;
    renderPresetMatrix();
    persistUiState();
    if (state.activeView === "review") requestPreview(true);
    showToast(state.verticalWatermark ? "竖版全部 7 国已开启叠加角标" : "竖版全部 7 国已切换为无角标");
  };
  $("#chk-vert-ending").onchange = (ev) => {
    state.verticalEnding = ev.target.checked;
    renderPresetMatrix();
    persistUiState();
    if (state.activeView === "review") requestPreview(true);
    showToast(state.verticalEnding ? "竖版全部 7 国已开启叠加片尾 LOGO" : "竖版全部 7 国已切换为无片尾");
  };
  $("#btn-start-render").onclick = startRenderJob;

  // Review controls
  $("#btn-undo").onclick = performUndo;
  $("#btn-redo").onclick = performRedo;
  window.__handleSelectAll = () => {
    const tag = (document.activeElement?.tagName || "").toLowerCase();
    const isEditingText = tag === "textarea" || tag === "input";
    const isVertReframe = !isNativeVerticalProject() && (state.reviewRatio === "3:4" || state.reviewRatio === "9:16");
    if (state.activeView === "review" && !isEditingText && isVertReframe && state.project?.shots?.length) {
      state.selectedShotIds = new Set(state.project.shots.map((s) => s.id));
      renderShotPanel();
      showToast(`已全选全部 ${state.selectedShotIds.size} 个镜头，点击上方显示模式即可批量应用`, 2400);
      return true;
    }
    if (state.activeView === "review" && !isEditingText && state.project?.subtitles?.length) {
      const lg = state.reviewLang;
      const vis = state.project.subtitles.filter((s) => {
        if (!state.onlyWarnings) return true;
        const r = state.project.risk.matrix[s.id]?.[lg];
        return r && r.risk_level !== "safe";
      });
      if (vis.length) {
        state.selectedSubIds = new Set(vis.map((s) => s.id));
        renderReviewStage();
        showToast(`已全选 ${state.selectedSubIds.size} 条字幕，下方对齐/安全框/字号/微调/继承将批量生效`, 2400);
        return true;
      }
    }
    return false;
  };

  window.addEventListener("keydown", (e) => {
    if (state.activeView !== "review") return;
    const tag = (document.activeElement?.tagName || "").toLowerCase();
    const isEditingText = tag === "textarea" || tag === "input";
    const isVertReframe = !isNativeVerticalProject() && (state.reviewRatio === "3:4" || state.reviewRatio === "9:16");

    // Cmd+A / Ctrl+A: select all shots in 3:4 / 9:16 reframe panel, or all visible subtitles in 16:9 / native vertical
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "a" && !isEditingText) {
      if (isVertReframe && state.project?.shots?.length) {
        e.preventDefault();
        state.selectedShotIds = new Set(state.project.shots.map((s) => s.id));
        renderShotPanel();
        showToast(`已全选全部 ${state.selectedShotIds.size} 个镜头，点击上方显示模式即可批量应用`, 2400);
        return;
      }
      if (state.project?.subtitles?.length) {
        e.preventDefault();
        const lg = state.reviewLang;
        const vis = state.project.subtitles.filter((s) => {
          if (!state.onlyWarnings) return true;
          const r = state.project.risk.matrix[s.id]?.[lg];
          return r && r.risk_level !== "safe";
        });
        if (vis.length) {
          state.selectedSubIds = new Set(vis.map((s) => s.id));
          renderReviewStage();
          showToast(`已全选 ${state.selectedSubIds.size} 条字幕，下方对齐/安全框/字号/微调/继承将批量生效`, 2400);
        }
        return;
      }
    }

    // Esc: exit pick-pos mode, or collapse multi-selection back to single active shot or subtitle
    if (e.key === "Escape" && !isEditingText) {
      if (state.pickPosMode) {
        state.pickPosMode = false;
        $("#btn-pick-sub-pos")?.classList.remove("active");
        $("#preview-canvas-wrap")?.classList.remove("pick-pos-mode");
        showToast("已退出点图定位模式", 1400);
        return;
      }
      if (isVertReframe && state.selectedShotIds.size > 1) {
        state.selectedShotIds = new Set(state.reviewShotId ? [state.reviewShotId] : []);
        renderShotPanel();
        return;
      }
      if (state.selectedSubIds.size > 1) {
        state.selectedSubIds = new Set(state.reviewSubId ? [state.reviewSubId] : []);
        renderReviewStage();
        return;
      }
    }

    if (!(e.metaKey || e.ctrlKey) || e.key.toLowerCase() !== "z") return;
    // Inside text input/textarea, allow native text Undo unless user holds Shift or input is empty after accidental clear
    if (isEditingText) {
      if (tag === "textarea" && $("#editor-text").value === "" && !e.shiftKey) {
        e.preventDefault();
        performUndo();
      }
      return;
    }
    e.preventDefault();
    if (e.shiftKey) performRedo();
    else performUndo();
  });

  $("#chk-sync-all-langs").onchange = (ev) => {
    state.syncLayoutAllLangs = ev.target.checked;
    showToast(state.syncLayoutAllLangs ? "已开启：位置/对齐/字号调整自动同步全部 7 语种" : "已关闭：仅微调当前语种");
  };
  $("#btn-snap-all-safe").onclick = async () => {
    if (!state.project) return;
    const { project, saved_at, undo } = await api("/api/project/snap-all-safe", { ratio: state.reviewRatio });
    state.project = project;
    if (saved_at) markAutoSaved(saved_at);
    updateUndoButtons(undo);
    renderProjectSummary();
    renderReviewStage();
    requestPreview(true);
    showToast(`已将 ${state.reviewRatio} 全片 7 语种字幕贴齐安全框（不影响其他画幅）`);
  };
  $("#chk-only-warnings").onchange = (ev) => {
    state.onlyWarnings = ev.target.checked;
    renderReviewStage();
  };
  $("#btn-confirm-version").onclick = () => {
    if (!state.project) return;
    clampReviewLangToRatio();
    const curKey = `${state.reviewRatio}:${state.reviewLang}`;
    const curLabel = `${state.reviewRatio} ${state.reviewLang}`;
    if (state.confirmedVersions.has(curKey)) {
      state.confirmedVersions.delete(curKey);
      renderReviewStage();
      persistUiState();
      showToast(`已取消 ${curLabel} 的确认状态`, 2000);
      return;
    }
    state.confirmedVersions.add(curKey);
    const st = getReviewConfirmStatus();
    if (st.allConfirmed) {
      renderReviewStage();
      persistUiState();
      showToast(`🎉 全部 ${st.total} 个版本已确认完成！现在可点击「去交付导出」开始渲染`, 3600);
    } else if (st.nextUnconfirmed) {
      const nxt = st.nextUnconfirmed;
      state.reviewRatio = nxt.ratio;
      state.reviewLang = nxt.lang;
      $$("#preview-ratio-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.ratio === state.reviewRatio));
      renderReviewStage();
      requestPreview(true);
      persistUiState();
      showToast(`✓ 已确认 ${curLabel}（${st.confirmedCount}/${st.total}），已切换至：${nxt.label}`, 2400);
    }
  };
  $("#btn-confirm-review").onclick = () => {
    const st = getReviewConfirmStatus();
    if (!st.allConfirmed) {
      showToast(`还有 ${st.total - st.confirmedCount} 个版本未确认，请全部确认后再导出`, 3000);
      if (st.nextUnconfirmed) jumpToReviewVersion(st.nextUnconfirmed.ratio, st.nextUnconfirmed.lang);
      return;
    }
    switchView("queue");
  };
  $("#btn-export-csv").onclick = async () => {
    const res = await api("/api/project/export-csv", {});
    showToast(`已导出校对后字幕表：${basename(res.path)}`);
    openInFinder(res.path);
  };
  $("#btn-refresh-table").onclick = async (ev) => {
    if (!state.project) return;
    const btn = $("#btn-refresh-table");
    const overwrite = Boolean(ev.shiftKey);
    btn.disabled = true;
    btn.textContent = "刷新中...";
    try {
      const res = await api("/api/project/refresh-table", {
        lang: state.reviewLang,
        overwrite_manual: overwrite,
      });
      state.project = res.project;
      if (res.saved_at) markAutoSaved(res.saved_at);
      updateUndoButtons(res.undo);
      renderProjectSummary();
      renderReviewStage();
      requestPreview(true);
      const langsTxt = (res.detected_langs || []).join("/");
      showToast(
        res.updated_cells > 0
          ? `✓ 已无损刷新字幕表（识别 ${langsTxt}，更新 ${res.updated_cells} 处译文 · 排版与镜头已完整保留）`
          : `字幕表已是最新（识别 ${langsTxt}，无新增改动）`,
        3600
      );
    } catch (e) {
      showToast("刷新字幕表失败: " + e.message, 4000);
    } finally {
      btn.disabled = false;
      btn.textContent = "↻ 刷新译文";
    }
  };

  $("#btn-select-all-subs").onclick = () => {
    if (!state.project?.subtitles?.length) return;
    const lg = state.reviewLang;
    const vis = state.project.subtitles.filter((s) => {
      if (!state.onlyWarnings) return true;
      const r = state.project.risk.matrix[s.id]?.[lg];
      return r && r.risk_level !== "safe";
    });
    const allSelected = vis.length > 1 && vis.every((s) => state.selectedSubIds.has(s.id));
    if (allSelected) {
      state.selectedSubIds = new Set(state.reviewSubId ? [state.reviewSubId] : (vis[0] ? [vis[0].id] : []));
      renderReviewStage();
      showToast("已退出字幕全选", 1600);
    } else if (vis.length) {
      state.selectedSubIds = new Set(vis.map((s) => s.id));
      renderReviewStage();
      showToast(`已全选 ${state.selectedSubIds.size} 条字幕，支持批量对齐/排版/继承`, 2400);
    }
  };
  $("#btn-clear-sub-sel").onclick = () => {
    state.selectedSubIds = new Set(state.reviewSubId ? [state.reviewSubId] : []);
    renderReviewStage();
  };

  let editDebounce = null;
  const triggerSubFieldSave = (fieldPatch) => {
    clearTimeout(editDebounce);
    editDebounce = setTimeout(() => saveCurrentSubtitleEdit(fieldPatch), 240);
  };
  $("#editor-text").addEventListener("input", () => triggerSubFieldSave({ includeText: true }));
  $("#rng-font-scale").addEventListener("input", (ev) => {
    const v = parseFloat(ev.target.value);
    $("#lbl-font-scale").textContent = `${Math.round(v * 100)}%`;
    triggerSubFieldSave({ font_scale: v });
  });
  $("#rng-off-x").addEventListener("input", (ev) => {
    const v = parseFloat(ev.target.value);
    $("#lbl-off-x").textContent = `${Math.round(v * 100)}%`;
    triggerSubFieldSave({ offset_x_pct: v });
  });
  $("#rng-off-y").addEventListener("input", (ev) => {
    const v = parseFloat(ev.target.value);
    $("#lbl-off-y").textContent = `${Math.round(v * 100)}%`;
    triggerSubFieldSave({ offset_y_pct: v });
  });

  // Double-click any adjustment slider (or its value label) to snap back to default (0% / 100%)
  const bindSubSliderReset = (rngSel, lblSel, fieldKey, defaultVal, labelText, toastMsg) => {
    const resetFn = () => {
      if (!state.project) return;
      clearTimeout(editDebounce);
      const rng = $(rngSel);
      const lbl = $(lblSel);
      if (rng) rng.value = String(defaultVal);
      if (lbl) lbl.textContent = labelText;
      saveCurrentSubtitleEdit({ [fieldKey]: defaultVal });
      const n = getSelectedSubIds().length;
      showToast(n > 1 ? `已批量将 ${n} 条字幕的${toastMsg}` : toastMsg, 1800);
    };
    $(rngSel)?.addEventListener("dblclick", resetFn);
    $(lblSel)?.addEventListener("dblclick", resetFn);
  };
  bindSubSliderReset("#rng-font-scale", "#lbl-font-scale", "font_scale", 1.0, "100%", "字号微调恢复默认 (100%)");
  bindSubSliderReset("#rng-off-x", "#lbl-off-x", "offset_x_pct", 0, "0%", "微调水平归零 (0%)");
  bindSubSliderReset("#rng-off-y", "#lbl-off-y", "offset_y_pct", 0, "0%", "微调垂直归零 (0%)");

  $("#btn-follow-16x9").onclick = () => {
    if (!state.project) return;
    const targetIds = getSelectedSubIds();
    if (!targetIds.length) return;
    const lg = state.reviewLang;
    const selSubs = state.project.subtitles.filter((s) => targetIds.includes(s.id));
    const allFollow = selSubs.length > 0 && selSubs.every((s) => Boolean(getRatioLayoutOverride(s, lg, state.reviewRatio).follow_16x9));
    const nextVal = !allFollow;
    $("#rng-font-scale").value = "1";
    $("#lbl-font-scale").textContent = "100%";
    $("#rng-off-x").value = "0";
    $("#lbl-off-x").textContent = "0%";
    $("#rng-off-y").value = "0";
    $("#lbl-off-y").textContent = "0%";
    saveCurrentSubtitleEdit({ follow_16x9: nextVal, sync_vertical_ratios: true });
    const countTxt = targetIds.length > 1 ? `已选 ${targetIds.length} 条字幕` : "当前字幕";
    showToast(
      nextVal
        ? `📐 ${countTxt}已按 16:9 画面精确位置与比例等比缩放（3:4 与 9:16 已同步，可继续微调）`
        : `${countTxt}已取消跟随 16:9，恢复默认竖屏顶部布局`,
      3000
    );
  };

  $$("#align-preset-btns .align-btn").forEach((b) => {
    b.onclick = () => {
      const al = b.dataset.align;
      const n = getSelectedSubIds().length;
      saveCurrentSubtitleEdit({ align: al });
      const scope = state.syncLayoutAllLangs ? "全部 7 语种" : state.reviewLang;
      const prefix = n > 1 ? `已批量将 ${n} 条字幕` : `已将当前字幕`;
      showToast(`${prefix}设为「${b.textContent}」（${state.reviewRatio} · 同步至${scope}）`, 2200);
    };
  });

  $$("#snap-preset-btns .snap-btn").forEach((b) => {
    b.onclick = () => {
      $("#rng-off-x").value = "0";
      $("#rng-off-y").value = "0";
      const n = getSelectedSubIds().length;
      saveCurrentSubtitleEdit({ snap_preset: b.dataset.snap, offset_x_pct: 0, offset_y_pct: 0 });
      const scope = state.syncLayoutAllLangs ? "全部 7 语种" : state.reviewLang;
      const prefix = n > 1 ? `已批量将 ${n} 条字幕` : `已将`;
      showToast(`${prefix} ${state.reviewRatio} 贴齐「${b.textContent}」（同步至${scope}，不影响其他画幅）`);
    };
  });

  const runMultiAlign = async (mode) => {
    if (!state.project) return;
    const targetIds = getSelectedSubIds();
    if (targetIds.length < 2) {
      showToast("请先用 Cmd/Shift 多选至少 2 条字幕", 2200);
      return;
    }
    try {
      const res = await api("/api/project/align-subtitles", {
        sub_ids: targetIds,
        active_sub_id: state.reviewSubId,
        lang: state.reviewLang,
        ratio: state.reviewRatio,
        mode,
        sync_layout_all_langs: state.syncLayoutAllLangs,
        sync_vertical_ratios: state.reviewRatio === "3:4" && state.syncShotRatios,
      });
      state.project = res.project;
      if (res.saved_at) markAutoSaved(res.saved_at);
      updateUndoButtons(res.undo);
      renderProjectSummary();
      renderReviewStage();
      requestPreview(true);
      const scope = state.syncLayoutAllLangs ? "全 7 语种" : state.reviewLang;
      showToast(`✓ 已完成 ${res.label}（${state.reviewRatio} · ${scope} · 已解除安全框阻挡，Cmd+Z 可撤销）`, 3000);
    } catch (e) {
      showToast("队列对齐失败: " + e.message, 3500);
    }
  };
  $("#btn-dist-h").onclick = () => runMultiAlign("distribute_h");
  $("#btn-align-y").onclick = () => runMultiAlign("align_y");
  $("#btn-align-x").onclick = () => runMultiAlign("align_x");

  $("#chk-sub-enabled").addEventListener("change", (ev) => {
    saveCurrentSubtitleEdit({ enabled: ev.target.checked });
  });
  $("#inp-sub-start").addEventListener("change", (ev) => {
    saveCurrentSubtitleEdit({ start: parseFloat(ev.target.value) });
  });
  $("#inp-sub-end").addEventListener("change", (ev) => {
    saveCurrentSubtitleEdit({ end: parseFloat(ev.target.value) });
  });
  $("#inp-sub-fi").addEventListener("change", (ev) => {
    saveCurrentSubtitleEdit({ fade_in: parseFloat(ev.target.value) || 0 });
  });
  $("#inp-sub-fo").addEventListener("change", (ev) => {
    saveCurrentSubtitleEdit({ fade_out: parseFloat(ev.target.value) || 0 });
  });

  $("#btn-reset-sub").onclick = () => saveCurrentSubtitleEdit({ reset: true });
  const runInheritSubtitle = async (scope) => {
    if (!state.project || !state.reviewSubId) return;
    const targetIds = getSelectedSubIds();
    if (!targetIds.length) return;
    try {
      const payload = {
        sub_id: state.reviewSubId,
        sub_ids: targetIds,
        source_lang: state.reviewLang,
        ratio: state.reviewRatio,
        scope,
      };
      if (targetIds.length === 1) {
        payload.text = $("#editor-text").value;
      }
      const res = await api("/api/project/inherit-subtitle", payload);
      state.project = res.project;
      if (res.saved_at) markAutoSaved(res.saved_at);
      updateUndoButtons(res.undo);
      renderProjectSummary();
      renderReviewStage();
      requestPreview(true);
      const itemLabel = res.sub_count > 1 ? `已选 ${res.sub_count} 条字幕` : "当前条";
      showToast(`✓ 已将${itemLabel}（${state.reviewLang} · ${state.reviewRatio}）文案与排版继承至${res.scope_label}（Cmd+Z 可撤销）`, 3200);
    } catch (e) {
      showToast("同步继承失败: " + e.message, 3500);
    }
  };
  $("#btn-inherit-intl").onclick = () => runInheritSubtitle("intl");
  $("#btn-inherit-all").onclick = () => runInheritSubtitle("all");
  $("#btn-apply-lang-scale").onclick = () => {
    saveCurrentSubtitleEdit({ apply_font_scale_to_lang: true, font_scale: parseFloat($("#rng-font-scale").value) });
    const scope = state.syncLayoutAllLangs ? "全部 7 语种全片" : `${state.reviewLang} 全片`;
    showToast(`已将字号比例应用至${scope}字幕`);
  };

  // Preview zoom & drag-to-pan (1x / 1.5x / 2x / 3x + wheel zoom + drag pan + double-click reset)
  const applyPreviewTransform = () => {
    const stage = $("#preview-stage");
    const wrap = $("#preview-canvas-wrap");
    const z = Math.max(1, Math.min(3.5, state.previewZoom));
    state.previewZoom = z;
    if (z <= 1.01) {
      state.previewPanX = 0;
      state.previewPanY = 0;
    }
    if (stage) {
      stage.style.transform = z <= 1.01
        ? ""
        : `translate(${state.previewPanX}px, ${state.previewPanY}px) scale(${z.toFixed(3)})`;
    }
    if (wrap) wrap.classList.toggle("zoomed", z > 1.01);
    $$("#preview-zoom-group .zoom-btn").forEach((btn) => {
      const bz = parseFloat(btn.dataset.zoom);
      btn.classList.toggle("active", Math.abs(bz - z) < 0.12);
    });
  };
  const resetPreviewZoom = () => {
    state.previewZoom = 1.0;
    state.previewPanX = 0;
    state.previewPanY = 0;
    applyPreviewTransform();
  };

  $$("#preview-zoom-group .zoom-btn").forEach((btn) => {
    btn.onclick = () => {
      state.previewZoom = parseFloat(btn.dataset.zoom) || 1.0;
      if (state.previewZoom <= 1.01) {
        state.previewPanX = 0;
        state.previewPanY = 0;
      }
      applyPreviewTransform();
    };
  });

  const setPickPosMode = (on) => {
    state.pickPosMode = Boolean(on);
    $("#btn-pick-sub-pos")?.classList.toggle("active", state.pickPosMode);
    $("#preview-canvas-wrap")?.classList.toggle("pick-pos-mode", state.pickPosMode);
  };
  $("#btn-pick-sub-pos").onclick = () => {
    setPickPosMode(!state.pickPosMode);
    if (state.pickPosMode) {
      showToast("已开启点图定位：直接点击预览画面任意位置即可摆放当前字幕（按 Esc 退出）", 2800);
    }
  };

  (() => {
    const wrap = $("#preview-canvas-wrap");
    if (!wrap) return;
    let panning = false;
    let moved = false;
    let sx = 0, sy = 0, bx = 0, by = 0;
    wrap.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const delta = ev.deltaY < 0 ? 0.2 : -0.2;
      state.previewZoom = Math.max(1.0, Math.min(3.5, state.previewZoom + delta));
      applyPreviewTransform();
    }, { passive: false });
    wrap.addEventListener("dblclick", () => {
      if (state.pickPosMode) return;
      if (state.previewZoom > 1.05) {
        resetPreviewZoom();
      } else {
        state.previewZoom = 2.0;
        applyPreviewTransform();
      }
    });
    wrap.addEventListener("mousedown", (ev) => {
      if (ev.button !== 0) return;
      sx = ev.clientX;
      sy = ev.clientY;
      bx = state.previewPanX;
      by = state.previewPanY;
      moved = false;
      panning = state.previewZoom > 1.01;
      if (panning) wrap.classList.add("dragging");

      const onMove = (me) => {
        const dx = me.clientX - sx;
        const dy = me.clientY - sy;
        if (Math.hypot(dx, dy) >= 4) moved = true;
        if (!panning) return;
        state.previewPanX = bx + dx;
        state.previewPanY = by + dy;
        applyPreviewTransform();
      };
      const onUp = (ue) => {
        panning = false;
        wrap.classList.remove("dragging");
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);

        if (state.pickPosMode && !moved && state.project && state.reviewSubId) {
          const img = $("#preview-img");
          if (!img) return;
          const rect = img.getBoundingClientRect();
          if (rect.width > 10 && rect.height > 10 &&
              ue.clientX >= rect.left && ue.clientX <= rect.right &&
              ue.clientY >= rect.top && ue.clientY <= rect.bottom) {
            const nx = Math.max(0.02, Math.min(0.98, (ue.clientX - rect.left) / rect.width));
            const ny = Math.max(0.02, Math.min(0.98, (ue.clientY - rect.top) / rect.height));
            $("#rng-off-x").value = "0";
            $("#lbl-off-x").textContent = "0%";
            $("#rng-off-y").value = "0";
            $("#lbl-off-y").textContent = "0%";
            saveCurrentSubtitleEdit({
              free_x: Number(nx.toFixed(4)),
              free_y: Number(ny.toFixed(4)),
              offset_x_pct: 0,
              offset_y_pct: 0,
              snap_preset: "",
              follow_16x9: false,
            });
            showToast(`🎯 已定位至 (${Math.round(nx * 100)}%, ${Math.round(ny * 100)}%)（不受安全框阻挡）`, 1800);
          }
        }
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  })();

  $("#btn-toggle-shot-panel").onclick = () => {
    state.shotPanelCollapsed = !state.shotPanelCollapsed;
    renderShotPanel();
  };

  $$("#preview-ratio-tabs .seg-btn").forEach((b) => {
    b.onclick = () => {
      state.reviewRatio = b.dataset.ratio;
      clampReviewLangToRatio();
      resetPreviewZoom();
      $$("#preview-ratio-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      // Re-render editor controls so sliders & snap highlight immediately reflect this ratio's independent layout
      renderReviewStage();
      requestPreview(true);
      persistUiState();
    };
  });

  $("#chk-safe-guides").onchange = (ev) => {
    $("#preview-guides").classList.toggle("hidden", !ev.target.checked);
  };

  $("#rng-timeline").addEventListener("input", (ev) => {
    state.previewTs = parseFloat(ev.target.value);
    syncActiveShotToTs(state.previewTs);
    renderShotPanel();
    requestPreview(false);
  });

  $("#btn-prev-sub").onclick = () => stepSubtitle(-1);
  $("#btn-next-sub").onclick = () => stepSubtitle(1);

  // Strictly one-way 3:4 -> 9:16 sync toggle (shown in 3:4; 9:16 edits NEVER affect 3:4!)
  $("#chk-sync-shot-ratios").onchange = (ev) => {
    state.syncShotRatios = ev.target.checked;
    renderReviewStage();
    persistUiState();
    showToast(
      state.syncShotRatios
        ? "已开启单向同步：在 3:4 中的修改会自动继承给 9:16（在 9:16 中单独修改永远不影响 3:4）"
        : "已暂停同步：后续在 3:4 中的修改仅作用于 3:4，不再覆盖 9:16",
      2800,
    );
  };

  // One-click revert selected 9:16 shot(s) back to inherit from 3:4
  $("#btn-inherit-shot-3x4").onclick = async () => {
    if (!state.project) return;
    const targetIds = getSelectedShotIds();
    if (!targetIds.length) return;
    const { shots, saved_at, undo } = await api("/api/project/update-shot", {
      shot_ids: targetIds,
      ratio: "9:16",
      inherit_from_3x4: true,
    });
    state.project.shots = shots;
    if (saved_at) markAutoSaved(saved_at);
    updateUndoButtons(undo);
    renderShotPanel();
    requestPreview(true);
    showToast(
      targetIds.length > 1
        ? `已将 ${targetIds.length} 个 9:16 镜头恢复为继承 3:4 构图`
        : "已将当前 9:16 镜头恢复为继承 3:4 构图",
      2000,
    );
  };

  // Per-shot mode buttons (3:4 syncs -> 9:16 when checked; 9:16 ALWAYS independent of 3:4!)
  $$("#active-shot-controls .mode-btn").forEach((b) => {
    b.onclick = async () => {
      if (!state.project) return;
      const targetIds = getSelectedShotIds();
      if (!targetIds.length) return;
      const doSyncTo916 = state.reviewRatio === "3:4" && state.syncShotRatios;
      const { shots, saved_at, undo } = await api("/api/project/update-shot", {
        shot_ids: targetIds,
        mode: b.dataset.mode,
        ratio: state.reviewRatio,
        sync_ratios: doSyncTo916,
      });
      state.project.shots = shots;
      if (saved_at) markAutoSaved(saved_at);
      updateUndoButtons(undo);
      renderShotPanel();
      requestPreview(true);
      const scopeTag = doSyncTo916 ? "3:4→9:16" : `仅 ${state.reviewRatio}`;
      if (targetIds.length > 1) {
        showToast(`已将 ${targetIds.length} 个镜头批量设为「${MODE_LABELS[b.dataset.mode] || b.dataset.mode}」（${scopeTag}）`, 2200);
      } else if (state.reviewRatio === "9:16") {
        showToast(`已单独修改 9:16 为「${MODE_LABELS[b.dataset.mode] || b.dataset.mode}」（不影响 3:4）`, 1800);
      } else if (!doSyncTo916) {
        showToast(`已单独修改 3:4 为「${MODE_LABELS[b.dataset.mode] || b.dataset.mode}」`, 1800);
      }
    };
  });

  $("#btn-select-all-shots").onclick = () => {
    const shots = state.project?.shots || [];
    if (!shots.length) return;
    if (state.selectedShotIds.size >= shots.length && shots.length > 1) {
      state.selectedShotIds = new Set([state.reviewShotId || shots[0].id]);
      renderShotPanel();
      showToast("已退回单选当前镜头", 1600);
    } else {
      state.selectedShotIds = new Set(shots.map((s) => s.id));
      renderShotPanel();
      showToast(`已全选全部 ${shots.length} 个镜头，点击上方显示模式即可批量应用`, 2400);
    }
  };

  // Mouse drag marquee (rubber-band) multi-select inside #shot-filmstrip
  (() => {
    const strip = $("#shot-filmstrip");
    if (!strip) return;
    let dragging = false;
    let moved = false;
    let startX = 0;
    let startY = 0;
    let additive = false;
    let baseSelection = new Set();
    let boxEl = null;

    const onMove = (ev) => {
      if (!dragging) return;
      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      if (!moved && Math.hypot(dx, dy) < 6) return;
      if (!moved) {
        moved = true;
        boxEl = document.createElement("div");
        boxEl.className = "shot-marquee-box";
        document.body.appendChild(boxEl);
      }
      const left = Math.min(startX, ev.clientX);
      const top = Math.min(startY, ev.clientY);
      const width = Math.abs(dx);
      const height = Math.abs(dy);
      boxEl.style.left = `${left}px`;
      boxEl.style.top = `${top}px`;
      boxEl.style.width = `${width}px`;
      boxEl.style.height = `${height}px`;

      const nextSel = additive ? new Set(baseSelection) : new Set();
      strip.querySelectorAll(".shot-card").forEach((card) => {
        const r = card.getBoundingClientRect();
        const hit = !(r.right < left || r.left > left + width || r.bottom < top || r.top > top + height);
        const sid = card.dataset.shotId;
        if (hit && sid) nextSel.add(sid);
        card.classList.toggle("selected", sid ? nextSel.has(sid) : false);
      });
      state.selectedShotIds = nextSel;
    };

    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      if (boxEl) {
        boxEl.remove();
        boxEl = null;
      }
      if (moved) {
        state.suppressNextShotClick = true;
        setTimeout(() => { state.suppressNextShotClick = false; }, 60);
        if (state.selectedShotIds.size) {
          const firstSel = Array.from(state.selectedShotIds)[0];
          if (!state.selectedShotIds.has(state.reviewShotId)) {
            state.reviewShotId = firstSel;
            const sh = state.project?.shots?.find((s) => s.id === firstSel);
            if (sh) {
              state.previewTs = (sh.start + sh.end) / 2.0;
              $("#rng-timeline").value = state.previewTs.toFixed(1);
              requestPreview(true);
            }
          }
          renderShotPanel();
          if (state.selectedShotIds.size > 1) {
            showToast(`已框选 ${state.selectedShotIds.size} 个镜头，点击上方显示模式可批量应用`, 2200);
          }
        } else {
          renderShotPanel();
        }
      }
    };

    strip.addEventListener("mousedown", (ev) => {
      if (ev.button !== 0 || !state.project?.shots?.length) return;
      dragging = true;
      moved = false;
      startX = ev.clientX;
      startY = ev.clientY;
      additive = Boolean(ev.metaKey || ev.ctrlKey || ev.shiftKey);
      baseSelection = new Set(state.selectedShotIds);
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  })();

  let shotDebounce = null;
  $("#rng-shot-val").addEventListener("input", (ev) => {
    if (!state.project || !state.reviewShotId) return;
    const sh = state.project.shots.find((s) => s.id === state.reviewShotId);
    if (!sh) return;
    const targetIds = getSelectedShotIds();
    const v = parseFloat(ev.target.value);
    const lbl = $("#lbl-shot-val");
    if (lbl) lbl.textContent = `${Math.round(v * 100)}%`;
    clearTimeout(shotDebounce);
    shotDebounce = setTimeout(async () => {
      const scfg = getShotCfgForRatio(sh, state.reviewRatio);
      const doSyncTo916 = state.reviewRatio === "3:4" && state.syncShotRatios;
      const body = scfg.mode === "custom_scale"
        ? { shot_ids: targetIds, scale: v, ratio: state.reviewRatio, sync_ratios: doSyncTo916 }
        : { shot_ids: targetIds, offset_x: v, ratio: state.reviewRatio, sync_ratios: doSyncTo916 };
      const { shots, saved_at, undo } = await api("/api/project/update-shot", body);
      state.project.shots = shots;
      if (saved_at) markAutoSaved(saved_at);
      updateUndoButtons(undo);
      renderShotPanel();
      requestPreview(true);
    }, 180);
  });
  const resetShotSlider = async () => {
    if (!state.project || !state.reviewShotId) return;
    const sh = state.project.shots.find((s) => s.id === state.reviewShotId);
    if (!sh) return;
    const targetIds = getSelectedShotIds();
    clearTimeout(shotDebounce);
    const scfg = getShotCfgForRatio(sh, state.reviewRatio);
    const isScale = scfg.mode === "custom_scale";
    const defVal = isScale ? 1.0 : 0.0;
    $("#rng-shot-val").value = String(defVal);
    const lbl = $("#lbl-shot-val");
    if (lbl) lbl.textContent = `${Math.round(defVal * 100)}%`;
    const doSyncTo916 = state.reviewRatio === "3:4" && state.syncShotRatios;
    const body = isScale
      ? { shot_ids: targetIds, scale: defVal, ratio: state.reviewRatio, sync_ratios: doSyncTo916 }
      : { shot_ids: targetIds, offset_x: defVal, ratio: state.reviewRatio, sync_ratios: doSyncTo916 };
    const { shots, saved_at, undo } = await api("/api/project/update-shot", body);
    state.project.shots = shots;
    if (saved_at) markAutoSaved(saved_at);
    updateUndoButtons(undo);
    renderShotPanel();
    requestPreview(true);
    const prefix = targetIds.length > 1 ? `已将 ${targetIds.length} 个镜头的` : "";
    showToast(isScale ? `${prefix}自由缩放恢复默认 (100%)` : `${prefix}水平焦点偏移归零 (0%)`, 1800);
  };
  $("#rng-shot-val").addEventListener("dblclick", resetShotSlider);
  $("#shot-slider-label").addEventListener("dblclick", resetShotSlider);

  $("#btn-split-shot").onclick = async () => {
    if (!state.project) return;
    try {
      const { shots, active_shot_id, saved_at, undo } = await api("/api/project/split-shot", {
        timestamp: state.previewTs,
      });
      state.project.shots = shots;
      if (active_shot_id) state.reviewShotId = active_shot_id;
      if (saved_at) markAutoSaved(saved_at);
      updateUndoButtons(undo);
      renderProjectSummary();
      renderShotPanel();
      requestPreview(true);
      showToast(`已在 ${state.previewTs.toFixed(1)}s 拆分镜头，当前共 ${shots.length} 个镜头`);
    } catch (e) {
      showToast(e.message, 3500);
    }
  };

  $("#btn-detect-shots").onclick = async () => {
    if (!state.project) return;
    const btn = $("#btn-detect-shots");
    btn.disabled = true;
    btn.textContent = "识别中...";
    try {
      const { shots, saved_at, undo } = await api("/api/project/detect-shots", {});
      state.project.shots = shots;
      syncActiveShotToTs(state.previewTs);
      if (saved_at) markAutoSaved(saved_at);
      updateUndoButtons(undo);
      renderProjectSummary();
      renderShotPanel();
      requestPreview(true);
      showToast(`已自动识别并切分为 ${shots.length} 个镜头`);
    } catch (e) {
      showToast(e.message, 4000);
    } finally {
      btn.disabled = false;
      btn.textContent = "⚡ 自动识镜头";
    }
  };

  // Library actions
  $("#btn-save-library").onclick = saveLibraryChanges;
  $("#btn-reset-library").onclick = async () => {
    const { settings } = await api("/api/settings/reset-defaults", {});
    state.settings = settings;
    renderLibraryView();
    renderPresetMatrix();
    showToast("已重置为默认品牌资产与 12 套预设");
  };

  // History refresh
  $("#btn-refresh-history").onclick = refreshHistory;

  // Preferences Modal
  const openPrefs = () => {
    $("#pref-output-root").value = state.settings.output_root || "";
    $("#pref-concurrency").value = String(state.settings.concurrency || 2);
    $("#pref-hw-accel").checked = Boolean(state.settings.use_hw_accel);
    $("#pref-ai-badge").checked = Boolean(state.settings.ai_badge_auto);
    $("#pref-fade-dur").value = state.settings.ending_fade_duration ?? 1.0;
    $("#pref-update-repo").value = state.settings.update_repo_url || "";
    $("#pref-update-token").value = state.settings.update_token || "";
    $("#pref-auto-update").checked = state.settings.auto_check_update !== false;
    $("#settings-modal").classList.remove("hidden");
  };
  $("#btn-open-settings").onclick = openPrefs;
  $("#btn-pick-output").onclick = async () => {
    const ps = await pickPath({ title: "选择成品输出目录", allowFiles: false, allowDirs: true });
    if (!ps[0]) return;
    try {
      const { settings } = await api("/api/settings/save", { output_root: ps[0] });
      state.settings = settings;
      updateOutputDirDisplay();
      updateActionBar();
      showToast(`输出目录已更新：${basename(settings.output_root)}`);
    } catch (e) {
      showToast("更新输出目录失败: " + e.message, 3500);
    }
  };
  $("#btn-close-settings").onclick = () => $("#settings-modal").classList.add("hidden");
  $("#btn-cancel-settings").onclick = () => $("#settings-modal").classList.add("hidden");
  $("#btn-pref-browse").onclick = async () => {
    const ps = await pickPath({ title: "选择默认成品输出目录", allowFiles: false, allowDirs: true });
    if (ps[0]) $("#pref-output-root").value = ps[0];
  };
  $("#btn-save-settings").onclick = async () => {
    const { settings } = await api("/api/settings/save", {
      output_root: $("#pref-output-root").value.trim(),
      concurrency: Number($("#pref-concurrency").value),
      use_hw_accel: $("#pref-hw-accel").checked,
      ai_badge_auto: $("#pref-ai-badge").checked,
      ending_fade_duration: Number($("#pref-fade-dur").value) || 1.0,
      update_repo_url: $("#pref-update-repo").value.trim(),
      update_token: $("#pref-update-token").value.trim(),
      auto_check_update: $("#pref-auto-update").checked,
    });
    state.settings = settings;
    updateOutputDirDisplay();
    $("#settings-modal").classList.add("hidden");
    updateActionBar();
    showToast("偏好设置已保存");
  };

  // Logs & Version Modals
  $("#btn-open-logs").onclick = openLogsModal;
  $("#btn-close-logs").onclick = closeLogsModal;
  $$("#logs-level-tabs .seg-btn").forEach((b) => {
    b.onclick = () => {
      state.logsLevel = b.dataset.lvl;
      $$("#logs-level-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      refreshLogsAndDiagnostics(false);
    };
  });
  $("#logs-search").addEventListener("input", () => refreshLogsAndDiagnostics(false));
  $("#btn-logs-clear").onclick = async () => {
    await api("/api/logs/clear", {});
    refreshLogsAndDiagnostics(false);
  };
  $("#btn-logs-open-dir").onclick = () => {
    if (state.logsDir) openInFinder(state.logsDir);
  };
  $("#btn-logs-copy").onclick = async () => {
    const diag = state.lastDiagnostics || {};
    const head = [
      `=== K&F Video Delivery Studio Diagnostics ===`,
      `Version: v${diag.version_info?.version || "1.0.0"} (build ${diag.version_info?.build || "-"})`,
      `System: ${diag.system?.os || ""} ${diag.system?.arch || ""} | Python ${diag.system?.python || ""}`,
      ...(diag.checks || []).map((c) => `Check [${c.ok ? "OK" : "FAIL"}] ${c.name}: ${c.detail}`),
      `=== Recent Logs (${state.lastLogs.length}) ===`,
      ...state.lastLogs.map((e) => `[${e.timestamp}] [${e.level}] [${e.module}] ${e.message}`),
    ].join("\n");
    try {
      await navigator.clipboard.writeText(head);
      showToast("已复制完整诊断报告与运行日志到剪贴板");
    } catch (_) {
      showToast("复制失败，请点击「打开日志目录」直接发送日志文件");
    }
  };

  $("#btn-open-version").onclick = () => runCheckUpdate(false);
  $("#btn-close-version").onclick = () => $("#version-modal").classList.add("hidden");
  $("#btn-ver-ok").onclick = () => $("#version-modal").classList.add("hidden");
  $("#btn-check-update").onclick = () => runCheckUpdate(false);
  $("#btn-install-update").onclick = startInstallUpdate;
  $("#btn-close-upd-res").onclick = () => $("#update-result-modal").classList.add("hidden");
  $("#btn-upd-res-close").onclick = () => $("#update-result-modal").classList.add("hidden");
  $("#btn-upd-res-changelog").onclick = () => {
    $("#update-result-modal").classList.add("hidden");
    openVersionModal();
  };
  $("#btn-upd-res-retry").onclick = () => {
    $("#update-result-modal").classList.add("hidden");
    runCheckUpdate(false);
  };
  $("#btn-upd-res-install").onclick = startInstallUpdate;
  $("#btn-ver-open-logs").onclick = () => {
    $("#version-modal").classList.add("hidden");
    openLogsModal();
  };

  // Visual drag highlight
  const dz = $("#global-drop-zone");
  window.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("drag-over");
  });
  window.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("drag-over");
  });
}

function stepSubtitle(delta) {
  const subs = state.project?.subtitles || [];
  if (!subs.length) return;
  const idx = subs.findIndex((s) => s.id === state.reviewSubId);
  const nxt = subs[(idx + delta + subs.length) % subs.length];
  state.reviewSubId = nxt.id;
  state.selectedSubIds = new Set([nxt.id]);
  state.lastSubAnchorId = nxt.id;
  state.previewTs = nxt.start + Math.min(0.6, nxt.duration / 2);
  syncActiveShotToTs(state.previewTs);
  renderReviewStage();
  requestPreview(true);
}

async function bootstrap() {
  bindEvents();
  try {
    const data = await api("/api/bootstrap");
    state.versionInfo = data.version_info || { version: "1.0.0", build: "" };
    $("#sidebar-version-text").textContent = `v${state.versionInfo.version}`;
    state.settings = data.settings;
    state.project = data.project;
    state.history = data.history || [];
    state.sampleDetected = data.sample_detected || {};
    const ui = data.ui_state || {};

    // Restore preset selection from cache if saved, else default all enabled
    if (Array.isArray(ui.selectedPresetIds) && ui.selectedPresetIds.length) {
      ui.selectedPresetIds.forEach((id) => state.selectedPresetIds.add(id));
    } else {
      state.settings.presets.forEach((p) => {
        if (p.enabled) state.selectedPresetIds.add(p.id);
      });
    }

    if (ui.reviewLang) state.reviewLang = ui.reviewLang;
    if (ui.reviewRatio) {
      state.reviewRatio = ui.reviewRatio;
      $$("#preview-ratio-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x.dataset.ratio === state.reviewRatio));
    }
    if (typeof ui.syncLayoutAllLangs === "boolean") {
      state.syncLayoutAllLangs = ui.syncLayoutAllLangs;
      $("#chk-sync-all-langs").checked = state.syncLayoutAllLangs;
    }
    if (typeof ui.syncShotRatios === "boolean") {
      state.syncShotRatios = ui.syncShotRatios;
      const syncShotEl = $("#chk-sync-shot-ratios");
      if (syncShotEl) syncShotEl.checked = state.syncShotRatios;
    }
    if (typeof ui.verticalWatermark === "boolean") {
      state.verticalWatermark = ui.verticalWatermark;
      $("#chk-vert-watermark").checked = state.verticalWatermark;
    }
    if (typeof ui.verticalEnding === "boolean") {
      state.verticalEnding = ui.verticalEnding;
      $("#chk-vert-ending").checked = state.verticalEnding;
    }
    if (Array.isArray(ui.confirmedVersions)) {
      state.confirmedVersions = new Set(ui.confirmedVersions.map(String));
    }

    updateOutputDirDisplay();
    if (state.sampleDetected.video && state.sampleDetected.timeline && state.sampleDetected.table) {
      $("#btn-load-sample").classList.remove("hidden");
    }

    if (state.project) {
      state.inputs = {
        video: state.project.video?.path || "",
        timeline: state.project.timeline?.path || "",
        table: state.project.table?.path || "",
      };
      syncModePresetSelection(state.project);
      clampReviewLangToRatio();
      state.reviewSubId = ui.reviewSubId || state.project.subtitles[0]?.id || null;
      state.selectedSubIds = new Set(state.reviewSubId ? [state.reviewSubId] : []);
      state.lastSubAnchorId = state.reviewSubId;
      state.reviewShotId = ui.reviewShotId || state.project.shots[0]?.id || null;
      state.previewTs = ui.previewTs != null ? Number(ui.previewTs) : (state.project.subtitles[0]?.start + 0.6 || 5.0);
    }

    renderPresetMatrix();
    renderLibraryView();
    updateInputSlotsUI();
    updateUndoButtons(data.undo);
    updateConfirmationUI();
    updateActionBar();
    if (state.project) {
      renderProjectSummary();
      markAutoSaved(data.last_saved_at);
      const restoreView = ui.activeView || "workspace";
      switchView(restoreView, true);
      if (data.restored_from_cache) {
        showToast(`已自动恢复上次操作进度${data.last_saved_at ? `（保存于 ${data.last_saved_at}）` : ""}`, 3600);
      }
    }
    // Silent non-blocking update check 2s after startup if repo URL is configured
    if (state.settings?.auto_check_update !== false && (state.settings?.update_repo_url || "").trim()) {
      setTimeout(() => runCheckUpdate(true), 2000);
    }
  } catch (e) {
    showToast("初始化连接引擎失败: " + e.message, 5000);
  }
}

bootstrap();
