/**
 * Multi-tab bar, up-to-5 split-pane layout, live streaming row renderer,
 * message actions (Send, Retry, Regenerate, Inline Edit), and token stats footer.
 */

import { callApi, persistTabsState } from "./api.js";
import { copyText, showConfirmDialog, showFileReversalDialog, showNoticeDialog } from "./dialogs.js";
import { renderMarkdownWithEnhancements } from "./markdown.js";
import {
  THINKING_LEVELS,
  VALID_THINKING_LEVELS,
  createTabObject,
  el,
  escapeHtml,
  forEachOpenPane,
  formatBytesHuman,
  formatCost,
  formatTokenSpeed,
  formatTokens,
  formatWorkedDuration,
  generateClientStreamId,
  getDefaultThinkingLevel,
  getDropdownProviders,
  getEffectiveAgentMode,
  getEffectiveWorkspaceDir,
  getVerifiedProviderModels,
  getWebSearchAvailability,
  getWorkspaceLabel,
  normalizeAgentMode,
  refreshPaneHeaderLabels,
  renderIcons,
  resetTabStreamBuffers,
  resolveProviderDisplayName,
  sanitizeSplitTabIds,
  state,
  uiHooks,
} from "./state.js";

export const pendingStreamRenderTabs = new Set();
let streamRenderRaf = null;
let streamRenderTimer = null;
let lastHeavyStreamRenderAt = 0;
const mediaBlobCache = new Map();
const mediaFetchInFlight = new Map();

export function revokeMediaAssetUrl(convId, filename) {
  const cleanId = String(convId || "").trim();
  const fname = String(filename || "").trim();
  if (!cleanId || !fname) return;
  const key = `${cleanId}::${fname}`;
  const url = mediaBlobCache.get(key);
  if (url) {
    try {
      URL.revokeObjectURL(url);
    } catch (_) {
      // Ignore revoke errors
    }
    mediaBlobCache.delete(key);
  }
}

export function revokeUnusedConvMediaUrls(convId) {
  const cleanId = String(convId || "").trim();
  if (!cleanId) return;
  if (state.tabs.some((t) => t.conversationId === cleanId)) return;
  const prefix = `${cleanId}::`;
  for (const [key, url] of Array.from(mediaBlobCache.entries())) {
    if (key.startsWith(prefix)) {
      try {
        URL.revokeObjectURL(url);
      } catch (_) {
        // Ignore revoke errors
      }
      mediaBlobCache.delete(key);
    }
  }
}

function _fetchMediaBlobUrl(convId, item) {
  const cleanConv = String(convId || "").trim();
  const fname = String(item?.filename || "").trim();
  if (!cleanConv || !fname) return Promise.resolve({ missing: true });
  const cacheKey = `${cleanConv}::${fname}`;
  if (mediaBlobCache.has(cacheKey)) {
    return Promise.resolve({ url: mediaBlobCache.get(cacheKey) });
  }
  if (mediaFetchInFlight.has(cacheKey)) {
    return mediaFetchInFlight.get(cacheKey);
  }
  const reqPromise = (async () => {
    try {
      const res = await callApi("get_media_asset", cleanConv, fname);
      if (!res || res.missing) return { missing: true };
      if (res.error || !res.data_base64) return { error: res.error || "Unable to load media." };
      // If all tabs displaying this conversation closed/switched while RPC was in flight, do not leak a blob URL
      if (!state.tabs.some((t) => t.conversationId === cleanConv)) {
        return { missing: true };
      }
      const binStr = atob(res.data_base64);
      const bytes = new Uint8Array(binStr.length);
      for (let i = 0; i < binStr.length; i++) {
        bytes[i] = binStr.charCodeAt(i);
      }
      const resolvedMime =
        item?.mime_type && item.mime_type !== "application/octet-stream"
          ? item.mime_type
          : (res.mime_type || "application/octet-stream");
      const blob = new Blob([bytes], { type: resolvedMime });
      const url = URL.createObjectURL(blob);
      const prevUrl = mediaBlobCache.get(cacheKey);
      if (prevUrl && prevUrl !== url) {
        try {
          URL.revokeObjectURL(prevUrl);
        } catch (_) {
          // Ignore revoke errors
        }
      }
      mediaBlobCache.set(cacheKey, url);
      return { url };
    } catch (err) {
      return { error: String(err?.message || err) };
    } finally {
      mediaFetchInFlight.delete(cacheKey);
    }
  })();
  mediaFetchInFlight.set(cacheKey, reqPromise);
  return reqPromise;
}

function _attachMediaSaveHandler(btn, convId, filename, cardEl = null) {
  if (!btn) return;
  btn.onclick = async () => {
    if (btn.disabled) return;
    btn.disabled = true;
    const labelSpan = btn.querySelector("span");
    try {
      const res = await callApi("save_media_asset", convId, filename);
      if (res && res.saved) {
        if (labelSpan) labelSpan.textContent = "Saved";
        if (btn._saveResetTimer) clearTimeout(btn._saveResetTimer);
        btn._saveResetTimer = setTimeout(() => {
          btn._saveResetTimer = null;
          if (labelSpan && labelSpan.isConnected) labelSpan.textContent = "Save";
        }, 1800);
      } else if (res && res.cancelled) {
        // User cancelled save dialog
      } else {
        showNoticeDialog((res && res.error) || "Failed to save media file.");
      }
    } catch (err) {
      showNoticeDialog(`Failed to save media file: ${err?.message || err}`);
    } finally {
      if (btn.isConnected && (!cardEl || cardEl.dataset.mediaMissing !== "true")) {
        btn.disabled = false;
      }
    }
  };
}

function _syncScrollAfterMediaHydrate(cardEl) {
  const pane = cardEl?.closest?.(".chat-pane");
  const container = cardEl?.closest?.(".messages-container");
  if (!pane || !container) return;
  const tabId = pane.dataset.tabId;
  const tab = state.tabs.find((t) => t.id === tabId);
  const distFromBottom = container.scrollHeight - container.scrollTop - container.clientHeight;
  if (distFromBottom < 520) {
    container.scrollTop = container.scrollHeight;
  }
  if (tab) updatePaneScrollBottomBtn(pane, tab);
}

function _buildMediaCardEl(convId, item) {
  const kind = ["image", "audio", "video", "file"].includes(item?.kind) ? item.kind : "file";
  const filename = String(item?.filename || "attachment");
  const mime = String(item?.mime_type || "application/octet-stream");
  const sizeLabel = formatBytesHuman(Number(item?.size_bytes || 0));

  const card = document.createElement("div");
  card.className = `msg-media-card msg-media-${kind}-card`;
  card.dataset.mediaKind = kind;
  card.dataset.mediaFilename = filename;
  card.dataset.mediaConvId = String(convId || "");

  if (kind === "file") {
    card.innerHTML = `
      <div class="msg-media-file-body">
        <div class="msg-media-file-icon"><i data-lucide="file-text" style="width: 18px; height: 18px;"></i></div>
        <div class="msg-media-file-info">
          <div class="msg-media-filename" title="${escapeHtml(filename)}">${escapeHtml(filename)}</div>
          <div class="msg-media-meta">${escapeHtml(mime)} · ${escapeHtml(sizeLabel)}</div>
        </div>
        <button type="button" class="msg-media-save-btn" title="Save file">
          <i data-lucide="download" style="width: 12px; height: 12px;"></i>
          <span>Save</span>
        </button>
      </div>
    `;
    _attachMediaSaveHandler(card.querySelector(".msg-media-save-btn"), convId, filename, card);
    renderIcons(card);
    return card;
  }

  card.innerHTML = `
    <div class="msg-media-body">
      <div class="msg-media-loading">Loading ${escapeHtml(kind)}...</div>
    </div>
    <div class="msg-media-footer">
      <div class="msg-media-meta" title="${escapeHtml(filename)}">${escapeHtml(filename)} · ${escapeHtml(sizeLabel)}</div>
      <button type="button" class="msg-media-save-btn" title="Save ${escapeHtml(kind)}">
        <i data-lucide="download" style="width: 12px; height: 12px;"></i>
        <span>Save</span>
      </button>
    </div>
  `;
  const saveBtn = card.querySelector(".msg-media-save-btn");
  _attachMediaSaveHandler(saveBtn, convId, filename, card);
  renderIcons(card);

  const bodyEl = card.querySelector(".msg-media-body");
  _fetchMediaBlobUrl(convId, item).then((loaded) => {
    if (!bodyEl || !bodyEl.isConnected) return;
    if (!loaded || loaded.missing || loaded.error || !loaded.url) {
      card.dataset.mediaMissing = "true";
      const msgText = loaded?.missing
        ? `Media file unavailable (${filename})`
        : (loaded?.error || `Unable to load ${filename}`);
      bodyEl.innerHTML = `<div class="msg-media-missing"><i data-lucide="alert-circle" style="width: 14px; height: 14px;"></i><span>${escapeHtml(msgText)}</span></div>`;
      if (saveBtn) saveBtn.disabled = true;
      renderIcons(bodyEl);
      return;
    }
    bodyEl.innerHTML = "";
    if (kind === "image") {
      const img = document.createElement("img");
      img.className = "msg-media-img";
      img.src = loaded.url;
      img.alt = item.label || filename;
      img.loading = "lazy";
      img.addEventListener("load", () => _syncScrollAfterMediaHydrate(card), { once: true });
      bodyEl.appendChild(img);
    } else if (kind === "audio") {
      const audio = document.createElement("audio");
      audio.className = "msg-media-audio";
      audio.controls = true;
      audio.preload = "metadata";
      audio.src = loaded.url;
      bodyEl.appendChild(audio);
    } else if (kind === "video") {
      const video = document.createElement("video");
      video.className = "msg-media-video";
      video.controls = true;
      video.preload = "metadata";
      video.src = loaded.url;
      video.addEventListener("loadedmetadata", () => _syncScrollAfterMediaHydrate(card), { once: true });
      bodyEl.appendChild(video);
    }
    _syncScrollAfterMediaHydrate(card);
  });

  return card;
}

export function renderMessageMedia(containerEl, convId, mediaList) {
  if (!containerEl) return;
  const items = Array.isArray(mediaList) ? mediaList.filter((m) => m && m.filename) : [];
  if (items.length === 0) {
    containerEl.style.display = "none";
    containerEl.innerHTML = "";
    return;
  }
  containerEl.style.display = "flex";
  containerEl.innerHTML = "";
  for (const item of items) {
    containerEl.appendChild(_buildMediaCardEl(convId, item));
  }
}

export function appendLiveMediaItem(tab, item) {
  if (!tab || !item || !item.filename) return;
  const slot = document.getElementById(`live-media-${tab.id}`);
  if (!slot) return;
  slot.style.display = "flex";
  slot.appendChild(_buildMediaCardEl(tab.conversationId, item));
}

export function disconnectPaneResizeObservers(root = el.panesContainer) {
  if (!root) return;
  root.querySelectorAll(".chat-pane").forEach((oldPane) => {
    if (oldPane._resizeObserver) {
      oldPane._resizeObserver.disconnect();
      oldPane._resizeObserver = null;
    }
  });
}

function getLivePaneEls(tabId) {
  const paneEl = el.panesContainer
    ? el.panesContainer.querySelector(`.chat-pane[data-tab-id="${tabId}"]`)
    : null;
  return {
    paneEl,
    messagesContainer: paneEl ? paneEl.querySelector(`#messages-${tabId}`) : null,
  };
}

function isMessagesNearBottom(messagesContainer, threshold = 120) {
  if (!messagesContainer) return true;
  return messagesContainer.scrollHeight - messagesContainer.scrollTop - messagesContainer.clientHeight < threshold;
}

export function updatePaneScrollBottomBtn(pane, tab) {
  if (!pane || !tab) return;
  const msgs = pane.querySelector(`#messages-${tab.id}`);
  const btn = pane.querySelector(`#jump-bottom-btn-${tab.id}`);
  if (!msgs || !btn) return;
  const dist = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight;
  btn.style.display = dist > 140 ? "inline-flex" : "none";
}

function _hasEarlierAssistantMessage(anchorRow) {
  let prev = anchorRow ? anchorRow.previousElementSibling : null;
  while (prev) {
    if (prev.classList.contains("assistant-message-row") && prev.dataset.msgId) {
      return true;
    }
    prev = prev.previousElementSibling;
  }
  return false;
}

function _initRestartStreamParams(pane, tab) {
  const clientStreamId = generateClientStreamId();
  resetTabStreamBuffers(tab);
  tab.lastStreamError = null;
  tab.activeStreamId = clientStreamId;
  if (pane) setTabStreamingUI(pane, tab, true);
  return {
    clientStreamId,
    useWebSearch: Boolean(tab.webSearchEnabled && getWebSearchAvailability().available),
    useAgent: Boolean(tab.agentEnabled),
    wsDirArg: (tab.agentEnabled || String(tab.workspaceDir || "").trim()) ? String(tab.workspaceDir || "").trim() : null,
    modeArg: getEffectiveAgentMode(tab),
  };
}

function _rollbackFailedRestart(tab, clientStreamId) {
  if (tab.activeStreamId === clientStreamId) {
    tab.activeStreamId = null;
    const { paneEl } = getLivePaneEls(tab.id);
    if (paneEl) setTabStreamingUI(paneEl, tab, false);
  }
}

export function clearWelcomeAndStaleBanners(messagesContainer) {
  if (!messagesContainer) return;
  messagesContainer.querySelectorAll(".welcome-placeholder").forEach((node) => node.remove());
  messagesContainer.querySelectorAll(".stream-error-banner").forEach((banner) => {
    const parentRow = banner.parentElement;
    banner.remove();
    if (parentRow && parentRow.classList.contains("message-row")) {
      const hasBody = Boolean(
        parentRow.dataset.msgId ||
        parentRow.querySelector(".assistant-markdown-content")?.textContent?.trim() ||
        parentRow.querySelector(".thinking-body")?.textContent?.trim() ||
        parentRow.querySelector(".tool-timeline-accordion") ||
        parentRow.querySelector(".msg-media-card")
      );
      if (!hasBody || parentRow.children.length === 0) {
        parentRow.remove();
      }
    }
  });
}

function removeDownstreamSiblings(anchorRow, preserveLiveId = null, removeAnchor = false, preserveStreamId = null) {
  if (!anchorRow || !anchorRow.parentElement) return;
  let cursor = removeAnchor ? anchorRow : anchorRow.nextElementSibling;
  while (cursor) {
    const next = cursor.nextElementSibling;
    const isLiveNode = Boolean(preserveLiveId && cursor.id === preserveLiveId);
    const isCurrentStreamNode = Boolean(
      preserveStreamId && cursor.dataset && cursor.dataset.streamId === preserveStreamId
    );
    if (!isLiveNode && !isCurrentStreamNode) {
      cursor.querySelectorAll?.(".msg-media-card[data-media-filename]").forEach((mc) => {
        revokeMediaAssetUrl(mc.dataset.mediaConvId, mc.dataset.mediaFilename);
      });
      cursor.remove();
    }
    cursor = next;
  }
}

