"""Sandboxed workspace file listing, reading, searching, writing, and editing tools."""
from __future__ import annotations

import base64
import difflib
import fnmatch
import hashlib
import inspect
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, List, Optional
import zlib

from chatint.tools.registry import ToolSpec, register_tool

_BLOCKED_FILENAMES = {
    ".env",
    ".env.local",
    ".env.tmp",
    "chatint.db",
    "chatint.db-wal",
    "chatint.db-shm",
    "chatint.db.bak",
}
_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "CONIN$",
    "CONOUT$",
    *(f"COM{i}" for i in range(10)),
    *(f"LPT{i}" for i in range(10)),
}
_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache", "build", "dist"}
_MAX_READ_LINES = 250
_MAX_READ_BYTES = 32 * 1024
_MAX_SEARCH_FILE_BYTES = 1024 * 1024
_MAX_WRITE_BYTES = 2 * 1024 * 1024
_MAX_VIEW_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_DIFF_CHARS = 8000


def _coerce_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        if isinstance(value, bool) or value is None:
            parsed = default
        else:
            f = float(value)
            if not math.isfinite(f):
                parsed = default
            else:
                parsed = int(f)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return max(min_val, min(parsed, max_val))


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    low = str(value).strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off", ""):
        return False
    return default


def _is_reparse_link(path: Path) -> bool:
    """Return True for symlinks and Windows NTFS junctions."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _is_blocked_rel_parts(rel_parts: tuple[str, ...] | List[str]) -> bool:
    """Return True when relative workspace path parts target protected secrets, DB files, or internal logs."""
    if not rel_parts:
        return False
    norm_parts = [p.rstrip(". ").lower() for p in rel_parts]
    for part in norm_parts:
        if (
            part in _BLOCKED_FILENAMES
            or part.endswith((".db-wal", ".db-shm", ".db.bak"))
            or part.startswith(("chatint.db.", "chatint.db-"))
            or part == ".env"
            or part.startswith(".env.")
        ):
            return True
    return len(norm_parts) >= 2 and norm_parts[0] == "data" and (
        norm_parts[1] in ("logs", "conversations", "assets", "agents.md", "agents.override.md")
        or norm_parts[1].startswith("chatint.db")
    )


def _get_protected_app_paths() -> tuple[Optional[Path], Optional[Path], Optional[Path], Optional[Path]]:
    """Return resolved ChatInt DB/conversations/logs/assets paths once for fast directory walks."""
    try:
        from chatint.storage.connection import _get_db_path, get_conversations_dir

        db_path = _get_db_path().resolve()
        data_dir = db_path.parent
        convs_dir = get_conversations_dir(db_path).resolve()
        logs_dir = (data_dir / "logs").resolve()
        assets_dir = (data_dir / "assets").resolve()
        return data_dir, convs_dir, logs_dir, assets_dir
    except Exception:
        return None, None, None, None


def _is_protected_app_path(
    resolved: Path,
    protected: Optional[tuple[Optional[Path], Optional[Path], Optional[Path], Optional[Path]]] = None,
) -> bool:
    """Block resolved targets inside ChatInt's active DB/conversations/logs/assets directory."""
    try:
        data_dir, convs_dir, logs_dir, assets_dir = protected if protected is not None else _get_protected_app_paths()
        if data_dir is None or convs_dir is None or logs_dir is None or assets_dir is None:
            return False
        if resolved == convs_dir or resolved.is_relative_to(convs_dir):
            return True
        if resolved == logs_dir or resolved.is_relative_to(logs_dir):
            return True
        if resolved == assets_dir or resolved.is_relative_to(assets_dir):
            return True
        norm_name = resolved.name.rstrip(". ").lower()
        if resolved.parent == data_dir and (
            norm_name.startswith(("chatint.db", ".env"))
            or norm_name in ("agents.md", "agents.override.md")
        ):
            return True
    except Exception:
        pass
    return False


def _validate_rel_parts(parts: tuple[str, ...] | List[str]) -> None:
    """Reject NTFS Alternate Data Streams (`:`) and reserved Windows DOS device names."""
    for part in parts:
        if ":" in part:
            raise PermissionError(f"Alternate data stream or colon path '{part}' is not allowed.")
        stem = part.rstrip(". ").split(":", 1)[0].split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            raise PermissionError(f"Reserved Windows device name '{part}' is not allowed.")


