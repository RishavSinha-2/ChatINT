# Contributing to ChatInt

Thanks for your interest in contributing to **ChatInt**! Bug reports, targeted improvements, and well-tested pull requests are welcome.

---

## Prerequisites

- **OS:** Windows 10 / 11 (Edge WebView2 Runtime is required to run the desktop app and the headless Edge frontend test suite)
- **Python:** 3.14+ managed via [`uv`](https://docs.astral.sh/uv/)
- **No Node.js required:** The frontend uses native ES modules and bundled offline libraries under `src/chatint/ui/assets/`

---

## Local Setup

```powershell
git clone https://github.com/RishavSinha-2/ChatINT.git
cd ChatINT
uv sync --all-groups
uv run chatint
```

To verify your environment before making changes, run the full test suite:

```powershell
uv run python -m unittest discover -s tests -v
```

---

## Where to Make Common Changes

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full module map. Quick pointers:

| Goal | Primary Files |
| --- | --- |
| Expose a new JS-callable backend RPC | Add name to `PUBLIC_RPC_METHODS` and implement `@_guarded_rpc` on `DesktopBridge` in `src/chatint/bridge.py`; call via `callApi(...)` in `src/chatint/ui/js/api.js` |
| Add or update an LLM provider adapter | `src/chatint/providers/` (`base.py`, `openai_adapter.py`, `anthropic_adapter.py`, `gemini_adapter.py`) and `src/chatint/client_manager.py` |
| Add or modify an agent / web tool | `src/chatint/tools/registry.py`, `workspace_tools.py`, `command_tools.py`, or `web_tools.py` |
| Modify tabs, split panes, or streaming UI | `src/chatint/ui/js/panes.js`, `streaming.js`, `state.js`, and `src/chatint/ui/style.css` |
| Modify Settings, Sidebar, or Modals | `src/chatint/ui/js/settings.js`, `sidebar.js`, `dialogs.js`, and `src/chatint/ui/index.html` |
| Change SQLite schema or storage behavior | `src/chatint/storage/connection.py` (with sequential migration + `.bak` snapshot) and the relevant `*_repo.py` |

---

## Running Tests

ChatInt uses Python's built-in `unittest` framework:

```powershell
# Full backend + headless Edge frontend suite
uv run python -m unittest discover -s tests -v

# Targeted suites
uv run python -m unittest tests/test_frontend_ui.py -v
uv run python -m unittest tests/test_db_recovery.py -v
uv run python -m unittest tests/test_paths.py tests/test_single_instance.py -v
```

### Optional Live `.exe` Smoke Test
After building locally with `uv run python packaging/build_release.py` (ensure no `ChatInt` window is currently running):

```powershell
$env:CHATINT_RUN_EXE_SMOKE = "1"
uv run python -m unittest tests/test_dist_exe.py -v
```

---

## Coding & Security Guidelines

- **Keep changes minimal and focused:** One clear purpose per pull request; avoid introducing new external dependencies when stdlib or existing packages cover the need.
- **No frontend build step:** Keep `src/chatint/ui/` pure HTML, CSS, and vanilla ES modules. Do not introduce bundlers, Node toolchains, or remote CDN links (the app must remain offline-safe under its CSP).
- **Respect security boundaries:**
  - Every new RPC must be listed in `PUBLIC_RPC_METHODS` and decorated with `@_guarded_rpc`.
  - Never store API keys or secrets in SQLite, `data/`, or logs—keep secrets exclusively in DPAPI-encrypted `.env` via `src/chatint/storage/secrets.py`.
  - Preserve workspace path containment in `workspace_tools.py`, secret scrubbing in `command_tools.py` / `logging_setup.py`, and SSRF guards in `web_tools.py`.
- **Check both themes on UI edits:** Verify any CSS or markup changes in both dark (`:root`) and light (`[data-theme="light"]`) themes, as well as compact multi-pane layouts.
- **Keep local runtime data out of Git:** Never commit `.env`, personal `data/conversations/`, or `data/logs/`.

---

## Submitting a Pull Request

1. Fork the repository and create a branch from `main`.
2. Add or update unit/UI tests covering your change.
3. Run `uv run python -m unittest discover -s tests -v` and confirm everything passes.
4. Open a pull request describing **what** changed, **why**, and how you verified it (include screenshots for UI changes).

<sub>**Release maintainers:** Version strings must stay in sync across <code>pyproject.toml</code>, <code>src/chatint/__init__.py</code>, and <code>packaging/ChatInt.iss</code> before tagging <code>vX.Y.Z</code>—GitHub Actions enforces parity automatically.</sub>
