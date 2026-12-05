"""Lossless JSON & Markdown chat import/export service with size bounds and encoding fallbacks."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from chatint.catalog import (
    clamp_max_context as _clamp_max_context,
    normalize_agent_mode as _normalize_agent_mode,
    normalize_thinking_level as _normalize_thinking_level,
)

MAX_IMPORT_BYTES = 25 * 1024 * 1024  # 25 MB safety limit

_CONV_META_RE = re.compile(r"^<!--\s*chatint-conv-meta:\s*(\{.*\})\s*-->$")
_MSG_META_RE = re.compile(r"^<!--\s*chatint-msg-meta:\s*(\{.*\})\s*-->$")
_THOUGHT_DELIM_RE = re.compile(
    r"<!--\s*chatint-thought-start\s*-->\s*<details>\s*<summary>\s*Thought Process\s*</summary>\s*([\s\S]*?)\s*</details>\s*<!--\s*chatint-thought-end\s*-->",
    re.IGNORECASE,
)
_LEGACY_THOUGHT_RE = re.compile(
    r"<details>\s*<summary>\s*Thought Process\s*</summary>\s*([\s\S]*?)\s*</details>",
    re.IGNORECASE,
)


def _sanitize_msg_role(role: Any) -> str:
    val = str(role or "user").strip().lower()
    return val if val in ("user", "assistant", "system") else "user"


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        fval = float(val)
        if not math.isfinite(fval):
            return 0
        return max(0, int(fval))
    except (TypeError, ValueError, OverflowError):
        return 0


def _sanitize_media_list(raw_media: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_media, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw_media:
        if not isinstance(item, dict):
            continue
        fname = str(item.get("filename") or "").strip()
        if not fname:
            continue
        kind = str(item.get("kind") or "file").strip().lower()
        if kind not in ("image", "audio", "video", "file"):
            kind = "file"
        out.append({
            "id": str(item.get("id") or fname.rsplit(".", 1)[0]).strip(),
            "filename": fname,
            "mime_type": str(item.get("mime_type") or "application/octet-stream").strip(),
            "kind": kind,
            "size_bytes": _safe_nonneg_int(item.get("size_bytes")),
            "label": str(item.get("label") or "").strip()[:120],
        })
    return out


_MD_ATTACHMENT_NOTE_RE = re.compile(r"^>\s*\*\[Attachment:\s+[^\]]+\]\*\s*$")


def read_chat_file_safely(path: Path) -> str:
    """Read an imported chat file with a 25 MB cap and UTF-8-BOM / CP1252 fallback decoding."""
    if not path.exists() or not path.is_file():
        raise FileNotFoundError("File does not exist.")
    size = path.stat().st_size
    if size > MAX_IMPORT_BYTES:
        raise ValueError("Import file exceeds the 25 MB maximum size limit.")
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _escape_details_for_markdown(thought: str) -> str:
    escaped = re.sub(r"</details>", "&lt;/details&gt;", thought, flags=re.IGNORECASE)
    escaped = re.sub(r"<!--\s*chatint-thought-end\s*-->", "&lt;!-- chatint-thought-end --&gt;", escaped, flags=re.IGNORECASE)
    return re.sub(
        r"(?im)^(###)(\s+(?:User|System|Assistant)\b)",
        r"&#35;&#35;&#35;\2",
        escaped,
    )


def _unescape_details_from_markdown(thought: str) -> str:
    unescaped = re.sub(r"&lt;/details&gt;", "</details>", thought, flags=re.IGNORECASE)
    unescaped = re.sub(r"&lt;!--\s*chatint-thought-end\s*--&gt;", "<!-- chatint-thought-end -->", unescaped, flags=re.IGNORECASE)
    return re.sub(r"(?im)^&#35;&#35;&#35;(\s+(?:User|System|Assistant)\b)", r"###\1", unescaped)


def _is_opening_fence(stripped: str) -> Optional[str]:
    """Return the opening fence token (` ``` ` or `~~~`) if `stripped` is a valid CommonMark opening fence."""
    m = re.match(r"^(`{3,}|~{3,})", stripped)
    if not m:
        return None
    f_str = m.group(1)
    if f_str[0] == "`" and "`" in stripped[len(f_str) :]:
        return None
    return f_str