def _is_allowed_walk_entry(
    root: Path,
    entry: Path,
    *,
    is_dir: bool,
    protected: Optional[tuple[Optional[Path], Optional[Path], Optional[Path]]] = None,
) -> bool:
    """Verify walked directories/files stay inside `root`, skip reparse links, and hide protected paths."""
    if is_dir and entry.name in _SKIP_DIRS:
        return False
    if _is_reparse_link(entry):
        return False
    try:
        resolved = entry.resolve()
        if not resolved.is_relative_to(root):
            return False
        rel = resolved.relative_to(root)
        _validate_rel_parts(rel.parts)
        if (rel.parts and _is_blocked_rel_parts(rel.parts)) or _is_protected_app_path(resolved, protected):
            return False
    except (OSError, PermissionError):
        return False
    return True


def resolve_workspace_path(workspace_root: Path, rel_path: str = ".", *, check_blocked: bool = True) -> Path:
    """
    Resolve a user/model-supplied path strictly inside `workspace_root`,
    blocking traversal, symlink/junction escapes, UNC paths, ADS, DOS device names, and secret/DB files.
    """
    if not workspace_root:
        raise PermissionError("No workspace folder is configured.")
    root = workspace_root.resolve()
    if not root.is_dir():
        raise PermissionError(f"Workspace folder does not exist: {root}")

    raw = (rel_path or ".").strip()
    if not raw or "\x00" in raw:
        raise PermissionError("Invalid file path.")
    if raw.startswith(("\\\\", "//")):
        raise PermissionError("Network/UNC paths are not allowed.")

    candidate_input = Path(raw)
    if candidate_input.drive and not candidate_input.is_absolute():
        raise PermissionError(f"Drive-relative path '{raw}' is not allowed.")
    input_tail = [p for p in candidate_input.parts if p and p != candidate_input.anchor]
    _validate_rel_parts(input_tail)

    candidate = candidate_input if candidate_input.is_absolute() else (root / candidate_input)
    resolved = candidate.resolve(strict=False)

    if not resolved.is_relative_to(root):
        raise PermissionError(f"Path '{raw}' escapes workspace root.")

    rel_parts = resolved.relative_to(root).parts
    _validate_rel_parts(rel_parts)

    if check_blocked and ((rel_parts and _is_blocked_rel_parts(rel_parts)) or _is_protected_app_path(resolved)):
        raise PermissionError(f"Access to protected path '{resolved.name}' is blocked.")

    return resolved


def _rel_display(root_resolved: Path, target: Path) -> str:
    rel = target.relative_to(root_resolved)
    return "." if str(rel) == "." else rel.as_posix()


def _unified_diff_preview(rel_label: str, before: str, after: str) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{rel_label}",
            tofile=f"b/{rel_label}",
            n=3,
        )
    )
    rendered = "".join(lines)
    if len(rendered) > _MAX_DIFF_CHARS:
        return rendered[:_MAX_DIFF_CHARS] + "\n... [diff truncated]"
    return rendered


def tool_list_dir(workspace_root: Path, path: Optional[str] = ".", max_depth: Any = 2) -> Dict[str, Any]:
    """List files and subdirectories inside a workspace directory up to `max_depth`."""
    safe_path = "." if path is None else str(path)
    try:
        root = workspace_root.resolve()
        target = resolve_workspace_path(root, safe_path or ".", check_blocked=True)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}

    if not target.exists():
        return {"ok": False, "error": f"Path not found: {safe_path}"}
    if not target.is_dir():
        return {"ok": False, "error": f"Not a directory: {safe_path}"}

    depth_cap = _coerce_int(max_depth, 2, 1, 5)
    protected = _get_protected_app_paths()
    entries: List[Dict[str, Any]] = []
    truncated = False
    base_depth = len(target.parts)

    for cur_root, dirnames, filenames in os.walk(target, followlinks=False):
        cur_path = Path(cur_root)
        cur_depth = len(cur_path.parts) - base_depth
        allowed_dirs = [
            d for d in sorted(dirnames) if _is_allowed_walk_entry(root, cur_path / d, is_dir=True, protected=protected)
        ]
        # Only descend into subdirectories when the next level is still within depth_cap
        dirnames[:] = allowed_dirs if (cur_depth + 1) < depth_cap else []

        for dname in allowed_dirs:
            dpath = cur_path / dname
            entries.append({"path": _rel_display(root, dpath) + "/", "type": "dir"})
            if len(entries) >= 200:
                truncated = True
                break
        if truncated:
            break

        for fname in sorted(filenames):
            fpath = cur_path / fname
            if not _is_allowed_walk_entry(root, fpath, is_dir=False, protected=protected):
                continue
            try:
                size = fpath.stat().st_size
            except OSError:
                size = 0
            entries.append({"path": _rel_display(root, fpath), "type": "file", "bytes": size})
            if len(entries) >= 200:
                truncated = True
                break
        if truncated:
            break

    return {
        "ok": True,
        "path": _rel_display(root, target),
        "entries": entries,
        "count": len(entries),
        "truncated": truncated,
    }


