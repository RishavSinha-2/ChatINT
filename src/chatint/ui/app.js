/**
 * ChatInt - Minimalist Multi-Tab Multi-Provider Desktop Client
 * Native ES Module Entrypoint (`R1`, `C1`, `C3`, `L3`, `NEW-L2`).
 */

import {
  callApi,
  callApiEnvelope,
  flushTabsState,
  isPageUnloadingState,
  isTabsStateDirty,
  persistTabsState,
  setPageUnloading,
  waitForPyWebView,
} from "./js/api.js";
import {
  applyTheme,
  copyText,
  setupModalFocusManagement,
  showNoticeDialog,
  toggleTheme,
  trapFocusInTopModal,
} from "./js/dialogs.js";
import {
  _isSafeUrl,
  _isTrustedAutoLoadImageUrl,
  _sanitizeCssStyle,
  renderMarkdownWithEnhancements,
  sanitizeMarkdownDom,
} from "./js/markdown.js";
import {
  addSplitPane,
  branchActiveTabToSplitPane,
  closeTab,
  createNewTab,
  disconnectPaneResizeObservers,
  refreshAllPaneQuotaBanners,
  renderActivePanes,
  renderAllTabsPopover,
  renderTabs,
  syncAllPaneAgentControls,
  updateLiveApprovalCard,
  updateLiveToolTimeline,
  updatePaneQuotaBanner,
  updatePaneScrollBottomBtn,
} from "./js/panes.js";
import {
  closeModelConfigModal,
  closeSettingsModal,
  openSettingsModal,
  refreshProviderAccessibility,
  renderSettingsContent,
  saveActiveProviderInputs,
  saveGeneralTabInputs,
  saveSettingsFromModal,
  saveWebSearchTabInputs,
  updateMasterTabsUI,
} from "./js/settings.js";
import {
  MAX_IMPORT_BYTES,
  deleteConversationById,
  downloadExport,
  handleImportedConversation,
  openConvSettingsModal,
  openExportModal,
  openUploadChat,
  renderConversationsList,
  saveConvSettings,
} from "./js/sidebar.js";
import {
  createTabObject,
  el,
  normalizeWebSearchModelsClient,
  renderIcons,
  state,
  uiHooks,
} from "./js/state.js";
import { onStreamEvent } from "./js/streaming.js";

let isPollingEvents = false;
let eventPollTimer = null;

function isAppActivelyBusy() {
  if (state.tabs.some((t) => t.isStreaming || Boolean(t.pendingApproval))) return true;
  if (state.providers.some((p) => p.sync_status === "checking")) return true;
  return false;
}

export function scheduleNextEventPoll(delayMs = null) {
  if (isPageUnloadingState()) return;
  if (eventPollTimer) {
    clearTimeout(eventPollTimer);
    eventPollTimer = null;
  }
  const idleDelay = document.hidden ? 5000 : 1500;
  const nextDelay = typeof delayMs === "number" ? delayMs : (isAppActivelyBusy() ? 35 : idleDelay);
  eventPollTimer = setTimeout(pollPendingEventsOnce, nextDelay);
}

async function pollPendingEventsOnce() {
  eventPollTimer = null;
  if (isPollingEvents || isPageUnloadingState()) {
    scheduleNextEventPoll();
    return;
  }
  isPollingEvents = true;
  let receivedEvents = 0;
  try {
    const events = await callApi("get_pending_events");
    if (isPageUnloadingState()) return;
    if (Array.isArray(events) && events.length > 0) {
      receivedEvents = events.length;
      for (const ev of events) {
        if (window.ChatIntUI && window.ChatIntUI.onStreamEvent) {
          try {
            window.ChatIntUI.onStreamEvent(ev);
          } catch (evErr) {
            console.error("[pollPendingEventsOnce] Event error:", evErr);
          }
        }
      }
    }
  } catch (err) {
    // Throttled or window closing
  } finally {
    isPollingEvents = false;
    scheduleNextEventPoll(receivedEvents > 0 && !isAppActivelyBusy() ? 250 : null);
  }
}