def _transform_non_fenced_lines(text: str, transform_fn) -> str:
    """Apply `transform_fn` only to lines outside properly closed Markdown code fences."""
    if not text:
        return ""
    lines = text.splitlines(keepends=True)
    raw_stripped = [ln.rstrip("\r\n") for ln in lines]
    max_bt, max_td, _, _ = _precompute_closing_state(raw_stripped)
    in_char = ""
    in_len = 0
    out: List[str] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not in_char:
            f_str = _is_opening_fence(stripped)
            if f_str:
                max_avail = max_bt[idx] if f_str[0] == "`" else max_td[idx]
                if max_avail >= len(f_str):
                    in_char = f_str[0]
                    in_len = len(f_str)
                out.append(line)
                continue
        else:
            f_match = re.match(r"^(`{3,}|~{3,})", stripped)
            if f_match:
                f_str = f_match.group(1)
                if f_str[0] == in_char and len(f_str) >= in_len and stripped == f_str:
                    in_char = ""
                    in_len = 0
                    out.append(line)
                    continue
        out.append(line if in_char else transform_fn(line))
    return "".join(out)


def _escape_content_for_markdown(content: str) -> str:
    """Escape un-fenced turn headers, ChatInt markers, and unclosed fences in message content for lossless round-trips."""
    def _esc_line(line: str) -> str:
        line = re.sub(r"(?i)^(\s*)###(\s+(?:User|System|Assistant)\b)", r"\1&#35;&#35;&#35;\2", line)
        line = re.sub(r"(?i)<details>(?=\s*(?:<summary>\s*Thought Process\s*</summary>|$))", r"&lt;details&gt;", line)
        line = re.sub(r"(?i)<!--(\s*chatint-(?:thought-start|thought-end|msg-meta:|conv-meta:))", r"&lt;!--\1", line)
        return line

    escaped = _transform_non_fenced_lines(content, _esc_line)
    # Also escape any unclosed opening fence lines (where max_avail < fence_len) so they cannot swallow later turns.
    lines = escaped.splitlines(keepends=True)
    raw_stripped = [ln.rstrip("\r\n") for ln in lines]
    max_bt, max_td, _, _ = _precompute_closing_state(raw_stripped)
    in_char = ""
    in_len = 0
    out: List[str] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not in_char:
            f_str = _is_opening_fence(stripped)
            if f_str:
                max_avail = max_bt[idx] if f_str[0] == "`" else max_td[idx]
                if max_avail >= len(f_str):
                    in_char = f_str[0]
                    in_len = len(f_str)
                else:
                    line = re.sub(
                        r"^(\s*)(`{3,}|~{3,})",
                        lambda m: m.group(1) + ("&#96;" * len(m.group(2)) if m.group(2)[0] == "`" else "&#126;" * len(m.group(2))),
                        line,
                    )
        else:
            f_match = re.match(r"^(`{3,}|~{3,})", stripped)
            if f_match and f_match.group(1)[0] == in_char and len(f_match.group(1)) >= in_len and stripped == f_match.group(1):
                in_char = ""
                in_len = 0
        out.append(line)
    return "".join(out)


def _unescape_content_from_markdown(content: str) -> str:
    """Restore escaped turn headers, ChatInt markers, and escaped unclosed fences in imported Markdown message bodies."""
    def _unesc_line(line: str) -> str:
        line = re.sub(r"(?i)^(\s*)&#35;&#35;&#35;(\s+(?:User|System|Assistant)\b)", r"\1###\2", line)
        line = re.sub(r"(?i)&lt;details&gt;(?=\s*(?:<summary>\s*Thought Process\s*</summary>|$))", r"<details>", line)
        line = re.sub(r"(?i)&lt;!--(\s*chatint-(?:thought-start|thought-end|msg-meta:|conv-meta:))", r"<!--\1", line)
        line = re.sub(
            r"^(\s*)((?:&#96;){3,}|(?:&#126;){3,})",
            lambda m: m.group(1) + ("`" * (len(m.group(2)) // 5) if "96" in m.group(2) else "~" * (len(m.group(2)) // 6)),
            line,
        )
        return line

    return _transform_non_fenced_lines(content, _unesc_line)


def _dump_meta_json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":")).replace("-->", "--\\u003e")


