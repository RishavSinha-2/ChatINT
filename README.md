<p align="center">
  <img src="src/chatint/ui/assets/logo.png" width="104" alt="ChatInt logo">
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wordmark-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/wordmark-light.svg">
    <img src="docs/assets/wordmark-light.svg" width="200" alt="ChatInt">
  </picture>
</p>

<p align="center">
  <strong>A minimalist, split-pane desktop AI chat &amp; workspace agent for Windows.</strong><br>
  Native Python + WebView2 &middot; Up to 5 side-by-side panes &middot; OpenAI, Anthropic, Gemini &amp; local Ollama &middot; Zero Electron bloat.
</p>

<p align="center">
  <a href="https://github.com/RishavSinha-2/ChatINT/releases/latest"><img src="https://img.shields.io/github/v/release/RishavSinha-2/ChatINT?style=for-the-badge&label=Download&color=1a73e8" alt="Latest release"></a>
  <a href="https://github.com/RishavSinha-2/ChatINT/stargazers"><img src="https://img.shields.io/github/stars/RishavSinha-2/ChatINT?style=for-the-badge&label=Stars&color=1e1f20" alt="GitHub stars"></a>
  <a href="https://github.com/RishavSinha-2/ChatINT/releases"><img src="https://img.shields.io/github/downloads/RishavSinha-2/ChatINT/total?style=for-the-badge&label=Downloads&color=1e1f20" alt="Total downloads"></a>
  <img src="https://img.shields.io/badge/Windows-10%20%2F%2011-1a73e8?style=for-the-badge" alt="Windows 10 and 11">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-1e1f20?style=for-the-badge" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#install-in-10-seconds">Install</a> &middot;
  <a href="#why-chatint">Why ChatInt</a> &middot;
  <a href="#workspace-agent-mode">Agent Mode</a> &middot;
  <a href="#keyboard-shortcuts">Shortcuts</a> &middot;
  <a href="#privacy--local-first">Privacy</a> &middot;
  <a href="#architecture--development">Architecture</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.png">
    <img src="docs/assets/hero-dark.png" alt="ChatInt split-pane interface comparing claude-sonnet-5-5 and gemini-4-neon side-by-side with KaTeX math, syntax-highlighted Python, Thinking accordions, and per-model token cost metrics" width="100%">
  </picture>
</p>

<p align="center">
  <sub>Compare providers side-by-side with native Thinking accordions, offline KaTeX math, syntax-highlighted code, and live token/cache/cost tracking. Automatically adapts to dark and light themes.</sub>
</p>

---

## Install in 10 Seconds

### One-Line PowerShell Installer *(Recommended)*

```powershell
irm https://is.gd/chatint | iex
```

<sub>Or via direct GitHub CDN: <code>irm https://raw.githubusercontent.com/RishavSinha-2/ChatINT/main/install.ps1 | iex</code>. Installs silently to <code>%LOCALAPPDATA%\Programs\ChatInt</code> (no admin/UAC required), creates Start Menu &amp; Desktop shortcuts, and registers standard uninstall in Windows Settings.</sub>

### Direct Downloads & Package Managers