function reconcileRestartedStream(tab, pane, anchorRow, removeAnchor, res, clientStreamId) {
  const preserveStreamId = res.stream_id || clientStreamId;
  const streamStillActive =
    tab.activeStreamId === clientStreamId ||
    (Boolean(res.stream_id) && tab.activeStreamId === res.stream_id);
  removeDownstreamSiblings(anchorRow, `live-msg-${tab.id}`, removeAnchor, preserveStreamId);
  if (res.conversation_id && (!tab.conversationId || tab.conversationId === res.conversation_id)) {
    const changed = tab.conversationId !== res.conversation_id;
    tab.conversationId = res.conversation_id;
    tab.pendingUserDraft = null;
    if (changed) persistTabsState();
  }
  if (!streamStillActive) {
    return false;
  }
  tab.lastStreamError = null;
  renderTabs();
  if (res.stream_id) {
    tab.activeStreamId = res.stream_id;
  }
  if (res.token_stats) {
    tab.tokenStats = res.token_stats;
    if (pane && pane.isConnected) renderTokenStats(pane, tab.id, res.token_stats);
  }
  return true;
}

export function focusTabInUI(tabId) {
  if (state.activeTabId === tabId) return;
  state.activeTabId = tabId;
  persistTabsState();
  renderTabs();
  if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
  el.panesContainer.querySelectorAll(".chat-pane").forEach((p) => {
    p.classList.toggle("active-pane", p.dataset.tabId === tabId);
  });
}

export async function createNewTab(conversationId = null, addToSplit = false) {
  const existing = conversationId ? state.conversations.find((c) => c.id === conversationId) : null;
  const prevActiveTabId = state.activeTabId;
  const newTab = createTabObject({
    conversationId,
    title: existing ? existing.title : "New Chat",
    systemPrompt: existing ? (existing.system_prompt || "") : "",
    maxContextMessages: existing ? (existing.max_context_messages || 30) : 30,
  });

  state.tabs.push(newTab);
  state.activeTabId = newTab.id;

  if (addToSplit) {
    if (!state.splitTabIds.includes(newTab.id) && state.splitTabIds.length < 5) {
      state.splitTabIds.push(newTab.id);
    }
  } else if (state.splitTabIds.length <= 1) {
    state.splitTabIds = [newTab.id];
  } else {
    const activeSlotIdx = state.splitTabIds.indexOf(prevActiveTabId);
    if (activeSlotIdx !== -1) {
      state.splitTabIds[activeSlotIdx] = newTab.id;
    } else {
      state.splitTabIds[state.splitTabIds.length - 1] = newTab.id;
    }
  }

  persistTabsState();
  renderTabs();
  if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
  renderActivePanes();
}

export async function closeTab(tabId, { skipConfirm = false } = {}) {
  let index = state.tabs.findIndex((t) => t.id === tabId);
  if (index === -1) return;

  const candidateTab = state.tabs[index];
  if (candidateTab._closing) return;
  candidateTab._closing = true;
  try {
    const isUnlistedDraftConv = Boolean(
      candidateTab.conversationId && !state.conversations.some((c) => c.id === candidateTab.conversationId)
    );
    const hasUnsentInput = Boolean((candidateTab.draftInput || "").trim());
    let hasDraftWork =
      hasUnsentInput ||
      (isUnlistedDraftConv && (candidateTab.hasUnansweredPrompt || Boolean((candidateTab.systemPrompt || "").trim()))) ||
      (!candidateTab.conversationId && Boolean(candidateTab.pendingUserDraft));

    if (!skipConfirm && !hasDraftWork && isUnlistedDraftConv) {
      try {
        const draftConv = await callApi("get_conversation", candidateTab.conversationId);
        const draftTitle = (draftConv && draftConv.title ? draftConv.title : "").trim();
        const hasCustomDraftTitle = Boolean(draftTitle) && !/^New Chat(?:\s*\(\d+\))?$/i.test(draftTitle);
        if (
          draftConv &&
          ((Array.isArray(draftConv.messages) && draftConv.messages.length > 0) ||
            Boolean((draftConv.system_prompt || "").trim()) ||
            hasCustomDraftTitle)
        ) {
          hasDraftWork = true;
        }
      } catch (_) {
        // Ignore lookup errors when deciding confirmation
      }
      index = state.tabs.findIndex((t) => t.id === tabId);
      if (index === -1) return;
    }

    if (!skipConfirm && hasDraftWork) {
      const confirmed = await showConfirmDialog(
        "Close this tab and discard your unsent or unanswered draft?",
        "Discard & Close",
        true
      );
      if (!confirmed) return;
      index = state.tabs.findIndex((t) => t.id === tabId);
      if (index === -1) return;
    }

    const closedTab = state.tabs[index];
    pendingStreamRenderTabs.delete(tabId);
    if (closedTab.isStreaming) {
      callApi("stop_streaming", tabId, closedTab.activeStreamId || null).catch(() => {});
      closedTab.isStreaming = false;
      closedTab.activeStreamId = null;
    }

    if (closedTab.conversationId && !state.conversations.some((c) => c.id === closedTab.conversationId)) {
      state.recentlyDeletedConvIds.add(closedTab.conversationId);
      callApi("delete_conversation", closedTab.conversationId, !hasDraftWork).catch(() => {});
    }

    const closedConvId = closedTab.conversationId;
    state.tabs.splice(index, 1);
    state.splitTabIds = state.splitTabIds.filter((id) => id !== tabId);
    if (closedConvId) {
      revokeUnusedConvMediaUrls(closedConvId);
    }

    if (state.tabs.length === 0) {
      await createNewTab();
      return;
    }

    if (state.activeTabId === tabId) {
      state.activeTabId = state.splitTabIds[0] || state.tabs[Math.max(0, index - 1)].id;
    }

    if (state.splitTabIds.length === 0) {
      state.splitTabIds = [state.activeTabId];
    }

    persistTabsState();
    renderTabs();
    if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
    renderActivePanes();
  } finally {
    candidateTab._closing = false;
  }
}

export function assignTabToPaneSlot(slotIndex, targetTabId) {
  sanitizeSplitTabIds();
  if (slotIndex < 0 || slotIndex >= state.splitTabIds.length) {
    slotIndex = Math.max(0, state.splitTabIds.length - 1);
  }
  const currentTabIdInSlot = state.splitTabIds[slotIndex];
  const existingPaneIdx = state.splitTabIds.indexOf(targetTabId);

  if (existingPaneIdx !== -1 && existingPaneIdx !== slotIndex) {
    state.splitTabIds[existingPaneIdx] = currentTabIdInSlot;
    state.splitTabIds[slotIndex] = targetTabId;
  } else if (existingPaneIdx === -1) {
    state.splitTabIds[slotIndex] = targetTabId;
  }

  state.activeTabId = targetTabId;
  sanitizeSplitTabIds();
  persistTabsState();
  renderTabs();
  if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
  renderActivePanes();
}

export function switchActiveTab(tabId, targetSlotIndex = null) {
  sanitizeSplitTabIds();
  const prevActiveTabId = state.activeTabId;
  const activeSlotIdx =
    targetSlotIndex !== null && targetSlotIndex >= 0 && targetSlotIndex < state.splitTabIds.length
      ? targetSlotIndex
      : state.splitTabIds.indexOf(prevActiveTabId);

  if (targetSlotIndex !== null) {
    assignTabToPaneSlot(activeSlotIdx !== -1 ? activeSlotIdx : 0, tabId);
    return;
  }

  const existingIdx = state.splitTabIds.indexOf(tabId);
  if (existingIdx === -1) {
    if (state.splitTabIds.length <= 1) {
      state.splitTabIds = [tabId];
    } else {
      const slotIdx = activeSlotIdx !== -1 ? activeSlotIdx : state.splitTabIds.length - 1;
      state.splitTabIds[slotIdx] = tabId;
    }
    state.activeTabId = tabId;
    sanitizeSplitTabIds();
    persistTabsState();
    renderTabs();
    if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
    renderActivePanes();
  } else if (state.splitTabIds.length > 1 && activeSlotIdx !== -1 && existingIdx !== activeSlotIdx) {
    assignTabToPaneSlot(activeSlotIdx, tabId);
  } else {
    state.activeTabId = tabId;
    persistTabsState();
    renderTabs();
    if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
    el.panesContainer.querySelectorAll(".chat-pane").forEach((p) => {
      p.classList.toggle("active-pane", p.dataset.tabId === tabId);
    });
  }
}

export function addSplitPane() {
  if (state.splitTabIds.length >= 5) {
    showNoticeDialog("Maximum 5 side-by-side tabs reached.");
    return;
  }

  const candidate = state.tabs.find((t) => !state.splitTabIds.includes(t.id));
  if (candidate) {
    state.splitTabIds.push(candidate.id);
    state.activeTabId = candidate.id;
    persistTabsState();
    renderTabs();
    if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
    renderActivePanes();
  } else {
    createNewTab(null, true);
  }
}

export function removeSplitPane(tabId) {
  if (state.splitTabIds.length <= 1) return;
  state.splitTabIds = state.splitTabIds.filter((id) => id !== tabId);
  if (!state.splitTabIds.includes(state.activeTabId)) {
    state.activeTabId = state.splitTabIds[0];
  }
  persistTabsState();
  renderTabs();
  if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
  renderActivePanes();
}

export function movePane(tabId, direction) {
  const idx = state.splitTabIds.indexOf(tabId);
  if (idx === -1) return;
  const targetIdx = idx + direction;
  if (targetIdx < 0 || targetIdx >= state.splitTabIds.length) return;

  const temp = state.splitTabIds[idx];
  state.splitTabIds[idx] = state.splitTabIds[targetIdx];
  state.splitTabIds[targetIdx] = temp;

  persistTabsState();
  renderTabs();
  if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
  renderActivePanes();
}

export function openConversationInNewTab(newConv, sourceTab = null, { inheritContext = true } = {}) {
  if (!newConv || !newConv.id) return null;
  state.recentlyDeletedConvIds.delete(newConv.id);
  if (!state.conversations.some((c) => c.id === newConv.id)) {
    state.conversations.unshift(newConv);
  }
  const refTab = sourceTab || state.tabs.find((t) => t.id === state.activeTabId) || null;
  const newTab = createTabObject({
    conversationId: newConv.id,
    title: newConv.title,
    systemPrompt: newConv.system_prompt || (inheritContext && refTab ? refTab.systemPrompt : ""),
    maxContextMessages: newConv.max_context_messages || (inheritContext && refTab ? refTab.maxContextMessages : 30),
    workspaceDir:
      newConv.workspace_dir !== undefined
        ? (newConv.workspace_dir || "")
        : (inheritContext && refTab ? refTab.workspaceDir : ""),
    agentMode: newConv.agent_mode || (inheritContext && refTab ? refTab.agentMode : undefined),
    agentEnabled: Boolean(inheritContext && refTab && refTab.agentEnabled),
    providerId: refTab ? (refTab._preferredProviderId || refTab.providerId) : undefined,
    modelId: refTab ? (refTab._preferredModelId || refTab.modelId) : undefined,
    thinkingLevel: refTab ? (refTab._preferredThinkingLevel || refTab.thinkingLevel) : undefined,
    webSearchEnabled: Boolean(inheritContext && refTab && refTab.webSearchEnabled),
    userSelectedModel: Boolean(refTab && refTab._userSelectedModel),
    userSelectedThinking: Boolean(refTab && refTab._userSelectedThinking),
  });
  state.tabs.push(newTab);

  if (!state.splitTabIds.includes(newTab.id)) {
    if (state.splitTabIds.length < 5) {
      state.splitTabIds.push(newTab.id);
    } else {
      const replaceIdx =
        state.splitTabIds[state.splitTabIds.length - 1] === (refTab ? refTab.id : null)
          ? 0
          : state.splitTabIds.length - 1;
      state.splitTabIds[replaceIdx] = newTab.id;
    }
  }

  state.activeTabId = newTab.id;
  persistTabsState();
  renderTabs();
  if (uiHooks.renderConversationsList) uiHooks.renderConversationsList();
  renderActivePanes();
  return newTab;
}

export async function branchActiveTabToSplitPane() {
  const activeTab = state.tabs.find((t) => t.id === state.activeTabId);
  if (!activeTab) return;
  if (!activeTab.conversationId) {
    showNoticeDialog("Cannot branch an empty chat. Send a message first.");
    return;
  }

  const res = await callApi("duplicate_conversation", activeTab.conversationId);
  if (!res || !res.conversation) {
    showNoticeDialog(res && res.error ? res.error : "Failed to branch conversation.");
    return;
  }

  openConversationInNewTab(res.conversation, activeTab, { inheritContext: true });
}

export function renderAllTabsPopover() {
  if (!el.allTabsPopover) return;
  el.allTabsPopover.innerHTML = "";

  state.tabs.forEach((tab, idx) => {
    const conv = state.conversations.find((c) => c.id === tab.conversationId);
    const title = conv ? conv.title : (tab.title || "New Chat");
    const isInSplit = state.splitTabIds.includes(tab.id);
    const isActive = tab.id === state.activeTabId;

    const row = document.createElement("div");
    row.className =
      "all-tabs-popover-item" +
      (isActive ? " active" : "") +
      (isInSplit && state.splitTabIds.length > 1 ? " split-active" : "");
    row.setAttribute("role", "button");
    row.tabIndex = 0;
    row.innerHTML = `
      <span class="all-tabs-idx">${idx + 1}.</span>
      <span class="all-tabs-title">${escapeHtml(title)}</span>
      <button class="all-tabs-close-btn" title="Close Tab">
        <i data-lucide="x" style="width: 12px; height: 12px;"></i>
      </button>
    `;

    row.onclick = async (e) => {
      if (e.target.closest(".all-tabs-close-btn")) {
        e.stopPropagation();
        await closeTab(tab.id);
        renderAllTabsPopover();
        return;
      }
      el.allTabsPopover.classList.remove("open");
      switchActiveTab(tab.id);
    };

    el.allTabsPopover.appendChild(row);
  });

  renderIcons(el.allTabsPopover);
}

export function renderTabs() {
  if (!el.tabsScrollArea) return;
  el.tabsScrollArea.innerHTML = "";
  let activeTabElement = null;

  state.tabs.forEach((tab) => {
    const conv = state.conversations.find((c) => c.id === tab.conversationId);
    const title = conv ? conv.title : (tab.title || "New Chat");

    const tabEl = document.createElement("div");
    const isInSplit = state.splitTabIds.includes(tab.id);
    const isActive = tab.id === state.activeTabId;

    tabEl.className =
      "tab-item" +
      (isActive ? " active" : "") +
      (isInSplit && state.splitTabIds.length > 1 ? " split-active" : "");
    tabEl.title = title;
    tabEl.setAttribute("role", "button");
    tabEl.tabIndex = 0;

    tabEl.innerHTML = `
      <span class="tab-title">${escapeHtml(title)}</span>
      ${tab.lastStreamError ? '<span class="tab-error-dot" title="Stream error occurred in this tab"></span>' : ""}
      <button class="tab-close-btn" title="Close Tab">
        <i data-lucide="x" style="width: 13px; height: 13px;"></i>
      </button>
    `;

    tabEl.addEventListener("click", (e) => {
      if (e.target.closest(".tab-close-btn")) {
        e.stopPropagation();
        closeTab(tab.id);
      } else {
        switchActiveTab(tab.id);
      }
    });

    if (isActive) activeTabElement = tabEl;
    el.tabsScrollArea.appendChild(tabEl);
  });

  if (activeTabElement && typeof activeTabElement.scrollIntoView === "function") {
    activeTabElement.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "nearest" });
  }

  if (el.allTabsPopover && el.allTabsPopover.classList.contains("open")) {
    renderAllTabsPopover();
  }

  if (el.splitViewBtn) {
    if (state.splitTabIds.length > 1) {
      el.splitViewBtn.classList.add("active");
      el.splitViewBtn.title = `Split View (${state.splitTabIds.length}/5 panes active). Click to add pane.`;
    } else {
      el.splitViewBtn.classList.remove("active");
      el.splitViewBtn.title = "Add Split Pane (up to 5 panes side-by-side, Ctrl+\\)";
    }
  }

  refreshPaneHeaderLabels();
  renderIcons(el.tabsScrollArea);
}