def format_conversation_markdown(conv: Dict[str, Any]) -> str:
    """Export a conversation to Markdown while preserving settings, per-message metrics, traces, and ledger totals."""
    lines = [f"# {conv.get('title') or 'Conversation'}\n"]

    conv_meta: Dict[str, Any] = {
        "max_context_messages": _clamp_max_context(conv.get("max_context_messages"), default=30),
        "agent_mode": _normalize_agent_mode(conv.get("agent_mode")),
        "is_auto_named": bool(conv.get("is_auto_named", True)),
    }
    if conv.get("workspace_dir"):
        conv_meta["workspace_dir"] = str(conv["workspace_dir"])
    if isinstance(conv.get("created_at"), (int, float)):
        conv_meta["created_at"] = float(conv["created_at"])
    if isinstance(conv.get("updated_at"), (int, float)):
        conv_meta["updated_at"] = float(conv["updated_at"])
    if isinstance(conv.get("token_stats"), dict):
        conv_meta["token_stats"] = conv["token_stats"]
    if isinstance(conv.get("token_ledger"), list) and conv["token_ledger"]:
        conv_meta["token_ledger"] = conv["token_ledger"]
    lines.append(f"<!-- chatint-conv-meta: {_dump_meta_json(conv_meta)} -->\n")

    if conv.get("system_prompt"):
        sys_lines = str(conv["system_prompt"]).splitlines() or [""]
        prefixed_sys = [f"> **System Prompt:** {sys_lines[0]}"]
        prefixed_sys.extend(f"> {line}" for line in sys_lines[1:])
        lines.append("\n".join(prefixed_sys) + "\n")

    for msg in conv.get("messages", []):
        role = msg.get("role", "user")
        if role == "user":
            role_title = "User"
        elif role == "system":
            role_title = "System"
        else:
            role_title = f"Assistant ({msg.get('model_id') or 'Model'})"
        lines.append(f"### {role_title}\n")

        msg_meta: Dict[str, Any] = {}
        if msg.get("provider_id"):
            msg_meta["provider_id"] = msg["provider_id"]
        if msg.get("provider_name"):
            msg_meta["provider_name"] = msg["provider_name"]
        if msg.get("model_id"):
            msg_meta["model_id"] = msg["model_id"]
        if msg.get("thinking_level") and msg.get("thinking_level") != "none":
            msg_meta["thinking_level"] = msg["thinking_level"]
        for tok_k in ("prompt_tokens", "completion_tokens", "cached_tokens", "duration_ms", "worked_ms"):
            if _safe_nonneg_int(msg.get(tok_k)) > 0:
                msg_meta[tok_k] = _safe_nonneg_int(msg.get(tok_k))
        if isinstance(msg.get("tool_trace"), list) and msg["tool_trace"]:
            msg_meta["tool_trace"] = [item for item in msg["tool_trace"] if isinstance(item, dict)]
        if isinstance(msg.get("media"), list) and msg["media"]:
            msg_meta["media"] = [item for item in msg["media"] if isinstance(item, dict) and item.get("filename")]
        if isinstance(msg.get("created_at"), (int, float)):
            msg_meta["created_at"] = float(msg["created_at"])
        if msg_meta:
            lines.append(f"<!-- chatint-msg-meta: {_dump_meta_json(msg_meta)} -->\n")

        if msg.get("thinking_content"):
            escaped_thought = _escape_details_for_markdown(str(msg["thinking_content"]))
            lines.append(
                "<!-- chatint-thought-start -->\n"
                f"<details><summary>Thought Process</summary>\n\n{escaped_thought}\n\n</details>\n"
                "<!-- chatint-thought-end -->\n"
            )
        escaped_body = _escape_content_for_markdown(str(msg.get("content", "") or ""))
        if isinstance(msg.get("media"), list) and msg["media"]:
            att_notes = []
            for m_item in msg["media"]:
                if not isinstance(m_item, dict) or not m_item.get("filename"):
                    continue
                sz = _safe_nonneg_int(m_item.get("size_bytes"))
                sz_lbl = f"{sz / 1_048_576:.1f} MB" if sz >= 1_048_576 else (f"{sz / 1024:.1f} KB" if sz >= 1024 else f"{sz} B")
                att_notes.append(f"> *[Attachment: {m_item['filename']} ({m_item.get('mime_type') or 'file'}, {sz_lbl})]*")
            if att_notes:
                escaped_body = f"{escaped_body}\n\n" + "\n".join(att_notes) if escaped_body.strip() else "\n".join(att_notes)
        lines.append(f"{escaped_body}\n")

    return "\n".join(lines)


