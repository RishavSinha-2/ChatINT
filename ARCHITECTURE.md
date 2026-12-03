# ChatInt Architecture

ChatInt is a native Windows desktop AI chat and workspace-agent client built with **Python (`pywebview` + Windows Edge WebView2)**, official provider SDKs (**OpenAI**, **Anthropic**, **Google Gemini**), a **vanilla ES-module frontend** (zero Node.js/bundler step), and a **two-tier SQLite + DPAPI** local storage layer.

---

## System Overview

```mermaid
flowchart LR
  subgraph UI["Frontend (src/chatint/ui/ — Vanilla ES Modules)"]
    Index["index.html + style.css"]
    App["app.js (Event Poller & Boot)"]
    Panes["panes.js / sidebar.js / settings.js"]
    ApiJS["js/api.js (RPC Envelope Client)"]
  end

  subgraph Core["Desktop Shell & Bridge (src/chatint/)"]
    Main["main.py (Mutex + Origin Guard)"]
    Bridge["bridge.py (PublicBridgeApi + Coalesced Queue)"]
    Clients["client_manager.py (SDK Clients & Sync)"]
  end

  subgraph Engine["Services, Providers & Tools"]
    Stream["services/stream_coordinator.py"]
    AgentsMD["services/agents_md.py"]
    Adapters["providers/ (OpenAI, Anthropic, Gemini)"]
    Tools["tools/ (Web, Workspace, Command)"]
  end

  subgraph Store["Local Storage & Secrets (src/chatint/storage/)"]
    GlobalDB["data/chatint.db (Global Index)"]
    ConvDB["data/conversations/<id>.db (Per-Chat)"]
    Env["DPAPI-Encrypted .env"]
  end

  Panes --> ApiJS
  App --> ApiJS
  ApiJS <-->|Sealed RPC & Poll| Bridge
  Main --> Bridge
  Bridge --> Clients
  Bridge --> Stream
  Bridge --> GlobalDB
  Bridge --> ConvDB
  Stream --> AgentsMD
  Stream --> Adapters
  Adapters --> Tools
  Tools --> ConvDB
  Clients --> Env
```

---

## Request, Streaming & Approval Lifecycle

1. **Desktop Boot & Origin Guard (`main.py`):**
   - Enforces a Windows single-instance mutex (`_ensure_single_instance`) and focuses an existing window if already running.
   - Initializes storage (`init_db()`), creates `DesktopBridge`, opens `pywebview` on `src/chatint/ui/index.html`, and pins navigation to the local UI origin (`_attach_origin_guard`).
2. **Sealed RPC & Adaptive Event Polling (`bridge.py` ↔ `ui/js/api.js`, `app.js`):**
   - Only methods whitelisted in `PUBLIC_RPC_METHODS` are exposed to JS (`make_public_bridge_api`), wrapped in uniform `{ ok, data, error }` envelopes (`wrap_rpc_envelope`) and verified by `_require_trusted_origin`.
   - The frontend polls `get_pending_events` on an adaptive cadence; the bridge coalesces consecutive `content_chunk` and `thinking_chunk` events to keep streaming smooth across up to 5 split panes.
3. **Multi-Round Streaming & Tool Loops (`services/stream_coordinator.py` → `providers/` → `tools/`):**
   - `send_message`, `edit_message`, and `regenerate_message` persist user turns (or rewind history) in SQLite, then launch a daemon stream thread through `stream_chat_completion_impl` into `OpenAIAdapter`, `AnthropicAdapter`, or `GeminiAdapter`.
   - When a model emits tool calls, `providers/base.py` dispatches them through `tools/registry.py` (`web_tools.py`, `workspace_tools.py`, `command_tools.py`).
   - Mutating tools under `manual` (or `run_command` under `accept-edits`) emit `tool_approval_required` and block on `StreamManager.request_approval` until the user responds via `resolve_tool_approval`.
   - Before any AI file mutation (`write_file`, `edit_file`, `delete_file`), pre-change bytes are compressed and saved in `file_undo_ops` so regenerating or editing an earlier message can perform bottom-up file reversal with external conflict checks.

