"""OpenAI & OpenAI-compatible ProviderAdapter implementation."""
from __future__ import annotations

import base64
import itertools
import json
import re
import threading
import time
from typing import Any, Dict, List, Optional

from chatint.client_manager import ClientManager
from chatint.logging_setup import get_logger
from chatint.providers.base import (
    ProviderAdapter,
    _emit_api_error,
    _emit_chunk,
    _emit_error,
    _emit_media_asset,
    _emit_start,
    _ensure_post_tool_separator,
    _ensure_post_tool_thinking_separator,
    _execute_adapter_tool_call,
    _flush_think_buffer,
    _is_non_chat_model_error,
    _is_vision_unsupported_error,
    _prepare_system_and_turns,
    _prepare_tool_session,
    _process_text_with_think_tags,
    _record_model_ms,
    _resolve_search_enabled,
    _run_web_search_tool_call,
    clear_resolved_thinking_cache,
    get_unified_thinking_chain,
    record_resolved_thinking_level,
)
from chatint.tools import to_openai_tools
from chatint.web_search_tool import MAX_TOOL_CALLS_PER_PROMPT, MAX_TOOL_ROUNDS

_logger = get_logger("chatint.providers.openai")


_DATA_URI_RE = re.compile(r"^data:([^,\s]+);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)


def _parse_base64_data_uri(raw_url: Any) -> Optional[tuple[str, bytes]]:
    if not isinstance(raw_url, str):
        return None
    m = _DATA_URI_RE.match(raw_url.strip())
    if not m:
        return None
    try:
        raw = base64.b64decode(m.group(2))
        return (m.group(1).strip().lower(), raw) if raw else None
    except Exception:
        return None


def _detect_audio_mime(raw_bytes: bytes, hint: str = "") -> str:
    h = str(hint or "").strip().lower()
    # Explicit PCM hints must take precedence over short 2-byte MP3 sync patterns
    if h in ("pcm", "pcm16", "l16", "audio/pcm", "audio/l16", "audio/x-pcm", "raw"):
        return "audio/pcm"
    if raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WAVE":
        return "audio/wav"
    if raw_bytes.startswith(b"OggS"):
        return "audio/ogg"
    if raw_bytes.startswith(b"fLaC"):
        return "audio/flac"
    if raw_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp":
        return "audio/mp4"
    if raw_bytes.startswith(b"ID3"):
        return "audio/mpeg"
    if h in ("mp3", "audio/mpeg", "audio/mp3"):
        return "audio/mpeg"
    if h in ("wav", "audio/wav"):
        return "audio/wav"
    if h in ("ogg", "opus", "audio/ogg"):
        return "audio/ogg"
    if h in ("aac", "audio/aac"):
        return "audio/aac"
    if h in ("m4a", "mp4", "audio/mp4"):
        return "audio/mp4"
    if h in ("webm", "audio/webm"):
        return "audio/webm"
    if h in ("flac", "audio/flac"):
        return "audio/flac"
    if raw_bytes[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    return "audio/pcm"


def _is_openai_retryable_param_error(api_err: Any, *, has_image_input: bool = False) -> bool:
    if getattr(api_err, "status_code", None) not in (400, 422):
        return False
    err_str = str(api_err)
    if _is_non_chat_model_error(err_str):
        return False
    if has_image_input and _is_vision_unsupported_error(err_str):
        return False
    return True


def _clamp_openai_effort(provider_id: str, model_id: str, effort: Optional[str]) -> Optional[str]:
    """
    Clamp unified thinking effort tiers to values supported by the target OpenAI / OpenAI-compatible model:
    - gpt-5* supports minimal, low, medium, high, xhigh (clamp 'max' -> 'xhigh').
    - o1 / o3 / o4 models support low, medium, high (clamp 'minimal' -> 'low', 'xhigh'/'max' -> 'high').
    - Non-'openai' OpenAI-compatible endpoints (DeepSeek, OpenRouter, Groq, Ollama, custom) use standard
      OpenAI reasoning_effort ('low' | 'medium' | 'high') unless targeting gpt-5*.
    """
    if effort is None:
        return None
    pid = (provider_id or "").strip().lower()
    mid = (model_id or "").strip().lower()

    if "gpt-5" in mid:
        return "xhigh" if effort == "max" else effort

    if re.search(r"(?:^|/|-)(?:o1|o3|o4)(?:$|[-_])", mid) or pid != "openai":
        if effort == "minimal":
            return "low"
        if effort in ("xhigh", "max"):
            return "high"

    return effort


def _uses_deepseek_reasoning_replay(provider_id: str, model_id: str, base_url: str = "") -> bool:
    pid = (provider_id or "").strip().lower()
    mid = (model_id or "").strip().lower()
    url = (base_url or "").strip().lower()
    return pid == "deepseek" or "deepseek" in mid or "deepseek" in url


class OpenAIAdapter(ProviderAdapter):
    sdk_type = "openai"

    def list_raw_models(self, client: Any) -> List[Any]:
        model_list = client.models.list()
        items = []
        for m in getattr(model_list, "data", None) or list(model_list):
            mid = (getattr(m, "id", "") or "").strip()
            if mid:
                created = getattr(m, "created", 0) or 0
                items.append({"id": mid, "created": created})
        return items

    def complete_title(
        self, client: Any, model_id: str, system_instruction: str, user_snippet: str
    ) -> Optional[tuple[str, int, int, int]]:
        base_msgs = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_snippet},
        ]
        resp = None
        for idx, tok_kw in enumerate(({"max_completion_tokens": 60}, {"max_tokens": 40})):
            try:
                resp = client.chat.completions.create(
                    model=model_id,
                    messages=base_msgs,
                    stream=False,
                    **tok_kw,
                )
                break
            except Exception as exc:
                resp = None
                if idx == 0 and not _is_openai_retryable_param_error(exc):
                    break

        if resp and getattr(resp, "choices", None) and resp.choices[0].message:
            raw_text = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            details = getattr(usage, "prompt_tokens_details", None)
            return (
                raw_text,
                getattr(usage, "prompt_tokens", 0) or 0,
                getattr(usage, "completion_tokens", 0) or 0,
                getattr(details, "cached_tokens", 0) or 0 if details else 0,
            )
        return None

    def stream_chat(
        self,
        bridge: Any,
        tab_id: str,
        conversation_id: str,
        messages: List[Dict[str, str]],
        provider_id: str,
        model_id: str,
        thinking_level: str,
        assistant_msg_id: Optional[str],
        abort_event: threading.Event,
        user_question: str,
        web_search_enabled: bool = False,
        stream_id: Optional[str] = None,
        agent_enabled: bool = False,
        workspace_dir: str = "",
        agent_mode: str = "manual",
        tool_trace: Optional[List[Dict[str, Any]]] = None,
        timing_stats: Optional[Dict[str, int]] = None,
        media_collector: Optional[List[Dict[str, Any]]] = None,
    ) -> tuple[List[str], List[str], int, int, int, bool, str]:
        return _stream_openai(
            bridge,
            tab_id,
            conversation_id,
            messages,
            provider_id,
            model_id,
            thinking_level,
            assistant_msg_id,
            abort_event,
            user_question,
            web_search_enabled=web_search_enabled,
            stream_id=stream_id,
            agent_enabled=agent_enabled,
            workspace_dir=workspace_dir,
            agent_mode=agent_mode,
            tool_trace=tool_trace,
            timing_stats=timing_stats,
            media_collector=media_collector,
        )