def _normalize_json_msg(m: Dict[str, Any]) -> Dict[str, Any]:
    raw_trace = m.get("tool_trace")
    tool_trace = [item for item in raw_trace if isinstance(item, dict)] if isinstance(raw_trace, list) else []
    raw_media = m.get("media")
    media_list = _sanitize_media_list(raw_media)
    out: Dict[str, Any] = {
        "role": _sanitize_msg_role(m.get("role", "user")),
        "content": str(m.get("content", "") or ""),
        "thinking_content": str(m.get("thinking_content", "") or ""),
        "provider_id": str(m.get("provider_id", "") or ""),
        "provider_name": str(m.get("provider_name", "") or ""),
        "model_id": str(m.get("model_id", "") or ""),
        "thinking_level": _normalize_thinking_level(m.get("thinking_level", "none")),
        "prompt_tokens": _safe_nonneg_int(m.get("prompt_tokens")),
        "completion_tokens": _safe_nonneg_int(m.get("completion_tokens")),
        "cached_tokens": _safe_nonneg_int(m.get("cached_tokens")),
        "duration_ms": _safe_nonneg_int(m.get("duration_ms")),
        "worked_ms": _safe_nonneg_int(m.get("worked_ms")),
        "tool_trace": tool_trace,
        "media": media_list,
    }
    if (
        isinstance(m.get("created_at"), (int, float))
        and type(m.get("created_at")) is not bool
        and math.isfinite(float(m["created_at"]))
    ):
        out["created_at"] = float(m["created_at"])
    return out


def _precompute_closing_state(lines: List[str]) -> tuple[List[int], List[int], int, int]:
    """Precompute linear O(N) ahead closing-fence lengths and last thought/details indices."""
    n = len(lines)
    max_bt = [0] * n
    max_td = [0] * n
    best_bt = 0
    best_td = 0
    last_thought_end = -1
    last_details_end = -1
    close_fence_re = re.compile(r"^(`{3,}|~{3,})$")

    for j in range(n - 1, -1, -1):
        max_bt[j] = best_bt
        max_td[j] = best_td
        s = lines[j].strip()
        m = close_fence_re.match(s)
        if m:
            tok = m.group(1)
            if tok[0] == "`" and len(tok) > best_bt:
                best_bt = len(tok)
            elif tok[0] == "~" and len(tok) > best_td:
                best_td = len(tok)
        low = s.lower()
        if last_thought_end == -1 and "<!-- chatint-thought-end -->" in low:
            last_thought_end = j
        if last_details_end == -1 and "</details>" in low:
            last_details_end = j

    return max_bt, max_td, last_thought_end, last_details_end