def tool_read_file(
    workspace_root: Path,
    path: Optional[str] = "",
    start_line: Any = 1,
    end_line: Any = None,
) -> Dict[str, Any]:
    """Read a bounded 1-indexed line range from a UTF-8 text file inside the workspace."""
    safe_path = "" if path is None else str(path)
    try:
        root = workspace_root.resolve()
        target = resolve_workspace_path(root, safe_path)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}

    if not target.exists() or not target.is_file():
        return {"ok": False, "error": f"File not found: {safe_path}"}

    try:
        if target.stat().st_size > _MAX_WRITE_BYTES * 2:
            return {"ok": False, "error": f"File exceeds {(_MAX_WRITE_BYTES * 2) // 1_048_576} MB read limit: {_rel_display(root, target)}"}
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    if b"\x00" in raw_bytes[:8192]:
        return {"ok": False, "error": f"Cannot read binary file '{_rel_display(root, target)}'."}

    text = raw_bytes.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return {
            "ok": True,
            "path": _rel_display(root, target),
            "start_line": 1,
            "end_line": 0,
            "total_lines": 0,
            "content": "",
            "truncated": False,
        }

    s_line = _coerce_int(start_line, 1, 1, total_lines)
    req_end = _coerce_int(end_line, s_line + _MAX_READ_LINES - 1, s_line, total_lines)
    e_line = min(total_lines, max(s_line, req_end), s_line + _MAX_READ_LINES - 1)

    numbered: List[str] = []
    byte_acc = 0
    actual_end = s_line - 1
    hit_byte_cap = False
    for idx in range(s_line, e_line + 1):
        formatted = f"{idx}: {all_lines[idx - 1]}"
        encoded_line = formatted.encode("utf-8")
        b_len = len(encoded_line) + 1
        if byte_acc + b_len > _MAX_READ_BYTES:
            if not numbered:
                clipped = encoded_line[:_MAX_READ_BYTES].decode("utf-8", errors="ignore")
                numbered.append(clipped + " ... [line truncated]")
                actual_end = idx
            hit_byte_cap = True
            break
        numbered.append(formatted)
        byte_acc += b_len
        actual_end = idx

    return {
        "ok": True,
        "path": _rel_display(root, target),
        "start_line": s_line,
        "end_line": actual_end,
        "total_lines": total_lines,
        "content": "\n".join(numbered),
        "truncated": actual_end < total_lines or hit_byte_cap,
    }


def _detect_image_mime(raw_bytes: bytes) -> Optional[str]:
    """Detect supported raster image MIME types via real file magic bytes."""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def tool_view_image(
    workspace_root: Path,
    path: Optional[str] = "",
) -> Dict[str, Any]:
    """Load a validated raster image (PNG/JPEG/GIF/WebP, <= 5 MB) inside the workspace for visual inspection."""
    safe_path = "" if path is None else str(path)
    try:
        root = workspace_root.resolve()
        target = resolve_workspace_path(root, safe_path)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}

    if not target.exists() or not target.is_file():
        return {"ok": False, "error": f"Image not found: {safe_path}"}

    rel = _rel_display(root, target)
    try:
        size = target.stat().st_size
        if size <= 0:
            return {"ok": False, "error": f"Image file is empty: {rel}"}
        if size > _MAX_VIEW_IMAGE_BYTES:
            return {
                "ok": False,
                "error": f"Image exceeds {_MAX_VIEW_IMAGE_BYTES // 1_048_576} MB limit ({size / 1_048_576:.1f} MB): {rel}",
            }
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": str(exc)}

    mime = _detect_image_mime(raw_bytes)
    if not mime:
        head = raw_bytes[:512].lstrip().lower()
        if target.suffix.lower() == ".svg" or b"<svg" in head:
            return {
                "ok": False,
                "error": f"'{rel}' is an SVG text file; use `read_file` to inspect it instead of `view_image`.",
            }
        return {
            "ok": False,
            "error": f"Unsupported image format for '{rel}'. Supported formats: PNG, JPEG, GIF, WebP.",
        }

    return {
        "ok": True,
        "path": rel,
        "mime_type": mime,
        "size_bytes": len(raw_bytes),
        "_image_attachment": {
            "path": rel,
            "mime_type": mime,
            "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
            "size_bytes": len(raw_bytes),
        },
    }


