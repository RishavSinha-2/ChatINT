/**
 * Sidebar conversation list, Conversation Settings modal, Export modal, and Import handlers.
 */

import { callApi, persistTabsState } from "./api.js";
import { showConfirmDialog, showNoticeDialog, showPromptDialog } from "./dialogs.js";
import {
  assignTabToPaneSlot,
  openConversationInNewTab,
  pendingStreamRenderTabs,
  renderActivePanes,
  renderTabs,
  revokeUnusedConvMediaUrls,
  switchActiveTab,
} from "./panes.js";
import {
  el,
  escapeHtml,
  getEffectiveAgentMode,
  normalizeAgentMode,
  refreshPaneHeaderLabels,
  renderIcons,
  resetTabStreamBuffers,
  sanitizeSplitTabIds,
  state,
  uiHooks,
} from "./state.js";

export const MAX_IMPORT_BYTES = 25 * 1024 * 1024;

export function renderConversationsList() {
  if (!el.conversationsList) return;
  el.conversationsList.innerHTML = "";
  const filter = el.convSearchInput ? el.convSearchInput.value.toLowerCase().trim() : "";

  state.conversations.forEach((conv) => {
    if (filter && !conv.title.toLowerCase().includes(filter)) return;

    const item = document.createElement("div");
    const isCurrent = state.tabs.some((t) => t.id === state.activeTabId && t.conversationId === conv.id);
    item.className = "conversation-item" + (isCurrent ? " active" : "");
    item.setAttribute("role", "button");
    item.tabIndex = 0;

    item.innerHTML = `
      <span class="conv-title">${escapeHtml(conv.title)}</span>
      <div class="conv-actions">
        <button class="conv-action-btn branch-conv-btn" title="Branch Chat">
          <i data-lucide="git-branch" style="width: 12px; height: 12px;"></i>
        </button>
        <button class="conv-action-btn edit-title-btn" title="Rename">
          <i data-lucide="pencil" style="width: 12px; height: 12px;"></i>
        </button>
        <button class="conv-action-btn delete-conv-btn" title="Delete">
          <i data-lucide="trash-2" style="width: 12px; height: 12px;"></i>
        </button>
      </div>
    `;

    item.onclick = async (e) => {
      if (e.target.closest(".branch-conv-btn")) {
        e.stopPropagation();
        const res = await callApi("duplicate_conversation", conv.id);
        if (res && res.conversation) {
          openConversationInNewTab(res.conversation, null, { inheritContext: true });
        } else {
          showNoticeDialog(res && res.error ? res.error : "Failed to branch conversation.");
        }
      } else if (e.target.closest(".edit-title-btn")) {
        e.stopPropagation();
        const prevTitle = conv.title;
        const newTitle = await showPromptDialog("Rename chat", conv.title);
        if (newTitle && newTitle.trim()) {
          const requestedTitle = newTitle.trim();
          const applyTitleLocally = (tVal) => {
            conv.title = tVal;
            state.tabs.forEach((t) => {
              if (t.conversationId === conv.id) t.title = tVal;
            });
            persistTabsState();
            renderConversationsList();
            renderTabs();
            refreshPaneHeaderLabels();
          };
          applyTitleLocally(requestedTitle);

          callApi("rename_conversation", conv.id, requestedTitle)
            .then((res) => {
              if (!res || res.error) {
                applyTitleLocally(prevTitle);
                showNoticeDialog((res && res.error) || "Failed to rename conversation.");
                return;
              }
              if (res.title && res.title !== requestedTitle) {
                applyTitleLocally(res.title);
              }
            })
            .catch((err) => {
              applyTitleLocally(prevTitle);
              showNoticeDialog(`Failed to rename conversation: ${err?.message || err}`);
            });
        }
      } else if (e.target.closest(".delete-conv-btn")) {
        e.stopPropagation();
        await deleteConversationById(conv.id, conv.title);
      } else {
        sanitizeSplitTabIds();
        const activeSlotIdx = state.splitTabIds.indexOf(state.activeTabId);
        const existingTabWithConv = state.tabs.find((t) => t.conversationId === conv.id);

        if (existingTabWithConv) {
          if (activeSlotIdx !== -1 && state.splitTabIds.length > 1) {
            assignTabToPaneSlot(activeSlotIdx, existingTabWithConv.id);
          } else {
            switchActiveTab(existingTabWithConv.id);
          }
        } else {
          const activeTab = state.tabs.find((t) => t.id === state.activeTabId);
          if (activeTab) {
            if (activeTab.isStreaming && activeTab.conversationId !== conv.id) {
              callApi("stop_streaming", activeTab.id, activeTab.activeStreamId || null).catch(() => {});
              activeTab.isStreaming = false;
            }
            if (
              activeTab.conversationId &&
              activeTab.conversationId !== conv.id &&
              !state.conversations.some((c) => c.id === activeTab.conversationId)
            ) {
              const oldConvId = activeTab.conversationId;
              const isDefaultDraftTitle = /^New Chat(?:\s*\(\d+\))?$/i.test((activeTab.title || "").trim());
              const hasConfiguredDraft =
                activeTab.hasUnansweredPrompt ||
                !isDefaultDraftTitle ||
                Boolean((activeTab.systemPrompt || "").trim()) ||
                Boolean((activeTab.workspaceDir || "").trim());
              if (!hasConfiguredDraft) {
                callApi("delete_conversation", oldConvId, true)
                  .then((delRes) => {
                    if (delRes && delRes.deleted) {
                      state.recentlyDeletedConvIds.add(oldConvId);
                    }
                  })
                  .catch(() => {});
              }
            }
            const prevConvId = activeTab.conversationId;
            pendingStreamRenderTabs.delete(activeTab.id);
            activeTab._streamGen = (activeTab._streamGen || 0) + 1;
            activeTab._pendingZeroAssistantOnAbort = false;
            activeTab.activeStreamId = null;
            activeTab.lastStreamError = null;
            activeTab.conversationId = conv.id;
            if (prevConvId && prevConvId !== conv.id) {
              revokeUnusedConvMediaUrls(prevConvId);
            }
            activeTab.title = conv.title;
            activeTab.systemPrompt = conv.system_prompt || "";
            activeTab.maxContextMessages = conv.max_context_messages || 30;
            activeTab.workspaceDir = conv.workspace_dir || "";
            activeTab.agentMode = normalizeAgentMode(
              conv.agent_mode,
              normalizeAgentMode(state.settings?.default_agent_mode, "manual")
            );
            activeTab._userSelectedAgentMode = true;
            activeTab.draftInput = "";
            activeTab.hasUnansweredPrompt = false;
            activeTab.pendingUserDraft = null;
            activeTab.tokenStats = null;
            activeTab.dbSizeBytes = Number(conv.db_size_bytes || 0);
            activeTab.quotaNotice = null;
            activeTab.quotaBannerDismissed = false;
            resetTabStreamBuffers(activeTab);
            persistTabsState();
            renderConversationsList();
            renderTabs();
            renderActivePanes();
          }
        }
      }
    };

    el.conversationsList.appendChild(item);
  });

  renderIcons(el.conversationsList);
}