export function renderActivePanes() {
  if (!el.panesContainer) return;
  // Snapshot any live textarea text into `tab.draftInput` ONLY when the pane still shows the same conversation
  el.panesContainer.querySelectorAll(".chat-pane").forEach((oldPane) => {
    const oldTabId = oldPane.dataset.tabId;
    const oldTab = state.tabs.find((t) => t.id === oldTabId);
    const oldInput = oldPane.querySelector(`#input-${oldTabId}`);
    if (oldTab && oldInput && (oldPane.dataset.convId || "") === (oldTab.conversationId || "")) {
      oldTab.draftInput = oldInput.value;
    }
  });

  disconnectPaneResizeObservers(el.panesContainer);
  el.panesContainer.innerHTML = "";
  sanitizeSplitTabIds();
  el.panesContainer.dataset.paneCount = String(state.splitTabIds.length);

  state.splitTabIds.forEach((tabId, index) => {
    const tab = state.tabs.find((t) => t.id === tabId);
    if (!tab) return;

    const paneEl = createPaneElement(tab, index, state.splitTabIds.length);
    el.panesContainer.appendChild(paneEl);
    populatePaneContent(paneEl, tab);
  });

  renderIcons(el.panesContainer);
}

export function createPaneElement(tab, index, totalPanes) {
  const pane = document.createElement("section");
  pane.className = "chat-pane" + (tab.id === state.activeTabId ? " active-pane" : "");
  pane.dataset.tabId = tab.id;
  pane.dataset.convId = tab.conversationId || "";

  pane.addEventListener("mousedown", () => focusTabInUI(tab.id));
  pane.addEventListener("focusin", () => focusTabInUI(tab.id));

  const isFirst = index === 0;
  const isLast = index === totalPanes - 1;
  const showClose = totalPanes > 1;
  const showTabSwitcher = state.tabs.length > 1 && totalPanes > 1;
  const tabOptionsHtml = state.tabs
    .map((t) => {
      const c = state.conversations.find((item) => item.id === t.conversationId);
      const tTitle = c ? c.title : t.title || "New Chat";
      return `<option value="${escapeHtml(t.id)}" ${t.id === tab.id ? "selected" : ""}>${escapeHtml(tTitle)}</option>`;
    })
    .join("");

  pane.innerHTML = `
    <header class="pane-header">
      <div class="pane-header-left">
        ${
          showTabSwitcher
            ? `<div class="pane-tab-select-wrapper" id="pane-tab-wrapper-${tab.id}" title="Switch Tab in this Split Pane">
                <i data-lucide="app-window" style="width: 12px; height: 12px; color: var(--text-muted); flex-shrink: 0;"></i>
                <span class="pane-tab-label" id="pane-tab-label-${tab.id}"></span>
                <select class="pane-tab-dropdown" id="pane-tab-dropdown-${tab.id}">${tabOptionsHtml}</select>
              </div>`
            : ""
        }
        <div class="model-select-wrapper" id="model-wrapper-${tab.id}" title="Switch Model">
          <i data-lucide="cpu" style="width: 13px; height: 13px; color: var(--accent-color); flex-shrink: 0;"></i>
          <span class="model-select-label" id="model-label-${tab.id}"></span>
          <select class="model-dropdown" id="model-dropdown-${tab.id}"></select>
        </div>

        <div class="thinking-select-wrapper" id="thinking-wrapper-${tab.id}" style="display: none;" title="Thinking Strength">
          <i data-lucide="brain" style="width: 13px; height: 13px; flex-shrink: 0;"></i>
          <span class="thinking-select-label" id="thinking-label-${tab.id}"></span>
          <select class="thinking-dropdown" id="thinking-dropdown-${tab.id}">
            ${THINKING_LEVELS.map((lvl) => `<option value="${lvl.value}">Thinking: ${lvl.label}</option>`).join("")}
          </select>
        </div>
      </div>

      <div class="pane-header-right">
        ${totalPanes > 1 ? `<span class="pane-pos-indicator">${index + 1}/${totalPanes}</span>` : ""}
        ${!isFirst ? `<button class="icon-btn pane-move-left" title="Move Left"><i data-lucide="chevron-left" style="width: 14px; height: 14px;"></i></button>` : ""}
        ${!isLast ? `<button class="icon-btn pane-move-right" title="Move Right"><i data-lucide="chevron-right" style="width: 14px; height: 14px;"></i></button>` : ""}
        <button class="icon-btn pane-branch-btn" title="Branch Chat (Ctrl+Shift+=)"><i data-lucide="git-branch" style="width: 14px; height: 14px;"></i></button>
        <button class="icon-btn pane-conv-settings-btn" title="Settings & Context"><i data-lucide="sliders-horizontal" style="width: 14px; height: 14px;"></i></button>
        <button class="icon-btn pane-export-btn" title="Export Chat"><i data-lucide="download" style="width: 14px; height: 14px;"></i></button>
        ${showClose ? `<button class="icon-btn pane-close-btn" title="Close this Pane"><i data-lucide="x" style="width: 14px; height: 14px;"></i></button>` : ""}
      </div>
    </header>

    <div class="messages-container" id="messages-${tab.id}"></div>

    <div class="input-section">
      <button type="button" class="jump-to-bottom-btn" id="jump-bottom-btn-${tab.id}" title="Jump to bottom" aria-label="Jump to bottom">
        <i data-lucide="arrow-down" style="width: 13px; height: 13px;"></i>
        <span>Jump to bottom</span>
      </button>
      <div class="pane-quota-banner" id="quota-banner-${tab.id}" style="display: none;"></div>
      <div class="input-box-wrapper">
        <textarea class="chat-input" id="input-${tab.id}" rows="1" placeholder="Ask anything..."></textarea>
        <div class="input-controls">
          <div class="input-model-hint" id="hint-${tab.id}">
            <span class="ws-btn-wrap" id="ws-wrap-${tab.id}">
              <button type="button" class="web-search-toggle-btn" id="web-search-btn-${tab.id}" aria-pressed="false" title="Toggle Web Search">
                <i data-lucide="globe" style="width: 13px; height: 13px;"></i>
                <span>Web Search</span>
              </button>
            </span>
            <button type="button" class="web-search-toggle-btn agent-toggle-btn" id="agent-mode-btn-${tab.id}" aria-pressed="false" title="Toggle Agent Tools (Workspace Files & URL Fetch)">
              <i data-lucide="bot" style="width: 13px; height: 13px;"></i>
              <span>Agent</span>
            </button>
            <button type="button" class="agent-policy-pill" id="agent-policy-btn-${tab.id}" style="display: none;" title="Toggle Agent Approval Mode (Manual vs Auto)">
              <span class="agent-policy-text">Manual</span>
            </button>
            <div class="workspace-pill-group" id="workspace-group-${tab.id}">
              <button type="button" class="workspace-pill-btn" id="workspace-btn-${tab.id}" title="Select Workspace Folder for Agent Tools">
                <i data-lucide="folder" style="width: 12px; height: 12px;"></i>
                <span class="workspace-pill-label" id="workspace-label-${tab.id}">No Workspace</span>
              </button>
              <button type="button" class="workspace-clear-btn" id="workspace-clear-btn-${tab.id}" style="display: none;" title="Clear Per-Chat Workspace Override">
                <i data-lucide="x" style="width: 11px; height: 11px;"></i>
              </button>
            </div>
          </div>
          <div style="display: flex; gap: 6px;">
            <button class="stop-btn" id="stop-btn-${tab.id}" style="display: none;" title="Stop Generating">
              <i data-lucide="square" style="width: 11px; height: 11px; fill: currentColor;"></i>
            </button>
            <button class="send-btn" id="send-btn-${tab.id}" title="Send Message">
              <i data-lucide="arrow-up" style="width: 15px; height: 15px;"></i>
            </button>
          </div>
        </div>
      </div>
    </div>

    <footer class="token-stats-bar" id="token-bar-${tab.id}">
      <div class="token-stats-summary" id="token-summary-${tab.id}" role="button" tabindex="0" title="Click to view cache breakdown">
        <div class="token-chips-list" id="token-chips-${tab.id}">
          <span style="color: var(--text-muted);">Tokens: 0 in · 0 out</span>
        </div>
        <div style="display: flex; align-items: center; gap: 5px;">
          <span id="token-grand-${tab.id}" style="font-weight: 500;">0 total</span>
          <i data-lucide="chevron-down" style="width: 12px; height: 12px;"></i>
        </div>
      </div>
      <div class="token-stats-details" id="token-details-${tab.id}"></div>
    </footer>
  `;

  const leftBtn = pane.querySelector(".pane-move-left");
  if (leftBtn) leftBtn.onclick = () => movePane(tab.id, -1);

  const rightBtn = pane.querySelector(".pane-move-right");
  if (rightBtn) rightBtn.onclick = () => movePane(tab.id, 1);

  const closeBtn = pane.querySelector(".pane-close-btn");
  if (closeBtn) closeBtn.onclick = () => removeSplitPane(tab.id);

  const paneTabSelect = pane.querySelector(`#pane-tab-dropdown-${tab.id}`);
  const paneTabLabel = pane.querySelector(`#pane-tab-label-${tab.id}`);
  if (paneTabSelect) {
    if (paneTabLabel) {
      const selOpt = paneTabSelect.options[paneTabSelect.selectedIndex];
      paneTabLabel.textContent = selOpt ? selOpt.textContent : "";
    }
    paneTabSelect.onchange = () => {
      const selectedTabId = paneTabSelect.value;
      if (selectedTabId && selectedTabId !== tab.id) {
        assignTabToPaneSlot(index, selectedTabId);
      }
    };
  }

  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const w = entry.contentRect.width;
        pane.classList.toggle("compact-pane", w > 0 && w < 390);
        pane.classList.toggle("icon-only-model", w > 0 && w < 310);
      }
    });
    ro.observe(pane);
    pane._resizeObserver = ro;
  }

  return pane;
}

export function updatePaneModelDropdown(pane, tab) {
  const modelWrapper = pane.querySelector(`#model-wrapper-${tab.id}`);
  const modelDropdown = pane.querySelector(`#model-dropdown-${tab.id}`);
  const modelLabel = pane.querySelector(`#model-label-${tab.id}`);
  const thinkingWrapper = pane.querySelector(`#thinking-wrapper-${tab.id}`);
  const thinkingDropdown = pane.querySelector(`#thinking-dropdown-${tab.id}`);
  const thinkingLabel = pane.querySelector(`#thinking-label-${tab.id}`);
  if (!modelDropdown) return;

  const syncLabels = () => {
    if (modelLabel) {
      const selOpt = modelDropdown.options[modelDropdown.selectedIndex];
      const txt = selOpt ? selOpt.textContent : "";
      modelLabel.textContent = txt;
      if (modelWrapper) {
        modelWrapper.title = txt ? `Model: ${txt}` : "Switch Model";
        modelWrapper.classList.toggle("empty-model", !txt);
      }
    }
    if (thinkingLabel && thinkingDropdown) {
      const selThink = thinkingDropdown.options[thinkingDropdown.selectedIndex];
      thinkingLabel.textContent = selThink ? selThink.textContent : "";
    }
  };

  modelDropdown.innerHTML = "";
  const activeProviders = getDropdownProviders();

  if (activeProviders.length === 0) {
    tab.providerId = "";
    tab.modelId = "";
    tab.thinkingLevel = "none";
    tab._usingTempFallback = true;
    thinkingWrapper.style.display = "none";
    syncLabels();
    return;
  }

  const getVerifiedModels = (prov) => getVerifiedProviderModels(prov, 5);

  const desiredProvId = tab.isStreaming
    ? (tab.providerId || state.settings.default_provider)
    : (tab._userSelectedModel || tab.conversationId
        ? (tab._preferredProviderId || tab.providerId || state.settings.default_provider)
        : state.settings.default_provider);
  const desiredModelId = tab.isStreaming
    ? (tab.modelId || state.settings.default_model)
    : (tab._userSelectedModel || tab.conversationId
        ? (tab._preferredModelId || tab.modelId || state.settings.default_model)
        : (state.settings.default_model || ""));

  let selectedProv = null;
  let selectedModel = null;
  let usingTempFallback = false;

  const preferredProv = activeProviders.find((p) => p.id === desiredProvId);
  if (preferredProv) {
    const pModels = getVerifiedModels(preferredProv);
    if (pModels.length > 0) {
      selectedProv = preferredProv;
      selectedModel = (desiredModelId ? pModels.find((m) => m.id === desiredModelId) : null) || pModels[0];
    }
  }

  if (!selectedProv || !selectedModel) {
    const fbProv = activeProviders.find((p) => p.id === state.settings.default_provider) || activeProviders[0];
    const fbModels = getVerifiedModels(fbProv);
    if (fbProv && fbModels.length > 0) {
      selectedProv = fbProv;
      const defModel = state.settings.default_model || "";
      selectedModel = (defModel ? fbModels.find((m) => m.id === defModel) : null) || fbModels[0];
      usingTempFallback = Boolean(desiredProvId && desiredProvId !== selectedProv.id);
    }
  }

  activeProviders.forEach((prov) => {
    const verifiedModels = getVerifiedModels(prov);
    if (verifiedModels.length === 0) return;

    const optgroup = document.createElement("optgroup");
    optgroup.label = prov.name;
    verifiedModels.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = `${prov.id}::${m.id}`;
      opt.textContent = m.name || m.id;
      if (selectedProv && selectedModel && prov.id === selectedProv.id && m.id === selectedModel.id) {
        opt.selected = true;
      }
      optgroup.appendChild(opt);
    });
    modelDropdown.appendChild(optgroup);
  });

  if (selectedProv && selectedModel) {
    tab.providerId = selectedProv.id;
    tab.modelId = selectedModel.id;
    tab._usingTempFallback = usingTempFallback;
    modelDropdown.value = `${selectedProv.id}::${selectedModel.id}`;
  } else {
    tab.providerId = "";
    tab.modelId = "";
    tab._usingTempFallback = true;
  }

  const findModelObj = (pid, mid) => state.providers.find((p) => p.id === pid)?.models?.find((m) => m.id === mid);
  const applyModelThinking = (modObj) => {
    if (modObj && modObj.supports_thinking) {
      const desiredThink = tab._userSelectedThinking
        ? tab._preferredThinkingLevel
        : (tab.conversationId && VALID_THINKING_LEVELS.has(tab._preferredThinkingLevel)
            ? tab._preferredThinkingLevel
            : getDefaultThinkingLevel());
      thinkingWrapper.style.display = "flex";
      thinkingDropdown.value = VALID_THINKING_LEVELS.has(desiredThink) ? desiredThink : getDefaultThinkingLevel();
      tab.thinkingLevel = thinkingDropdown.value;
    } else {
      thinkingWrapper.style.display = "none";
      thinkingDropdown.value = "none";
      tab.thinkingLevel = "none";
    }
  };

  applyModelThinking(findModelObj(tab.providerId, tab.modelId));
  syncLabels();

  modelDropdown.onchange = () => {
    const val = modelDropdown.value;
    if (!val) return;
    const sep = val.indexOf("::");
    if (sep === -1) return;
    const provId = val.slice(0, sep);
    const mId = val.slice(sep + 2);
    tab.providerId = provId;
    tab.modelId = mId;
    tab._preferredProviderId = provId;
    tab._preferredModelId = mId;
    tab._userSelectedModel = true;
    tab._usingTempFallback = false;

    applyModelThinking(findModelObj(tab.providerId, tab.modelId));
    syncLabels();
    persistTabsState();
  };

  thinkingDropdown.onchange = () => {
    tab.thinkingLevel = thinkingDropdown.value;
    tab._preferredThinkingLevel = thinkingDropdown.value;
    tab._userSelectedThinking = true;
    syncLabels();
    persistTabsState();
  };
}