def tool_search_files(
    workspace_root: Path,
    query: Optional[str] = "",
    path: Optional[str] = ".",
    glob_pattern: Optional[str] = "*",
    is_regex: Any = False,
) -> Dict[str, Any]:
    """Search UTF-8 text files inside the workspace returning up to 50 line-numbered matches."""
    clean_q = "" if query is None else str(query)
    safe_path = "." if path is None else str(path)
    regex_flag = _coerce_bool(is_regex, False)
    if not clean_q:
        return {"ok": False, "error": "Search query cannot be empty."}

    try:
        root = workspace_root.resolve()
        target = resolve_workspace_path(root, safe_path or ".", check_blocked=True)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}

    if not target.exists():
        return {"ok": False, "error": f"Path not found: {safe_path}"}

    pattern: Optional[re.Pattern[str]] = None
    if regex_flag:
        try:
            pattern = re.compile(clean_q)
        except re.error as exc:
            return {"ok": False, "error": f"Invalid regex pattern: {exc}"}

    pat_glob = (glob_pattern or "*").strip() or "*"
    protected = _get_protected_app_paths()

    def _iter_candidate_files():
        if target.is_file():
            yield target
            return
        for cur_root, dirnames, filenames in os.walk(target, followlinks=False):
            cur_path = Path(cur_root)
            dirnames[:] = [
                d for d in sorted(dirnames) if _is_allowed_walk_entry(root, cur_path / d, is_dir=True, protected=protected)
            ]
            for fname in sorted(filenames):
                if pat_glob != "*" and not fnmatch.fnmatch(fname, pat_glob):
                    continue
                fpath = cur_path / fname
                if not _is_allowed_walk_entry(root, fpath, is_dir=False, protected=protected):
                    continue
                yield fpath

    matches: List[Dict[str, Any]] = []
    truncated = False
    for fpath in _iter_candidate_files():
        try:
            if fpath.stat().st_size > _MAX_SEARCH_FILE_BYTES:
                continue
            raw = fpath.read_bytes()
            if b"\x00" in raw[:4096]:
                continue
            rel = _rel_display(root, fpath)
            for line_no, line_txt in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
                matched = bool(pattern.search(line_txt)) if pattern is not None else (clean_q in line_txt)
                if matched:
                    matches.append({"path": rel, "line": line_no, "text": line_txt[:300]})
                    if len(matches) >= 50:
                        truncated = True
                        break
        except OSError:
            continue
        if truncated:
            break

    return {"ok": True, "query": clean_q, "matches": matches, "count": len(matches), "truncated": truncated}


def _read_existing_text_strict(
    target: Path, rel: str, *, strict_utf8: bool = False
) -> tuple[str, Optional[str]]:
    """Read an existing text file preserving CRLF line endings while rejecting oversized, binary, or invalid-UTF-8 targets."""
    try:
        if target.stat().st_size > _MAX_WRITE_BYTES:
            return "", f"Existing file exceeds {_MAX_WRITE_BYTES // 1_048_576} MB limit: {rel}"
        raw = target.read_bytes()
    except OSError as exc:
        return "", str(exc)
    if b"\x00" in raw[:8192]:
        return "", f"Cannot modify binary file: {rel}"
    if strict_utf8:
        try:
            return raw.decode("utf-8"), None
        except UnicodeDecodeError:
            return "", f"Cannot safely edit non-UTF-8 file (unsupported text encoding): {rel}"
    return raw.decode("utf-8", errors="replace"), None


def preview_write_file(args: Dict[str, Any], workspace_root: Optional[Path]) -> Dict[str, Any]:
    """Compute pre-approval validation and diff preview for `write_file`."""
    if not workspace_root:
        return {"ok": False, "error": "No workspace folder is configured."}
    path = "" if args.get("path") is None else str(args.get("path"))
    content = "" if args.get("content") is None else str(args.get("content"))
    overwrite = _coerce_bool(args.get("overwrite"), True)
    if len(content.encode("utf-8")) > _MAX_WRITE_BYTES:
        return {"ok": False, "error": "File content exceeds 2 MB limit."}

    root = workspace_root.resolve()
    target = resolve_workspace_path(root, path)
    if target.exists() and target.is_dir():
        return {"ok": False, "error": f"Target path is a directory: {_rel_display(root, target)}"}
    rel = _rel_display(root, target)
    existed = target.exists()
    if existed and not overwrite:
        return {"ok": False, "error": f"File already exists and overwrite=False: {rel}"}
    before = ""
    if existed and target.is_file():
        before, read_err = _read_existing_text_strict(target, rel)
        if read_err:
            return {"ok": False, "path": rel, "error": read_err}
    diff = _unified_diff_preview(rel, before, content)
    action = "Overwrite" if existed else "Create"
    return {"ok": True, "path": rel, "summary": f"{action} {rel}", "diff": diff}


