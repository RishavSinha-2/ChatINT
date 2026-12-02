# ChatInt 🚀

A minimalist, multi-tab, multi-provider desktop chat interface built with **Python**, **pywebview** (Windows Edge WebView2), and native SDKs for **OpenAI**, **Anthropic**, and **Google Gemini**.

---

## ✨ Features

- **Native Desktop Application**: Standalone native window powered entirely by Python via `uv` (no Node.js or npm required).
- **Multi-Tab Workspace with Up to 5 Side-by-Side Split Panes**:
  - Open unlimited conversation tabs (`Ctrl+T` to open a tab, `Ctrl+W` to close).
  - Side-by-side **Split View (`Ctrl+\`)**: Open up to **5 tabs side-by-side simultaneously** with a responsive compact layout that keeps toolbars and headers legible across 1–5 panes.
  - **Branch Active Tab to Split Pane (`Ctrl+Shift+=`)**: Duplicate the current conversation into a new side-by-side pane to compare prompts or models.
  - **Reorderable Split Panes**: Move and swap tab positions horizontally (`<` and `>` buttons in pane headers) at any time.
- **Smart Conversation Persistence, Search, Import/Export & Auto-Naming**:
  - New tabs start as clean drafts and are **not** saved to history until there is at least one full question-and-answer exchange.
  - Once the response completes, a concise title is automatically generated from your prompt and the chat appears in the clearable left sidebar search/history list.
  - **Import & Export**: Import conversations from `.json` or `.md` files and export any chat as Markdown or JSON (preserving token ledgers, cost breakdowns, and agent tool traces).
  - Rename, duplicate/branch, or delete chats at any time via the sidebar or **Conversation Settings** (custom system prompt, `1–500` context message window, per-chat workspace folder override, and 3-mode agent policy).
- **Streamlined Settings (General, Providers & Web Search)**:
  - Three master tabs: **General**, **Providers**, and **Web Search**.
  - Under **General**: theme/appearance toggles, workspace path defaults, the Global **`AGENTS.md`** instruction editor (`data/AGENTS.md`), **Storage & Quotas** presets (`No limit` or configurable per-chat / total-chats size presets), live storage usage stats, **Manage Large Chats** (one-click Export & Delete), and diagnostic log access.
  - Under **Providers**: native SDK support for **Anthropic** (`anthropic` SDK) and **Gemini** (`google-genai` SDK) with automatic endpoint management, plus configurable endpoints for OpenAI, OpenRouter, DeepSeek, Ollama, or **`+ Add Provider`** for any OpenAI-compatible API (with custom provider display names across badges/stats and keyless support for local/loopback endpoints).
  - Buffered Settings modal edits with explicit **Save**, write-only masked `.env` API key management, **`Fetch from Endpoint`** verification, and **`Auto add`** for up to 5 models per provider.
  - Under **Web Search**: DuckDuckGo works out of the box with zero API key setup, plus optional Gemini-grounded Google Search fallback with web search request tracking.
- **Dynamic Startup Verification & Model Dropdown Mirroring**:
  - At startup, verifies configured providers and available models in the background while preserving your previously configured models and pricing.
  - The model selection dropdown directly mirrors the configured models list.
  - **Dynamic Thinking Selector**: The thinking dropdown automatically hides when a non-thinking model is selected and appears only for models that support reasoning.
- **ChatGPT / Gemini Style "Thinking Process"**:
  - Live collapsible thinking accordion displaying reasoning tokens or `<think>` tags with real-time status and animations.
- **Web Search, Image Search & Workspace Agent Mode (`AGENTS.md`, 3 Policies & File Reversal)**:
  - Per-tab Web Search toggle (DuckDuckGo by default or Gemini Google Search fallback) with live status pills and inline `fetch_url` public-URL reading (with SSRF and response-size protections).
  - Per-tab **Agent Mode** toggle granting controlled access to workspace file tools (`list_dir`, `read_file`, `search_files`, `write_file`, `edit_file`, `delete_file`) and workspace-validated **`run_command`** (`powershell`/`cmd`) with a scrubbed subprocess environment (stripping `.env` and secret variables), inline expandable diff/output cards, and storage quota warning banners.
  - **Three Approval Policies**: **Manual** (reads auto-run; file edits/deletes and `run_command` ask for approval), **Accept Edits** (reads and workspace file writes/edits/deletes auto-run; `run_command` asks for approval), and **Auto** (all allowed workspace tools auto-run). *Note: `run_command` executes in a local OS shell without a VM/container sandbox, so keep **Manual** or **Accept Edits** as your default and reserve **Auto** mode for trusted workspaces.*
  - **Hierarchical `AGENTS.md` Instructions**: Automatically merges Global instructions (`data/AGENTS.md`), workspace-root `AGENTS.override.md` / `AGENTS.md`, and deepest-first scoped subdirectory `AGENTS.md` files for files inspected or modified during the turn.
  - **Bottom-Up Workspace File Reversal**: Regenerating, editing, or retrying an earlier message previews affected AI `write_file`/`edit_file`/`delete_file` changes, warns on external disk conflicts, and lets you choose **Revert Files & Proceed**, **Keep Files & Proceed**, or **Cancel** (side effects from `run_command` are not tracked by file reversal).
- **Offline Markdown, Code Highlighting & LaTeX**:
  - Rich Markdown streaming with hardened sanitization, fence/inline-code math isolation, nested lists, tables, blockquotes, and bundled local KaTeX math fonts (`file://` offline-safe).
  - Syntax-highlighted code blocks with language pills and one-click **Copy Code** buttons.
- **Per-Prompt Speed, Token & Cache Analytics**:
  - Displays per-prompt generation speed (`tok/s`) on standard responses and `Worked for Xs` duration metrics on Agent Mode replies directly alongside provider/model/token metadata.
  - Collapsible, horizontally scrollable statistics bar at the bottom of each tab pane showing input/output tokens, cache hits/misses, estimated cost per model, and Google Search usage.

---

## 📥 Installation

### 1. One-Line PowerShell Web Installer (Fastest & Recommended)
Install ChatInt seamlessly with zero setup and no SmartScreen warnings:

```powershell
irm https://is.gd/chatint | iex
```
*(Or via direct GitHub CDN: `irm https://raw.githubusercontent.com/RishavSinha-2/ChatINT/main/install.ps1 | iex`)*

This downloads the latest release, installs silently to `%LOCALAPPDATA%\Programs\ChatInt`, creates Start Menu and Desktop shortcuts, and registers standard uninstallation in Windows Settings.

---

### 2. Direct Downloads (GitHub Releases)
Grab the latest standalone release files directly from [GitHub Releases](https://github.com/RishavSinha-2/ChatINT/releases/latest):

* **[ChatInt-Setup-x64.exe](https://github.com/RishavSinha-2/ChatINT/releases/latest)** — Standard Windows installer (user-level, no admin/UAC required).
* **[ChatInt-Portable-v0.6.0.zip](https://github.com/RishavSinha-2/ChatINT/releases/latest)** — Zero-install portable edition (`ChatInt.exe` + self-contained `data/` directory).
* **[ChatInt.exe](https://github.com/RishavSinha-2/ChatINT/releases/latest)** — Standalone single-file Windows executable.

---

### 3. Windows Package Manager (WinGet)
*Submission under community review in [PR #480977](https://github.com/microsoft/winget-pkgs/pull/480977):*

```powershell
winget install chatint
```

---

## 🚀 Developer Quick Start

If running directly from the source code, ensure you have [uv](https://docs.astral.sh/uv/) installed:

### 1. Run ChatInt
```bash
uv run chatint
```
or:
```bash
uv run python -m chatint
```

### 2. Configure Providers & API Keys
Press `Ctrl+,` or click the **Settings** gear icon in the sidebar to enter your API keys, fetch endpoints, and configure models.

---

## ⌨️ Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Enter` | Send message |
| `Shift + Enter` | New line in message |
| `Ctrl + T` | Open new tab |
| `Ctrl + W` | Close active tab |
| `Ctrl + \` | Add side-by-side split pane (up to 5) |
| `Ctrl + Shift + =` | Branch active tab into a split pane |
| `Ctrl + ,` | Open Settings |
| `Escape` | Close any open modal or cancel inline message edit |

---

## 📦 Building from Source

To compile the standalone `.exe`, package the portable `.zip`, and (if Inno Setup 6 is installed) build the Windows installer locally:

```powershell
uv run python packaging/build_release.py
```

Pass `--require-installer` (or set `CHATINT_REQUIRE_INSTALLER=1`) to require Inno Setup (`ISCC.exe`). The script prepares a clean baseline database (preserving curated builtin models, pricing, and defaults while stripping any local chats, tab sessions, search counters, custom providers, and API keys), outputs the executable, portable archive, and installer into the local build output folder, and prints SHA-256 checksums for all artifacts.

---

## 🗂️ Data & Storage Architecture

ChatInt uses a hybrid two-tier SQLite storage architecture with deterministic path resolution, a sealed `pywebview` RPC bridge, and automatic self-healing:

* **Two-Tier SQLite Layout (`chatint.db` + `conversations/<conv_id>.db`)**:
  - **Global index (`data/chatint.db`)**: Stores configured providers, conversation metadata/counts/sizes, open tab sessions, app settings (including storage quotas), and Google Search usage counters.
  - **Per-conversation databases (`data/conversations/<conv_id>.db`, schema v2)**: Each conversation is isolated in its own SQLite database storing `conv_meta`, `messages` (including tool traces), `token_ledger`, and `file_undo_ops` (compressed pre-mutation snapshots for workspace file reversal) with incremental auto-vacuum so individual large chats stay fast and deleting a chat reclaims disk space immediately.
* **Installed Mode (`%LOCALAPPDATA%\Programs\ChatInt`)**:
  - Chat index, per-conversation databases, and global agent rules persist across updates under **`%APPDATA%\ChatInt\data\`** (`chatint.db`, `conversations/`, and `AGENTS.md`).
  - Provider API keys are encrypted at rest using Windows DPAPI in **`%APPDATA%\ChatInt\.env`**.
* **Portable Mode (Custom folder or alongside `data/`)**:
  - Completely self-contained next to `ChatInt.exe` in **`<exe_dir>\data\chatint.db`**, **`<exe_dir>\data\conversations\`**, **`<exe_dir>\data\AGENTS.md`**, and **`<exe_dir>\.env`**.
* **Database Self-Healing, Backwards Compatibility & Storage Quotas**:
  - Automatically checks SQLite integrity and runs sequential schema migrations (`v0`–`v5` → `v6`) with pre-migration `.bak` snapshots, seamlessly migrating older monolithic `chatint.db` databases into per-conversation `.db` files on first launch.
  - If corruption is detected in either `chatint.db` or a single conversation database, ChatInt quarantines only the affected file (`.corrupted.<timestamp>`), restores from an intact `.bak` backup if available, or cleanly recovers without affecting sibling chats.
  - Configurable **Storage & Quotas** presets (`No limit` or size presets per chat / across all chats) show per-pane warnings at 85% / 100% capacity and let you inspect, export, or delete large chats from **Settings → General**.
* **Diagnostic Logs**:
  - Rotating logs with automatic secret scrubbing are stored in `data/logs/chatint.log` (accessible directly via **Settings → General → Open Logs Folder**).

---

## 🧪 Running Tests

Run the automated backend, frontend, path resolution, and self-healing test suites with `uv`:

```bash
uv run python -m unittest discover -s tests -v
```

After building a local executable with `packaging/build_release.py`, you can also run the live GUI smoke test (ensure no live `ChatInt` window is open first):

```bash
CHATINT_RUN_EXE_SMOKE=1 uv run python -m unittest tests/test_dist_exe.py -v
```
