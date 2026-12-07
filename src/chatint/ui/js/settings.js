/**
 * Settings modal (General, Providers, Web Search) and Model Pricing/Thinking sub-modal
 * (`NEW-M4`, `NEW-M5`, `R6`).
 */

import { callApi } from "./api.js";
import { applyTheme, showConfirmDialog, showNoticeDialog, showPromptDialog } from "./dialogs.js";
import {
  renderTabs,
  renderTokenStats,
  syncAllPaneModelDropdowns,
  syncAllPaneWebSearchButtons,
} from "./panes.js";
import {
  PRIMARY_WEB_SEARCH_MODEL,
  THINKING_LEVELS,
  VALID_THINKING_LEVELS,
  el,
  escapeHtml,
  forEachOpenPane,
  formatBytesHuman,
  getDefaultThinkingLevel,
  getVerifiedProviderModels,
  getWebSearchAvailability,
  isLoopbackBaseUrl,
  normalizeAgentMode,
  normalizeWebSearchModelsClient,
  renderIcons,
  resolveProviderDisplayName,
  state,
  stripModelPrefix,
  uiHooks,
} from "./state.js";

const MAX_CHAT_SIZE_PRESETS = [
  { value: "25", label: "25 MB" },
  { value: "50", label: "50 MB (Default)" },
  { value: "100", label: "100 MB" },
  { value: "250", label: "250 MB" },
  { value: "500", label: "500 MB" },
  { value: "1024", label: "1 GB" },
  { value: "0", label: "No limit" },
];

const MAX_TOTAL_STORAGE_PRESETS = [
  { value: "512", label: "512 MB" },
  { value: "1024", label: "1 GB" },
  { value: "2048", label: "2 GB (Default)" },
  { value: "5120", label: "5 GB" },
  { value: "10240", label: "10 GB" },
  { value: "25600", label: "25 GB" },
  { value: "0", label: "No limit" },
];

const MAX_CHAT_ASSETS_SIZE_PRESETS = [
  { value: "25", label: "25 MB" },
  { value: "50", label: "50 MB" },
  { value: "100", label: "100 MB (Default)" },
  { value: "250", label: "250 MB" },
  { value: "500", label: "500 MB" },
  { value: "1024", label: "1 GB" },
  { value: "0", label: "No limit" },
];

function normalizeQuotaSelectValue(rawVal, fallback = "0") {
  const s = String(rawVal ?? "").trim();
  if (!s) return fallback;
  const low = s.toLowerCase();
  if (low === "0" || low === "unlimited" || low === "no limit" || low === "none") return "0";
  const num = Number(s);
  if (!Number.isFinite(num) || num < 0) return fallback;
  return s;
}

function buildQuotaOptionsHtml(presets, currentVal, fallback) {
  const norm = normalizeQuotaSelectValue(currentVal, fallback);
  let matched = false;
  const opts = presets.map((p) => {
    const isSel = Number(p.value) === Number(norm) && !matched;
    if (isSel) matched = true;
    return `<option value="${escapeHtml(p.value)}" ${isSel ? "selected" : ""}>${escapeHtml(p.label)}</option>`;
  });
  if (!matched) {
    opts.unshift(`<option value="${escapeHtml(norm)}" selected>Custom (${escapeHtml(norm)} MB)</option>`);
  }
  return opts.join("");
}

let activeConfigModelRef = null;

export function sanitizeProviderNameAlpha(raw) {
  return String(raw || "").replace(/[^A-Za-z]/g, "");
}

export function validateAllProviders(providersList = null) {
  const list = providersList || (state.settingsBuffer ? state.settingsBuffer.providers : state.providers);
  const seen = new Set();
  for (const p of list) {
    const name = (p.name || "").trim();
    if (!name || !/^[A-Za-z]+$/.test(name)) {
      return `Provider name "${name || "(empty)"}" must contain only English alphabet letters (A-Z, a-z) with no spaces, numbers, dashes, underscores, or special characters.`;
    }
    const upper = name.toUpperCase();
    if (seen.has(upper)) {
      return `Duplicate provider name "${name}". No two providers can have the same name (even with different case).`;
    }
    seen.add(upper);
  }
  return null;
}

export function refreshProviderAccessibility(prov) {
  if (!prov) return;
  const typedKey = (prov.api_key || "").trim();
  const hasFetched = Array.isArray(prov.fetched_model_ids) && prov.fetched_model_ids.length > 0;
  const loopbackReady = !prov.clear_api_key && isLoopbackBaseUrl(prov.base_url) && (prov.sync_status === "ready" || hasFetched);
  const hasCredentials = Boolean(typedKey || (!prov.clear_api_key && prov.has_api_key) || loopbackReady);
  const verifiedModels = getVerifiedProviderModels(prov);
  prov.has_api_key = Boolean(hasCredentials);
  prov.is_accessible = Boolean(
    prov.is_enabled && hasCredentials && (prov.sync_status === "ready" || hasFetched) && verifiedModels.length > 0
  );
}

export function openSettingsModal() {
  state.webSearchModels = normalizeWebSearchModelsClient(state.webSearchModels);
  const clonedProviders = JSON.parse(JSON.stringify(state.providers));
  clonedProviders.forEach((p) => {
    p._saved_has_api_key = Boolean(p.has_api_key);
    p._clearedSavedKey = false;
    p._isFetching = false;
    p._keyEdited = false;
    p._urlEdited = false;
  });
  state.settingsBuffer = {
    providers: clonedProviders,
    settings: JSON.parse(JSON.stringify(state.settings)),
    webSearchModels: JSON.parse(JSON.stringify(state.webSearchModels)),
    globalAgentsMd: { loaded: false, dirty: false, path: "data/AGENTS.md", content: "" },
    activeProviderId: state.activeProviderId || (state.providers[0] ? state.providers[0].id : null),
    masterSettingsTab: state.masterSettingsTab || "general",
  };
  updateMasterTabsUI();
  renderSettingsContent({ resetScroll: true });
  el.settingsModal.classList.add("open");
  renderIcons(el.settingsModal);
}

export function closeSettingsModal(saved = false) {
  if (!saved) {
    applyTheme(state.settings.theme || "dark");
  }
  state.settingsBuffer = null;
  el.settingsModal.classList.remove("open");
}

export function updateMasterTabsUI() {
  const curTab = state.settingsBuffer ? state.settingsBuffer.masterSettingsTab : state.masterSettingsTab;
  el.masterTabGeneral.classList.toggle("active", curTab === "general");
  el.masterTabProviders.classList.toggle("active", curTab === "providers");
  if (el.masterTabWebSearch) {
    el.masterTabWebSearch.classList.toggle("active", curTab === "websearch");
  }
}

export function openModelConfigModal(prov, modelObj, options = {}) {
  const isWebSearch = Boolean(options.isWebSearch);
  activeConfigModelRef = { prov, modelObj, isWebSearch };
  el.modelConfigTitle.textContent = `${modelObj.name || modelObj.id}${isWebSearch ? " (Pricing)" : ""}`;
  el.modelInputPrice.value = Number(modelObj.input_price || 0);
  el.modelCachedPrice.value = Number(modelObj.cached_input_price || 0);
  el.modelOutputPrice.value = Number(modelObj.output_price || 0);
  el.modelSupportsThinkingCheck.checked = Boolean(modelObj.supports_thinking);
  if (el.modelThinkingConfigRow) {
    el.modelThinkingConfigRow.style.display = isWebSearch ? "none" : "flex";
  }
  el.modelConfigModal.classList.add("open");
}

export function closeModelConfigModal(save = false) {
  if (save && activeConfigModelRef) {
    const { modelObj, isWebSearch } = activeConfigModelRef;
    const inVal = parseFloat(el.modelInputPrice.value);
    const cacheVal = parseFloat(el.modelCachedPrice.value);
    const outVal = parseFloat(el.modelOutputPrice.value);
    modelObj.input_price = Number.isFinite(inVal) && inVal >= 0 ? inVal : 0.0;
    modelObj.cached_input_price = Number.isFinite(cacheVal) && cacheVal >= 0 ? cacheVal : 0.0;
    modelObj.output_price = Number.isFinite(outVal) && outVal >= 0 ? outVal : 0.0;
    if (!isWebSearch) {
      modelObj.supports_thinking = el.modelSupportsThinkingCheck.checked ? 1 : 0;
    }
    renderSettingsContent();
  }
  activeConfigModelRef = null;
  el.modelConfigModal.classList.remove("open");
}

