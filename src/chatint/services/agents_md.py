"""Global (data/AGENTS.md) and hierarchical AGENTS.md discovery, precedence, and persistence."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Set

from chatint.config import DATA_DIR as _DEFAULT_DATA_DIR
from chatint.tools.workspace_tools import (
    _SKIP_DIRS,
    _is_blocked_rel_parts,
    _is_protected_app_path,
    _is_reparse_link,
    _rel_display,
)

_AGENTS_MD_LOCK = threading.Lock()

MAX_AGENTS_MD_BYTES = 32 * 1024
_MAX_SINGLE_READ_BYTES = 64 * 1024
_MAX_NESTED_DISCOVERY = 16
_PRIMARY_FILENAME = "agents.md"
_OVERRIDE_FILENAME = "agents.override.md"


def get_global_agents_dir() -> Path:
    """Resolve active ChatInt data directory (respecting test DB_PATH overrides)."""
    db_mod = sys.modules.get("chatint.db")
    if db_mod is not None and hasattr(db_mod, "DB_PATH"):
        try:
            return Path(db_mod.DB_PATH).resolve().parent
        except Exception:
            pass
    cfg_mod = sys.modules.get("chatint.config")
    if cfg_mod is not None and hasattr(cfg_mod, "DB_PATH"):
        try:
            return Path(cfg_mod.DB_PATH).resolve().parent
        except Exception:
            pass
    return _DEFAULT_DATA_DIR.resolve()


def get_global_agents_md_path() -> Path:
    """Return the resolved path to the global `data/AGENTS.md` file."""
    return get_global_agents_dir() / "AGENTS.md"


def _norm_path_key(p: Path) -> str:
    return os.path.normcase(str(p.resolve(strict=False)))


def _pick_agents_file_in_dir(
    directory: Path,
    boundary_root: Optional[Path] = None,
    *,
    allow_global_data: bool = False,
) -> Optional[Path]:
    """Return AGENTS.override.md if present, else AGENTS.md (case-insensitive, symlink-safe)."""
    if not directory.is_dir():
        return None
    override_match: Optional[Path] = None
    primary_match: Optional[Path] = None
    try:
        with os.scandir(directory) as it:
            for entry in it:
                low = entry.name.lower()
                if low not in (_OVERRIDE_FILENAME, _PRIMARY_FILENAME):
                    continue
                cand = Path(entry.path)
                if _is_reparse_link(cand):
                    try:
                        resolved = cand.resolve()
                        if boundary_root is not None and not resolved.is_relative_to(boundary_root):
                            continue
                        if _is_blocked_rel_parts((resolved.name,)):
                            continue
                        if not allow_global_data and _is_protected_app_path(resolved):
                            continue
                    except OSError:
                        continue
                if not cand.is_file():
                    continue
                if low == _OVERRIDE_FILENAME:
                    override_match = cand
                    break
                if primary_match is None:
                    primary_match = cand
    except OSError:
        return None
    return override_match or primary_match


def _read_agents_text(path: Path) -> str:
    """Read a UTF-8 AGENTS.md file safely, returning empty string if unreadable, binary, or blank."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_MAX_SINGLE_READ_BYTES)
    except OSError:
        return ""
    if not raw or b"\x00" in raw[:8192]:
        return ""
    return raw.decode("utf-8-sig", errors="replace").strip()


def _find_git_root(start_dir: Path) -> Path:
    """Walk upward from `start_dir` to the nearest `.git` root; stay at `start_dir` if not inside a Git repo."""
    root = start_dir.resolve()
    cur = root
    while True:
        git_marker = cur / ".git"
        try:
            if git_marker.exists():
                return cur
        except OSError:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return root


def _truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", True
    sliced = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()
    return sliced, True


def discover_nested_agents_md(workspace_root: Path, max_files: int = _MAX_NESTED_DISCOVERY) -> List[str]:
    """Return sorted relative POSIX paths of nested subdirectory AGENTS.md / AGENTS.override.md files."""
    root = workspace_root.resolve()
    if not root.is_dir():
        return []
    global_key = _norm_path_key(get_global_agents_dir())
    found: List[str] = []
    for cur_dir, dirnames, filenames in os.walk(root):
        cur_path = Path(cur_dir)
        allowed_dirs: List[str] = []
        for d in sorted(dirnames):
            if d.lower() in _SKIP_DIRS:
                continue
            cand = cur_path / d
            if _is_reparse_link(cand):
                continue
            try:
                resolved_d = cand.resolve()
                if _norm_path_key(resolved_d) == global_key or _is_protected_app_path(resolved_d):
                    continue
                if resolved_d.is_relative_to(root):
                    allowed_dirs.append(d)
            except OSError:
                continue
        dirnames[:] = allowed_dirs

        if cur_path != root:
            low_map = {fn.lower(): fn for fn in filenames}
            for cand_name in (low_map.get(_OVERRIDE_FILENAME), low_map.get(_PRIMARY_FILENAME)):
                if not cand_name:
                    continue
                cand_file = cur_path / cand_name
                if not _is_reparse_link(cand_file):
                    found.append(_rel_display(root, cand_file))
                    break
            if len(found) >= max_files:
                break
    return sorted(found)