def _ensure_safe_parent_dirs(root: Path, target_parent: Path) -> None:
    """Create missing parent directories strictly inside `root` while rejecting escaping reparse links."""
    rel = target_parent.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.exists() or _is_reparse_link(cur):
            if _is_reparse_link(cur):
                resolved_cur = cur.resolve(strict=False)
                if not resolved_cur.is_relative_to(root):
                    raise PermissionError(f"Parent link escapes workspace root: {part}")
            if not cur.is_dir():
                raise PermissionError(f"Parent path is not a directory: {_rel_display(root, cur)}")
        else:
            cur.mkdir()
    if not target_parent.resolve().is_relative_to(root):
        raise PermissionError("Resolved parent directory escapes workspace root.")


def _atomic_write_workspace_bytes(root: Path, target: Path, data: bytes) -> None:
    """Atomically write bytes via sibling temp file + os.replace, defeating hardlink escapes outside workspace."""
    _ensure_safe_parent_dirs(root, target.parent)
    tmp_path: Optional[Path] = None
    try:
        fd, raw_tmp = tempfile.mkstemp(prefix=".chatint_write_", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def tool_write_file(
    workspace_root: Path,
    path: Optional[str] = "",
    content: Optional[str] = "",
    overwrite: Any = True,
) -> Dict[str, Any]:
    """Create or overwrite a UTF-8 file inside the workspace and return diff metadata."""
    safe_path = "" if path is None else str(path)
    safe_content = "" if content is None else str(content)
    allow_overwrite = _coerce_bool(overwrite, True)
    try:
        root = workspace_root.resolve()
        target = resolve_workspace_path(root, safe_path)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}

    encoded = safe_content.encode("utf-8")
    if len(encoded) > _MAX_WRITE_BYTES:
        return {"ok": False, "error": "File content exceeds 2 MB limit."}

    rel = _rel_display(root, target)
    existed = target.exists()
    if existed and not allow_overwrite:
        return {"ok": False, "error": f"File already exists and overwrite=False: {rel}"}
    if existed and target.is_dir():
        return {"ok": False, "error": f"Target path is a directory: {rel}"}

    before = ""
    if existed and target.is_file():
        before, read_err = _read_existing_text_strict(target, rel)
        if read_err:
            return {"ok": False, "error": read_err}
    try:
        _atomic_write_workspace_bytes(root, target, encoded)
    except (PermissionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "path": rel,
        "created": not existed,
        "bytes_written": len(encoded),
        "diff": _unified_diff_preview(rel, before, safe_content),
    }


def _compute_edit_result(
    root: Path, path: str, target_text: str, replacement: str, replace_all: bool
) -> tuple[Optional[Path], str, str, str, Optional[str]]:
    if not target_text:
        return None, "", "", "", "Target text cannot be empty."
    resolved = resolve_workspace_path(root, path)
    rel = _rel_display(root, resolved)
    if not resolved.exists() or not resolved.is_file():
        return None, rel, "", "", f"File not found: {rel}"
    before, read_err = _read_existing_text_strict(resolved, rel, strict_utf8=True)
    if read_err:
        return None, rel, "", "", read_err

    effective_target = target_text
    effective_replacement = replacement
    occurrences = before.count(effective_target)
    if occurrences == 0 and "\r\n" in before and "\r\n" not in target_text and "\n" in target_text:
        crlf_target = target_text.replace("\n", "\r\n")
        crlf_count = before.count(crlf_target)
        if crlf_count > 0:
            effective_target = crlf_target
            effective_replacement = replacement.replace("\r\n", "\n").replace("\n", "\r\n")
            occurrences = crlf_count

    if occurrences == 0:
        return None, rel, before, "", f"Target snippet not found in {rel}."
    if occurrences > 1 and not replace_all:
        return None, rel, before, "", f"Target snippet matched {occurrences} times in {rel}; set replace_all=true or pass more context."

    after = (
        before.replace(effective_target, effective_replacement)
        if replace_all
        else before.replace(effective_target, effective_replacement, 1)
    )
    if len(after.encode("utf-8")) > _MAX_WRITE_BYTES:
        return None, rel, "", "", f"Edited content exceeds 2 MB limit: {rel}"
    return resolved, rel, before, after, None


def preview_edit_file(args: Dict[str, Any], workspace_root: Optional[Path]) -> Dict[str, Any]:
    """Compute pre-approval validation and diff preview for `edit_file`."""
    if not workspace_root:
        return {"ok": False, "error": "No workspace folder is configured."}
    root = workspace_root.resolve()
    _res, rel, before, after, err = _compute_edit_result(
        root,
        "" if args.get("path") is None else str(args.get("path")),
        "" if args.get("target") is None else str(args.get("target")),
        "" if args.get("replacement") is None else str(args.get("replacement")),
        _coerce_bool(args.get("replace_all"), False),
    )
    if err:
        return {"ok": False, "path": rel, "error": err}
    return {"ok": True, "path": rel, "summary": f"Edit {rel}", "diff": _unified_diff_preview(rel, before, after)}


