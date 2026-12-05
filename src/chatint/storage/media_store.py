"""Per-conversation binary media asset storage under data/assets/<conv_id>/."""
from __future__ import annotations

import mimetypes
import os
from pathlib import Path
import re
import shutil
import struct
from typing import Any, Dict, Iterable, Optional, Tuple
import uuid

from chatint.logging_setup import get_logger
from chatint.storage.connection import _get_db_path, validate_conv_id

_logger = get_logger("chatint.storage.media_store")

MAX_MEDIA_ASSET_BYTES = 50 * 1024 * 1024  # 50 MB per individual asset
_SAFE_ASSET_FILENAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\.[a-z0-9]{1,8}$")

_INLINE_IMAGE_EXTS: Dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/avif": "avif",
}

_INLINE_AUDIO_EXTS: Dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/flac": "flac",
}

_RAW_PCM_MIMES = frozenset({"audio/pcm", "audio/l16", "audio/x-pcm", "audio/raw"})

_INLINE_VIDEO_EXTS: Dict[str, str] = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/ogg": "ogv",
}

_KIND_PREFIX: Dict[str, str] = {
    "image": "img",
    "audio": "aud",
    "video": "vid",
    "file": "file",
}


def get_assets_dir(db_path: Optional[Path] = None) -> Path:
    """Return the root assets directory adjacent to chatint.db."""
    base_db = db_path if db_path is not None else _get_db_path()
    return base_db.parent / "assets"


def get_conv_assets_dir(conv_id: str, db_path: Optional[Path] = None) -> Path:
    """Return the validated per-conversation assets folder."""
    clean = validate_conv_id(conv_id)
    return get_assets_dir(db_path) / clean


def validate_asset_filename(filename: str) -> str:
    """Validate an asset filename against strict allowlist characters (no traversal)."""
    clean = str(filename or "").strip()
    if not _SAFE_ASSET_FILENAME_RE.match(clean):
        raise ValueError(f"Invalid asset filename: {filename!r}")
    return clean


def _parse_pcm_params(raw_mime: str) -> Tuple[int, int]:
    rate = 24000
    channels = 1
    for part in str(raw_mime or "").split(";")[1:]:
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip().lower()
        v = v.strip()
        try:
            if k == "rate":
                parsed_rate = int(v)
                if 8000 <= parsed_rate <= 192000:
                    rate = parsed_rate
            elif k == "channels":
                parsed_ch = int(v)
                if 1 <= parsed_ch <= 8:
                    channels = parsed_ch
        except ValueError:
            pass
    return rate, channels


def _wrap_pcm_as_wav(raw_bytes: bytes, raw_mime: str) -> bytes:
    """Wrap raw 16-bit little-endian PCM bytes in a frame-aligned 44-byte RIFF/WAVE header."""
    rate, channels = _parse_pcm_params(raw_mime)
    sample_width = 2
    block_align = channels * sample_width
    rem = len(raw_bytes) % block_align
    aligned = raw_bytes if rem == 0 else raw_bytes + (b"\x00" * (block_align - rem))
    data_size = len(aligned)
    byte_rate = rate * block_align
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        rate,
        byte_rate,
        block_align,
        sample_width * 8,
        b"data",
        data_size,
    )
    return header + aligned


_EXT_MIME_BY_PREFIX: Dict[tuple[str, str], str] = {
    ("img", "png"): "image/png",
    ("img", "jpg"): "image/jpeg",
    ("img", "jpeg"): "image/jpeg",
    ("img", "webp"): "image/webp",
    ("img", "gif"): "image/gif",
    ("img", "avif"): "image/avif",
    ("aud", "wav"): "audio/wav",
    ("aud", "mp3"): "audio/mpeg",
    ("aud", "ogg"): "audio/ogg",
    ("aud", "webm"): "audio/webm",
    ("aud", "m4a"): "audio/mp4",
    ("aud", "aac"): "audio/aac",
    ("aud", "flac"): "audio/flac",
    ("vid", "mp4"): "video/mp4",
    ("vid", "webm"): "video/webm",
    ("vid", "ogv"): "video/ogg",
}
_EXT_MIME_FALLBACK: Dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "avif": "image/avif",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "mp4": "video/mp4",
    "ogv": "video/ogg",
    "pdf": "application/pdf",
    "svg": "image/svg+xml",
}


