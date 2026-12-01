/**
 * FIFO-queued custom modal dialogs, theme switcher, and clipboard feedback helpers.
 */

import { callApi } from "./api.js";
import { el, escapeHtml, renderIcons, state } from "./state.js";

let activeDialogResolve = null;
const dialogQueue = [];

function _drainDialogQueue() {
  if (activeDialogResolve || dialogQueue.length === 0 || !el.appDialogModal) return;
  const next = dialogQueue.shift();
  activeDialogResolve = next.resolve;
  next.openFn();
}

function _enqueueDialog(openFn) {
  return new Promise((resolve) => {
    dialogQueue.push({ openFn, resolve });
    _drainDialogQueue();
  });
}

export function closeAppDialog(result) {
  if (!el.appDialogModal) return;
  el.appDialogModal.classList.remove("open");
  if (el.appDialogDetails) {
    el.appDialogDetails.style.display = "none";
    el.appDialogDetails.innerHTML = "";
  }
  if (el.appDialogInput) el.appDialogInput.onkeydown = null;
  if (el.appDialogCancelBtn) el.appDialogCancelBtn.onclick = null;
  if (el.appDialogAltBtn) {
    el.appDialogAltBtn.style.display = "none";
    el.appDialogAltBtn.onclick = null;
  }
  if (el.appDialogOkBtn) el.appDialogOkBtn.onclick = null;
  if (activeDialogResolve) {
    const resolve = activeDialogResolve;
    activeDialogResolve = null;
    resolve(result);
  }
  if (dialogQueue.length > 0) {
    setTimeout(_drainDialogQueue, 10);
  }
}

function _resetStandardDialogChrome() {
  if (el.appDialogDetails) {
    el.appDialogDetails.style.display = "none";
    el.appDialogDetails.innerHTML = "";
  }
  if (el.appDialogAltBtn) {
    el.appDialogAltBtn.style.display = "none";
    el.appDialogAltBtn.onclick = null;
  }
}

export function showNoticeDialog(message) {
  return _enqueueDialog(() => {
    _resetStandardDialogChrome();
    el.appDialogMessage.textContent = message;
    el.appDialogInput.style.display = "none";
    el.appDialogInput.onkeydown = null;
    el.appDialogCancelBtn.style.display = "none";
    el.appDialogCancelBtn.onclick = () => closeAppDialog(true);
    el.appDialogOkBtn.textContent = "OK";
    el.appDialogOkBtn.className = "btn-primary";
    el.appDialogModal.classList.add("open");
    setTimeout(() => el.appDialogOkBtn.focus(), 20);

    el.appDialogOkBtn.onclick = () => closeAppDialog(true);
  });
}

export function showConfirmDialog(message, confirmLabel = "Delete", isDanger = true) {
  return _enqueueDialog(() => {
    _resetStandardDialogChrome();
    el.appDialogMessage.textContent = message;
    el.appDialogInput.style.display = "none";
    el.appDialogInput.onkeydown = null;
    el.appDialogCancelBtn.style.display = "inline-flex";
    el.appDialogCancelBtn.textContent = "Cancel";
    el.appDialogOkBtn.textContent = confirmLabel;
    el.appDialogOkBtn.className = isDanger ? "btn-danger" : "btn-primary";
    el.appDialogModal.classList.add("open");
    setTimeout(() => el.appDialogOkBtn.focus(), 20);

    el.appDialogCancelBtn.onclick = () => closeAppDialog(false);
    el.appDialogOkBtn.onclick = () => closeAppDialog(true);
  });
}

export function showPromptDialog(message, defaultValue = "", placeholder = "") {
  return _enqueueDialog(() => {
    _resetStandardDialogChrome();
    el.appDialogMessage.textContent = message;
    el.appDialogInput.style.display = "block";
    el.appDialogInput.value = defaultValue || "";
    el.appDialogInput.placeholder = placeholder || "";
    el.appDialogCancelBtn.style.display = "inline-flex";
    el.appDialogCancelBtn.textContent = "Cancel";
    el.appDialogOkBtn.textContent = "OK";
    el.appDialogOkBtn.className = "btn-primary";
    el.appDialogModal.classList.add("open");
    setTimeout(() => {
      el.appDialogInput.focus();
      el.appDialogInput.select();
    }, 20);

    const submitPrompt = () => closeAppDialog(el.appDialogInput.value);
    el.appDialogCancelBtn.onclick = () => closeAppDialog(null);
    el.appDialogOkBtn.onclick = submitPrompt;
    el.appDialogInput.onkeydown = (e) => {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        submitPrompt();
      }
    };
  });
}