export async function deleteConversationById(convId, convTitle = "this chat") {
  if (!convId) return false;
  const confirmed = await showConfirmDialog(`Delete chat "${convTitle}"?`);
  if (!confirmed) return false;

  // Track deleted ID so late `chat_named` / `start` events never resurrect this chat (`H5`)
  state.recentlyDeletedConvIds.add(convId);
  let delRes = null;
  try {
    delRes = await callApi("delete_conversation", convId, false);
  } catch (err) {
    state.recentlyDeletedConvIds.delete(convId);
    showNoticeDialog(`Failed to delete chat: ${err?.message || err}`);
    return false;
  }
  if (!delRes || delRes.error) {
    state.recentlyDeletedConvIds.delete(convId);
    showNoticeDialog((delRes && delRes.error) || "Failed to delete conversation.");
    return false;
  }
  state.conversations = state.conversations.filter((c) => c.id !== convId);

  let affectedOpenPane = false;
  state.tabs.forEach((t) => {
    if (t.conversationId === convId) {
      if (state.splitTabIds.includes(t.id)) {
        affectedOpenPane = true;
      }
      if (t.isStreaming) {
        callApi("stop_streaming", t.id, t.activeStreamId || null).catch(() => {});
        t.isStreaming = false;
      }
      pendingStreamRenderTabs.delete(t.id);
      t._streamGen = (t._streamGen || 0) + 1;
      t._pendingZeroAssistantOnAbort = false;
      t._userSelectedAgentMode = false;
      t.activeStreamId = null;
      t.lastStreamError = null;
      t.conversationId = null;
      t.title = "New Chat";
      t.systemPrompt = "";
      t.maxContextMessages = 30;
      t.workspaceDir = "";
      t.agentMode = normalizeAgentMode(state.settings?.default_agent_mode, "manual");
      t.draftInput = "";
      t.hasUnansweredPrompt = false;
      t.pendingUserDraft = null;
      t.tokenStats = null;
      t.dbSizeBytes = 0;
      t.quotaNotice = null;
      t.quotaBannerDismissed = false;
      resetTabStreamBuffers(t);
    }
  });
  revokeUnusedConvMediaUrls(convId);
  persistTabsState();
  renderConversationsList();
  renderTabs();
  if (affectedOpenPane) {
    renderActivePanes();
  } else {
    refreshPaneHeaderLabels();
  }
  return true;
}

