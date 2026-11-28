"""Thread-safe, atomic .env secret management with DPAPI at-rest encryption."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Dict, Iterable, List, Optional

from chatint.config import DEFAULT_PROVIDERS, ENV_PATH as _DEFAULT_ENV_PATH
from chatint.logging_setup import get_logger, replace_known_secrets
from chatint.storage.dpapi import decrypt_secret_with_status, encrypt_secret_for_storage

_ENV_LOCK = threading.RLock()
_ENV_CACHE: tuple[Optional[Path], Optional[str], Dict[str, str], Dict[str, str]] = (None, None, {}, {})
_logger = get_logger("chatint.storage.secrets")


def _get_env_path() -> Path:
    db_mod = sys.modules.get("chatint.db")
    if db_mod is not None and hasattr(db_mod, "ENV_PATH"):
        return db_mod.ENV_PATH
    return _DEFAULT_ENV_PATH


def mask_api_key(api_key: str) -> str:
    """Return a non-sensitive masked display hint for a saved API key."""
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 4:
        return "•" * len(key)
    if len(key) <= 10:
        return f"{key[:2]}••••{key[-2:]}"
    return f"{key[:4]}••••••{key[-4:]}"


def sanitize_provider_name(name: str) -> str:
    """Remove any non-English alphabet characters from a provider name."""
    return re.sub(r"[^A-Za-z]", "", (name or "").strip())


def is_valid_provider_name(name: str) -> bool:
    """Provider name must consist exclusively of English alphabet letters (A-Z, a-z)."""
    return bool(name and re.fullmatch(r"[A-Za-z]+", name))


def provider_env_key(provider_name: str) -> str:
    clean = sanitize_provider_name(provider_name)
    return f"{clean.upper()}_API_KEY"


def is_saved_secret_non_placeholder(api_key: Optional[str]) -> bool:
    """Return True if api_key is a real configured secret (not blank or 'ollama')."""
    if not api_key:
        return False
    return api_key.strip().lower() not in ("", "ollama")


def _normalize_env_key_name(raw_key: str) -> str:
    clean = (raw_key or "").strip()
    if clean.upper().endswith("_API_KEY"):
        return clean.upper()
    return clean


def _parse_env_value(raw_val: str) -> str:
    val = (raw_val or "").strip()
    if not val:
        return ""
    if val[0] == '"':
        out: List[str] = []
        i = 1
        while i < len(val):
            ch = val[i]
            if ch == '"':
                return "".join(out)
            if ch == "\\" and i + 1 < len(val):
                nxt = val[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                elif nxt in ('"', "\\"):
                    out.append(nxt)
                else:
                    out.append("\\" + nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    if val[0] == "'":
        end_idx = val.find("'", 1)
        if end_idx != -1:
            return val[1:end_idx]
        return val[1:]
    comment_match = re.search(r"\s+#", val)
    if comment_match:
        val = val[: comment_match.start()].rstrip()
    return val


def _format_env_value(value: Any) -> str:
    val = "" if value is None else str(value).replace("\r\n", "\n")
    if val == "":
        return ""
    needs_quotes = any(ch.isspace() for ch in val) or any(ch in val for ch in ("#", '"', "'", "=", "\\"))
    if not needs_quotes:
        return val
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def _atomic_write_env(env_path: Path, content: str) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = env_path.parent / f".{env_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, env_path)
        try:
            os.chmod(env_path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _ensure_env_text_locked(env_path: Path) -> str:
    """Ensure .env is seeded on first creation and return its raw text without re-adding pruned default keys."""
    raw_text = env_path.read_text(encoding="utf-8-sig") if env_path.exists() else ""
    if not raw_text.strip():
        lines = []
        for p in DEFAULT_PROVIDERS:
            clean = sanitize_provider_name(str(p.get("name") or ""))
            if clean:
                raw_api_key = str(p.get("api_key") or "")
                default_val = "ollama" if clean.lower() == "ollama" else raw_api_key
                stored_val = encrypt_secret_for_storage(default_val) if default_val else ""
                lines.append(f"{clean.upper()}_API_KEY={_format_env_value(stored_val)}")
        new_content = "\n".join(lines) + ("\n" if lines else "")
        _atomic_write_env(env_path, new_content)
        return new_content

    return raw_text


def ensure_env_file() -> None:
    with _ENV_LOCK:
        _ensure_env_text_locked(_get_env_path())


def _sync_log_redactor(env_map: Dict[str, str]) -> None:
    secrets = [v for k, v in env_map.items() if k.upper().endswith("_API_KEY") and v]
    replace_known_secrets(secrets)


def _read_env_with_raw_locked(env_path: Path) -> tuple[str, Dict[str, str], Dict[str, str]]:
    """Parse `.env` cleanly using an in-memory cache verified against exact raw file text."""
    global _ENV_CACHE
    raw_text = _ensure_env_text_locked(env_path)
    cached_path, cached_raw, cached_map, cached_undecryptable = _ENV_CACHE
    if cached_path == env_path and cached_raw == raw_text:
        return raw_text, dict(cached_map), dict(cached_undecryptable)

    env_map: Dict[str, str] = {}
    undecryptable_raw: Dict[str, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        k_norm = _normalize_env_key_name(k)
        if not k_norm:
            continue
        parsed_raw = _parse_env_value(v)
        if k_norm.endswith("_API_KEY"):
            plain, ok = decrypt_secret_with_status(parsed_raw)
            if not ok and parsed_raw:
                undecryptable_raw[k_norm] = parsed_raw
            parsed_val = plain
        else:
            parsed_val = parsed_raw
        env_map[k_norm] = parsed_val
    _sync_log_redactor(env_map)
    _ENV_CACHE = (env_path, raw_text, dict(env_map), dict(undecryptable_raw))
    return raw_text, env_map, undecryptable_raw


def read_env_dict() -> Dict[str, str]:
    with _ENV_LOCK:
        _raw, env_map, _undec = _read_env_with_raw_locked(_get_env_path())
        return env_map


def _write_env_dict_locked(
    env_path: Path,
    raw_text: str,
    env_map: Dict[str, str],
    preserve_undecryptable: Optional[Dict[str, str]] = None,
) -> None:
    global _ENV_CACHE
    existing_lines = raw_text.splitlines()
    undec_map = preserve_undecryptable or {}

    normalized_remaining: Dict[str, str] = {}
    plain_snapshot: Dict[str, str] = {}
    kept_undecryptable: Dict[str, str] = {}
    for raw_k, raw_v in env_map.items():
        k_norm = _normalize_env_key_name(raw_k)
        if not k_norm:
            continue
        str_val = "" if raw_v is None else str(raw_v)
        if k_norm.endswith("_API_KEY"):
            if str_val == "" and k_norm in undec_map:
                normalized_remaining[k_norm] = undec_map[k_norm]
                plain_snapshot[k_norm] = ""
                kept_undecryptable[k_norm] = undec_map[k_norm]
            else:
                plain, _ok = decrypt_secret_with_status(str_val)
                plain_snapshot[k_norm] = plain
                normalized_remaining[k_norm] = encrypt_secret_for_storage(plain)
        else:
            plain_snapshot[k_norm] = str_val
            normalized_remaining[k_norm] = str_val

    out_lines: List[str] = []
    seen_keys = set()

    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out_lines.append(raw_line)
            continue
        k, _ = stripped.split("=", 1)
        k_norm = _normalize_env_key_name(k)
        if k_norm in normalized_remaining:
            if k_norm not in seen_keys:
                out_lines.append(f"{k_norm}={_format_env_value(normalized_remaining.pop(k_norm))}")
                seen_keys.add(k_norm)

    for k_norm, v_formatted in normalized_remaining.items():
        out_lines.append(f"{k_norm}={_format_env_value(v_formatted)}")

    content = "\n".join(out_lines) + ("\n" if out_lines else "")
    _atomic_write_env(env_path, content)
    _sync_log_redactor(plain_snapshot)
    _ENV_CACHE = (env_path, content, dict(plain_snapshot), dict(kept_undecryptable))


def write_env_dict(env_map: Dict[str, str]) -> None:
    with _ENV_LOCK:
        env_path = _get_env_path()
        raw_text, _prev_map, undec_map = _read_env_with_raw_locked(env_path)
        _write_env_dict_locked(env_path, raw_text, env_map, preserve_undecryptable=undec_map)


def get_api_key_from_env(provider_name: str) -> str:
    key_name = provider_env_key(provider_name)
    if key_name == "_API_KEY":
        return ""
    env_map = read_env_dict()
    return env_map.get(key_name, "")


def set_api_key_in_env(
    provider_name: str,
    api_key: Optional[str],
    old_provider_name: Optional[str] = None,
    *,
    clear: bool = False,
) -> None:
    """
    Set or clear a provider API key in .env atomically.
    - Preserves intentional whitespace inside api_key (never calls .strip() on secrets).
    - Clears normal or undecryptable DPAPI secrets cleanly even when renaming in the same call.
    """
    is_clear = bool(clear or api_key == "")
    batch_update_provider_env_keys(
        [
            {
                "provider_name": provider_name,
                "api_key": None if is_clear else api_key,
                "old_provider_name": old_provider_name,
                "clear": is_clear,
            }
        ]
    )


def remove_api_key_from_env(provider_name: str) -> None:
    with _ENV_LOCK:
        env_map = read_env_dict()
        key_name = provider_env_key(provider_name)
        if key_name in env_map:
            env_map.pop(key_name, None)
            write_env_dict(env_map)


def batch_update_provider_env_keys(
    updates: Iterable[Dict[str, Any]],
    removals: Iterable[str] = (),
) -> None:
    """
    Apply multiple provider key updates/renames/clears/deletions in a single .env read+write cycle.
    Snapshots old keys BEFORE mutating so cyclic renames (e.g. A<->B) never lose secrets.
    """
    with _ENV_LOCK:
        env_path = _get_env_path()
        raw_text, env_map, undec_map = _read_env_with_raw_locked(env_path)
        orig_env_snapshot = dict(env_map)
        orig_undec_snapshot = dict(undec_map)
        dirty = False
        update_list = list(updates)

        removed_keys = set()
        for rem_name in removals:
            rem_key = provider_env_key(rem_name)
            if rem_key != "_API_KEY":
                removed_keys.add(rem_key)
                if rem_key in env_map or rem_key in undec_map:
                    env_map.pop(rem_key, None)
                    undec_map.pop(rem_key, None)
                    dirty = True

        target_new_keys = set()
        renamed_from_keys = set()
        for item in update_list:
            pk = provider_env_key(item.get("provider_name") or "")
            if pk != "_API_KEY":
                target_new_keys.add(pk)
            oname = item.get("old_provider_name")
            if oname and sanitize_provider_name(oname).upper() != sanitize_provider_name(item.get("provider_name") or "").upper():
                ok = provider_env_key(oname)
                if ok != "_API_KEY":
                    renamed_from_keys.add(ok)

        for item in update_list:
            prov_name = item.get("provider_name") or ""
            old_name = item.get("old_provider_name")
            is_new = bool(item.get("is_new", False))
            api_key = item.get("api_key")
            clear = bool(item.get("clear", False))
            default_if_missing = item.get("default_if_missing")

            new_key = provider_env_key(prov_name)
            if new_key == "_API_KEY":
                continue

            is_renamed = bool(
                old_name and sanitize_provider_name(old_name).upper() != sanitize_provider_name(prov_name).upper()
            )
            old_val = ""
            old_undec = ""
            if is_renamed:
                old_key = provider_env_key(old_name)
                if old_key in orig_env_snapshot:
                    old_val = orig_env_snapshot.get(old_key, "")
                if old_key in orig_undec_snapshot:
                    old_undec = orig_undec_snapshot[old_key]
                if old_key not in target_new_keys:
                    if old_key in env_map or old_key in undec_map:
                        env_map.pop(old_key, None)
                        undec_map.pop(old_key, None)
                        dirty = True

            # Prevent renamed providers or new providers reusing removed/renamed names from adopting another secret (C2).
            disallow_new_key_adoption = is_renamed or (new_key in removed_keys) or (new_key in renamed_from_keys)
            prev_val = None if disallow_new_key_adoption else orig_env_snapshot.get(new_key)

            if clear:
                target_val = ""
                if new_key in undec_map:
                    undec_map.pop(new_key, None)
                    dirty = True
            elif api_key is not None:
                target_val = str(api_key)
                if new_key in undec_map:
                    undec_map.pop(new_key, None)
                    dirty = True
            elif is_renamed:
                if old_val:
                    target_val = old_val
                    if new_key in undec_map:
                        undec_map.pop(new_key, None)
                        dirty = True
                elif old_undec:
                    target_val = ""
                    undec_map[new_key] = old_undec
                    dirty = True
                else:
                    target_val = str(default_if_missing) if default_if_missing is not None else ""
                    if new_key in undec_map and not orig_undec_snapshot.get(old_key):
                        undec_map.pop(new_key, None)
                        dirty = True
            elif prev_val is not None and prev_val != "":
                target_val = prev_val
            elif default_if_missing is not None:
                target_val = str(default_if_missing)
                if disallow_new_key_adoption and new_key in undec_map:
                    undec_map.pop(new_key, None)
                    dirty = True
            else:
                target_val = prev_val if prev_val is not None else ""
                if disallow_new_key_adoption and new_key in undec_map:
                    undec_map.pop(new_key, None)
                    dirty = True

            if env_map.get(new_key) != target_val or (clear and new_key not in env_map):
                env_map[new_key] = target_val
                dirty = True

        if dirty:
            _write_env_dict_locked(env_path, raw_text, env_map, preserve_undecryptable=undec_map)