def tool_edit_file(
    workspace_root: Path,
    path: Optional[str] = "",
    target: Optional[str] = "",
    replacement: Optional[str] = "",
    replace_all: Any = False,
) -> Dict[str, Any]:
    """Apply an exact substring replacement inside a workspace file and return unified diff."""
    safe_path = "" if path is None else str(path)
    safe_target = "" if target is None else str(target)
    safe_replacement = "" if replacement is None else str(replacement)
    allow_all = _coerce_bool(replace_all, False)
    try:
        root = workspace_root.resolve()
        resolved, rel, before, after, err = _compute_edit_result(root, safe_path, safe_target, safe_replacement, allow_all)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}

    if err or resolved is None:
        return {"ok": False, "error": err or "Edit failed."}
    try:
        _atomic_write_workspace_bytes(root, resolved, after.encode("utf-8"))
    except (PermissionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    applied_count = before.count(safe_target) or before.count(safe_target.replace("\n", "\r\n"))
    return {
        "ok": True,
        "path": rel,
        "replacements": applied_count if allow_all else 1,
        "diff": _unified_diff_preview(rel, before, after),
    }


def _resolve_delete_target(root: Path, path: str) -> tuple[Path, str, bool]:
    """Validate deletion target inside workspace without following a final leaf symlink."""
    resolved = resolve_workspace_path(root, path)
    raw = (path or ".").strip()
    cand_in = Path(raw)
    raw_cand = cand_in if cand_in.is_absolute() else (root / cand_in)
    try:
        parent_res = raw_cand.parent.resolve(strict=False)
        leaf_path = parent_res / raw_cand.name
        if raw_cand.name and parent_res.is_relative_to(root) and _is_reparse_link(leaf_path):
            rel_parts = leaf_path.relative_to(root).parts
            _validate_rel_parts(rel_parts)
            if (rel_parts and _is_blocked_rel_parts(rel_parts)) or _is_protected_app_path(leaf_path):
                raise PermissionError(f"Access to protected path '{leaf_path.name}' is blocked.")
            return leaf_path, _rel_display(root, leaf_path), True
    except PermissionError:
        raise
    except OSError:
        pass
    return resolved, _rel_display(root, resolved), False


def _compute_delete_preview(root: Path, path: str) -> tuple[Optional[Path], str, str, Optional[str]]:
    target, rel, is_link = _resolve_delete_target(root, path)
    if is_link:
        if target.is_dir():
            return None, rel, "", f"Target path is a directory link (only files can be deleted): {rel}"
        diff = f"--- a/{rel}\n+++ /dev/null\n[symlink]"
        return target, rel, diff, None
    if not target.exists():
        return None, rel, "", f"File not found: {rel}"
    if target.is_dir():
        return None, rel, "", f"Target path is a directory (only files can be deleted): {rel}"
    try:
        if target.stat().st_size > _MAX_WRITE_BYTES:
            return None, rel, "", f"File exceeds {_MAX_WRITE_BYTES // 1_048_576} MB delete limit: {rel}"
        raw = target.read_bytes()
    except OSError as exc:
        return None, rel, "", str(exc)
    if b"\x00" in raw[:8192]:
        diff = f"--- a/{rel}\n+++ /dev/null\n[binary file: {len(raw)} bytes]"
    else:
        diff = _unified_diff_preview(rel, raw.decode("utf-8", errors="replace"), "")
    return target, rel, diff, None


def preview_delete_file(args: Dict[str, Any], workspace_root: Optional[Path]) -> Dict[str, Any]:
    """Compute pre-approval validation and diff preview for `delete_file`."""
    if not workspace_root:
        return {"ok": False, "error": "No workspace folder is configured."}
    root = workspace_root.resolve()
    _res, rel, diff, err = _compute_delete_preview(root, "" if args.get("path") is None else str(args.get("path")))
    if err:
        return {"ok": False, "path": rel, "error": err}
    return {"ok": True, "path": rel, "summary": f"Delete {rel}", "diff": diff}


def tool_delete_file(workspace_root: Path, path: Optional[str] = "") -> Dict[str, Any]:
    """Delete an existing file inside the workspace and return diff metadata."""
    safe_path = "" if path is None else str(path)
    try:
        root = workspace_root.resolve()
        resolved, rel, diff, err = _compute_delete_preview(root, safe_path)
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}
    if err or resolved is None:
        return {"ok": False, "error": err or "Delete failed."}
    try:
        resolved.unlink()
    except OSError as exc:
        return {"ok": False, "error": f"Failed to delete {rel}: {exc}"}
    return {"ok": True, "path": rel, "deleted": True, "diff": diff}