def guess_asset_mime(filename: str) -> str:
    """Return canonical MIME type for an asset filename without Windows registry drift."""
    clean = str(filename or "").strip().lower()
    if "." in clean:
        stem, ext = clean.rsplit(".", 1)
        prefix = stem.split("_", 1)[0]
        if (prefix, ext) in _EXT_MIME_BY_PREFIX:
            return _EXT_MIME_BY_PREFIX[(prefix, ext)]
        if ext in _EXT_MIME_FALLBACK:
            return _EXT_MIME_FALLBACK[ext]
    return mimetypes.guess_type(clean)[0] or "application/octet-stream"


def classify_mime_type(mime_type: str) -> Tuple[str, str, str]:
    """Return (normalized_mime, kind, ext) where kind is 'image'|'audio'|'video'|'file'."""
    raw = str(mime_type or "").strip()
    base = raw.split(";", 1)[0].strip().lower() or "application/octet-stream"

    # SVG is deliberately classified as downloadable 'file' (not inline 'image') for XSS safety.
    if base == "image/svg+xml":
        return "image/svg+xml", "file", "svg"
    if base in _INLINE_IMAGE_EXTS:
        norm = "image/jpeg" if base == "image/jpg" else base
        return norm, "image", _INLINE_IMAGE_EXTS[base]
    if base in _RAW_PCM_MIMES:
        return "audio/wav", "audio", "wav"
    if base in _INLINE_AUDIO_EXTS:
        norm = "audio/wav" if base in ("audio/x-wav", "audio/wave") else ("audio/mpeg" if base == "audio/mp3" else base)
        return norm, "audio", _INLINE_AUDIO_EXTS[base]
    if base in _INLINE_VIDEO_EXTS:
        return base, "video", _INLINE_VIDEO_EXTS[base]

    if base == "application/pdf":
        return "application/pdf", "file", "pdf"
    guessed = mimetypes.guess_extension(base) or ""
    ext = re.sub(r"[^a-z0-9]", "", guessed.lstrip(".").lower())[:8] or "bin"
    return base, "file", ext