function applyFetchedModelsToProvider(prov, res, { autoAdd = false } = {}) {
  const fetched = res.models || [];
  const fetchedIds = fetched.map((m) => m.id);
  const cleanFetchedIds = new Set(fetchedIds.map((id) => stripModelPrefix(id).toLowerCase()));
  const retained = (prov.models || []).filter(
    (m) => m && m.id && cleanFetchedIds.has(stripModelPrefix(m.id).toLowerCase())
  );

  if (autoAdd && retained.length < 5) {
    const cleanRetainedIds = new Set(retained.map((m) => stripModelPrefix(m.id).toLowerCase()));
    for (const candidate of fetched) {
      if (retained.length >= 5) break;
      const cleanCandId = stripModelPrefix(candidate.id).toLowerCase();
      if (cleanRetainedIds.has(cleanCandId)) continue;
      const isThinking = /o1|o3|r1|reasoning|thinking/i.test(candidate.id)
        ? 1
        : (candidate.supports_thinking || 0);
      retained.push({
        id: candidate.id,
        name: candidate.name || candidate.id,
        supports_thinking: isThinking,
        input_price: candidate.input_price || 0.0,
        cached_input_price: candidate.cached_input_price || 0.0,
        output_price: candidate.output_price || 0.0,
      });
      cleanRetainedIds.add(cleanCandId);
    }
  }

  prov.models = autoAdd ? retained.slice(0, 5) : retained;
  prov.fetched_model_ids = fetchedIds;
  prov.has_api_key = true;
  prov._keyEdited = true;
  prov.sync_status = res.sync_status || "ready";
  prov.sync_error = res.sync_error || "";
  refreshProviderAccessibility(prov);
  return { fetched, cleanFetchedIds };
}

function applyFetchedModelsToWebSearch(buf, fetched, cleanFetchedIds, { autoAdd = false } = {}) {
  const [wsPrimary, ...wsFallbacks] = normalizeWebSearchModelsClient(buf.webSearchModels);
  const retainedWs = wsFallbacks.filter((m) => cleanFetchedIds.has(stripModelPrefix(m.id).toLowerCase()));
  const wsModels = [wsPrimary, ...retainedWs];

  if (autoAdd && wsModels.length < 5) {
    const configuredWsIds = new Set(wsModels.map((m) => stripModelPrefix(m.id).toLowerCase()));
    for (const candidate of fetched) {
      if (wsModels.length >= 5) break;
      const canonicalId = stripModelPrefix(candidate.id);
      if (configuredWsIds.has(canonicalId.toLowerCase())) continue;
      wsModels.push({
        id: canonicalId,
        name: candidate.name || canonicalId,
        input_price: candidate.input_price || 0.0,
        cached_input_price: candidate.cached_input_price || 0.0,
        output_price: candidate.output_price || 0.0,
      });
      configuredWsIds.add(canonicalId.toLowerCase());
    }
  }

  buf.webSearchModels = normalizeWebSearchModelsClient(wsModels);
}

async function runProviderFetchAction({
  prov,
  btn,
  idleHtml,
  useTypedBaseUrl = false,
  onSuccess,
  failPrefix = "Could not fetch models",
}) {
  if (prov && prov._isFetching) return;
  const sessionBuf = state.settingsBuffer;
  const rawKey = prov ? String(prov.api_key || "") : "";
  const typedKey = rawKey.trim().length > 0 ? rawKey : null;
  // Pass `""` (not `null`) when `useTypedBaseUrl` is true and user cleared `#prov-base-url-input` (`NEW-M5`)
  const typedBaseUrl = useTypedBaseUrl && prov ? String(prov.base_url ?? "").trim() : null;
  const isEnabled = prov ? Boolean(prov.is_enabled) : true;
  const clearApiKey = Boolean(prov && prov.clear_api_key && !typedKey);
  const provName = prov ? (prov.name || null) : null;

  if (prov) prov._isFetching = true;
  const siblingBtns = Array.from(
    el.settingsTabContent?.querySelectorAll(".auto-add-models-btn, .fetch-models-btn, .ws-auto-add-models-btn, .ws-fetch-models-btn") || []
  );
  siblingBtns.forEach((b) => {
    b.disabled = true;
  });
  btn.disabled = true;
  btn.innerHTML = '<i data-lucide="loader" style="width: 11px; height: 11px;"></i> Fetching...';
  renderIcons(btn);

  let res = null;
  let callErr = null;
  try {
    res = await callApi(
      "fetch_provider_models",
      prov ? prov.id : "",
      typedKey,
      typedBaseUrl,
      isEnabled,
      clearApiKey,
      provName
    );
  } catch (err) {
    callErr = err;
  } finally {
    if (prov) prov._isFetching = false;
    siblingBtns.forEach((b) => {
      if (b.isConnected) b.disabled = false;
    });
    if (btn.isConnected) {
      btn.disabled = false;
      btn.innerHTML = idleHtml;
      renderIcons(btn);
    }
  }

  if (!state.settingsBuffer || state.settingsBuffer !== sessionBuf) {
    return;
  }

  saveGeneralTabInputs();
  saveWebSearchTabInputs();
  saveActiveProviderInputs();

  if (res && !res.error && res.models && res.models.length > 0 && prov) {
    onSuccess(res);
    return;
  }

  if (prov) {
    prov._keyEdited = true;
    prov.is_accessible = false;
    prov.fetched_model_ids = [];
    prov.sync_status = (res && res.sync_status) || "error";
    prov.sync_error = (res && res.sync_error) || "FETCH ERROR";
  }
  renderSettingsContent();
  const errMsg =
    (res && res.error) ||
    (callErr && (callErr.message || String(callErr))) ||
    "Endpoint unreachable or invalid API key";
  showNoticeDialog(`${failPrefix}: ${errMsg}`);
}

function swapModelInArray(models, mid, delta, minIdx = 0) {
  const list = models || [];
  const idx = list.findIndex((m) => m.id === mid);
  const targetIdx = idx + delta;
  if (idx < minIdx || targetIdx < minIdx || targetIdx >= list.length) {
    return null;
  }
  const arr = [...list];
  [arr[idx], arr[targetIdx]] = [arr[targetIdx], arr[idx]];
  return arr;
}

function renderConfiguredModelRow(m, idx, totalM, isWebSearch = false) {
  const inP = Number(m.input_price || 0);
  const cP = Number(m.cached_input_price || 0);
  const outP = Number(m.output_price || 0);
  const isPrimaryWs = isWebSearch && idx === 0;
  const minMoveIdx = isWebSearch ? 1 : 0;

  const upDisabled = idx <= minMoveIdx ? "disabled style='opacity:0.25;cursor:default;'" : "";
  const downDisabled = isPrimaryWs || idx === totalM - 1 ? "disabled style='opacity:0.25;cursor:default;'" : "";
  const delDisabled = isPrimaryWs ? "disabled style='opacity:0.25;cursor:not-allowed;'" : "";

  const clsPrefix = isWebSearch ? "ws-" : "";
  const upCls = isWebSearch ? "ws-move-up-btn" : "move-model-up-btn";
  const downCls = isWebSearch ? "ws-move-down-btn" : "move-model-down-btn";
  const cfgCls = isWebSearch ? "ws-model-config-btn" : "model-config-btn";
  const delCls = isWebSearch ? "ws-delete-model-btn" : "delete-model-btn";

  const badgeHtml = isWebSearch
    ? (isPrimaryWs
        ? '<span class="ws-priority-badge primary">Primary · Fixed</span>'
        : `<span class="ws-priority-badge">Fallback #${idx}</span>`)
    : "";
  const thinkTag = !isWebSearch && m.supports_thinking ? " · Thinking" : "";
  const cfgLabel = isWebSearch ? "Pricing" : "Pricing &amp; Thinking";
  const cfgTitle = isWebSearch ? "Configure Pricing" : "Configure Pricing & Thinking";
  const delTitle = isPrimaryWs ? "Primary model cannot be removed" : "Remove Model";

  return `
    <div class="model-row-item" data-list-prefix="${clsPrefix}">
      <div style="display: flex; flex-direction: column; min-width: 0; gap: 2px;">
        <div style="display: flex; align-items: center; gap: 6px; min-width: 0;">
          <span style="font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${escapeHtml(m.name || m.id)}</span>
          ${badgeHtml}
        </div>
        <span style="color: var(--text-muted); font-size: 10.5px;">$${inP}/M in · $${cP}/M cached · $${outP}/M out${thinkTag}</span>
      </div>
      <div style="display: flex; align-items: center; gap: 4px; flex-shrink: 0;">
        <button class="conv-action-btn ${upCls}" data-model-id="${escapeHtml(m.id)}" title="Move Up" ${upDisabled}>
          <i data-lucide="arrow-up" style="width: 12px; height: 12px;"></i>
        </button>
        <button class="conv-action-btn ${downCls}" data-model-id="${escapeHtml(m.id)}" title="Move Down" ${downDisabled}>
          <i data-lucide="arrow-down" style="width: 12px; height: 12px;"></i>
        </button>
        <button class="btn-secondary ${cfgCls}" data-model-id="${escapeHtml(m.id)}" style="padding: 3px 8px; font-size: 11px; display: flex; align-items: center; gap: 4px;" title="${cfgTitle}">
          <i data-lucide="sliders-horizontal" style="width: 11px; height: 11px;"></i>
          <span>${cfgLabel}</span>
        </button>
        <button class="conv-action-btn ${delCls}" data-model-id="${escapeHtml(m.id)}" title="${delTitle}" ${delDisabled}>
          <i data-lucide="trash-2" style="width: 12px; height: 12px;"></i>
        </button>
      </div>
    </div>
  `;
}