---

## Package & Module Map

### Core (`src/chatint/`)
| Module | Responsibility |
| --- | --- |
| `main.py` | App boot, Windows single-instance mutex, `pywebview` window creation, WebView2 origin guard |
| `bridge.py` | Sealed `PublicBridgeApi`, origin enforcement, coalesced event queue, RPC dispatch |
| `config.py` | Installed vs. portable path resolution (`resolve_app_paths`) and default provider templates |
| `catalog.py` | Model recency sorting, thinking-level / agent-mode normalization, pricing & web-search model lists |
| `client_manager.py` | Cached OpenAI/Anthropic/Gemini SDK clients, loopback auth detection, background model sync |
| `naming.py` | Automatic concise title generation after the first completed Q&A |
| `logging_setup.py` | Rotating file logger (`data/logs/chatint.log`) with automatic API-key & secret scrubbing |
| `web_search_tool.py` | DuckDuckGo metasearch, Gemini-grounded Google Search fallback, and image search execution |
| `db.py`, `streamer.py` | Thin backwards-compatible facades re-exporting `chatint.storage` and `chatint.services.stream_coordinator` |

### Providers (`src/chatint/providers/`)
| Module | Responsibility |
| --- | --- |
| `base.py` | Shared `ProviderAdapter` contract, thinking-tag parser, unified tool-call loop, token/cost accounting |
| `openai_adapter.py` | OpenAI & OpenAI-compatible endpoints (OpenRouter, DeepSeek, Ollama, custom), reasoning effort |
| `anthropic_adapter.py` | Native `anthropic` SDK streaming, extended thinking, prompt-cache accounting |
| `gemini_adapter.py` | Native `google-genai` SDK streaming, Gemini thinking levels & grounded search |

### Services (`src/chatint/services/`)
| Module | Responsibility |
| --- | --- |
| `stream_coordinator.py` | `StreamManager` registry, active stream abort/approval coordination, provider dispatch |
| `agents_md.py` | Hierarchical `AGENTS.md` / `AGENTS.override.md` discovery & merging (global → root → scoped subdirs) |
| `import_export.py` | Markdown and JSON conversation import/export preserving token ledgers and tool traces |

### Storage (`src/chatint/storage/`)
| Module | Responsibility |
| --- | --- |
| `connection.py` | Two-tier SQLite initialization, schema migrations (`v0`–`v5` → `v6`), integrity check, `.bak` recovery |
| `conversations_repo.py` | Per-conversation CRUD, message rewind, file-reversal previews, storage quota calculation |
| `providers_repo.py` | Provider & configured-model persistence |
| `settings_repo.py` | App settings, open tab sessions, and search usage counters |
| `ledger_repo.py` | Per-conversation token, cache-hit, and cost aggregation |
| `secrets.py`, `dpapi.py` | Atomic `.env` persistence encrypted at rest with Windows DPAPI (`CryptProtectData`) |

### Tools (`src/chatint/tools/`)
| Module | Responsibility |
| --- | --- |
| `registry.py` | Unified `ToolSpec` registry and schema export per provider |
| `workspace_tools.py` | Sandboxed workspace file tools (`list_dir`, `read_file`, `search_files`, `write_file`, `edit_file`, `delete_file`) and undo snapshots |
| `command_tools.py` | Workspace-validated `run_command` (`powershell` / `cmd`) with secret-scrubbed subprocess environment |
| `web_tools.py` | `ToolSpec` wrappers for web/image search plus SSRF-guarded, size-limited `fetch_url` |