export function updatePaneWebSearchButton(pane, tab) {
  const wrapEl = pane.querySelector(`#ws-wrap-${tab.id}`) || pane.querySelector(`#hint-${tab.id}`);
  const btn = pane.querySelector(`#web-search-btn-${tab.id}`);
  if (!btn) return;
  const { available, reason } = getWebSearchAvailability();
  const active = available && Boolean(tab.webSearchEnabled);
  btn.disabled = !available;
  btn.classList.toggle("active", active);
  btn.setAttribute("aria-pressed", active ? "true" : "false");
  btn.title = reason;
  if (wrapEl) {
    wrapEl.title = reason;
    if (!available && reason) {
      wrapEl.setAttribute("data-tooltip", reason);
    } else {
      wrapEl.removeAttribute("data-tooltip");
    }
  }
}

export function syncAllPaneWebSearchButtons() {
  forEachOpenPane((paneEl, targetTab) => updatePaneWebSearchButton(paneEl, targetTab));
}

export function updatePaneAgentControls(pane, tab) {
  if (!pane || !tab) return;
  const agentBtn = pane.querySelector(`#agent-mode-btn-${tab.id}`);
  const policyBtn = pane.querySelector(`#agent-policy-btn-${tab.id}`);
  const wsBtn = pane.querySelector(`#workspace-btn-${tab.id}`);
  const wsLabelEl = pane.querySelector(`#workspace-label-${tab.id}`);
  const wsClearBtn = pane.querySelector(`#workspace-clear-btn-${tab.id}`);

  const agentOn = Boolean(tab.agentEnabled);
  const mode = getEffectiveAgentMode(tab);
  const overrideWs = String(tab.workspaceDir || "").trim();
  const effectiveWs = getEffectiveWorkspaceDir(tab);

  if (agentBtn) {
    agentBtn.classList.toggle("active", agentOn);
    agentBtn.setAttribute("aria-pressed", agentOn ? "true" : "false");
    agentBtn.title = agentOn
      ? "Agent Mode ON (workspace file read/write/delete, commands + URL fetch)"
      : "Agent Mode OFF (click to enable workspace tools, commands & URL fetch)";
  }
  if (policyBtn) {
    policyBtn.style.display = agentOn ? "inline-flex" : "none";
    policyBtn.classList.toggle("is-accept-edits", mode === "accept-edits");
    policyBtn.classList.toggle("is-auto", mode === "auto");
    const txtEl = policyBtn.querySelector(".agent-policy-text");
    if (txtEl) {
      txtEl.textContent = mode === "auto" ? "Auto" : (mode === "accept-edits" ? "Accept Edits" : "Manual");
    }
    if (mode === "auto") {
      policyBtn.title = "Auto Mode: reads, file edits/deletes, and commands run automatically (click for Manual)";
    } else if (mode === "accept-edits") {
      policyBtn.title = "Accept-Edits Mode: reads & file edits/deletes run automatically; commands ask permission (click for Auto)";
    } else {
      policyBtn.title = "Manual Mode: reads run automatically; file edits/deletes & commands ask permission (click for Accept Edits)";
    }
  }
  if (wsLabelEl) {
    wsLabelEl.textContent = getWorkspaceLabel(effectiveWs);
  }
  if (wsBtn) {
    wsBtn.classList.toggle("has-workspace", Boolean(effectiveWs));
    wsBtn.title = effectiveWs
      ? `${effectiveWs} (${overrideWs ? "Per-Chat Override" : "Global Default"}) — click to change`
      : "No Workspace folder set — click to choose a folder for file tools";
  }
  if (wsClearBtn) {
    wsClearBtn.style.display = overrideWs ? "inline-flex" : "none";
  }
}

export function syncAllPaneAgentControls() {
  forEachOpenPane((paneEl, targetTab) => updatePaneAgentControls(paneEl, targetTab));
}

function formatDurationLabel(ms) {
  const val = Number(ms || 0);
  if (!val || val <= 0) return "";
  if (val < 1000) return `${Math.round(val)} ms`;
  return `${(val / 1000).toFixed(1)} s`;
}

function formatUnifiedDiffHtml(diffText) {
  const lines = String(diffText || "").split(/\r?\n/).slice(0, 120);
  return lines
    .map((line) => {
      let cls = "ctx";
      if (line.startsWith("+++") || line.startsWith("---")) cls = "meta";
      else if (line.startsWith("@@")) cls = "hunk";
      else if (line.startsWith("+")) cls = "add";
      else if (line.startsWith("-")) cls = "del";
      return `<span class="diff-line ${cls}">${escapeHtml(line)}</span>`;
    })
    .join("\n");
}

function renderStepStatusIcon(status) {
  if (status === "running" || status === "searching") {
    return '<span class="tool-step-dot active"></span>';
  }
  if (status === "awaiting_approval") {
    return '<span class="tool-step-dot waiting"></span>';
  }
  if (status === "denied") {
    return '<i data-lucide="slash" style="width: 11px; height: 11px; color: #f59e0b;"></i>';
  }
  if (status === "error") {
    return '<i data-lucide="alert-circle" style="width: 11px; height: 11px; color: #e53935;"></i>';
  }
  return '<i data-lucide="check" style="width: 11px; height: 11px; color: #34a853;"></i>';
}

export function buildToolTimelineHtml(steps, { isStreaming = false, collapsed = true } = {}) {
  if (!Array.isArray(steps) || steps.length === 0) return "";
  const activeStep = steps.find(
    (s) => s.status === "running" || s.status === "searching" || s.status === "awaiting_approval"
  );
  const totalMs = steps.reduce((acc, s) => acc + Number(s.duration_ms || 0), 0);
  const durLabel = formatDurationLabel(totalMs);
  const issueCount = steps.filter((s) => s.status === "error" || s.status === "denied").length;

  let headerText = "";
  if (activeStep) {
    headerText = activeStep.summary || `Running ${activeStep.tool}...`;
  } else {
    const noun = steps.length === 1 ? "tool" : "tools";
    headerText = `Used ${steps.length} ${noun}`;
    if (durLabel) headerText += ` · ${durLabel}`;
    if (issueCount > 0) headerText += ` · ${issueCount} ${issueCount === 1 ? "issue" : "issues"}`;
  }

  const stepsHtml = steps
    .map((step) => {
      const st = step.status || "done";
      const durText = formatDurationLabel(step.duration_ms);
      const isCmdStep = step.tool === "run_command";
      const hasExitCode = isCmdStep && step.exit_code !== undefined && step.exit_code !== null;
      const exitBadge = hasExitCode
        ? `<span class="tool-exit-badge ${Number(step.exit_code) === 0 ? "ok" : "err"}">exit ${escapeHtml(String(step.exit_code))}</span>`
        : "";
      const hasDiff = Boolean(step.diff && String(step.diff).trim());
      const hasPreview = Boolean(step.result_preview && String(step.result_preview).trim());
      const previewLabel = hasDiff ? "View diff" : (isCmdStep ? "Command output" : "Result preview");
      const detailBlock = hasDiff || hasPreview
        ? `<details class="tool-step-details">
            <summary>${previewLabel}</summary>
            ${
              hasDiff
                ? `<pre class="tool-diff-view">${formatUnifiedDiffHtml(step.diff)}</pre>`
                : `<pre class="tool-result-preview">${escapeHtml(step.result_preview)}</pre>`
            }
          </details>`
        : "";
      return `
        <div class="tool-timeline-step status-${escapeHtml(st)}">
          <div class="tool-step-main">
            <span class="tool-step-status">${renderStepStatusIcon(st)}</span>
            <code class="tool-chip">${escapeHtml(step.tool || "tool")}</code>
            <span class="tool-step-summary">${escapeHtml(step.summary || step.args_preview || step.tool || "")}</span>
            ${exitBadge}
            ${durText ? `<span class="tool-step-duration">${escapeHtml(durText)}</span>` : ""}
          </div>
          ${detailBlock}
        </div>
      `;
    })
    .join("");

  const collapsedCls = collapsed ? " collapsed" : "";
  const leftIndicator = activeStep && isStreaming
    ? '<div class="thinking-pulse"></div>'
    : '<i data-lucide="wrench" style="width: 12px; height: 12px; color: var(--accent-color);"></i>';

  return `
    <div class="tool-timeline-accordion${collapsedCls}">
      <div class="tool-timeline-header" role="button" tabindex="0">
        <div class="tool-timeline-title-left">
          ${leftIndicator}
          <span style="font-weight: 500;">${escapeHtml(headerText)}</span>
        </div>
        <i data-lucide="chevron-down" class="tool-timeline-toggle-icon" style="width: 13px; height: 13px;"></i>
      </div>
      <div class="tool-timeline-body">${stepsHtml}</div>
    </div>
  `;
}

export function updateLiveToolTimeline(tabId) {
  const tab = state.tabs.find((t) => t.id === tabId);
  const slot = document.getElementById(`live-tool-timeline-${tabId}`);
  if (!tab || !slot) return;
  if (!Array.isArray(tab.toolSteps) || tab.toolSteps.length === 0) {
    slot.innerHTML = "";
    slot.style.display = "none";
    return;
  }
  const prevAcc = slot.querySelector(".tool-timeline-accordion");
  const userToggled = prevAcc?.dataset?.userToggled === "1";
  const wasCollapsed = prevAcc ? prevAcc.classList.contains("collapsed") : false;
  const shouldCollapse = userToggled ? wasCollapsed : !tab.isStreaming;
  const openStepIndices = new Set();
  slot.querySelectorAll(".tool-timeline-step").forEach((stepEl, i) => {
    const detailsEl = stepEl.querySelector(".tool-step-details");
    if (detailsEl && detailsEl.open) openStepIndices.add(i);
  });

  slot.style.display = "block";
  slot.innerHTML = buildToolTimelineHtml(tab.toolSteps, {
    isStreaming: Boolean(tab.isStreaming),
    collapsed: shouldCollapse,
  });
  if (userToggled) {
    const newAcc = slot.querySelector(".tool-timeline-accordion");
    if (newAcc) newAcc.dataset.userToggled = "1";
  }
  if (openStepIndices.size > 0) {
    slot.querySelectorAll(".tool-timeline-step").forEach((stepEl, i) => {
      if (openStepIndices.has(i)) {
        const detailsEl = stepEl.querySelector(".tool-step-details");
        if (detailsEl) detailsEl.open = true;
      }
    });
  }
  renderIcons(slot);
}

export function renderLiveApprovalCard(slotEl, tab) {
  if (!slotEl) return;
  const pa = tab?.pendingApproval;
  if (!pa) {
    slotEl.innerHTML = "";
    slotEl.style.display = "none";
    return;
  }
  slotEl.style.display = "block";
  const isCommandApproval = pa.tool === "run_command" || pa.category === "workspace_command";
  let bodySection = "";
  if (isCommandApproval) {
    const cmdText = String(pa.command || pa.summary || "").trim();
    const cwdDisp = String(pa.cwd || pa.path || ".").trim() || ".";
    const shellDisp = String(pa.shell || "powershell").trim();
    const timeoutDisp = Number(pa.timeout_seconds || 30);
    bodySection = `
      <pre class="approval-cmd-preview"><code>$ ${escapeHtml(cmdText)}</code></pre>
      <div class="approval-cmd-meta">
        <span>cwd: <code>${escapeHtml(cwdDisp)}</code></span>
        <span>shell: <code>${escapeHtml(shellDisp)}</code></span>
        <span>timeout: <code>${escapeHtml(String(timeoutDisp))}s</code></span>
      </div>
      <div class="approval-summary-note">Runs with your user permissions inside the workspace directory. Command side effects are not auto-reverted by file undo.</div>
    `;
  } else if (pa.diff && String(pa.diff).trim()) {
    bodySection = `<pre class="tool-diff-view approval-diff-preview">${formatUnifiedDiffHtml(pa.diff)}</pre>`;
  } else {
    bodySection = `<div class="approval-summary-note">${escapeHtml(pa.summary || "Confirm file modification inside workspace.")}</div>`;
  }
  const disabledAttr = pa.resolving ? " disabled" : "";
  const promoteDecision = isCommandApproval ? "allow_all_tab" : "allow_edits_tab";
  const promoteLabel = isCommandApproval ? "Switch Tab to Auto" : "Switch Tab to Accept-Edits";
  const headerIcon = isCommandApproval ? "terminal" : "shield-alert";
  const headerMeta = isCommandApproval ? `cwd: ${pa.cwd || pa.path || "."}` : (pa.path || "");

  slotEl.innerHTML = `
    <div class="tool-approval-card${isCommandApproval ? " is-command-approval" : ""}" data-approval-id="${escapeHtml(pa.approval_id)}">
      <div class="tool-approval-header">
        <div class="tool-approval-title">
          <i data-lucide="${headerIcon}" style="width: 14px; height: 14px; color: #f59e0b;"></i>
          <span>Permission Required</span>
          <code class="tool-chip">${escapeHtml(pa.tool || "write_file")}</code>
        </div>
        <span class="approval-path">${escapeHtml(headerMeta)}</span>
      </div>
      ${bodySection}
      <div class="tool-approval-actions">
        <button type="button" class="btn-primary approval-allow-btn" data-decision="allow_once"${disabledAttr}>Allow</button>
        <button type="button" class="btn-secondary approval-auto-btn" data-decision="${promoteDecision}"${disabledAttr}>${promoteLabel}</button>
        <button type="button" class="btn-danger approval-deny-btn" data-decision="deny"${disabledAttr}>Deny</button>
      </div>
    </div>
  `;

  slotEl.querySelectorAll("button[data-decision]").forEach((btn) => {
    btn.onclick = async () => {
      if (!tab.pendingApproval || tab.pendingApproval.resolving) return;
      const decision = btn.getAttribute("data-decision") || "deny";
      tab.pendingApproval.resolving = true;
      slotEl.querySelectorAll("button[data-decision]").forEach((b) => {
        b.disabled = true;
      });
      btn.textContent = "Submitting...";
      let res = null;
      try {
        res = await callApi(
          "resolve_tool_approval",
          tab.id,
          pa.stream_id || tab.activeStreamId || "",
          pa.approval_id,
          decision
        );
      } catch (err) {
        const errSlot = document.getElementById(`live-approval-slot-${tab.id}`) || (slotEl.isConnected ? slotEl : null);
        if (tab.pendingApproval && tab.pendingApproval.approval_id === pa.approval_id) {
          tab.pendingApproval.resolving = false;
        }
        if (errSlot) renderLiveApprovalCard(errSlot, tab);
        showNoticeDialog(`Failed to submit approval: ${err?.message || err}`);
        return;
      }
      const liveSlot = document.getElementById(`live-approval-slot-${tab.id}`) || (slotEl.isConnected ? slotEl : null);
      if (res && res.error) {
        if (tab.pendingApproval && tab.pendingApproval.approval_id === pa.approval_id) {
          tab.pendingApproval = null;
        }
        if (liveSlot) renderLiveApprovalCard(liveSlot, tab);
        showNoticeDialog(res.error);
        return;
      }
      if (tab.pendingApproval && tab.pendingApproval.approval_id === pa.approval_id) {
        tab.pendingApproval = null;
        if (liveSlot) renderLiveApprovalCard(liveSlot, tab);
      }
    };
  });
  renderIcons(slotEl);
}