function buildDefaultModelOptionsHtml(buf, providerId, selectedModelId) {
  const defProv = buf.providers.find((p) => p.id === providerId) || buf.providers[0] || null;
  const models = Array.isArray(defProv?.models) ? defProv.models : [];
  const cleanSelected = String(selectedModelId || "").trim();
  const options = [
    `<option value="" ${!cleanSelected ? "selected" : ""}>Top Priority Model (Automatic)</option>`,
  ];
  let matched = !cleanSelected;
  for (const m of models) {
    if (!m || !m.id) continue;
    const isSel = m.id === cleanSelected;
    if (isSel) matched = true;
    options.push(`<option value="${escapeHtml(m.id)}" ${isSel ? "selected" : ""}>${escapeHtml(m.name || m.id)}</option>`);
  }
  if (!matched && cleanSelected) {
    options.push(`<option value="${escapeHtml(cleanSelected)}" selected>${escapeHtml(cleanSelected)}</option>`);
  }
  return options.join("");
}

export function renderSettingsContent(options = {}) {
  if (!state.settingsBuffer) return;
  const buf = state.settingsBuffer;
  const resetScroll = Boolean(options.resetScroll);
  const prevTab = el.settingsTabContent.dataset.renderedTab || "";
  const prevProvId = el.settingsTabContent.dataset.renderedProvId || "";
  const modalBody = el.settingsTabContent.closest(".modal-body");
  const prevModelsList = document.getElementById("prov-models-list") || document.getElementById("ws-models-list");
  const prevSubNav = el.settingsTabContent.querySelector(".providers-sub-nav");

  const prevModalScroll = !resetScroll && modalBody ? modalBody.scrollTop : 0;
  const prevSubNavScroll = !resetScroll && prevSubNav ? prevSubNav.scrollTop : 0;
  const targetProvId = buf.masterSettingsTab === "providers" ? (buf.activeProviderId || buf.providers[0]?.id || "") : "";
  const sameProviderView =
    !resetScroll &&
    prevTab === "providers" &&
    buf.masterSettingsTab === "providers" &&
    prevProvId === targetProvId;
  const sameWebSearchView = !resetScroll && prevTab === "websearch" && buf.masterSettingsTab === "websearch";
  const prevModelsScroll = (sameProviderView || sameWebSearchView) && prevModelsList ? prevModelsList.scrollTop : 0;
  const sameGeneralView = !resetScroll && prevTab === "general" && buf.masterSettingsTab === "general";
  const prevStorageDetailsOpen = sameGeneralView && Boolean(document.getElementById("storage-large-chats-details")?.open);

  el.settingsTabContent.innerHTML = "";

  if (buf.masterSettingsTab === "general") {
    const defProvId = buf.settings.default_provider || buf.providers[0]?.id || "openai";
    const defModelOptions = buildDefaultModelOptionsHtml(buf, defProvId, buf.settings.default_model);

    el.settingsTabContent.innerHTML = `
      <div class="settings-group">
        <label class="settings-label" for="setting-global-system-prompt">Global Default System Prompt</label>
        <textarea class="settings-input" id="setting-global-system-prompt" rows="3">${escapeHtml(buf.settings.global_system_prompt || "")}</textarea>
      </div>

      <div class="settings-group">
        <label class="settings-label" for="setting-default-provider">Default Provider</label>
        <select class="settings-input" id="setting-default-provider">
          ${buf.providers.map((p) => `<option value="${escapeHtml(p.id)}" ${p.id === defProvId ? "selected" : ""}>${escapeHtml(p.name)}</option>`).join("")}
        </select>
      </div>

      <div class="settings-group">
        <label class="settings-label" for="setting-default-model">Default Model</label>
        <select class="settings-input" id="setting-default-model">
          ${defModelOptions}
        </select>
      </div>

      <div class="settings-group">
        <label class="settings-label" for="setting-default-thinking">Default Thinking</label>
        <select class="settings-input" id="setting-default-thinking">
          ${THINKING_LEVELS.map(
            (lvl) => `<option value="${lvl.value}" ${lvl.value === (buf.settings.default_thinking || "medium") ? "selected" : ""}>${lvl.label}</option>`
          ).join("")}
        </select>
      </div>

      <div class="settings-group">
        <label class="settings-label" for="setting-theme">Appearance Theme</label>
        <select class="settings-input" id="setting-theme">
          <option value="dark" ${buf.settings.theme === "dark" ? "selected" : ""}>Dark Theme</option>
          <option value="light" ${buf.settings.theme === "light" ? "selected" : ""}>Light Theme</option>
        </select>
      </div>

      <div class="settings-group" style="padding-top: 8px; border-top: 1px solid var(--border-subtle);">
        <label class="settings-label" for="setting-default-workspace-dir">Default Agent Workspace Folder (Global)</label>
        <div class="ws-path-picker-row">
          <input type="text" class="settings-input" id="setting-default-workspace-dir" value="${escapeHtml(buf.settings.default_workspace_dir || "")}" placeholder="None (select per chat or browse here)" readonly>
          <button type="button" class="btn-secondary" id="browse-default-workspace-btn">Browse...</button>
          <button type="button" class="btn-secondary" id="clear-default-workspace-btn">Clear</button>
        </div>
        <span style="font-size: 11.5px; color: var(--text-muted);">Used automatically when Agent Mode is enabled on chats without a per-chat workspace override.</span>
      </div>

      <div class="settings-group">
        <label class="settings-label" for="setting-default-agent-mode">Default Agent Approval Mode</label>
        <select class="settings-input" id="setting-default-agent-mode">
          <option value="manual" ${normalizeAgentMode(buf.settings.default_agent_mode, "manual") === "manual" ? "selected" : ""}>Manual — allow reads; ask permission before file edits/deletes and commands</option>
          <option value="accept-edits" ${normalizeAgentMode(buf.settings.default_agent_mode, "manual") === "accept-edits" ? "selected" : ""}>Accept Edits — allow reads &amp; file edits/deletes; ask permission before commands</option>
          <option value="auto" ${normalizeAgentMode(buf.settings.default_agent_mode, "manual") === "auto" ? "selected" : ""}>Auto — allow reads, file edits/deletes, and commands automatically</option>
        </select>
      </div>

      <div class="settings-group">
        <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px;">
          <label class="settings-label" for="setting-global-agents-md" style="margin: 0;">Global Agent Instructions (AGENTS.md)</label>
          <span id="setting-global-agents-md-path" style="font-size: 11px; color: var(--text-muted); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;">${escapeHtml(buf.globalAgentsMd?.path || "data/AGENTS.md")}</span>
        </div>
        <textarea class="settings-input" id="setting-global-agents-md" rows="4" placeholder="Global AGENTS.md rules applied across all Agent Mode workspaces (overridden by workspace/subdirectory AGENTS.md)...">${escapeHtml(buf.globalAgentsMd?.content || "")}</textarea>
        <span style="font-size: 11.5px; color: var(--text-muted);">Stored in <code>data/AGENTS.md</code>. Precedence: current subdirectory &gt; workspace root &gt; parent repo dir &gt; global.</span>
      </div>

      <div class="settings-group" style="padding-top: 8px; border-top: 1px solid var(--border-subtle);">
        <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px;">
          <label class="settings-label" style="margin: 0;">Storage &amp; Quotas</label>
          <span id="storage-usage-summary-val" style="font-size: 11.5px; color: var(--text-muted);">Calculating usage...</span>
        </div>
        <div class="storage-quota-grid">
          <div class="storage-quota-field">
            <label class="settings-sublabel" for="setting-max-chat-size-mb">Max Size Per Chat</label>
            <select class="settings-input" id="setting-max-chat-size-mb">
              ${buildQuotaOptionsHtml(MAX_CHAT_SIZE_PRESETS, buf.settings.max_chat_size_mb, "50")}
            </select>
          </div>
          <div class="storage-quota-field">
            <label class="settings-sublabel" for="setting-max-chat-assets-mb">Max Assets Per Chat</label>
            <select class="settings-input" id="setting-max-chat-assets-mb">
              ${buildQuotaOptionsHtml(MAX_CHAT_ASSETS_SIZE_PRESETS, buf.settings.max_chat_assets_size_mb, "100")}
            </select>
          </div>
          <div class="storage-quota-field">
            <label class="settings-sublabel" for="setting-max-total-chats-mb">Max Total Chats Storage</label>
            <select class="settings-input" id="setting-max-total-chats-mb">
              ${buildQuotaOptionsHtml(MAX_TOTAL_STORAGE_PRESETS, buf.settings.max_total_chats_size_mb, "2048")}
            </select>
          </div>
        </div>
        <details class="storage-large-chats-details" id="storage-large-chats-details"${prevStorageDetailsOpen ? " open" : ""}>
          <summary class="storage-large-chats-summary">Manage Large Chats</summary>
          <div class="storage-large-chats-list" id="storage-large-chats-list">
            <div style="font-size: 11.5px; color: var(--text-muted); padding: 6px 0;">Loading conversation sizes...</div>
          </div>
        </details>
      </div>

      <div class="settings-group" style="padding-top: 6px; border-top: 1px solid var(--border-subtle);">
        <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px;">
          <div style="display: flex; flex-direction: column; gap: 2px;">
            <label class="settings-label">Diagnostics &amp; Logs</label>
            <span style="font-size: 11.5px; color: var(--text-muted);">Rotating logs with automatic API key scrubbing are saved in <code>data/logs/chatint.log</code>.</span>
          </div>
          <button type="button" class="btn-secondary" id="open-logs-folder-btn" style="display: inline-flex; align-items: center; gap: 6px; white-space: nowrap;">
            <i data-lucide="folder-open" style="width: 13px; height: 13px;"></i>
            <span>Open Logs Folder</span>
          </button>
        </div>
      </div>
    `;

    const defProvSelect = document.getElementById("setting-default-provider");
    const defModelSelect = document.getElementById("setting-default-model");
    if (defProvSelect && defModelSelect) {
      defProvSelect.onchange = () => {
        const nextPid = defProvSelect.value;
        buf.settings.default_provider = nextPid;
        const nextProv = buf.providers.find((p) => p.id === nextPid);
        const nextDefaultModel = nextProv?.models?.[0]?.id || "";
        buf.settings.default_model = nextDefaultModel;
        defModelSelect.innerHTML = buildDefaultModelOptionsHtml(buf, nextPid, nextDefaultModel);
      };
      defModelSelect.onchange = () => {
        buf.settings.default_model = defModelSelect.value;
      };
    }

    const themeSelect = document.getElementById("setting-theme");
    if (themeSelect) {
      themeSelect.onchange = () => {
        buf.settings.theme = themeSelect.value;
        applyTheme(themeSelect.value, { persistState: false });
      };
    }

    const openLogsBtn = document.getElementById("open-logs-folder-btn");
    if (openLogsBtn) {
      openLogsBtn.onclick = async () => {
        const res = await callApi("open_logs_folder");
        if (res && res.error) {
          showNoticeDialog(res.error);
        }
      };
    }

    const wsInput = document.getElementById("setting-default-workspace-dir");
    const wsBrowseBtn = document.getElementById("browse-default-workspace-btn");
    const wsClearBtn = document.getElementById("clear-default-workspace-btn");
    const agentModeSel = document.getElementById("setting-default-agent-mode");
    if (wsBrowseBtn) {
      wsBrowseBtn.onclick = async () => {
        const res = await callApi("select_workspace_folder");
        if (state.settingsBuffer !== buf) return;
        if (res && res.error) {
          showNoticeDialog(res.error);
          return;
        }
        if (res && !res.cancelled && res.path) {
          buf.settings.default_workspace_dir = res.path;
          const liveWsInput = document.getElementById("setting-default-workspace-dir");
          if (liveWsInput) liveWsInput.value = res.path;
        }
      };
    }
    if (wsClearBtn) {
      wsClearBtn.onclick = () => {
        buf.settings.default_workspace_dir = "";
        if (wsInput) wsInput.value = "";
      };
    }
    if (agentModeSel) {
      agentModeSel.onchange = () => {
        buf.settings.default_agent_mode = normalizeAgentMode(agentModeSel.value, "manual");
      };
    }

    const agentsMdInput = document.getElementById("setting-global-agents-md");
    const agentsMdPathEl = document.getElementById("setting-global-agents-md-path");
    if (agentsMdInput && buf.globalAgentsMd) {
      agentsMdInput.oninput = () => {
        buf.globalAgentsMd.content = agentsMdInput.value;
        buf.globalAgentsMd.dirty = true;
      };
      if (!buf.globalAgentsMd.loaded && window.pywebview?.api?.get_global_agents_md) {
        buf.globalAgentsMd.loaded = true;
        callApi("get_global_agents_md")
          .then((res) => {
            if (!res || res.error || !state.settingsBuffer || state.settingsBuffer !== buf) return;
            if (res.path) {
              buf.globalAgentsMd.path = res.path;
              const livePath = document.getElementById("setting-global-agents-md-path");
              if (livePath) livePath.textContent = res.path;
              else if (agentsMdPathEl) agentsMdPathEl.textContent = res.path;
            }
            if (!buf.globalAgentsMd.dirty && typeof res.content === "string") {
              buf.globalAgentsMd.content = res.content;
              const liveInput = document.getElementById("setting-global-agents-md");
              if (liveInput) liveInput.value = res.content;
            }
          })
          .catch(() => {});
      }
    }

    const maxChatSel = document.getElementById("setting-max-chat-size-mb");
    if (maxChatSel) {
      maxChatSel.onchange = () => {
        buf.settings.max_chat_size_mb = normalizeQuotaSelectValue(maxChatSel.value, "50");
      };
    }
    const maxAssetsSel = document.getElementById("setting-max-chat-assets-mb");
    if (maxAssetsSel) {
      maxAssetsSel.onchange = () => {
        buf.settings.max_chat_assets_size_mb = normalizeQuotaSelectValue(maxAssetsSel.value, "100");
      };
    }
    const maxTotalSel = document.getElementById("setting-max-total-chats-mb");
    if (maxTotalSel) {
      maxTotalSel.onchange = () => {
        buf.settings.max_total_chats_size_mb = normalizeQuotaSelectValue(maxTotalSel.value, "2048");
      };
    }

    const renderStorageSummaryIntoModal = (summary) => {
      const usageEl = document.getElementById("storage-usage-summary-val");
      const listEl = document.getElementById("storage-large-chats-list");
      if (!usageEl || !listEl || !summary) return;
      const totalBytes = Number(summary.total_bytes || 0);
      const count = Number(summary.chat_count || 0);
      usageEl.textContent = `${formatBytesHuman(totalBytes)} across ${count} ${count === 1 ? "chat" : "chats"}`;
      const convs = Array.isArray(summary.conversations) ? summary.conversations : [];
      if (convs.length === 0) {
        listEl.innerHTML = '<div style="font-size: 11.5px; color: var(--text-muted); padding: 6px 0;">No saved conversations on disk yet.</div>';
        return;
      }
      listEl.innerHTML = convs
        .map(
          (c) => `
          <div class="storage-chat-row" data-conv-id="${escapeHtml(c.id)}">
            <div class="storage-chat-meta">
              <span class="storage-chat-title" title="${escapeHtml(c.title || "Conversation")}">${escapeHtml(c.title || "Conversation")}</span>
              <span class="storage-chat-size">${escapeHtml(formatBytesHuman(c.db_size_bytes))}</span>
            </div>
            <div class="storage-chat-actions">
              <button type="button" class="btn-secondary storage-chat-export-btn" data-conv-id="${escapeHtml(c.id)}" style="padding: 3px 8px; font-size: 11px;">Export</button>
              <button type="button" class="btn-secondary storage-chat-delete-btn" data-conv-id="${escapeHtml(c.id)}" data-conv-title="${escapeHtml(c.title || "Conversation")}" style="padding: 3px 8px; font-size: 11px; color: var(--danger-text);">Delete</button>
            </div>
          </div>`
        )
        .join("");

      listEl.querySelectorAll(".storage-chat-export-btn").forEach((btn) => {
        btn.onclick = () => {
          const cid = btn.dataset.convId;
          if (cid) uiHooks.openExportModal?.(cid);
        };
      });
      listEl.querySelectorAll(".storage-chat-delete-btn").forEach((btn) => {
        btn.onclick = async () => {
          const cid = btn.dataset.convId;
          const title = btn.dataset.convTitle || "Conversation";
          if (!cid) return;
          const deleted = await uiHooks.deleteConversationFromUI?.(cid, title);
          if (deleted && state.settingsBuffer) {
            const refreshed = await callApi("get_storage_summary").catch(() => null);
            if (refreshed && !refreshed.error) {
              renderStorageSummaryIntoModal(refreshed);
            }
          }
        };
      });
    };

    callApi("get_storage_summary")
      .then((summary) => {
        if (summary && !summary.error && state.settingsBuffer && state.settingsBuffer.masterSettingsTab === "general") {
          renderStorageSummaryIntoModal(summary);
        }
      })
      .catch(() => {});
  } else if (buf.masterSettingsTab === "websearch") {
    buf.webSearchModels = normalizeWebSearchModelsClient(buf.webSearchModels);
    const geminiProv = buf.providers.find((p) => p.id === "gemini");
    const useGeminiSearch = String(buf.settings.use_gemini_web_search || "false").trim().toLowerCase() === "true";
    const { available: wsAvail, reason: wsReason } = getWebSearchAvailability(
      geminiProv,
      buf.webSearchModels,
      buf.settings
    );
    const wsStatusLine = !useGeminiSearch
      ? '<span style="color: #34a853; font-weight: 600;">Ready (DuckDuckGo)</span> · Works out of the box with any provider/model.'
      : (wsAvail
          ? '<span style="color: #34a853; font-weight: 600;">Ready (Gemini Google Search)</span> · Using your Gemini provider API key.'
          : `<span style="color: var(--danger-text); font-weight: 600;">Unavailable (${escapeHtml(wsReason)})</span> · Configure Gemini in Providers.`);

    const wsModels = buf.webSearchModels;
    const totalWs = wsModels.length;

    el.settingsTabContent.innerHTML = `
      <div class="provider-detail-pane">
        <div class="ws-toggle-card">
          <label class="ws-toggle-row" for="setting-use-gemini-web-search">
            <input type="checkbox" id="setting-use-gemini-web-search" ${useGeminiSearch ? "checked" : ""}>
            <div class="ws-toggle-meta">
              <span class="ws-toggle-title">Use Gemini Google Search</span>
              <span class="ws-toggle-desc">Off (default): uses keyless DuckDuckGo metasearch for any model. On: routes search through Gemini-grounded Google Search using your Gemini API key.</span>
            </div>
          </label>
        </div>

        <div class="websearch-info-banner">
          <div><strong>Status:</strong> ${wsStatusLine}</div>
        </div>

        <div class="settings-group ws-gemini-section${useGeminiSearch ? "" : " dimmed"}" style="margin-top: 4px;">
          <div style="display: flex; align-items: center; justify-content: space-between;">
            <label class="settings-label">Gemini Search Models (Active when Gemini Search is On · Max 5)</label>
            <div style="display: flex; gap: 6px; align-items: center;">
              <button class="btn-secondary ws-auto-add-models-btn" style="padding: 2px 8px; font-size: 11px; display: flex; align-items: center; gap: 4px;" title="Fetch Gemini models, prune missing models, and auto-add available models up to 5 total">
                <i data-lucide="plus-circle" style="width: 11px; height: 11px;"></i>
                <span>Auto add</span>
              </button>
              <button class="btn-secondary ws-fetch-models-btn" style="padding: 2px 8px; font-size: 11px; display: flex; align-items: center; gap: 4px;" title="Fetch available Gemini models and prune missing fallback models (never auto-adds)">
                <i data-lucide="refresh-cw" style="width: 11px; height: 11px;"></i>
                <span>Fetch Gemini Models</span>
              </button>
            </div>
          </div>

          <div class="models-manager-list" id="ws-models-list">
            ${wsModels.map((m, idx) => renderConfiguredModelRow(m, idx, totalWs, true)).join("")}
          </div>

          <div style="display: flex; gap: 6px; margin-top: 6px;">
            <input type="text" class="settings-input" id="ws-new-model-id-input" placeholder="Add Gemini fallback model ID (e.g. gemini-3.8-flash)..." style="font-size: 12px;">
            <button class="btn-secondary" id="ws-add-model-btn" style="padding: 5px 10px; font-size: 11.5px; white-space: nowrap;">Add Model</button>
          </div>
        </div>
      </div>
    `;

    const useGeminiCheck = document.getElementById("setting-use-gemini-web-search");
    if (useGeminiCheck) {
      useGeminiCheck.onchange = () => {
        buf.settings.use_gemini_web_search = useGeminiCheck.checked ? "true" : "false";
        renderSettingsContent();
      };
    }

    el.settingsTabContent.querySelectorAll(".ws-model-config-btn").forEach((btn) => {
      btn.onclick = () => {
        const mid = btn.dataset.modelId;
        const target = buf.webSearchModels.find((m) => m.id === mid);
        if (target) {
          openModelConfigModal(geminiProv || null, target, { isWebSearch: true });
        }
      };
    });

    const swapWsModel = (mid, delta) => {
      const swapped = swapModelInArray(buf.webSearchModels, mid, delta, 1);
      if (swapped) {
        buf.webSearchModels = swapped;
        renderSettingsContent();
      }
    };
    el.settingsTabContent.querySelectorAll(".ws-move-up-btn").forEach((btn) => {
      btn.onclick = () => swapWsModel(btn.dataset.modelId, -1);
    });
    el.settingsTabContent.querySelectorAll(".ws-move-down-btn").forEach((btn) => {
      btn.onclick = () => swapWsModel(btn.dataset.modelId, 1);
    });

    el.settingsTabContent.querySelectorAll(".ws-delete-model-btn").forEach((btn) => {
      btn.onclick = () => {
        const mid = btn.dataset.modelId;
        if (mid.toLowerCase() === PRIMARY_WEB_SEARCH_MODEL) return;
        buf.webSearchModels = buf.webSearchModels.filter((m) => m.id !== mid);
        renderSettingsContent();
      };
    });

    const wsAddBtn = document.getElementById("ws-add-model-btn");
    const wsAddInput = document.getElementById("ws-new-model-id-input");
    if (wsAddBtn && wsAddInput) {
      const triggerAddWsModel = () => {
        const mid = stripModelPrefix(wsAddInput.value.trim());
        if (!mid) return;
        const fetchedIds =
          geminiProv && Array.isArray(geminiProv.fetched_model_ids) ? geminiProv.fetched_model_ids : [];
        const cleanFetched = new Map(
          fetchedIds.map((fid) => [stripModelPrefix(fid).toLowerCase(), stripModelPrefix(fid)])
        );
        if (cleanFetched.size === 0) {
          showNoticeDialog("Please click 'Fetch Gemini Models' first (requires a valid Gemini API key).");
          return;
        }
        const canonical = cleanFetched.get(mid.toLowerCase());
        if (!canonical) {
          showNoticeDialog(
            `Model "${mid}" was not found in fetched Gemini models. Only verified Gemini models can be added.`
          );
          return;
        }
        if (buf.webSearchModels.some((m) => m.id.toLowerCase() === canonical.toLowerCase())) {
          wsAddInput.value = "";
          return;
        }
        if (buf.webSearchModels.length >= 5) {
          showNoticeDialog("Maximum 5 models can be configured for Web Search. Remove a fallback model first.");
          return;
        }
        buf.webSearchModels.push({
          id: canonical,
          name: canonical,
          input_price: 0.0,
          cached_input_price: 0.0,
          output_price: 0.0,
        });
        renderSettingsContent();
      };
      wsAddBtn.onclick = triggerAddWsModel;
      wsAddInput.onkeydown = (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          triggerAddWsModel();
        }
      };
    }

    const wsAutoAddBtn = el.settingsTabContent.querySelector(".ws-auto-add-models-btn");
    if (wsAutoAddBtn) {
      wsAutoAddBtn.onclick = async () => {
        saveGeneralTabInputs();
        saveActiveProviderInputs();
        await runProviderFetchAction({
          prov: geminiProv,
          btn: wsAutoAddBtn,
          idleHtml: '<i data-lucide="plus-circle" style="width: 11px; height: 11px;"></i> Auto add',
          failPrefix: "Could not fetch Gemini models",
          onSuccess: (res) => {
            const { fetched, cleanFetchedIds } = applyFetchedModelsToProvider(geminiProv, res, { autoAdd: false });
            applyFetchedModelsToWebSearch(buf, fetched, cleanFetchedIds, { autoAdd: true });
            renderSettingsContent();
            showNoticeDialog(
              `Fetched ${fetched.length} Gemini models. Configured search models: ${buf.webSearchModels.length}/5.`
            );
          },
        });
      };
    }

    const wsFetchBtn = el.settingsTabContent.querySelector(".ws-fetch-models-btn");
    if (wsFetchBtn) {
      wsFetchBtn.onclick = async () => {
        saveGeneralTabInputs();
        saveActiveProviderInputs();
        await runProviderFetchAction({
          prov: geminiProv,
          btn: wsFetchBtn,
          idleHtml: '<i data-lucide="refresh-cw" style="width: 11px; height: 11px;"></i> Fetch Gemini Models',
          failPrefix: "Could not fetch Gemini models",
          onSuccess: (res) => {
            const { fetched, cleanFetchedIds } = applyFetchedModelsToProvider(geminiProv, res, { autoAdd: false });
            applyFetchedModelsToWebSearch(buf, fetched, cleanFetchedIds, { autoAdd: false });
            renderSettingsContent();
            showNoticeDialog(
              `Fetched ${fetched.length} Gemini models. Preserved ${buf.webSearchModels.length} search models.`
            );
          },
        });
      };
    }
  } else {
    if (!buf.activeProviderId && buf.providers.length > 0) {
      buf.activeProviderId = buf.providers[0].id;
    }
    const activeProv = buf.providers.find((p) => p.id === buf.activeProviderId) || buf.providers[0];

    let subNavHtml = buf.providers
      .map(
        (p) => `
      <button class="provider-sub-btn ${p.id === activeProv?.id ? "active" : ""}" data-prov-id="${escapeHtml(p.id)}">
        <span>${escapeHtml(p.name || "(Unnamed)")}</span>
        ${p.is_accessible ? '<span class="prov-status-dot" style="color: #34a853; font-size: 10px;">●</span>' : ""}
      </button>
    `
      )
      .join("");

    subNavHtml += `
      <button class="add-provider-pill-btn" id="add-new-provider-btn">
        <i data-lucide="plus" style="width: 13px; height: 13px;"></i>
        <span>Add Provider</span>
      </button>
    `;

    let detailHtml = "";
    if (activeProv) {
      const isBuiltin = ["openai", "anthropic", "gemini", "openrouter", "deepseek", "ollama"].includes(activeProv.id);
      const isNativeSdkProv =
        ["anthropic", "gemini"].includes((activeProv.id || "").toLowerCase()) ||
        ["anthropic", "gemini"].includes(sanitizeProviderNameAlpha(activeProv.name).toLowerCase());
      const envKeyName = `${sanitizeProviderNameAlpha(activeProv.name).toUpperCase() || "PROVIDER"}_API_KEY`;
      const keyPlaceholder =
        activeProv.has_api_key && !activeProv.clear_api_key
          ? (activeProv.api_key_mask
              ? `Saved (${activeProv.api_key_mask}) — type a new key to replace`
              : `Saved in .env (${envKeyName}) — type a new key to replace`)
          : `Saved in .env as ${envKeyName}...`;

      const provModelsList = activeProv.models || [];
      const provModelsHtml = provModelsList.length > 0
        ? provModelsList.map((m, idx, list) => renderConfiguredModelRow(m, idx, list.length, false)).join("")
        : `<div style="padding: 10px; font-size: 11.5px; color: var(--text-muted); text-align: center;">No models configured for this provider. Click "Auto add" or add a model below.</div>`;

      detailHtml = `
        <div class="provider-detail-pane">
          <div style="display: flex; align-items: center; justify-content: space-between;">
            <div style="display: flex; align-items: center; gap: 8px;">
              <input type="text" class="settings-input" id="prov-name-input" value="${escapeHtml(activeProv.name)}" title="English letters only (A-Z, a-z)" style="font-weight: 600; width: 200px;">
            </div>
            <div style="display: flex; align-items: center; gap: 10px;">
              <label style="display: flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer;">
                <input type="checkbox" id="prov-enabled-check" ${activeProv.is_enabled ? "checked" : ""}>
                <span>Enabled</span>
              </label>
              ${!isBuiltin ? `<button class="btn-danger" id="delete-provider-btn" title="Remove Provider">Delete</button>` : ""}
            </div>
          </div>

          <div class="settings-group">
            <label class="settings-label">Endpoint Base URL</label>
            <input type="text" class="settings-input" id="prov-base-url-input" value="${escapeHtml(isNativeSdkProv ? "" : (activeProv.base_url || ""))}" placeholder="${isNativeSdkProv ? "Managed automatically by official SDK (no endpoint needed)" : "https://api.openai.com/v1"}" ${isNativeSdkProv ? "disabled" : ""}>
          </div>

          <div class="settings-group">
            <div style="display: flex; align-items: center; justify-content: space-between;">
              <label class="settings-label" id="prov-env-key-label">API Key (.env: ${escapeHtml(envKeyName)})</label>
              ${
                activeProv.has_api_key && !activeProv.clear_api_key
                  ? `<button class="btn-secondary" id="clear-api-key-btn" style="padding: 1px 7px; font-size: 10.5px;">Clear Key</button>`
                  : ""
              }
            </div>
            <div style="position: relative;">
              <input type="password" class="settings-input" id="prov-api-key-input" value="${escapeHtml(activeProv.api_key || "")}" placeholder="${escapeHtml(keyPlaceholder)}">
              <button class="icon-btn toggle-key-visibility" style="position: absolute; right: 8px; top: 6px;" title="Show/Hide">
                <i data-lucide="eye" style="width: 14px; height: 14px;"></i>
              </button>
            </div>
          </div>

          <div class="settings-group" style="margin-top: 4px;">
            <div style="display: flex; align-items: center; justify-content: space-between;">
              <label class="settings-label">Configured Models (Max 5 shown in dropdown)</label>
              <div style="display: flex; gap: 6px; align-items: center;">
                <button class="btn-secondary auto-add-models-btn" style="padding: 2px 8px; font-size: 11px; display: flex; align-items: center; gap: 4px;" title="Fetch models from endpoint, prune missing models, and auto-add available models up to 5 total">
                  <i data-lucide="plus-circle" style="width: 11px; height: 11px;"></i>
                  <span>Auto add</span>
                </button>
                <button class="btn-secondary fetch-models-btn" style="padding: 2px 8px; font-size: 11px; display: flex; align-items: center; gap: 4px;" title="Fetch models from endpoint and prune missing models (never auto-adds)">
                  <i data-lucide="refresh-cw" style="width: 11px; height: 11px;"></i>
                  <span>Fetch from Endpoint</span>
                </button>
              </div>
            </div>

            <div class="models-manager-list" id="prov-models-list">
              ${provModelsHtml}
            </div>

            <div style="display: flex; gap: 6px; margin-top: 6px;">
              <input type="text" class="settings-input" id="new-model-id-input" placeholder="Add model ID (e.g. gpt-4.5-preview)..." style="font-size: 12px;">
              <button class="btn-secondary" id="add-model-btn" style="padding: 5px 10px; font-size: 11.5px; white-space: nowrap;">Add Model</button>
            </div>
          </div>
        </div>
      `;
    }

    el.settingsTabContent.innerHTML = `
      <div class="providers-container-layout">
        <div class="providers-sub-nav">${subNavHtml}</div>
        <div style="flex: 1; min-width: 0;">${detailHtml}</div>
      </div>
    `;

    const provNameInput = document.getElementById("prov-name-input");
    if (provNameInput && activeProv) {
      provNameInput.oninput = () => {
        const cleaned = sanitizeProviderNameAlpha(provNameInput.value);
        if (provNameInput.value !== cleaned) {
          provNameInput.value = cleaned;
        }
        // Assign unconditionally so clearing `#prov-name-input` to "" fails validation cleanly (`NEW-M5`)
        activeProv.name = cleaned;
        const subBtnSpan = el.settingsTabContent.querySelector(
          `.provider-sub-btn[data-prov-id="${activeProv.id}"] span`
        );
        if (subBtnSpan) subBtnSpan.textContent = cleaned || "(Unnamed)";
        const envLbl = document.getElementById("prov-env-key-label");
        if (envLbl) {
          envLbl.textContent = `API Key (.env: ${(cleaned || "PROVIDER").toUpperCase()}_API_KEY)`;
        }
        const bUrlEl = document.getElementById("prov-base-url-input");
        if (bUrlEl) {
          const isNativeSdkProv =
            ["anthropic", "gemini"].includes((activeProv.id || "").toLowerCase()) ||
            ["anthropic", "gemini"].includes(cleaned.toLowerCase());
          bUrlEl.disabled = isNativeSdkProv;
          bUrlEl.placeholder = isNativeSdkProv
            ? "Managed automatically by official SDK (no endpoint needed)"
            : "https://api.openai.com/v1";
          if (isNativeSdkProv) {
            bUrlEl.value = "";
          } else if (!bUrlEl.value && activeProv.base_url) {
            bUrlEl.value = activeProv.base_url;
          }
        }
      };
    }

    const bUrlInput = document.getElementById("prov-base-url-input");
    if (bUrlInput && activeProv) {
      bUrlInput.oninput = () => {
        activeProv._urlEdited = true;
        activeProv.base_url = bUrlInput.value.trim();
      };
    }

    el.settingsTabContent.querySelectorAll(".provider-sub-btn").forEach((btn) => {
      btn.onclick = () => {
        saveActiveProviderInputs();
        buf.activeProviderId = btn.dataset.provId;
        renderSettingsContent();
      };
    });

    const addProvBtn = document.getElementById("add-new-provider-btn");
    if (addProvBtn) {
      addProvBtn.onclick = async () => {
        saveActiveProviderInputs();
        const rawName = await showPromptDialog(
          "Enter Provider Name (English letters only, e.g. Groq):",
          "CustomProvider",
          "Letters A-Z only"
        );
        if (!rawName) return;
        const cleanName = sanitizeProviderNameAlpha(rawName);
        if (!cleanName || cleanName !== rawName.trim()) {
          await showNoticeDialog(
            "Provider name may only contain English alphabet letters (A-Z, a-z) with no spaces, dashes, underscores, numbers, or special characters."
          );
          return;
        }
        if (buf.providers.some((p) => (p.name || "").toUpperCase() === cleanName.toUpperCase())) {
          await showNoticeDialog(
            `A provider named "${cleanName}" already exists (case-insensitive). Please choose a unique name.`
          );
          return;
        }
        const newId = "provider_" + Date.now();
        const newProv = {
          id: newId,
          name: cleanName,
          base_url: "https://api.openai.com/v1",
          has_api_key: false,
          _saved_has_api_key: false,
          _keyEdited: true,
          _urlEdited: true,
          is_enabled: true,
          models: [],
          fetched_model_ids: [],
          is_accessible: false,
        };
        buf.providers.push(newProv);
        buf.activeProviderId = newId;
        renderSettingsContent();
      };
    }

    const clearKeyBtn = document.getElementById("clear-api-key-btn");
    if (clearKeyBtn && activeProv) {
      clearKeyBtn.onclick = () => {
        saveActiveProviderInputs();
        activeProv._saved_has_api_key = false;
        activeProv._clearedSavedKey = true;
        activeProv._keyEdited = true;
        activeProv.api_key = "";
        activeProv.api_key_mask = "";
        activeProv.clear_api_key = true;
        activeProv.has_api_key = false;
        activeProv.sync_status = "no_key";
        activeProv.sync_error = "NO API KEY";
        activeProv.fetched_model_ids = [];
        refreshProviderAccessibility(activeProv);
        renderSettingsContent();
      };
    }

    const keyInput = document.getElementById("prov-api-key-input");
    const toggleBtn = el.settingsTabContent.querySelector(".toggle-key-visibility");
    if (keyInput && activeProv) {
      keyInput.oninput = () => {
        activeProv._keyEdited = true;
      };
    }
    if (toggleBtn && keyInput && activeProv) {
      toggleBtn.title =
        activeProv.has_api_key && !activeProv.clear_api_key && !keyInput.value
          ? "Show/Hide typed key (stored keys remain masked)"
          : "Show/Hide typed key";
      toggleBtn.onclick = () => {
        const reveal = keyInput.type === "password";
        keyInput.type = reveal ? "text" : "password";
        toggleBtn.innerHTML = `<i data-lucide="${reveal ? "eye-off" : "eye"}" style="width: 14px; height: 14px;"></i>`;
        renderIcons(toggleBtn);
      };
    }

    const addMBtn = document.getElementById("add-model-btn");
    const newMInput = document.getElementById("new-model-id-input");
    if (addMBtn && newMInput && activeProv) {
      const triggerAddModel = () => {
        saveActiveProviderInputs();
        const mid = newMInput.value.trim();
        if (!mid) return;
        const fetchedList = Array.isArray(activeProv.fetched_model_ids) ? activeProv.fetched_model_ids : [];
        const fetchedByClean = new Map(fetchedList.map((fid) => [stripModelPrefix(fid).toLowerCase(), fid]));
        const canonical = fetchedByClean.get(stripModelPrefix(mid).toLowerCase());
        if (!canonical) {
          showNoticeDialog(
            fetchedByClean.size === 0
              ? "Please fetch models from the endpoint first (requires a valid API key)."
              : `Model "${mid}" was not found in the models fetched from ${activeProv.name}. Only successfully fetched models can be added.`
          );
          return;
        }
        if (!activeProv.models) activeProv.models = [];
        const cleanCanonical = stripModelPrefix(canonical).toLowerCase();
        if (activeProv.models.some((m) => stripModelPrefix(m.id).toLowerCase() === cleanCanonical)) {
          newMInput.value = "";
          return;
        }
        if (activeProv.models.length >= 5) {
          showNoticeDialog("Maximum 5 models can be configured per provider. Remove an existing model first.");
          return;
        }
        activeProv.models.push({
          id: canonical,
          name: canonical,
          supports_thinking: 0,
          input_price: 0.0,
          cached_input_price: 0.0,
          output_price: 0.0,
        });
        refreshProviderAccessibility(activeProv);
        renderSettingsContent();
      };
      addMBtn.onclick = triggerAddModel;
      newMInput.onkeydown = (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          triggerAddModel();
        }
      };
    }

    el.settingsTabContent.querySelectorAll(".model-config-btn").forEach((btn) => {
      btn.onclick = () => {
        saveActiveProviderInputs();
        const mid = btn.dataset.modelId;
        const target = (activeProv.models || []).find((m) => m.id === mid);
        if (target) {
          openModelConfigModal(activeProv, target);
        }
      };
    });

    const swapModel = (mid, delta) => {
      saveActiveProviderInputs();
      const swapped = swapModelInArray(activeProv.models, mid, delta, 0);
      if (swapped) {
        activeProv.models = swapped;
        renderSettingsContent();
      }
    };
    el.settingsTabContent.querySelectorAll(".move-model-up-btn").forEach((btn) => {
      btn.onclick = () => swapModel(btn.dataset.modelId, -1);
    });
    el.settingsTabContent.querySelectorAll(".move-model-down-btn").forEach((btn) => {
      btn.onclick = () => swapModel(btn.dataset.modelId, 1);
    });

    el.settingsTabContent.querySelectorAll(".delete-model-btn").forEach((btn) => {
      btn.onclick = () => {
        saveActiveProviderInputs();
        const mid = btn.dataset.modelId;
        activeProv.models = (activeProv.models || []).filter((m) => m.id !== mid);
        refreshProviderAccessibility(activeProv);
        renderSettingsContent();
      };
    });

    const delProvBtn = document.getElementById("delete-provider-btn");
    if (delProvBtn && activeProv) {
      delProvBtn.onclick = async () => {
        const confirmed = await showConfirmDialog(`Delete provider "${activeProv.name}"?`);
        if (confirmed) {
          buf.providers = buf.providers.filter((p) => p.id !== activeProv.id);
          if (buf.settings.default_provider === activeProv.id) {
            buf.settings.default_provider = buf.providers[0]?.id || "openai";
            buf.settings.default_model = buf.providers[0]?.models?.[0]?.id || "";
          }
          buf.activeProviderId = buf.providers[0]?.id || null;
          renderSettingsContent();
        }
      };
    }

    const autoAddBtn = el.settingsTabContent.querySelector(".auto-add-models-btn");
    if (autoAddBtn && activeProv) {
      autoAddBtn.onclick = async () => {
        saveActiveProviderInputs();
        const validationErr = validateAllProviders(buf.providers);
        if (validationErr) {
          showNoticeDialog(validationErr);
          return;
        }
        await runProviderFetchAction({
          prov: activeProv,
          btn: autoAddBtn,
          idleHtml: '<i data-lucide="plus-circle" style="width: 11px; height: 11px;"></i> Auto add',
          useTypedBaseUrl: true,
          onSuccess: (res) => {
            const { fetched, cleanFetchedIds } = applyFetchedModelsToProvider(activeProv, res, { autoAdd: true });
            if (activeProv.id === "gemini") {
              applyFetchedModelsToWebSearch(buf, fetched, cleanFetchedIds, { autoAdd: false });
            }
            renderSettingsContent();
            showNoticeDialog(
              `Fetched ${fetched.length} models for ${activeProv.name}. Configured: ${activeProv.models.length}/5.`
            );
          },
        });
      };
    }

    const fetchBtn = el.settingsTabContent.querySelector(".fetch-models-btn");
    if (fetchBtn && activeProv) {
      fetchBtn.onclick = async () => {
        saveActiveProviderInputs();
        const validationErr = validateAllProviders(buf.providers);
        if (validationErr) {
          showNoticeDialog(validationErr);
          return;
        }
        await runProviderFetchAction({
          prov: activeProv,
          btn: fetchBtn,
          idleHtml: '<i data-lucide="refresh-cw" style="width: 11px; height: 11px;"></i> Fetch from Endpoint',
          useTypedBaseUrl: true,
          onSuccess: (res) => {
            const { fetched, cleanFetchedIds } = applyFetchedModelsToProvider(activeProv, res, { autoAdd: false });
            if (activeProv.id === "gemini") {
              applyFetchedModelsToWebSearch(buf, fetched, cleanFetchedIds, { autoAdd: false });
            }
            renderSettingsContent();
            showNoticeDialog(
              `Fetched ${fetched.length} models for ${activeProv.name}. Preserved ${activeProv.models.length} configured models.`
            );
          },
        });
      };
    }
  }

  renderIcons(el.settingsTabContent);

  el.settingsTabContent.dataset.renderedTab = buf.masterSettingsTab;
  el.settingsTabContent.dataset.renderedProvId =
    buf.masterSettingsTab === "providers" ? (buf.activeProviderId || buf.providers[0]?.id || "") : "";

  const restoreScrollPositions = () => {
    if (
      modalBody &&
      (sameProviderView ||
        sameGeneralView ||
        sameWebSearchView ||
        (prevTab === "providers" && buf.masterSettingsTab === "providers"))
    ) {
      modalBody.scrollTop = prevModalScroll;
    } else if (modalBody) {
      modalBody.scrollTop = 0;
    }
    const newSubNav = el.settingsTabContent.querySelector(".providers-sub-nav");
    if (newSubNav && prevSubNavScroll > 0 && buf.masterSettingsTab === "providers") {
      newSubNav.scrollTop = prevSubNavScroll;
    }
    const newModelsList = document.getElementById("prov-models-list") || document.getElementById("ws-models-list");
    if (newModelsList && (sameProviderView || sameWebSearchView) && prevModelsScroll > 0) {
      newModelsList.scrollTop = prevModelsScroll;
    }
  };

  restoreScrollPositions();
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(restoreScrollPositions);
  }
}