export async function openConvSettingsModal(tabOrId) {
  const tab =
    typeof tabOrId === "string"
      ? (state.tabs.find((t) => t.id === tabOrId) || state.tabs.find((t) => t.conversationId === tabOrId))
      : tabOrId;
  if (!tab) return;

  const expectedTabId = tab.id;
  const expectedConvId = tab.conversationId;
  state.activeConvSettingsTabId = tab.id;

  let currentTitle = tab.title || "New Chat";
  let currentPrompt = tab.systemPrompt || "";
  let currentLimit = tab.maxContextMessages || 30;
  let currentWorkspace = tab.workspaceDir || "";
  let currentAgentMode = getEffectiveAgentMode(tab);

  if (tab.conversationId) {
    try {
      const conv = await callApi("get_conversation", tab.conversationId);
      if (
        state.activeConvSettingsTabId !== expectedTabId ||
        !state.tabs.some((t) => t.id === expectedTabId && t.conversationId === expectedConvId)
      ) {
        return;
      }
      if (conv && !conv.error) {
        currentTitle = conv.title || currentTitle;
        currentPrompt = conv.system_prompt !== undefined ? conv.system_prompt : currentPrompt;
        currentLimit = conv.max_context_messages || currentLimit;
        currentWorkspace = conv.workspace_dir !== undefined ? (conv.workspace_dir || "") : currentWorkspace;
        currentAgentMode = normalizeAgentMode(conv.agent_mode, currentAgentMode);
      }
    } catch (e) {
      console.warn("[openConvSettingsModal] Error fetching conv:", e);
    }
  }

  el.convTitleInput.value = currentTitle;
  el.convTitleInput.dataset.initialTitle = currentTitle;
  el.convSystemPromptInput.value = currentPrompt;
  el.convContextSlider.value = currentLimit;
  el.convContextLimitVal.textContent = currentLimit;

  const convWsInput = document.getElementById("conv-workspace-input");
  const convWsBrowseBtn = document.getElementById("conv-workspace-browse-btn");
  const convWsClearBtn = document.getElementById("conv-workspace-clear-btn");
  const convAgentModeSelect = document.getElementById("conv-agent-mode-select");
  if (convWsInput) {
    convWsInput.value = currentWorkspace;
    convWsInput.dataset.initialWorkspace = currentWorkspace;
  }
  if (convAgentModeSelect) convAgentModeSelect.value = currentAgentMode;
  if (convWsBrowseBtn) {
    convWsBrowseBtn.onclick = async () => {
      const res = await callApi("select_workspace_folder");
      if (res && res.error) {
        showNoticeDialog(res.error);
        return;
      }
      if (res && !res.cancelled && res.path && convWsInput) {
        convWsInput.value = res.path;
      }
    };
  }
  if (convWsClearBtn) {
    convWsClearBtn.onclick = () => {
      if (convWsInput) convWsInput.value = "";
    };
  }

  el.convContextSlider.oninput = () => {
    el.convContextLimitVal.textContent = el.convContextSlider.value;
  };

  el.convSettingsModal.classList.add("open");
  renderIcons(el.convSettingsModal);
  setTimeout(() => el.convTitleInput.focus(), 50);
}

let isSavingConvSettings = false;