export function updateLiveApprovalCard(tabId) {
  const tab = state.tabs.find((t) => t.id === tabId);
  const slot = document.getElementById(`live-approval-slot-${tabId}`);
  if (tab && slot) {
    renderLiveApprovalCard(slot, tab);
  }
}

export function syncAllPaneModelDropdowns() {
  forEachOpenPane((paneEl, targetTab) => updatePaneModelDropdown(paneEl, targetTab));
  syncAllPaneWebSearchButtons();
}

export function renderToolStatusBanner(toolBanner, toolState) {
  if (!toolBanner) return;
  if (!toolState) {
    toolBanner.style.display = "none";
    return;
  }
  if (toolState.status === "searching") {
    toolBanner.style.display = "inline-flex";
    if (toolState.tool === "image_search") {
      toolBanner.innerHTML = `<i data-lucide="image" style="width: 12px; height: 12px; color: var(--accent-color);"></i><span>Searching images${toolState.query ? `: "${escapeHtml(toolState.query)}"` : "..."}</span>`;
    } else {
      const useGemini = String(state.settings?.use_gemini_web_search || "false").toLowerCase() === "true";
      const label = useGemini ? "Searching Google" : "Searching web";
      toolBanner.innerHTML = `<i data-lucide="globe" style="width: 12px; height: 12px;"></i><span>${label}${toolState.query ? `: "${escapeHtml(toolState.query)}"` : "..."}</span>`;
    }
    renderIcons(toolBanner);
  } else if (toolState.status === "done") {
    if (toolState.tool === "image_search") {
      const imgCount = Number(toolState.images_found || 0);
      if (toolState.ok && imgCount > 0) {
        toolBanner.style.display = "inline-flex";
        toolBanner.innerHTML = `<i data-lucide="check" style="width: 12px; height: 12px; color: #34a853;"></i><span>Image search complete (${imgCount} ${imgCount === 1 ? "image" : "images"} found)</span>`;
      } else if (toolState.ok) {
        toolBanner.style.display = "inline-flex";
        toolBanner.innerHTML = `<i data-lucide="info" style="width: 12px; height: 12px; color: var(--text-muted);"></i><span>No images found</span>`;
      } else {
        toolBanner.style.display = "none";
      }
    } else {
      const reqUsed = Number(toolState.search_requests_used || 0);
      const resCount = Number(toolState.results_count || 0);
      if (toolState.ok) {
        toolBanner.style.display = "inline-flex";
        const isGemini = toolState.provider_used === "gemini" || reqUsed > 0;
        const doneText = isGemini
          ? `Google Search complete (${reqUsed} ${reqUsed === 1 ? "request" : "requests"})`
          : (resCount > 0
              ? `Web search complete (${resCount} ${resCount === 1 ? "result" : "results"})`
              : "Web search complete");
        toolBanner.innerHTML = `<i data-lucide="check" style="width: 12px; height: 12px; color: #34a853;"></i><span>${doneText}</span>`;
      } else {
        toolBanner.style.display = "none";
      }
    }
    renderIcons(toolBanner);
  } else {
    toolBanner.style.display = "none";
  }
}