export function saveGeneralTabInputs() {
  if (!state.settingsBuffer) return;
  const buf = state.settingsBuffer;
  if (buf.masterSettingsTab === "general") {
    const sysPrompt = document.getElementById("setting-global-system-prompt");
    if (sysPrompt) buf.settings.global_system_prompt = sysPrompt.value.trim();

    const defProv = document.getElementById("setting-default-provider");
    if (defProv) buf.settings.default_provider = defProv.value;

    const defModel = document.getElementById("setting-default-model");
    if (defModel) buf.settings.default_model = defModel.value;

    const defThink = document.getElementById("setting-default-thinking");
    if (defThink && VALID_THINKING_LEVELS.has(defThink.value)) {
      buf.settings.default_thinking = defThink.value;
    }

    const themeSelect = document.getElementById("setting-theme");
    if (themeSelect) {
      buf.settings.theme = themeSelect.value;
      applyTheme(themeSelect.value, { persistState: false });
    }

    const wsInput = document.getElementById("setting-default-workspace-dir");
    if (wsInput) {
      buf.settings.default_workspace_dir = wsInput.value.trim();
    }

    const modeSelect = document.getElementById("setting-default-agent-mode");
    if (modeSelect) {
      buf.settings.default_agent_mode = normalizeAgentMode(modeSelect.value, "manual");
    }

    const agentsMdInput = document.getElementById("setting-global-agents-md");
    if (agentsMdInput && buf.globalAgentsMd) {
      if (agentsMdInput.value !== buf.globalAgentsMd.content) {
        buf.globalAgentsMd.dirty = true;
      }
      buf.globalAgentsMd.content = agentsMdInput.value;
    }

    const maxChatSel = document.getElementById("setting-max-chat-size-mb");
    if (maxChatSel) {
      buf.settings.max_chat_size_mb = normalizeQuotaSelectValue(maxChatSel.value, "50");
    }

    const maxAssetsSel = document.getElementById("setting-max-chat-assets-mb");
    if (maxAssetsSel) {
      buf.settings.max_chat_assets_size_mb = normalizeQuotaSelectValue(maxAssetsSel.value, "100");
    }

    const maxTotalSel = document.getElementById("setting-max-total-chats-mb");
    if (maxTotalSel) {
      buf.settings.max_total_chats_size_mb = normalizeQuotaSelectValue(maxTotalSel.value, "2048");
    }
  }
}