| Option | File / Command | Best For |
| --- | --- | --- |
| **Windows Installer** | [`ChatInt-Setup-x64.exe`](https://github.com/RishavSinha-2/ChatINT/releases/latest) | Standard user-level Windows install (no UAC needed) |
| **Portable Edition** | [`ChatInt-Portable-v0.6.0.zip`](https://github.com/RishavSinha-2/ChatINT/releases/latest) | Zero-install self-contained folder (`ChatInt.exe` + local `data/`) |
| **Standalone EXE** | [`ChatInt.exe`](https://github.com/RishavSinha-2/ChatINT/releases/latest) | Single-file executable |
| **WinGet** | `winget install chatint` | Package manager *(community review in [PR #480977](https://github.com/microsoft/winget-pkgs/pull/480977))* |
| **Run from Source** | `uv run chatint` | Developers with [`uv`](https://docs.astral.sh/uv/) installed |

> [!TIP]
> Press `Ctrl + ,` (or click the gear icon in the sidebar) after launching to add your API keys, fetch available endpoints, or connect a local Ollama server with zero API keys.

---

## Why ChatInt

- **Side-by-side split panes (`Ctrl + \`).** Open unlimited tabs and tile up to **5 conversations side-by-side** with compact responsive headers, horizontal pane reordering (`<` / `>`), and one-keystroke conversation branching (`Ctrl + Shift + =`).
- **Native desktop, zero Electron.** Built with Python (`pywebview` + Windows Edge WebView2) and official SDKs for OpenAI, Anthropic, and Google Gemini—fast startup, low footprint, and zero Node.js runtime required.
- **Bring every model under one roof.** Mix cloud APIs and keyless local models in the same workspace, with automatic startup verification, buffered settings edits, and `Auto add` for up to 5 models per provider.
- **Native reasoning & thinking process.** Live collapsible Thinking accordion for reasoning tokens and `<think>` tags, with a dynamic thinking-level selector that appears only for reasoning-capable models.
- **Offline Markdown, code & KaTeX math.** Hardened HTML sanitization, syntax-highlighted code blocks with one-click copy, nested lists, tables, and bundled offline-safe KaTeX fonts.
- **Real token, cache & speed telemetry.** Per-prompt `tok/s` generation speed, `Worked for Xs` agent durations, and an expandable per-pane ledger tracking input/output tokens, prompt-cache hit rates, estimated USD cost, and web-search usage.
- **Clean draft hygiene & portable history.** Draft tabs stay out of your sidebar until the first completed Q&A (then auto-name themselves), and any conversation exports or imports cleanly as `.md` or `.json`.

### Supported Providers

| Provider | Integration | Notes |
| --- | --- | --- |
| **OpenAI** | Native `openai` SDK | Reasoning effort control, custom endpoints supported |
| **Anthropic** | Native `anthropic` SDK | Automatic endpoint management, prompt-cache accounting |
| **Google Gemini** | Native `google-genai` SDK | Thinking levels + optional Gemini-grounded Google Search |
| **OpenRouter / DeepSeek** | OpenAI-compatible SDK | Configurable endpoints, `<think>` tag parsing |
| **Ollama / Local Loopback** | OpenAI-compatible SDK | Works keyless out of the box on loopback endpoints |
| **Custom Providers (`+ Add Provider`)** | Any OpenAI-compatible API | Custom display names across badges, dropdowns & ledgers |

---

## Workspace Agent Mode

Turn any tab into a controlled coding and file assistant—complete with workspace file tools (`list_dir`, `read_file`, `search_files`, `write_file`, `edit_file`, `delete_file`), workspace-validated `run_command` (with secret-scrubbed subprocess environment), and live inline diffs.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/agent-mode-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/agent-mode-light.png">
    <img src="docs/assets/agent-mode-dark.png" alt="ChatInt Workspace Agent Mode displaying tool execution timeline and inline unified diff approval card" width="100%">
  </picture>
</p>

### Three Safety Policies

| Policy | Reads (`list`, `read`, `search`) | File Writes / Edits / Deletes | Shell (`run_command`) |
| --- | --- | --- | --- |
| **Manual** *(Default)* | Auto-run | Asks approval with inline diff | Asks approval |
| **Accept Edits** | Auto-run | Auto-run | Asks approval |
| **Auto** | Auto-run | Auto-run | Auto-run |

- **Bottom-Up File Reversal:** Editing, retrying, or regenerating an earlier message previews every AI `write_file` / `edit_file` / `delete_file` mutation since that point, flags external disk conflicts, and lets you **Revert Files & Proceed**, **Keep Files & Proceed**, or **Cancel**.
- **Hierarchical `AGENTS.md`:** Automatically merges Global instructions (`data/AGENTS.md`), workspace-root `AGENTS.override.md` / `AGENTS.md`, and deepest-first scoped subdirectory `AGENTS.md` files for paths touched during the turn.
- **Built-in Web Search & URL Reading:** Per-tab Web Search toggle works out of the box via DuckDuckGo (zero API key setup) with optional Gemini-grounded Google Search fallback, image search, and SSRF-guarded `fetch_url`.

> [!NOTE]
> `run_command` executes in a local Windows shell (`powershell` / `cmd`) without a VM or container sandbox, and command side effects are not tracked by file reversal. Keep **Manual** or **Accept Edits** as your default and reserve **Auto** mode for trusted workspaces.

---

## Keyboard Shortcuts

| Shortcut | Action |
| --- | --- |
| `Enter` | Send message |
| `Shift + Enter` | New line in composer |
| `Ctrl + T` | Open new tab |
| `Ctrl + W` | Close active tab |
| `Ctrl + \` | Add side-by-side split pane (up to 5) |
| `Ctrl + Shift + =` | Branch active tab into a split pane |
| `Ctrl + ,` | Open Settings |
| `Escape` | Close active modal or cancel inline message edit |

---

## Privacy & Local-First

- **Zero telemetry:** ChatInt has no analytics, accounts, or cloud sync—your prompts go directly from your machine to the provider endpoint you configure.
- **DPAPI-encrypted secrets:** Provider API keys are encrypted at rest with Windows DPAPI in `.env`, never stored in SQLite, and automatically scrubbed from diagnostic logs and agent subprocess environments.
- **Isolated local databases:** Every conversation lives in its own SQLite database under `data/conversations/`, so deleting a chat reclaims disk space immediately.

---

## Architecture & Development

For a full system diagram, module map, and security boundary overview, see **[ARCHITECTURE.md](ARCHITECTURE.md)**. Looking to contribute? Read **[CONTRIBUTING.md](CONTRIBUTING.md)**.

<details>
<summary><strong>Data, Storage Quotas &amp; Self-Healing Architecture</strong></summary>

<br>

ChatInt uses a hybrid two-tier SQLite storage architecture with deterministic path resolution, a sealed `pywebview` RPC bridge (origin-guarded), and automatic self-healing:

- **Two-Tier SQLite Layout (`chatint.db` + `conversations/<conv_id>.db`):**
  - **Global index (`data/chatint.db`):** Stores configured providers, conversation metadata/counts/sizes, open tab sessions, app settings (including storage quotas), and search usage counters.
  - **Per-conversation databases (`data/conversations/<conv_id>.db`, schema v2):** Isolates `conv_meta`, `messages` (including tool traces), `token_ledger`, and `file_undo_ops` (compressed pre-mutation snapshots for workspace file reversal) with incremental auto-vacuum.
- **Installed Mode (`%LOCALAPPDATA%\Programs\ChatInt`):**
  - Data and global agent rules persist across updates under `%APPDATA%\ChatInt\data\` (`chatint.db`, `conversations/`, `AGENTS.md`).
  - API keys live encrypted at rest via Windows DPAPI in `%APPDATA%\ChatInt\.env`.
- **Portable Mode:**
  - Completely self-contained alongside `ChatInt.exe` in `<exe_dir>\data\chatint.db`, `<exe_dir>\data\conversations\`, `<exe_dir>\data\AGENTS.md`, and `<exe_dir>\.env`.
- **Self-Healing Migrations & Storage Quotas:**
  - Automatically checks SQLite integrity and runs sequential schema migrations (`v0`–`v5` → `v6`) with pre-migration `.bak` snapshots, seamlessly migrating legacy monolithic databases into per-conversation `.db` files on first launch.
  - If corruption is detected in `chatint.db` or a single conversation DB, ChatInt quarantines only the affected file (`.corrupted.<timestamp>`), restores from an intact `.bak` backup if available, or recovers cleanly without affecting sibling chats.
  - Configurable **Storage & Quotas** presets (`No limit` or per-chat / total size caps) display per-pane warnings at 85% / 100% capacity with one-click **Manage Large Chats** (Export & Delete) in **Settings → General**.
- **Diagnostic Logs:**
  - Rotating, secret-scrubbed logs live at `data/logs/chatint.log` (accessible via **Settings → General → Open Logs Folder**).

</details>

<details>
<summary><strong>Building from Source &amp; Running Tests</strong></summary>

<br>

### Run from Source
Requires [`uv`](https://docs.astral.sh/uv/) (Python 3.14):

```bash
uv run chatint
# or
uv run python -m chatint
```

### Build Windows Release Artifacts
Compiles the standalone `.exe`, portable `.zip`, and (when Inno Setup 6 is installed) the Windows installer:

```powershell
uv run python packaging/build_release.py
```

Pass `--require-installer` (or set `CHATINT_REQUIRE_INSTALLER=1`) to require Inno Setup (`ISCC.exe`). The build script prepares a clean baseline database (preserving curated built-in models, pricing, and defaults while stripping local chats, tab sessions, search counters, custom providers, and API keys) and outputs SHA-256 checksums for all artifacts.

### Run Automated Test Suite

```bash
uv run python -m unittest discover -s tests -v
```

After building a local executable, you can also run the live GUI smoke test (ensure no live `ChatInt` window is open first):

```powershell
CHATINT_RUN_EXE_SMOKE=1 uv run python -m unittest tests/test_dist_exe.py -v
```

</details>

---

## Star History

<a href="https://star-history.com/#RishavSinha-2/ChatINT&Date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=RishavSinha-2/ChatINT&amp;type=Date&amp;theme=dark">
    <img alt="ChatInt star history chart" src="https://api.star-history.com/svg?repos=RishavSinha-2/ChatINT&amp;type=Date" width="100%">
  </picture>
</a>

<p align="center">
  If ChatInt improves your daily AI workflow, consider giving the repo a &#11088; &middot;
  <a href="ARCHITECTURE.md">Architecture</a> &middot;
  <a href="CONTRIBUTING.md">Contributing</a> &middot;
  Released under the <a href="LICENSE">MIT License</a>.
</p>