function startEventPolling() {
  scheduleNextEventPoll(35);
}

// Register cross-module hooks
uiHooks.scheduleNextEventPoll = scheduleNextEventPoll;
uiHooks.renderConversationsList = renderConversationsList;
uiHooks.openConvSettingsModal = openConvSettingsModal;
uiHooks.openExportModal = openExportModal;
uiHooks.openSettingsModal = openSettingsModal;
uiHooks.deleteConversationFromUI = deleteConversationById;
uiHooks.saveGeneralTabInputs = saveGeneralTabInputs;
uiHooks.saveActiveProviderInputs = saveActiveProviderInputs;
uiHooks.renderSettingsContent = renderSettingsContent;
uiHooks.refreshProviderAccessibility = refreshProviderAccessibility;
uiHooks.syncAllPaneAgentControls = syncAllPaneAgentControls;
uiHooks.updatePaneQuotaBanner = updatePaneQuotaBanner;
uiHooks.refreshPaneQuotaBanners = refreshAllPaneQuotaBanners;
uiHooks.updatePaneScrollBottomBtn = updatePaneScrollBottomBtn;
uiHooks.updateLiveToolTimeline = updateLiveToolTimeline;
uiHooks.updateLiveApprovalCard = updateLiveApprovalCard;

window.ChatIntUI = { onStreamEvent };
window.ChatInt = {
  state,
  el,
  callApi,
  callApiEnvelope,
  flushTabsState,
  persistTabsState,
  isTabsStateDirty,
  onStreamEvent,
  renderMarkdownWithEnhancements,
  sanitizeMarkdownDom,
  _isSafeUrl,
  _isTrustedAutoLoadImageUrl,
  _sanitizeCssStyle,
  createNewTab,
  closeTab,
  renderActivePanes,
  renderTabs,
  renderConversationsList,
};

async function bootstrapData() {
  try {
    const data = await callApi("get_initial_data");
    if (!data || data.error) return;

    state.providers = data.providers || [];
    state.settings = { ...state.settings, ...(data.settings || {}) };
    state.conversations = data.conversations || [];
    if (Array.isArray(data.web_search_models)) {
      state.webSearchModels = normalizeWebSearchModelsClient(data.web_search_models);
    }

    applyTheme(state.settings.theme || "dark");

    if (state.providers.length > 0) {
      state.activeProviderId = state.providers[0].id;
    }

    // Restore tabs state while deduplicating `conversationId` across tabs (`NEW-L2`)
    const savedTabs = data.tabs_state;
    if (savedTabs && Array.isArray(savedTabs.tabs) && savedTabs.tabs.length > 0) {
      const seenConvIds = new Set();
      const restoredTabs = [];
      for (const rawTab of savedTabs.tabs) {
        const candidate = createTabObject(rawTab);
        if (candidate.conversationId) {
          if (seenConvIds.has(candidate.conversationId)) {
            continue;
          }
          seenConvIds.add(candidate.conversationId);
        }
        restoredTabs.push(candidate);
      }
      if (restoredTabs.length === 0) {
        restoredTabs.push(createTabObject());
      }
      state.tabs = restoredTabs;
      const validTabIds = new Set(state.tabs.map((t) => t.id));
      state.activeTabId = validTabIds.has(savedTabs.activeTabId) ? savedTabs.activeTabId : state.tabs[0].id;
      const seenSplitIds = new Set();
      const validSplitIds = Array.isArray(savedTabs.splitTabIds)
        ? savedTabs.splitTabIds
            .filter((id) => {
              if (!validTabIds.has(id) || seenSplitIds.has(id)) return false;
              seenSplitIds.add(id);
              return true;
            })
            .slice(0, 5)
        : [];
      state.splitTabIds = validSplitIds.length > 0 ? validSplitIds : [state.activeTabId];
      if (!state.splitTabIds.includes(state.activeTabId)) {
        state.activeTabId = state.splitTabIds[0];
      }
    } else {
      const initialTab = createTabObject();
      state.tabs = [initialTab];
      state.activeTabId = initialTab.id;
      state.splitTabIds = [initialTab.id];
      persistTabsState();
    }

    renderConversationsList();
    renderTabs();
    renderActivePanes();
    renderIcons(document);
  } catch (e) {
    console.error("[Bootstrap Error]", e);
  }
}