def capture_workspace_undo_snapshot(workspace_dir: str, tool_name: str, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Capture exact pre-mutation file bytes, hash, and newly created parent dirs before a mutating tool executes."""
    if tool_name not in ("write_file", "edit_file", "delete_file") or not workspace_dir:
        return None
    raw_path = "" if args.get("path") is None else str(args.get("path"))
    if not raw_path.strip():
        return None
    try:
        root = Path(workspace_dir).resolve()
        if tool_name == "delete_file":
            target, _del_rel, is_link = _resolve_delete_target(root, raw_path)
            if is_link:
                return None
        else:
            target = resolve_workspace_path(root, raw_path, check_blocked=True)
    except (PermissionError, OSError):
        return None

    rel = _rel_display(root, target)
    if target.exists():
        if target.is_dir():
            return None
        try:
            if target.stat().st_size > _MAX_WRITE_BYTES:
                return None
            before_raw = target.read_bytes()
        except OSError:
            return None
        return {
            "tool_name": tool_name,
            "workspace_dir": str(root),
            "rel_path": rel,
            "existed_before": 1,
            "before_raw": before_raw,
            "before_sha256": hashlib.sha256(before_raw).hexdigest(),
            "created_dirs": [],
        }

    if tool_name != "write_file":
        return None
    created_dirs: List[str] = []
    cur_parent = target.parent
    while cur_parent != root and not cur_parent.exists():
        created_dirs.append(_rel_display(root, cur_parent))
        cur_parent = cur_parent.parent
    return {
        "tool_name": tool_name,
        "workspace_dir": str(root),
        "rel_path": rel,
        "existed_before": 0,
        "before_raw": None,
        "before_sha256": "",
        "created_dirs": created_dirs,
    }


def finalize_workspace_undo_snapshot(snapshot: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Compute post-mutation sha256 and filter out no-op mutations after a tool succeeds."""
    if not snapshot:
        return None
    try:
        root = Path(snapshot["workspace_dir"]).resolve()
        target = resolve_workspace_path(root, snapshot["rel_path"], check_blocked=True)
    except (PermissionError, OSError):
        return None

    if target.exists() and target.is_file():
        try:
            after_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        except OSError:
            after_sha = ""
        if snapshot["existed_before"] == 1 and after_sha == snapshot["before_sha256"]:
            return None
    else:
        after_sha = ""
        if snapshot["existed_before"] == 0:
            return None

    out = dict(snapshot)
    out["after_sha256"] = after_sha
    return out


def compute_disk_file_state(workspace_dir: str, rel_path: str) -> Dict[str, Any]:
    """Inspect current disk presence & sha256 for reversal conflict detection without escaping workspace."""
    try:
        root = Path(workspace_dir).resolve()
        target = resolve_workspace_path(root, rel_path, check_blocked=True)
    except (PermissionError, OSError) as exc:
        return {"exists": False, "is_dir": False, "sha256": "", "error": str(exc)}
    if not target.exists():
        return {"exists": False, "is_dir": False, "sha256": "", "error": ""}
    if target.is_dir():
        return {"exists": True, "is_dir": True, "sha256": "", "error": f"Path is currently a directory: {rel_path}"}
    try:
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError as exc:
        return {"exists": True, "is_dir": False, "sha256": "", "error": str(exc)}
    return {"exists": True, "is_dir": False, "sha256": sha, "error": ""}


def apply_workspace_undo_op(op: Dict[str, Any]) -> tuple[bool, str]:
    """Restore one recorded workspace mutation safely inside its original workspace root."""
    ws_str = str(op.get("workspace_dir") or "").strip()
    rel = str(op.get("rel_path") or "").strip()
    if not ws_str or not rel:
        return False, "Missing workspace path in undo snapshot."
    root_cand = Path(ws_str)
    if not root_cand.is_dir():
        return False, f"Workspace folder no longer exists: {ws_str}"

    try:
        root = root_cand.resolve()
        target = resolve_workspace_path(root, rel, check_blocked=True)
    except (PermissionError, OSError) as exc:
        return False, f"Unsafe revert target '{rel}': {exc}"

    if target.exists() and target.is_dir():
        return False, f"Cannot revert file onto existing directory: {rel}"

    if int(op.get("existed_before") or 0):
        raw_blob = op.get("before_bytes")
        raw_bytes = bytes(raw_blob) if raw_blob is not None else b""
        if int(op.get("is_compressed") or 0):
            try:
                raw_bytes = zlib.decompress(raw_bytes)
            except zlib.error as exc:
                return False, f"Corrupt undo snapshot for '{rel}': {exc}"
        expected_sha = str(op.get("before_sha256") or "")
        if expected_sha and hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
            return False, f"Snapshot checksum mismatch for '{rel}'."
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_workspace_bytes(root, target, raw_bytes)
        except (PermissionError, OSError) as exc:
            return False, f"Failed restoring '{rel}': {exc}"
        return True, ""

    try:
        del_target, _rel_disp, _is_link = _resolve_delete_target(root, rel)
        if del_target.exists() or _is_reparse_link(del_target):
            del_target.unlink()
    except (PermissionError, OSError) as exc:
        return False, f"Failed deleting created file '{rel}': {exc}"

    raw_dirs = op.get("created_dirs") or []
    for d_rel in raw_dirs:
        try:
            d_path = resolve_workspace_path(root, str(d_rel), check_blocked=True)
            if d_path != root and not _is_reparse_link(d_path) and d_path.is_dir() and not any(d_path.iterdir()):
                d_path.rmdir()
        except (PermissionError, OSError):
            pass
    return True, ""


def _ws_handler(fn):
    accepted = {k for k in inspect.signature(fn).parameters if k != "workspace_root"}

    def _wrapped(workspace_dir: str = "", **kwargs: Any) -> Dict[str, Any]:
        if not workspace_dir:
            return {"ok": False, "error": "No workspace folder is configured."}
        filtered = {k: v for k, v in kwargs.items() if k in accepted}
        return fn(Path(workspace_dir), **filtered)

    return _wrapped


def register_workspace_tools() -> None:
    """Register sandboxed read and write workspace tools in the unified registry."""
    register_tool(
        ToolSpec(
            name="list_dir",
            description="List files and subdirectories inside the active workspace folder.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory path inside workspace (default '.')."},
                    "max_depth": {"type": "integer", "description": "Directory depth between 1 and 5 (default 2)."},
                },
                "required": [],
            },
            category="workspace_read",
            requires_workspace=True,
            mutating=False,
            handler=_ws_handler(tool_list_dir),
        )
    )
    register_tool(
        ToolSpec(
            name="read_file",
            description="Read a line-numbered text slice (up to 250 lines) from a file inside the workspace.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the file inside workspace."},
                    "start_line": {"type": "integer", "description": "1-based starting line number (default 1)."},
                    "end_line": {"type": "integer", "description": "1-based inclusive end line number (default 250)."},
                },
                "required": ["path"],
            },
            category="workspace_read",
            requires_workspace=True,
            mutating=False,
            handler=_ws_handler(tool_read_file),
        )
    )
    register_tool(
        ToolSpec(
            name="view_image",
            description="Visually inspect a raster image (PNG, JPEG, GIF, WebP, up to 5 MB) inside the workspace.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the image file inside workspace."},
                },
                "required": ["path"],
            },
            category="workspace_read",
            requires_workspace=True,
            mutating=False,
            handler=_ws_handler(tool_view_image),
        )
    )
    register_tool(
        ToolSpec(
            name="search_files",
            description="Search text or regex patterns across files inside the workspace.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Substring or regex pattern to search for."},
                    "path": {"type": "string", "description": "Relative directory or file path (default '.')."},
                    "glob_pattern": {"type": "string", "description": "Optional filename glob filter (e.g. '*.py')."},
                    "is_regex": {"type": "boolean", "description": "Treat query as regular expression (default false)."},
                },
                "required": ["query"],
            },
            category="workspace_read",
            requires_workspace=True,
            mutating=False,
            handler=_ws_handler(tool_search_files),
        )
    )
    register_tool(
        ToolSpec(
            name="write_file",
            description="Create or overwrite a text file inside the workspace.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative target file path inside workspace."},
                    "content": {"type": "string", "description": "Full text content to write."},
                    "overwrite": {"type": "boolean", "description": "Allow overwriting an existing file (default true)."},
                },
                "required": ["path", "content"],
            },
            category="workspace_write",
            requires_workspace=True,
            mutating=True,
            handler=_ws_handler(tool_write_file),
            preview_fn=preview_write_file,
        )
    )
    register_tool(
        ToolSpec(
            name="edit_file",
            description="Replace an exact existing text block in a workspace file.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative target file path inside workspace."},
                    "target": {"type": "string", "description": "Exact existing text to replace."},
                    "replacement": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": "boolean", "description": "Replace all occurrences instead of requiring a unique match."},
                },
                "required": ["path", "target", "replacement"],
            },
            category="workspace_write",
            requires_workspace=True,
            mutating=True,
            handler=_ws_handler(tool_edit_file),
            preview_fn=preview_edit_file,
        )
    )
    register_tool(
        ToolSpec(
            name="delete_file",
            description="Delete an existing file inside the workspace.",
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative target file path inside workspace."},
                },
                "required": ["path"],
            },
            category="workspace_write",
            requires_workspace=True,
            mutating=True,
            handler=_ws_handler(tool_delete_file),
            preview_fn=preview_delete_file,
        )
    )
