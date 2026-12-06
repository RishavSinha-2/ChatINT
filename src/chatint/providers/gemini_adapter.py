"""Google Gemini native GenAI SDK ProviderAdapter implementation."""
from __future__ import annotations

import base64
import itertools
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional

from chatint.catalog import is_gemini_3_or_newer, strip_model_prefix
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
from chatint.tools import to_gemini_tools

_logger = get_logger("chatint.providers.gemini")

_GEMINI_THINKING_BUDGETS = {
    "minimal": 512,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 24576,
}


class GeminiAdapter(ProviderAdapter):
    sdk_type = "gemini"

    def list_raw_models(self, client: Any) -> List[Any]:
        result = []
        for m in client.models.list():
            raw_name = (getattr(m, "name", "") or "").strip()
            if not raw_name:
                continue
            mid = strip_model_prefix(raw_name)
            actions = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None)
            if actions and isinstance(actions, (list, tuple, set)):
                if not any("generateContent" in str(a) or "generate" in str(a).lower() for a in actions):
                    continue
            if any(skip in mid.lower() for skip in ("embedding", "aqa", "imagen", "veo")):
                continue
            result.append(mid)
        return result

    def complete_title(
        self, client: Any, model_id: str, system_instruction: str, user_snippet: str
    ) -> Optional[tuple[str, int, int, int]]:
        from google.genai import types as genai_types

        min_lvl = getattr(genai_types.ThinkingLevel, "MINIMAL", None)
        level_cfg = genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            max_output_tokens=60,
            thinking_config=genai_types.ThinkingConfig(thinking_level=min_lvl) if min_lvl is not None else None,
        )
        budget_cfg = genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            max_output_tokens=40,
            thinking_config=genai_types.ThinkingConfig(thinking_budget=0),
        )
        plain_cfg = genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            max_output_tokens=120,
        )
        configs = (
            [level_cfg, budget_cfg, plain_cfg]
            if is_gemini_3_or_newer(model_id)
            else [budget_cfg, level_cfg, plain_cfg]
        )
        resp = None
        for cfg in configs:
            try:
                resp = client.models.generate_content(
                    model=model_id,
                    contents=user_snippet,
                    config=cfg,
                )
                if (getattr(resp, "text", "") or "").strip():
                    break
            except Exception as exc:
                resp = None
                code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                low = str(exc).lower()
                if code in (401, 403, 404, 429) or any(
                    tok in low for tok in ("unauthorized", "api_key_invalid", "api key not valid", "quota", "resource_exhausted", "timeout", "timed out")
                ):
                    break

        if resp:
            raw_text = (getattr(resp, "text", "") or "").strip()
            usage = getattr(resp, "usage_metadata", None)
            cand_tok = getattr(usage, "candidates_token_count", 0) or 0
            thought_tok = getattr(usage, "thoughts_token_count", 0) or 0
            return (
                raw_text,
                getattr(usage, "prompt_token_count", 0) or 0,
                cand_tok + thought_tok,
                getattr(usage, "cached_content_token_count", 0) or 0,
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
        return _stream_gemini(
            bridge=bridge,
            tab_id=tab_id,
            conversation_id=conversation_id,
            messages=messages,
            provider_id=provider_id,
            model_id=model_id,
            thinking_level=thinking_level,
            assistant_msg_id=assistant_msg_id,
            abort_event=abort_event,
            user_question=user_question,
            web_search_enabled=web_search_enabled,
            stream_id=stream_id,
            agent_enabled=agent_enabled,
            workspace_dir=workspace_dir,
            agent_mode=agent_mode,
            tool_trace=tool_trace,
            timing_stats=timing_stats,
            media_collector=media_collector,
        )


def _stream_gemini(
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
    from google.genai import types as genai_types

    full_content: List[str] = []
    full_thinking: List[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    client, err = ClientManager.get_gemini_client(provider_id)
    if err or not client:
        _emit_error(
            bridge, tab_id, conversation_id, err or "Failed to initialize Gemini client.", stream_id=stream_id
        )
        return full_content, full_thinking, 0, 0, 0, True, "none"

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
        gemini_fn_tools = to_gemini_tools(active_specs)

        contents: List[genai_types.Content] = []
        for t in turns:
            g_role = "model" if t["role"] == "assistant" else "user"
            contents.append(
                genai_types.Content(
                    role=g_role,
                    parts=[genai_types.Part.from_text(text=t["content"])],
                )
            )

        def _build_config(
            effort: Optional[str], mode: str = "level", with_tools: bool = True, forbid_tools: bool = False
        ) -> genai_types.GenerateContentConfig:
            cfg_kwargs: Dict[str, Any] = {}
            if system_prompt:
                cfg_kwargs["system_instruction"] = system_prompt
            if with_tools and gemini_fn_tools:
                cfg_kwargs["tools"] = gemini_fn_tools
                if forbid_tools:
                    cfg_kwargs["tool_config"] = genai_types.ToolConfig(
                        function_calling_config=genai_types.FunctionCallingConfig(mode="NONE")
                    )
            if effort is not None:
                if mode == "level":
                    parsed_lvl = getattr(genai_types.ThinkingLevel, str(effort).upper(), None)
                    cfg_kwargs["thinking_config"] = genai_types.ThinkingConfig(
                        include_thoughts=True,
                        thinking_level=parsed_lvl,
                    )
                elif mode == "budget":
                    budget = _GEMINI_THINKING_BUDGETS.get(effort, 4096)
                    cfg_kwargs["thinking_config"] = genai_types.ThinkingConfig(
                        include_thoughts=True,
                        thinking_budget=budget,
                    )
            return genai_types.GenerateContentConfig(**cfg_kwargs)

        is_gen3_or_newer = is_gemini_3_or_newer(model_id)
        has_image_input = False

        def _is_gemini_retryable_config_error(exc: Exception) -> bool:
            if isinstance(exc, (TypeError, ValueError, AttributeError)):
                return True
            low = str(exc).lower()
            if _is_non_chat_model_error(low):
                return False
            if has_image_input and _is_vision_unsupported_error(low):
                return False
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            if code in (400, 422):
                return True
            if code in (401, 403, 404, 429, 500, 502, 503, 504):
                return False
            if any(
                tok in low
                for tok in (
                    "401",
                    "403",
                    "404",
                    "429",
                    "unauthorized",
                    "permission denied",
                    "api_key_invalid",
                    "api key not valid",
                    "resource_exhausted",
                    "quota",
                    "timeout",
                    "timed out",
                    "connect",
                    "dns",
                    "network",
                )
            ):
                return False
            return any(
                tok in low
                for tok in (
                    "400",
                    "422",
                    "invalid_argument",
                    "thinking",
                    "budget",
                    "level",
                    "unsupported",
                    "not supported",
                    "tool",
                    "function calling",
                )
            )

        has_emitted_start = False
        stream_had_error = False
        actual_thinking_level = "none"
        total_executed_tool_calls = 0

        for tool_round in range(max_tool_rounds + 1):
            if abort_event.is_set():
                break
            if tool_round > 0:
                _ensure_post_tool_separator(full_content, bridge, tab_id, conversation_id, stream_id=stream_id)

            if tool_round == 0:
                effort_chain = get_unified_thinking_chain(thinking_level, provider_id, model_id)
            else:
                effort_chain = [None if actual_thinking_level == "none" else actual_thinking_level]

            allow_tools_this_round = bool(
                gemini_fn_tools
                and tool_round < max_tool_rounds
                and total_executed_tool_calls < max_tool_calls
            )
            has_tool_history = bool(gemini_fn_tools) and (tool_round > 0 or total_executed_tool_calls > 0)
            if allow_tools_this_round:
                use_tools_opts = [(True, False), (False, False)]
            elif has_tool_history:
                use_tools_opts = [(True, True), (False, False)]
            else:
                use_tools_opts = [(False, False)]
            active_stream = None
            raw_stream_handle = None
            last_err = None
            round_api_start: Optional[float] = None

            try:
                for effort in effort_chain:
                    if abort_event.is_set():
                        break
                    modes = ["level", "budget"] if is_gen3_or_newer else ["budget", "level"]
                    if effort is None:
                        modes = ["plain"]

                    effort_connected = False
                    for mode in modes:
                        if abort_event.is_set():
                            break
                        if mode == "level" and effort is not None:
                            if getattr(genai_types.ThinkingLevel, str(effort).upper(), None) is None:
                                continue
                        for with_tools, forbid_tools in use_tools_opts:
                            if abort_event.is_set():
                                break
                            attempt_stream = None
                            try:
                                attempt_start = time.perf_counter()
                                attempt_stream = client.models.generate_content_stream(
                                    model=model_id,
                                    contents=contents,
                                    config=_build_config(effort, mode=mode, with_tools=with_tools, forbid_tools=forbid_tools),
                                )
                                stream_iter = iter(attempt_stream)
                                try:
                                    first_chunk = next(stream_iter)
                                    active_stream = itertools.chain([first_chunk], stream_iter)
                                    raw_stream_handle = attempt_stream
                                except StopIteration:
                                    close_fn = getattr(attempt_stream, "close", None)
                                    if callable(close_fn):
                                        try:
                                            close_fn()
                                        except Exception:
                                            pass
                                    active_stream = itertools.chain()
                                    raw_stream_handle = None
                                round_api_start = attempt_start
                                actual_thinking_level = effort if effort is not None else "none"
                                record_resolved_thinking_level(
                                    provider_id, model_id, thinking_level, actual_thinking_level
                                )
                                last_err = None
                                effort_connected = True
                                break
                            except Exception as attempt_err:
                                if attempt_stream is not None:
                                    close_fn = getattr(attempt_stream, "close", None)
                                    if callable(close_fn):
                                        try:
                                            close_fn()
                                        except Exception:
                                            pass
                                if not _is_gemini_retryable_config_error(attempt_err):
                                    raise attempt_err
                                if not with_tools:
                                    clear_resolved_thinking_cache(provider_id, model_id, thinking_level)
                                last_err = attempt_err
                                continue
                        if effort_connected or abort_event.is_set():
                            break
                    if effort_connected or abort_event.is_set():
                        break

                if not abort_event.is_set() and active_stream is None and last_err is not None:
                    raise last_err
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

            if active_stream is None or abort_event.is_set():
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
            round_parts: List[Any] = []
            round_fn_calls: List[Any] = []
            round_pcm_bytes: List[bytes] = []
            round_pcm_mime = ""
            unhandled_file_data_mimes: List[str] = []

            if active_stream is None:
                break

            try:
                for chunk in active_stream:
                    if abort_event.is_set():
                        break

                    usage = getattr(chunk, "usage_metadata", None)
                    if usage:
                        p_tok = getattr(usage, "prompt_token_count", 0) or 0
                        c_tok = getattr(usage, "candidates_token_count", 0) or 0
                        t_tok = getattr(usage, "thoughts_token_count", 0) or 0
                        cache_tok = getattr(usage, "cached_content_token_count", 0) or 0
                        if p_tok:
                            round_in = p_tok
                        if c_tok or t_tok:
                            round_out = c_tok + t_tok
                        if cache_tok:
                            round_cached = cache_tok

                    candidates = getattr(chunk, "candidates", None)
                    if not candidates:
                        continue

                    for cand in candidates:
                        content_obj = getattr(cand, "content", None)
                        parts = getattr(content_obj, "parts", None) if content_obj else None
                        if not parts:
                            continue
                        for part in parts:
                            round_parts.append(part)
                            is_thought_part = bool(getattr(part, "thought", False))
                            fc = getattr(part, "function_call", None)
                            if fc and getattr(fc, "name", None):
                                round_fn_calls.append(fc)
                            inline_data = getattr(part, "inline_data", None)
                            if inline_data is not None and not is_thought_part:
                                raw_blob = getattr(inline_data, "data", None)
                                if isinstance(raw_blob, str) and raw_blob:
                                    try:
                                        raw_blob = base64.b64decode(raw_blob)
                                    except Exception:
                                        raw_blob = b""
                                if isinstance(raw_blob, (bytes, bytearray)) and len(raw_blob) > 0:
                                    mime_val = str(getattr(inline_data, "mime_type", None) or "application/octet-stream")
                                    base_m = mime_val.split(";", 1)[0].strip().lower()
                                    if base_m in ("audio/pcm", "audio/l16", "audio/x-pcm", "audio/raw"):
                                        round_pcm_bytes.append(bytes(raw_blob))
                                        if not round_pcm_mime:
                                            round_pcm_mime = mime_val
                                    else:
                                        _rec, media_err = _emit_media_asset(
                                            bridge,
                                            tab_id,
                                            conversation_id,
                                            bytes(raw_blob),
                                            mime_val,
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
                            elif inline_data is None and not is_thought_part:
                                file_data = getattr(part, "file_data", None)
                                if file_data is not None and getattr(file_data, "file_uri", None):
                                    unhandled_file_data_mimes.append(
                                        str(getattr(file_data, "mime_type", None) or "application/octet-stream")
                                    )
                            part_text = getattr(part, "text", None)
                            if not isinstance(part_text, str) or not part_text:
                                continue
                            if is_thought_part:
                                if tool_round > 0 and not has_round_emitted_thinking:
                                    _ensure_post_tool_thinking_separator(
                                        full_thinking, bridge, tab_id, conversation_id, stream_id=stream_id
                                    )
                                has_round_emitted_thinking = True
                                _emit_chunk(
                                    bridge,
                                    tab_id,
                                    conversation_id,
                                    "thinking_chunk",
                                    part_text,
                                    full_thinking,
                                    stream_id=stream_id,
                                )
                            else:
                                think_buffer, is_in_think_tag = _process_text_with_think_tags(
                                    part_text,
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
                        if stream_had_error:
                            break
                    if stream_had_error:
                        break
            except Exception as e:
                stream_had_error = True
                _logger.warning("Gemini streaming loop exception: %s", e)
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
                    close_fn = getattr(raw_stream_handle, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass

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

            if round_pcm_bytes and not stream_had_error and not abort_event.is_set():
                _rec, media_err = _emit_media_asset(
                    bridge,
                    tab_id,
                    conversation_id,
                    b"".join(round_pcm_bytes),
                    round_pcm_mime or "audio/pcm",
                    media_collector,
                    stream_id=stream_id,
                )
                if media_err:
                    stream_had_error = True
                    _emit_error(bridge, tab_id, conversation_id, media_err, stream_id=stream_id)

            if stream_had_error:
                break

            if (
                unhandled_file_data_mimes
                and not full_content
                and not full_thinking
                and not round_fn_calls
                and not media_collector
            ):
                stream_had_error = True
                mime_desc = ", ".join(dict.fromkeys(unhandled_file_data_mimes))
                _emit_error(
                    bridge,
                    tab_id,
                    conversation_id,
                    f"Model '{model_id}' returned a remote file reference ({mime_desc}) without inline data.",
                    stream_id=stream_id,
                )
                break

            if not round_fn_calls or abort_event.is_set() or tool_round >= max_tool_rounds:
                break

            # Coalesce contiguous streamed text chunks into consolidated Part objects (`REF-L3`)
            coalesced_parts = []
            text_accumulator: List[str] = []

            for p in round_parts:
                fc = getattr(p, "function_call", None)
                is_thought = getattr(p, "thought", False)
                has_thought_sig = getattr(p, "thought_signature", None)
                p_text = getattr(p, "text", None)

                if fc or is_thought or has_thought_sig:
                    if text_accumulator:
                        combined_text = "".join(text_accumulator)
                        if combined_text:
                            coalesced_parts.append(genai_types.Part.from_text(text=combined_text))
                        text_accumulator.clear()
                    coalesced_parts.append(p)
                elif isinstance(p_text, str) and p_text:
                    text_accumulator.append(p_text)
                else:
                    if text_accumulator:
                        combined_text = "".join(text_accumulator)
                        if combined_text:
                            coalesced_parts.append(genai_types.Part.from_text(text=combined_text))
                        text_accumulator.clear()
                    coalesced_parts.append(p)

            if text_accumulator:
                combined_text = "".join(text_accumulator)
                if combined_text:
                    coalesced_parts.append(genai_types.Part.from_text(text=combined_text))
                text_accumulator.clear()

            contents.append(genai_types.Content(role="model", parts=coalesced_parts or round_parts))
            fn_response_parts = []
            fallback_user_image_parts: List[Any] = []
            for fc in round_fn_calls:
                if abort_event.is_set():
                    break
                fc_name = getattr(fc, "name", "") or ""
                raw_fc_id = getattr(fc, "id", None)
                if total_executed_tool_calls >= max_tool_calls:
                    res = {
                        "ok": False,
                        "error": f"Tool call budget limit ({max_tool_calls}) reached for this prompt.",
                    }
                else:
                    fc_args = getattr(fc, "args", None) or {}
                    if not isinstance(fc_args, dict):
                        try:
                            fc_args = dict(fc_args)
                        except Exception:
                            fc_args = {}
                    res = _execute_adapter_tool_call(
                        bridge=bridge,
                        tab_id=tab_id,
                        conversation_id=conversation_id,
                        tool_name=fc_name,
                        raw_args=fc_args,
                        abort_event=abort_event,
                        stream_id=stream_id,
                        call_id=raw_fc_id or f"gm_{tool_round}_{len(fn_response_parts)}",
                        workspace_dir=clean_ws,
                        runtime_state=runtime_state,
                        tool_trace=tool_trace,
                        web_search_enabled=search_enabled,
                        agent_enabled=bool(agent_enabled),
                        web_runner=_run_web_search_tool_call,
                    )
                    total_executed_tool_calls += 1
                img_att = res.pop("_image_attachment", None) if isinstance(res, dict) else None
                fr_parts = None
                if isinstance(img_att, dict) and img_att.get("data_base64") and img_att.get("mime_type"):
                    has_image_input = True
                    raw_img_bytes = base64.b64decode(img_att["data_base64"])
                    if is_gen3_or_newer:
                        fr_parts = [
                            genai_types.FunctionResponsePart(
                                inline_data=genai_types.FunctionResponseBlob(
                                    mime_type=img_att["mime_type"],
                                    data=raw_img_bytes,
                                    display_name=Path(str(img_att.get("path") or "image")).name,
                                )
                            )
                        ]
                    else:
                        # Gemini 2.5/2.0 rejects FunctionResponse.parts; attach image in a trailing user Content turn
                        fallback_user_image_parts.append(
                            genai_types.Part.from_bytes(data=raw_img_bytes, mime_type=img_att["mime_type"])
                        )
                fr_kwargs: Dict[str, Any] = {"name": fc_name, "response": res}
                if raw_fc_id:
                    fr_kwargs["id"] = raw_fc_id
                if fr_parts:
                    fr_kwargs["parts"] = fr_parts
                fn_response_parts.append(
                    genai_types.Part(function_response=genai_types.FunctionResponse(**fr_kwargs))
                )

            if not fn_response_parts or abort_event.is_set():
                break
            contents.append(genai_types.Content(role="user", parts=fn_response_parts))
            if fallback_user_image_parts:
                contents.append(
                    genai_types.Content(
                        role="user",
                        parts=[
                            genai_types.Part.from_text(text="Attached workspace image(s) from view_image:"),
                            *fallback_user_image_parts,
                        ],
                    )
                )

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