def parse_chat_file_content(content: str, filename: str = "") -> Dict[str, Any]:
    """
    Parse exported .json or .md chat content into a structured dictionary containing
    title, system_prompt, max_context, optional created_at, and messages.
    """
    if content and len(content.encode("utf-8", errors="ignore")) > MAX_IMPORT_BYTES:
        raise ValueError("Imported chat content exceeds the 25 MB maximum size limit.")

    content_str = (content or "").lstrip("\ufeff").strip()
    if not content_str:
        return {"title": "Imported Chat", "system_prompt": "", "max_context": 30, "messages": []}

    # 1. Try parsing JSON first
    try:
        data = json.loads(content_str)
        if isinstance(data, dict):
            raw_title = data.get("title")
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else ((Path(filename).stem if filename else "") or "Imported Chat")
            raw_sys = data.get("system_prompt")
            system_prompt = raw_sys if isinstance(raw_sys, str) else ""
            max_context = _clamp_max_context(data.get("max_context_messages"), default=30)
            messages = [_normalize_json_msg(m) for m in (data.get("messages") or []) if isinstance(m, dict)]
            res: Dict[str, Any] = {
                "title": title,
                "system_prompt": system_prompt,
                "max_context": max_context,
                "workspace_dir": str(data.get("workspace_dir") or "").strip(),
                "agent_mode": _normalize_agent_mode(data.get("agent_mode")),
                "messages": messages,
            }
            if isinstance(data.get("is_auto_named"), bool):
                res["is_auto_named"] = data["is_auto_named"]
            if isinstance(data.get("created_at"), (int, float)) and type(data.get("created_at")) is not bool:
                res["created_at"] = float(data["created_at"])
            if isinstance(data.get("updated_at"), (int, float)) and type(data.get("updated_at")) is not bool:
                res["updated_at"] = float(data["updated_at"])
            if isinstance(data.get("token_stats"), dict):
                res["token_stats"] = data["token_stats"]
            if isinstance(data.get("token_ledger"), list):
                res["token_ledger"] = [r for r in data["token_ledger"] if isinstance(r, dict)]
            return res
        if isinstance(data, list):
            messages = [_normalize_json_msg(m) for m in data if isinstance(m, dict)]
            return {
                "title": (Path(filename).stem if filename else "") or "Imported Chat",
                "system_prompt": "",
                "max_context": 30,
                "workspace_dir": "",
                "agent_mode": "manual",
                "messages": messages,
            }
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    # 2. Parse Markdown format (fence-aware with unclosed-fence protection, system turns, and metadata)
    title = ""
    max_context = 30
    conv_workspace_dir = ""
    conv_agent_mode = "manual"
    conv_is_auto_named: Optional[bool] = None
    conv_created_at: Optional[float] = None
    conv_updated_at: Optional[float] = None
    conv_token_stats: Optional[Dict[str, Any]] = None
    conv_token_ledger: Optional[List[Dict[str, Any]]] = None
    system_lines: List[str] = []
    messages = []

    raw_lines = content_str.splitlines()
    max_bt_ahead, max_td_ahead, last_thought_end, last_details_end = _precompute_closing_state(raw_lines)
    in_fence_char = ""
    in_fence_len = 0
    in_delimited_thought = False
    in_legacy_details = False
    collecting_sys_quote = False
    has_conv_meta = False
    current_role: Optional[str] = None
    current_model_id = ""
    current_msg_meta: Dict[str, Any] = {}
    current_body_lines: List[str] = []

    def _flush_current_message() -> None:
        if current_role is None:
            return
        body = "\n".join(current_body_lines).strip()
        thinking_content = ""

        if current_role == "assistant":
            # Build fence-masked body with identical offsets so fenced code blocks never match thought regexes
            f_lines = body.splitlines(keepends=True)
            f_stripped = [ln.rstrip("\r\n") for ln in f_lines]
            f_bt, f_td, _, _ = _precompute_closing_state(f_stripped)
            f_char, f_len = "", 0
            masked_parts: List[str] = []
            for f_idx, f_ln in enumerate(f_lines):
                st = f_ln.strip()
                is_fenced_line = bool(f_char)
                if not f_char:
                    open_f = _is_opening_fence(st)
                    if open_f:
                        avail = f_bt[f_idx] if open_f[0] == "`" else f_td[f_idx]
                        if avail >= len(open_f):
                            f_char, f_len = open_f[0], len(open_f)
                            is_fenced_line = True
                else:
                    fm = re.match(r"^(`{3,}|~{3,})", st)
                    if fm and fm.group(1)[0] == f_char and len(fm.group(1)) >= f_len and st == fm.group(1):
                        f_char, f_len = "", 0
                        is_fenced_line = True
                masked_parts.append(re.sub(r"[^\r\n]", " ", f_ln) if is_fenced_line else f_ln)
            search_body = "".join(masked_parts)

            delim_match = _THOUGHT_DELIM_RE.search(search_body)
            if not delim_match and body.lstrip().startswith("<!-- chatint-thought-start -->"):
                # Delimited thought block at message start may contain an unclosed code fence
                delim_match = _THOUGHT_DELIM_RE.match(body.lstrip())
                if delim_match:
                    lead_ws = len(body) - len(body.lstrip())
                    thinking_content = _unescape_details_from_markdown(
                        body[lead_ws + delim_match.start(1) : lead_ws + delim_match.end(1)].strip()
                    )
                    body = (body[: lead_ws + delim_match.start()] + "\n" + body[lead_ws + delim_match.end() :]).strip()
                    delim_match = None
            if delim_match:
                thinking_content = _unescape_details_from_markdown(body[delim_match.start(1) : delim_match.end(1)].strip())
                body = (body[: delim_match.start()] + "\n" + body[delim_match.end() :]).strip()
            elif not thinking_content:
                legacy_match = _LEGACY_THOUGHT_RE.search(search_body)
                if legacy_match:
                    thinking_content = _unescape_details_from_markdown(body[legacy_match.start(1) : legacy_match.end(1)].strip())
                    body = (body[: legacy_match.start()] + "\n" + body[legacy_match.end() :]).strip()

        body = _unescape_content_from_markdown(body)

        resolved_thinking = _normalize_thinking_level(
            current_msg_meta.get("thinking_level") or ("medium" if thinking_content else "none")
        )
        raw_trace = current_msg_meta.get("tool_trace")
        msg_trace = [item for item in raw_trace if isinstance(item, dict)] if isinstance(raw_trace, list) else []
        msg_media = _sanitize_media_list(current_msg_meta.get("media"))
        if msg_media and body:
            body_lines = body.splitlines()
            while body_lines and (not body_lines[-1].strip() or _MD_ATTACHMENT_NOTE_RE.match(body_lines[-1].strip())):
                if _MD_ATTACHMENT_NOTE_RE.match(body_lines[-1].strip()):
                    body_lines.pop()
                elif len(body_lines) >= 2 and _MD_ATTACHMENT_NOTE_RE.match(body_lines[-2].strip()):
                    body_lines.pop()
                else:
                    break
            body = "\n".join(body_lines).rstrip()
        msg_entry: Dict[str, Any] = {
            "role": current_role,
            "content": body,
            "thinking_content": thinking_content,
            "provider_id": str(current_msg_meta.get("provider_id", "") or ""),
            "provider_name": str(current_msg_meta.get("provider_name", "") or ""),
            "model_id": str(current_msg_meta.get("model_id") or current_model_id or ""),
            "thinking_level": resolved_thinking,
            "prompt_tokens": _safe_nonneg_int(current_msg_meta.get("prompt_tokens")),
            "completion_tokens": _safe_nonneg_int(current_msg_meta.get("completion_tokens")),
            "cached_tokens": _safe_nonneg_int(current_msg_meta.get("cached_tokens")),
            "duration_ms": _safe_nonneg_int(current_msg_meta.get("duration_ms")),
            "worked_ms": _safe_nonneg_int(current_msg_meta.get("worked_ms")),
            "tool_trace": msg_trace,
            "media": msg_media,
        }
        if (
            isinstance(current_msg_meta.get("created_at"), (int, float))
            and type(current_msg_meta.get("created_at")) is not bool
            and math.isfinite(float(current_msg_meta["created_at"]))
        ):
            msg_entry["created_at"] = float(current_msg_meta["created_at"])
        messages.append(msg_entry)

    header_re = re.compile(r"^###\s+(User|System|Assistant(?:\s*\((.*)\))?)\s*$", re.IGNORECASE)
    sys_start_re = re.compile(r"^>\s*\*\*System Prompt:\*\*\s*(.*)$")

    for idx, line in enumerate(raw_lines):
        stripped = line.strip()

        if not in_delimited_thought:
            if not in_fence_char:
                f_str = _is_opening_fence(stripped)
                if f_str:
                    max_avail = max_bt_ahead[idx] if f_str[0] == "`" else max_td_ahead[idx]
                    if max_avail >= len(f_str):
                        in_fence_char = f_str[0]
                        in_fence_len = len(f_str)
            else:
                fence_match = re.match(r"^(`{3,}|~{3,})", stripped)
                if fence_match and fence_match.group(1)[0] == in_fence_char and len(fence_match.group(1)) >= in_fence_len and stripped == fence_match.group(1):
                    in_fence_char = ""
                    in_fence_len = 0

        if not in_fence_char:
            if current_role is not None:
                if not in_delimited_thought and "<!-- chatint-thought-start -->" in stripped.lower():
                    if idx <= last_thought_end:
                        in_delimited_thought = True
                if in_delimited_thought and "<!-- chatint-thought-end -->" in stripped.lower():
                    current_body_lines.append(line)
                    in_delimited_thought = False
                    continue

                if not in_delimited_thought:
                    if not in_legacy_details and re.search(
                        r"<details>\s*<summary>\s*Thought Process\s*</summary>", line, re.IGNORECASE
                    ):
                        if idx <= last_details_end:
                            in_legacy_details = True
                    if in_legacy_details and "</details>" in line.lower():
                        current_body_lines.append(line)
                        in_legacy_details = False
                        continue

            if current_role is None:
                cm_match = _CONV_META_RE.match(stripped)
                if cm_match:
                    has_conv_meta = True
                    try:
                        parsed_cm = json.loads(cm_match.group(1))
                        if isinstance(parsed_cm, dict):
                            max_context = _clamp_max_context(parsed_cm.get("max_context_messages"), default=30)
                            if parsed_cm.get("workspace_dir"):
                                conv_workspace_dir = str(parsed_cm["workspace_dir"]).strip()
                            if parsed_cm.get("agent_mode"):
                                conv_agent_mode = _normalize_agent_mode(parsed_cm["agent_mode"])
                            if isinstance(parsed_cm.get("is_auto_named"), bool):
                                conv_is_auto_named = parsed_cm["is_auto_named"]
                            if isinstance(parsed_cm.get("created_at"), (int, float)) and type(parsed_cm.get("created_at")) is not bool:
                                conv_created_at = float(parsed_cm["created_at"])
                            if isinstance(parsed_cm.get("updated_at"), (int, float)) and type(parsed_cm.get("updated_at")) is not bool:
                                conv_updated_at = float(parsed_cm["updated_at"])
                            if isinstance(parsed_cm.get("token_stats"), dict):
                                conv_token_stats = parsed_cm["token_stats"]
                            if isinstance(parsed_cm.get("token_ledger"), list):
                                conv_token_ledger = [r for r in parsed_cm["token_ledger"] if isinstance(r, dict)]
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pass
                    continue

                if not title:
                    t_match = re.match(r"^#\s+(.+)$", line)
                    if t_match:
                        title = t_match.group(1).strip()
                        continue

                s_match = sys_start_re.match(line)
                if s_match:
                    collecting_sys_quote = True
                    first_part = s_match.group(1).strip()
                    if first_part:
                        system_lines.append(first_part)
                    continue
                if collecting_sys_quote:
                    if line.startswith(">"):
                        cont = re.sub(r"^>\s?", "", line)
                        system_lines.append(cont)
                        continue
                    collecting_sys_quote = False

            if not in_delimited_thought and not in_legacy_details:
                if current_role is not None and not any(ln.strip() for ln in current_body_lines):
                    mm_match = _MSG_META_RE.match(stripped)
                    if mm_match:
                        try:
                            parsed_mm = json.loads(mm_match.group(1))
                            if isinstance(parsed_mm, dict):
                                current_msg_meta = parsed_mm
                        except (json.JSONDecodeError, TypeError, ValueError):
                            pass
                        continue

                h_match = header_re.match(stripped)
                if h_match:
                    collecting_sys_quote = False
                    _flush_current_message()
                    role_token = h_match.group(1).lower()
                    if role_token.startswith("user"):
                        current_role = "user"
                        current_model_id = ""
                    elif role_token.startswith("system"):
                        current_role = "system"
                        current_model_id = ""
                    else:
                        current_role = "assistant"
                        current_model_id = (h_match.group(2) or "").strip()
                    current_msg_meta = {}
                    current_body_lines = []
                    continue

        if current_role is not None:
            current_body_lines.append(line)

    _flush_current_message()

    if not title:
        title = (Path(filename).stem if filename else "") or "Imported Chat"
    system_prompt = "\n".join(system_lines).strip()

    if not messages and not has_conv_meta:
        messages.append({
            "role": "user",
            "content": content_str,
            "thinking_content": "",
            "provider_id": "",
            "provider_name": "",
            "model_id": "",
            "thinking_level": "none",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "duration_ms": 0,
            "worked_ms": 0,
            "tool_trace": [],
            "media": [],
        })

    result: Dict[str, Any] = {
        "title": title,
        "system_prompt": system_prompt,
        "max_context": max_context,
        "workspace_dir": conv_workspace_dir,
        "agent_mode": conv_agent_mode,
        "messages": messages,
    }
    if conv_is_auto_named is not None:
        result["is_auto_named"] = conv_is_auto_named
    if conv_created_at is not None:
        result["created_at"] = conv_created_at
    if conv_updated_at is not None:
        result["updated_at"] = conv_updated_at
    if conv_token_stats is not None:
        result["token_stats"] = conv_token_stats
    if conv_token_ledger is not None:
        result["token_ledger"] = conv_token_ledger
    return result
