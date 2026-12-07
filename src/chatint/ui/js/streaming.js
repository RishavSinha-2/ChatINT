/**
 * Real-time backend stream & provider-sync event dispatcher (`H1`, `H5`, `NEW-H1`, `NEW-H2`, `NEW-M2`, `NEW-M5`).
 */

import { persistTabsState } from "./api.js";
import {
  appendLiveMediaItem,
  appendStreamErrorBanner,
  applyLiveStreamRender,
  clearWelcomeAndStaleBanners,
  createLiveStreamingRow,
  createMessageElement,
  pendingStreamRenderTabs,
  renderTabs,
  renderTokenStats,
  renderToolStatusBanner,
  scheduleStreamRender,
  syncAllPaneModelDropdowns,
} from "./panes.js";
import { renderConversationsList } from "./sidebar.js";
import {
  el,
  forEachOpenPane,
  normalizeAgentMode,
  normalizeWebSearchModelsClient,
  refreshPaneHeaderLabels,
  renderIcons,
  resetTabStreamBuffers,
  state,
  uiHooks,
} from "./state.js";

function isPaneNearBottom(messagesContainer, threshold = 120) {
  if (!messagesContainer) return true;
  return messagesContainer.scrollHeight - messagesContainer.scrollTop - messagesContainer.clientHeight < threshold;
}