function handleMarkdownLinkNavigation(e) {
  const mdLink = e.target && e.target.closest
    ? e.target.closest(".assistant-markdown-content a[href], .user-bubble a[href]")
    : null;
  if (!mdLink) return false;

  const href = (mdLink.getAttribute("href") || "").trim();
  if (/^(?:https?:\/\/|mailto:)/i.test(href)) {
    e.preventDefault();
    callApi("open_external_url", href).catch(() => {});
  } else if (href.startsWith("#")) {
    // Allow normal left-click anchor jump, but block middle-click new-window navigation
    if (e.type === "auxclick") {
      e.preventDefault();
    }
  } else {
    e.preventDefault();
  }
  return true;
}

function importFileFromInput(file) {
  if (!file) return;
  if (file.size > MAX_IMPORT_BYTES) {
    if (el.uploadChatFileInput) el.uploadChatFileInput.value = "";
    showNoticeDialog("Import file exceeds the 25 MB size limit.");
    return;
  }
  const reader = new FileReader();
  reader.onerror = () => {
    if (el.uploadChatFileInput) el.uploadChatFileInput.value = "";
    showNoticeDialog("Failed to read the selected import file.");
  };
  reader.onload = async (event) => {
    try {
      const content = event.target?.result;
      const res = await callApi("import_conversation_content", content, file.name);
      if (res && res.conversation) {
        handleImportedConversation(res.conversation);
      } else if (res && res.error) {
        showNoticeDialog(res.error);
      }
    } catch (err) {
      showNoticeDialog(`Failed to import conversation: ${err?.message || err}`);
    } finally {
      if (el.uploadChatFileInput) el.uploadChatFileInput.value = "";
    }
  };
  reader.readAsText(file);
}