def save_media_asset(
    conv_id: str,
    raw_bytes: bytes,
    mime_type: str,
    *,
    label: str = "",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Atomically persist a binary media asset into data/assets/<conv_id>/ and return metadata."""
    clean_conv_id = validate_conv_id(conv_id)
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise ValueError("Media asset payload is empty.")

    raw_mime = str(mime_type or "").strip()
    base_mime = raw_mime.split(";", 1)[0].strip().lower()
    final_bytes = bytes(raw_bytes)
    if base_mime in _RAW_PCM_MIMES and not final_bytes.startswith(b"RIFF"):
        final_bytes = _wrap_pcm_as_wav(final_bytes, raw_mime)

    if len(final_bytes) > MAX_MEDIA_ASSET_BYTES:
        raise ValueError(
            f"Media asset exceeds {MAX_MEDIA_ASSET_BYTES // 1_048_576} MB single-asset limit."
        )

    norm_mime, kind, ext = classify_mime_type(raw_mime)
    asset_id = f"{_KIND_PREFIX.get(kind, 'file')}_{uuid.uuid4().hex[:12]}"
    filename = validate_asset_filename(f"{asset_id}.{ext}")
    conv_dir = get_conv_assets_dir(clean_conv_id, db_path=db_path)
    conv_dir.mkdir(parents=True, exist_ok=True)
    target = conv_dir / filename
    tmp_path = conv_dir / f".tmp_{uuid.uuid4().hex}"
    try:
        tmp_path.write_bytes(final_bytes)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    clean_label = str(label or "").strip()[:120]
    return {
        "id": asset_id,
        "filename": filename,
        "mime_type": norm_mime,
        "kind": kind,
        "size_bytes": len(final_bytes),
        "label": clean_label,
    }


def get_media_asset_path(
    conv_id: str,
    filename: str,
    db_path: Optional[Path] = None,
) -> Optional[Path]:
    """Return validated on-disk Path for an existing asset, or None if missing."""
    clean_conv_id = validate_conv_id(conv_id)
    clean_name = validate_asset_filename(filename)
    conv_dir = get_conv_assets_dir(clean_conv_id, db_path=db_path)
    if not conv_dir.is_dir():
        return None
    try:
        resolved_dir = conv_dir.resolve()
        candidate = (resolved_dir / clean_name).resolve()
        if candidate.parent != resolved_dir or not candidate.is_file():
            return None
        return candidate
    except OSError:
        return None


def read_media_asset_bytes(
    conv_id: str,
    filename: str,
    db_path: Optional[Path] = None,
) -> Optional[bytes]:
    """Read raw bytes for a validated conversation asset, returning None if missing."""
    path = get_media_asset_path(conv_id, filename, db_path=db_path)
    if path is None:
        return None
    try:
        return path.read_bytes()
    except OSError as exc:
        _logger.warning("Failed reading media asset %s/%s: %s", conv_id, filename, exc)
        return None


def delete_media_assets(
    conv_id: str,
    filenames: Iterable[str],
    db_path: Optional[Path] = None,
) -> None:
    """Delete specific asset files for a conversation and prune the folder if empty."""
    try:
        conv_dir = get_conv_assets_dir(conv_id, db_path=db_path)
    except ValueError:
        return
    if not conv_dir.is_dir():
        return
    resolved_dir = conv_dir.resolve()
    for fname in filenames or ():
        try:
            clean_name = validate_asset_filename(fname)
            target = (resolved_dir / clean_name).resolve()
            if target.parent == resolved_dir:
                target.unlink(missing_ok=True)
        except (ValueError, OSError) as exc:
            _logger.debug("Skipped deleting asset %s/%s: %s", conv_id, fname, exc)
    try:
        if conv_dir.is_dir() and not any(conv_dir.iterdir()):
            conv_dir.rmdir()
    except OSError:
        pass


def delete_conv_assets(conv_id: str, db_path: Optional[Path] = None) -> None:
    """Remove the entire data/assets/<conv_id>/ folder when a conversation is deleted."""
    try:
        conv_dir = get_conv_assets_dir(conv_id, db_path=db_path)
    except ValueError:
        return
    if conv_dir.is_dir():
        shutil.rmtree(conv_dir, ignore_errors=True)


def copy_conv_assets(
    src_conv_id: str,
    dst_conv_id: str,
    filenames: Iterable[str],
    db_path: Optional[Path] = None,
) -> None:
    """Copy referenced asset files when branching/duplicating a conversation."""
    clean_src = validate_conv_id(src_conv_id)
    clean_dst = validate_conv_id(dst_conv_id)
    dst_dir = get_conv_assets_dir(clean_dst, db_path=db_path)
    created_dir = False
    for fname in filenames or ():
        try:
            src_path = get_media_asset_path(clean_src, fname, db_path=db_path)
        except ValueError:
            continue
        if src_path is None:
            continue
        if not created_dir:
            dst_dir.mkdir(parents=True, exist_ok=True)
            created_dir = True
        try:
            shutil.copy2(src_path, dst_dir / src_path.name)
        except OSError as exc:
            _logger.warning("Failed copying asset %s to %s: %s", src_path, dst_dir, exc)


def get_conv_assets_size_bytes(conv_id: str, db_path: Optional[Path] = None) -> int:
    """Return total bytes stored inside data/assets/<conv_id>/."""
    try:
        conv_dir = get_conv_assets_dir(conv_id, db_path=db_path)
    except ValueError:
        return 0
    if not conv_dir.is_dir():
        return 0
    total = 0
    try:
        with os.scandir(conv_dir) as it:
            for entry in it:
                try:
                    if entry.is_file() and not entry.name.startswith(".tmp_"):
                        total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    return total