export function saveWebSearchTabInputs() {
  if (!state.settingsBuffer) return;
  const buf = state.settingsBuffer;
  if (buf.masterSettingsTab === "websearch") {
    const useGeminiCheck = document.getElementById("setting-use-gemini-web-search");
    if (useGeminiCheck) {
      buf.settings.use_gemini_web_search = useGeminiCheck.checked ? "true" : "false";
    }
  }
}

export function saveActiveProviderInputs() {
  if (!state.settingsBuffer) return;
  const buf = state.settingsBuffer;
  if (buf.masterSettingsTab === "providers" && buf.activeProviderId) {
    const prov = buf.providers.find((p) => p.id === buf.activeProviderId);
    if (prov) {
      const nameInput = document.getElementById("prov-name-input");
      if (nameInput) {
        prov.name = sanitizeProviderNameAlpha(nameInput.value);
      }

      const enCheck = document.getElementById("prov-enabled-check");
      if (enCheck) prov.is_enabled = enCheck.checked;

      const bUrl = document.getElementById("prov-base-url-input");
      if (bUrl && !bUrl.disabled) {
        if (bUrl.value.trim() !== String(prov.base_url || "").trim()) {
          prov._urlEdited = true;
        }
        prov.base_url = bUrl.value.trim();
      }

      const aKey = document.getElementById("prov-api-key-input");
      if (aKey) {
        // Do NOT `.trim()` intentional whitespace if typed, only check non-empty
        const rawTyped = aKey.value;
        if (rawTyped && rawTyped.trim().length > 0) {
          prov._keyEdited = true;
          prov.api_key = rawTyped;
          prov.has_api_key = true;
          prov.clear_api_key = false;
        } else {
          delete prov.api_key;
          if (prov._clearedSavedKey) {
            prov.clear_api_key = true;
          }
          const hasFetched = Array.isArray(prov.fetched_model_ids) && prov.fetched_model_ids.length > 0;
          const loopbackReady = !prov.clear_api_key && isLoopbackBaseUrl(prov.base_url) && hasFetched;
          prov.has_api_key = Boolean((prov._saved_has_api_key && !prov.clear_api_key) || loopbackReady);
        }
      }

      refreshProviderAccessibility(prov);
    }
  }
}