function setupEventListeners() {
  // Prevent top-level drag-and-drop navigation in WebView2 (`C1` bullet 4, `REF-L1`)
  window.addEventListener("dragover", (e) => {
    const isTextInput = Boolean(e.target && (e.target.tagName === "TEXTAREA" || e.target.tagName === "INPUT"));
    const isDraggingFiles = Boolean(e.dataTransfer && e.dataTransfer.types && Array.from(e.dataTransfer.types).includes("Files"));
    if (isTextInput && !isDraggingFiles) return;
    e.preventDefault();
    if (e.dataTransfer) {
      const targetInSidebar = Boolean(e.target && e.target.closest && e.target.closest("#sidebar"));
      e.dataTransfer.dropEffect = targetInSidebar ? "copy" : "none";
    }
  });

  window.addEventListener("drop", (e) => {
    const isTextInput = Boolean(e.target && (e.target.tagName === "TEXTAREA" || e.target.tagName === "INPUT"));
    const isDraggingFiles = Boolean(e.dataTransfer && e.dataTransfer.types && Array.from(e.dataTransfer.types).includes("Files"));
    if (isTextInput && !isDraggingFiles) return;
    e.preventDefault();
    const targetInSidebar = Boolean(e.target && e.target.closest && e.target.closest("#sidebar"));
    if (!targetInSidebar || document.querySelector(".modal-overlay.open")) return;
    const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (file && /\.(?:json|md|markdown)$/i.test(file.name || "")) {
      importFileFromInput(file);
    }
  });

  window.addEventListener("beforeunload", () => {
    setPageUnloading(true);
    disconnectPaneResizeObservers(el.panesContainer);
    flushTabsState();
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !isPageUnloadingState()) {
      scheduleNextEventPoll(20);
    }
  });

  if (el.sidebarCollapseBtn) {
    el.sidebarCollapseBtn.onclick = () => {
      el.sidebar.classList.add("collapsed");
      el.sidebarExpandBtn.style.display = "flex";
    };
  }
  if (el.sidebarExpandBtn) {
    el.sidebarExpandBtn.onclick = () => {
      el.sidebar.classList.remove("collapsed");
      el.sidebarExpandBtn.style.display = "none";
    };
  }

  if (el.newChatBtn) el.newChatBtn.onclick = () => createNewTab();
  const syncSearchClearVisibility = () => {
    if (el.convSearchClearBtn && el.convSearchInput) {
      el.convSearchClearBtn.style.display = el.convSearchInput.value ? "inline-flex" : "none";
    }
  };
  if (el.convSearchInput) {
    el.convSearchInput.oninput = () => {
      syncSearchClearVisibility();
      renderConversationsList();
    };
    el.convSearchInput.onkeydown = (e) => {
      if (e.key === "Escape" && el.convSearchInput.value) {
        e.preventDefault();
        e.stopPropagation();
        el.convSearchInput.value = "";
        syncSearchClearVisibility();
        renderConversationsList();
      }
    };
  }
  if (el.convSearchClearBtn) {
    el.convSearchClearBtn.onclick = () => {
      if (!el.convSearchInput) return;
      el.convSearchInput.value = "";
      syncSearchClearVisibility();
      renderConversationsList();
      el.convSearchInput.focus();
    };
  }
  if (el.uploadChatBtn) el.uploadChatBtn.onclick = openUploadChat;
  if (el.uploadChatFileInput) {
    el.uploadChatFileInput.onchange = (e) => {
      const file = e.target.files && e.target.files[0];
      importFileFromInput(file);
    };
  }
  if (el.themeToggleBtn) el.themeToggleBtn.onclick = toggleTheme;
  if (el.globalSettingsBtn) el.globalSettingsBtn.onclick = openSettingsModal;

  if (el.newTabBtn) el.newTabBtn.onclick = () => createNewTab();
  if (el.allTabsMenuBtn && el.allTabsPopover) {
    el.allTabsMenuBtn.onclick = (e) => {
      e.stopPropagation();
      const isOpen = el.allTabsPopover.classList.toggle("open");
      if (isOpen) {
        renderAllTabsPopover();
      }
    };
  }
  if (el.splitViewBtn) el.splitViewBtn.onclick = addSplitPane;

  if (el.cancelModelConfigBtn) {
    el.cancelModelConfigBtn.onclick = () => closeModelConfigModal(false);
  }
  if (el.saveModelConfigBtn) {
    el.saveModelConfigBtn.onclick = () => closeModelConfigModal(true);
  }

  // Delegated click listeners: popover close, code copy, thinking accordion, click-to-load external images, & external links
  document.addEventListener("click", (e) => {
    if (el.allTabsPopover && el.allTabsPopover.classList.contains("open")) {
      if (!e.target.closest("#all-tabs-dropdown-wrapper")) {
        el.allTabsPopover.classList.remove("open");
      }
    }

    const copyCodeBtn = e.target.closest(".copy-code-btn");
    if (copyCodeBtn) {
      const wrapper = copyCodeBtn.closest(".code-block-wrapper");
      if (wrapper) {
        const codeEl = wrapper.querySelector("code") || wrapper.querySelector("pre");
        if (codeEl) {
          copyText(codeEl.textContent || codeEl.innerText, copyCodeBtn);
          return;
        }
      }
    }

    const thinkHdr = e.target.closest(".thinking-accordion-header");
    if (thinkHdr) {
      const acc = thinkHdr.closest(".thinking-accordion");
      if (acc) {
        acc.classList.toggle("collapsed");
        acc.dataset.userToggled = "1";
        return;
      }
    }

    const timelineHdr = e.target.closest(".tool-timeline-header");
    if (timelineHdr) {
      const acc = timelineHdr.closest(".tool-timeline-accordion");
      if (acc) {
        acc.classList.toggle("collapsed");
        acc.dataset.userToggled = "1";
        return;
      }
    }

    const blockedImgBtn = e.target.closest(".blocked-external-image");
    if (blockedImgBtn) {
      e.preventDefault();
      e.stopPropagation();
      const rawSrc = (blockedImgBtn.getAttribute("data-external-src") || "").trim();
      const rawAlt = blockedImgBtn.getAttribute("data-external-alt") || "";
      if (_isSafeUrl(rawSrc, false)) {
        const img = document.createElement("img");
        img.setAttribute("src", rawSrc);
        if (rawAlt) img.setAttribute("alt", rawAlt);
        img.setAttribute("referrerpolicy", "no-referrer");
        img.setAttribute("loading", "lazy");
        blockedImgBtn.replaceWith(img);
      }
      return;
    }

    handleMarkdownLinkNavigation(e);
  });

  document.addEventListener("keydown", (e) => {
    if (e.isComposing || (e.key !== "Enter" && e.key !== " ")) return;
    const t = e.target;
    if (!(t instanceof HTMLElement)) return;
    const headerTrigger = t.closest(".thinking-accordion-header, .tool-timeline-header, .token-stats-summary");
    if (headerTrigger && t === headerTrigger) {
      e.preventDefault();
      headerTrigger.click();
      return;
    }
    const rowTrigger = t.closest(".conversation-item, .tab-item, .all-tabs-popover-item");
    if (rowTrigger && t === rowTrigger) {
      e.preventDefault();
      rowTrigger.click();
    }
  });

  // Intercept middle-click (`auxclick`) on links so WebView2 never navigates or opens raw local windows (`C1`)
  document.addEventListener("auxclick", (e) => {
    if (e.button === 1) {
      handleMarkdownLinkNavigation(e);
    }
  });

  // Master Settings Tabs
  const switchMasterSettingsTab = (targetTab) => {
    const curMaster = state.settingsBuffer ? state.settingsBuffer.masterSettingsTab : state.masterSettingsTab;
    if (curMaster === targetTab) return;
    saveGeneralTabInputs();
    saveWebSearchTabInputs();
    saveActiveProviderInputs();
    if (state.settingsBuffer) state.settingsBuffer.masterSettingsTab = targetTab;
    state.masterSettingsTab = targetTab;
    updateMasterTabsUI();
    renderSettingsContent();
  };
  if (el.masterTabGeneral) el.masterTabGeneral.onclick = () => switchMasterSettingsTab("general");
  if (el.masterTabProviders) el.masterTabProviders.onclick = () => switchMasterSettingsTab("providers");
  if (el.masterTabWebSearch) el.masterTabWebSearch.onclick = () => switchMasterSettingsTab("websearch");

  if (el.saveSettingsBtn) el.saveSettingsBtn.onclick = saveSettingsFromModal;
  document.querySelectorAll(".close-modal-btn").forEach((btn) => {
    btn.onclick = () => closeSettingsModal(false);
  });
  if (el.settingsModal) {
    el.settingsModal.onclick = (e) => {
      if (e.target === el.settingsModal) {
        closeSettingsModal(false);
      }
    };
  }

  if (el.saveConvSettingsBtn) el.saveConvSettingsBtn.onclick = saveConvSettings;
  document.querySelectorAll(".close-conv-settings-btn").forEach((btn) => {
    btn.onclick = () => el.convSettingsModal.classList.remove("open");
  });
  if (el.convSettingsModal) {
    el.convSettingsModal.onclick = (e) => {
      if (e.target === el.convSettingsModal) el.convSettingsModal.classList.remove("open");
    };
  }

  if (el.exportMarkdownBtn) el.exportMarkdownBtn.onclick = () => downloadExport("markdown");
  if (el.exportJsonBtn) el.exportJsonBtn.onclick = () => downloadExport("json");
  document.querySelectorAll(".close-export-modal-btn").forEach((btn) => {
    btn.onclick = () => el.exportModal.classList.remove("open");
  });
  if (el.exportModal) {
    el.exportModal.onclick = (e) => {
      if (e.target === el.exportModal) el.exportModal.classList.remove("open");
    };
  }

  if (el.modelConfigModal) {
    el.modelConfigModal.onclick = (e) => {
      if (e.target === el.modelConfigModal) closeModelConfigModal(false);
    };
  }
  if (el.appDialogModal) {
    el.appDialogModal.onclick = (e) => {
      if (e.target !== el.appDialogModal) return;
      if (el.appDialogCancelBtn && el.appDialogCancelBtn.style.display !== "none") {
        el.appDialogCancelBtn.click();
      } else if (el.appDialogOkBtn) {
        el.appDialogOkBtn.click();
      }
    };
  }

  // Track, initialize, and restore focus across all modal overlays (including nested modals)
  setupModalFocusManagement();

  // Global Keyboard Shortcuts (`NEW-L2`) & Modal Focus Trapping
  window.addEventListener("keydown", (e) => {
    if (e.isComposing) return;

    if (e.key === "Tab" && trapFocusInTopModal(e)) {
      return;
    }

    if (e.key === "Escape") {
      // Do NOT close modals when Escape was pressed on a `<select>` dropdown
      if (e.target && e.target.tagName === "SELECT") {
        return;
      }
      // Cancel active inline user-message edit first if focused inside `.user-bubble.editing`
      const editBubble = e.target && e.target.closest ? e.target.closest(".user-bubble.editing") : null;
      if (editBubble && typeof editBubble._cancelInlineEdit === "function") {
        e.preventDefault();
        editBubble._cancelInlineEdit();
        return;
      }
      if (el.appDialogModal && el.appDialogModal.classList.contains("open")) {
        el.appDialogCancelBtn.click();
        return;
      }
      if (el.modelConfigModal && el.modelConfigModal.classList.contains("open")) {
        closeModelConfigModal(false);
        return;
      }
      if (el.exportModal && el.exportModal.classList.contains("open")) {
        el.exportModal.classList.remove("open");
        return;
      }
      if (el.settingsModal && el.settingsModal.classList.contains("open")) {
        closeSettingsModal(false);
        return;
      }
      if (el.convSettingsModal && el.convSettingsModal.classList.contains("open")) {
        el.convSettingsModal.classList.remove("open");
        return;
      }
      if (el.allTabsPopover && el.allTabsPopover.classList.contains("open")) {
        el.allTabsPopover.classList.remove("open");
        el.allTabsMenuBtn?.focus();
        return;
      }
      const activeTab = state.tabs.find((t) => t.id === state.activeTabId);
      if (activeTab && activeTab.isStreaming) {
        e.preventDefault();
        callApi("stop_streaming", activeTab.id, activeTab.activeStreamId || null).catch(() => {});
      }
    } else if (!document.querySelector(".modal-overlay.open") && !e.altKey) {
      const keyLower = String(e.key || "").toLowerCase();
      if (e.ctrlKey && e.shiftKey && (e.key === "=" || e.key === "+" || e.code === "Equal")) {
        e.preventDefault();
        branchActiveTabToSplitPane();
      } else if (e.ctrlKey && !e.shiftKey && keyLower === "t") {
        e.preventDefault();
        createNewTab();
      } else if (e.ctrlKey && !e.shiftKey && keyLower === "w") {
        e.preventDefault();
        if (state.activeTabId) closeTab(state.activeTabId);
      } else if (e.ctrlKey && !e.shiftKey && e.key === "\\") {
        e.preventDefault();
        addSplitPane();
      } else if (e.ctrlKey && !e.shiftKey && e.key === ",") {
        e.preventDefault();
        openSettingsModal();
      }
    }
  });
}

async function initApp() {
  renderIcons(document);
  setupEventListeners();
  await waitForPyWebView();
  await bootstrapData();
  startEventPolling();
}

initApp();