def _stream_openai(
    bridge: Any,
    tab_id: str,
    conversation_id: str,
    messages: List[Dict[str, str]],
    provider_id: str,
    model_id: str,
    thinking_level: str,
    assistant_msg_id: Optional[str],
    abort_event: threading.Event,
    user_question: str,
    web_search_enabled: bool = False,
    stream_id: Optional[str] = None,
    agent_enabled: bool = False,
    workspace_dir: str = "",
    agent_mode: str = "manual",
    tool_trace: Optional[List[Dict[str, Any]]] = None,
    timing_stats: Optional[Dict[str, int]] = None,
    media_collector: Optional[List[Dict[str, Any]]] = None,
) -> tuple[List[str], List[str], int, int, int, bool, str]:
    import openai

    full_content: List[str] = []
    full_thinking: List[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    client, err = ClientManager.get_client(provider_id)
    if err or not client:
        _emit_error(bridge, tab_id, conversation_id, err or "Failed to initialize API client.", stream_id=stream_id)
        return full_content, full_thinking, 0, 0, 0, True, "none"

    prov_info = ClientManager.get_provider(provider_id) or {}
    prov_base_url = str(prov_info.get("base_url") or "")
    replay_reasoning_on_tools = _uses_deepseek_reasoning_replay(provider_id, model_id, prov_base_url)

    try:
        system_prompt, turns = _prepare_system_and_turns(messages)
        (
            search_enabled,
            clean_ws,
            active_specs,
            system_prompt,
            max_tool_rounds,
            max_tool_calls,
            runtime_state,
        ) = _prepare_tool_session(
            web_search_enabled=web_search_enabled,
            agent_enabled=bool(agent_enabled),
            workspace_dir=workspace_dir,
            agent_mode=agent_mode,
            system_prompt=system_prompt,
            resolve_search_fn=_resolve_search_enabled,
            assistant_msg_id=assistant_msg_id,
        )
        normalized_messages: List[Dict[str, Any]] = (
            [{"role": "system", "content": system_prompt}] if system_prompt else []
        ) + [dict(t) for t in turns]
        openai_tools = to_openai_tools(active_specs)

        has_emitted_start = False
        stream_had_error = False
        has_image_input = False
        actual_thinking_level = "none"
        include_stream_options = True
        total_executed_tool_calls = 0

        for tool_round in range(max_tool_rounds + 1):
            if abort_event.is_set():
                break
            if tool_round > 0:
                _ensure_post_tool_separator(full_content, bridge, tab_id, conversation_id, stream_id=stream_id)

            allow_tools_this_round = bool(
                openai_tools
                and tool_round < max_tool_rounds
                and total_executed_tool_calls < max_tool_calls
            )
            has_tool_history = bool(openai_tools) and (tool_round > 0 or total_executed_tool_calls > 0)
            round_tools = openai_tools if (allow_tools_this_round or has_tool_history) else []
            round_tool_choice = "auto" if allow_tools_this_round else ("none" if has_tool_history else None)
            response_stream = None
            raw_stream_handle: Any = None
            last_api_err = None
            round_api_start: Optional[float] = None

            if tool_round == 0:
                raw_chain = get_unified_thinking_chain(thinking_level, provider_id, model_id)
                effort_chain: List[Optional[str]] = []
                for raw_eff in raw_chain:
                    clamped = _clamp_openai_effort(provider_id, model_id, raw_eff)
                    if clamped not in effort_chain:
                        effort_chain.append(clamped)
            else:
                effort_chain = [None if actual_thinking_level == "none" else actual_thinking_level]

            def _close_raw_stream(stream_obj: Any) -> None:
                close_fn = getattr(stream_obj, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

            def _peek_and_wrap(raw_stream: Any):
                stream_iter = iter(raw_stream)
                try:
                    first_chunk = next(stream_iter)
                    return itertools.chain([first_chunk], stream_iter)
                except StopIteration:
                    _close_raw_stream(raw_stream)
                    return iter([])
                except Exception:
                    _close_raw_stream(raw_stream)
                    raise

            def _try_openai_create(
                eff_val: Optional[str],
                use_tools: bool,
                active_tools: Optional[List[Dict[str, Any]]] = None,
                *,
                allow_so: Optional[bool] = None,
                clear_cache_on_fail: bool = True,
            ):
                nonlocal include_stream_options, actual_thinking_level, last_api_err, round_api_start, raw_stream_handle
                use_so = include_stream_options if allow_so is None else allow_so
                kw: Dict[str, Any] = {
                    "model": model_id,
                    "messages": normalized_messages,
                    "stream": True,
                }
                if use_so:
                    kw["stream_options"] = {"include_usage": True}
                if eff_val is not None:
                    kw["reasoning_effort"] = eff_val
                if use_tools and active_tools:
                    kw["tools"] = active_tools
                    kw["tool_choice"] = round_tool_choice or "auto"

                try:
                    attempt_start = time.perf_counter()
                    raw_stream = client.chat.completions.create(**kw)
                    wrapped_stream = _peek_and_wrap(raw_stream)
                    raw_stream_handle = raw_stream
                    round_api_start = attempt_start
                    if not use_so:
                        include_stream_options = False
                    actual_thinking_level = eff_val if eff_val is not None else "none"
                    record_resolved_thinking_level(provider_id, model_id, thinking_level, actual_thinking_level)
                    last_api_err = None
                    return wrapped_stream
                except openai.APIStatusError as api_err:
                    if not _is_openai_retryable_param_error(api_err, has_image_input=has_image_input):
                        raise
                    last_api_err = api_err
                    err_low = str(api_err).lower()
                    should_retry_no_so = use_so and (
                        "stream_options" in err_low
                        or "include_usage" in err_low
                        or "extra" in err_low
                        or "unknown" in err_low
                        or "unrecognized" in err_low
                    )
                    if should_retry_no_so:
                        kw_no_so = dict(kw)
                        kw_no_so.pop("stream_options", None)
                        try:
                            attempt_start = time.perf_counter()
                            raw_stream = client.chat.completions.create(**kw_no_so)
                            wrapped_stream = _peek_and_wrap(raw_stream)
                            raw_stream_handle = raw_stream
                            round_api_start = attempt_start
                            include_stream_options = False
                            actual_thinking_level = eff_val if eff_val is not None else "none"
                            record_resolved_thinking_level(provider_id, model_id, thinking_level, actual_thinking_level)
                            last_api_err = None
                            return wrapped_stream
                        except openai.APIStatusError as retry_err:
                            if not _is_openai_retryable_param_error(retry_err, has_image_input=has_image_input):
                                raise
                            last_api_err = retry_err
                    # Only clear cached thinking level if the attempt without tools also failed
                    if clear_cache_on_fail and not (use_tools and active_tools):
                        clear_resolved_thinking_cache(provider_id, model_id, thinking_level)
                    return None

            try:
                for effort in effort_chain:
                    if abort_event.is_set():
                        break
                    if round_tools:
                        response_stream = _try_openai_create(effort, True, round_tools)
                        if response_stream is not None or abort_event.is_set():
                            break
                        # Test same effort WITHOUT tools before downgrading effort or stripping stream_options
                        response_stream = _try_openai_create(
                            effort, False, None, clear_cache_on_fail=not include_stream_options
                        )
                        if response_stream is not None or abort_event.is_set():
                            break
                        if include_stream_options:
                            response_stream = _try_openai_create(effort, True, round_tools, allow_so=False)
                            if response_stream is not None or abort_event.is_set():
                                break
                            response_stream = _try_openai_create(
                                effort, False, None, allow_so=False, clear_cache_on_fail=True
                            )
                            if response_stream is not None:
                                break
                    else:
                        response_stream = _try_openai_create(
                            effort, False, None, clear_cache_on_fail=not include_stream_options
                        )
                        if response_stream is not None or abort_event.is_set():
                            break
                        if include_stream_options:
                            response_stream = _try_openai_create(
                                effort, False, None, allow_so=False, clear_cache_on_fail=True
                            )
                            if response_stream is not None:
                                break

                if not abort_event.is_set() and response_stream is None and last_api_err is not None:
                    raise last_api_err
            except Exception as e:
                stream_had_error = True
                _emit_api_error(
                    bridge,
                    tab_id,
                    conversation_id,
                    provider_id,
                    model_id,
                    e,
                    full_content,
                    full_thinking,
                    stream_id=stream_id,
                )
                return (
                    full_content,
                    full_thinking,
                    prompt_tokens,
                    completion_tokens,
                    cached_tokens,
                    True,
                    actual_thinking_level,
                )

            if response_stream is None or abort_event.is_set():
                break

            if not has_emitted_start:
                has_emitted_start = True
                _emit_start(
                    bridge,
                    tab_id,
                    conversation_id,
                    assistant_msg_id,
                    provider_id,
                    model_id,
                    actual_thinking_level,
                    stream_id=stream_id,
                )

            is_in_think_tag = False
            think_buffer = ""
            has_round_visible_text = [False]
            has_round_emitted_thinking = False
            round_in = 0
            round_out = 0
            round_cached = 0
            round_text_parts: List[str] = []
            round_reasoning_parts: List[str] = []
            round_audio_bytes: List[bytes] = []
            round_audio_b64_rem = ""
            round_audio_format_hint = ""
            tool_calls_acc: Dict[int, Dict[str, str]] = {}

            if response_stream is None:
                break

            try:
                for chunk in response_stream:
                    if abort_event.is_set():
                        break

                    if hasattr(chunk, "usage") and chunk.usage:
                        u = chunk.usage
                        u_in = getattr(u, "prompt_tokens", 0) or 0
                        u_out = getattr(u, "completion_tokens", 0) or 0
                        if u_in and isinstance(u_in, (int, float)):
                            round_in = int(u_in)
                        if u_out and isinstance(u_out, (int, float)):
                            round_out = int(u_out)
                        pt_details = getattr(u, "prompt_tokens_details", None)
                        if pt_details:
                            c_tok = getattr(pt_details, "cached_tokens", 0) or 0
                            if c_tok and isinstance(c_tok, (int, float)):
                                round_cached = int(c_tok)
                        if not round_cached and hasattr(u, "prompt_cache_hit_tokens"):
                            hit_tok = getattr(u, "prompt_cache_hit_tokens", 0) or 0
                            if hit_tok and isinstance(hit_tok, (int, float)):
                                round_cached = int(hit_tok)

                    if not chunk.choices:
                        continue

                    delta = chunk.choices[0].delta

                    reasoning_chunk = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                    if isinstance(reasoning_chunk, str) and reasoning_chunk:
                        if tool_round > 0 and not has_round_emitted_thinking:
                            _ensure_post_tool_thinking_separator(
                                full_thinking, bridge, tab_id, conversation_id, stream_id=stream_id
                            )
                        has_round_emitted_thinking = True
                        round_reasoning_parts.append(reasoning_chunk)
                        _emit_chunk(
                            bridge,
                            tab_id,
                            conversation_id,
                            "thinking_chunk",
                            reasoning_chunk,
                            full_thinking,
                            stream_id=stream_id,
                        )

                    content_chunk = getattr(delta, "content", None)
                    if isinstance(content_chunk, str) and content_chunk:
                        round_text_parts.append(content_chunk)
                        think_buffer, is_in_think_tag = _process_text_with_think_tags(
                            content_chunk,
                            think_buffer,
                            is_in_think_tag,
                            full_content,
                            full_thinking,
                            bridge,
                            tab_id,
                            conversation_id,
                            stream_id=stream_id,
                            has_round_visible_text=has_round_visible_text,
                        )
                    elif isinstance(content_chunk, list):
                        for block in content_chunk:
                            b_type = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
                            if b_type == "text":
                                b_text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
                                if isinstance(b_text, str) and b_text:
                                    round_text_parts.append(b_text)
                                    think_buffer, is_in_think_tag = _process_text_with_think_tags(
                                        b_text,
                                        think_buffer,
                                        is_in_think_tag,
                                        full_content,
                                        full_thinking,
                                        bridge,
                                        tab_id,
                                        conversation_id,
                                        stream_id=stream_id,
                                        has_round_visible_text=has_round_visible_text,
                                    )
                            elif b_type == "image_url":
                                img_obj = block.get("image_url") if isinstance(block, dict) else getattr(block, "image_url", None)
                                raw_url = img_obj.get("url") if isinstance(img_obj, dict) else getattr(img_obj, "url", None)
                                parsed_uri = _parse_base64_data_uri(raw_url)
                                if parsed_uri:
                                    _rec, media_err = _emit_media_asset(
                                        bridge,
                                        tab_id,
                                        conversation_id,
                                        parsed_uri[1],
                                        parsed_uri[0],
                                        media_collector,
                                        stream_id=stream_id,
                                    )
                                    if media_err:
                                        _flush_think_buffer(
                                            think_buffer,
                                            is_in_think_tag,
                                            full_content,
                                            full_thinking,
                                            bridge,
                                            tab_id,
                                            conversation_id,
                                            stream_id=stream_id,
                                        )
                                        think_buffer = ""
                                        stream_had_error = True
                                        _emit_error(bridge, tab_id, conversation_id, media_err, stream_id=stream_id)
                                        break

                    if stream_had_error:
                        break

                    # OpenRouter / OpenAI-compatible `delta.images` support
                    delta_images = getattr(delta, "images", None)
                    if not delta_images and hasattr(delta, "model_extra") and isinstance(delta.model_extra, dict):
                        delta_images = delta.model_extra.get("images")
                    if isinstance(delta_images, list):
                        for img_item in delta_images:
                            img_url_obj = (
                                img_item.get("image_url")
                                if isinstance(img_item, dict)
                                else getattr(img_item, "image_url", None)
                            )
                            raw_url = (
                                img_url_obj.get("url")
                                if isinstance(img_url_obj, dict)
                                else getattr(img_url_obj, "url", None)
                            )
                            if not raw_url:
                                raw_url = img_item.get("url") if isinstance(img_item, dict) else getattr(img_item, "url", None)
                            parsed_uri = _parse_base64_data_uri(raw_url)
                            if parsed_uri:
                                _rec, media_err = _emit_media_asset(
                                    bridge,
                                    tab_id,
                                    conversation_id,
                                    parsed_uri[1],
                                    parsed_uri[0],
                                    media_collector,
                                    stream_id=stream_id,
                                )
                                if media_err:
                                    _flush_think_buffer(
                                        think_buffer,
                                        is_in_think_tag,
                                        full_content,
                                        full_thinking,
                                        bridge,
                                        tab_id,
                                        conversation_id,
                                        stream_id=stream_id,
                                    )
                                    think_buffer = ""
                                    stream_had_error = True
                                    _emit_error(bridge, tab_id, conversation_id, media_err, stream_id=stream_id)
                                    break
                    if stream_had_error:
                        break

                    # OpenAI audio chat models (`delta.audio`)
                    delta_audio = getattr(delta, "audio", None)
                    if not delta_audio and hasattr(delta, "model_extra") and isinstance(delta.model_extra, dict):
                        delta_audio = delta.model_extra.get("audio")
                    if delta_audio is not None:
                        a_data = delta_audio.get("data") if isinstance(delta_audio, dict) else getattr(delta_audio, "data", None)
                        a_trans = (
                            delta_audio.get("transcript")
                            if isinstance(delta_audio, dict)
                            else getattr(delta_audio, "transcript", None)
                        )
                        a_fmt = delta_audio.get("format") if isinstance(delta_audio, dict) else getattr(delta_audio, "format", None)
                        if isinstance(a_fmt, str) and a_fmt.strip():
                            round_audio_format_hint = a_fmt.strip()
                        if isinstance(a_data, str) and a_data:
                            # Each SSE delta.audio.data chunk is independently Base64-encoded (may end with '=' / '==')
                            cleaned_b64 = "".join(a_data.split())
                            if cleaned_b64:
                                if "=" in cleaned_b64 or (not round_audio_b64_rem and len(cleaned_b64) % 4 == 0):
                                    if round_audio_b64_rem:
                                        try:
                                            round_audio_bytes.append(base64.b64decode(round_audio_b64_rem))
                                        except Exception:
                                            pass
                                        round_audio_b64_rem = ""
                                    try:
                                        round_audio_bytes.append(base64.b64decode(cleaned_b64))
                                    except Exception:
                                        pass
                                else:
                                    combined = round_audio_b64_rem + cleaned_b64
                                    usable = (len(combined) // 4) * 4
                                    if usable:
                                        try:
                                            round_audio_bytes.append(base64.b64decode(combined[:usable]))
                                        except Exception:
                                            pass
                                    round_audio_b64_rem = combined[usable:]
                        if isinstance(a_trans, str) and a_trans and not content_chunk:
                            round_text_parts.append(a_trans)
                            think_buffer, is_in_think_tag = _process_text_with_think_tags(
                                a_trans,
                                think_buffer,
                                is_in_think_tag,
                                full_content,
                                full_thinking,
                                bridge,
                                tab_id,
                                conversation_id,
                                stream_id=stream_id,
                                has_round_visible_text=has_round_visible_text,
                            )

                    for tc in getattr(delta, "tool_calls", None) or []:
                        raw_idx = getattr(tc, "index", None)
                        tc_id = getattr(tc, "id", None)
                        if raw_idx is None:
                            matched_idx = None
                            if tc_id:
                                for existing_idx, existing_entry in tool_calls_acc.items():
                                    if existing_entry.get("id") == tc_id:
                                        matched_idx = existing_idx
                                        break
                            if matched_idx is not None:
                                tc_idx = matched_idx
                            elif tc_id or not tool_calls_acc:
                                tc_idx = max(tool_calls_acc.keys(), default=-1) + 1
                            else:
                                tc_idx = max(tool_calls_acc.keys(), default=0)
                        else:
                            tc_idx = int(raw_idx)
                        entry = tool_calls_acc.setdefault(tc_idx, {"id": "", "name": "", "arguments": ""})
                        if tc_id:
                            entry["id"] = tc_id
                        fn = getattr(tc, "function", None)
                        if fn:
                            fn_name = getattr(fn, "name", None)
                            if isinstance(fn_name, str) and fn_name:
                                entry["name"] += fn_name
                            fn_args = getattr(fn, "arguments", None)
                            if isinstance(fn_args, str) and fn_args:
                                entry["arguments"] += fn_args

            except Exception as e:
                stream_had_error = True
                _logger.warning("OpenAI streaming loop exception: %s", e)
                _flush_think_buffer(
                    think_buffer,
                    is_in_think_tag,
                    full_content,
                    full_thinking,
                    bridge,
                    tab_id,
                    conversation_id,
                    stream_id=stream_id,
                )
                _emit_error(bridge, tab_id, conversation_id, f"Streaming interrupted: {e}", stream_id=stream_id)
                prompt_tokens += round_in
                completion_tokens += round_out
                cached_tokens += round_cached
                return (
                    full_content,
                    full_thinking,
                    prompt_tokens,
                    completion_tokens,
                    cached_tokens,
                    stream_had_error,
                    actual_thinking_level,
                )
            finally:
                _record_model_ms(timing_stats, round_api_start)
                if raw_stream_handle is not None:
                    _close_raw_stream(raw_stream_handle)
                    raw_stream_handle = None

            _flush_think_buffer(
                think_buffer,
                is_in_think_tag,
                full_content,
                full_thinking,
                bridge,
                tab_id,
                conversation_id,
                stream_id=stream_id,
            )
            prompt_tokens += round_in
            completion_tokens += round_out
            cached_tokens += round_cached

            if round_audio_b64_rem and not stream_had_error and not abort_event.is_set():
                try:
                    pad = "=" * ((4 - len(round_audio_b64_rem) % 4) % 4)
                    round_audio_bytes.append(base64.b64decode(round_audio_b64_rem + pad))
                except Exception:
                    pass
                round_audio_b64_rem = ""

            if round_audio_bytes and not stream_had_error and not abort_event.is_set():
                raw_audio = b"".join(round_audio_bytes)
                if raw_audio:
                    audio_mime = _detect_audio_mime(raw_audio, round_audio_format_hint)
                    _rec, media_err = _emit_media_asset(
                        bridge,
                        tab_id,
                        conversation_id,
                        raw_audio,
                        audio_mime,
                        media_collector,
                        stream_id=stream_id,
                    )
                    if media_err:
                        stream_had_error = True
                        _emit_error(bridge, tab_id, conversation_id, media_err, stream_id=stream_id)

            if stream_had_error:
                break

            ordered_calls = [tool_calls_acc[i] for i in sorted(tool_calls_acc) if tool_calls_acc[i].get("name")]
            if not ordered_calls or abort_event.is_set() or tool_round >= max_tool_rounds:
                break

            assistant_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": "".join(round_text_parts) or None,
                "tool_calls": [
                    {
                        "id": tc["id"] or f"call_{tool_round}_{idx}",
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": tc["arguments"] or "{}"},
                    }
                    for idx, tc in enumerate(ordered_calls)
                ],
            }
            reasoning_str = "".join(round_reasoning_parts)
            if replay_reasoning_on_tools and reasoning_str:
                assistant_msg["reasoning_content"] = reasoning_str
            normalized_messages.append(assistant_msg)

            round_tool_images: List[Dict[str, Any]] = []
            for idx, tc in enumerate(ordered_calls):
                if abort_event.is_set():
                    break
                call_id = tc["id"] or f"call_{tool_round}_{idx}"
                if total_executed_tool_calls >= max_tool_calls:
                    res = {
                        "ok": False,
                        "error": f"Tool call budget limit ({max_tool_calls}) reached for this prompt.",
                    }
                else:
                    res = _execute_adapter_tool_call(
                        bridge=bridge,
                        tab_id=tab_id,
                        conversation_id=conversation_id,
                        tool_name=tc["name"],
                        raw_args=tc.get("arguments") or "{}",
                        abort_event=abort_event,
                        stream_id=stream_id,
                        call_id=call_id,
                        workspace_dir=clean_ws,
                        runtime_state=runtime_state,
                        tool_trace=tool_trace,
                        web_search_enabled=search_enabled,
                        agent_enabled=bool(agent_enabled),
                        web_runner=_run_web_search_tool_call,
                    )
                    total_executed_tool_calls += 1
                img_att = res.pop("_image_attachment", None) if isinstance(res, dict) else None
                if isinstance(img_att, dict) and img_att.get("data_base64") and img_att.get("mime_type"):
                    round_tool_images.append(img_att)
                normalized_messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(res, ensure_ascii=False),
                })

            if round_tool_images and not abort_event.is_set():
                has_image_input = True
                user_img_blocks: List[Dict[str, Any]] = [
                    {
                        "type": "text",
                        "text": "Attached workspace image(s) from view_image: "
                        + ", ".join(str(im.get("path") or "image") for im in round_tool_images),
                    }
                ]
                for im in round_tool_images:
                    user_img_blocks.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{im['mime_type']};base64,{im['data_base64']}"},
                    })
                normalized_messages.append({"role": "user", "content": user_img_blocks})

        return (
            full_content,
            full_thinking,
            prompt_tokens,
            completion_tokens,
            cached_tokens,
            stream_had_error,
            actual_thinking_level,
        )
    finally:
        ClientManager.close_client(client)