export function showFileReversalDialog(previewData, actionLabel = "Regenerate response") {
  return _enqueueDialog(() => {
    _resetStandardDialogChrome();
    const files = Array.isArray(previewData?.files) ? previewData.files : [];
    const opCount = Number(previewData?.op_count || files.length || 0);
    el.appDialogMessage.textContent =
      `${actionLabel} removes messages that modified ${files.length} workspace file${files.length === 1 ? "" : "s"} ` +
      `(${opCount} operation${opCount === 1 ? "" : "s"}). Revert those file changes bottom-up to this message?`;
    el.appDialogInput.style.display = "none";
    el.appDialogInput.onkeydown = null;

    if (el.appDialogDetails) {
      el.appDialogDetails.innerHTML = `<div class="file-reversal-list">${files
        .map((f) => {
          const stepsText = Number(f.step_count || 1) > 1 ? ` (${f.step_count} steps)` : "";
          const conflictHtml = f.conflict
            ? `<div class="file-reversal-conflict">${escapeHtml(
                f.conflict_reason || "File changed on disk since last AI edit"
              )}</div>`
            : "";
          return `
            <div class="file-reversal-item${f.conflict ? " has-conflict" : ""}">
              <div class="file-reversal-row">
                <code class="file-reversal-path">${escapeHtml(f.rel_path || "")}</code>
                <span class="file-reversal-action">${escapeHtml((f.action || "Restore") + stepsText)}</span>
              </div>
              ${conflictHtml}
            </div>`;
        })
        .join("")}</div>`;
      el.appDialogDetails.style.display = "block";
    }

    el.appDialogCancelBtn.style.display = "inline-flex";
    el.appDialogCancelBtn.textContent = "Cancel";
    el.appDialogCancelBtn.onclick = () => closeAppDialog("cancel");

    if (el.appDialogAltBtn) {
      el.appDialogAltBtn.style.display = "inline-flex";
      el.appDialogAltBtn.textContent = "Keep Files & Proceed";
      el.appDialogAltBtn.onclick = () => closeAppDialog("keep");
    }

    el.appDialogOkBtn.textContent = "Revert Files & Proceed";
    el.appDialogOkBtn.className = "btn-danger";
    el.appDialogOkBtn.onclick = () => closeAppDialog("revert");

    el.appDialogModal.classList.add("open");
    setTimeout(() => el.appDialogOkBtn.focus(), 20);
  });
}

export function applyTheme(theme, { persistState = true } = {}) {
  if (persistState) {
    state.settings.theme = theme;
  }
  document.documentElement.setAttribute("data-theme", theme);
  const hljsThemeLink = document.getElementById("hljs-theme");
  if (hljsThemeLink) {
    hljsThemeLink.href = theme === "light" ? "assets/github.min.css" : "assets/github-dark.min.css";
  }
  if (el.themeToggleBtn) {
    const iconName = theme === "light" ? "sun" : "moon";
    el.themeToggleBtn.innerHTML = `<i data-lucide="${iconName}" id="theme-icon" style="width: 16px; height: 16px;"></i>`;
    renderIcons(el.themeToggleBtn);
    el.themeIcon = document.getElementById("theme-icon");
  } else if (el.themeIcon) {
    el.themeIcon.setAttribute("data-lucide", theme === "light" ? "sun" : "moon");
    renderIcons(document);
  }
}

export function toggleTheme() {
  const nextTheme = state.settings.theme === "dark" ? "light" : "dark";
  applyTheme(nextTheme);
  callApi("set_theme", nextTheme);
}

function fallbackCopy(text, cb) {
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    if (cb) cb();
  } catch (e) {
    console.warn("[fallbackCopy] Failed:", e);
  }
}

