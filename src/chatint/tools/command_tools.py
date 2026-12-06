"""Workspace-scoped shell command execution tool with boundary guards, timeout, and process-tree abort."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

if sys.platform == "win32":
    from ctypes import wintypes
else:  # pragma: no cover - POSIX fallback
    wintypes = None  # type: ignore[assignment]

from chatint.logging_setup import scrub_secrets
from chatint.tools.registry import ToolSpec, register_tool
from chatint.tools.workspace_tools import (
    _coerce_int,
    _get_protected_app_paths,
    _is_blocked_rel_parts,
    _is_protected_app_path,
    _rel_display,
    resolve_workspace_path,
)

RUN_COMMAND_TOOL_NAME = "run_command"
_DEFAULT_TIMEOUT_SECONDS = 30
_MIN_TIMEOUT_SECONDS = 1
_MAX_TIMEOUT_SECONDS = 120
_MAX_COMMAND_CHARS = 16_000
_MAX_CAPTURE_BYTES = 64 * 1024
_MAX_OUTPUT_CHARS = 32 * 1024

_CD_COMMANDS = frozenset({"cd", "chdir", "set-location", "sl", "pushd", "push-location"})
_MUTATING_COMMANDS = frozenset(
    {
        "rm",
        "remove-item",
        "ri",
        "del",
        "erase",
        "rd",
        "rmdir",
        "mv",
        "move",
        "move-item",
        "mi",
        "cp",
        "copy",
        "copy-item",
        "cpi",
        "ren",
        "rename",
        "rename-item",
        "rni",
        "new-item",
        "ni",
        "mkdir",
        "md",
        "xcopy",
        "robocopy",
        "out-file",
        "set-content",
        "sc",
        "add-content",
        "ac",
        "tee-object",
        "tee",
        "touch",
        "chmod",
        "chown",
    }
)
_BLOCKED_SYSTEM_COMMANDS = frozenset(
    {
        "format",
        "diskpart",
        "bcdedit",
        "icacls",
        "takeown",
        "schtasks",
        "cipher",
        "shutdown",
        "restart-computer",
        "stop-computer",
    }
)
_HOME_ENV_ESCAPE_RE = re.compile(
    r"(?:^|[\\/])~(?:[\\/]|$)"
    r"|\$(?:env:)?(?:home|userprofile|appdata|localappdata|systemroot|windir|programdata|programfiles(?:\(x86\))?|temp|tmp)\b"
    r"|\$\{(?:env:)?(?:home|userprofile|appdata|localappdata|systemroot|windir|programdata|programfiles(?:\(x86\))?|temp|tmp)\}"
    r"|%(?:userprofile|appdata|localappdata|systemroot|windir|programdata|programfiles(?:\(x86\))?|homedrive|homepath|temp|tmp)%",
    re.IGNORECASE,
)
_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")
_UNC_PATH_RE = re.compile(r"^\\\\[^\\/\s]+\\[^\\/\s]+")
_BARE_DRIVE_RE = re.compile(r"^[A-Za-z]:$")
_PROTECTED_TOKEN_RE = re.compile(
    r"(?:^|[\\/])(?:\.env(?:\.[^\\/\s]+)?|chatint\.db(?:-[a-z]+|\.[a-z0-9_]+)?)\.?\s*(?:$|[\\/])"
    r"|(?:^|[\\/])data[\\/](?:conversations|logs|assets|agents(?:\.override)?\.md)\.?\s*(?:$|[\\/])",
    re.IGNORECASE,
)
_REDIR_PREFIX_RE = re.compile(r"^(?:[0-9&*]?>>?|<)(.*)$")
_NULL_SINKS = frozenset({"nul", "null", "$null", "/dev/null", "&1", "&2"})
_WIN_SWITCH_RE = re.compile(r"^/[A-Za-z]{1,8}(?::[A-Za-z0-9+_-]+)?$")
_SECRET_ENV_KEY_SUFFIXES = ("_API_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_PASSWD", "_CREDENTIAL", "_PRIVATE_KEY")
_SECRET_ENV_KEY_PREFIXES = ("OPENAI_", "ANTHROPIC_", "GEMINI_", "OPENROUTER_", "DEEPSEEK_", "AZURE_OPENAI_", "HF_")
_SECRET_ENV_EXACT_KEYS = frozenset(
    {"GOOGLE_API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"}
)


def _strip_shell_escapes(text: str) -> str:
    """Collapse PowerShell backtick and cmd caret obfuscation outside/around tokens for safety inspection."""
    return (text or "").replace("`", "").replace("^", "")


def _split_command_segments(command: str) -> List[str]:
    """Split a shell command string on statement/pipeline/subshell delimiters while respecting quotes."""
    segments: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            buf.append(ch)
            if quote == "'" and ch == "'":
                quote = None
            elif quote == '"' and ch == '"':
                bs_count = 0
                j = i - 1
                while j >= 0 and command[j] == "`":
                    bs_count += 1
                    j -= 1
                if bs_count % 2 == 0:
                    quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ("\n", "\r", ";"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch in ("(", ")", "{", "}"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch in ("&", "|"):
            # Keep stream merges like 2>&1 intact inside the segment
            if ch == "&" and i > 0 and command[i - 1] in (">", "<"):
                buf.append(ch)
                i += 1
                continue
            if i + 1 < n and command[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            if ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            # Single `&`: allow leading PowerShell call operator `& cmd` at start of segment; split mid-segment `&`
            if "".join(buf).strip():
                seg = "".join(buf).strip()
                segments.append(seg)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment(segment: str) -> List[str]:
    """Tokenize a command segment while preserving Windows backslashes and separating unquoted redirections."""
    tokens: List[str] = []
    buf: List[str] = []
    quote: Optional[str] = None
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in (">", "<"):
            # Separate unquoted `>` / `>>` / `<` (preserving optional fd prefix like `2>` or `2>&1`)
            if buf and not (len(buf) == 1 and buf[0] in "0123456789&*"):
                tokens.append("".join(buf))
                buf = []
            buf.append(ch)
            if ch == ">" and i + 1 < n and segment[i + 1] == ">":
                buf.append(">")
                i += 2
            else:
                i += 1
            if i + 1 < n and segment[i] == "&" and segment[i + 1] in "0123456789":
                buf.append(segment[i])
                buf.append(segment[i + 1])
                tokens.append("".join(buf))
                buf = []
                i += 2
            else:
                tokens.append("".join(buf))
                buf = []
            continue
        if ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _strip_token_quotes(tok: str) -> str:
    val = (tok or "").strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    return val


def _is_path_within_workspace(raw_token: str, workspace_root: Path, cur_cwd: Path) -> tuple[bool, Optional[Path], str]:
    """Check whether a path-like token stays inside `workspace_root` and avoids protected ChatInt files."""
    tok = _strip_shell_escapes(_strip_token_quotes(raw_token))
    if not tok or tok.lower() in _NULL_SINKS:
        return True, None, ""
    if _UNC_PATH_RE.match(tok):
        return False, None, f"UNC network path '{tok}' is outside the workspace."
    if _HOME_ENV_ESCAPE_RE.search(tok):
        return False, None, f"Home/system environment path '{tok}' targets outside the workspace."
    if _PROTECTED_TOKEN_RE.search(tok.replace("\\", "/")):
        return False, None, f"Access to protected app/secret path '{tok}' is blocked."
    if _BARE_DRIVE_RE.match(tok):
        return False, None, f"Drive path '{tok}' targets outside the workspace."

    is_abs = bool(_WIN_DRIVE_PATH_RE.match(tok)) or tok.startswith(("/", "\\"))
    if sys.platform == "win32" and _WIN_DRIVE_PATH_RE.match(tok) and not (len(tok) >= 3 and tok[2] in ("/", "\\")):
        # Windows drive-relative path like `D:file.txt`
        return False, None, f"Drive-relative path '{tok}' targets outside the workspace."

    try:
        cand = Path(tok) if is_abs else (cur_cwd / tok)
        resolved = cand.resolve(strict=False)
    except OSError:
        return False, None, f"Invalid target path '{tok}'."

    if not resolved.is_relative_to(workspace_root):
        return False, resolved, f"Path '{tok}' resolves outside the active workspace."
    if _is_protected_app_path(resolved, _get_protected_app_paths()):
        return False, resolved, f"Access to protected ChatInt path '{tok}' is blocked."
    try:
        rel_parts = resolved.relative_to(workspace_root).parts
        if rel_parts and _is_blocked_rel_parts(rel_parts):
            return False, resolved, f"Access to protected ChatInt path '{tok}' is blocked."
    except ValueError:
        return False, resolved, f"Path '{tok}' resolves outside the active workspace."
    return True, resolved, ""


def _resolve_command_cwd(workspace_root: Path, cwd: Optional[str]) -> tuple[Optional[Path], str, Optional[str]]:
    raw_cwd = "." if cwd is None or not str(cwd).strip() else str(cwd).strip()
    try:
        root = workspace_root.resolve()
        resolved = resolve_workspace_path(root, raw_cwd)
    except PermissionError as exc:
        return None, raw_cwd, str(exc)
    if not resolved.exists() or not resolved.is_dir():
        return None, _rel_display(root, resolved), f"Working directory not found inside workspace: {_rel_display(root, resolved)}"
    return resolved, _rel_display(root, resolved), None


def validate_workspace_command(command: str, workspace_root: Path, resolved_cwd: Path) -> Optional[str]:
    """
    Lightweight workspace-boundary pre-flight guard for `run_command`.
    Returns an error string if the command attempts to leave the workspace, target external paths
    destructively, or touch protected ChatInt app data; returns None when allowed.
    """
    clean_cmd = (command or "").strip()
    if not clean_cmd:
        return "Command cannot be empty."
    if len(clean_cmd) > _MAX_COMMAND_CHARS:
        return f"Command exceeds maximum allowed length ({_MAX_COMMAND_CHARS} characters)."

    root = workspace_root.resolve()
    cur_cwd = resolved_cwd.resolve()
    segments = _split_command_segments(clean_cmd)
    if not segments:
        return "Command cannot be empty."

    for seg in segments:
        tokens = _tokenize_segment(seg)
        if not tokens:
            continue

        seg_cwd = cur_cwd
        next_cwd: Optional[Path] = None

        # Skip leading redirection pairs (`2>NUL del ...`), PowerShell assignment (`$x = Remove-Item ...`), `&`, `@`
        idx0 = 0
        while idx0 < len(tokens):
            t0 = _strip_shell_escapes(_strip_token_quotes(tokens[idx0]))
            if t0 == "&":
                idx0 += 1
                continue
            rm0 = _REDIR_PREFIX_RE.match(t0)
            if rm0:
                idx0 += 1
                if not rm0.group(1).strip() and idx0 < len(tokens):
                    idx0 += 1
                continue
            if t0.startswith("$") and idx0 + 1 < len(tokens) and _strip_token_quotes(tokens[idx0 + 1]) == "=":
                idx0 += 2
                continue
            break
        if idx0 >= len(tokens):
            idx0 = 0

        head_raw = _strip_shell_escapes(_strip_token_quotes(tokens[idx0])).lstrip("@&")
        head_base = Path(head_raw).name.lower()
        if head_base.endswith(".exe"):
            head_base = head_base[:-4]

        if _BARE_DRIVE_RE.match(head_raw):
            return f"Blocked by workspace boundary guard: drive switch '{head_raw}' leaves the active workspace."

        if head_base in _BLOCKED_SYSTEM_COMMANDS:
            return f"Blocked by workspace boundary guard: system command '{head_base}' is not allowed."

        if head_base == "reg" and len(tokens) > idx0 + 1:
            sub = _strip_shell_escapes(_strip_token_quotes(tokens[idx0 + 1])).lower()
            if sub in ("add", "delete", "import", "restore", "copy", "load", "unload"):
                return f"Blocked by workspace boundary guard: registry modification ('reg {sub}') is not allowed."

        # Check directory changes and track simulated cwd across chained statements
        if head_base in _CD_COMMANDS:
            target_tok = ""
            i = idx0 + 1
            while i < len(tokens):
                t = _strip_shell_escapes(_strip_token_quotes(tokens[i]))
                t_low = t.lower()
                if t_low in ("-path", "-literalpath") and i + 1 < len(tokens):
                    target_tok = _strip_shell_escapes(_strip_token_quotes(tokens[i + 1]))
                    break
                if t_low.startswith(("-path:", "-literalpath:")):
                    target_tok = t.split(":", 1)[1].strip()
                    break
                if t.startswith(("-", "/")):
                    i += 1
                    continue
                target_tok = t
                break
            if not target_tok:
                # Bare `cd` / `chdir` / `pushd` / `Set-Location` jumps to HOME in pwsh/POSIX
                return "Blocked by workspace boundary guard: changing directory without a workspace target is not allowed."
            ok_p, cand_next_dir, err_p = _is_path_within_workspace(target_tok, root, seg_cwd)
            if not ok_p:
                return f"Blocked by workspace boundary guard: {err_p}"
            if cand_next_dir is not None and cand_next_dir.is_relative_to(root) and cand_next_dir.is_dir():
                next_cwd = cand_next_dir

        # Scan all tokens in segment for redirections, UNC paths, protected files, and traversal escapes
        is_mutating_cmd = head_base in _MUTATING_COMMANDS
        i = 0
        while i < len(tokens):
            raw_tok = tokens[i]
            tok = _strip_shell_escapes(_strip_token_quotes(raw_tok))
            if not tok:
                i += 1
                continue

            # Explicit output/input redirection (`> target`, `>>target`, `2>target`, `< target`)
            redir_m = _REDIR_PREFIX_RE.match(tok)
            if redir_m:
                target_part = redir_m.group(1).strip()
                if not target_part and i + 1 < len(tokens):
                    i += 1
                    target_part = _strip_shell_escapes(_strip_token_quotes(tokens[i]))
                ok_r, _, err_r = _is_path_within_workspace(target_part, root, seg_cwd)
                if not ok_r:
                    return f"Blocked by workspace boundary guard: redirection {err_r}"
                i += 1
                continue

            # Env/home path escape anywhere (`~`, `$env:USERPROFILE`, `${env:USERPROFILE}`, `%TEMP%`, etc.)
            if _HOME_ENV_ESCAPE_RE.search(tok):
                return f"Blocked by workspace boundary guard: Home/system environment path '{tok}' targets outside the workspace."

            # Protected ChatInt files/secrets referenced directly anywhere in command (including after `cd data`)
            if _PROTECTED_TOKEN_RE.search(tok.replace("\\", "/")):
                return f"Blocked by workspace boundary guard: access to protected path '{tok}' is blocked."
            if seg_cwd != root and not tok.startswith("-"):
                ok_rel, _, err_rel = _is_path_within_workspace(tok, root, seg_cwd)
                if not ok_rel and "protected" in err_rel.lower():
                    return f"Blocked by workspace boundary guard: {err_rel}"

            # UNC path anywhere
            if _UNC_PATH_RE.match(tok):
                return f"Blocked by workspace boundary guard: UNC path '{tok}' is outside the workspace."

            # Parent traversal tokens (`..`, `../foo`, `..\foo`, `a/../../b`) anywhere
            if tok == ".." or tok.startswith(("../", "..\\")) or "/.." in tok or "\\.." in tok:
                ok_t, _, err_t = _is_path_within_workspace(tok, root, seg_cwd)
                if not ok_t:
                    return f"Blocked by workspace boundary guard: {err_t}"

            # For mutating/destructive commands, validate colon-attached params (`-Path:...`) and path arguments
            if is_mutating_cmd and i > idx0:
                if tok.startswith("-"):
                    if ":" in tok:
                        param_val = tok.split(":", 1)[1].strip()
                        if param_val:
                            ok_m, _, err_m = _is_path_within_workspace(param_val, root, seg_cwd)
                            if not ok_m:
                                return f"Blocked by workspace boundary guard: {err_m}"
                elif not (sys.platform == "win32" and _WIN_SWITCH_RE.match(tok)):
                    ok_m, _, err_m = _is_path_within_workspace(tok, root, seg_cwd)
                    if not ok_m:
                        return f"Blocked by workspace boundary guard: {err_m}"

            i += 1

        if next_cwd is not None:
            cur_cwd = next_cwd

    return None


def _build_sanitized_subprocess_env() -> Dict[str, str]:
    """Build a child process environment stripped of ChatInt `.env` keys and common secret env vars."""
    env = dict(os.environ)
    env_file_keys: set[str] = set()
    try:
        from chatint.storage.secrets import read_env_dict

        env_file_keys = {k.upper() for k in read_env_dict().keys() if k}
    except Exception:
        pass
    for k in list(env.keys()):
        ku = k.upper()
        if (
            ku in env_file_keys
            or ku in _SECRET_ENV_EXACT_KEYS
            or ku.endswith(_SECRET_ENV_KEY_SUFFIXES)
            or ku.startswith(_SECRET_ENV_KEY_PREFIXES)
        ):
            env.pop(k, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _resolve_shell_argv(command: str, shell: Optional[str]) -> tuple[str | List[str], str]:
    req_shell = str(shell or "powershell").strip().lower()
    if sys.platform == "win32":
        if req_shell in ("cmd", "cmd.exe"):
            comspec = os.environ.get("COMSPEC") or "cmd.exe"
            # Configure UTF-8 codepage and pass raw command line so quotes stay intact for cmd.exe
            return f'"{comspec}" /d /s /c "chcp 65001>nul 2>nul & {command}"', "cmd"
        ps_wrapped = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$global:LASTEXITCODE = 0; "
            f"{command}; "
            "if ($LASTEXITCODE) { exit $LASTEXITCODE } elseif (-not $?) { exit 1 }"
        )
        pwsh_bin = shutil.which("pwsh")
        if pwsh_bin:
            return [pwsh_bin, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_wrapped], "pwsh"
        ps_bin = shutil.which("powershell") or "powershell.exe"
        return [ps_bin, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_wrapped], "powershell"
    return ["/bin/sh", "-c", command], "sh"


class _WinJobGuard:
    """Minimal Win32 Job Object ensuring every descendant process terminates atomically on abort/timeout/close."""

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            self._k32 = k32

            hjob = k32.CreateJobObjectW(None, None)
            if not hjob:
                return

            class _BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _IoCounters(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOp", "WriteOp", "OtherOp", "ReadTr", "WriteTr", "OtherTr")]

            class _ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimit),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if k32.SetInformationJobObject(hjob, 9, ctypes.byref(info), ctypes.sizeof(info)):
                self._handle = hjob
            else:
                k32.CloseHandle(hjob)
        except Exception:
            self._handle = None

    def assign(self, proc: subprocess.Popen[bytes]) -> bool:
        if not self._handle:
            return False
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        try:
            return bool(self._k32.AssignProcessToJobObject(self._handle, int(proc_handle)))
        except Exception:
            return False

    def terminate(self) -> None:
        if not self._handle:
            return
        try:
            self._k32.TerminateJobObject(self._handle, 1)
        except Exception:
            pass

    def close(self) -> None:
        h = self._handle
        self._handle = None
        if h:
            try:
                self._k32.CloseHandle(h)
            except Exception:
                pass


def _kill_process_tree(proc: subprocess.Popen[bytes], job: Optional[_WinJobGuard] = None) -> None:
    """Force-terminate a subprocess and all of its descendants cleanly."""
    if job is not None:
        job.terminate()
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                creationflags=creationflags,
                check=False,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def _truncate_command_output(raw_text: str, overflowed: bool) -> tuple[str, bool]:
    if not overflowed and len(raw_text) <= _MAX_OUTPUT_CHARS:
        return raw_text, False
    if len(raw_text) <= _MAX_OUTPUT_CHARS:
        return raw_text.rstrip() + "\n... [output truncated]", True
    head_len = _MAX_OUTPUT_CHARS // 2
    tail_len = _MAX_OUTPUT_CHARS - head_len - 64
    head = raw_text[:head_len].rstrip()
    tail = raw_text[-tail_len:].lstrip() if tail_len > 0 else ""
    return f"{head}\n\n... [output truncated to {_MAX_OUTPUT_CHARS} chars] ...\n\n{tail}", True


def preview_run_command(args: Dict[str, Any], workspace_root: Optional[Path]) -> Dict[str, Any]:
    """Validate command + cwd before approval and return structured metadata for the approval card."""
    if not workspace_root:
        return {"ok": False, "error": "No workspace folder is configured."}
    command = "" if args.get("command") is None else str(args.get("command")).strip()
    resolved_cwd, rel_cwd, cwd_err = _resolve_command_cwd(workspace_root, args.get("cwd"))
    if cwd_err or resolved_cwd is None:
        return {"ok": False, "error": cwd_err or "Invalid working directory."}

    guard_err = validate_workspace_command(command, workspace_root, resolved_cwd)
    if guard_err:
        return {"ok": False, "error": guard_err}

    timeout_sec = _coerce_int(args.get("timeout_seconds"), _DEFAULT_TIMEOUT_SECONDS, _MIN_TIMEOUT_SECONDS, _MAX_TIMEOUT_SECONDS)
    _, eff_shell = _resolve_shell_argv(command, args.get("shell"))
    if eff_shell == "cmd" and ("\n" in command or "\r" in command):
        return {
            "ok": False,
            "error": "Multiline commands are not supported with shell='cmd'. Use shell='powershell' or chain with '&&'.",
        }
    short_cmd = " ".join(command.split())
    if len(short_cmd) > 96:
        short_cmd = short_cmd[:96] + "..."
    return {
        "ok": True,
        "path": rel_cwd,
        "command": command,
        "cwd": rel_cwd,
        "shell": eff_shell,
        "timeout_seconds": timeout_sec,
        "summary": f"Run command: {short_cmd}",
        "diff": "",
    }


def tool_run_command(
    workspace_root: Path,
    command: Optional[str] = "",
    cwd: Optional[str] = ".",
    timeout_seconds: Any = _DEFAULT_TIMEOUT_SECONDS,
    shell: Optional[str] = "powershell",
    abort_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Execute a shell command inside the validated workspace directory with timeout & abort protection."""
    clean_cmd = "" if command is None else str(command).strip()
    resolved_cwd, rel_cwd, cwd_err = _resolve_command_cwd(workspace_root, cwd)
    if cwd_err or resolved_cwd is None:
        return {"ok": False, "error": cwd_err or "Invalid working directory."}

    guard_err = validate_workspace_command(clean_cmd, workspace_root, resolved_cwd)
    if guard_err:
        return {"ok": False, "error": guard_err}

    timeout_sec = _coerce_int(timeout_seconds, _DEFAULT_TIMEOUT_SECONDS, _MIN_TIMEOUT_SECONDS, _MAX_TIMEOUT_SECONDS)
    argv, eff_shell = _resolve_shell_argv(clean_cmd, shell)
    if eff_shell == "cmd" and ("\n" in clean_cmd or "\r" in clean_cmd):
        return {
            "ok": False,
            "command": clean_cmd,
            "cwd": rel_cwd,
            "shell": eff_shell,
            "error": "Multiline commands are not supported with shell='cmd'. Use shell='powershell' or chain with '&&'.",
        }
    if abort_event is not None and abort_event.is_set():
        return {
            "ok": False,
            "command": clean_cmd,
            "cwd": rel_cwd,
            "shell": eff_shell,
            "exit_code": -1,
            "timed_out": False,
            "aborted": True,
            "timeout_seconds": timeout_sec,
            "duration_ms": 0,
            "output": "",
            "truncated": False,
            "error": "Command aborted.",
        }

    popen_kwargs: Dict[str, Any] = {
        "cwd": str(resolved_cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "env": _build_sanitized_subprocess_env(),
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    t0 = time.perf_counter()
    job_guard = _WinJobGuard()
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except OSError as exc:
        job_guard.close()
        return {"ok": False, "error": f"Failed to launch command ({eff_shell}): {exc}"}
    job_guard.assign(proc)

    chunks: List[bytes] = []
    captured_bytes = 0
    overflowed = False

    def _drain_stdout() -> None:
        nonlocal captured_bytes, overflowed
        stream = proc.stdout
        if stream is None:
            return
        try:
            while True:
                data = stream.read(4096)
                if not data:
                    break
                if captured_bytes < _MAX_CAPTURE_BYTES:
                    remaining = _MAX_CAPTURE_BYTES - captured_bytes
                    if len(data) <= remaining:
                        chunks.append(data)
                        captured_bytes += len(data)
                    else:
                        chunks.append(data[:remaining])
                        captured_bytes += remaining
                        overflowed = True
                else:
                    overflowed = True
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    reader = threading.Thread(target=_drain_stdout, daemon=True)
    reader.start()

    timed_out = False
    aborted = False
    deadline = time.monotonic() + float(timeout_sec)

    try:
        while proc.poll() is None:
            if abort_event is not None and abort_event.is_set():
                aborted = True
                _kill_process_tree(proc, job_guard)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(proc, job_guard)
                break
            time.sleep(0.05)
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc, job_guard)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
    finally:
        if sys.platform != "win32":
            _kill_process_tree(proc, job_guard)
        job_guard.close()
        reader.join(timeout=2.0)

    elapsed_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
    exit_code = proc.returncode if proc.returncode is not None else -1
    decoded = b"".join(chunks).decode("utf-8", errors="replace")
    scrubbed = scrub_secrets(decoded)
    output_text, truncated = _truncate_command_output(scrubbed, overflowed)

    ok = (exit_code == 0) and (not timed_out) and (not aborted)
    res: Dict[str, Any] = {
        "ok": ok,
        "command": clean_cmd,
        "cwd": rel_cwd,
        "shell": eff_shell,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "aborted": aborted,
        "timeout_seconds": timeout_sec,
        "duration_ms": elapsed_ms,
        "output": output_text,
        "truncated": truncated,
    }
    if aborted:
        res["error"] = "Command aborted."
    elif timed_out:
        res["error"] = f"Command timed out after {timeout_sec}s."
    elif exit_code != 0:
        res["error"] = f"Command exited with code {exit_code}."
    return res


def _cmd_handler(**kwargs: Any) -> Dict[str, Any]:
    ws_dir = str(kwargs.pop("workspace_dir", "") or "").strip()
    if not ws_dir:
        return {"ok": False, "error": "No workspace folder is configured."}
    return tool_run_command(
        Path(ws_dir),
        command=kwargs.get("command"),
        cwd=kwargs.get("cwd", "."),
        timeout_seconds=kwargs.get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS),
        shell=kwargs.get("shell", "powershell"),
        abort_event=kwargs.get("abort_event"),
    )


def register_command_tools() -> None:
    """Register the workspace-scoped `run_command` tool in the unified registry."""
    register_tool(
        ToolSpec(
            name=RUN_COMMAND_TOOL_NAME,
            description=(
                "Run a shell command inside the active workspace directory (e.g., tests, linters, builds, git status). "
                "Commands must stay strictly within the workspace boundary and run non-interactively with a timeout."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to execute inside the workspace.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Optional relative working directory inside the workspace (default '.').",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Maximum execution time in seconds between 1 and 120 (default 30).",
                    },
                    "shell": {
                        "type": "string",
                        "enum": ["powershell", "cmd"],
                        "description": "Shell to use on Windows ('powershell' default, or 'cmd').",
                    },
                },
                "required": ["command"],
            },
            category="workspace_command",
            requires_workspace=True,
            mutating=True,
            handler=_cmd_handler,
            preview_fn=preview_run_command,
        )
    )