def resolve_agents_md_chain(workspace_dir: str = "") -> tuple[str, Set[str]]:
    """
    Load Global (`data/AGENTS.md`) -> Git-bounded parent dirs -> Workspace root `AGENTS.md`
    using standard precedence (`curr dir > parent dir > global`) and a priority-allocated 32 KiB budget.
    Returns `(formatted_instructions_block, loaded_dir_keys)`.
    """
    candidates: List[tuple[str, str, Path]] = []  # (scope_label, display_label, file_path)
    seen_files: Set[str] = set()
    loaded_dirs: Set[str] = set()

    # 1. Global: <DATA_DIR>/AGENTS.md (or AGENTS.override.md)
    global_dir = get_global_agents_dir()
    global_file = _pick_agents_file_in_dir(global_dir, boundary_root=global_dir, allow_global_data=True)
    if global_file is not None:
        fkey = _norm_path_key(global_file)
        seen_files.add(fkey)
        candidates.append(("Global", f"data/{global_file.name}", global_file))
        loaded_dirs.add(_norm_path_key(global_dir))

    ws_root: Optional[Path] = None
    clean_ws = str(workspace_dir or "").strip()
    if clean_ws:
        cand_ws = Path(clean_ws)
        if cand_ws.is_dir():
            ws_root = cand_ws.resolve()
            git_root = _find_git_root(ws_root)
            # Build ancestor chain from git_root down to ws_root (inclusive)
            chain: List[Path] = []
            cur = ws_root
            while True:
                chain.append(cur)
                if cur == git_root or cur.parent == cur:
                    break
                cur = cur.parent
            chain.reverse()

            for d in chain:
                loaded_dirs.add(_norm_path_key(d))
                picked = _pick_agents_file_in_dir(d, boundary_root=ws_root if d == ws_root else git_root)
                if picked is None:
                    continue
                fkey = _norm_path_key(picked)
                if fkey in seen_files:
                    continue
                seen_files.add(fkey)
                if d == ws_root:
                    candidates.append(("Workspace", picked.name, picked))
                else:
                    try:
                        rel_from_git = picked.relative_to(git_root).as_posix()
                    except ValueError:
                        rel_from_git = picked.name
                    candidates.append(("Parent", rel_from_git, picked))

    # Read texts and allocate 32 KiB budget from HIGHEST precedence (end) to LOWEST (start)
    raw_entries: List[tuple[str, str, str]] = []
    for scope_label, disp_label, fpath in candidates:
        txt = _read_agents_text(fpath)
        if txt:
            raw_entries.append((scope_label, disp_label, txt))

    nested_paths = discover_nested_agents_md(ws_root) if ws_root is not None else []
    if not raw_entries and not nested_paths:
        return "", loaded_dirs

    remaining = MAX_AGENTS_MD_BYTES
    budgeted_rev: List[tuple[str, str, str]] = []
    for scope_label, disp_label, txt in reversed(raw_entries):
        if remaining <= 0:
            break
        trimmed, was_cut = _truncate_utf8_bytes(txt, remaining)
        if not trimmed:
            break
        remaining -= len(trimmed.encode("utf-8"))
        if was_cut:
            trimmed += "\n... [truncated to fit 32 KiB AGENTS.md budget]"
        budgeted_rev.append((scope_label, disp_label, trimmed))

    budgeted = list(reversed(budgeted_rev))
    lines: List[str] = [
        "<agents_instructions>",
        "Follow these AGENTS.md instructions. Precedence for conflicting rules (highest to lowest):",
        "1. Explicit user instructions in the current prompt",
        "2. Closer / deeper directory AGENTS.md (subdirectory > workspace root > parent repo dir)",
        "3. Global AGENTS.md (data/AGENTS.md)",
        "Workspace boundaries and user approval rules cannot be overridden.",
    ]
    for scope_label, disp_label, body in budgeted:
        lines.append(f"\n--- [{scope_label}: {disp_label}] ---\n{body}")
    if nested_paths:
        listed = ", ".join(f"`{p}`" for p in nested_paths)
        lines.append(
            f"\n[Nested directory AGENTS.md files detected in workspace: {listed}. "
            "Directory-specific rules load automatically when you access those subdirectories and override parent/global rules.]"
        )
    lines.append("</agents_instructions>")
    return "\n".join(lines), loaded_dirs