export function copyText(text, btnElement) {
  function showFeedback() {
    if (!btnElement) return;
    // Preserve original icon/label across rapid double-clicks (fixes NEW-L1)
    if (btnElement._origHtml === undefined) {
      btnElement._origHtml = btnElement.innerHTML;
    }
    if (btnElement._copyTimer) {
      clearTimeout(btnElement._copyTimer);
      btnElement._copyTimer = null;
    }
    btnElement.innerHTML =
      '<i data-lucide="check" style="width: 11px; height: 11px; color: #34a853;"></i> <span style="color: #34a853;">Copied!</span>';
    renderIcons(btnElement);
    btnElement._copyTimer = setTimeout(() => {
      btnElement._copyTimer = null;
      btnElement.innerHTML = btnElement._origHtml;
      renderIcons(btnElement);
    }, 1800);
  }

  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(showFeedback).catch(() => {
      fallbackCopy(text, showFeedback);
    });
  } else {
    fallbackCopy(text, showFeedback);
  }
}

export function getFocusableElements(root) {
  if (!root) return [];
  const selector = 'a[href], button:not(:disabled), input:not(:disabled):not([type="hidden"]), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';
  return Array.from(root.querySelectorAll(selector)).filter((node) => {
    if (node.closest('[style*="display: none"], [style*="display:none"], [hidden]')) return false;
    const st = window.getComputedStyle ? window.getComputedStyle(node) : null;
    return !st || (st.display !== "none" && st.visibility !== "hidden");
  });
}

export function getTopmostOpenModal() {
  const openModals = Array.from(document.querySelectorAll(".modal-overlay.open"));
  if (openModals.length === 0) return null;
  openModals.sort((a, b) => {
    const za = Number(window.getComputedStyle(a).zIndex || 0) || 0;
    const zb = Number(window.getComputedStyle(b).zIndex || 0) || 0;
    return za - zb;
  });
  return openModals[openModals.length - 1];
}

export function trapFocusInTopModal(e) {
  const topModal = getTopmostOpenModal();
  if (!topModal) return false;
  const focusables = getFocusableElements(topModal);
  if (focusables.length > 0) {
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) {
      if (!topModal.contains(active) || active === first) {
        e.preventDefault();
        last.focus();
      }
    } else if (!topModal.contains(active) || active === last) {
      e.preventDefault();
      first.focus();
    }
  }
  return true;
}

export function setupModalFocusManagement() {
  if (typeof MutationObserver !== "function") return;
  document.querySelectorAll(".modal-overlay").forEach((overlay) => {
    let wasOpen = overlay.classList.contains("open");
    let openerEl = null;
    new MutationObserver(() => {
      const isOpen = overlay.classList.contains("open");
      if (isOpen && !wasOpen) {
        const active = document.activeElement;
        if (active instanceof HTMLElement && !overlay.contains(active)) {
          openerEl = active;
        }
        const ensureEntryFocus = () => {
          if (overlay.classList.contains("open") && !overlay.contains(document.activeElement)) {
            const focusables = getFocusableElements(overlay);
            if (focusables.length > 0) focusables[0].focus();
          }
        };
        if (typeof requestAnimationFrame === "function") requestAnimationFrame(ensureEntryFocus);
        else setTimeout(ensureEntryFocus, 20);
      } else if (!isOpen && wasOpen) {
        if (openerEl && openerEl.isConnected && !openerEl.disabled) {
          openerEl.focus();
        } else {
          const topRemaining = getTopmostOpenModal();
          if (topRemaining) {
            const focusables = getFocusableElements(topRemaining);
            if (focusables.length > 0) focusables[0].focus();
          } else {
            const activeInput = state.activeTabId ? document.getElementById(`input-${state.activeTabId}`) : null;
            if (activeInput) activeInput.focus();
            else if (el.globalSettingsBtn) el.globalSettingsBtn.focus();
          }
        }
        openerEl = null;
      }
      wasOpen = isOpen;
    }).observe(overlay, { attributes: true, attributeFilter: ["class"] });
  });
}