export function onStreamEvent(event) {
  if (!event || !event.type) return;

  if (event.type === "provider_models_updated") {
    const updated = event.provider;
    if (!updated) return;
    const isSettingsOpen = Boolean(el.settingsModal && el.settingsModal.classList.contains("open") && state.settingsBuffer);
    if (isSettingsOpen) {
      if (uiHooks.saveGeneralTabInputs) uiHooks.saveGeneralTabInputs();
      if (uiHooks.saveActiveProviderInputs) uiHooks.saveActiveProviderInputs();
    }

    const idx = state.providers.findIndex((p) => p.id === updated.id);
    if (idx !== -1) {
      const currentProv = state.providers[idx];
      for (const k of Object.keys(currentProv)) {
        if (!(k in updated)) delete currentProv[k];
      }
      Object.assign(currentProv, updated);
    } else {
      state.providers.push(updated);
    }

    if (updated.id === "gemini" && Array.isArray(updated.web_search_models)) {
      state.webSearchModels = normalizeWebSearchModelsClient(updated.web_search_models);
    }

    syncAllPaneModelDropdowns();

    // Update Settings buffer ONLY if the user has NOT made uncommitted key/URL edits on that provider (`NEW-M5`)
    if (isSettingsOpen && state.settingsBuffer) {
      const bufProv = state.settingsBuffer.providers.find((p) => p.id === updated.id);
      if (bufProv && !bufProv._keyEdited && !bufProv._urlEdited) {
        bufProv.has_api_key = Boolean(updated.has_api_key);
        bufProv._saved_has_api_key = Boolean(updated.has_api_key);
        bufProv.api_key_mask = updated.api_key_mask || "";
        bufProv.sync_status = updated.sync_status || "";
        bufProv.sync_error = updated.sync_error || "";
        if (Array.isArray(updated.fetched_model_ids)) {
          bufProv.fetched_model_ids = updated.fetched_model_ids;
        }
        if (uiHooks.refreshProviderAccessibility) {
          uiHooks.refreshProviderAccessibility(bufProv);
        }
      }

      const isModelModalOpen = Boolean(el.modelConfigModal && el.modelConfigModal.classList.contains("open"));
      const activeEl = document.activeElement;
      const isInteractingInModal =
        activeEl &&
        el.settingsModal.contains(activeEl) &&
        (activeEl.tagName === "INPUT" || activeEl.tagName === "TEXTAREA" || activeEl.tagName === "SELECT");
      const draftModelInput = document.getElementById("new-model-id-input") || document.getElementById("ws-new-model-id-input");
      const hasDraftModelId = Boolean(draftModelInput && draftModelInput.value && draftModelInput.value.trim());

      if (!isModelModalOpen && !isInteractingInModal && !hasDraftModelId) {
        if (uiHooks.renderSettingsContent) uiHooks.renderSettingsContent();
      }
    }
    return;
  }

  if (event.type === "chat_named") {
    // Ignore late `chat_named` events for deleted conversations so they never resurrect in the sidebar (`H5`)
    if (event.conversation_id && state.recentlyDeletedConvIds.has(event.conversation_id)) {
      return;
    }

    let conv = state.conversations.find((c) => c.id === event.conversation_id);
    const matchingTab = state.tabs.find((t) => t.id === event.tab_id);
    if (conv) {
      conv.title = event.title;
      conv.updated_at = Date.now() / 1000;
    } else if (event.conversation_id) {
      state.conversations.unshift({
        id: event.conversation_id,
        title: event.title,
        system_prompt: matchingTab ? (matchingTab.systemPrompt || "") : "",
        max_context_messages: matchingTab ? (matchingTab.maxContextMessages || 30) : 30,
        updated_at: Date.now() / 1000,
      });
    }

    if (matchingTab && (!matchingTab.conversationId || matchingTab.conversationId === event.conversation_id)) {
      matchingTab.title = event.title;
      matchingTab.conversationId = event.conversation_id;
      matchingTab.hasUnansweredPrompt = false;
      matchingTab.pendingUserDraft = null;
      if (event.token_stats) {
        matchingTab.tokenStats = event.token_stats;
      }
      const matchingPane = el.panesContainer
        ? el.panesContainer.querySelector(`.chat-pane[data-tab-id="${matchingTab.id}"]`)
        : null;
      if (event.token_stats && matchingPane) {
        renderTokenStats(matchingPane, matchingTab.id, event.token_stats);
      }
    }

    persistTabsState();
    renderConversationsList();
    renderTabs();
    refreshPaneHeaderLabels();
    return;
  }

  if (event.type === "token_stats_updated") {
    if (event.token_stats) {
      if (event.conversation_id && typeof event.db_size_bytes === "number") {
        const storedConv = state.conversations.find((c) => c.id === event.conversation_id);
        if (storedConv) storedConv.db_size_bytes = event.db_size_bytes;
      }
      for (const matchingTab of state.tabs) {
        if (event.conversation_id && matchingTab.conversationId !== event.conversation_id) continue;
        matchingTab.tokenStats = event.token_stats;
        if (typeof event.db_size_bytes === "number") {
          matchingTab.dbSizeBytes = event.db_size_bytes;
        }
        const matchingPane = el.panesContainer
          ? el.panesContainer.querySelector(`.chat-pane[data-tab-id="${matchingTab.id}"]`)
          : null;
        if (matchingPane) {
          renderTokenStats(matchingPane, matchingTab.id, event.token_stats);
          uiHooks.updatePaneQuotaBanner?.(matchingPane, matchingTab);
        }
      }
    }
    if (event.message && event.conversation_id) {
      const targetTab =
        state.tabs.find(
          (t) => t.id === event.tab_id && (!t.conversationId || t.conversationId === event.conversation_id)
        ) || state.tabs.find((t) => t.conversationId === event.conversation_id);
      if (targetTab) {
        targetTab.hasUnansweredPrompt = false;
        if (!state.recentlyDeletedConvIds.has(event.conversation_id) &&
            !state.conversations.some((c) => c.id === event.conversation_id)) {
          state.conversations.unshift({
            id: event.conversation_id,
            title: targetTab.title || "New Chat",
            system_prompt: targetTab.systemPrompt || "",
            max_context_messages: targetTab.maxContextMessages || 30,
            updated_at: Date.now() / 1000,
            db_size_bytes: Number(targetTab.dbSizeBytes || 0),
          });
          renderConversationsList();
        }
        const targetPane = el.panesContainer
          ? el.panesContainer.querySelector(`.chat-pane[data-tab-id="${targetTab.id}"]`)
          : null;
        const targetMsgs = targetPane ? targetPane.querySelector(`#messages-${targetTab.id}`) : null;
        if (targetMsgs && targetMsgs.querySelector(`#live-msg-${targetTab.id}`)) {
          if (!event.stream_id || !targetTab.activeStreamId || event.stream_id === targetTab.activeStreamId) {
            targetTab._pendingErrorMessage = event.message;
          }
        } else if (targetMsgs && event.stream_id) {
          const partialRow = targetMsgs.querySelector(
            `.message-row.assistant-message-row[data-stream-id="${event.stream_id}"]:not([data-msg-id])`
          );
          if (partialRow) {
            const existingBanner = partialRow.querySelector(".stream-error-banner");
            const upgradedEl = createMessageElement(targetTab, event.message, targetPane);
            upgradedEl.dataset.streamId = event.stream_id;
            if (existingBanner) upgradedEl.appendChild(existingBanner);
            partialRow.replaceWith(upgradedEl);
            renderIcons(upgradedEl);
          }
        }
      }
    }
    return;
  }

  const tab = state.tabs.find((t) => t.id === event.tab_id);
  if (!tab) return;
  if (event.conversation_id && state.recentlyDeletedConvIds.has(event.conversation_id)) {
    return;
  }

  if (event.stream_id && tab.activeStreamId && event.stream_id !== tab.activeStreamId) {
    return;
  }
  if (event.type !== "start" && event.stream_id && !tab.activeStreamId) {
    return;
  }
  if (event.conversation_id && tab.conversationId && event.conversation_id !== tab.conversationId) {
    return;
  }

  const pane = el.panesContainer ? el.panesContainer.querySelector(`.chat-pane[data-tab-id="${tab.id}"]`) : null;
  const messagesContainer = pane ? pane.querySelector(`#messages-${tab.id}`) : null;

  if (event.type === "start") {
    tab._streamGen = (tab._streamGen || 0) + 1;
    if (event.conversation_id && !tab.conversationId) {
      tab.conversationId = event.conversation_id;
      tab.pendingUserDraft = null;
      persistTabsState();
    }
    tab.isStreaming = true;
    tab.activeStreamId = event.stream_id || tab.activeStreamId || null;
    tab.lastStreamError = null;
    resetTabStreamBuffers(tab);
    tab.streamingProviderId = event.provider_id || tab.providerId;
    tab.streamingModelId = event.model_id || tab.modelId;
    tab.streamingThinkingLevel =
      event.thinking_level !== undefined && event.thinking_level !== null ? event.thinking_level : "none";
    tab.streamingStartTime = Date.now();
    if (uiHooks.scheduleNextEventPoll) uiHooks.scheduleNextEventPoll(20);
    renderTabs();

    if (pane && messagesContainer) {
      const sendBtn = pane.querySelector(`#send-btn-${tab.id}`);
      const stopBtn = pane.querySelector(`#stop-btn-${tab.id}`);
      if (sendBtn) sendBtn.style.display = "none";
      if (stopBtn) stopBtn.style.display = "flex";

      // Remove ONLY `.welcome-placeholder` / stale error banners—never `messagesContainer.innerHTML = ""` (`NEW-H1`)
      clearWelcomeAndStaleBanners(messagesContainer);

      const staleLive = document.getElementById(`live-msg-${tab.id}`);
      if (staleLive) staleLive.remove();

      const liveRow = createLiveStreamingRow(tab);
      if (event.stream_id || tab.activeStreamId) {
        liveRow.dataset.streamId = event.stream_id || tab.activeStreamId;
      }
      messagesContainer.appendChild(liveRow);
      renderIcons(liveRow);
      messagesContainer.scrollTop = messagesContainer.scrollHeight;
    }
  } else if (event.type === "tool_status") {
    tab.activeToolStatus = {
      status: event.status,
      tool: event.tool,
      query: event.query || "",
      ok: Boolean(event.ok),
      provider_used: event.provider_used || "",
      results_count: Number(event.results_count || 0),
      images_found: Number(event.images_found || 0),
      search_requests_used: Number(event.search_requests_used || 0),
    };
    if (!Array.isArray(tab.toolSteps)) tab.toolSteps = [];
    const callId = event.call_id || `step-${tab.toolSteps.length + 1}`;
    const existingIdx = tab.toolSteps.findIndex((s) => s.call_id === callId);
    const stepRecord = {
      call_id: callId,
      tool: event.tool || "tool",
      status: event.status || "running",
      summary: event.summary || (event.query ? `${event.tool}: ${event.query}` : String(event.tool || "")),
      args_preview: event.args_preview || event.query || "",
      result_preview: event.result_preview || "",
      diff: event.diff || "",
      exit_code: event.exit_code !== undefined ? event.exit_code : undefined,
      duration_ms: Number(event.duration_ms || 0),
    };
    if (existingIdx !== -1) {
      tab.toolSteps[existingIdx] = { ...tab.toolSteps[existingIdx], ...stepRecord };
    } else {
      tab.toolSteps.push(stepRecord);
    }
    if (
      tab.pendingApproval &&
      (event.status === "done" || event.status === "error" || event.status === "denied") &&
      (!tab.pendingApproval.call_id || !event.call_id || tab.pendingApproval.call_id === event.call_id)
    ) {
      tab.pendingApproval = null;
      uiHooks.updateLiveApprovalCard?.(tab.id);
    }
    if (pane && messagesContainer) {
      const wasNearBottom = isPaneNearBottom(messagesContainer);
      const toolBanner = document.getElementById(`live-tool-status-${tab.id}`);
      if (toolBanner) {
        renderToolStatusBanner(toolBanner, tab.activeToolStatus);
      }
      uiHooks.updateLiveToolTimeline?.(tab.id);
      if (wasNearBottom) messagesContainer.scrollTop = messagesContainer.scrollHeight;
      uiHooks.updatePaneScrollBottomBtn?.(pane, tab);
    }
  } else if (event.type === "tool_approval_required") {
    tab.pendingApproval = {
      approval_id: event.approval_id || "",
      call_id: event.call_id || "",
      stream_id: event.stream_id || tab.activeStreamId || "",
      tool: event.tool || "write_file",
      category: event.category || (event.tool === "run_command" ? "workspace_command" : "workspace_write"),
      path: event.path || "",
      command: event.command || "",
      cwd: event.cwd || ".",
      shell: event.shell || "",
      timeout_seconds: event.timeout_seconds || 30,
      summary: event.summary || "Approve workspace action",
      diff: event.diff || "",
      resolving: false,
    };
    if (pane && messagesContainer) {
      const wasNearBottom = isPaneNearBottom(messagesContainer);
      uiHooks.updateLiveApprovalCard?.(tab.id);
      if (wasNearBottom) messagesContainer.scrollTop = messagesContainer.scrollHeight;
      uiHooks.updatePaneScrollBottomBtn?.(pane, tab);
    }
  } else if (event.type === "agent_mode_changed") {
    const nextMode = normalizeAgentMode(event.agent_mode, "manual");
    tab.agentMode = nextMode;
    if (tab.conversationId) {
      const conv = state.conversations.find((c) => c.id === tab.conversationId);
      if (conv) conv.agent_mode = nextMode;
    }
    persistTabsState();
    uiHooks.syncAllPaneAgentControls?.();
  } else if (event.type === "thinking_chunk") {
    tab.streamingThinking += event.chunk || "";
    if (event.chunk && String(event.chunk).trim().length > 0) {
      tab.isActivelyThinking = true;
      tab.hasAutoCollapsedThinking = false;
    }
    if (pane && messagesContainer) {
      scheduleStreamRender(tab.id);
    }
  } else if (event.type === "content_chunk") {
    tab.streamingContent += event.chunk || "";
    if (event.chunk && String(event.chunk).trim().length > 0) {
      tab.isActivelyThinking = false;
      if (tab.streamingThinking && !tab.hasAutoCollapsedThinking) {
        tab.hasAutoCollapsedThinking = true;
      }
    }
    if (pane && messagesContainer) {
      scheduleStreamRender(tab.id);
    }
  } else if (event.type === "media_chunk") {
    if (event.media && typeof event.media === "object") {
      if (!Array.isArray(tab.streamingMedia)) tab.streamingMedia = [];
      tab.streamingMedia.push(event.media);
      tab.isActivelyThinking = false;
      if (tab.streamingThinking && !tab.hasAutoCollapsedThinking) {
        tab.hasAutoCollapsedThinking = true;
      }
      if (pane && messagesContainer) {
        const wasNearBottom = isPaneNearBottom(messagesContainer);
        appendLiveMediaItem(tab, event.media);
        scheduleStreamRender(tab.id);
        if (wasNearBottom) {
          messagesContainer.scrollTop = messagesContainer.scrollHeight;
        }
        uiHooks.updatePaneScrollBottomBtn?.(pane, tab);
      }
    }
  } else if (event.type === "done") {
    pendingStreamRenderTabs.delete(tab.id);
    tab._streamGen = (tab._streamGen || 0) + 1;
    tab.isStreaming = false;
    tab.isActivelyThinking = false;
    tab.activeStreamId = null;
    tab.lastStreamError = null;
    tab.pendingUserDraft = null;
    const hadZeroAssistantPending = Boolean(tab._pendingZeroAssistantOnAbort);
    tab._pendingZeroAssistantOnAbort = false;

    if (event.message) {
      tab.hasUnansweredPrompt = false;
      if (tab.conversationId && !state.recentlyDeletedConvIds.has(tab.conversationId)) {
        if (!state.conversations.some((c) => c.id === tab.conversationId)) {
          state.conversations.unshift({
            id: tab.conversationId,
            title: tab.title || "New Chat",
            system_prompt: tab.systemPrompt || "",
            max_context_messages: tab.maxContextMessages || 30,
            updated_at: Date.now() / 1000,
            db_size_bytes: Number(event.db_size_bytes || tab.dbSizeBytes || 0),
          });
          renderConversationsList();
        }
      }
    }
    resetTabStreamBuffers(tab);

    if (event.token_stats) {
      tab.tokenStats = event.token_stats;
    }
    if (typeof event.db_size_bytes === "number") {
      tab.dbSizeBytes = event.db_size_bytes;
      const storedConv = state.conversations.find((c) => c.id === tab.conversationId);
      if (storedConv) storedConv.db_size_bytes = event.db_size_bytes;
    }

    if (pane && messagesContainer) {
      const wasNearBottom = isPaneNearBottom(messagesContainer);
      const sendBtn = pane.querySelector(`#send-btn-${tab.id}`);
      const stopBtn = pane.querySelector(`#stop-btn-${tab.id}`);
      if (sendBtn) sendBtn.style.display = "flex";
      if (stopBtn) stopBtn.style.display = "none";

      const liveRow = document.getElementById(`live-msg-${tab.id}`);
      let renderedFinalEl = null;
      if (event.message) {
        const finalEl = createMessageElement(tab, event.message, pane);
        renderedFinalEl = finalEl;
        if (event.stream_id) {
          finalEl.dataset.streamId = event.stream_id;
        }
        if (liveRow) {
          liveRow.replaceWith(finalEl);
        } else if (!messagesContainer.querySelector(`[data-msg-id="${event.message.id}"]`)) {
          messagesContainer.appendChild(finalEl);
        }
        renderIcons(finalEl);
      } else if (liveRow) {
        liveRow.remove();
      }

      if (!event.message && tab.conversationId && !messagesContainer.querySelector(".assistant-message-row[data-msg-id]")) {
        tab.hasUnansweredPrompt = true;
        const prevLen = state.conversations.length;
        state.conversations = state.conversations.filter((c) => c.id !== tab.conversationId);
        if (state.conversations.length !== prevLen) renderConversationsList();
      }

      if (event.token_stats) {
        renderTokenStats(pane, tab.id, event.token_stats);
      }
      uiHooks.updatePaneQuotaBanner?.(pane, tab);
      if (wasNearBottom) {
        messagesContainer.scrollTop = messagesContainer.scrollHeight;
        if (renderedFinalEl) {
          renderedFinalEl.querySelectorAll("img").forEach((imgEl) => {
            if (!imgEl.complete) {
              imgEl.addEventListener(
                "load",
                () => {
                  if (messagesContainer.isConnected && isPaneNearBottom(messagesContainer, 240)) {
                    messagesContainer.scrollTop = messagesContainer.scrollHeight;
                    uiHooks.updatePaneScrollBottomBtn?.(pane, tab);
                  }
                },
                { once: true }
              );
            }
          });
        }
      }
      uiHooks.updatePaneScrollBottomBtn?.(pane, tab);
    } else if (!event.message && hadZeroAssistantPending && tab.conversationId) {
      tab.hasUnansweredPrompt = true;
      const prevLen = state.conversations.length;
      state.conversations = state.conversations.filter((c) => c.id !== tab.conversationId);
      if (state.conversations.length !== prevLen) renderConversationsList();
    }

    if (event.token_stats && tab.conversationId) {
      forEachOpenPane((otherPane, otherTab) => {
        if (otherTab.id !== tab.id && otherTab.conversationId === tab.conversationId) {
          otherTab.tokenStats = event.token_stats;
          renderTokenStats(otherPane, otherTab.id, event.token_stats);
        }
      });
    }
    renderTabs();
  } else if (event.type === "error") {
    pendingStreamRenderTabs.delete(tab.id);
    tab._streamGen = (tab._streamGen || 0) + 1;
    tab.isStreaming = false;
    tab.isActivelyThinking = false;
    tab._pendingZeroAssistantOnAbort = false;
    tab.activeStreamId = null;
    tab.pendingApproval = null;
    tab.lastStreamError = event.error || "Streaming error";
    const pendingPartialMsg = tab._pendingErrorMessage || null;

    if (pane && messagesContainer) {
      const wasNearBottom = isPaneNearBottom(messagesContainer);
      renderToolStatusBanner(document.getElementById(`live-tool-status-${tab.id}`), null);

      if (Array.isArray(tab.toolSteps) && tab.toolSteps.length > 0) {
        tab.toolSteps = tab.toolSteps.map((s) =>
          (s.status === "running" || s.status === "searching" || s.status === "awaiting_approval")
            ? { ...s, status: "error" }
            : s
        );
        uiHooks.updateLiveToolTimeline?.(tab.id);
      }
      uiHooks.updateLiveApprovalCard?.(tab.id);
      if (tab.streamingThinking || tab.streamingContent) {
        applyLiveStreamRender(tab.id);
      }
      const sendBtn = pane.querySelector(`#send-btn-${tab.id}`);
      const stopBtn = pane.querySelector(`#stop-btn-${tab.id}`);
      if (sendBtn) sendBtn.style.display = "flex";
      if (stopBtn) stopBtn.style.display = "none";

      let targetRow = document.getElementById(`live-msg-${tab.id}`);
      const hasAnyOutput = Boolean(
        tab.streamingThinking ||
        tab.streamingContent ||
        (Array.isArray(tab.toolSteps) && tab.toolSteps.length > 0) ||
        (Array.isArray(tab.streamingMedia) && tab.streamingMedia.length > 0) ||
        pendingPartialMsg
      );
      if (targetRow && !hasAnyOutput) {
        targetRow.remove();
        targetRow = null;
      } else if (targetRow && pendingPartialMsg) {
        const finalPartialEl = createMessageElement(tab, pendingPartialMsg, pane);
        targetRow.replaceWith(finalPartialEl);
        renderIcons(finalPartialEl);
        targetRow = finalPartialEl;
        tab.hasUnansweredPrompt = false;
      } else if (targetRow) {
        targetRow.removeAttribute("id");
        targetRow.classList.remove("live-streaming-row");
        targetRow.querySelectorAll("[id]").forEach((elWithId) => elWithId.removeAttribute("id"));
      }

      const errorRow = appendStreamErrorBanner(tab, pane, messagesContainer, tab.lastStreamError, targetRow);
      if (event.stream_id && errorRow) {
        errorRow.dataset.streamId = event.stream_id;
      }
      if (wasNearBottom) messagesContainer.scrollTop = messagesContainer.scrollHeight;
      uiHooks.updatePaneScrollBottomBtn?.(pane, tab);
    }
    resetTabStreamBuffers(tab);
    renderTabs();
  }
}