function findSafeMarkdownCommitOffset(text) {
  if (!text || text.length < 2) return 0;
  let inFenceChar = "";
  let inFenceLen = 0;
  let inDisplayMath = false;
  let lastSafeOffset = 0;
  let pos = 0;
  const len = text.length;
  let prevNonEmptyLine = "";

  while (pos < len) {
    const nlIdx = text.indexOf("\n", pos);
    const lineEnd = nlIdx === -1 ? len : nlIdx;
    const rawLine = text.slice(pos, lineEnd);
    const trimmed = rawLine.trim();

    if (!inDisplayMath) {
      const fMatch = trimmed.match(/^(`{3,}|~{3,})/);
      if (fMatch) {
        const fStr = fMatch[1];
        if (!inFenceChar) {
          inFenceChar = fStr[0];
          inFenceLen = fStr.length;
        } else if (fStr[0] === inFenceChar && fStr.length >= inFenceLen && trimmed === fStr) {
          inFenceChar = "";
          inFenceLen = 0;
        }
      }
    }

    if (!inFenceChar && trimmed === "$$") {
      inDisplayMath = !inDisplayMath;
    }

    if (!inFenceChar && !inDisplayMath && trimmed === "" && prevNonEmptyLine !== "") {
      const nextPos = nlIdx === -1 ? len : nlIdx + 1;
      const nextNl = text.indexOf("\n", nextPos);
      const nextLine = nextPos < len ? text.slice(nextPos, nextNl === -1 ? len : nextNl) : "";
      const nextTrimmed = nextLine.trim();
      const prevWasCont = /^(?:[-*+]\s|\d+\.\s|>|\|)|^\[[^\]]+\]:/.test(prevNonEmptyLine);
      const nextIsCont = /^(?:[-*+]\s|\d+\.\s|>|\|| {2,}|\t)|^\[[^\]]+\]:/.test(nextLine);
      if (nextTrimmed && !prevWasCont && !nextIsCont) {
        lastSafeOffset = nextPos;
      }
    }

    if (trimmed !== "") {
      prevNonEmptyLine = trimmed;
    }
    pos = nlIdx === -1 ? len : nlIdx + 1;
  }
  return lastSafeOffset;
}

function renderLiveMarkdownIncremental(contentDiv, tab) {
  const fullText = tab.streamingContent || "";
  let committedEl = contentDiv.querySelector(".live-md-committed");
  let tailEl = contentDiv.querySelector(".live-md-tail");
  if (!committedEl || !tailEl) {
    contentDiv.innerHTML =
      '<div class="live-md-committed" style="display: contents;"></div>' +
      '<div class="live-md-tail" style="display: contents;"></div>';
    committedEl = contentDiv.querySelector(".live-md-committed");
    tailEl = contentDiv.querySelector(".live-md-tail");
    tab._committedStreamLen = 0;
  }

  if (tab._committedStreamLen > fullText.length) {
    committedEl.innerHTML = "";
    tab._committedStreamLen = 0;
  }

  const safeOffset = findSafeMarkdownCommitOffset(fullText);
  if (safeOffset > tab._committedStreamLen) {
    const newChunk = fullText.slice(tab._committedStreamLen, safeOffset);
    const renderedChunk = renderMarkdownWithEnhancements(newChunk, { isStreaming: true });
    if (renderedChunk) {
      committedEl.insertAdjacentHTML("beforeend", renderedChunk);
      renderIcons(committedEl);
    }
    tab._committedStreamLen = safeOffset;
  }

  const tailText = fullText.slice(tab._committedStreamLen);
  tailEl.innerHTML = tailText ? renderMarkdownWithEnhancements(tailText, { isStreaming: true }) : "";
  renderIcons(tailEl);
}

export function createLiveStreamingRow(tab) {
  const liveRow = document.createElement("div");
  liveRow.className = "message-row assistant-message-row live-streaming-row";
  liveRow.id = `live-msg-${tab.id}`;

  const rawProvId = tab.streamingProviderId || tab.providerId || "";
  const provTag = resolveProviderDisplayName(rawProvId).toUpperCase();
  const modelTag = tab.streamingModelId || tab.modelId || "Model";
  const thinkLvl =
    tab.streamingThinkingLevel !== undefined && tab.streamingThinkingLevel !== null
      ? tab.streamingThinkingLevel
      : (tab.thinkingLevel || "none");
  const thinkBadge = thinkLvl && thinkLvl !== "none" ? ` · ${thinkLvl.toUpperCase()} THINK` : "";

  const hasThinking = Boolean(tab.streamingThinking);
  const isCollapsed = Boolean(tab.hasAutoCollapsedThinking && !tab.isActivelyThinking);
  const thinkTitle = isCollapsed ? "Thought Process (Complete)" : "Thinking...";

  liveRow.innerHTML = `
    <div class="assistant-header-badge">
      <span class="provider-tag" data-provider-id="${escapeHtml(rawProvId)}">${escapeHtml(provTag)}</span>
      <span>${escapeHtml(modelTag)}${escapeHtml(thinkBadge)}</span>
    </div>
    <div class="thinking-accordion${isCollapsed ? " collapsed" : ""}" id="live-thinking-${tab.id}" style="display: ${hasThinking ? "block" : "none"};">
      <div class="thinking-accordion-header" role="button" tabindex="0">
        <div class="thinking-title-left">
          ${isCollapsed ? "" : '<div class="thinking-pulse"></div>'}
          <span style="font-weight: 500;">${thinkTitle}</span>
        </div>
        <i data-lucide="chevron-down" class="thinking-toggle-icon" style="width: 13px; height: 13px;"></i>
      </div>
      <div class="thinking-body" id="live-thinking-body-${tab.id}"></div>
    </div>
    <div class="tool-status-banner" id="live-tool-status-${tab.id}" style="display: none;"></div>
    <div class="live-tool-timeline-slot" id="live-tool-timeline-${tab.id}" style="display: none;"></div>
    <div class="live-approval-slot" id="live-approval-slot-${tab.id}" style="display: none;"></div>
    <div class="assistant-markdown-content" id="live-content-${tab.id}"></div>
    <div class="msg-media-list" id="live-media-${tab.id}" style="display: none;"></div>
  `;

  if (hasThinking) {
    const thinkBody = liveRow.querySelector(`#live-thinking-body-${tab.id}`);
    if (thinkBody) thinkBody.textContent = tab.streamingThinking;
    tab._lastRenderedThinkingLen = tab.streamingThinking.length;
  } else {
    tab._lastRenderedThinkingLen = 0;
  }
  if (tab.activeToolStatus) {
    renderToolStatusBanner(liveRow.querySelector(`#live-tool-status-${tab.id}`), tab.activeToolStatus);
  }
  if (Array.isArray(tab.toolSteps) && tab.toolSteps.length > 0) {
    const timelineSlot = liveRow.querySelector(`#live-tool-timeline-${tab.id}`);
    if (timelineSlot) {
      timelineSlot.style.display = "block";
      timelineSlot.innerHTML = buildToolTimelineHtml(tab.toolSteps, {
        isStreaming: Boolean(tab.isStreaming),
        collapsed: !tab.isStreaming,
      });
    }
  }
  if (tab.pendingApproval) {
    renderLiveApprovalCard(liveRow.querySelector(`#live-approval-slot-${tab.id}`), tab);
  }
  if (tab.streamingContent) {
    const contentDiv = liveRow.querySelector(`#live-content-${tab.id}`);
    if (contentDiv) {
      tab._committedStreamLen = 0;
      renderLiveMarkdownIncremental(contentDiv, tab);
    }
    tab._lastRenderedContentLen = tab.streamingContent.length;
  } else {
    tab._lastRenderedContentLen = 0;
    tab._committedStreamLen = 0;
  }
  if (Array.isArray(tab.streamingMedia) && tab.streamingMedia.length > 0) {
    const mediaSlot = liveRow.querySelector(`#live-media-${tab.id}`);
    if (mediaSlot) {
      renderMessageMedia(mediaSlot, tab.conversationId, tab.streamingMedia);
    }
  }

  return liveRow;
}

export function applyLiveStreamRender(tabOrId) {
  const tabId = tabOrId && typeof tabOrId === "object" ? tabOrId.id : tabOrId;
  const tab = state.tabs.find((t) => t.id === tabId);
  if (!tab) return;
  const { paneEl: pane, messagesContainer } = getLivePaneEls(tab.id);
  if (!pane || !messagesContainer) return;

  const isNearBottom = isMessagesNearBottom(messagesContainer);

  const thinkAcc = document.getElementById(`live-thinking-${tab.id}`);
  const thinkBody = document.getElementById(`live-thinking-body-${tab.id}`);
  if (thinkAcc && thinkBody && tab.streamingThinking) {
    thinkAcc.style.display = "block";
    if (tab.streamingThinking.length !== tab._lastRenderedThinkingLen) {
      thinkBody.textContent = tab.streamingThinking;
      tab._lastRenderedThinkingLen = tab.streamingThinking.length;
      if (tab.isActivelyThinking) {
        thinkBody.scrollTop = thinkBody.scrollHeight;
      }
    }

    const userToggledThink = thinkAcc.dataset.userToggled === "1";
    if (tab.isActivelyThinking) {
      if (!userToggledThink) thinkAcc.classList.remove("collapsed");
      const leftBox = thinkAcc.querySelector(".thinking-title-left");
      const titleSpan = leftBox ? leftBox.querySelector("span") : null;
      if (titleSpan) titleSpan.textContent = "Thinking...";
      if (leftBox && !leftBox.querySelector(".thinking-pulse")) {
        const pulse = document.createElement("div");
        pulse.className = "thinking-pulse";
        leftBox.insertBefore(pulse, leftBox.firstChild);
      }
    } else if (
      !tab.isStreaming ||
      (tab.streamingContent && tab.streamingContent.trim().length > 0) ||
      (Array.isArray(tab.streamingMedia) && tab.streamingMedia.length > 0) ||
      tab.hasAutoCollapsedThinking
    ) {
      const pulse = thinkAcc.querySelector(".thinking-pulse");
      if (pulse) pulse.remove();
      const titleSpan = thinkAcc.querySelector(".thinking-title-left span");
      if (titleSpan) {
        titleSpan.textContent = tab.isStreaming ? "Thought Process (Complete)" : "Thought Process";
      }
      const hasVisibleOutput = Boolean(
        (tab.streamingContent && tab.streamingContent.trim().length > 0) ||
        (Array.isArray(tab.streamingMedia) && tab.streamingMedia.length > 0)
      );
      if (hasVisibleOutput && !tab.hasAutoCollapsedThinking) {
        tab.hasAutoCollapsedThinking = true;
        if (!userToggledThink) thinkAcc.classList.add("collapsed");
      } else if (tab.hasAutoCollapsedThinking && !userToggledThink) {
        thinkAcc.classList.add("collapsed");
      }
    }
  }

  if (tab.streamingContent && tab.streamingContent.length !== tab._lastRenderedContentLen) {
    const contentDiv = document.getElementById(`live-content-${tab.id}`);
    if (contentDiv) {
      renderLiveMarkdownIncremental(contentDiv, tab);
    }
    tab._lastRenderedContentLen = tab.streamingContent.length;
  }

  if (isNearBottom) {
    messagesContainer.scrollTop = messagesContainer.scrollHeight;
  }
  updatePaneScrollBottomBtn(pane, tab);
}

function flushPendingStreamRenders() {
  streamRenderRaf = null;
  const tabIds = Array.from(pendingStreamRenderTabs);
  pendingStreamRenderTabs.clear();
  for (const tabId of tabIds) {
    const tab = state.tabs.find((t) => t.id === tabId);
    if (tab && (tab.streamingContent?.length || 0) + (tab.streamingThinking?.length || 0) > 4000) {
      lastHeavyStreamRenderAt = Date.now();
    }
    applyLiveStreamRender(tabId);
  }
}

export function scheduleStreamRender(tabId) {
  pendingStreamRenderTabs.add(tabId);
  if (streamRenderRaf !== null || streamRenderTimer !== null) return;
  const tab = state.tabs.find((t) => t.id === tabId);
  const bufLen = tab ? (tab.streamingContent?.length || 0) + (tab.streamingThinking?.length || 0) : 0;
  const waitMs = bufLen > 4000 ? Math.max(0, 80 - (Date.now() - lastHeavyStreamRenderAt)) : 0;
  const dispatchRaf = () => {
    streamRenderTimer = null;
    if (typeof requestAnimationFrame === "function") {
      streamRenderRaf = requestAnimationFrame(flushPendingStreamRenders);
    } else {
      flushPendingStreamRenders();
    }
  };
  if (waitMs > 16) {
    streamRenderTimer = setTimeout(dispatchRaf, waitMs);
  } else {
    dispatchRaf();
  }
}

export function setTabStreamingUI(pane, tab, streaming) {
  tab.isStreaming = Boolean(streaming);
  if (streaming && uiHooks.scheduleNextEventPoll) {
    uiHooks.scheduleNextEventPoll(20);
  }
  if (!pane) return;
  const sendBtn = pane.querySelector(`#send-btn-${tab.id}`);
  const stopBtn = pane.querySelector(`#stop-btn-${tab.id}`);
  if (sendBtn) sendBtn.style.display = streaming ? "none" : "flex";
  if (stopBtn) stopBtn.style.display = streaming ? "flex" : "none";
}

async function _promptFileReversalDecision(tab, targetMsgId, includeSelf, actionLabel) {
  if (!tab?.conversationId || !targetMsgId || String(targetMsgId).startsWith("error_")) {
    return "keep";
  }
  try {
    const preview = await callApi("preview_file_reversal", tab.conversationId, targetMsgId, Boolean(includeSelf));
    if (preview && preview.has_changes && Array.isArray(preview.files) && preview.files.length > 0) {
      const choice = await showFileReversalDialog(preview, actionLabel);
      if (choice === "revert" || choice === "keep") return choice;
      return "cancel";
    }
  } catch (err) {
    console.warn("[preview_file_reversal] Failed:", err);
  }
  return "keep";
}

export function appendStreamErrorBanner(tab, pane, messagesContainer, errorText, existingRow = null) {
  let targetRow = existingRow;
  if (!targetRow) {
    targetRow = document.createElement("div");
    targetRow.className = "message-row assistant-message-row";
    messagesContainer.appendChild(targetRow);
  }

  const errBox = document.createElement("div");
  errBox.className = "stream-error-banner";
  errBox.innerHTML = `
    <div><strong>Error:</strong> ${escapeHtml(errorText || "Unknown error")}</div>
    <button type="button" class="btn-secondary stream-error-retry-btn">Retry</button>
  `;
  targetRow.appendChild(errBox);

  const retryBtn = errBox.querySelector(".stream-error-retry-btn");
  if (retryBtn) {
    retryBtn.onclick = async () => {
      if (tab.isStreaming) return;
      if (!tab.modelId || !tab.providerId) {
        showNoticeDialog("Please configure a valid provider & model in Settings (Ctrl+,) first.");
        return;
      }

      const currentRow = errBox.closest(".message-row") || targetRow;
      let prevRow = currentRow ? currentRow.previousElementSibling : null;
      while (prevRow && !prevRow.classList.contains("user-message-row")) {
        prevRow = prevRow.previousElementSibling;
      }
      const prevMsgId = prevRow ? prevRow.dataset.msgId : null;
      const prevBubble = prevRow ? prevRow.querySelector(".user-bubble") : null;
      const prevText =
        prevRow && typeof prevRow._rawContent === "string"
          ? prevRow._rawContent
          : (prevBubble ? prevBubble.textContent : "");

      if (!prevRow || !prevText) {
        showNoticeDialog("Unable to retry: could not find the prompt message to resend.");
        return;
      }

      retryBtn.disabled = true;
      const expectedConvId = tab.conversationId;
      let fileReversalMode = "keep";
      if (tab.conversationId && prevMsgId && !prevMsgId.startsWith("user_temp_")) {
        fileReversalMode = await _promptFileReversalDecision(tab, prevMsgId, false, "Retry failed turn");
        if (fileReversalMode === "cancel" || tab.isStreaming || !state.tabs.includes(tab) || tab.conversationId !== expectedConvId) {
          const { paneEl: liveP, messagesContainer: liveM } = getLivePaneEls(tab.id);
          const liveBtn = liveM?.querySelector(".stream-error-retry-btn") || (retryBtn.isConnected ? retryBtn : null);
          if (liveBtn) liveBtn.disabled = false;
          else if (liveP && retryBtn.isConnected) retryBtn.disabled = false;
          return;
        }
      }

      const { paneEl: paneBeforeRpc, messagesContainer: msgsBeforeRpc } = getLivePaneEls(tab.id);
      const livePrevBeforeRpc =
        (prevMsgId && msgsBeforeRpc?.querySelector(`[data-msg-id="${prevMsgId}"]`)) ||
        (prevRow.isConnected ? prevRow : null);
      tab._pendingZeroAssistantOnAbort = !_hasEarlierAssistantMessage(livePrevBeforeRpc);

      const { clientStreamId, useWebSearch, useAgent, wsDirArg, modeArg } = _initRestartStreamParams(
        paneBeforeRpc || pane,
        tab
      );

      try {
        let res = null;
        if (tab.conversationId && prevMsgId && !prevMsgId.startsWith("user_temp_")) {
          res = await callApi(
            "edit_message",
            tab.id,
            tab.conversationId,
            prevMsgId,
            prevText,
            tab.providerId,
            tab.modelId,
            tab.thinkingLevel,
            useWebSearch,
            clientStreamId,
            useAgent,
            wsDirArg,
            modeArg,
            fileReversalMode
          );
        } else {
          res = await callApi(
            "send_message",
            tab.id,
            tab.conversationId,
            prevText,
            tab.providerId,
            tab.modelId,
            tab.thinkingLevel,
            tab.title || "New Chat",
            tab.systemPrompt || "",
            tab.maxContextMessages || 30,
            useWebSearch,
            clientStreamId,
            useAgent,
            wsDirArg,
            modeArg
          );
        }

        const { paneEl: livePane, messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
        const livePrevRow =
          (prevMsgId && liveMsgs?.querySelector(`[data-msg-id="${prevMsgId}"]`)) ||
          (prevRow.isConnected ? prevRow : null);

        if (!res || res.error) {
          tab._pendingZeroAssistantOnAbort = false;
          const liveRetryBtn = liveMsgs?.querySelector(".stream-error-retry-btn") || (retryBtn.isConnected ? retryBtn : null);
          if (liveRetryBtn) liveRetryBtn.disabled = false;
          _rollbackFailedRestart(tab, clientStreamId);
          showNoticeDialog((res && res.error) || "Failed to retry message.");
          return;
        }

        if (res.user_message && res.user_message.id && livePrevRow) {
          livePrevRow.dataset.msgId = res.user_message.id;
        }
        reconcileRestartedStream(tab, livePane || pane, livePrevRow, false, res, clientStreamId);
      } catch (err) {
        tab._pendingZeroAssistantOnAbort = false;
        const { messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
        const liveRetryBtn = liveMsgs?.querySelector(".stream-error-retry-btn") || (retryBtn.isConnected ? retryBtn : null);
        if (liveRetryBtn) liveRetryBtn.disabled = false;
        _rollbackFailedRestart(tab, clientStreamId);
        showNoticeDialog(`Failed to retry message: ${err.message || err}`);
      }
    };
  }
  return targetRow;
}

export async function populatePaneContent(pane, tab) {
  const messagesContainer = pane.querySelector(`#messages-${tab.id}`);
  const chatInput = pane.querySelector(`#input-${tab.id}`);
  const sendBtn = pane.querySelector(`#send-btn-${tab.id}`);
  const stopBtn = pane.querySelector(`#stop-btn-${tab.id}`);
  const branchBtn = pane.querySelector(".pane-branch-btn");
  const convSettingsBtn = pane.querySelector(".pane-conv-settings-btn");
  const exportBtn = pane.querySelector(".pane-export-btn");

  updatePaneModelDropdown(pane, tab);
  updatePaneWebSearchButton(pane, tab);
  updatePaneAgentControls(pane, tab);

  const persistConvAgentState = ({ includeWorkspace = false } = {}) => {
    const mode = getEffectiveAgentMode(tab);
    const ws = String(tab.workspaceDir || "").trim();
    if (tab.conversationId) {
      const conv = state.conversations.find((c) => c.id === tab.conversationId);
      if (conv) {
        if (includeWorkspace) conv.workspace_dir = ws;
        conv.agent_mode = mode;
      }
      callApi(
        "update_conversation_settings",
        tab.conversationId,
        tab.systemPrompt || "",
        tab.maxContextMessages || 30,
        includeWorkspace ? ws : null,
        mode
      )
        .then((res) => {
          if (res && res.error) showNoticeDialog(res.error);
        })
        .catch(() => {});
    }
    persistTabsState();
  };

  if (branchBtn) {
    branchBtn.onclick = () => {
      state.activeTabId = tab.id;
      branchActiveTabToSplitPane();
    };
  }

  const webSearchBtn = pane.querySelector(`#web-search-btn-${tab.id}`);
  if (webSearchBtn) {
    webSearchBtn.onclick = () => {
      if (!getWebSearchAvailability().available) return;
      tab.webSearchEnabled = !tab.webSearchEnabled;
      updatePaneWebSearchButton(pane, tab);
      persistTabsState();
    };
  }

  const agentBtn = pane.querySelector(`#agent-mode-btn-${tab.id}`);
  if (agentBtn) {
    agentBtn.onclick = () => {
      tab.agentEnabled = !tab.agentEnabled;
      updatePaneAgentControls(pane, tab);
      persistTabsState();
    };
  }

  const policyBtn = pane.querySelector(`#agent-policy-btn-${tab.id}`);
  if (policyBtn) {
    policyBtn.onclick = () => {
      const curMode = getEffectiveAgentMode(tab);
      tab.agentMode = curMode === "manual" ? "accept-edits" : (curMode === "accept-edits" ? "auto" : "manual");
      tab._userSelectedAgentMode = true;
      updatePaneAgentControls(pane, tab);
      persistConvAgentState();
    };
  }

  const jumpBottomBtn = pane.querySelector(`#jump-bottom-btn-${tab.id}`);
  if (messagesContainer && jumpBottomBtn) {
    messagesContainer.addEventListener(
      "scroll",
      () => updatePaneScrollBottomBtn(pane, tab),
      { passive: true }
    );
    jumpBottomBtn.onclick = () => {
      if (typeof messagesContainer.scrollTo === "function") {
        messagesContainer.scrollTo({ top: messagesContainer.scrollHeight, behavior: "smooth" });
      } else {
        messagesContainer.scrollTop = messagesContainer.scrollHeight;
      }
      updatePaneScrollBottomBtn(pane, tab);
    };
  }

  const wsBtn = pane.querySelector(`#workspace-btn-${tab.id}`);
  if (wsBtn) {
    wsBtn.onclick = async () => {
      const res = await callApi("select_workspace_folder");
      if (res && res.error) {
        showNoticeDialog(res.error);
        return;
      }
      if (res && !res.cancelled && res.path) {
        tab.workspaceDir = res.path;
        updatePaneAgentControls(pane, tab);
        persistConvAgentState({ includeWorkspace: true });
      }
    };
  }

  const wsClearBtn = pane.querySelector(`#workspace-clear-btn-${tab.id}`);
  if (wsClearBtn) {
    wsClearBtn.onclick = (e) => {
      e.stopPropagation();
      tab.workspaceDir = "";
      updatePaneAgentControls(pane, tab);
      persistConvAgentState({ includeWorkspace: true });
    };
  }

  convSettingsBtn.onclick = () => {
    if (uiHooks.openConvSettingsModal) uiHooks.openConvSettingsModal(tab);
  };

  exportBtn.onclick = () => {
    if (tab.conversationId && uiHooks.openExportModal) uiHooks.openExportModal(tab.conversationId);
    else showNoticeDialog("Send a message first to export this conversation.");
  };

  const renderWelcomePlaceholder = () => {
    messagesContainer.innerHTML = `
      <div class="welcome-placeholder">
        <img src="assets/logo.png" alt="ChatInt" class="welcome-logo" width="52" height="52">
        <div class="welcome-title"><span class="brand-chat">Chat</span><span class="brand-int">Int</span></div>
        <div class="welcome-subtitle">Start a new conversation — automatically named and saved once generation begins.</div>
      </div>
    `;
    renderTokenStats(pane, tab.id, null);
  };

  const syncInputHeight = () => {
    chatInput.style.height = "auto";
    chatInput.style.height = Math.min(chatInput.scrollHeight, 150) + "px";
  };

  // Restore unsent draft input text & height across pane re-renders (`NEW-H2`)
  if (tab.draftInput) {
    chatInput.value = tab.draftInput;
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(syncInputHeight);
    } else {
      syncInputHeight();
    }
  }

  chatInput.oninput = () => {
    tab.draftInput = chatInput.value;
    syncInputHeight();
  };

  chatInput.onkeydown = (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      if (
        document.querySelector(".modal-overlay.open") ||
        (el.allTabsPopover && el.allTabsPopover.classList.contains("open"))
      ) {
        return;
      }
      e.preventDefault();
      sendMessageFromPane(pane, tab);
    }
  };

  sendBtn.onclick = () => sendMessageFromPane(pane, tab);
  stopBtn.onclick = () => callApi("stop_streaming", tab.id, tab.activeStreamId || null).catch(() => {});
  setTabStreamingUI(pane, tab, tab.isStreaming);

  if (!tab.conversationId) {
    if (tab.isStreaming) {
      messagesContainer.innerHTML = "";
      if (tab.pendingUserDraft) {
        messagesContainer.appendChild(createMessageElement(tab, tab.pendingUserDraft, pane));
      }
      messagesContainer.appendChild(createLiveStreamingRow(tab));
      renderIcons(messagesContainer);
    } else if (tab.pendingUserDraft && tab.lastStreamError) {
      messagesContainer.innerHTML = "";
      messagesContainer.appendChild(createMessageElement(tab, tab.pendingUserDraft, pane));
      appendStreamErrorBanner(tab, pane, messagesContainer, tab.lastStreamError);
      renderIcons(messagesContainer);
    } else if (tab.lastStreamError) {
      messagesContainer.innerHTML = "";
      appendStreamErrorBanner(tab, pane, messagesContainer, tab.lastStreamError);
      renderTokenStats(pane, tab.id, null);
    } else {
      renderWelcomePlaceholder();
    }
    updatePaneScrollBottomBtn(pane, tab);
    return;
  }

  messagesContainer.innerHTML =
    '<div style="color: var(--text-muted); font-size: 13px; text-align: center; margin-top: 30px;">Loading chat...</div>';

  // Re-fetch once if stream state transitioned (`_streamGen` incremented) while `get_conversation` was in flight (`NEW-H2`)
  for (let attempt = 0; attempt < 2; attempt++) {
    const expectedConvId = tab.conversationId;
    const genBefore = tab._streamGen || 0;
    const conv = await callApi("get_conversation", expectedConvId);
    if (!pane.isConnected || tab.conversationId !== expectedConvId) {
      return;
    }
    if ((tab._streamGen || 0) !== genBefore && attempt === 0) {
      continue;
    }
    if (!conv || conv.error) {
      if (!conv) {
        const missingId = tab.conversationId;
        tab.conversationId = null;
        if (missingId) revokeUnusedConvMediaUrls(missingId);
        persistTabsState();
      }
      renderWelcomePlaceholder();
      updatePaneScrollBottomBtn(pane, tab);
      return;
    }

    messagesContainer.innerHTML = "";
    tab.systemPrompt = conv.system_prompt || tab.systemPrompt || "";
    tab.maxContextMessages = conv.max_context_messages || tab.maxContextMessages || 30;
    if (conv.workspace_dir !== undefined) tab.workspaceDir = conv.workspace_dir || "";
    if (conv.agent_mode) {
      tab.agentMode = normalizeAgentMode(
        conv.agent_mode,
        normalizeAgentMode(state.settings?.default_agent_mode, "manual")
      );
      tab._userSelectedAgentMode = true;
    }
    tab.dbSizeBytes = Number(conv.db_size_bytes || 0);
    const storedConv = state.conversations.find((c) => c.id === conv.id);
    if (storedConv) storedConv.db_size_bytes = tab.dbSizeBytes;
    updatePaneAgentControls(pane, tab);
    updatePaneQuotaBanner(pane, tab);

    if (conv.messages && conv.messages.length > 0) {
      tab.tokenStats = conv.token_stats;
      renderTokenStats(pane, tab.id, conv.token_stats);
      const hasAssistant = conv.messages.some((m) => m.role === "assistant");
      tab.hasUnansweredPrompt = !hasAssistant;

      conv.messages.forEach((msg) => {
        const msgEl = createMessageElement(tab, msg, pane);
        messagesContainer.appendChild(msgEl);
      });
    } else if (!tab.isStreaming && !tab.lastStreamError) {
      renderWelcomePlaceholder();
    } else {
      renderTokenStats(pane, tab.id, null);
    }

    if (tab.isStreaming) {
      const existingLive = messagesContainer.querySelector(`#live-msg-${tab.id}`);
      if (!existingLive) {
        messagesContainer.appendChild(createLiveStreamingRow(tab));
      }
    } else if (tab.lastStreamError) {
      appendStreamErrorBanner(tab, pane, messagesContainer, tab.lastStreamError);
    }
    renderIcons(messagesContainer);
    messagesContainer.scrollTop = messagesContainer.scrollHeight;
    updatePaneScrollBottomBtn(pane, tab);
    break;
  }
}

export function createMessageElement(tab, msg, pane) {
  const row = document.createElement("div");
  row.className = `message-row ${msg.role === "user" ? "user-message-row" : "assistant-message-row"}`;
  row.dataset.msgId = msg.id;

  if (msg.role === "user") {
    row._rawContent = msg.content || "";
    row.innerHTML = `
      <div class="user-bubble">${escapeHtml(msg.content)}</div>
      <div class="user-actions">
        <button type="button" class="user-action-btn edit-msg-btn" title="Edit message">
          <i data-lucide="pencil" style="width: 11px; height: 11px;"></i>
          <span>Edit</span>
        </button>
        <button type="button" class="user-action-btn copy-msg-btn" title="Copy text">
          <i data-lucide="copy" style="width: 11px; height: 11px;"></i>
          <span>Copy</span>
        </button>
      </div>
    `;

    row.querySelector(".copy-msg-btn").onclick = () => copyText(row._rawContent, row.querySelector(".copy-msg-btn"));
    row.querySelector(".edit-msg-btn").onclick = () => inlineEditUserMessage(row, tab, msg, pane);
  } else {
    const isSystemMsg = msg.role === "system";
    const rawProvId = isSystemMsg ? "" : (msg.provider_id || "");
    const rawProvName = isSystemMsg ? "" : (msg.provider_name || "");
    const provTag = isSystemMsg
      ? "SYSTEM"
      : resolveProviderDisplayName(rawProvId, rawProvName).toUpperCase();
    const modelTag = isSystemMsg ? "Context Note" : (msg.model_id || "Assistant");
    const thinkBadge =
      !isSystemMsg && msg.thinking_level && msg.thinking_level !== "none"
        ? ` · ${msg.thinking_level.toUpperCase()} THINK`
        : "";

    let thinkingHtml = "";
    if (msg.thinking_content) {
      thinkingHtml = `
        <div class="thinking-accordion collapsed">
          <div class="thinking-accordion-header" role="button" tabindex="0">
            <div class="thinking-title-left">
              <i data-lucide="brain" style="width: 12px; height: 12px; color: var(--accent-color);"></i>
              <span style="font-weight: 500;">Thinking Process</span>
            </div>
            <i data-lucide="chevron-down" class="thinking-toggle-icon" style="width: 13px; height: 13px;"></i>
          </div>
          <div class="thinking-body">${escapeHtml(msg.thinking_content)}</div>
        </div>
      `;
    }

    const traceHtml =
      Array.isArray(msg.tool_trace) && msg.tool_trace.length > 0
        ? buildToolTimelineHtml(msg.tool_trace, { isStreaming: false, collapsed: true })
        : "";

    let tokensTag = "";
    if (msg.prompt_tokens || msg.completion_tokens) {
      const cachedStr = msg.cached_tokens ? ` (${formatTokens(msg.cached_tokens)} cached)` : "";
      const speedStr = formatTokenSpeed(msg.completion_tokens, msg.duration_ms);
      const speedPart = speedStr ? ` · ${speedStr}` : "";
      const durTitle =
        msg.duration_ms > 0 ? ` title="Response time: ${(msg.duration_ms / 1000).toFixed(2)}s"` : "";
      tokensTag = `<span class="msg-token-meta"${durTitle}>${formatTokens(msg.prompt_tokens)} in / ${formatTokens(msg.completion_tokens)} out${cachedStr}${speedPart}</span>`;
    }

    const workedStr = !isSystemMsg ? formatWorkedDuration(msg.worked_ms) : "";
    const workedMetaHtml = workedStr
      ? `<div class="assistant-worked-meta" title="Total time: ${(Number(msg.worked_ms) / 1000).toFixed(2)}s">Worked for ${escapeHtml(workedStr)}</div>`
      : "";

    const provDataAttrs = isSystemMsg
      ? ""
      : ` data-provider-id="${escapeHtml(rawProvId)}" data-provider-name="${escapeHtml(rawProvName)}"`;

    const hasMedia = Array.isArray(msg.media) && msg.media.length > 0;
    const hasTextContent = Boolean((msg.content || "").trim());

    row.innerHTML = `
      ${workedMetaHtml}
      <div class="assistant-header-badge">
        <span class="provider-tag"${provDataAttrs}>${escapeHtml(provTag)}</span>
        <span>${escapeHtml(modelTag)}${escapeHtml(thinkBadge)}</span>
        ${tokensTag}
      </div>
      ${thinkingHtml}
      ${traceHtml}
      <div class="assistant-markdown-content"${!hasTextContent && hasMedia ? ' style="display: none;"' : ""}>${renderMarkdownWithEnhancements(msg.content)}</div>
      ${hasMedia ? '<div class="msg-media-list"></div>' : ""}
      <div class="assistant-actions">
        ${
          hasTextContent || !hasMedia
            ? `<button type="button" class="assistant-action-btn copy-msg-btn" title="Copy response">
                <i data-lucide="copy" style="width: 11px; height: 11px;"></i>
                <span>Copy</span>
              </button>`
            : ""
        }
        ${
          !isSystemMsg
            ? `<button type="button" class="assistant-action-btn regen-msg-btn" title="Regenerate from here">
                <i data-lucide="rotate-cw" style="width: 11px; height: 11px;"></i>
                <span>Regenerate</span>
              </button>`
            : ""
        }
      </div>
    `;

    if (hasMedia) {
      const mediaSlot = row.querySelector(".msg-media-list");
      renderMessageMedia(mediaSlot, msg.conversation_id || tab.conversationId, msg.media);
    }

    const copyBtn = row.querySelector(".copy-msg-btn");
    if (copyBtn) {
      copyBtn.onclick = () => copyText(msg.content || "", copyBtn);
    }
    const regenBtn = row.querySelector(".regen-msg-btn");
    if (regenBtn) {
      regenBtn.onclick = async () => {
        if (tab.isStreaming) return;
        if (!tab.modelId || !tab.providerId) {
          showNoticeDialog("No model is available. Please configure an API key in Settings (Ctrl+,) first.");
          return;
        }

        regenBtn.disabled = true;
        const expectedConvId = tab.conversationId;
        const realMsgId = row.dataset.msgId || msg.id;
        const fileReversalMode = await _promptFileReversalDecision(tab, realMsgId, true, "Regenerating this response");
        if (fileReversalMode === "cancel" || tab.isStreaming || !state.tabs.includes(tab) || tab.conversationId !== expectedConvId) {
          const { messagesContainer: liveM } = getLivePaneEls(tab.id);
          const liveBtn = liveM?.querySelector(`[data-msg-id="${realMsgId}"] .regen-msg-btn`) || (regenBtn.isConnected ? regenBtn : null);
          if (liveBtn) liveBtn.disabled = false;
          return;
        }

        const { paneEl: paneBeforeRpc, messagesContainer: msgsBeforeRpc } = getLivePaneEls(tab.id);
        const liveRowBeforeRpc = msgsBeforeRpc?.querySelector(`[data-msg-id="${realMsgId}"]`) || (row.isConnected ? row : null);
        tab._pendingZeroAssistantOnAbort = !_hasEarlierAssistantMessage(liveRowBeforeRpc);

        const { clientStreamId, useWebSearch, useAgent, wsDirArg, modeArg } = _initRestartStreamParams(
          paneBeforeRpc || pane,
          tab
        );
        try {
          const res = await callApi(
            "regenerate_message",
            tab.id,
            tab.conversationId,
            realMsgId,
            tab.providerId,
            tab.modelId,
            tab.thinkingLevel,
            useWebSearch,
            clientStreamId,
            useAgent,
            wsDirArg,
            modeArg,
            fileReversalMode
          );
          const { paneEl: livePane, messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
          const liveRow = liveMsgs?.querySelector(`[data-msg-id="${realMsgId}"]`) || (row.isConnected ? row : null);
          if (!res || res.error) {
            tab._pendingZeroAssistantOnAbort = false;
            const liveBtn = liveRow?.querySelector(".regen-msg-btn") || (regenBtn.isConnected ? regenBtn : null);
            if (liveBtn) liveBtn.disabled = false;
            _rollbackFailedRestart(tab, clientStreamId);
            showNoticeDialog((res && res.error) || "Failed to regenerate response.");
            return;
          }

          reconcileRestartedStream(tab, livePane || pane, liveRow, true, res, clientStreamId);
        } catch (err) {
          tab._pendingZeroAssistantOnAbort = false;
          const { messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
          const liveBtn = liveMsgs?.querySelector(`[data-msg-id="${realMsgId}"] .regen-msg-btn`) || (regenBtn.isConnected ? regenBtn : null);
          if (liveBtn) liveBtn.disabled = false;
          _rollbackFailedRestart(tab, clientStreamId);
          showNoticeDialog(`Failed to regenerate response: ${err.message || err}`);
        }
      };
    }
  }

  return row;
}

export function inlineEditUserMessage(row, tab, msg, pane) {
  if (tab.isStreaming) return;
  const bubble = row.querySelector(".user-bubble");
  if (!bubble || bubble.querySelector("textarea")) return;
  const originalText = row._rawContent !== undefined ? row._rawContent : msg.content;

  bubble.classList.add("editing");
  bubble.innerHTML = "";

  const txt = document.createElement("textarea");
  txt.className = "settings-input";
  txt.style.cssText = "width: 100%; min-height: 60px; resize: vertical;";
  txt.value = originalText;

  const actionsDiv = document.createElement("div");
  actionsDiv.style.cssText = "display: flex; justify-content: flex-end; gap: 6px; margin-top: 6px;";

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "btn-secondary cancel-edit-btn";
  cancelBtn.style.cssText = "padding: 3px 8px; font-size: 11.5px;";
  cancelBtn.textContent = "Cancel";

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "btn-primary save-edit-btn";
  saveBtn.style.cssText = "padding: 3px 10px; font-size: 11.5px;";
  saveBtn.textContent = "Save & Resend";

  actionsDiv.appendChild(cancelBtn);
  actionsDiv.appendChild(saveBtn);
  bubble.appendChild(txt);
  bubble.appendChild(actionsDiv);

  const cancelInlineEdit = () => {
    if (saveBtn.disabled) return;
    bubble.classList.remove("editing");
    delete bubble._cancelInlineEdit;
    bubble.textContent = row._rawContent !== undefined ? row._rawContent : originalText;
  };
  bubble._cancelInlineEdit = cancelInlineEdit;

  txt.focus();
  txt.setSelectionRange(txt.value.length, txt.value.length);

  txt.onkeydown = (e) => {
    if (saveBtn.disabled) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      cancelInlineEdit();
    } else if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.isComposing) {
      e.preventDefault();
      saveBtn.click();
    }
  };

  cancelBtn.onclick = (e) => {
    e.stopPropagation();
    cancelInlineEdit();
  };

  saveBtn.onclick = async (e) => {
    e.stopPropagation();
    if (tab.isStreaming) return;
    const newText = txt.value.trim();
    if (!newText) return;
    if (!tab.modelId || !tab.providerId) {
      showNoticeDialog("No model is available. Please configure an API key in Settings (Ctrl+,) first.");
      return;
    }

    saveBtn.disabled = true;
    cancelBtn.disabled = true;
    txt.disabled = true;
    const expectedConvId = tab.conversationId;
    const realMsgId = row.dataset.msgId || msg.id;
    const fileReversalMode = await _promptFileReversalDecision(tab, realMsgId, false, "Editing & resending this message");
    if (fileReversalMode === "cancel" || tab.isStreaming || !state.tabs.includes(tab) || tab.conversationId !== expectedConvId) {
      saveBtn.disabled = false;
      cancelBtn.disabled = false;
      txt.disabled = false;
      return;
    }

    const { paneEl: paneBeforeRpc, messagesContainer: msgsBeforeRpc } = getLivePaneEls(tab.id);
    const liveRowBeforeRpc = msgsBeforeRpc?.querySelector(`[data-msg-id="${realMsgId}"]`) || (row.isConnected ? row : null);
    tab._pendingZeroAssistantOnAbort = !_hasEarlierAssistantMessage(liveRowBeforeRpc);

    const { clientStreamId, useWebSearch, useAgent, wsDirArg, modeArg } = _initRestartStreamParams(
      paneBeforeRpc || pane,
      tab
    );

    try {
      const res = await callApi(
        "edit_message",
        tab.id,
        tab.conversationId,
        realMsgId,
        newText,
        tab.providerId,
        tab.modelId,
        tab.thinkingLevel,
        useWebSearch,
        clientStreamId,
        useAgent,
        wsDirArg,
        modeArg,
        fileReversalMode
      );
      const { paneEl: livePane, messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
      const liveRow = liveMsgs?.querySelector(`[data-msg-id="${realMsgId}"]`) || (row.isConnected ? row : null);
      if (!res || res.error) {
        tab._pendingZeroAssistantOnAbort = false;
        saveBtn.disabled = false;
        cancelBtn.disabled = false;
        txt.disabled = false;
        _rollbackFailedRestart(tab, clientStreamId);
        showNoticeDialog((res && res.error) || "Failed to resend edited message.");
        return;
      }

      // Commit text & canonical message ID, and remove downstream DOM rows ONLY after RPC succeeds (`NEW-H3`)
      const canonicalMsgId = (res && res.message_id) || realMsgId;
      msg.id = canonicalMsgId;
      msg.content = newText;
      if (liveRow) {
        liveRow.dataset.msgId = canonicalMsgId;
        liveRow._rawContent = newText;
        const liveBubble = liveRow.querySelector(".user-bubble");
        if (liveBubble) {
          liveBubble.classList.remove("editing");
          delete liveBubble._cancelInlineEdit;
          liveBubble.textContent = newText;
        }
      }
      reconcileRestartedStream(tab, livePane || pane, liveRow, false, res, clientStreamId);
    } catch (err) {
      tab._pendingZeroAssistantOnAbort = false;
      saveBtn.disabled = false;
      cancelBtn.disabled = false;
      txt.disabled = false;
      _rollbackFailedRestart(tab, clientStreamId);
      showNoticeDialog(`Failed to resend edited message: ${err.message || err}`);
    }
  };
}

export async function sendMessageFromPane(pane, tab) {
  if (tab.isStreaming) return;

  if (!tab.modelId || !tab.providerId) {
    showNoticeDialog(
      "No model is available. Please configure an API key in Settings (Ctrl+,) to fetch models before sending."
    );
    return;
  }

  const chatInput = pane.querySelector(`#input-${tab.id}`);
  const text = chatInput.value.trim();
  if (!text) return;

  chatInput.value = "";
  chatInput.style.height = "auto";
  tab.draftInput = "";

  const messagesContainer = pane.querySelector(`#messages-${tab.id}`);
  clearWelcomeAndStaleBanners(messagesContainer);

  const userMsgId = "user_temp_" + Date.now();
  const tempUserMsg = {
    id: userMsgId,
    role: "user",
    content: text,
    created_at: Date.now() / 1000,
  };
  if (!tab.conversationId) {
    tab.pendingUserDraft = tempUserMsg;
  }
  if (!state.conversations.some((c) => c.id === tab.conversationId)) {
    tab.hasUnansweredPrompt = true;
  }

  const userRow = createMessageElement(tab, tempUserMsg, pane);
  messagesContainer.appendChild(userRow);
  renderIcons(userRow);
  messagesContainer.scrollTop = messagesContainer.scrollHeight;
  updatePaneScrollBottomBtn(pane, tab);

  const { clientStreamId, useWebSearch, useAgent, wsDirArg, modeArg } = _initRestartStreamParams(pane, tab);
  renderTabs();
  tab._userSelectedModel = true;
  tab._userSelectedThinking = true;
  tab._preferredProviderId = tab.providerId;
  tab._preferredModelId = tab.modelId;
  tab._preferredThinkingLevel = tab.thinkingLevel;
  tab._usingTempFallback = false;

  const rollbackPendingSend = (livePane, liveMsgs) => {
    const liveRow = (liveMsgs && liveMsgs.querySelector(`[data-msg-id="${userMsgId}"]`)) || (userRow.isConnected ? userRow : null);
    if (liveRow && liveRow.parentElement) liveRow.remove();
    if (tab.pendingUserDraft === tempUserMsg) tab.pendingUserDraft = null;
    if (!tab.conversationId || !state.conversations.some((c) => c.id === tab.conversationId)) {
      tab.hasUnansweredPrompt = false;
    }
    const liveInput = (livePane && livePane.querySelector(`#input-${tab.id}`)) || (chatInput.isConnected ? chatInput : null);
    if (liveInput && !liveInput.value.trim()) {
      liveInput.value = text;
    }
    if (!tab.draftInput) tab.draftInput = text;
  };

  try {
    const res = await callApi(
      "send_message",
      tab.id,
      tab.conversationId,
      text,
      tab.providerId,
      tab.modelId,
      tab.thinkingLevel,
      tab.title || "New Chat",
      tab.systemPrompt || "",
      tab.maxContextMessages || 30,
      useWebSearch,
      clientStreamId,
      useAgent,
      wsDirArg,
      modeArg
    );
    const { paneEl: livePane, messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
    if (!res || res.error) {
      rollbackPendingSend(livePane, liveMsgs);
      _rollbackFailedRestart(tab, clientStreamId);
      renderTabs();
      if (res && res.quota_exceeded) {
        tab.quotaNotice = res.error;
        tab.quotaBannerDismissed = false;
        if (livePane) updatePaneQuotaBanner(livePane, tab);
      }
      showNoticeDialog((res && res.error) || "Failed to send message.");
      return;
    }
    const liveRow = (liveMsgs && liveMsgs.querySelector(`[data-msg-id="${userMsgId}"]`)) || (userRow.isConnected ? userRow : null);
    if (res.user_message && res.user_message.id) {
      tempUserMsg.id = res.user_message.id;
      if (liveRow) liveRow.dataset.msgId = res.user_message.id;
    }
    // Persist newly created conversationId immediately even if stream finishes/stops before `chat_named` (`H1`)
    if (res.conversation_id && (!tab.conversationId || tab.conversationId === res.conversation_id)) {
      const changed = tab.conversationId !== res.conversation_id;
      tab.conversationId = res.conversation_id;
      tab.pendingUserDraft = null;
      if (livePane) livePane.dataset.convId = res.conversation_id;
      if (changed) persistTabsState();
    }
    if (tab.activeStreamId !== clientStreamId && tab.activeStreamId !== res.stream_id) {
      return;
    }
    if (res.stream_id) {
      tab.activeStreamId = res.stream_id;
    }
  } catch (err) {
    const { paneEl: livePane, messagesContainer: liveMsgs } = getLivePaneEls(tab.id);
    rollbackPendingSend(livePane, liveMsgs);
    _rollbackFailedRestart(tab, clientStreamId);
    renderTabs();
    showNoticeDialog(`Failed to send message: ${err.message || err}`);
  }
}

export function updatePaneQuotaBanner(pane, tab) {
  if (!pane || !tab) return;
  const banner = pane.querySelector(`#quota-banner-${tab.id}`);
  if (!banner) return;
  const maxChatMb = Number(state.settings?.max_chat_size_mb ?? 50);
  const maxChatBytes = Number.isFinite(maxChatMb) && maxChatMb > 0 ? maxChatMb * 1048576 : 0;
  const usedBytes = Number(tab.dbSizeBytes || 0);
  const nearLimit = Boolean(maxChatBytes > 0 && usedBytes >= 0.85 * maxChatBytes);
  const hardNotice = tab.quotaNotice ? String(tab.quotaNotice) : "";

  if (!hardNotice && (!nearLimit || tab.quotaBannerDismissed)) {
    banner.style.display = "none";
    banner.innerHTML = "";
    return;
  }

  const label = hardNotice
    ? hardNotice
    : `Chat database is at ${formatBytesHuman(usedBytes)} of ${formatBytesHuman(maxChatBytes)} limit.`;
  banner.className = `pane-quota-banner${hardNotice || usedBytes >= maxChatBytes ? " is-limit" : ""}`;
  banner.style.display = "flex";
  banner.innerHTML = `
    <span class="pane-quota-text">${escapeHtml(label)}</span>
    <div class="pane-quota-actions">
      <button type="button" class="btn-secondary quota-new-chat-btn">New Chat</button>
      <button type="button" class="btn-secondary quota-settings-btn">Settings</button>
      <button type="button" class="icon-btn quota-dismiss-btn" title="Dismiss"><i data-lucide="x" style="width: 12px; height: 12px;"></i></button>
    </div>
  `;
  const newBtn = banner.querySelector(".quota-new-chat-btn");
  if (newBtn) newBtn.onclick = () => createNewTab();
  const settingsBtn = banner.querySelector(".quota-settings-btn");
  if (settingsBtn) settingsBtn.onclick = () => uiHooks.openSettingsModal?.();
  const dismissBtn = banner.querySelector(".quota-dismiss-btn");
  if (dismissBtn) {
    dismissBtn.onclick = () => {
      tab.quotaNotice = null;
      tab.quotaBannerDismissed = true;
      updatePaneQuotaBanner(pane, tab);
    };
  }
  renderIcons(banner);
}

export function refreshAllPaneQuotaBanners() {
  state.tabs.forEach((t) => {
    t.quotaNotice = null;
  });
  forEachOpenPane((paneEl, t) => {
    updatePaneQuotaBanner(paneEl, t);
  });
}

export function renderTokenStats(pane, tabId, stats) {
  const chipsEl = pane.querySelector(`#token-chips-${tabId}`);
  const grandTotalEl = pane.querySelector(`#token-grand-${tabId}`);
  const detailsEl = pane.querySelector(`#token-details-${tabId}`);
  const barEl = pane.querySelector(`#token-bar-${tabId}`);
  const summaryEl = pane.querySelector(`#token-summary-${tabId}`);
  if (!chipsEl || !grandTotalEl || !detailsEl) return;

  if (summaryEl && barEl) {
    summaryEl.onclick = () => {
      barEl.classList.toggle("expanded");
    };
  }

  const gt = (stats && stats.grand_total) || {};
  const actTurn = stats && stats.active_turn_tokens;
  if (summaryEl) {
    if (actTurn && actTurn.total_tokens && actTurn.total_tokens !== gt.total_tokens) {
      summaryEl.title = `Click to view breakdown (Active messages: ${formatTokens(actTurn.total_tokens)} | Cumulative spend: ${formatTokens(gt.total_tokens)})`;
    } else {
      summaryEl.title = "Click to view cache breakdown";
    }
  }
  const googleSearches = Number(gt.google_search_requests || 0);
  const ddgSearches = Number(gt.ddg_search_requests || 0);
  const totalWebSearches =
    gt.web_search_requests !== undefined
      ? Number(gt.web_search_requests || 0)
      : (googleSearches + ddgSearches);
  const activeBreakdownHtml =
    actTurn && actTurn.total_tokens && actTurn.total_tokens !== gt.total_tokens
      ? `<div style="font-size: 11px; color: var(--text-muted); padding: 4px 0 2px 0;">Active messages: ${actTurn.prompt_tokens.toLocaleString()} in / ${actTurn.completion_tokens.toLocaleString()} out (${formatTokens(actTurn.total_tokens)} context) · Cumulative chat spend: ${formatTokens(gt.total_tokens)} total</div>`
      : "";
  const searchSummaryHtml = `
    ${activeBreakdownHtml}
    <div class="search-requests-section">
      <div class="search-requests-row">
        <span class="search-requests-label"><i data-lucide="globe" style="width: 12px; height: 12px;"></i> Web Search</span>
        <span class="search-requests-values">${totalWebSearches.toLocaleString()}</span>
      </div>
      <div class="search-requests-sublist">
        <div class="search-requests-subrow">
          <span>Google Search</span>
          <span class="search-requests-values">${googleSearches.toLocaleString()}</span>
        </div>
        <div class="search-requests-subrow">
          <span>DuckDuckGo Search</span>
          <span class="search-requests-values">${ddgSearches.toLocaleString()}</span>
        </div>
      </div>
    </div>
  `;

  if (!stats || !stats.per_model || stats.per_model.length === 0) {
    chipsEl.innerHTML = '<span style="color: var(--text-muted);">Tokens: 0 in · 0 out · $0.00</span>';
    grandTotalEl.textContent = "0 total · Est. $0.00";
    detailsEl.innerHTML = `<span style="color: var(--text-muted);">No tokens recorded yet for this chat.</span>${searchSummaryHtml}`;
    renderIcons(pane);
    return;
  }

  chipsEl.innerHTML = "";
  stats.per_model.forEach((m) => {
    const chip = document.createElement("div");
    chip.className = "token-chip";
    const cacheText =
      m.cached_tokens > 0
        ? `<span class="token-chip-cache">· ${formatTokens(m.cached_tokens)} cache (${m.cache_hit_rate}%)</span>`
        : "";
    const costText = `<span class="token-chip-cost">· ${formatCost(m.cost)}</span>`;
    chip.innerHTML = `
      <span class="token-chip-model">${escapeHtml(m.model_id)}:</span>
      <span>${formatTokens(m.prompt_tokens)} in / ${formatTokens(m.completion_tokens)} out</span>
      ${cacheText}
      ${costText}
    `;
    chipsEl.appendChild(chip);
  });

  grandTotalEl.textContent = `${formatTokens(gt.total_tokens)} total · Est. ${formatCost(gt.total_cost)}`;

  const tableRows = stats.per_model
    .map(
      (m) => `
      <tr>
        <td style="font-weight: 500;">${escapeHtml(m.model_id)}</td>
        <td>${escapeHtml(resolveProviderDisplayName(m.provider_id, m.provider_name))}</td>
        <td>${m.prompt_tokens.toLocaleString()}</td>
        <td>${m.completion_tokens.toLocaleString()}</td>
        <td style="color: #34a853;">${m.cached_tokens.toLocaleString()}</td>
        <td>${m.cache_miss_tokens.toLocaleString()}</td>
        <td>${m.cache_hit_rate}%</td>
        <td style="font-weight: 600;">${formatCost(m.cost)}</td>
      </tr>
    `
    )
    .join("");

  detailsEl.innerHTML = `
    <table class="stats-table">
      <thead>
        <tr>
          <th>Model</th>
          <th>Provider</th>
          <th>In Tokens</th>
          <th>Out Tokens</th>
          <th>Cache Hits</th>
          <th>Cache Misses</th>
          <th>Hit Rate</th>
          <th>Cost</th>
        </tr>
      </thead>
      <tbody>
        ${tableRows}
        <tr style="border-top: 1px solid var(--border-subtle); font-weight: 600;">
          <td colspan="2">Est. Total</td>
          <td>${gt.prompt_tokens.toLocaleString()}</td>
          <td>${gt.completion_tokens.toLocaleString()}</td>
          <td style="color: #34a853;">${gt.cached_tokens.toLocaleString()}</td>
          <td>${gt.cache_miss_tokens.toLocaleString()}</td>
          <td>${gt.cache_hit_rate}%</td>
          <td>${formatCost(gt.total_cost)}</td>
        </tr>
      </tbody>
    </table>
    ${searchSummaryHtml}
  `;
  renderIcons(pane);
}