let isSavingSettings = false;

export async function saveSettingsFromModal() {
  if (isSavingSettings || !state.settingsBuffer) return;
  saveGeneralTabInputs();
  saveWebSearchTabInputs();
  saveActiveProviderInputs();

  const buf = state.settingsBuffer;
  const validationErr = validateAllProviders(buf.providers);
  if (validationErr) {
    showNoticeDialog(validationErr);
    return;
  }

  if (buf.globalAgentsMd && buf.globalAgentsMd.dirty) {
    const agText = String(buf.globalAgentsMd.content || "");
    if (agText.includes("\0")) {
      showNoticeDialog("Global AGENTS.md cannot contain NUL bytes.");
      return;
    }
    const maxBytes = buf.globalAgentsMd.max_bytes || 32 * 1024;
    const byteLen = typeof TextEncoder !== "undefined" ? new TextEncoder().encode(agText).length : agText.length;
    if (byteLen > maxBytes) {
      showNoticeDialog(`Global AGENTS.md exceeds maximum allowed size (${Math.round(maxBytes / 1024)} KiB).`);
      return;
    }
  }

  const cleanProvidersPayload = buf.providers.map((p) => {
    const copy = { ...p };
    delete copy._saved_has_api_key;
    delete copy._clearedSavedKey;
    delete copy._isFetching;
    delete copy._keyEdited;
    delete copy._urlEdited;
    return copy;
  });

  isSavingSettings = true;
  if (el.saveSettingsBtn) el.saveSettingsBtn.disabled = true;
  try {
    const res = await callApi("save_settings", cleanProvidersPayload, buf.settings, buf.webSearchModels);
    if (res && res.error) {
      showNoticeDialog(res.error);
      return;
    }

    // Commit saved DB/.env state immediately before secondary global AGENTS.md write
    if (res && Array.isArray(res.providers)) {
      state.providers = res.providers;
    } else {
      state.providers = cleanProvidersPayload;
      state.providers.forEach((p) => {
        delete p.api_key;
        delete p.clear_api_key;
      });
    }
    state.settings = { ...buf.settings };
    if (res && Array.isArray(res.web_search_models)) {
      state.webSearchModels = normalizeWebSearchModelsClient(res.web_search_models);
    } else {
      state.webSearchModels = normalizeWebSearchModelsClient(buf.webSearchModels);
    }
    state.activeProviderId = buf.activeProviderId;
    state.masterSettingsTab = buf.masterSettingsTab;

    let agentsMdSaveErr = null;
    if (buf.globalAgentsMd && buf.globalAgentsMd.dirty && window.pywebview?.api?.save_global_agents_md) {
      const agRes = await callApi("save_global_agents_md", buf.globalAgentsMd.content);
      if (agRes && agRes.error) {
        agentsMdSaveErr = agRes.error;
      } else {
        buf.globalAgentsMd.dirty = false;
      }
    }

    if (!agentsMdSaveErr) {
      closeSettingsModal(true);
    }

    const statsPromises = [];
    for (const tab of state.tabs) {
      if (!tab.conversationId) {
        if (!tab._userSelectedModel) {
          tab._preferredProviderId = state.settings.default_provider || "";
          tab._preferredModelId = state.settings.default_model || "";
        }
        if (!tab._userSelectedThinking) {
          tab._preferredThinkingLevel = getDefaultThinkingLevel();
        }
        if (!tab._userSelectedAgentMode) {
          tab.agentMode = normalizeAgentMode(state.settings.default_agent_mode, "manual");
        }
      } else {
        statsPromises.push(
          callApi("get_conversation_token_stats", tab.conversationId)
            .then((stats) => {
              if (stats && !stats.error) tab.tokenStats = stats;
            })
            .catch((err) => {
              console.warn("[saveSettingsFromModal] Failed refreshing token stats:", err);
            })
        );
      }
    }
    await Promise.all(statsPromises);

    syncAllPaneModelDropdowns();
    syncAllPaneWebSearchButtons();
    uiHooks.syncAllPaneAgentControls?.();
    uiHooks.refreshPaneQuotaBanners?.();
    uiHooks.scheduleNextEventPoll?.(40);
    renderTabs();
    if (el.panesContainer) {
      el.panesContainer.querySelectorAll(".provider-tag[data-provider-id]").forEach((tagEl) => {
        const pid = tagEl.dataset.providerId || "";
        const fallback = tagEl.dataset.providerName || "";
        tagEl.textContent = resolveProviderDisplayName(pid, fallback).toUpperCase();
      });
      forEachOpenPane((paneEl, t) => renderTokenStats(paneEl, t.id, t.tokenStats || null));
    }
    if (agentsMdSaveErr) {
      showNoticeDialog(agentsMdSaveErr);
    }
  } catch (err) {
    showNoticeDialog(`Failed to save settings: ${err?.message || err}`);
  } finally {
    isSavingSettings = false;
    if (el.saveSettingsBtn) el.saveSettingsBtn.disabled = false;
  }
}