export async function saveConvSettings() {
  if (isSavingConvSettings || !state.activeConvSettingsTabId) return;
  const tab = state.tabs.find((t) => t.id === state.activeConvSettingsTabId);
  if (!tab) return;

  isSavingConvSettings = true;
  const saveBtn = el.saveConvSettingsBtn || document.getElementById("save-conv-settings-btn");
  if (saveBtn) saveBtn.disabled = true;

  try {
    const newTitle = el.convTitleInput.value.trim() || "New Chat";
    const newPrompt = el.convSystemPromptInput.value.trim();
    const newLimit = parseInt(el.convContextSlider.value, 10) || 30;
    const convWsInput = document.getElementById("conv-workspace-input");
    const convAgentModeSelect = document.getElementById("conv-agent-mode-select");
    const newWorkspace = convWsInput ? convWsInput.value.trim() : (tab.workspaceDir || "");
    const newAgentMode = normalizeAgentMode(convAgentModeSelect ? convAgentModeSelect.value : "", "manual");

    if (tab.conversationId) {
      const initialWs = convWsInput ? (convWsInput.dataset.initialWorkspace ?? "") : "";
      const wsArg = convWsInput && newWorkspace === initialWs ? null : newWorkspace;
      const updRes = await callApi("update_conversation_settings", tab.conversationId, newPrompt, newLimit, wsArg, newAgentMode);
      if (updRes && updRes.error) {
        showNoticeDialog(updRes.error);
        return;
      }
      // Sync already-committed settings immediately so a subsequent rename error never desyncs UI vs DB
      tab.systemPrompt = newPrompt;
      tab.maxContextMessages = newLimit;
      tab.workspaceDir = newWorkspace;
      tab.agentMode = newAgentMode;
      tab._userSelectedAgentMode = true;
      if (convWsInput) convWsInput.dataset.initialWorkspace = newWorkspace;

      const conv = state.conversations.find((c) => c.id === tab.conversationId);
      if (conv) {
        conv.system_prompt = newPrompt;
        conv.max_context_messages = newLimit;
        conv.workspace_dir = newWorkspace;
        conv.agent_mode = newAgentMode;
      }
      state.tabs.forEach((otherTab) => {
        if (otherTab.conversationId === tab.conversationId) {
          otherTab.workspaceDir = newWorkspace;
          otherTab.agentMode = newAgentMode;
          otherTab._userSelectedAgentMode = true;
        }
      });

      const initialTitle = (el.convTitleInput.dataset.initialTitle ?? tab.title ?? "New Chat").trim() || "New Chat";
      let resolvedTitle = tab.title || initialTitle;
      if (newTitle !== initialTitle) {
        const renameRes = await callApi("rename_conversation", tab.conversationId, newTitle);
        if (renameRes && renameRes.error) {
          showNoticeDialog(renameRes.error);
          return;
        }
        resolvedTitle = (renameRes && renameRes.title) || newTitle;
      }
      tab.title = resolvedTitle;
      if (conv) {
        conv.title = resolvedTitle;
      }
    } else {
      const conv = await callApi("create_conversation", newTitle, newPrompt, newLimit, newWorkspace, newAgentMode);
      if (conv && conv.error) {
        showNoticeDialog(conv.error);
        return;
      }
      tab.title = newTitle;
      tab.systemPrompt = newPrompt;
      tab.maxContextMessages = newLimit;
      tab.workspaceDir = newWorkspace;
      tab.agentMode = newAgentMode;
      tab._userSelectedAgentMode = true;
      if (conv && conv.id) {
        tab.conversationId = conv.id;
        if (conv.title) tab.title = conv.title;
      }
    }

    persistTabsState();
    el.convSettingsModal.classList.remove("open");
    renderConversationsList();
    renderTabs();
    refreshPaneHeaderLabels();
    uiHooks.syncAllPaneAgentControls?.();
  } finally {
    isSavingConvSettings = false;
    if (saveBtn) saveBtn.disabled = false;
  }
}

export function openExportModal(convId) {
  state.activeExportConvId = convId;
  el.exportModal.classList.add("open");
  renderIcons(el.exportModal);
  setTimeout(() => el.exportMarkdownBtn?.focus(), 30);
}

export async function downloadExport(format) {
  if (!state.activeExportConvId) return;
  const convId = state.activeExportConvId;
  el.exportModal.classList.remove("open");

  const res = await callApi("export_conversation", convId, format);
  if (!res) return;
  if (res.cancelled) return;
  if (res.error) {
    showNoticeDialog(res.error);
    return;
  }
  if (res.saved) {
    return;
  }
  if (res.content) {
    const ext = format === "json" ? "json" : "md";
    const defaultName = res.filename || `conversation_${convId.slice(0, 8)}.${ext}`;
    if (window.showSaveFilePicker) {
      try {
        const handle = await window.showSaveFilePicker({
          suggestedName: defaultName,
          types: [
            {
              description: format === "json" ? "JSON File" : "Markdown File",
              accept: format === "json" ? { "application/json": [".json"] } : { "text/markdown": [".md"] },
            },
          ],
        });
        const writable = await handle.createWritable();
        await writable.write(res.content);
        await writable.close();
        return;
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }
    const blob = new Blob([res.content], { type: format === "json" ? "application/json" : "text/markdown" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = defaultName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    // Defer revoking blob URL so WebView2 finishes initiating the download (`NEW-L1`)
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }
}

export async function openUploadChat() {
  const res = await callApi("open_import_chat_dialog");
  if (res && res.cancelled) {
    return;
  }
  if (res && res.fallback) {
    if (el.uploadChatFileInput) el.uploadChatFileInput.click();
    return;
  }
  if (res && res.conversation) {
    handleImportedConversation(res.conversation);
  } else if (res && res.error) {
    showNoticeDialog(res.error);
  }
}

export function handleImportedConversation(newConv) {
  openConversationInNewTab(newConv, null, { inheritContext: false });
}
