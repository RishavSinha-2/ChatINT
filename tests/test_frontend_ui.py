"""
Behavioral frontend unit tests (`R8`) executing ChatInt's real ES modules (`src/chatint/ui/js/*.js`)
with real `DOMParser`, `marked.min.js`, `katex.min.js`, and `highlight.min.js` inside headless
Microsoft Edge Chromium (WebView2's engine) over a local Python HTTP server — zero Node/npm required.
"""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

UI_ROOT = Path(__file__).resolve().parent.parent / "src" / "chatint" / "ui"


def _find_edge_binary() -> str | None:
    env_override = os.environ.get("CHATINT_BROWSER_BIN", "").strip()
    if env_override and Path(env_override).is_file():
        return env_override

    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
        "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe",
    ]
    for c in candidates:
        if Path(c).is_file():
            return c
    for name in ("msedge", "msedge.exe", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _build_csp_e2e_html() -> str:
    """Keep index.html's real Content-Security-Policy intact and load external mock + real app.js."""
    raw_index = (UI_ROOT / "index.html").read_text(encoding="utf-8")
    return raw_index.replace(
        '<script type="module" src="app.js"></script>',
        '<script src="__csp_mock_api.js"></script>\n  <script type="module" src="app.js"></script>\n  <script type="module" src="__csp_e2e_check.js"></script>',
    )


CSP_MOCK_API_JS = r"""
window.__cspViolations = [];
document.addEventListener("securitypolicyviolation", (e) => {
  window.__cspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
});
// Mirror pywebview's webview/js/api.js `_createApi`, which uses `new Function(...)` to build `window.pywebview.api.*`
const __pywebviewFactory = new Function("fn", "return function() { return fn.apply(this, arguments); };");
window.pywebview = {
  api: {
    get_initial_data: __pywebviewFactory(async () => ({
      ok: true,
      error: null,
      data: {
        providers: [
          {
            id: "openai",
            name: "OpenAI",
            base_url: "https://api.openai.com/v1",
            is_enabled: true,
            has_api_key: true,
            api_key_mask: "sk-t••••1234",
            sync_status: "ready",
            sync_error: "",
            is_accessible: true,
            fetched_model_ids: ["gpt-5"],
            models: [{ id: "gpt-5", name: "gpt-5", input_price: 1.0, cached_input_price: 0.1, output_price: 5.0 }],
          },
        ],
        settings: {
          theme: "dark",
          global_system_prompt: "Helpful",
          default_provider: "openai",
          default_model: "gpt-5",
          default_thinking: "medium",
        },
        conversations: [{ id: "conv_dup_1", title: "Saved Topic", system_prompt: "", max_context_messages: 30, updated_at: 1 }],
        tabs_state: {
          tabs: [
            { id: "t_dup_a", conversationId: "conv_dup_1", title: "Saved Topic", providerId: "openai", modelId: "gpt-5", thinkingLevel: "medium" },
            { id: "t_dup_b", conversationId: "conv_dup_1", title: "Saved Topic", providerId: "openai", modelId: "gpt-5", thinkingLevel: "medium" },
          ],
          activeTabId: "t_dup_a",
          splitTabIds: ["t_dup_a", "t_dup_b"],
        },
        google_search_totals: { month: "2026-11", monthly: 0, all_time: 0 },
        web_search_models: [{ id: "gemini-3.1-flash-lite", name: "gemini-3.1-flash-lite", input_price: 0, cached_input_price: 0, output_price: 0 }],
      },
    })),
    get_conversation: __pywebviewFactory(async (convId) => ({
      ok: true,
      error: null,
      data: {
        id: convId,
        title: "Saved Topic",
        system_prompt: "",
        max_context_messages: 30,
        messages: [{ id: "m1", role: "user", content: "Hello" }, { id: "m2", role: "assistant", content: "![Ext](https://untrusted.example/pic.png)" }],
        token_stats: { models: [], grand_total: { prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, total_tokens: 0, total_cost: 0 } },
      },
    })),
    get_pending_events: __pywebviewFactory(async () => ({ ok: true, error: null, data: [] })),
    save_tabs_state: __pywebviewFactory(async () => ({ ok: true, error: null, data: { success: true } })),
    open_external_url: __pywebviewFactory(async () => ({ ok: true, error: null, data: { success: true } })),
  },
};
"""

CSP_E2E_CHECK_JS = r"""
function assert(cond, msg) {
  if (!cond) throw new Error(msg || "Assertion failed");
}

async function runE2eChecks() {
  const prevRaw = sessionStorage.getItem("__unit_results__");
  const results = prevRaw ? JSON.parse(prevRaw) : [];

  try {
    // Wait until app.js bootstrapData populates window.ChatInt.state.tabs
    for (let i = 0; i < 40; i++) {
      if (window.ChatInt && window.ChatInt.state.tabs.length > 0 && document.querySelector(".blocked-external-image")) {
        break;
      }
      await new Promise((r) => setTimeout(r, 30));
    }

    assert(window.__cspViolations.length === 0, `Unexpected CSP violations: ${window.__cspViolations.join(", ")}`);

    // 0. Verify ZERO unrendered <i data-lucide> icons remain in the document & theme icon toggles cleanly
    const unrenderedIcons = document.querySelectorAll("i[data-lucide]");
    assert(unrenderedIcons.length === 0, `Expected 0 unrendered <i data-lucide> icons, found ${unrenderedIcons.length}`);
    document.getElementById("theme-toggle-btn").click();
    assert(Boolean(document.querySelector("#theme-toggle-btn svg.lucide-sun")), "Theme toggle to light must render sun SVG");
    document.getElementById("theme-toggle-btn").click();
    assert(Boolean(document.querySelector("#theme-toggle-btn svg.lucide-moon")), "Theme toggle back to dark must render moon SVG");

    // 1. NEW-L2: Duplicate conversationId in tabs_state was deduplicated to 1 tab
    const dupTabs = window.ChatInt.state.tabs.filter((t) => t.conversationId === "conv_dup_1");
    assert(dupTabs.length === 1, `Expected 1 deduplicated tab for conv_dup_1, got ${dupTabs.length}`);

    // 2. C3: Clicking .blocked-external-image swaps in <img referrerpolicy="no-referrer" loading="lazy">
    const blockedBtn = document.querySelector(".blocked-external-image");
    assert(Boolean(blockedBtn), "Expected .blocked-external-image in rendered assistant message");
    blockedBtn.click();
    const swappedImg = document.querySelector('.assistant-markdown-content img[src="https://untrusted.example/pic.png"]');
    assert(Boolean(swappedImg), "Clicking blocked external image button must swap in <img>");
    assert(swappedImg.getAttribute("referrerpolicy") === "no-referrer", "Swapped image must set no-referrer");

    // 3. C1: Global dragover calls preventDefault()
    const dragEv = new Event("dragover", { bubbles: true, cancelable: true });
    window.dispatchEvent(dragEv);
    assert(dragEv.defaultPrevented === true, "Global dragover must call e.preventDefault()");

    // 4. NEW-L2: Escape on <select> inside Settings modal must NOT close Settings modal
    document.getElementById("global-settings-btn").click();
    const settingsModal = document.getElementById("settings-modal");
    assert(settingsModal.classList.contains("open"), "Settings modal opened");
    const selectEl = document.getElementById("setting-default-provider");
    selectEl.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    assert(settingsModal.classList.contains("open"), "Escape on <select> must NOT close Settings modal");

    // Pressing Escape on modal itself closes it
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    assert(!settingsModal.classList.contains("open"), "Escape outside <select> closes Settings modal");

    // 5. NEW-L2: Ctrl+T with CapsLock ('T') opens a new tab
    const countBefore = window.ChatInt.state.tabs.length;
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "T", ctrlKey: true, bubbles: true, cancelable: true }));
    assert(window.ChatInt.state.tabs.length === countBefore + 1, "Ctrl+T with uppercase T (CapsLock) must open new tab");

    // 6. AUD-L5: Modals expose role=dialog + aria-modal and close on backdrop click
    const exportModal = document.getElementById("export-modal");
    assert(exportModal.getAttribute("role") === "dialog" && exportModal.getAttribute("aria-modal") === "true", "Export modal missing dialog aria attributes");
    exportModal.classList.add("open");
    exportModal.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    assert(!exportModal.classList.contains("open"), "Backdrop click must close Export modal");

    results.push({ name: "test_e2e_csp_bootstrap_dedup_click_to_load_drag_and_shortcuts", ok: true });
  } catch (err) {
    results.push({
      name: "test_e2e_csp_bootstrap_dedup_click_to_load_drag_and_shortcuts",
      ok: false,
      error: String(err && err.stack ? err.stack : err),
    });
  }

  await fetch("/__results__", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ results }),
  });
}

runE2eChecks();
"""


def _build_runner_html() -> str:
    raw_index = (UI_ROOT / "index.html").read_text(encoding="utf-8")
    # Strip CSP meta tag and production app.js bootstrap so inline test runner module can drive the real DOM
    cleaned = []
    for line in raw_index.splitlines():
        if 'http-equiv="Content-Security-Policy"' in line:
            continue
        if 'src="app.js"' in line:
            continue
        cleaned.append(line)
    base_html = "\n".join(cleaned)
    return base_html.replace("</body>", FRONTEND_RUNNER_SCRIPT + "\n</body>")


FRONTEND_RUNNER_SCRIPT = r"""
  <script>
    window.__reportBootError = (msg) => {
      fetch("/__results__", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ boot_error: String(msg) }),
      }).catch(() => {});
    };
    window.addEventListener("error", (e) => {
      window.__reportBootError(e.error && e.error.stack ? e.error.stack : (e.message || e));
    });
    window.addEventListener("unhandledrejection", (e) => {
      window.__reportBootError(e.reason && e.reason.stack ? e.reason.stack : e.reason);
    });
  </script>

  <script type="module">
    try {
      const { _isSafeUrl, renderMarkdownWithEnhancements } = await import("./js/markdown.js");
      const { createTabObject, el, getDropdownProviders, getWebSearchAvailability, state, uiHooks } = await import("./js/state.js");
      const { callApi, flushTabsState, isTabsStateDirty, persistTabsState } = await import("./js/api.js");
      const { copyText } = await import("./js/dialogs.js");
      const {
        applyLiveStreamRender,
        createLiveStreamingRow,
        createMessageElement,
        populatePaneContent,
        renderActivePanes,
        renderTabs,
        renderTokenStats,
        renderToolStatusBanner,
        sendMessageFromPane,
      } = await import("./js/panes.js");
      const { renderConversationsList } = await import("./js/sidebar.js");
      const {
        openSettingsModal,
        renderSettingsContent,
        saveActiveProviderInputs,
        saveGeneralTabInputs,
        saveWebSearchTabInputs,
        refreshProviderAccessibility,
      } = await import("./js/settings.js");
      const { onStreamEvent } = await import("./js/streaming.js");

    function assert(cond, msg) {
      if (!cond) throw new Error(msg || "Assertion failed");
    }

    function assertEqual(actual, expected, msg) {
      if (actual !== expected) {
        throw new Error(`${msg || "Mismatch"}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
      }
    }

    const rpcLog = [];
    window.pywebview = {
      api: {
        save_tabs_state: async (payload) => {
          rpcLog.push(["save_tabs_state", payload]);
          return { ok: true, data: { success: true }, error: null };
        },
        get_conversation: async (convId) => {
          rpcLog.push(["get_conversation", convId]);
          return { ok: true, data: null, error: null };
        },
        echo_ok: async (val) => ({ ok: true, data: { echoed: val }, error: null }),
        echo_err: async () => ({ ok: false, data: null, error: "Simulated RPC error" }),
      },
    };

    uiHooks.renderConversationsList = renderConversationsList;
    uiHooks.renderTabs = renderTabs;
    uiHooks.renderActivePanes = renderActivePanes;
    uiHooks.renderSettingsContent = renderSettingsContent;
    uiHooks.saveGeneralTabInputs = saveGeneralTabInputs;
    uiHooks.saveActiveProviderInputs = saveActiveProviderInputs;
    uiHooks.refreshProviderAccessibility = refreshProviderAccessibility;

    state.providers = [
      {
        id: "openai",
        name: "OpenAI",
        base_url: "https://api.openai.com/v1",
        is_enabled: true,
        has_api_key: true,
        api_key_mask: "sk-t••••1234",
        sync_status: "ready",
        sync_error: "",
        is_accessible: true,
        fetched_model_ids: ["gpt-5", "gpt-4o"],
        models: [
          { id: "gpt-5", name: "gpt-5", input_price: 1.25, cached_input_price: 0.125, output_price: 10.0 },
          { id: "gpt-4o", name: "gpt-4o", input_price: 2.5, cached_input_price: 1.25, output_price: 10.0 },
        ],
      },
    ];
    state.settings = {
      theme: "dark",
      global_system_prompt: "Helpful assistant",
      default_provider: "openai",
      default_model: "gpt-5",
      default_thinking: "medium",
    };

    const tests = [
      ["test_c3_is_safe_url_blocks_relative_unc_and_dangerous_schemes", async () => {
        assertEqual(_isSafeUrl("../../../secret.png"), false, "relative traversal must fail");
        assertEqual(_isSafeUrl("other.html"), false, "relative html must fail");
        assertEqual(_isSafeUrl("/etc/passwd"), false, "root-relative path must fail");
        assertEqual(_isSafeUrl("//attacker.host/share/img.png"), false, "protocol-relative / UNC must fail");
        assertEqual(_isSafeUrl("\\\\attacker\\share\\img.png"), false, "backslash UNC must fail");
        assertEqual(_isSafeUrl("javascript:alert(1)"), false, "javascript scheme must fail");
        assertEqual(_isSafeUrl("file:///C:/Windows/win.ini"), false, "file scheme must fail");
        assertEqual(_isSafeUrl("https://example.com/path?q=1"), true, "https must pass");
        assertEqual(_isSafeUrl("mailto:dev@example.com", true), true, "mailto allowed on links");
        assertEqual(_isSafeUrl("mailto:dev@example.com", false), false, "mailto blocked on images");
        assertEqual(_isSafeUrl("#heading-1", true), true, "hash anchor allowed on links");
        assertEqual(_isSafeUrl("#heading-1", false), false, "hash anchor blocked on images");
      }],

      ["test_c3_katex_styles_mathml_preserved_and_ui_redressing_blocked", async () => {
        const host = document.createElement("div");
        host.className = "assistant-markdown-content";
        const md = [
          "Display math: $$\\frac{a}{b} + \\cancel{x} + \\overline{y}$$",
          "",
          '<div class="modal-overlay open btn-primary" style="position: fixed; top: 0; left: 0; z-index: 9999;" onclick="window.__pwned=1">Spoof</div>',
          "<script>window.__pwned = 2;<\/script>",
        ].join("\n");
        host.innerHTML = renderMarkdownWithEnhancements(md, { isStreaming: false });

        assertEqual(window.__pwned, undefined, "inline script/handler must never execute");
        assertEqual(host.querySelectorAll("script").length, 0, "script tags must be stripped");

        const displayBlock = host.querySelector("span.katex-display-block");
        assert(Boolean(displayBlock), "display math must use span.katex-display-block");
        const fracLine = host.querySelector(".katex .frac-line");
        assert(Boolean(fracLine), "KaTeX .frac-line must exist");
        assert(
          (fracLine.getAttribute("style") || "").includes("border-bottom-width"),
          "KaTeX inline border-bottom-width must be preserved so fraction bars are not 3px"
        );
        assert(Boolean(host.querySelector("menclose")), "MathML <menclose> for \\cancel must be preserved");

        const spoof = Array.from(host.querySelectorAll("div")).find((d) => d.textContent.trim() === "Spoof");
        assert(Boolean(spoof), "safe text div remains");
        assert(!spoof.classList.contains("modal-overlay"), "modal-overlay class must be stripped");
        assert(!spoof.classList.contains("open"), "open class must be stripped");
        assert(!spoof.classList.contains("btn-primary"), "btn-primary class must be stripped");
        assert(!(spoof.getAttribute("style") || "").includes("fixed"), "position: fixed must be stripped");
        assertEqual(spoof.getAttribute("onclick"), null, "onclick attribute must be stripped");
      }],

      ["test_c3_external_tracking_pixel_gated_while_wikimedia_autoloads", async () => {
        const host = document.createElement("div");
        host.innerHTML = renderMarkdownWithEnhancements(
          "![Wiki](https://upload.wikimedia.org/wikipedia/commons/a/a9/Example.jpg)\n\n![Track](https://attacker.example/pixel.png)",
          { isStreaming: false }
        );
        const imgs = Array.from(host.querySelectorAll("img"));
        assertEqual(imgs.length, 1, "only trusted Wikimedia image should auto-render as <img>");
        assertEqual(imgs[0].getAttribute("referrerpolicy"), "no-referrer", "referrerpolicy must be no-referrer");
        assertEqual(imgs[0].getAttribute("loading"), "lazy", "loading must be lazy");

        const blocked = host.querySelector(".blocked-external-image");
        assert(Boolean(blocked), "untrusted external image must render click-to-load placeholder");
        assertEqual(blocked.dataset.externalSrc, "https://attacker.example/pixel.png", "external URL stored on dataset");
      }],

      ["test_new_m7_currency_urls_image_alt_task_lists_and_table_scroll", async () => {
        const host = document.createElement("div");
        const sample = [
          "Budget is $100–$200 or $5-$10 or $5/$10 per unit.",
          "",
          "![Plot of $y=x^2$](https://upload.wikimedia.org/plot.png)",
          "",
          "[API Link](https://api.example.com/v1?$filter=a&$select=b)",
          "",
          "- [x] Completed item",
          "- [ ] Pending item",
          "",
          "| Col1 | Col2 |",
          "| --- | --- |",
          "| v1 | v2 |",
        ].join("\n");
        host.innerHTML = renderMarkdownWithEnhancements(sample, { isStreaming: false });

        const text = host.textContent || "";
        assert(text.includes("$100–$200"), "currency range $100–$200 must keep dollar signs");
        assert(text.includes("$5-$10"), "currency range $5-$10 must keep dollar signs");
        assert(text.includes("$5/$10"), "currency ratio $5/$10 must keep dollar signs");
        assert(!host.innerHTML.includes("@@CIT_"), "no placeholder token may leak into HTML");

        const img = host.querySelector("img");
        assertEqual(img.getAttribute("alt"), "Plot of $y=x^2$", "image alt text must not leak placeholder");
        const link = host.querySelector("a[href]");
        assertEqual(
          link.getAttribute("href"),
          "https://api.example.com/v1?$filter=a&$select=b",
          "URL with two $ query params must remain intact"
        );

        const checkboxes = host.querySelectorAll('li input[type="checkbox"][disabled]');
        assertEqual(checkboxes.length, 2, "GFM task-list checkboxes must be preserved & disabled");
        assertEqual(checkboxes[0].checked, true, "first task item checked");
        assertEqual(checkboxes[1].checked, false, "second task item unchecked");

        assert(Boolean(host.querySelector(".markdown-table-scroll > table")), "table must be wrapped in .markdown-table-scroll");
      }],

      ["test_new_h1_welcome_placeholder_clears_on_start_without_wiping_user_bubble", async () => {
        const tab = createTabObject();
        state.tabs = [tab];
        state.activeTabId = tab.id;
        state.splitTabIds = [tab.id];
        renderActivePanes();

        const msgBox = document.getElementById(`messages-${tab.id}`);
        assert(Boolean(msgBox.querySelector(".welcome-placeholder")), "welcome placeholder initially rendered");

        // Simulate sendMessageFromPane appending user row + receiving 'start'
        const pane = el.panesContainer.querySelector(`.chat-pane[data-tab-id="${tab.id}"]`);
        msgBox.appendChild(createMessageElement(tab, { id: "u1", role: "user", content: "First question!" }, pane));
        tab.isStreaming = true;
        tab.activeStreamId = "stream-1";

        onStreamEvent({
          type: "start",
          tab_id: tab.id,
          stream_id: "stream-1",
          provider_id: "openai",
          model_id: "gpt-5",
          thinking_level: "medium",
        });

        assertEqual(msgBox.querySelector(".welcome-placeholder"), null, "welcome placeholder must be removed on start");
        assert(Boolean(msgBox.querySelector(".user-message-row")), "user message bubble must NOT be wiped on start");
        assert(Boolean(msgBox.querySelector(`#live-msg-${tab.id}`)), "live streaming row must be mounted");
      }],

      ["test_new_h2_render_active_panes_preserves_draft_input_and_tool_status", async () => {
        const tab = state.tabs[0];
        tab.isStreaming = true;
        tab.activeStreamId = "stream-2";
        tab.pendingUserDraft = { id: "u_draft", role: "user", content: "Pending question" };
        tab.activeToolStatus = { status: "searching", tool: "web_search", query: "latest astrophysics" };

        const inputBefore = document.getElementById(`input-${tab.id}`);
        inputBefore.value = "My unsent multi-sentence follow-up draft";
        inputBefore.dispatchEvent(new Event("input"));

        renderActivePanes();

        const inputAfter = document.getElementById(`input-${tab.id}`);
        assertEqual(inputAfter.value, "My unsent multi-sentence follow-up draft", "unsent textarea draft must survive re-render");
        const toolBanner = document.getElementById(`live-tool-status-${tab.id}`);
        assert(Boolean(toolBanner && toolBanner.textContent.includes("latest astrophysics")), "active tool status pill must survive re-render");
      }],

      ["test_h5_chat_named_ignores_recently_deleted_conversations", async () => {
        state.conversations = [];
        state.recentlyDeletedConvIds.add("deleted-conv-99");
        onStreamEvent({
          type: "chat_named",
          conversation_id: "deleted-conv-99",
          title: "Resurrected Ghost",
        });
        assertEqual(state.conversations.length, 0, "deleted conversation must never be re-inserted by late chat_named");
      }],

      ["test_new_m2_multi_round_thinking_reexpands_live_accordion", async () => {
        const tab = createTabObject();
        tab.isStreaming = true;
        tab.activeStreamId = "s-multi";
        state.tabs = [tab];
        state.activeTabId = tab.id;
        state.splitTabIds = [tab.id];
        renderActivePanes();

        onStreamEvent({
          type: "start",
          tab_id: tab.id,
          stream_id: "s-multi",
          provider_id: "openai",
          model_id: "gpt-5",
          thinking_level: "high",
        });
        onStreamEvent({ type: "thinking_chunk", tab_id: tab.id, stream_id: "s-multi", chunk: "Round 0 thought." });
        applyLiveStreamRender(tab.id);
        onStreamEvent({ type: "content_chunk", tab_id: tab.id, stream_id: "s-multi", chunk: "Checking search..." });
        applyLiveStreamRender(tab.id);

        const thinkBox = document.getElementById(`live-thinking-${tab.id}`);
        assert(thinkBox.classList.contains("collapsed"), "Round 0 content auto-collapses initial thought");

        // Now Round 1 starts emitting new thinking_chunk after tool call
        onStreamEvent({ type: "thinking_chunk", tab_id: tab.id, stream_id: "s-multi", chunk: "\n\nRound 1 post-tool thought." });
        applyLiveStreamRender(tab.id);

        assert(!thinkBox.classList.contains("collapsed"), "Round 1 thinking_chunk must re-expand live thinking accordion");
        const label = thinkBox.querySelector(".thinking-title-left span");
        assert(label.textContent.includes("Thinking"), "Header must revert from Complete back to live Thinking...");
      }],

      ["test_l3_r7_dirty_tabs_flush_and_uniform_rpc_envelope", async () => {
        // Drain any pending dirty flag first
        flushTabsState();
        const beforeCount = rpcLog.filter((x) => x[0] === "save_tabs_state").length;
        assertEqual(isTabsStateDirty(), false, "clean after flush");
        assertEqual(flushTabsState(), false, "flushTabsState must be a no-op when clean");
        assertEqual(rpcLog.filter((x) => x[0] === "save_tabs_state").length, beforeCount, "zero IPC calls when clean");

        persistTabsState();
        assertEqual(isTabsStateDirty(), true, "marked dirty after persistTabsState");
        assertEqual(flushTabsState(), true, "flushes dirty state");
        assertEqual(rpcLog.filter((x) => x[0] === "save_tabs_state").length, beforeCount + 1, "one IPC call when dirty");

        const okData = await callApi("echo_ok", 42);
        assertEqual(okData.echoed, 42, "callApi unwraps {ok: true, data}");
        const errData = await callApi("echo_err");
        assertEqual(errData.ok, false, "callApi preserves {ok: false}");
        assertEqual(errData.error, "Simulated RPC error", "callApi surfaces error message");
      }],

      ["test_new_l1_copy_button_double_click_preserves_original_html", async () => {
        const btn = document.createElement("button");
        btn.innerHTML = '<span class="orig-copy">Copy</span>';
        copyText("hello", btn);
        copyText("hello again", btn);
        await new Promise((r) => setTimeout(r, 30));
        assertEqual(btn._origHtml, '<span class="orig-copy">Copy</span>', "rapid double-click must never capture Copied! as _origHtml");
      }],

      ["test_new_m4_new_m5_r6_settings_default_model_logs_button_and_dirty_buffer_guard", async () => {
        openSettingsModal();
        assert(Boolean(document.getElementById("setting-default-model")), "Default Model <select> must exist in Settings -> General");
        assert(Boolean(document.getElementById("open-logs-folder-btn")), "Open Logs Folder button must exist in Settings -> General");

        // Mark OpenAI key as edited in settingsBuffer and verify background sync event does NOT clobber it
        const bufOpenai = state.settingsBuffer.providers.find((p) => p.id === "openai");
        bufOpenai._keyEdited = true;
        bufOpenai.sync_status = "missing_key";
        bufOpenai.fetched_model_ids = ["custom-preview-model"];

        onStreamEvent({
          type: "provider_models_updated",
          provider: {
            id: "openai",
            name: "OpenAI",
            base_url: "https://api.openai.com/v1",
            is_enabled: true,
            has_api_key: true,
            api_key_mask: "sk-old",
            sync_status: "ready",
            sync_error: "",
            is_accessible: true,
            fetched_model_ids: ["gpt-4o"],
            models: bufOpenai.models,
          },
        });

        assertEqual(bufOpenai.sync_status, "missing_key", "dirty provider buffer sync_status must not be clobbered");
        assertEqual(bufOpenai.fetched_model_ids[0], "custom-preview-model", "dirty provider fetched_model_ids must not be clobbered");
        el.settingsModal.classList.remove("open");
      }],

      ["test_custom_provider_display_name_and_tokens_per_sec_rendering", async () => {
        const origProviders = state.providers.slice();
        const customProv = {
          id: "provider_1795606486438",
          name: "Bonsai",
          base_url: "https://api.bonsai.example/v1",
          is_enabled: true,
          has_api_key: true,
          sync_status: "ready",
          sync_error: "",
          is_accessible: true,
          fetched_model_ids: ["bonsai-2.5-27b"],
          models: [{ id: "bonsai-2.5-27b", name: "bonsai-2.5-27b", input_price: 0, cached_input_price: 0, output_price: 0 }],
        };
        state.providers = [...origProviders, customProv];
        try {
          const tab = createTabObject();
          state.tabs = [tab];
          state.activeTabId = tab.id;
          state.splitTabIds = [tab.id];
          renderActivePanes();
          const pane = el.panesContainer.querySelector(`.chat-pane[data-tab-id="${tab.id}"]`);

          const liveRow = createLiveStreamingRow({
            ...tab,
            streamingProviderId: "provider_1795606486438",
            streamingModelId: "bonsai-2.5-27b",
            streamingThinkingLevel: "none",
          });
          assertEqual(liveRow.querySelector(".provider-tag").textContent, "BONSAI", "live row must show Settings provider name");

          const msgEl = createMessageElement(tab, {
            id: "m_bonsai",
            role: "assistant",
            content: "Answer",
            provider_id: "provider_1795606486438",
            provider_name: "Bonsai",
            model_id: "bonsai-2.5-27b",
            thinking_level: "none",
            prompt_tokens: 171,
            completion_tokens: 467,
            cached_tokens: 0,
            duration_ms: 9630,
            worked_ms: 22410,
          }, pane);
          assertEqual(msgEl.querySelector(".provider-tag").textContent, "BONSAI", "message badge must show Settings provider name");
          assertEqual(msgEl.querySelector(".msg-token-meta").textContent, "171 in / 467 out · 48.5 tok/s", "message metadata must include tok/s");
          const workedEl = msgEl.querySelector(".assistant-worked-meta");
          assert(workedEl && workedEl.textContent === "Worked for 22.4s", "Worked for Xs line must render when worked_ms > 0");
          assertEqual(msgEl.firstElementChild, workedEl, "Worked for Xs must sit as first line above metrics row");

          const cachedFastEl = createMessageElement(tab, {
            id: "m_deepseek",
            role: "assistant",
            content: "Fast reply",
            provider_id: "deepseek",
            provider_name: "DeepSeek",
            model_id: "deepseek-flash",
            thinking_level: "low",
            prompt_tokens: 2700,
            completion_tokens: 1100,
            cached_tokens: 1200,
            duration_ms: 10000,
          }, pane);
          assertEqual(cachedFastEl.querySelector(".provider-tag").textContent, "DEEPSEEK");
          assertEqual(cachedFastEl.querySelector(".msg-token-meta").textContent, "2.7k in / 1.1k out (1.2k cached) · 110 tok/s");

          const legacyEl = createMessageElement(tab, {
            id: "m_legacy",
            role: "assistant",
            content: "Legacy",
            provider_id: "provider_99999999",
            provider_name: "",
            model_id: "custom-1",
            thinking_level: "none",
            prompt_tokens: 171,
            completion_tokens: 467,
            cached_tokens: 0,
            duration_ms: 0,
          }, pane);
          assertEqual(legacyEl.querySelector(".provider-tag").textContent, "CUSTOM", "deleted custom provider without name must not show raw ID");
          assertEqual(legacyEl.querySelector(".msg-token-meta").textContent, "171 in / 467 out", "zero duration_ms omits tok/s");
          assertEqual(legacyEl.querySelector(".assistant-worked-meta"), null, "zero worked_ms omits Worked for Xs");

          renderTokenStats(pane, tab.id, {
            per_model: [{
              model_id: "bonsai-2.5-27b",
              provider_id: "provider_1795606486438",
              provider_name: "Bonsai",
              prompt_tokens: 171,
              completion_tokens: 467,
              cached_tokens: 0,
              cache_miss_tokens: 171,
              cache_hit_rate: 0,
              total_tokens: 638,
              cost: 0,
            }],
            grand_total: {
              prompt_tokens: 171,
              completion_tokens: 467,
              cached_tokens: 0,
              cache_miss_tokens: 171,
              cache_hit_rate: 0,
              total_tokens: 638,
              total_cost: 0,
              google_search_requests: 2,
              ddg_search_requests: 5,
              web_search_requests: 7,
            },
          });
          const statsText = pane.querySelector(".stats-table").textContent;
          assert(statsText.includes("Bonsai"), "stats table must show Settings provider name");
          assert(!statsText.includes("provider_1795606486438"), "stats table must not leak raw provider_id");
          const searchSection = pane.querySelector(".search-requests-section");
          assert(searchSection, "Web Search summary section must render");
          assert(searchSection.textContent.includes("Web Search") && searchSection.textContent.includes("7"), "Web Search total mismatch");
          assert(searchSection.textContent.includes("Google Search") && searchSection.textContent.includes("2"), "Google Search subfield mismatch");
          assert(searchSection.textContent.includes("DuckDuckGo Search") && searchSection.textContent.includes("5"), "DuckDuckGo Search subfield mismatch");
          assert(!searchSection.textContent.includes("this month") && !searchSection.textContent.includes("5,000"), "monthly count must not appear");
        } finally {
          state.providers = origProviders;
        }
      }],

      ["test_aud_h2_fast_stream_done_preserved_when_regen_rpc_resolves_late", async () => {
        const origGetConv = window.pywebview.api.get_conversation;
        const origRegen = window.pywebview.api.regenerate_message;
        const tab = createTabObject({ conversationId: "c_race", title: "Race" });
        window.pywebview.api.get_conversation = async (cid) => ({
          ok: true,
          data: {
            id: cid,
            title: "Race",
            system_prompt: "",
            max_context_messages: 30,
            messages: [
              { id: "u1", role: "user", content: "Q" },
              { id: "a1", role: "assistant", content: "Old reply", provider_id: "openai", model_id: "gpt-5", thinking_level: "none" },
            ],
            token_stats: { per_model: [], grand_total: { total_tokens: 10, prompt_tokens: 5, completion_tokens: 5, cached_tokens: 0, cache_hit_rate: 0, total_cost: 0, google_search_requests: 0 } },
          },
          error: null,
        });
        state.conversations = [{ id: "c_race", title: "Race", system_prompt: "", max_context_messages: 30, updated_at: 1 }];
        state.tabs = [tab];
        state.activeTabId = tab.id;
        state.splitTabIds = [tab.id];
        renderActivePanes();
        await new Promise((r) => setTimeout(r, 20));

        const pane = el.panesContainer.querySelector(`.chat-pane[data-tab-id="${tab.id}"]`);
        const msgBox = document.getElementById(`messages-${tab.id}`);
        const a1 = msgBox.querySelector('[data-msg-id="a1"]');

        window.pywebview.api.regenerate_message = async (_tabId, convId, _msgId, _p, _m, _t, _w, sid) => {
          onStreamEvent({ type: "start", tab_id: tab.id, conversation_id: convId, stream_id: sid, provider_id: "openai", model_id: "gpt-5", thinking_level: "none" });
          onStreamEvent({
            type: "done",
            tab_id: tab.id,
            conversation_id: convId,
            stream_id: sid,
            message: { id: "a_new", role: "assistant", content: "Fast reply", provider_id: "openai", model_id: "gpt-5", thinking_level: "none" },
            token_stats: { per_model: [], grand_total: { total_tokens: 99, prompt_tokens: 50, completion_tokens: 49, cached_tokens: 0, cache_hit_rate: 0, total_cost: 0, google_search_requests: 0 } },
          });
          return {
            ok: true,
            data: {
              success: true,
              stream_id: sid,
              token_stats: { per_model: [], grand_total: { total_tokens: 10, prompt_tokens: 5, completion_tokens: 5, cached_tokens: 0, cache_hit_rate: 0, total_cost: 0, google_search_requests: 0 } },
            },
            error: null,
          };
        };
        try {
          await a1.querySelector(".regen-msg-btn").onclick();
          assertEqual(msgBox.querySelector('[data-msg-id="a1"]'), null, "stale regenerated message removed");
          assert(Boolean(msgBox.querySelector('[data-msg-id="a_new"]')), "fast completed message must NOT be wiped by late RPC resolution");
          assertEqual(tab.tokenStats.grand_total.total_tokens, 99, "stale pre-stream token_stats must not overwrite post-stream stats");
        } finally {
          window.pywebview.api.get_conversation = origGetConv;
          window.pywebview.api.regenerate_message = origRegen;
        }
      }],

      ["test_aud_m1_m3_m5_loopback_dropdown_send_rollback_and_stats_scroll", async () => {
        const origProviders = state.providers.slice();
        state.providers = [
          { id: "loop_ok", name: "LocalLLM", base_url: "http://127.0.0.1:11434/v1", is_enabled: true, is_accessible: true, has_api_key: false, clear_api_key: false, models: [{ id: "llama3" }] },
          { id: "loop_cleared", name: "LocalCleared", base_url: "http://localhost:11434/v1", is_enabled: true, is_accessible: true, has_api_key: false, clear_api_key: true, models: [{ id: "llama3" }] },
          { id: "remote_nokey", name: "RemoteNoKey", base_url: "https://api.example.com/v1", is_enabled: true, is_accessible: true, has_api_key: false, clear_api_key: false, models: [{ id: "m1" }] },
        ];
        try {
          const ddIds = getDropdownProviders().map((p) => p.id);
          assert(ddIds.includes("loop_ok"), "keyless loopback provider must appear in dropdown");
          assert(!ddIds.includes("loop_cleared"), "explicitly cleared loopback key stays excluded");
          assert(!ddIds.includes("remote_nokey"), "keyless remote provider stays excluded");
        } finally {
          state.providers = origProviders;
        }

        const origGetConv = window.pywebview.api.get_conversation;
        window.pywebview.api.get_conversation = async (cid) => ({
          ok: true,
          data: { id: cid, title: "Rollback", system_prompt: "", max_context_messages: 30, messages: [], token_stats: null },
          error: null,
        });
        const tab = createTabObject({ conversationId: "c_rb", providerId: "openai", modelId: "gpt-5" });
        state.tabs = [tab];
        state.activeTabId = tab.id;
        state.splitTabIds = [tab.id];
        renderActivePanes();
        await new Promise((r) => setTimeout(r, 20));

        const pane = el.panesContainer.querySelector(`.chat-pane[data-tab-id="${tab.id}"]`);
        const input = document.getElementById(`input-${tab.id}`);
        const msgBox = document.getElementById(`messages-${tab.id}`);
        input.value = "Draft to preserve";
        const origSend = window.pywebview.api.send_message;
        window.pywebview.api.send_message = async () => ({ ok: true, data: { error: "Simulated validation error" }, error: null });
        try {
          await sendMessageFromPane(pane, tab);
          assertEqual(msgBox.querySelectorAll(".user-message-row").length, 0, "optimistic user row rolled back on send failure");
          assertEqual(input.value, "Draft to preserve", "unsent prompt restored to textarea on failure");
          assertEqual(el.appDialogModal.classList.contains("open"), true, "error dialog opened");
          el.appDialogOkBtn.click();

          onStreamEvent({
            type: "token_stats_updated",
            tab_id: tab.id,
            conversation_id: "c_rb",
            token_stats: { per_model: [{ provider_id: "openai", model_id: "gpt-5", prompt_tokens: 33, completion_tokens: 12, cached_tokens: 0, cache_miss_tokens: 33, cache_hit_rate: 0, total_tokens: 45, cost: 0 }], grand_total: { total_tokens: 45, prompt_tokens: 33, completion_tokens: 12, cached_tokens: 0, cache_miss_tokens: 33, cache_hit_rate: 0, total_cost: 0, google_search_requests: 0 } },
          });
          assertEqual(tab.tokenStats.grand_total.total_tokens, 45, "token_stats_updated refreshes stats after error");
          assertEqual(getComputedStyle(pane.querySelector(".token-stats-details")).overflowX, "auto", "stats breakdown must scroll horizontally");
        } finally {
          window.pywebview.api.get_conversation = origGetConv;
          window.pywebview.api.send_message = origSend;
        }
      }],

      ["test_stage1_web_search_out_of_box_and_gemini_toggle", async () => {
        const origSettings = { ...state.settings };
        state.settings.use_gemini_web_search = "false";
        try {
          const ddgAvail = getWebSearchAvailability();
          assertEqual(ddgAvail.available, true, "web search must be available out of box with no Gemini key");

          const tab = createTabObject({ providerId: "openai", modelId: "gpt-5" });
          state.tabs = [tab];
          state.activeTabId = tab.id;
          state.splitTabIds = [tab.id];
          renderActivePanes();
          const wsBtn = document.getElementById(`web-search-btn-${tab.id}`);
          assertEqual(wsBtn.disabled, false, "Web Search toggle must be enabled for non-Gemini models by default");

          const banner = document.createElement("div");
          renderToolStatusBanner(banner, { status: "done", tool: "web_search", ok: true, provider_used: "duckduckgo", results_count: 3 });
          assert(banner.textContent.includes("Web search complete (3 results)"), "DDG status banner text must display result count");

          state.masterSettingsTab = "websearch";
          openSettingsModal();
          const geminiToggle = document.getElementById("setting-use-gemini-web-search");
          assert(Boolean(geminiToggle), "Use Gemini Google Search toggle must render in Settings -> Web Search");
          assertEqual(geminiToggle.checked, false, "Use Gemini Google Search toggle must default to unchecked");

          geminiToggle.checked = true;
          geminiToggle.dispatchEvent(new Event("change"));
          saveWebSearchTabInputs();
          assertEqual(state.settingsBuffer.settings.use_gemini_web_search, "true", "toggling updates buffered setting");
          const modalText = el.settingsTabContent.textContent || "";
          assert(modalText.includes("NO API KEY"), "enabling Gemini search without Gemini key surfaces NO API KEY status");
          el.settingsModal.classList.remove("open");
        } finally {
          state.settings = origSettings;
          state.masterSettingsTab = "general";
        }
      }],

      ["test_phase4_markdown_multi_backtick_katex_bg_collapse_and_error_cleanup", async () => {
        const host = document.createElement("div");
        const md = [
          "Math with brackets: $$f[x](y) + \\frac{1}{2}$$",
          "",
          "Inline ``code with `tick` inside`` ok",
          "",
          "````markdown",
          "```js",
          "const price = '$a$';",
          "```",
          "````",
          "",
          '<span class="katex"><a href="https://evil.example" style="position:fixed;top:0">spoof</a></span>',
        ].join("\n");
        host.innerHTML = renderMarkdownWithEnhancements(md, { isStreaming: false });
        assert(!host.innerHTML.includes("@@CIT_"), "no placeholder token may leak");
        assert(Boolean(host.querySelector("span.katex-display-block")), "block math with brackets must render KaTeX");
        const spoofLink = host.querySelector('a[href="https://evil.example"]');
        assert(!(spoofLink?.getAttribute("style") || "").includes("fixed"), "standalone non-KaTeX tags must not get position:fixed");

        // Background tab thinking auto-collapses when content arrives while tab unmounted
        const bgTab = createTabObject({ id: "t_bg", title: "BG Tab", providerId: "openai", modelId: "gpt-5" });
        const fgTab = createTabObject({ id: "t_fg", title: "FG Tab", providerId: "openai", modelId: "gpt-5" });
        state.tabs = [fgTab, bgTab];
        state.activeTabId = fgTab.id;
        state.splitTabIds = [fgTab.id];
        renderActivePanes();

        onStreamEvent({ type: "start", tab_id: bgTab.id, conversation_id: "c_bg", stream_id: "s_bg", provider_id: "openai", model_id: "gpt-5", thinking_level: "medium" });
        onStreamEvent({ type: "thinking_chunk", tab_id: bgTab.id, conversation_id: "c_bg", stream_id: "s_bg", chunk: "Silent reasoning..." });
        onStreamEvent({ type: "content_chunk", tab_id: bgTab.id, conversation_id: "c_bg", stream_id: "s_bg", chunk: "Final answer." });
        assertEqual(bgTab.hasAutoCollapsedThinking, true, "background tab must mark thinking auto-collapsed when content streams");
        assertEqual(bgTab.isActivelyThinking, false, "background tab must clear active thinking pulse on content");

        // Empty-output error row cleanup leaves zero empty message shells on start/error
        state.activeTabId = fgTab.id;
        onStreamEvent({ type: "start", tab_id: fgTab.id, conversation_id: "c_fg", stream_id: "s_fg", provider_id: "openai", model_id: "gpt-5", thinking_level: "none" });
        onStreamEvent({ type: "error", tab_id: fgTab.id, conversation_id: "c_fg", stream_id: "s_fg", error: "Network fail" });
        const fgMsgs = document.getElementById(`messages-${fgTab.id}`);
        const banners = fgMsgs.querySelectorAll(".stream-error-banner");
        assertEqual(banners.length, 1, "error banner must render once");
        assertEqual(banners[0].parentElement.querySelector(".assistant-header-badge"), null, "empty-output error must not leak empty model badge shell");
      }],
    ];

    const results = [];
    for (const [name, fn] of tests) {
      try {
        await fn();
        results.push({ name, ok: true });
      } catch (err) {
        results.push({ name, ok: false, error: String(err && err.stack ? err.stack : err) });
      }
    }

      sessionStorage.setItem("__unit_results__", JSON.stringify(results));
      window.location.href = "/__csp_app_e2e__.html";
    } catch (bootErr) {
      window.__reportBootError(bootErr && bootErr.stack ? bootErr.stack : bootErr);
    }
  </script>
"""


class TestFrontendBehavioralUI(unittest.TestCase):
    def test_r1_modular_codebase_structure(self):
        """Verify R1 modular split of app.js, db.py, and streamer.py into clean focused modules."""
        repo_root = UI_ROOT.parent.parent.parent
        app_js_lines = len((UI_ROOT / "app.js").read_text(encoding="utf-8").splitlines())
        db_py_lines = len((repo_root / "src" / "chatint" / "db.py").read_text(encoding="utf-8").splitlines())
        streamer_py_lines = len((repo_root / "src" / "chatint" / "streamer.py").read_text(encoding="utf-8").splitlines())

        self.assertLess(app_js_lines, 700, f"app.js should be modular entry point, got {app_js_lines} lines")
        self.assertLess(db_py_lines, 200, f"db.py should be clean facade, got {db_py_lines} lines")
        self.assertLess(streamer_py_lines, 200, f"streamer.py should be clean facade, got {streamer_py_lines} lines")

        expected_js_modules = [
            "state.js",
            "api.js",
            "dialogs.js",
            "markdown.js",
            "panes.js",
            "sidebar.js",
            "settings.js",
            "streaming.js",
        ]
        for mod_name in expected_js_modules:
            self.assertTrue((UI_ROOT / "js" / mod_name).is_file(), f"Missing ES module js/{mod_name}")

    def test_r8_browser_es_modules_sanitizer_katex_and_streaming_state(self):
        """Execute behavioral DOM, sanitizer, KaTeX, and streaming tests in headless Edge Chromium."""
        edge_bin = _find_edge_binary()
        if not edge_bin:
            self.skipTest("Headless Chromium/Edge binary not found on host.")

        received_payload: dict = {}
        request_paths: list[str] = []
        done_event = threading.Event()

        class _TestHandler(http.server.SimpleHTTPRequestHandler):
            extensions_map = {
                **http.server.SimpleHTTPRequestHandler.extensions_map,
                ".js": "text/javascript; charset=utf-8",
                ".mjs": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".html": "text/html; charset=utf-8",
                ".woff2": "font/woff2",
            }

            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(UI_ROOT), **kwargs)

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                request_paths.append(self.path)
                clean_p = self.path.split("?", 1)[0]
                if clean_p == "/__test_runner__.html":
                    body = _build_runner_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if clean_p == "/__csp_app_e2e__.html":
                    body = _build_csp_e2e_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if clean_p == "/__csp_mock_api.js":
                    body = CSP_MOCK_API_JS.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if clean_p == "/__csp_e2e_check.js":
                    body = CSP_E2E_CHECK_JS.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                super().do_GET()

            def do_POST(self):
                request_paths.append(f"POST {self.path}")
                if self.path == "/__results__":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length)
                    received_payload.update(json.loads(raw.decode("utf-8")))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
                    done_event.set()
                    return
                self.send_response(404)
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        profile_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        proc = None
        stderr_text = ""
        try:
            url = f"http://127.0.0.1:{port}/__test_runner__.html"
            cmd = [
                edge_bin,
                "--headless",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--no-proxy-server",
                f"--user-data-dir={profile_dir.name}",
                url,
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            finished = done_event.wait(timeout=15.0)
            if not finished and proc.poll() is not None:
                _, err_bytes = proc.communicate(timeout=2.0)
                stderr_text = (err_bytes or b"").decode("utf-8", errors="replace")
            self.assertTrue(
                finished,
                f"Timed out waiting for headless Edge test runner. Requests={request_paths}, exit={proc.poll()}, stderr={stderr_text[:500]}",
            )
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                for stream in (proc.stdout, proc.stderr):
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass
            server.shutdown()
            server.server_close()
            profile_dir.cleanup()

        if "boot_error" in received_payload:
            self.fail(f"Frontend test runner failed during module boot:\n{received_payload['boot_error']}")

        results = received_payload.get("results", [])
        self.assertGreaterEqual(len(results), 15, f"Expected >= 15 frontend tests, got {results}")
        failures = [r for r in results if not r.get("ok")]
        if failures:
            formatted = "\n\n".join(f"[{f['name']}]\n{f.get('error')}" for f in failures)
            self.fail(f"{len(failures)} frontend behavioral test(s) failed:\n{formatted}")

    def test_stage2_workspace_timeline_and_approval_ui(self):
        edge_bin = _find_edge_binary()
        if not edge_bin:
            self.skipTest("Microsoft Edge/Chromium binary not available for headless Stage 2 UI tests.")

        stage2_mock_api_js = r"""
window.__stage2ApprovalCalls = [];
window.__stage2ConvUpdates = [];
window.__stage2ReversalCalls = [];
window.__stage2RenameCalls = [];
window.__stage2GlobalAgentsMd = "Initial global rule";
window.__stage2SavedAgentsMd = [];
window.__stage2CspViolations = [];
document.addEventListener("securitypolicyviolation", (e) => {
  window.__stage2CspViolations.push(`${e.violatedDirective}:${e.blockedURI}`);
});
const __stage2Factory = new Function("fn", "return function() { return fn.apply(this, arguments); };");
window.pywebview = {
  api: {
    get_initial_data: __stage2Factory(async () => ({
      ok: true,
      error: null,
      data: {
        providers: [
          {
            id: "openai",
            name: "OpenAI",
            base_url: "https://api.openai.com/v1",
            is_enabled: true,
            has_api_key: true,
            api_key_mask: "sk-s2••••1234",
            sync_status: "ready",
            sync_error: "",
            is_accessible: true,
            fetched_model_ids: ["gpt-5"],
            models: [{ id: "gpt-5", name: "gpt-5", input_price: 1.0, cached_input_price: 0.1, output_price: 5.0 }],
          },
        ],
        settings: {
          theme: "dark",
          global_system_prompt: "Helpful",
          default_provider: "openai",
          default_model: "gpt-5",
          default_thinking: "medium",
          use_gemini_web_search: "false",
          default_workspace_dir: "",
          default_agent_mode: "manual",
          max_chat_size_mb: "50",
          max_total_chats_size_mb: "2048",
          max_chat_assets_size_mb: "100",
        },
        conversations: [
          {
            id: "conv_s2_large",
            title: "Large Architecture Chat",
            system_prompt: "",
            max_context_messages: 30,
            is_imported: false,
            is_auto_named: true,
            workspace_dir: "",
            agent_mode: "manual",
            db_size_bytes: 46 * 1024 * 1024,
            message_count: 14,
            updated_at: 1700000100,
          },
          {
            id: "conv_s2_small",
            title: "Small Quick Chat",
            system_prompt: "",
            max_context_messages: 30,
            is_imported: false,
            is_auto_named: true,
            workspace_dir: "",
            agent_mode: "manual",
            db_size_bytes: 120 * 1024,
            message_count: 2,
            updated_at: 1700000050,
          },
        ],
        tabs_state: null,
        google_search_totals: { month: "2026-11", monthly: 0, all_time: 0 },
        web_search_models: [],
      },
    })),
    get_storage_summary: __stage2Factory(async () => {
      const deleted = window.__stage2DeletedIds || [];
      const list = [
        { id: "conv_s2_large", title: "Large Architecture Chat", db_size_bytes: 46 * 1024 * 1024, message_count: 14, updated_at: 1700000100 },
        { id: "conv_s2_small", title: "Small Quick Chat", db_size_bytes: 120 * 1024, message_count: 2, updated_at: 1700000050 },
      ].filter((c) => !deleted.includes(c.id));
      return {
        ok: true,
        error: null,
        data: {
          total_bytes: list.reduce((a, b) => a + b.db_size_bytes, 0),
          chat_count: list.length,
          max_chat_size_mb: "50",
          max_total_chats_size_mb: "2048",
          conversations: list,
        },
      };
    }),
    delete_conversation: __stage2Factory(async (convId) => {
      window.__stage2DeletedIds = window.__stage2DeletedIds || [];
      window.__stage2DeletedIds.push(convId);
      return { ok: true, data: { success: true, deleted: true }, error: null };
    }),
    get_media_asset: __stage2Factory(async (convId, filename) => {
      if (String(filename).includes("missing")) {
        return { ok: true, error: null, data: { missing: true, filename } };
      }
      // 1x1 valid PNG / tiny bytes
      return {
        ok: true,
        error: null,
        data: {
          ok: true,
          filename,
          mime_type: filename.endsWith(".png") ? "image/png" : filename.endsWith(".wav") ? "audio/wav" : "video/mp4",
          size_bytes: 67,
          data_base64: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII=",
        },
      };
    }),
    save_media_asset: __stage2Factory(async (convId, filename) => {
      window.__stage2SavedMedia = window.__stage2SavedMedia || [];
      window.__stage2SavedMedia.push({ convId, filename });
      return { ok: true, error: null, data: { saved: true, path: `C:\\Downloads\\${filename}` } };
    }),
    get_conversation: __stage2Factory(async (convId) => ({
      ok: true,
      error: null,
      data: convId === "conv_accept_edits_test"
        ? {
            id: convId,
            title: "Accept Edits Chat",
            system_prompt: "",
            max_context_messages: 30,
            agent_mode: "accept-edits",
            workspace_dir: "C:\\Work\\repo",
            db_size_bytes: 512,
            messages: [],
            token_stats: null,
          }
        : convId === "conv_rev_ui"
        ? {
            id: convId,
            title: "File Reversal Chat",
            system_prompt: "",
            max_context_messages: 30,
            db_size_bytes: 1024,
            messages: [
              { id: "u_rev_1", role: "user", content: "Original prompt", created_at: 1700000090 },
              { id: "a_rev_1", role: "assistant", content: "Done", provider_id: "openai", model_id: "gpt-5", created_at: 1700000100 },
            ],
            token_stats: null,
          }
        : {
            id: convId,
            title: "Large Architecture Chat",
            system_prompt: "",
            max_context_messages: window.__stage2CustomMaxCtx || 30,
            db_size_bytes: 46 * 1024 * 1024,
            messages: [{ id: "m_lg_1", role: "assistant", content: "Large answer", created_at: 1700000100 }],
            token_stats: null,
          },
    })),
    get_pending_events: __stage2Factory(async () => ({ ok: true, data: [], error: null })),
    save_tabs_state: __stage2Factory(async () => ({ ok: true, data: { success: true }, error: null })),
    select_workspace_folder: __stage2Factory(async () => ({
      ok: true,
      data: { success: true, cancelled: false, path: "C:\\Work\\my_repo" },
      error: null,
    })),
    resolve_tool_approval: __stage2Factory(async (tabId, streamId, approvalId, decision) => {
      window.__stage2ApprovalCalls.push({ tabId, streamId, approvalId, decision });
      return { ok: true, data: { success: true, decision }, error: null };
    }),
    update_conversation_settings: __stage2Factory(async (convId, sysP, maxC, wsDir, mode) => {
      window.__stage2ConvUpdates.push({ convId, sysP, maxC, wsDir, mode });
      return { ok: true, data: { success: true }, error: null };
    }),
    rename_conversation: __stage2Factory(async (convId, title) => {
      window.__stage2RenameCalls.push({ convId, title });
      return { ok: true, data: { success: true, title }, error: null };
    }),
    get_global_agents_md: __stage2Factory(async () => ({
      ok: true,
      data: { path: "data/AGENTS.md", content: window.__stage2GlobalAgentsMd, exists: true, max_bytes: 32768 },
      error: null,
    })),
    save_global_agents_md: __stage2Factory(async (content) => {
      window.__stage2GlobalAgentsMd = content;
      window.__stage2SavedAgentsMd.push(content);
      return { ok: true, data: { success: true, path: "data/AGENTS.md", bytes_written: content.length }, error: null };
    }),
    save_settings: __stage2Factory(async (provs, settings, wsModels) => {
      window.__stage2SavedProviders = provs;
      return { ok: true, data: { success: true, providers: provs, web_search_models: wsModels }, error: null };
    }),
    preview_file_reversal: __stage2Factory(async (convId, msgId, includeSelf) => ({
      ok: true,
      error: null,
      data: {
        has_changes: true,
        op_count: 2,
        files: [
          { rel_path: "src/b.py", action: "Delete created file", step_count: 1, conflict: false, conflict_reason: "" },
          { rel_path: "src/a.py", action: "Restore previous contents", step_count: 2, conflict: true, conflict_reason: "Modified on disk after AI edit" },
        ],
      },
    })),
    regenerate_message: __stage2Factory(async (_tabId, convId, msgId, _p, _m, _t, _ws, sid, _ag, _wsDir, _mode, reversalMode) => {
      window.__stage2ReversalCalls.push({ op: "regen", convId, msgId, reversalMode });
      return { ok: true, data: { success: true, stream_id: sid }, error: null };
    }),
    edit_message: __stage2Factory(async (_tabId, convId, msgId, content, _p, _m, _t, _ws, sid, _ag, _wsDir, _mode, reversalMode) => {
      window.__stage2ReversalCalls.push({ op: "edit", convId, msgId, content, reversalMode });
      return { ok: true, data: { success: true, stream_id: sid, user_message: { id: msgId, role: "user", content } }, error: null };
    }),
  },
};
"""

        stage2_check_js = r"""
function assert(cond, msg) {
  if (!cond) throw new Error(msg || "Assertion failed");
}
async function run() {
  const results = [];
  async function test(name, fn) {
    try {
      await fn();
      results.push({ name, ok: true });
    } catch (e) {
      results.push({ name, ok: false, error: (e && e.stack) || String(e) });
    }
  }
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  for (let i = 0; i < 40 && !(window.ChatInt && window.ChatInt.state.tabs.length > 0); i++) {
    await wait(25);
  }
  assert(window.ChatInt && window.ChatInt.state.tabs.length > 0, "App failed to boot initial tab");

  await test("independent_toggles_and_workspace_picker", async () => {
    const tab = window.ChatInt.state.tabs[0];
    const wsBtn = document.getElementById(`web-search-btn-${tab.id}`);
    const agBtn = document.getElementById(`agent-mode-btn-${tab.id}`);
    const polBtn = document.getElementById(`agent-policy-btn-${tab.id}`);
    const folderBtn = document.getElementById(`workspace-btn-${tab.id}`);
    const folderLbl = document.getElementById(`workspace-label-${tab.id}`);
    const clearBtn = document.getElementById(`workspace-clear-btn-${tab.id}`);
    assert(wsBtn && agBtn && polBtn && folderBtn && folderLbl && clearBtn, "Missing Stage 2 toolbar buttons");
    assert(polBtn.style.display === "none", "Manual/Auto pill should be hidden while Agent is OFF");
    assert(folderLbl.textContent === "No Workspace", "Initial workspace label mismatch");

    agBtn.click();
    assert(tab.agentEnabled === true, "Agent click must turn Agent ON");
    assert(tab.webSearchEnabled === false, "Agent toggle must NOT turn Web Search ON");
    assert(polBtn.style.display !== "none" && polBtn.textContent.trim() === "Manual", "Policy pill should show Manual");

    polBtn.click();
    assert(tab.agentMode === "accept-edits" && polBtn.textContent.trim() === "Accept Edits", "Policy pill should toggle Manual -> Accept Edits");
    polBtn.click();
    assert(tab.agentMode === "auto" && polBtn.textContent.trim() === "Auto", "Policy pill should toggle Accept Edits -> Auto");
    polBtn.click();
    assert(tab.agentMode === "manual" && polBtn.textContent.trim() === "Manual", "Policy pill should toggle Auto -> Manual");

    folderBtn.click();
    await wait(30);
    assert(tab.workspaceDir === "C:\\Work\\my_repo", "Workspace picker should set tab.workspaceDir");
    assert(folderLbl.textContent === "my_repo", "Workspace label should show basename my_repo");
    assert(clearBtn.style.display !== "none", "Clear button should appear when per-tab workspace set");

    clearBtn.click();
    assert(tab.workspaceDir === "", "Clear button should reset per-tab override");
    assert(folderLbl.textContent === "No Workspace", "Workspace label should reset to No Workspace");
  });

  await test("settings_global_workspace_fallback", async () => {
    document.getElementById("global-settings-btn").click();
    await wait(20);
    const browseBtn = document.getElementById("browse-default-workspace-btn");
    const wsInput = document.getElementById("setting-default-workspace-dir");
    const modeSel = document.getElementById("setting-default-agent-mode");
    const agentsMdInput = document.getElementById("setting-global-agents-md");
    assert(browseBtn && wsInput && modeSel && agentsMdInput, "Settings -> General should render workspace, mode & global AGENTS.md controls");
    assert(Array.from(modeSel.options).some((o) => o.value === "accept-edits"), "Default Agent Mode select must include accept-edits");
    await wait(30);
    assert(agentsMdInput.value === "Initial global rule", `Expected global AGENTS.md loaded, got: ${agentsMdInput.value}`);
    agentsMdInput.value = "Updated global AGENTS rule";
    agentsMdInput.dispatchEvent(new Event("input"));
    browseBtn.click();
    await wait(25);
    assert(wsInput.value === "C:\\Work\\my_repo", "Browse should fill setting-default-workspace-dir");
    document.getElementById("save-settings-btn").click();
    await wait(35);
    assert(window.__stage2SavedAgentsMd.includes("Updated global AGENTS rule"), "Saving Settings must persist edited global AGENTS.md");
    const tab = window.ChatInt.state.tabs[0];
    const folderLbl = document.getElementById(`workspace-label-${tab.id}`);
    assert(folderLbl.textContent === "my_repo", "Tabs without override should reflect updated Global Default Workspace");
  });

  await test("live_timeline_approval_card_rerender_and_done", async () => {
    const tab = window.ChatInt.state.tabs[0];
    const { onStreamEvent, renderActivePanes } = window.ChatInt;
    onStreamEvent({ type: "start", tab_id: tab.id, stream_id: "s2_stream", provider_id: "openai", model_id: "gpt-5", thinking_level: "none" });
    onStreamEvent({ type: "tool_status", tab_id: tab.id, stream_id: "s2_stream", call_id: "c1", tool: "read_file", status: "running", summary: "Reading src/app.py", args_preview: "src/app.py" });
    onStreamEvent({ type: "tool_status", tab_id: tab.id, stream_id: "s2_stream", call_id: "c1", tool: "read_file", status: "done", summary: "Read src/app.py (1-20)", args_preview: "src/app.py", duration_ms: 45 });
    onStreamEvent({
      type: "tool_approval_required",
      tab_id: tab.id,
      stream_id: "s2_stream",
      approval_id: "apr_1",
      call_id: "c2",
      tool: "edit_file",
      path: "src/app.py",
      summary: "Edit src/app.py",
      diff: "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new",
    });

    // Trigger full pane re-render while awaiting approval; card and timeline must survive
    renderActivePanes();
    const timelineSlot = document.getElementById(`live-tool-timeline-${tab.id}`);
    const approvalSlot = document.getElementById(`live-approval-slot-${tab.id}`);
    assert(timelineSlot && timelineSlot.querySelector(".tool-timeline-step"), "Live timeline steps missing after renderActivePanes");
    assert(approvalSlot && approvalSlot.querySelector(".tool-approval-card"), "Approval card missing after renderActivePanes");
    assert(approvalSlot.querySelector(".diff-line.add")?.textContent === "+new", "Added diff line mismatch");
    assert(approvalSlot.querySelector(".diff-line.del")?.textContent === "-old", "Deleted diff line mismatch");

    const editPromoteBtn = approvalSlot.querySelector(".approval-auto-btn");
    assert(editPromoteBtn && editPromoteBtn.textContent.includes("Accept-Edits"), "File edit approval card must offer Switch Tab to Accept-Edits");
    editPromoteBtn.click();
    await wait(25);
    assert(window.__stage2ApprovalCalls.length === 1, "Approval RPC not sent");
    assert(window.__stage2ApprovalCalls[0].decision === "allow_edits_tab", "Expected allow_edits_tab decision on file edit card");

    onStreamEvent({ type: "agent_mode_changed", tab_id: tab.id, stream_id: "s2_stream", agent_mode: "accept-edits" });
    assert(tab.agentMode === "accept-edits", "Tab mode should promote to accept-edits on agent_mode_changed");
    assert(document.getElementById(`agent-policy-btn-${tab.id}`).textContent.trim() === "Accept Edits", "UI pill should show Accept Edits");

    // Now test run_command approval card + Switch Tab to Auto + exit_code badge
    onStreamEvent({
      type: "tool_approval_required",
      tab_id: tab.id,
      stream_id: "s2_stream",
      approval_id: "apr_cmd_1",
      call_id: "c3",
      tool: "run_command",
      category: "workspace_command",
      command: "uv run pytest -q",
      cwd: "src",
      shell: "pwsh",
      timeout_seconds: 30,
      summary: "Run command: uv run pytest -q",
    });
    await wait(20);
    assert(approvalSlot.querySelector(".approval-cmd-preview")?.textContent.includes("uv run pytest -q"), "Command approval card must show command preview");
    const cmdPromoteBtn = approvalSlot.querySelector(".approval-auto-btn");
    assert(cmdPromoteBtn && cmdPromoteBtn.textContent.includes("Auto"), "Command approval card must offer Switch Tab to Auto");
    cmdPromoteBtn.click();
    await wait(25);
    assert(window.__stage2ApprovalCalls[1].decision === "allow_all_tab", "Expected allow_all_tab decision on run_command card");

    onStreamEvent({ type: "agent_mode_changed", tab_id: tab.id, stream_id: "s2_stream", agent_mode: "auto" });
    assert(tab.agentMode === "auto", "Tab mode should promote to Auto on agent_mode_changed");
    assert(document.getElementById(`agent-policy-btn-${tab.id}`).textContent.trim() === "Auto", "UI pill should show Auto");

    onStreamEvent({ type: "tool_status", tab_id: tab.id, stream_id: "s2_stream", call_id: "c3", tool: "run_command", status: "done", summary: "Command exited (0)", result_preview: "5 passed", exit_code: 0, duration_ms: 120 });
    await wait(20);
    assert(timelineSlot.querySelector(".tool-exit-badge.ok")?.textContent.trim() === "exit 0", "Timeline must render exit 0 badge for run_command");

    onStreamEvent({ type: "content_chunk", tab_id: tab.id, stream_id: "s2_stream", chunk: "Updated file cleanly." });
    onStreamEvent({
      type: "done",
      tab_id: tab.id,
      stream_id: "s2_stream",
      message: {
        id: "msg_s2_1",
        role: "assistant",
        content: "Updated file cleanly.",
        thinking_content: "",
        provider_id: "openai",
        model_id: "gpt-5",
        thinking_level: "none",
        prompt_tokens: 10,
        completion_tokens: 4,
        cached_tokens: 0,
        duration_ms: 210,
        tool_trace: [
          { call_id: "c1", tool: "read_file", status: "done", summary: "Read src/app.py (1-20)", duration_ms: 45 },
          { call_id: "c2", tool: "edit_file", status: "done", summary: "Edited src/app.py", diff: "-old\n+new", duration_ms: 15 },
        ],
      },
    });

    const msgRow = document.querySelector(`[data-msg-id="msg_s2_1"]`);
    assert(msgRow, "Final message row not rendered");
    const acc = msgRow.querySelector(".tool-timeline-accordion");
    assert(acc && acc.classList.contains("collapsed"), "Final timeline should default to collapsed");
    assert(acc.textContent.includes("Used 2 tools"), "Header summary should report Used 2 tools");
    acc.querySelector(".tool-timeline-header").click();
    assert(!acc.classList.contains("collapsed"), "Clicking timeline header should expand it");
  });

  await test("storage_quotas_presets_large_chats_and_quota_banner", async () => {
    // Open Large Architecture Chat and verify >=85% quota warning banner appears
    const firstItem = document.querySelector(".conversation-item");
    assert(firstItem, "Expected seeded conversation in sidebar");
    firstItem.click();
    await wait(60);
    const tab = window.ChatInt.state.tabs.find((t) => t.id === window.ChatInt.state.activeTabId);
    const banner = document.getElementById(`quota-banner-${tab.id}`);
    assert(banner && banner.style.display === "flex", "Expected >=85% quota banner when db_size_bytes >= 46 MB");

    // Open Settings -> General and verify Storage & Quotas presets + No limit + Large Chats manager
    document.getElementById("global-settings-btn").click();
    await wait(60);
    const maxChatSel = document.getElementById("setting-max-chat-size-mb");
    const maxAssetsSel = document.getElementById("setting-max-chat-assets-mb");
    const maxTotalSel = document.getElementById("setting-max-total-chats-mb");
    const summaryEl = document.getElementById("storage-usage-summary-val");
    const listEl = document.getElementById("storage-large-chats-list");
    assert(maxChatSel && maxAssetsSel && maxTotalSel && summaryEl && listEl, "Missing Storage & Quotas UI controls");
    assert(summaryEl.textContent.includes("2 chats"), `Unexpected storage summary text: ${summaryEl.textContent}`);
    assert(Array.from(maxChatSel.options).some((o) => o.value === "0" && o.textContent.includes("No limit")), "Missing No limit option on per-chat select");
    assert(Array.from(maxAssetsSel.options).some((o) => o.value === "100" && o.textContent.includes("100 MB")), "Missing 100 MB default option on per-chat assets select");
    assert(Array.from(maxTotalSel.options).some((o) => o.value === "0" && o.textContent.includes("No limit")), "Missing No limit option on total select");
    assert(listEl.querySelectorAll(".storage-chat-row").length === 2, "Expected 2 rows in Manage Large Chats");

    const delBtn = listEl.querySelector('.storage-chat-delete-btn[data-conv-id="conv_s2_small"]');
    assert(delBtn, "Expected Delete button for conv_s2_small");
    delBtn.click();
    await wait(30);
    const confirmOk = document.getElementById("app-dialog-ok-btn");
    assert(confirmOk, "Expected confirm OK button");
    confirmOk.click();
    await wait(60);
    assert(!window.ChatInt.state.conversations.some((c) => c.id === "conv_s2_small"), "Deleted chat must leave state.conversations");
    assert(listEl.querySelectorAll(".storage-chat-row").length === 1, "Manage Large Chats should re-render with 1 remaining row");

    maxChatSel.value = "0";
    maxChatSel.dispatchEvent(new Event("change"));
    maxAssetsSel.value = "250";
    maxAssetsSel.dispatchEvent(new Event("change"));
    maxTotalSel.value = "5120";
    maxTotalSel.dispatchEvent(new Event("change"));
    document.getElementById("save-settings-btn").click();
    await wait(50);
    assert(window.ChatInt.state.settings.max_chat_size_mb === "0", "Saved max_chat_size_mb should become 0 (No limit)");
    assert(window.ChatInt.state.settings.max_chat_assets_size_mb === "250", "Saved max_chat_assets_size_mb should become 250");
    assert(window.ChatInt.state.settings.max_total_chats_size_mb === "5120", "Saved max_total_chats_size_mb should become 5120");
    const liveBanner = document.getElementById(`quota-banner-${tab.id}`);
    assert(liveBanner && liveBanner.style.display === "none", "Quota banner must hide once switched to No limit");
  });

  await test("inline_media_cards_live_chunk_and_csp", async () => {
    const tab = window.ChatInt.state.tabs.find((t) => t.id === window.ChatInt.state.activeTabId);
    tab.conversationId = "conv_s2_large";
    const { onStreamEvent } = window.ChatInt;
    onStreamEvent({
      type: "start",
      tab_id: tab.id,
      conversation_id: "conv_s2_large",
      stream_id: "s2_media_stream",
      provider_id: "gemini",
      model_id: "gemini-2.5-flash-image",
      thinking_level: "none",
    });
    const imgItem = { id: "img_1", filename: "img_1.png", mime_type: "image/png", kind: "image", size_bytes: 67, label: "Cat" };
    const audItem = { id: "aud_1", filename: "aud_1.wav", mime_type: "audio/wav", kind: "audio", size_bytes: 67, label: "" };
    const vidItem = { id: "vid_1", filename: "vid_1.mp4", mime_type: "video/mp4", kind: "video", size_bytes: 67, label: "" };
    const pdfItem = { id: "file_1", filename: "file_1.pdf", mime_type: "application/pdf", kind: "file", size_bytes: 2048, label: "" };
    const missItem = { id: "img_miss", filename: "img_missing.png", mime_type: "image/png", kind: "image", size_bytes: 67, label: "" };

    onStreamEvent({
      type: "media_chunk",
      tab_id: tab.id,
      conversation_id: "conv_s2_large",
      stream_id: "s2_media_stream",
      media: imgItem,
    });
    await wait(50);
    assert(Boolean(document.querySelector(`#live-media-${tab.id} img.msg-media-img`)), "Live media_chunk must render <img>");

    onStreamEvent({
      type: "done",
      tab_id: tab.id,
      conversation_id: "conv_s2_large",
      stream_id: "s2_media_stream",
      message: {
        id: "msg_media_1",
        conversation_id: "conv_s2_large",
        role: "assistant",
        content: "",
        provider_id: "gemini",
        model_id: "gemini-2.5-flash-image",
        thinking_level: "none",
        media: [imgItem, audItem, vidItem, pdfItem, missItem],
      },
      token_stats: null,
      db_size_bytes: 1024,
      was_aborted: false,
    });
    await wait(80);

    const row = document.querySelector('[data-msg-id="msg_media_1"]');
    assert(Boolean(row), "Final media message row must exist");
    assert(Boolean(row.querySelector("img.msg-media-img")), "Must render inline <img>");
    assert(Boolean(row.querySelector("audio.msg-media-audio[controls]")), "Must render <audio controls>");
    assert(Boolean(row.querySelector("video.msg-media-video[controls]")), "Must render <video controls>");
    assert(Boolean(row.querySelector(".msg-media-file-card")), "Must render downloadable file card for PDF");
    assert(Boolean(row.querySelector(".msg-media-missing")), "Must render unavailable placeholder for missing asset");

    const pdfSaveBtn = row.querySelector('.msg-media-file-card .msg-media-save-btn');
    assert(Boolean(pdfSaveBtn), "PDF card must have Save button");
    pdfSaveBtn.click();
    await wait(40);
    assert(
      (window.__stage2SavedMedia || []).some((x) => x.filename === "file_1.pdf"),
      "Clicking Save must invoke save_media_asset RPC"
    );
    const cspList = Array.isArray(window.__stage2CspViolations) ? window.__stage2CspViolations : [];
    assert(cspList.length === 0, `CSP violations on media cards: ${cspList.join(", ")}`);
    assert(row.querySelectorAll("i[data-lucide]").length === 0, "Zero unrendered lucide icons allowed in media cards");
  });

  await test("file_reversal_modal_edit_regen_and_search_clear", async () => {
    const searchInput = document.getElementById("conv-search-input");
    const clearBtn = document.getElementById("conv-search-clear-btn");
    assert(searchInput && clearBtn, "Expected sidebar search input & clear button");
    searchInput.value = "Large";
    searchInput.dispatchEvent(new Event("input"));
    assert(clearBtn.style.display !== "none", "Search clear button must appear when query non-empty");
    clearBtn.click();
    assert(searchInput.value === "" && clearBtn.style.display === "none", "Clicking clear must empty query and hide button");

    const tab = window.ChatInt.state.tabs.find((t) => t.id === window.ChatInt.state.activeTabId);
    const msgs = document.getElementById(`messages-${tab.id}`);
    msgs.innerHTML = "";
    tab.conversationId = "conv_rev_ui";
    const userRow = document.createElement("div");
    userRow.className = "message-row user-message-row";
    userRow.dataset.msgId = "u_rev_1";
    userRow._rawContent = "Original prompt";
    userRow.innerHTML = `<div class="user-bubble">Original prompt</div><div class="user-actions"><button type="button" class="user-action-btn edit-msg-btn">Edit</button><button type="button" class="user-action-btn copy-msg-btn">Copy</button></div>`;
    const asstRow = document.createElement("div");
    asstRow.className = "message-row assistant-message-row";
    asstRow.dataset.msgId = "a_rev_1";
    asstRow.innerHTML = `<div class="assistant-markdown-content"><p>Done</p></div><div class="assistant-actions"><button type="button" class="assistant-action-btn copy-msg-btn">Copy</button><button type="button" class="assistant-action-btn regen-msg-btn">Regenerate</button></div>`;
    msgs.appendChild(userRow);
    msgs.appendChild(asstRow);

    // Cancel path on Regenerate keeps dialog items and aborts safely
    window.ChatInt.renderActivePanes();
    await wait(60);
    const revTab = window.ChatInt.state.tabs.find((t) => t.id === window.ChatInt.state.activeTabId);
    const regenBtn = document.querySelector(".regen-msg-btn");
    assert(regenBtn, "Expected Regenerate button");
    regenBtn.click();
    await wait(30);
    const modal = document.getElementById("app-dialog-modal");
    const details = document.getElementById("app-dialog-details");
    assert(modal.classList.contains("open"), "File reversal dialog must open on Regenerate");
    assert(details.textContent.includes("src/b.py") && details.textContent.includes("src/a.py"), "Dialog must list bottom-up files");
    assert(details.textContent.includes("Modified on disk"), "Dialog must surface external conflict warning");
    document.getElementById("app-dialog-cancel-btn").click();
    await wait(25);
    assert(window.__stage2ReversalCalls.length === 0 && !revTab.isStreaming, "Cancel must abort regenerate cleanly");

    // Revert Files & Proceed on Regenerate sends fileReversalMode === "revert"
    regenBtn.click();
    await wait(30);
    document.getElementById("app-dialog-ok-btn").click();
    await wait(40);
    assert(window.__stage2ReversalCalls.some((c) => c.op === "regen" && c.reversalMode === "revert"), "Regenerate OK must pass revert");

    // Keep Files & Proceed on Edit sends fileReversalMode === "keep"
    window.ChatInt.onStreamEvent({ type: "done", tab_id: revTab.id, conversation_id: revTab.conversationId, stream_id: revTab.activeStreamId, message: { id: "a_rev_2", role: "assistant", content: "Second", provider_id: "openai", model_id: "gpt-5", thinking_level: "none" } });
    await wait(25);
    const editBtn = document.querySelector(".edit-msg-btn");
    assert(editBtn, "Expected Edit button on user row");
    editBtn.click();
    await wait(20);
    const editTa = document.querySelector(".user-bubble.editing textarea");
    editTa.value = "Edited prompt";
    document.querySelector(".save-edit-btn").click();
    await wait(30);
    assert(document.getElementById("app-dialog-modal").classList.contains("open"), "File reversal dialog must open on Edit Save");
    document.getElementById("app-dialog-alt-btn").click();
    await wait(40);
    assert(window.__stage2ReversalCalls.some((c) => c.op === "edit" && c.reversalMode === "keep"), "Edit Keep must pass keep");

    // Error Retry prompts file reversal and sends fileReversalMode === "revert"
    window.ChatInt.onStreamEvent({ type: "error", tab_id: revTab.id, conversation_id: revTab.conversationId, stream_id: revTab.activeStreamId, error: "Transient fail" });
    await wait(20);
    const retryBtn = document.querySelector(".stream-error-retry-btn");
    assert(retryBtn, "Expected Retry button on error banner");
    retryBtn.click();
    await wait(30);
    assert(document.getElementById("app-dialog-modal").classList.contains("open"), "File reversal dialog must open on Error Retry");
    document.getElementById("app-dialog-ok-btn").click();
    await wait(40);
    assert(window.__stage2ReversalCalls.filter((c) => c.op === "edit" && c.reversalMode === "revert").length >= 1, "Error Retry Revert must pass revert");
  });

  await test("audit_ui_regressions_markdown_retry_approval_settings_incremental", async () => {
    const mdMod = await import("./js/markdown.js");
    // #3: Unmatched </div> in markdown must not truncate following paragraphs
    const html3 = mdMod.renderMarkdownWithEnhancements("First para\n\n</div>\n\nSecond para");
    assert(html3.includes("First para") && html3.includes("Second para"), `Truncated markdown output: ${html3}`);

    const tab = window.ChatInt.state.tabs.find((t) => t.id === window.ChatInt.state.activeTabId);
    tab.conversationId = "conv_rev_ui";
    tab.activeStreamId = null;
    tab.isStreaming = false;
    const sid = "stream_audit_ui_1";
    window.ChatInt.onStreamEvent({ type: "start", tab_id: tab.id, conversation_id: tab.conversationId, stream_id: sid, provider_id: "openai", model_id: "gpt-5", thinking_level: "none" });
    // #33: Multi-paragraph streaming populates incremental committed + tail containers
    window.ChatInt.onStreamEvent({ type: "content_chunk", tab_id: tab.id, conversation_id: tab.conversationId, stream_id: sid, chunk: "Paragraph one.\n\nParagraph two." });
    await wait(90);
    const liveRow = document.getElementById(`live-msg-${tab.id}`);
    const committedEl = liveRow && liveRow.querySelector(".live-md-committed");
    const tailEl = liveRow && liveRow.querySelector(".live-md-tail");
    assert(committedEl && tailEl, "Expected incremental markdown containers during streaming");
    assert(committedEl.textContent.includes("Paragraph one"), `Expected committed prefix, got: ${committedEl.textContent}`);
    assert(tailEl.textContent.includes("Paragraph two"), `Expected tail text, got: ${tailEl.textContent}`);

    // #5 (UI): Terminal tool_status clears stale approval card
    window.ChatInt.onStreamEvent({
      type: "tool_approval_required",
      tab_id: tab.id,
      conversation_id: tab.conversationId,
      stream_id: sid,
      approval_id: "ap_stale_1",
      call_id: "call_stale_1",
      tool: "write_file",
      summary: "write_file: x.txt",
    });
    await wait(20);
    assert(tab.pendingApproval && document.querySelector(".tool-approval-card"), "Expected approval card rendered");
    window.ChatInt.onStreamEvent({
      type: "tool_status",
      tab_id: tab.id,
      conversation_id: tab.conversationId,
      stream_id: sid,
      call_id: "call_stale_1",
      tool: "write_file",
      status: "denied",
      summary: "Approval timed out.",
    });
    await wait(20);
    assert(!tab.pendingApproval && !document.querySelector(".tool-approval-card"), "Terminal tool_status must dismiss approval card");

    // #4: Mid-stream error followed by token_stats_updated replacing partialRow still allows Retry
    window.ChatInt.onStreamEvent({ type: "error", tab_id: tab.id, conversation_id: tab.conversationId, stream_id: sid, error: "Socket dropped" });
    await wait(20);
    window.ChatInt.onStreamEvent({
      type: "token_stats_updated",
      tab_id: tab.id,
      conversation_id: tab.conversationId,
      stream_id: sid,
      message: { id: "a_partial_upgraded", role: "assistant", content: "Paragraph one.\n\nParagraph two.", provider_id: "openai", model_id: "gpt-5", thinking_level: "none" },
      token_stats: null,
    });
    await wait(25);
    const upgradedRow = document.querySelector('.message-row[data-msg-id="a_partial_upgraded"]');
    assert(upgradedRow, "Expected partialRow to be upgraded with persisted msg id");
    const retryBtn2 = upgradedRow.querySelector(".stream-error-retry-btn");
    assert(retryBtn2, "Expected Retry button to be moved onto upgraded partialRow");
    const prevEdits = window.__stage2ReversalCalls.filter((c) => c.op === "edit").length;
    retryBtn2.click();
    await wait(30);
    assert(document.getElementById("app-dialog-modal").classList.contains("open"), "Retry click after partial upgrade must open reversal dialog");
    document.getElementById("app-dialog-alt-btn").click();
    await wait(40);
    assert(
      window.__stage2ReversalCalls.filter((c) => c.op === "edit").length === prevEdits + 1,
      `Expected Retry after partialRow replacement to re-submit prompt via edit_message, calls=${JSON.stringify(window.__stage2ReversalCalls)}`
    );

    // #29 & #31: Context slider allows up to 500 and saving unchanged title does not call rename_conversation
    const slider = document.getElementById("conv-context-slider");
    assert(slider && Number(slider.max) === 500, `Expected conv-context-slider max=500, got ${slider && slider.max}`);
    const sidebarMod = await import("./js/sidebar.js");
    tab.conversationId = "conv_s2_large";
    window.__stage2CustomMaxCtx = 250;
    window.__stage2RenameCalls.length = 0;
    await sidebarMod.openConvSettingsModal(tab);
    assert(Number(slider.value) === 250, `Slider must preserve max_context_messages=250, got ${slider.value}`);
    document.getElementById("save-conv-settings-btn").click();
    await wait(40);
    assert(window.__stage2RenameCalls.length === 0, `Expected no rename_conversation when title unchanged, got ${JSON.stringify(window.__stage2RenameCalls)}`);
  });

  await test("bug_audit_frontend_regressions_accept_edits_clear_key_markdown_isolation", async () => {
    const mdMod = await import("./js/markdown.js");
    const panesMod = await import("./js/panes.js");
    const settingsMod = await import("./js/settings.js");
    const { state } = window.ChatInt;

    // 1. Wikipedia parenthesized URL & code-block KaTeX protection & <mstyle> retention
    const wikiHtml = mdMod.renderMarkdownWithEnhancements(
      "See [Python](https://en.wikipedia.org/wiki/Python_(programming_language)) and `inline\n$x+1$\nspan`.\n\n" +
      "1. Step:\n    ```bash\n    sed 's/\\(foo\\)/bar/' file.txt\n    ```\n\n" +
      "Indented example:\n\n    const z = $a + b$;\n\n" +
      "$$\\textcolor{red}{x} + y$$"
    );
    const mdTmp = document.createElement("div");
    mdTmp.innerHTML = wikiHtml;
    const codeTextAll = Array.from(mdTmp.querySelectorAll("code")).map((n) => n.textContent).join("\n");
    const katexInsideCode = mdTmp.querySelector("pre .katex, code .katex");
    assert(wikiHtml.includes('href="https://en.wikipedia.org/wiki/Python_(programming_language)"'), `Broken Wikipedia link: ${wikiHtml}`);
    assert(!wikiHtml.includes("@@CIT_"), `Leaked placeholder in markdown: ${wikiHtml}`);
    assert(!katexInsideCode, `KaTeX leaked into code block/span: ${wikiHtml}`);
    assert(codeTextAll.includes("sed 's/\\(foo\\)/bar/' file.txt"), `Code block missing sed content: ${wikiHtml}`);
    assert(codeTextAll.includes("inline $x+1$ span"), `Inline code span missing or KaTeX corrupted: ${wikiHtml}`);
    assert(codeTextAll.includes("const z = $a + b$;"), `Indented code block corrupted by KaTeX: ${wikiHtml}`);
    assert(wikiHtml.includes("<mstyle"), `Expected <mstyle> preserved in KaTeX MathML: ${wikiHtml}`);

    // 2. openConversationInNewTab respects inheritContext: false
    const curActive = state.tabs.find((t) => t.id === state.activeTabId);
    curActive.agentEnabled = true;
    curActive.webSearchEnabled = true;
    const importedTab = panesMod.openConversationInNewTab(
      { id: "conv_imp_iso", title: "Imported", agent_mode: "manual", workspace_dir: "" },
      curActive,
      { inheritContext: false }
    );
    assert(importedTab && !importedTab.agentEnabled && !importedTab.webSearchEnabled, "Imported tab must not inherit agentEnabled/webSearchEnabled");

    // 3. populatePaneContent preserves accept-edits agent_mode across reload
    importedTab.conversationId = "conv_accept_edits_test";
    importedTab.agentMode = "manual";
    panesMod.renderActivePanes();
    await wait(40);
    assert(importedTab.agentMode === "accept-edits", `Expected accept-edits preserved on load, got ${importedTab.agentMode}`);

    // 4. Late start event for recentlyDeletedConvIds is ignored without locking isStreaming
    importedTab.conversationId = null;
    importedTab.isStreaming = false;
    importedTab.activeStreamId = null;
    state.recentlyDeletedConvIds.add("conv_deleted_late");
    window.ChatInt.onStreamEvent({
      type: "start",
      tab_id: importedTab.id,
      conversation_id: "conv_deleted_late",
      stream_id: "s_late_deleted",
      provider_id: "openai",
      model_id: "gpt-5",
    });
    assert(!importedTab.isStreaming && !importedTab.conversationId, "Late start for deleted conv must be ignored");

    // 5. Clear Key -> type draft -> erase -> Save keeps clear_api_key: true
    state.providers[0].has_api_key = true;
    settingsMod.openSettingsModal();
    document.getElementById("master-tab-providers").click();
    await wait(15);
    const clearBtn = document.getElementById("clear-api-key-btn");
    assert(clearBtn, "Expected Clear Key button");
    clearBtn.click();
    await wait(15);
    const keyInp = document.getElementById("prov-api-key-input");
    keyInp.value = "sk-draft";
    settingsMod.saveActiveProviderInputs();
    keyInp.value = "";
    settingsMod.saveActiveProviderInputs();
    window.__stage2SavedProviders = null;
    document.getElementById("save-settings-btn").click();
    await wait(40);
    assert(
      Array.isArray(window.__stage2SavedProviders) && window.__stage2SavedProviders[0].clear_api_key === true,
      `Expected clear_api_key=true after Clear Key + draft erase, got ${JSON.stringify(window.__stage2SavedProviders && window.__stage2SavedProviders[0])}`
    );

    // 6. 0 accessible providers clears stale tab.providerId and tab.modelId
    state.providers.forEach((p) => { p.is_accessible = false; p.is_enabled = false; });
    importedTab.providerId = "openai";
    importedTab.modelId = "gpt-5";
    panesMod.syncAllPaneModelDropdowns();
    assert(!importedTab.providerId && !importedTab.modelId, "Expected stale providerId/modelId cleared when 0 providers accessible");
  });

  await fetch("/__report", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ results }),
  });
}
run().catch(async (err) => {
  await fetch("/__report", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ boot_error: (err && err.stack) || String(err) }),
  });
});
"""

        raw_index = (UI_ROOT / "index.html").read_text(encoding="utf-8")
        stage2_html = raw_index.replace(
            '<script type="module" src="app.js"></script>',
            '<script src="__s2_mock_api.js"></script>\n  <script type="module" src="app.js"></script>\n  <script type="module" src="__s2_check.js"></script>',
        )
        done_event = threading.Event()
        received_payload = {}

        class _Stage2Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                if self.path == "/__report":
                    length = int(self.headers.get("Content-Length", "0") or 0)
                    body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                    received_payload.update(json.loads(body))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    done_event.set()
                    return
                self.send_error(404)

            def do_GET(self):
                req_path = self.path.split("?", 1)[0].lstrip("/")
                if req_path in ("", "__stage2.html"):
                    data = stage2_html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if req_path == "__s2_mock_api.js":
                    data = stage2_mock_api_js.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if req_path == "__s2_check.js":
                    data = stage2_check_js.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                candidate = (UI_ROOT / req_path).resolve()
                if not candidate.is_relative_to(UI_ROOT.resolve()) or not candidate.is_file():
                    self.send_error(404)
                    return
                ext = candidate.suffix.lower()
                ctype = {
                    ".js": "application/javascript; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".html": "text/html; charset=utf-8",
                    ".woff2": "font/woff2",
                    ".ttf": "font/ttf",
                    ".png": "image/png",
                }.get(ext, "application/octet-stream")
                data = candidate.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stage2Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        profile_dir = tempfile.TemporaryDirectory(prefix="chatint_s2_edge_")
        proc = None
        try:
            proc = subprocess.Popen(
                [
                    edge_bin,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    f"--user-data-dir={profile_dir.name}",
                    f"http://127.0.0.1:{port}/__stage2.html",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            finished = done_event.wait(timeout=20.0)
            self.assertTrue(finished, "Timed out waiting for Stage 2 headless Edge runner")
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                for stream in (proc.stdout, proc.stderr):
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass
            server.shutdown()
            server.server_close()
            profile_dir.cleanup()

        if "boot_error" in received_payload:
            self.fail(f"Stage 2 UI test runner boot error:\n{received_payload['boot_error']}")
        results = received_payload.get("results", [])
        self.assertEqual(len(results), 8, f"Expected 8 Stage 2 UI tests, got {results}")
        failures = [r for r in results if not r.get("ok")]
        if failures:
            self.fail("\n\n".join(f"[{f['name']}]\n{f.get('error')}" for f in failures))


if __name__ == "__main__":
    unittest.main()