def collect_scoped_subdir_agents_md(
    workspace_root: Path,
    target_rel_path: str,
    loaded_dirs: Set[str],
) -> str:
    """
    Check directories from `workspace_root` down to `target_rel_path` for any subdirectory
    AGENTS.md not yet loaded in the current turn. Mutates `loaded_dirs` and returns formatted block.
    """
    root = workspace_root.resolve()
    raw = str(target_rel_path or "").strip()
    if not raw or raw in (".", "./", ".\\"):
        return ""
    try:
        cand = Path(raw)
        resolved = (cand if cand.is_absolute() else (root / cand)).resolve(strict=False)
        if not resolved.is_relative_to(root):
            return ""
    except OSError:
        return ""

    target_dir = resolved if resolved.is_dir() else resolved.parent
    if not target_dir.is_relative_to(root) or target_dir == root:
        return ""

    rel_parts = target_dir.relative_to(root).parts
    cur = root
    candidates: List[tuple[str, str, str]] = []  # (dkey, rel_disp, txt)
    for part in rel_parts:
        cur = cur / part
        if not cur.is_dir() or _is_reparse_link(cur):
            break
        if _is_protected_app_path(cur.resolve()):
            continue
        dkey = _norm_path_key(cur)
        if dkey in loaded_dirs:
            continue
        picked = _pick_agents_file_in_dir(cur, boundary_root=root)
        if picked is None:
            loaded_dirs.add(dkey)
            continue
        txt = _read_agents_text(picked)
        if not txt:
            loaded_dirs.add(dkey)
            continue
        candidates.append((dkey, _rel_display(root, picked), txt))

    if not candidates:
        return ""

    # Allocate 16 KiB budget deepest-first so deeper overrides are never starved by parent dirs
    remaining = MAX_AGENTS_MD_BYTES // 2
    selected_rev: List[str] = []
    for dkey, rel_disp, txt in reversed(candidates):
        if remaining <= 0:
            break
        trimmed, was_cut = _truncate_utf8_bytes(txt, remaining)
        if not trimmed:
            break
        remaining -= len(trimmed.encode("utf-8"))
        loaded_dirs.add(dkey)
        if was_cut:
            trimmed += "\n... [truncated]"
        selected_rev.append(f"--- [Subdirectory: {rel_disp}] ---\n{trimmed}")

    if not selected_rev:
        return ""
    new_blocks = list(reversed(selected_rev))
    header = (
        "[Scoped Subdirectory AGENTS.md loaded — these deeper directory rules override "
        "parent directory, workspace root, and global AGENTS.md rules for work in this folder:]\n"
    )
    return header + "\n\n".join(new_blocks)


def read_global_agents_md() -> Dict[str, Any]:
    """Read `<DATA_DIR>/AGENTS.md` for Settings UI display."""
    path = get_global_agents_md_path()
    content = ""
    exists = path.is_file() and not _is_reparse_link(path)
    if exists:
        try:
            with open(path, "rb") as fh:
                raw = fh.read(_MAX_SINGLE_READ_BYTES)
            if b"\x00" not in raw[:8192]:
                content = raw.decode("utf-8-sig", errors="replace")
        except OSError:
            content = ""
    return {
        "path": str(path),
        "content": content,
        "exists": exists,
        "max_bytes": MAX_AGENTS_MD_BYTES,
    }


def write_global_agents_md(content: str) -> Dict[str, Any]:
    """Atomically write `<DATA_DIR>/AGENTS.md` (enforcing 32 KiB UTF-8 limit and NUL guard)."""
    text = "" if content is None else str(content)
    if "\x00" in text:
        raise ValueError("Global AGENTS.md cannot contain NUL bytes.")
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_AGENTS_MD_BYTES:
        raise ValueError(f"Global AGENTS.md exceeds maximum allowed size ({MAX_AGENTS_MD_BYTES // 1024} KiB).")

    path = get_global_agents_md_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _AGENTS_MD_LOCK:
        tmp_path: Optional[Path] = None
        try:
            fd, raw_tmp = tempfile.mkstemp(prefix=".agents_md_", suffix=".tmp", dir=str(path.parent))
            tmp_path = Path(raw_tmp)
            with os.fdopen(fd, "wb") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(4):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.05)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return {
        "success": True,
        "path": str(path),
        "bytes_written": len(encoded),
    }