### Frontend UI (`src/chatint/ui/`)
| File | Responsibility |
| --- | --- |
| `index.html`, `style.css` | Desktop shell, modals, dark (`:root`) & light (`[data-theme="light"]`) themes, responsive 1–5 split panes |
| `app.js` | Bootstrap, keyboard shortcuts, and adaptive `get_pending_events` polling loop |
| `js/state.js` | Central client `state`, cached DOM map `el`, `uiHooks`, tab factory, verified-model helpers |
| `js/api.js` | `callApi` / `callApiEnvelope` RPC unwrapping and dirty-tracked tab state persistence |
| `js/panes.js` | Tab bar, 1–5 split panes, incremental live Markdown renderer, tool timeline, approval card, token bar |
| `js/streaming.js` | Backend poll event router (`start`, `thinking_chunk`, `content_chunk`, `tool_*`, `done`, `error`) |
| `js/markdown.js` | Sanitized Markdown rendering, fence/inline-code math isolation, offline KaTeX & highlight.js |
| `js/sidebar.js`, `js/settings.js`, `js/dialogs.js` | Sidebar history/search/import-export, master Settings modal, accessible dialogs & theme toggle |

---

## Two-Tier Storage & Self-Healing

- **Global index (`data/chatint.db`):** Stores `providers`, `conversations` index metadata, `tab_sessions`, `app_settings`, and `google_search_usage`.
- **Per-conversation databases (`data/conversations/<conv_id>.db`):** Each chat isolates its own `conv_meta`, `messages`, `token_ledger`, and `file_undo_ops` with incremental auto-vacuum so large chats stay fast and deleting a chat reclaims disk space immediately.
- **Installed vs. Portable paths (`config.py`):**
  - **Installed (`%LOCALAPPDATA%\Programs\ChatInt`):** Persists user data in `%APPDATA%\ChatInt\data\` and secrets in `%APPDATA%\ChatInt\.env`.
  - **Portable / Dev:** Keeps `data/` and `.env` self-contained alongside the executable or repo root.
- **Corruption recovery:** Before schema migrations, ChatInt writes `.bak` snapshots. If SQLite integrity checks fail on either `chatint.db` or an individual conversation DB, only the affected file is quarantined (`.corrupted.<timestamp>`) and restored from `.bak` (or cleanly recreated) without harming sibling chats.

---

## Security Boundaries

- **Origin-pinned WebView2:** Navigation outside the local `file://` UI entry page is blocked; external links open explicitly in the OS browser after URL validation.
- **Whitelisted RPC surface:** Only `PUBLIC_RPC_METHODS` are reachable from JS; every call verifies the trusted origin.
- **Secrets isolation:** API keys are stored only in DPAPI-encrypted `.env` (never in SQLite), masked in the Settings UI, scrubbed from logs, and stripped from `run_command` subprocess environments.
- **Workspace & network guards:** File tools enforce canonical path containment inside the bound workspace directory; `fetch_url` blocks loopback/private/link-local IPs (SSRF protection) and caps response sizes.
- **Shell execution caveat:** `run_command` executes in the local Windows shell with user permissions (no VM/container sandbox); `manual` and `accept-edits` policies require explicit approval before executing commands.

---

## Packaging & Release Pipeline

- **`ChatInt.spec`:** PyInstaller spec bundling `src/chatint/ui` (including `assets/logo.png` and `assets/logo.ico`) and embedding `logo.ico` + Windows version metadata into `ChatInt.exe`.
- **`packaging/build_release.py`:** Prepares a clean baseline `chatint.db` (stripping local chats/keys), compiles `ChatInt.exe`, creates `ChatInt-Portable-<ver>.zip`, invokes Inno Setup (`packaging/ChatInt.iss`) for `ChatInt-Setup-x64.exe`, and prints SHA-256 checksums.
- **`.github/workflows/release.yml`:** On pushed `v*` tags, verifies version parity across `pyproject.toml`, `src/chatint/__init__.py`, and `packaging/ChatInt.iss`, runs the full test suite, builds all three artifacts, and publishes the GitHub Release.
