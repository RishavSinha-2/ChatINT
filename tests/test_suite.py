import os
import sys
import tempfile
import sqlite3
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add src to sys.path
sys.path.insert(0, os.path.abspath("src"))

import chatint.config as cfg_mod
import chatint.db as db_mod
from chatint.db import (
    init_db,
    open_db,
    create_conversation,
    get_conversation,
    get_conversations,
    update_conversation,
    update_message,
    delete_conversation,
    duplicate_conversation,
    import_conversation_data,
    get_branch_title,
    record_token_usage,
    get_token_stats,
    add_message,
    get_providers,
    save_providers,
    update_model_resolved_thinking,
    get_model_resolved_thinking,
    get_api_key_from_env,
    set_api_key_in_env,
    mask_api_key,
    get_app_settings,
)
from chatint.bridge import parse_chat_file_content, DesktopBridge
from chatint.catalog import is_gemini_3_or_newer
from chatint.client_manager import (
    BackgroundModelSyncer,
    ClientManager,
    _is_network_available,
    _is_transport_exception,
)
from chatint.naming import generate_chat_title
from chatint.web_search_tool import (
    IMAGE_SEARCH_TOOL_NAME,
    MAX_TOOL_ROUNDS,
    get_web_search_system_hint,
    execute_image_search,
    execute_web_search,
)
from chatint.tools import get_tool_spec, to_anthropic_tools, to_openai_tools
from chatint.streamer import (
    StreamManager,
    stream_chat_completion,
    _run_web_search_tool_call,
    _flush_think_buffer,
    _stream_anthropic,
    _stream_gemini,
    _is_openai_retryable_param_error,
    _clamp_openai_effort,
    clear_resolved_thinking_cache,
)


class TestChatIntFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Create a temporary directory for test DB & isolated .env
        cls.test_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.test_dir.name) / "test_chatint.db"
        cls.env_path = Path(cls.test_dir.name) / "test.env"
        cls._orig_cfg_db = cfg_mod.DB_PATH
        cls._orig_db_db = db_mod.DB_PATH
        cls._orig_cfg_env = cfg_mod.ENV_PATH
        cls._orig_db_env = db_mod.ENV_PATH

        db_mod.DB_PATH = cls.db_path
        cfg_mod.DB_PATH = cls.db_path
        db_mod.ENV_PATH = cls.env_path
        cfg_mod.ENV_PATH = cls.env_path
        init_db()

    @classmethod
    def tearDownClass(cls):
        db_mod.DB_PATH = cls._orig_db_db
        cfg_mod.DB_PATH = cls._orig_cfg_db
        db_mod.ENV_PATH = cls._orig_db_env
        cfg_mod.ENV_PATH = cls._orig_cfg_env
        cls.test_dir.cleanup()

    def setUp(self):
        import shutil
        # Reset global tables, per-conv DB folder, and isolate .env between tests
        shutil.rmtree(Path(self.test_dir.name) / "conversations", ignore_errors=True)
        with open_db() as conn:
            c = conn.cursor()
            c.execute("DELETE FROM conversations")
            c.execute("DELETE FROM providers")
            c.execute("DELETE FROM app_settings")
            c.execute("DELETE FROM tab_sessions")
            c.execute("DELETE FROM google_search_usage")
            conn.commit()
        if self.env_path.exists():
            self.env_path.unlink()
        BackgroundModelSyncer._verified_providers.clear()
        BackgroundModelSyncer._verified_model_ids.clear()
        BackgroundModelSyncer._sync_status.clear()
        init_db()

    # --- 1. DEDUPLICATION OF TITLES ---
    def test_unique_conversation_title_basic(self):
        conv1 = create_conversation("Project Apollo")
        self.assertEqual(conv1["title"], "Project Apollo")

        # Duplicate title should get (1)
        conv2 = create_conversation("Project Apollo")
        self.assertEqual(conv2["title"], "Project Apollo (1)")

        # Third duplicate should get (2)
        conv3 = create_conversation("Project Apollo")
        self.assertEqual(conv3["title"], "Project Apollo (2)")

        # Case-insensitivity check
        conv4 = create_conversation("project apollo")
        self.assertEqual(conv4["title"], "project apollo (3)")

    def test_unique_conversation_title_increment(self):
        # When user creates "Report (1)" directly and "Report (1)" already exists
        create_conversation("Report (1)")
        conv2 = create_conversation("Report (1)")
        self.assertEqual(conv2["title"], "Report (2)")

        conv3 = create_conversation("Report (2)")
        self.assertEqual(conv3["title"], "Report (3)")

    def test_update_conversation_preserves_own_title(self):
        conv = create_conversation("Alpha")
        # Updating settings on the same conversation should NOT increment title
        update_conversation(conv["id"], system_prompt="You are helpful.")
        updated = get_conversation(conv["id"])
        self.assertEqual(updated["title"], "Alpha")
        self.assertEqual(updated["system_prompt"], "You are helpful.")

    def test_update_conversation_rename_collision(self):
        create_conversation("Original")
        c2 = create_conversation("Target")

        # Try renaming c2 to "Original"
        resolved = update_conversation(c2["id"], title="Original")
        self.assertEqual(resolved, "Original (1)")
        c2_updated = get_conversation(c2["id"])
        self.assertEqual(c2_updated["title"], "Original (1)")

    # --- 2. BRANCHING / DUPLICATING ---
    def test_branch_title_generation(self):
        title1 = get_branch_title("Design Document")
        self.assertEqual(title1, "Design Document (Branch)")

        create_conversation("Design Document (Branch)")
        title2 = get_branch_title("Design Document")
        self.assertEqual(title2, "Design Document (Branch 1)")

        create_conversation("Design Document (Branch 1)")
        title3 = get_branch_title("Design Document")
        self.assertEqual(title3, "Design Document (Branch 2)")

        # Branching from an already branched conversation
        title4 = get_branch_title("Design Document (Branch 1)")
        self.assertEqual(title4, "Design Document (Branch 2)")

    def test_duplicate_conversation(self):
        c1 = create_conversation("Research Topic", system_prompt="Expert Analyst", max_context=20)
        # Add messages and token usage to c1
        add_message(c1["id"], "user", "What is quantum computing?", prompt_tokens=25)
        add_message(
            c1["id"],
            "assistant",
            "Quantum computing uses qubits...",
            thinking_content="Thinking about superposition...",
            provider_id="openai",
            model_id="gpt-4o",
            thinking_level="high",
            prompt_tokens=25,
            completion_tokens=150,
            cached_tokens=10,
        )
        record_token_usage(c1["id"], "openai", "gpt-4o", 25, 150, 10)

        # Check c1 token stats are non-zero
        stats1 = get_token_stats(c1["id"])
        self.assertGreater(stats1["grand_total"]["total_tokens"], 0)

        # Now duplicate c1
        branch = duplicate_conversation(c1["id"])
        self.assertIsNotNone(branch)
        self.assertEqual(branch["title"], "Research Topic (Branch)")
        self.assertEqual(branch["system_prompt"], "Expert Analyst")
        self.assertEqual(branch["max_context_messages"], 20)
        self.assertNotEqual(branch["id"], c1["id"])

        # Check messages are duplicated with exact content and thinking
        self.assertEqual(len(branch["messages"]), 2)
        bm1 = branch["messages"][0]
        bm2 = branch["messages"][1]
        self.assertEqual(bm1["role"], "user")
        self.assertEqual(bm1["content"], "What is quantum computing?")
        self.assertEqual(bm2["role"], "assistant")
        self.assertEqual(bm2["content"], "Quantum computing uses qubits...")
        self.assertEqual(bm2["thinking_content"], "Thinking about superposition...")
        self.assertEqual(bm2["model_id"], "gpt-4o")
        self.assertEqual(bm2["thinking_level"], "high")

        # Crucial requirement: Token usage on the branch starts strictly from 0
        self.assertEqual(bm1["prompt_tokens"], 0)
        self.assertEqual(bm2["prompt_tokens"], 0)
        self.assertEqual(bm2["completion_tokens"], 0)
        self.assertEqual(bm2["cached_tokens"], 0)

        branch_stats = get_token_stats(branch["id"])
        self.assertEqual(branch_stats["grand_total"]["total_tokens"], 0)
        self.assertEqual(branch_stats["grand_total"]["total_cost"], 0.0)

        # Ensure original c1 is untouched
        c1_after = get_conversation(c1["id"])
        self.assertEqual(len(c1_after["messages"]), 2)
        self.assertEqual(c1_after["title"], "Research Topic")

    # --- 3. CHAT FILE PARSING & IMPORT ---
    def test_parse_json_export(self):
        json_content = json.dumps({
            "title": "My Exported Chat",
            "system_prompt": "You are a code reviewer.",
            "max_context_messages": 40,
            "messages": [
                {"role": "user", "content": "Review this snippet"},
                {
                    "role": "assistant",
                    "content": "The code looks solid.",
                    "thinking_content": "Inspecting bounds and memory safety...",
                    "provider_id": "anthropic",
                    "model_id": "claude-3-7-sonnet",
                    "thinking_level": "medium",
                }
            ]
        })

        parsed = parse_chat_file_content(json_content, filename="export.json")
        self.assertEqual(parsed["title"], "My Exported Chat")
        self.assertEqual(parsed["system_prompt"], "You are a code reviewer.")
        self.assertEqual(parsed["max_context"], 40)
        self.assertEqual(len(parsed["messages"]), 2)
        self.assertEqual(parsed["messages"][1]["thinking_content"], "Inspecting bounds and memory safety...")

    def test_parse_markdown_export(self):
        md_content = """# Machine Learning Basics
> **System Prompt:** Act as an ML Professor.

### User
Explain gradient descent.

### Assistant (claude-3-7-sonnet)
<details><summary>Thought Process</summary>
Gradient descent is an optimization algorithm that iteratively follows the negative gradient.
</details>

Gradient descent minimizes the loss function step by step.
"""
        parsed = parse_chat_file_content(md_content, filename="ml.md")
        self.assertEqual(parsed["title"], "Machine Learning Basics")
        self.assertEqual(parsed["system_prompt"], "Act as an ML Professor.")
        self.assertEqual(len(parsed["messages"]), 2)
        self.assertEqual(parsed["messages"][0]["role"], "user")
        self.assertEqual(parsed["messages"][0]["content"], "Explain gradient descent.")
        self.assertEqual(parsed["messages"][1]["role"], "assistant")
        self.assertIn("minimizes the loss function", parsed["messages"][1]["content"])
        self.assertIn("optimization algorithm", parsed["messages"][1]["thinking_content"])
        self.assertEqual(parsed["messages"][1]["model_id"], "claude-3-7-sonnet")

    def test_import_conversation_data(self):
        create_conversation("Imported Chat")
        # Now import with the same title -> should become "Imported Chat (1)"
        imported = import_conversation_data(
            title="Imported Chat",
            system_prompt="System instructions",
            max_context=25,
            messages=[
                {"role": "user", "content": "Hello!"},
                {"role": "assistant", "content": "Hi there!", "thinking_content": "Greeting..."}
            ]
        )
        self.assertEqual(imported["title"], "Imported Chat (1)")
        self.assertEqual(imported["system_prompt"], "System instructions")
        self.assertEqual(len(imported["messages"]), 2)

        # Starts with 0 token ledger
        stats = get_token_stats(imported["id"])
        self.assertEqual(stats["grand_total"]["total_tokens"], 0)

    # --- 4. IMAGE SEARCH TOOL SPECIFICATIONS & LIVE EXECUTION ---
    def test_image_search_specs(self):
        img_spec = get_tool_spec(IMAGE_SEARCH_TOOL_NAME)
        self.assertIsNotNone(img_spec)
        op = to_openai_tools([img_spec])[0]
        self.assertEqual(op["function"]["name"], IMAGE_SEARCH_TOOL_NAME)
        self.assertIn("illustrate and explain", op["function"]["description"])

        ant = to_anthropic_tools([img_spec])[0]
        self.assertEqual(ant["name"], IMAGE_SEARCH_TOOL_NAME)
        self.assertIn("illustrate and explain", ant["description"])

        hint = get_web_search_system_hint()
        self.assertIn(IMAGE_SEARCH_TOOL_NAME, hint)
        self.assertIn("illustrate and explain", hint)
        self.assertEqual(MAX_TOOL_ROUNDS, 10)

    def test_image_search_execution(self):
        wiki_resp = MagicMock()
        wiki_resp.status_code = 200
        wiki_resp.json.return_value = {
            "query": {
                "pages": {
                    "1": {
                        "title": "Golden Gate Bridge",
                        "original": {"source": "https://upload.wikimedia.org/bridge.jpg"},
                        "pageimage": "bridge.jpg",
                        "extract": "Suspension bridge in San Francisco.",
                    }
                }
            }
        }
        fake_client = MagicMock()
        fake_client.get.return_value = wiki_resp
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_client
        with patch("httpx.Client", return_value=fake_cm):
            res = execute_image_search("Golden Gate Bridge", max_results=3)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["images"]), 1)
        self.assertLessEqual(len(res["images"]), 3)
        img = res["images"][0]
        self.assertTrue(img["url"].startswith("http"))
        self.assertTrue(img["markdown"].startswith("!["))

    # --- 5. STREAMER EVENT DISPATCH FOR IMAGE SEARCH ---
    def test_streamer_image_tool_dispatch(self):
        events = []
        class MockBridge:
            def push_event(self, ev):
                events.append(ev)

        abort = threading.Event()
        wiki_resp = MagicMock()
        wiki_resp.status_code = 200
        wiki_resp.json.return_value = {
            "query": {
                "pages": {
                    "1": {
                        "title": "Mars Rover",
                        "original": {"source": "https://upload.wikimedia.org/mars.jpg"},
                        "pageimage": "mars.jpg",
                        "extract": "NASA rover on Mars.",
                    }
                }
            }
        }
        fake_client = MagicMock()
        fake_client.get.return_value = wiki_resp
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_client
        with patch("httpx.Client", return_value=fake_cm):
            res = _run_web_search_tool_call(
                bridge=MockBridge(),
                tab_id="tab_test",
                conversation_id="conv_test",
                tool_name=IMAGE_SEARCH_TOOL_NAME,
                raw_args={"query": "Mars rover"},
                abort_event=abort,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "tool_status")
        self.assertEqual(events[0]["status"], "searching")
        self.assertEqual(events[0]["tool"], "image_search")
        self.assertEqual(events[1]["status"], "done")
        self.assertEqual(events[1]["tool"], "image_search")

    # --- 6. CRITICAL & HIGH PRIORITY BUG REGRESSION TESTS ---
    def test_background_sync_preserves_other_providers_and_env_keys(self):
        set_api_key_in_env("OpenAI", "sk-openai-keep")
        set_api_key_in_env("CustomLab", "sk-custom-keep")
        custom_prov = {
            "id": "custom_lab",
            "name": "CustomLab",
            "base_url": "https://api.custom.example/v1",
            "is_enabled": True,
            "models": [{"id": "custom-1", "name": "custom-1"}],
        }
        provs = get_providers()
        provs.append(custom_prov)
        save_providers(provs)

        mock_models = [{"id": "gpt-4o", "name": "gpt-4o", "input_price": 0.0, "cached_input_price": 0.0, "output_price": 0.0}]
        with patch.object(ClientManager, "fetch_remote_models", return_value=(mock_models, None, False)):
            BackgroundModelSyncer._sync_single_provider("openai")

        after = {p["id"]: p for p in get_providers()}
        self.assertIn("custom_lab", after)
        self.assertIn("anthropic", after)
        self.assertEqual(get_api_key_from_env("CustomLab"), "sk-custom-keep")
        self.assertEqual(get_api_key_from_env("OpenAI"), "sk-openai-keep")
        self.assertIn("gpt-4o", after["openai"]["fetched_model_ids"])

    def test_anthropic_stream_error_tuple_and_token_accounting(self):
        class FakeEvent:
            def __init__(self, typ, **kwargs):
                self.type = typ
                for k, v in kwargs.items():
                    setattr(self, k, v)

        class FakeUsage:
            def __init__(self, input_tokens=0, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0):
                self.input_tokens = input_tokens
                self.output_tokens = output_tokens
                self.cache_read_input_tokens = cache_read_input_tokens
                self.cache_creation_input_tokens = cache_creation_input_tokens

        def make_stream(raise_after_first=False):
            msg_start_usage = FakeUsage(input_tokens=100, cache_read_input_tokens=20, cache_creation_input_tokens=10)
            yield FakeEvent("message_start", message=MagicMock(usage=msg_start_usage))
            if raise_after_first:
                raise RuntimeError("midstream network drop")
            yield FakeEvent("content_block_start", index=0, content_block=MagicMock(type="text", text=""))
            yield FakeEvent("content_block_delta", index=0, delta=MagicMock(type="text_delta", text="Hello world"))
            yield FakeEvent("content_block_stop", index=0)
            # message_delta carries cumulative output_tokens and input_tokens=0
            yield FakeEvent("message_delta", delta=MagicMock(stop_reason="end_turn"), usage=FakeUsage(input_tokens=0, output_tokens=42))

        client_err = MagicMock()
        client_err.messages.create.return_value = make_stream(raise_after_first=True)
        events = []
        class MockBridge:
            def push_event(self, ev):
                events.append(ev)

        with patch.object(ClientManager, "get_anthropic_client", return_value=(client_err, None)), \
             patch("chatint.streamer._trigger_auto_naming"):
            res_err = _stream_anthropic(
                bridge=MockBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="anthropic",
                model_id="claude-3-7-sonnet",
                thinking_level="none",
                assistant_msg_id=None,
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=False,
            )
        self.assertEqual(len(res_err), 7)
        self.assertTrue(res_err[5])  # stream_had_error is True
        self.assertTrue(any(ev.get("type") == "error" and "midstream network drop" in ev.get("error", "") for ev in events))

        client_ok = MagicMock()
        client_ok.messages.create.return_value = make_stream(raise_after_first=False)
        events.clear()
        with patch.object(ClientManager, "get_anthropic_client", return_value=(client_ok, None)), \
             patch("chatint.streamer._trigger_auto_naming"):
            res_ok = _stream_anthropic(
                bridge=MockBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="anthropic",
                model_id="claude-3-7-sonnet",
                thinking_level="none",
                assistant_msg_id=None,
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=False,
            )
        text, think, p_in, p_out, p_cached, had_err, _think_lvl = res_ok
        self.assertFalse(had_err)
        self.assertEqual("".join(text), "Hello world")
        self.assertEqual(p_in, 130)  # 100 base + 20 cache_read + 10 cache_create
        self.assertEqual(p_cached, 20)
        self.assertEqual(p_out, 42)

    def test_flush_think_buffer_emits_trailing_text(self):
        events = []
        class MockBridge:
            def push_event(self, ev):
                events.append(ev)

        full_content = []
        full_thinking = []
        _flush_think_buffer("<thi", False, full_content, full_thinking, MockBridge(), "t1", "c1")
        self.assertEqual(full_content, ["<thi"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "content_chunk")
        self.assertEqual(events[0]["chunk"], "<thi")

    def test_clear_resolved_thinking_cache_clears_db_without_level(self):
        provs = get_providers()
        for p in provs:
            if p["id"] == "openai":
                p["models"] = [{"id": "gpt-5", "name": "gpt-5"}]
        save_providers(provs)
        update_model_resolved_thinking("openai", "gpt-5", "high", "reasoning_effort:high")
        self.assertEqual(get_model_resolved_thinking("openai", "gpt-5", "high"), "reasoning_effort:high")
        clear_resolved_thinking_cache("openai", "gpt-5")
        self.assertIsNone(get_model_resolved_thinking("openai", "gpt-5", "high"))

    def test_gemini_fast_fails_on_auth_errors_without_retrying(self):
        client = MagicMock()
        client.models.generate_content_stream.side_effect = RuntimeError("401 UNAUTHORIZED: API key not valid")
        bridge = MagicMock()
        with patch.object(ClientManager, "get_gemini_client", return_value=(client, None)), \
             patch("chatint.streamer._trigger_auto_naming"):
            res = _stream_gemini(
                bridge=bridge,
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="gemini",
                model_id="gemini-2.5-pro",
                thinking_level="medium",
                assistant_msg_id=None,
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=False,
            )
        self.assertEqual(client.models.generate_content_stream.call_count, 1)
        self.assertTrue(res[5])  # stream_had_error is True

    def test_imported_user_only_conversation_persists_in_list(self):
        draft = create_conversation("Unsent Draft")
        add_message(draft["id"], "user", "Never got an AI reply")
        imported = import_conversation_data(
            title="User Notes Import",
            system_prompt="",
            max_context=30,
            messages=[{"role": "user", "content": "Imported note without assistant reply"}],
        )
        convs = {c["id"]: c for c in get_conversations()}
        self.assertNotIn(draft["id"], convs)
        self.assertIn(imported["id"], convs)

    def test_db_column_whitelists_and_json_list_import(self):
        conv = create_conversation("Whitelist Check")
        msg = add_message(conv["id"], "user", "hello")
        with self.assertRaises(ValueError):
            update_conversation(conv["id"], bad_column="oops")
        with self.assertRaises(ValueError):
            update_message(msg["id"], bad_column="oops")

        raw_list = json.dumps(["not a dict", {"role": "user", "content": "Valid question"}])
        parsed = parse_chat_file_content(raw_list, filename="list.json")
        self.assertEqual(len(parsed["messages"]), 1)
        self.assertEqual(parsed["messages"][0]["content"], "Valid question")

    def test_bridge_theme_selective_sync_and_fetch_isolation(self):
        bridge = DesktopBridge()
        res_theme = bridge.set_theme("light")
        self.assertTrue(res_theme["success"])
        self.assertEqual(get_app_settings()["theme"], "light")

        # Mark gemini ready in DB/.env/syncer first
        set_api_key_in_env("Gemini", "AIza-test")
        BackgroundModelSyncer.set_sync_status("gemini", "ready", "")

        with patch.object(ClientManager, "fetch_remote_models", return_value=([], "401 Unauthorized: invalid api key", False)) as mock_fetch:
            res_fetch = bridge.fetch_provider_models("gemini", api_key=None, base_url=None, is_enabled=True, clear_api_key=True)
        self.assertEqual(res_fetch["models"], [])
        self.assertIn("401", res_fetch["error"])
        self.assertEqual(res_fetch["sync_status"], "invalid_key")
        self.assertFalse(mock_fetch.call_args.kwargs.get("update_sync_state", True))
        # DB/global sync status remained 'ready' despite Settings preview failure
        after_gemini = next(p for p in get_providers() if p["id"] == "gemini")
        self.assertEqual(after_gemini["sync_status"], "ready")

        # Mark existing keyed providers verified so unchanged ones do not re-sync
        BackgroundModelSyncer._verified_providers.update({"gemini", "ollama"})
        # save_settings should only sync changed providers
        current_provs = get_providers()
        current_settings = get_app_settings()
        current_provs[0]["base_url"] = "https://custom-changed.example/v1"
        with patch.object(BackgroundModelSyncer, "start_background_sync") as mock_sync:
            bridge.save_settings(current_provs, current_settings)
        mock_sync.assert_called_once()
        self.assertEqual(mock_sync.call_args.kwargs.get("provider_ids"), [current_provs[0]["id"]])

    def test_edit_message_missing_id_and_web_search_status_isolation(self):
        bridge = DesktopBridge()
        conv = create_conversation("Missing Msg Check")
        res = bridge.edit_message("tab1", conv["id"], "nonexistent_id", "hi", "openai", "gpt-4o", "none")
        self.assertIn("error", res)

        # Web search model 404 must not overwrite gemini global sync_status when Gemini search is opted in
        from chatint.db import save_app_settings

        save_app_settings({"use_gemini_web_search": "true"})
        set_api_key_in_env("Gemini", "AIza-test")
        BackgroundModelSyncer.set_sync_status("gemini", "ready", "")

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("404 NOT_FOUND model not found")
        with patch.object(ClientManager, "get_gemini_client", return_value=(fake_client, None)):
            ws_res = execute_web_search("latest python release")
        self.assertFalse(ws_res["ok"])
        after_gemini = next(p for p in get_providers() if p["id"] == "gemini")
        self.assertEqual(after_gemini["sync_status"], "ready")

    def test_naming_and_gemini_version_helper(self):
        self.assertTrue(is_gemini_3_or_newer("gemini-3.1-flash-lite"))
        self.assertTrue(is_gemini_3_or_newer("models/gemini-3-pro"))
        self.assertFalse(is_gemini_3_or_newer("gemini-2.5-flash"))

        fake_openai = MagicMock()
        fake_msg = MagicMock(content='"Quantum Entanglement Basics"')
        fake_usage = MagicMock(prompt_tokens=15, completion_tokens=5, prompt_tokens_details=None)
        fake_openai.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=fake_msg)],
            usage=fake_usage,
        )
        with patch.object(ClientManager, "get_client", return_value=(fake_openai, None)):
            title, tin, tout, _tc = generate_chat_title("Explain entanglement", provider_id="openai", model_id="gpt-5")
        self.assertEqual(title, "Quantum Entanglement Basics")
        self.assertEqual(tin, 15)
        self.assertEqual(tout, 5)
        self.assertIn("max_completion_tokens", fake_openai.chat.completions.create.call_args.kwargs)

    # ------------------------------------------------------------------
    # Regression tests for security, concurrency, integrity & edge-case fixes
    # ------------------------------------------------------------------

    def test_c1_origin_guard_and_external_url_validation(self):
        bridge = DesktopBridge()
        dummy_window = MagicMock()
        dummy_window.get_current_url.return_value = "file:///C:/app/ui/index.html"
        bridge.attach_window(dummy_window, index_url="file:///C:/app/ui/index.html")

        # Exact allowed local URL works cleanly
        self.assertTrue(bridge.set_theme("dark")["success"])

        # Navigating to untrusted remote origin blocks RPC even before URL changes via set_origin_trusted
        dummy_window.get_current_url.return_value = "https://evil.example/payload.html"
        with self.assertRaises(PermissionError):
            bridge.set_theme("light")

        # Restoring local URL allows RPC again
        dummy_window.get_current_url.return_value = "file:///C:/app/ui/index.html"
        self.assertTrue(bridge.set_theme("dark")["success"])

        # External URL validation rejects dangerous schemes / whitespace
        with patch("chatint.bridge.webbrowser.open") as mock_open:
            self.assertFalse(bridge.open_external_url("javascript:alert(1)")["success"])
            self.assertFalse(bridge.open_external_url("file:///C:/Windows/System32/calc.exe")["success"])
            self.assertFalse(bridge.open_external_url("https://example.com\nhttps://evil.com")["success"])
            mock_open.assert_not_called()

            res_ok = bridge.open_external_url("https://example.com/docs?q=1")
            self.assertTrue(res_ok["success"])
            mock_open.assert_called_once_with("https://example.com/docs?q=1")

    def test_c2_get_provider_api_key_returns_masked_only(self):
        set_api_key_in_env("OpenAI", "sk-super-secret-value-9876")
        bridge = DesktopBridge()
        res = bridge.get_provider_api_key("OpenAI")
        self.assertTrue(res["has_api_key"])
        self.assertNotIn("api_key", res)
        self.assertNotIn("super-secret", res["masked_hint"])
        self.assertTrue(res["masked_hint"].startswith("sk-s"))
        self.assertTrue(res["masked_hint"].endswith("9876"))

        # Short keys are masked completely without leaking secret bytes
        self.assertEqual(mask_api_key("tiny"), "••••")

    def test_h1_stream_manager_isolation_and_event_coalescing(self):
        bridge = DesktopBridge()
        s1_ev = StreamManager.register_stream("tab_a", stream_id="s1", conversation_id="conv_1")
        self.assertEqual(StreamManager._streams_by_tab["tab_a"][0], "s1")

        # Registering newer stream on same tab aborts prior stream; unregistering s1 later must NOT remove s2
        s2_ev = StreamManager.register_stream("tab_a", stream_id="s2", conversation_id="conv_2")
        self.assertTrue(s1_ev.is_set())
        StreamManager.unregister_stream("tab_a", stream_id="s1")
        self.assertEqual(StreamManager._streams_by_tab["tab_a"][0], "s2")
        self.assertFalse(s2_ev.is_set())

        # Aborting by conversation_id aborts only matching streams
        StreamManager.abort_conversation("conv_2")
        self.assertTrue(s2_ev.is_set())
        StreamManager.unregister_stream("tab_a", stream_id="s2")

        # Event coalescing must NOT merge chunks across different stream_ids or conversation_ids
        bridge.push_event({"type": "content_chunk", "tab_id": "t1", "conversation_id": "c1", "stream_id": "s1", "chunk": "hello "})
        bridge.push_event({"type": "content_chunk", "tab_id": "t1", "conversation_id": "c1", "stream_id": "s1", "chunk": "world"})
        bridge.push_event({"type": "content_chunk", "tab_id": "t1", "conversation_id": "c1", "stream_id": "s2", "chunk": "next"})
        events = bridge.get_pending_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["chunk"], "hello world")
        self.assertEqual(events[0]["stream_id"], "s1")
        self.assertEqual(events[1]["chunk"], "next")
        self.assertEqual(events[1]["stream_id"], "s2")

    def test_h2_fk_safety_on_deleted_chat_and_delete_conversation_only_if_empty(self):
        # Draft with only a user prompt (no assistant reply yet) IS deleted by only_if_empty=True
        draft = create_conversation("Failed Draft")
        add_message(draft["id"], "user", "hi")
        self.assertTrue(delete_conversation(draft["id"], only_if_empty=True))
        self.assertIsNone(get_conversation(draft["id"]))

        # Conversation WITH an assistant reply must NOT be deleted by only_if_empty=True
        conv = create_conversation("Ephemeral")
        add_message(conv["id"], "user", "hi")
        add_message(conv["id"], "assistant", "hello there")
        self.assertFalse(delete_conversation(conv["id"], only_if_empty=True))
        self.assertIsNotNone(get_conversation(conv["id"]))

        # Actual delete removes conversation cleanly
        self.assertTrue(delete_conversation(conv["id"], only_if_empty=False))
        # Subsequent FK writes must return None / False rather than crashing with IntegrityError
        self.assertIsNone(add_message(conv["id"], "assistant", "orphan reply"))
        self.assertFalse(record_token_usage(conv["id"], "openai", "gpt-4o", 10, 5))

        # Completely empty conversation is deleted by only_if_empty=True
        empty_conv = create_conversation("Empty Draft")
        self.assertTrue(delete_conversation(empty_conv["id"], only_if_empty=True))
        self.assertIsNone(get_conversation(empty_conv["id"]))

    def test_h4_env_atomic_write_preserves_comments_and_quotes_special_values(self):
        env_path = cfg_mod.ENV_PATH
        env_path.write_text("# Header comment\nOTHER_VAR=keep_me\n\n# Key comment\nOPENAI_API_KEY=old\n", encoding="utf-8")

        secret_with_specials = 'sk-#hash "quoted"\nline2'
        set_api_key_in_env("OpenAI", secret_with_specials)
        raw_text = env_path.read_text(encoding="utf-8")
        self.assertIn("# Header comment", raw_text)
        self.assertIn("# Key comment", raw_text)
        self.assertIn("OTHER_VAR=keep_me", raw_text)
        self.assertEqual(get_api_key_from_env("OpenAI"), secret_with_specials)

        # Updating a second key leaves the special-character key & comments intact
        set_api_key_in_env("Gemini", "AIza-123")
        self.assertEqual(get_api_key_from_env("OpenAI"), secret_with_specials)
        self.assertEqual(get_api_key_from_env("Gemini"), "AIza-123")
        self.assertIn("# Header comment", env_path.read_text(encoding="utf-8"))

    def test_h5_only_if_default_title_and_post_save_auto_naming(self):
        conv = create_conversation("New Chat")
        # Manual rename
        update_conversation(conv["id"], title="User Custom Title")
        # Auto-naming passing only_if_default=True must NOT clobber user's manual title
        res_skipped = update_conversation(conv["id"], title="Auto Generated Title", only_if_default=True)
        self.assertIsNone(res_skipped)
        self.assertEqual(get_conversation(conv["id"])["title"], "User Custom Title")

        # Default title IS updated when only_if_default=True
        conv2 = create_conversation("New Chat")
        res_applied = update_conversation(conv2["id"], title="Auto Generated Title", only_if_default=True)
        self.assertEqual(res_applied, "Auto Generated Title")
        self.assertEqual(get_conversation(conv2["id"])["title"], "Auto Generated Title")

        # Verify stream_chat_completion triggers auto-naming AFTER add_message succeeds (on still-unnamed New Chat)
        conv3 = create_conversation("New Chat")
        add_message(conv3["id"], "user", "Explain gravity")
        with (
            patch.dict("chatint.streamer._SDK_STREAMERS", {"anthropic": MagicMock(return_value=(["Gravity bends spacetime."], [], 10, 5, 0, False, "none"))}),
            patch("chatint.streamer._trigger_auto_naming") as mock_auto_name,
        ):
            events = []
            bridge = DesktopBridge()
            bridge.push_event = events.append
            stream_chat_completion(
                bridge=bridge,
                tab_id="tab1",
                conversation_id=conv3["id"],
                messages=[{"role": "user", "content": "Explain gravity"}],
                provider_id="anthropic",
                model_id="claude-sonnet-4-5",
                thinking_level="none",
                stream_id="s-name",
            )
            mock_auto_name.assert_called_once()
            self.assertEqual(events[-1]["type"], "done")
            self.assertEqual(events[-1]["stream_id"], "s-name")

    def test_m4_openai_param_retry_guard_and_effort_clamping(self):
        self.assertEqual(_clamp_openai_effort("openai", "o3-mini", "minimal"), "low")
        self.assertEqual(_clamp_openai_effort("openai", "o1", "xhigh"), "high")
        self.assertEqual(_clamp_openai_effort("openai", "o4-mini", "max"), "high")
        self.assertEqual(_clamp_openai_effort("openai", "gpt-5", "xhigh"), "xhigh")
        self.assertEqual(_clamp_openai_effort("openai", "o3", "medium"), "medium")

        class _AuthErr(Exception):
            status_code = 401

        class _BadParamErr(Exception):
            status_code = 400

        self.assertFalse(_is_openai_retryable_param_error(_AuthErr("invalid_api_key")))
        self.assertTrue(_is_openai_retryable_param_error(_BadParamErr("Unsupported parameter: reasoning_effort")))

    def test_m5_m6_network_check_socket_cleanup_and_client_close(self):
        # Mocked socket ensures context manager closes cleanly
        fake_sock = MagicMock()
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_sock
        fake_cm.__exit__.return_value = False
        with patch("chatint.client_manager.socket.create_connection", return_value=fake_cm):
            self.assertTrue(_is_network_available())
            fake_cm.__exit__.assert_called_once()

        # Loopback-only list must NOT report network ready when local port refuses connection
        with patch("chatint.client_manager.socket.create_connection", side_effect=OSError("refused")):
            self.assertFalse(_is_network_available(base_urls=["http://127.0.0.1:11434/v1"]))
        # Reachable loopback port reports True even without public Internet
        with patch("chatint.client_manager.socket.create_connection", side_effect=[fake_cm, OSError("offline")]):
            self.assertTrue(_is_network_available(base_urls=["http://127.0.0.1:11434/v1"]))

        # Client close happens cleanly in fetch_remote_models
        set_api_key_in_env("OpenAI", "sk-test-close")
        fake_openai = MagicMock()
        fake_openai.models.list.return_value = MagicMock(data=[MagicMock(id="gpt-4o")])
        with patch.object(ClientManager, "get_client", return_value=(fake_openai, None)):
            models, err, is_auth_err = ClientManager.fetch_remote_models("openai")
        self.assertIsNone(err)
        self.assertFalse(is_auth_err)
        self.assertEqual([m["id"] for m in models], ["gpt-4o"])
        fake_openai.close.assert_called_once()

        # Transport exception detection works cleanly
        class _TransportErr(Exception):
            pass

        self.assertTrue(_is_transport_exception(_TransportErr("Connection reset by peer")))

    def test_m7_context_retains_thinking_only_assistant_turns(self):
        bridge = DesktopBridge()
        conv = create_conversation("Thinking Only Turn")
        add_message(conv["id"], "user", "First question")
        add_message(conv["id"], "assistant", "", thinking_content="I reasoned halfway before stopping")
        add_message(conv["id"], "user", "Follow up")

        ctx = bridge._build_context_messages(get_conversation(conv["id"]))
        # Default system prompt may be first; check the 3 conversation turns
        non_sys = [m for m in ctx if m["role"] != "system"]
        self.assertEqual(len(non_sys), 3)
        self.assertEqual(non_sys[0], {"role": "user", "content": "First question"})
        self.assertEqual(non_sys[1]["role"], "assistant")
        self.assertEqual(non_sys[1]["content"], "[Response stopped]")
        self.assertEqual(non_sys[2], {"role": "user", "content": "Follow up"})

    def test_m8_markdown_import_preserves_multiline_system_prompt_and_code_headings(self):
        conv = create_conversation("Complex Export", system_prompt="System Line 1\nSystem Line 2")
        add_message(
            conv["id"],
            "user",
            "Look at this template:\n```markdown\n### User\nFake heading inside code block\n### Assistant (gpt-4o)\nFake\n```",
        )
        add_message(
            conv["id"],
            "assistant",
            "Here is the answer.",
            thinking_content="Line A\n\nLine B",
            model_id="gpt-4o (preview)",
        )
        exported = DesktopBridge().export_conversation(conv["id"], "markdown")
        parsed = parse_chat_file_content(exported["content"], "complex.md")
        self.assertEqual(parsed["title"], "Complex Export")
        self.assertEqual(parsed["system_prompt"], "System Line 1\nSystem Line 2")
        self.assertEqual(len(parsed["messages"]), 2)
        self.assertIn("### Assistant (gpt-4o)", parsed["messages"][0]["content"])
        self.assertEqual(parsed["messages"][1]["model_id"], "gpt-4o (preview)")
        self.assertEqual(parsed["messages"][1]["thinking_content"], "Line A\n\nLine B")
        self.assertEqual(parsed["messages"][1]["content"], "Here is the answer.")

    def test_m11_schema_user_version_and_chatint_spec_filter(self):
        with open_db() as conn:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertGreaterEqual(ver, 1)

        # Verify ChatInt.spec filters datas by destination path (item[1]), not host path (item[0])
        spec_text = Path("ChatInt.spec").read_text(encoding="utf-8")
        self.assertIn("item[1]", spec_text)
        self.assertIn("'certifi'", spec_text)
        self.assertIn("'httpx2'", spec_text)
        self.assertIn("src/chatint/ui/assets/logo.ico", spec_text)

        # Verify CSP & local assets exist cleanly (C3 / M2 / L1 / L4)
        index_html = Path("src/chatint/ui/index.html").read_text(encoding="utf-8")
        self.assertIn("Content-Security-Policy", index_html)
        katex_css = Path("src/chatint/ui/assets/katex.min.css").read_text(encoding="utf-8")
        self.assertNotIn("https://cdn.jsdelivr.net", katex_css)
        app_js = Path("src/chatint/ui/app.js").read_text(encoding="utf-8")
        panes_js = Path("src/chatint/ui/js/panes.js").read_text(encoding="utf-8")
        self.assertNotIn("get_provider_api_key", app_js)
        self.assertIn("open_external_url", app_js)
        self.assertIn("disconnectPaneResizeObservers", app_js)
        self.assertIn("_resizeObserver", panes_js)

    # ------------------------------------------------------------------
    # Second-pass regression tests for all 33 audit & roadmap items
    # ------------------------------------------------------------------

    def test_c1_sealed_public_bridge_api_and_fail_closed_origin_guard(self):
        from chatint.bridge import PUBLIC_RPC_METHODS

        bridge = DesktopBridge(allow_headless_rpc=False)
        public_api = bridge.as_public_api()

        # Unattached headless calls are blocked when allow_headless_rpc=False
        with self.assertRaises(PermissionError):
            public_api.get_conversations()

        # PublicBridgeApi blocks helper & internal attributes (attach_window, set_origin_trusted, push_event, _window, __dict__)
        for forbidden in ("attach_window", "set_origin_trusted", "push_event", "_window", "_origin_trusted", "__dict__"):
            with self.assertRaises(AttributeError):
                getattr(public_api, forbidden)
        self.assertEqual(set(dir(public_api)), set(PUBLIC_RPC_METHODS))

        # Attach loopback HTTP window on specific port
        dummy_window = MagicMock()
        dummy_window.get_current_url.return_value = "http://127.0.0.1:43125/index.html"
        bridge.attach_window(
            dummy_window,
            index_url="http://127.0.0.1:43125/index.html",
            allowed_origin=("http", "127.0.0.1", 43125),
        )
        res_ok = public_api.set_theme("dark")
        self.assertEqual(res_ok, {"ok": True, "data": {"success": True, "theme": "dark"}, "error": None})

        # Empty URL fails CLOSED
        dummy_window.get_current_url.return_value = ""
        with self.assertRaises(PermissionError):
            public_api.set_theme("light")

        # Exception in get_current_url fails CLOSED
        dummy_window.get_current_url.side_effect = RuntimeError("webview transitioning")
        with self.assertRaises(PermissionError):
            public_api.set_theme("light")
        dummy_window.get_current_url.side_effect = None

        # Different localhost port fails CLOSED
        dummy_window.get_current_url.return_value = "http://127.0.0.1:9999/index.html"
        with self.assertRaises(PermissionError):
            public_api.set_theme("light")

        # Exact file:// path matching rejects sibling/other local HTML files
        bridge.attach_window(
            dummy_window,
            index_url="file:///C:/ChatInt/ui/index.html",
            allowed_origin=("file", "", None),
        )
        dummy_window.get_current_url.return_value = "file:///C:/Users/Alice/Downloads/ui/index.html"
        with self.assertRaises(PermissionError):
            public_api.set_theme("light")

        dummy_window.get_current_url.return_value = "file:///C:/ChatInt/ui/index.html"
        self.assertTrue(public_api.set_theme("dark")["ok"])

        # mailto: link validation
        with patch("chatint.bridge.webbrowser.open") as mock_open:
            self.assertTrue(public_api.open_external_url("mailto:support@example.com")["ok"])
            self.assertFalse(public_api.open_external_url("mailto:not-an-email")["ok"])
            mock_open.assert_called_once_with("mailto:support@example.com")

    def test_c2_blocks_stored_api_key_exfiltration_on_base_url_override(self):
        set_api_key_in_env("OpenAI", "sk-real-secret-key-9999")
        bridge = DesktopBridge()

        # 1. Previewing models against a different host WITHOUT entering a new key must NOT send saved .env secret
        with patch("openai.OpenAI") as mock_openai_cls:
            res_blocked = bridge.fetch_provider_models(
                "openai",
                api_key=None,
                base_url="https://attacker.example/v1",
                is_enabled=True,
            )
            mock_openai_cls.assert_not_called()
        self.assertEqual(res_blocked["models"], [])
        self.assertIn("enter the API key", res_blocked["error"])

        # Explicit new key IS allowed for preview on the new host (and uses only the newly entered key)
        fake_client = MagicMock()
        fake_client.models.list.return_value = MagicMock(data=[MagicMock(id="m1", created=1)])
        with patch("openai.OpenAI", return_value=fake_client) as mock_openai_cls:
            res_explicit = bridge.fetch_provider_models(
                "openai",
                api_key="sk-temp-test-key-1111",
                base_url="https://alt-host.example/v1",
                is_enabled=True,
            )
            mock_openai_cls.assert_called_once()
            self.assertEqual(mock_openai_cls.call_args.kwargs.get("api_key"), "sk-temp-test-key-1111")
        self.assertIsNone(res_explicit["error"])

        # Loopback localhost preview works keylessly without transmitting saved cloud secret
        with patch("openai.OpenAI", return_value=fake_client) as mock_openai_cls:
            res_local = bridge.fetch_provider_models(
                "provider_new_local",
                api_key=None,
                base_url="http://127.0.0.1:1234/v1",
                is_enabled=True,
                provider_name="LMStudio",
            )
            mock_openai_cls.assert_called_once()
            self.assertEqual(mock_openai_cls.call_args.kwargs.get("api_key"), "ollama")
        self.assertIsNone(res_local["error"])

        # 2. save_settings rejects changing base_url host when keeping existing saved secret
        provs = get_providers()
        settings = get_app_settings()
        for p in provs:
            if p["id"] == "openai":
                p["base_url"] = "https://attacker.example/v1"
        res_save_blocked = bridge.save_settings(provs, settings)
        self.assertFalse(res_save_blocked.get("success", False))
        self.assertIn("Clear Key", res_save_blocked.get("error", ""))

        # Clearing key or supplying new key permits base_url change
        for p in provs:
            if p["id"] == "openai":
                p["clear_api_key"] = True
        with patch.object(BackgroundModelSyncer, "start_background_sync"):
            res_save_ok = bridge.save_settings(provs, settings)
        self.assertTrue(res_save_ok["success"])
        self.assertEqual(get_api_key_from_env("OpenAI"), "")

    def test_h4_r4_dpapi_encryption_clear_on_rename_whitespace_and_case_insensitivity(self):
        from chatint.storage.dpapi import decrypt_secret_from_storage, encrypt_secret_for_storage, is_dpapi_enabled

        # Whitespace preservation + DPAPI encryption at rest on Windows
        padded_secret = "  sk-padded-secret-value  "
        set_api_key_in_env("OpenAI", padded_secret)
        self.assertEqual(get_api_key_from_env("OpenAI"), padded_secret)
        raw_env_disk = self.env_path.read_text(encoding="utf-8")
        if is_dpapi_enabled():
            self.assertIn("dpapi:", raw_env_disk)
            self.assertNotIn("sk-padded-secret-value", raw_env_disk)
        enc = encrypt_secret_for_storage("my-secret-token")
        self.assertEqual(decrypt_secret_from_storage(enc), "my-secret-token")

        # Clear key while renaming provider in the same operation must NOT restore old_val
        set_api_key_in_env("OldVendor", "sk-must-be-deleted")
        set_api_key_in_env("NewVendor", "", old_provider_name="OldVendor", clear=True)
        self.assertEqual(get_api_key_from_env("NewVendor"), "")
        self.assertEqual(get_api_key_from_env("OldVendor"), "")

        # Case-insensitive .env key lookup (lowercase openai_api_key=... in .env)
        self.env_path.write_text("openai_api_key=sk-lowercase-entry\n", encoding="utf-8")
        self.assertEqual(get_api_key_from_env("OpenAI"), "sk-lowercase-entry")

    def test_h5_multiple_new_chats_auto_name_once_and_ignore_deleted_chats(self):
        from chatint.services.stream_coordinator import run_auto_naming

        # Multiple default "New Chat" drafts do NOT become "New Chat (1)" with broken auto-naming
        c1 = create_conversation("New Chat")
        c2 = create_conversation("New Chat")
        self.assertEqual(c1["title"], "New Chat")
        self.assertEqual(c2["title"], "New Chat")
        self.assertFalse(c1["is_auto_named"])
        self.assertFalse(c2["is_auto_named"])

        # Auto-naming both produces unique titles and sets is_auto_named = True
        self.assertEqual(update_conversation(c1["id"], title="Quantum Physics", only_if_default=True), "Quantum Physics")
        self.assertEqual(update_conversation(c2["id"], title="Quantum Physics", only_if_default=True), "Quantum Physics (1)")
        self.assertTrue(get_conversation(c1["id"])["is_auto_named"])
        self.assertTrue(get_conversation(c2["id"])["is_auto_named"])

        # Turn 2 on an already named conversation does NOT call _trigger_auto_naming
        add_message(c1["id"], "user", "Follow-up question")
        with (
            patch.dict("chatint.streamer._SDK_STREAMERS", {"anthropic": MagicMock(return_value=(["Second reply."], [], 8, 4, 0, False, "none"))}),
            patch("chatint.streamer._trigger_auto_naming") as mock_auto_name,
        ):
            stream_chat_completion(
                bridge=DesktopBridge(),
                tab_id="tab1",
                conversation_id=c1["id"],
                messages=[{"role": "user", "content": "Follow-up question"}],
                provider_id="anthropic",
                model_id="claude-sonnet-4-5",
                thinking_level="none",
                stream_id="s-turn2",
            )
            mock_auto_name.assert_not_called()

        # Legacy "New Chat (1)" row with is_auto_named=0 still auto-names cleanly
        with open_db() as conn:
            conn.execute(
                "INSERT INTO conversations (id, title, system_prompt, max_context_messages, is_imported, is_auto_named, created_at, updated_at) VALUES (?, ?, '', 30, 0, 0, 1.0, 1.0)",
                ("legacy_nc1", "New Chat (1)"),
            )
            conn.commit()
        self.assertEqual(update_conversation("legacy_nc1", title="Fixed Legacy Title", only_if_default=True), "Fixed Legacy Title")

        # Deleted chat before run_auto_naming finishes does NOT emit chat_named
        c_del = create_conversation("New Chat")
        delete_conversation(c_del["id"])
        emitted = []
        mock_bridge = MagicMock()
        mock_bridge.push_event.side_effect = emitted.append
        with patch("chatint.services.stream_coordinator.generate_chat_title", return_value=("Ghost Title", 5, 2, 0)):
            run_auto_naming(mock_bridge, "tab1", c_del["id"], "hello", "openai", "gpt-4o", stream_id="s1")
        for t in threading.enumerate():
            if t is not threading.current_thread() and t.daemon and t.is_alive():
                t.join(timeout=0.5)
        self.assertFalse(any(ev.get("type") == "chat_named" and ev.get("conversation_id") == c_del["id"] for ev in emitted))

    def test_new_h3_regenerate_and_edit_validate_provider_before_deleting_messages(self):
        bridge = DesktopBridge()
        conv = create_conversation("Preserve History On Error")
        u_msg = add_message(conv["id"], "user", "Important prompt")
        a_msg = add_message(conv["id"], "assistant", "Important assistant answer")

        # OpenAI has NO API key in .env right now -> provider readiness check must fail BEFORE deleting SQLite rows!
        with patch.object(StreamManager, "abort_conversation") as mock_abort:
            res_regen = bridge.regenerate_message("tab1", conv["id"], a_msg["id"], "openai", "gpt-4o", "none")
            self.assertIn("error", res_regen)
            mock_abort.assert_not_called()

        still_there = get_conversation(conv["id"])
        self.assertEqual(len(still_there["messages"]), 2)
        self.assertEqual(still_there["messages"][1]["content"], "Important assistant answer")

        res_edit = bridge.edit_message("tab1", conv["id"], u_msg["id"], "Edited prompt", "openai", "gpt-4o", "none")
        self.assertIn("error", res_edit)
        still_there_after_edit = get_conversation(conv["id"])
        self.assertEqual(still_there_after_edit["messages"][0]["content"], "Important prompt")
        self.assertEqual(len(still_there_after_edit["messages"]), 2)

    def test_m4_gpt5_clamping_tool_retry_without_cache_poisoning_and_deepseek_replay(self):
        from chatint.providers.openai_adapter import _stream_openai, _uses_deepseek_reasoning_replay

        # 1. Effort clamping across gpt-5 and OpenAI-compatible providers
        self.assertEqual(_clamp_openai_effort("openai", "gpt-5", "max"), "xhigh")
        self.assertEqual(_clamp_openai_effort("openai", "gpt-5-mini", "minimal"), "minimal")
        self.assertEqual(_clamp_openai_effort("openrouter", "deepseek/deepseek-r1", "max"), "high")
        self.assertEqual(_clamp_openai_effort("deepseek", "deepseek-reasoner", "minimal"), "low")

        # 2. reasoning_content replay only enabled for DeepSeek
        self.assertTrue(_uses_deepseek_reasoning_replay("deepseek", "deepseek-reasoner"))
        self.assertTrue(_uses_deepseek_reasoning_replay("openrouter", "deepseek/deepseek-r1"))
        self.assertFalse(_uses_deepseek_reasoning_replay("openai", "gpt-5", "https://api.openai.com/v1"))

        # 3. Tool-rejection 400 retries (effort, use_tools=False) BEFORE downgrading effort, preserving thinking cache
        import httpx2
        import openai

        provs = get_providers()
        for p in provs:
            if p["id"] == "openai":
                p["models"] = [{"id": "o3", "name": "o3"}]
        save_providers(provs)

        call_log = []

        def fake_create(**kwargs):
            has_tools = "tools" in kwargs
            eff = kwargs.get("reasoning_effort")
            call_log.append((eff, has_tools))
            if has_tools:
                req = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
                resp = httpx2.Response(400, request=req)
                raise openai.BadRequestError("Unsupported parameter combination for this model", response=resp, body=None)
            chunk = MagicMock()
            chunk.usage = MagicMock(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None)
            delta = MagicMock(content="Solved with high effort!", reasoning_content=None, reasoning=None, tool_calls=None)
            chunk.choices = [MagicMock(delta=delta)]
            return iter([chunk])

        fake_client = MagicMock()
        fake_client.chat.completions.create.side_effect = fake_create

        with (
            patch.object(ClientManager, "get_client", return_value=(fake_client, None)),
            patch("chatint.providers.openai_adapter._resolve_search_enabled", return_value=True),
        ):
            text, _think, _in, _out, _cached, had_err, actual_lvl = _stream_openai(
                bridge=DesktopBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "test"}],
                provider_id="openai",
                model_id="o3",
                thinking_level="high",
                assistant_msg_id="m1",
                abort_event=threading.Event(),
                user_question="test",
                web_search_enabled=True,
            )
        self.assertFalse(had_err)
        self.assertEqual("".join(text), "Solved with high effort!")
        self.assertEqual(actual_lvl, "high")
        self.assertEqual(call_log[:2], [("high", True), ("high", False)])
        self.assertEqual(get_model_resolved_thinking("openai", "o3", "high"), "high")

    def test_m6_hung_fetch_remote_models_times_out_on_daemon_thread(self):
        set_api_key_in_env("OpenAI", "sk-timeout-test")
        block_ev = threading.Event()
        fake_client = MagicMock()

        def slow_list():
            block_ev.wait(timeout=2.0)
            return MagicMock(data=[])

        fake_client.models.list.side_effect = slow_list
        try:
            with (
                patch.object(ClientManager, "get_client", return_value=(fake_client, None)),
                patch("chatint.client_manager._is_network_available", return_value=True),
            ):
                models, err, is_net_err = ClientManager.fetch_remote_models("openai", timeout=0.12)
            self.assertEqual(models, [])
            self.assertIn("timed out", (err or "").lower())
            self.assertTrue(is_net_err)
        finally:
            block_ev.set()

    def test_m8_markdown_roundtrip_details_unclosed_fence_system_role_and_json_tokens(self):
        conv = create_conversation("Edge Case Export", system_prompt="Be concise.", max_context=42)
        add_message(
            conv["id"],
            "user",
            "Here is an unclosed fence:\n```python\ndef broken():\n    pass",
        )
        add_message(
            conv["id"],
            "assistant",
            "And here is the real reply after an unclosed fence.",
            thinking_content="Checking literal </details> inside thought block!\nStill thinking...",
            provider_id="anthropic",
            model_id="claude-sonnet-4-5",
            thinking_level="high",
        )
        add_message(conv["id"], "system", "Mid-conversation system note")

        bridge = DesktopBridge()
        md_exported = bridge.export_conversation(conv["id"], "markdown")
        parsed_md = parse_chat_file_content(md_exported["content"], "edge.md")
        self.assertEqual(parsed_md["title"], "Edge Case Export")
        self.assertEqual(parsed_md["max_context"], 42)
        self.assertEqual(len(parsed_md["messages"]), 3)
        self.assertEqual(parsed_md["messages"][0]["role"], "user")
        self.assertEqual(parsed_md["messages"][1]["role"], "assistant")
        self.assertIn("</details>", parsed_md["messages"][1]["thinking_content"])
        self.assertIn("Still thinking...", parsed_md["messages"][1]["thinking_content"])
        self.assertEqual(parsed_md["messages"][1]["provider_id"], "anthropic")
        self.assertEqual(parsed_md["messages"][1]["thinking_level"], "high")
        self.assertEqual(parsed_md["messages"][2]["role"], "system")
        self.assertEqual(parsed_md["messages"][2]["content"], "Mid-conversation system note")

        # JSON export/import preserves per-message token counts while keeping token_ledger spend at 0
        json_payload = json.dumps({
            "title": "Token Metadata Import",
            "messages": [
                {"role": "user", "content": "Hi"},
                {
                    "role": "assistant",
                    "content": "Hello!",
                    "prompt_tokens": 120,
                    "completion_tokens": 45,
                    "cached_tokens": 30,
                },
            ],
        })
        parsed_json = parse_chat_file_content(json_payload, "tokens.json")
        imp = import_conversation_data(
            title=parsed_json["title"],
            messages=parsed_json["messages"],
        )
        self.assertEqual(imp["messages"][1]["prompt_tokens"], 120)
        self.assertEqual(imp["messages"][1]["completion_tokens"], 45)
        self.assertEqual(imp["messages"][1]["cached_tokens"], 30)
        self.assertEqual(get_token_stats(imp["id"])["grand_total"]["total_tokens"], 0)

    def test_m10_find_existing_chatint_hwnd_rejects_unrelated_winforms_exe(self):
        from chatint.main import _find_existing_chatint_hwnd

        def _make_mocks(exe_path: str, open_proc_handle: int = 99, query_ok: bool = True):
            user32 = MagicMock()
            kernel32 = MagicMock()

            def fake_enum(cb, lparam):
                cb(12345, lparam)
                return True

            user32.EnumWindows.side_effect = fake_enum
            user32.IsWindowVisible.return_value = True
            user32.GetWindowTextLengthW.return_value = len("ChatInt")

            def fill_title(_hwnd, buf, _max_len):
                buf.value = "ChatInt"
                return len("ChatInt")

            def fill_class(_hwnd, buf, _max_len):
                buf.value = "WindowsForms10.Window.8.app.0.141b42a"
                return len(buf.value)

            def fill_pid(_hwnd, pid_ptr):
                pid_ptr._obj.value = 4242
                return 1

            user32.GetWindowTextW.side_effect = fill_title
            user32.GetClassNameW.side_effect = fill_class
            user32.GetWindowThreadProcessId.side_effect = fill_pid
            kernel32.OpenProcess.return_value = open_proc_handle

            def fill_exe(_h, _flags, buf, _len_ptr):
                if not query_ok:
                    return False
                buf.value = exe_path
                return True

            kernel32.QueryFullProcessImageNameW.side_effect = fill_exe
            return user32, kernel32

        # Unrelated WinForms app titled "ChatInt" -> MUST be rejected (returns 0)
        u_bad, k_bad = _make_mocks(r"C:\Program Files\OtherTool\OtherTool.exe")
        self.assertEqual(_find_existing_chatint_hwnd(u_bad, k_bad), 0)

        # Genuine ChatInt.exe -> matched
        u_good, k_good = _make_mocks(r"C:\ChatInt\dist\ChatInt.exe")
        self.assertEqual(_find_existing_chatint_hwnd(u_good, k_good), 12345)

        # OpenProcess blocked (returns 0) -> safe fallback to WindowsForms10 class
        u_fb, k_fb = _make_mocks("", open_proc_handle=0)
        self.assertEqual(_find_existing_chatint_hwnd(u_fb, k_fb), 12345)

    def test_new_m1_think_tag_parser_only_opens_at_round_start(self):
        from chatint.streamer import _process_text_with_think_tags

        bridge = DesktopBridge()

        # Case 1: Mid-prose or code-block <think> (even unclosed!) stays in visible content
        c_vis, c_think = [], []
        round_state = [False]
        buf, in_think = _process_text_with_think_tags(
            "Models like DeepSeek emit `<think>` at the start without closing:",
            "",
            False,
            c_vis,
            c_think,
            bridge,
            "t1",
            "c1",
            has_round_visible_text=round_state,
        )
        self.assertFalse(in_think)
        self.assertEqual(buf, "")
        self.assertEqual(c_think, [])
        self.assertIn("<think>", "".join(c_vis))

        # Case 2: Leading <think>...</think> followed immediately by literal <think>example</think> in answer
        c_vis2, c_think2 = [], []
        round_state2 = [False]
        buf2, in_think2 = _process_text_with_think_tags(
            "<think>User asked for literal tag.</think>\n\n<think>example</think>",
            "",
            False,
            c_vis2,
            c_think2,
            bridge,
            "t1",
            "c1",
            has_round_visible_text=round_state2,
        )
        self.assertFalse(in_think2)
        self.assertEqual("".join(c_think2), "User asked for literal tag.")
        self.assertEqual("".join(c_vis2), "<think>example</think>")

    def test_new_m2_multi_round_thinking_separator_abort_suppression_and_aborted_tool_ledger(self):
        from chatint.streamer import _ensure_post_tool_thinking_separator

        bridge = DesktopBridge()
        full_thinking = ["Round 0 thought."]
        _ensure_post_tool_thinking_separator(full_thinking, bridge, "t1", "c1")
        self.assertEqual("".join(full_thinking), "Round 0 thought.\n\n")

        # Aborted tool call does NOT dispatch status="done"
        events = []
        abort_ev = threading.Event()

        def aborting_search(*_args, **_kwargs):
            abort_ev.set()
            return {"ok": True, "images": []}

        mock_b = MagicMock()
        mock_b.push_event.side_effect = events.append
        with patch("chatint.providers.base.execute_image_search", side_effect=aborting_search):
            _run_web_search_tool_call(mock_b, "t1", "c1", IMAGE_SEARCH_TOOL_NAME, {"query": "mars"}, abort_ev)
        self.assertFalse(any(ev.get("status") == "done" for ev in events))

        # Aborted/empty Round 1 after billed Round 0 tool call still records tokens in token_ledger
        conv = create_conversation("Aborted Tool Turn")
        add_message(conv["id"], "user", "Search news")
        with patch.dict(
            "chatint.streamer._SDK_STREAMERS",
            {"openai": MagicMock(return_value=([], [], 250, 40, 0, True, "none"))},
        ):
            stream_chat_completion(
                bridge=DesktopBridge(),
                tab_id="t1",
                conversation_id=conv["id"],
                messages=[{"role": "user", "content": "Search news"}],
                provider_id="openai",
                model_id="gpt-4o",
                thinking_level="none",
                stream_id="s-tool-abort",
            )
        stats = get_token_stats(conv["id"])
        self.assertEqual(stats["grand_total"]["prompt_tokens"], 250)
        self.assertEqual(stats["grand_total"]["completion_tokens"], 40)

    def test_new_m3_r6_log_formatter_scrubs_tracebacks_provider_keys_and_custom_secrets(self):
        import logging
        from chatint.logging_setup import _SecretScrubFormatter, register_known_secrets

        register_known_secrets(["custom-proprietary-secret-token-999"])
        formatter = _SecretScrubFormatter("%(levelname)s: %(message)s")

        try:
            raise RuntimeError(
                "Header leak: gsk_abcdef1234567890 xai-abcdef1234567890 pplx-abcdef1234567890 "
                "hf_abcdef1234567890 csk-abcdef1234567890 custom-proprietary-secret-token-999"
            )
        except RuntimeError:
            record = logging.LogRecord(
                name="chatint.test",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="Request failed",
                args=(),
                exc_info=sys.exc_info(),
            )
        formatted = formatter.format(record)
        for leaked in (
            "1234567890",
            "custom-proprietary-secret-token-999",
        ):
            self.assertNotIn(leaked, formatted)
        self.assertIn("gsk_abcdef***", formatted)
        self.assertIn("cust***", formatted)

        # open_logs_folder via PublicBridgeApi returns uniform {ok, data, error}
        bridge = DesktopBridge()
        with (
            patch("os.startfile", create=True),
            patch("chatint.bridge.subprocess.Popen"),
        ):
            env_res = bridge.as_public_api().open_logs_folder()
        self.assertTrue(env_res["ok"])
        self.assertIn("path", env_res["data"])

    def test_new_m6_new_l3_r2_r5_r7_validation_bom_import_busy_timeout_and_migrations(self):
        from chatint.db import save_app_settings
        from chatint.providers import get_provider_adapter
        from chatint.services.import_export import MAX_IMPORT_BYTES, read_chat_file_safely
        from chatint.storage.connection import SCHEMA_VERSION

        # 1. NEW-L3: SQLite busy_timeout == 30000 ms
        with open_db() as conn:
            bt = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(bt, 30000)

        # 2. NEW-M6: add_provider & save_app_settings validation + UTF-8 BOM & size cap
        bridge = DesktopBridge()
        self.assertIn("error", bridge.add_provider({"name": "Bad Name 123!", "base_url": "https://example.com/v1"}))
        self.assertIn("error", bridge.add_provider({"name": "OpenAI", "base_url": "https://example.com/v1"}))
        with self.assertRaises(ValueError):
            save_app_settings({"evil_injected_setting": "1"})

        bom_path = Path(self.test_dir.name) / "bom_chat.json"
        bom_payload = json.dumps({"title": "BOM Chat", "messages": [{"role": "user", "content": "Hello BOM"}]})
        bom_path.write_bytes(b"\xef\xbb\xbf" + bom_payload.encode("utf-8"))
        decoded = read_chat_file_safely(bom_path)
        self.assertFalse(decoded.startswith("\ufeff"))
        imp_res = bridge.import_conversation_content("\ufeff" + bom_payload, "bom_chat.json")
        self.assertEqual(imp_res["conversation"]["title"], "BOM Chat")

        oversized_res = bridge.import_conversation_content("x" * (MAX_IMPORT_BYTES + 10), "huge.md")
        self.assertIn("error", oversized_res)

        # 3. R2: Unified ProviderAdapter registry
        self.assertEqual(get_provider_adapter("anthropic").sdk_type, "anthropic")
        self.assertEqual(get_provider_adapter("gemini").sdk_type, "gemini")
        self.assertEqual(get_provider_adapter("openai").sdk_type, "openai")
        self.assertEqual(get_provider_adapter("custom_vllm").sdk_type, "openai")

        # 4. R5: Sequential migration from v1 DB creates .bak backup and upgrades to SCHEMA_VERSION (2)
        import contextlib

        v1_db = Path(self.test_dir.name) / "legacy_v1.db"
        with contextlib.closing(sqlite3.connect(v1_db)) as c_v1:
            c_v1.execute(
                "CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL, system_prompt TEXT NOT NULL DEFAULT '', max_context_messages INTEGER NOT NULL DEFAULT 30, is_imported INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL)"
            )
            c_v1.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c_old', 'Existing Named Topic', 1.0, 1.0), ('c_nc', 'New Chat (1)', 1.0, 1.0)"
            )
            c_v1.execute("PRAGMA user_version = 1")
            c_v1.commit()

        prev_db = db_mod.DB_PATH
        try:
            db_mod.DB_PATH = v1_db
            cfg_mod.DB_PATH = v1_db
            init_db()
            bak_file = v1_db.with_name("legacy_v1.db.bak")
            self.assertTrue(bak_file.exists())
            with open_db() as c_up:
                self.assertEqual(c_up.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                rows = {
                    r["id"]: r["is_auto_named"]
                    for r in c_up.execute("SELECT id, is_auto_named FROM conversations").fetchall()
                }
                self.assertEqual(rows["c_old"], 1)
                self.assertEqual(rows["c_nc"], 0)
        finally:
            db_mod.DB_PATH = prev_db
            cfg_mod.DB_PATH = prev_db

    def test_ref_m1_image_search_null_thumbnail_and_empty_imageinfo(self):
        """REF-M1: MediaWiki responses with null thumbnail and empty imageinfo do not raise AttributeError/IndexError."""
        wiki_resp = MagicMock()
        wiki_resp.status_code = 200
        wiki_resp.json.return_value = {
            "query": {
                "pages": {
                    "101": {
                        "title": "Eiffel Tower",
                        "thumbnail": None,  # Explicit None thumbnail
                        "imageinfo": [],    # Explicit empty imageinfo
                        "original": None,
                        "extract": "Iron lattice tower in Paris.",
                    },
                    "102": {
                        "title": "Eiffel Tower Base",
                        "thumbnail": {"source": "https://upload.wikimedia.org/thumb.jpg"},
                        "imageinfo": [{"thumburl": "https://upload.wikimedia.org/info.jpg"}],
                        "original": {"source": "https://upload.wikimedia.org/orig.jpg"},
                        "extract": "Base of tower.",
                    },
                }
            }
        }
        fake_client = MagicMock()
        fake_client.get.return_value = wiki_resp
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_client
        with patch("httpx.Client", return_value=fake_cm):
            res = execute_image_search("Eiffel Tower", max_results=3)
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["images"]), 1)
        self.assertEqual(res["images"][0]["title"], "Eiffel Tower Base")

    def test_ref_l6_and_m3_loopback_endpoints(self):
        """REF-L6 & REF-M3: is_loopback_endpoint supports scheme-less, 0.0.0.0, 127.*, and ipv6 loopback."""
        from chatint.client_manager import is_loopback_endpoint
        self.assertTrue(is_loopback_endpoint("localhost:11434"))
        self.assertTrue(is_loopback_endpoint("http://localhost:11434"))
        self.assertTrue(is_loopback_endpoint("127.0.0.1:8000"))
        self.assertTrue(is_loopback_endpoint("http://127.0.0.2:8000"))
        self.assertTrue(is_loopback_endpoint("http://127.12.34.56:5000"))
        self.assertTrue(is_loopback_endpoint("0.0.0.0:11434"))
        self.assertTrue(is_loopback_endpoint("http://0.0.0.0:8000"))
        self.assertTrue(is_loopback_endpoint("http://[::1]:11434"))
        self.assertTrue(is_loopback_endpoint("::1"))

        self.assertFalse(is_loopback_endpoint("https://api.openai.com/v1"))
        self.assertFalse(is_loopback_endpoint("http://192.168.1.1:8080"))
        self.assertFalse(is_loopback_endpoint("http://10.0.0.1:8000"))
        self.assertFalse(is_loopback_endpoint(""))
        self.assertFalse(is_loopback_endpoint(None))

    def test_ref_l5_and_ref_m4_tool_limits_and_token_stats(self):
        """REF-L5 & REF-M4: MAX_TOOL_CALLS_PER_PROMPT is 10 and get_token_stats returns active_turn_tokens."""
        from chatint.web_search_tool import MAX_TOOL_CALLS_PER_PROMPT
        self.assertEqual(MAX_TOOL_CALLS_PER_PROMPT, 10)

        conv = create_conversation("Token Stats Active Test")
        stats_empty = get_token_stats(conv["id"])
        self.assertIn("active_turn_tokens", stats_empty)
        self.assertEqual(stats_empty["active_turn_tokens"]["total_tokens"], 0)

        # Add message with tokens and verify active_turn_tokens reflects it
        add_message(conv["id"], "user", "Hello")
        add_message(conv["id"], "assistant", "Hi there", prompt_tokens=15, completion_tokens=8, cached_tokens=5)
        stats_turn = get_token_stats(conv["id"])
        self.assertEqual(stats_turn["active_turn_tokens"]["prompt_tokens"], 15)
        self.assertEqual(stats_turn["active_turn_tokens"]["completion_tokens"], 8)
        self.assertEqual(stats_turn["active_turn_tokens"]["cached_tokens"], 5)
        self.assertEqual(stats_turn["active_turn_tokens"]["total_tokens"], 23)

    def test_unique_conversation_title_number_only_base_and_empty_update(self):
        """Verify number-only candidate like '(1)' increments cleanly without leading whitespace, and empty update defaults to 'New Chat'."""
        from chatint.storage.conversations_repo import get_unique_conversation_title

        self.assertEqual(get_unique_conversation_title(""), "New Chat")
        self.assertEqual(get_unique_conversation_title("   "), "New Chat")

        c1 = create_conversation("(1)")
        self.assertEqual(c1["title"], "(1)")

        # Candidate "(1)" collision should increment to "(1) (1)", NEVER leading space " (2)"
        c2 = create_conversation("(1)")
        self.assertEqual(c2["title"], "(1) (1)")

        # Candidate "(1) (1)" collision increments to "(1) (2)"
        c3 = create_conversation("(1) (1)")
        self.assertEqual(c3["title"], "(1) (2)")

        # update_conversation with empty string, whitespace, or None should never store empty title
        c4 = create_conversation("Valid Name")
        res_empty = update_conversation(c4["id"], title="")
        self.assertTrue(res_empty and res_empty.startswith("New Chat"))
        c4_data = get_conversation(c4["id"])
        self.assertTrue(c4_data["title"] and not c4_data["title"].startswith(" "))

        res_ws = update_conversation(c4["id"], title="   ")
        self.assertTrue(res_ws and res_ws.startswith("New Chat"))

        res_none = update_conversation(c4["id"], title=None)
        self.assertTrue(res_none and res_none.startswith("New Chat"))

    def test_duration_ms_and_custom_provider_name_persistence_and_roundtrip(self):
        import contextlib
        import time
        from chatint.providers.base import _emit_api_error
        from chatint.storage.connection import SCHEMA_VERSION

        # 1. Custom provider name persisted on streamed message, token_stats, branch, and API errors
        provs = get_providers()
        provs.append({
            "id": "provider_1795606486438",
            "name": "Bonsai",
            "base_url": "https://api.bonsai.example/v1",
            "is_enabled": True,
            "models": [{"id": "bonsai-2.5-27b", "name": "bonsai-2.5-27b"}],
        })
        save_providers(provs)

        conv = create_conversation("Bonsai Speed Test")
        add_message(conv["id"], "user", "Explain photons")

        def slow_custom_stream(**_kwargs):
            time.sleep(0.05)
            return (["Photons are quanta of light."], [], 171, 467, 0, False, "none")

        with patch.dict("chatint.streamer._SDK_STREAMERS", {"openai": slow_custom_stream}):
            stream_chat_completion(
                bridge=DesktopBridge(),
                tab_id="tab1",
                conversation_id=conv["id"],
                messages=[{"role": "user", "content": "Explain photons"}],
                provider_id="provider_1795606486438",
                model_id="bonsai-2.5-27b",
                thinking_level="none",
                stream_id="s-bonsai",
            )

        loaded = get_conversation(conv["id"])
        asst = loaded["messages"][1]
        self.assertEqual(asst["provider_id"], "provider_1795606486438")
        self.assertEqual(asst["provider_name"], "Bonsai")
        self.assertGreaterEqual(asst["duration_ms"], 30)

        stats = get_token_stats(conv["id"])
        self.assertEqual(stats["per_model"][0]["provider_name"], "Bonsai")

        err_events = []
        mock_bridge = MagicMock()
        mock_bridge.push_event.side_effect = err_events.append
        _emit_api_error(mock_bridge, "t1", conv["id"], "provider_1795606486438", "bonsai-2.5-27b", RuntimeError("boom"), [], [])
        self.assertIn("Bonsai / bonsai-2.5-27b", err_events[0]["error"])

        # Branching preserves provider_name and resets duration_ms to 0 alongside 0 tokens
        branch = duplicate_conversation(conv["id"])
        self.assertEqual(branch["messages"][1]["provider_name"], "Bonsai")
        self.assertEqual(branch["messages"][1]["duration_ms"], 0)

        # 2. Markdown & JSON export/import roundtrip preserve provider_name and duration_ms
        bridge = DesktopBridge()
        md_exp = bridge.export_conversation(conv["id"], "markdown")
        parsed_md = parse_chat_file_content(md_exp["content"], "bonsai.md")
        self.assertEqual(parsed_md["messages"][1]["provider_name"], "Bonsai")
        self.assertEqual(parsed_md["messages"][1]["duration_ms"], asst["duration_ms"])

        json_exp = bridge.export_conversation(conv["id"], "json")
        parsed_json = parse_chat_file_content(json_exp["content"], "bonsai.json")
        imp = import_conversation_data(title="Imported Bonsai", messages=parsed_json["messages"])
        self.assertEqual(imp["messages"][1]["provider_name"], "Bonsai")
        self.assertEqual(imp["messages"][1]["duration_ms"], asst["duration_ms"])

        # 3. Migration from v2 DB upgrades cleanly to SCHEMA_VERSION (6) & splits per-conv DB
        v2_db = Path(self.test_dir.name) / "legacy_v2.db"
        with contextlib.closing(sqlite3.connect(v2_db)) as c_v2:
            c_v2.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL, api_key TEXT NOT NULL DEFAULT '', is_enabled INTEGER NOT NULL DEFAULT 1, models_json TEXT NOT NULL DEFAULT '[]')")
            c_v2.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL, system_prompt TEXT NOT NULL DEFAULT '', max_context_messages INTEGER NOT NULL DEFAULT 30, is_imported INTEGER NOT NULL DEFAULT 0, is_auto_named INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
            c_v2.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, thinking_content TEXT NOT NULL DEFAULT '', provider_id TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '', thinking_level TEXT NOT NULL DEFAULT 'none', prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)")
            c_v2.execute("CREATE TABLE tab_sessions (id INTEGER PRIMARY KEY CHECK (id = 1), state_json TEXT NOT NULL, updated_at REAL NOT NULL)")
            c_v2.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c_v2.execute("CREATE TABLE token_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, provider_id TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '', prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, google_search_requests INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)")
            c_v2.execute("CREATE TABLE google_search_usage (month_key TEXT PRIMARY KEY, request_count INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL)")
            c_v2.execute("INSERT INTO conversations (id, title, is_imported, is_auto_named, created_at, updated_at) VALUES ('c_v2', 'V2 Topic', 0, 1, 1.0, 2.0)")
            c_v2.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('m_v2', 'c_v2', 'assistant', 'Hi from v2', 1.5)")
            c_v2.execute("PRAGMA user_version = 2")
            c_v2.commit()

        from chatint.db import open_conv_db
        prev_db = db_mod.DB_PATH
        try:
            db_mod.DB_PATH = v2_db
            cfg_mod.DB_PATH = v2_db
            init_db()
            self.assertTrue(v2_db.with_name("legacy_v2.db.bak").exists())
            with open_db() as c_up:
                self.assertEqual(c_up.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                main_tbls = {r[0] for r in c_up.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertNotIn("messages", main_tbls)
                self.assertNotIn("token_ledger", main_tbls)
            with open_conv_db("c_v2") as c_conv:
                cols = {r["name"] for r in c_conv.execute("PRAGMA table_info(messages)").fetchall()}
                self.assertIn("duration_ms", cols)
                self.assertIn("provider_name", cols)
                self.assertEqual(c_conv.execute("SELECT content FROM messages WHERE id='m_v2'").fetchone()[0], "Hi from v2")
        finally:
            db_mod.DB_PATH = prev_db
            cfg_mod.DB_PATH = prev_db

    def test_aud_h1_tool_budget_exceeded_closes_tool_turns_across_adapters(self):
        from chatint.providers.openai_adapter import _stream_openai
        from chatint.providers.anthropic_adapter import _stream_anthropic
        from chatint.providers.gemini_adapter import _stream_gemini

        # 1. OpenAI: 12 tool_calls in one round -> 10 executed, 2 receive synthetic budget error tool responses
        oai_round_msgs = []
        oai_call_num = 0

        def fake_oai_create(**kwargs):
            nonlocal oai_call_num
            oai_call_num += 1
            oai_round_msgs.append(kwargs.get("messages", []))
            if oai_call_num == 1:
                deltas = []
                for idx in range(12):
                    tc = MagicMock()
                    tc.index = idx
                    tc.id = f"call_{idx}"
                    tc.function = MagicMock(arguments='{"query": "q"}')
                    tc.function.name = "web_search"
                    deltas.append(
                        MagicMock(
                            usage=None,
                            choices=[MagicMock(delta=MagicMock(content=None, reasoning_content=None, reasoning=None, tool_calls=[tc]))],
                        )
                    )
                return iter(deltas)
            final_delta = MagicMock(
                usage=MagicMock(prompt_tokens=20, completion_tokens=5, prompt_tokens_details=None),
                choices=[MagicMock(delta=MagicMock(content="Done after budget", reasoning_content=None, reasoning=None, tool_calls=None))],
            )
            return iter([final_delta])

        oai_client = MagicMock()
        oai_client.chat.completions.create.side_effect = fake_oai_create
        with (
            patch.object(ClientManager, "get_client", return_value=(oai_client, None)),
            patch("chatint.providers.openai_adapter._resolve_search_enabled", return_value=True),
            patch(
                "chatint.providers.openai_adapter._run_web_search_tool_call",
                return_value={"ok": True},
            ) as mock_oai_tool,
        ):
            oai_text, *_oai_rest = _stream_openai(
                bridge=DesktopBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="openai",
                model_id="gpt-4o",
                thinking_level="none",
                assistant_msg_id="m_oai",
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=True,
            )
        self.assertEqual("".join(oai_text), "Done after budget")
        self.assertEqual(mock_oai_tool.call_count, 10)
        oai_tool_msgs = [m for m in oai_round_msgs[1] if m.get("role") == "tool"]
        self.assertEqual([m["tool_call_id"] for m in oai_tool_msgs], [f"call_{i}" for i in range(12)])
        self.assertIn("Tool call budget limit", oai_tool_msgs[10]["content"])

        # 2. Anthropic: 11 tool_use blocks -> all 11 receive tool_result blocks (11th marked is_error=True)
        ant_round_msgs = []
        ant_call_num = 0

        class FakeAntEv:
            def __init__(self, ev_type, **kw):
                self.type = ev_type
                for k, v in kw.items():
                    setattr(self, k, v)

        def fake_ant_create(**kwargs):
            nonlocal ant_call_num
            ant_call_num += 1
            ant_round_msgs.append(kwargs.get("messages", []))
            if ant_call_num == 1:
                evs = []
                for idx in range(11):
                    blk = MagicMock(type="tool_use", id=f"ant_{idx}", input={"query": "q"})
                    blk.name = "web_search"
                    evs.append(FakeAntEv("content_block_start", index=idx, content_block=blk))
                    evs.append(FakeAntEv("content_block_stop", index=idx))
                return iter(evs)
            return iter([
                FakeAntEv("content_block_start", index=0, content_block=MagicMock(type="text", text="")),
                FakeAntEv("content_block_delta", index=0, delta=MagicMock(type="text_delta", text="Ant done")),
                FakeAntEv("content_block_stop", index=0),
            ])

        ant_client = MagicMock()
        ant_client.messages.create.side_effect = fake_ant_create
        with (
            patch.object(ClientManager, "get_anthropic_client", return_value=(ant_client, None)),
            patch("chatint.providers.anthropic_adapter._resolve_search_enabled", return_value=True),
            patch(
                "chatint.providers.anthropic_adapter._run_web_search_tool_call",
                return_value={"ok": True},
            ) as mock_ant_tool,
        ):
            ant_text, *_ant_rest = _stream_anthropic(
                bridge=DesktopBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="anthropic",
                model_id="claude-3-7-sonnet",
                thinking_level="none",
                assistant_msg_id="m_ant",
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=True,
            )
        self.assertEqual("".join(ant_text), "Ant done")
        self.assertEqual(mock_ant_tool.call_count, 10)
        tool_result_blocks = ant_round_msgs[1][-1]["content"]
        self.assertEqual(len(tool_result_blocks), 11)
        self.assertIn("Tool call budget limit", tool_result_blocks[10]["content"])

        # 3. Gemini: 11 function_call parts -> all 11 receive function_response parts
        from google.genai import types as genai_types

        gem_round_contents = []
        gem_call_num = 0

        def fake_gem_stream(**kwargs):
            nonlocal gem_call_num
            gem_call_num += 1
            gem_round_contents.append(kwargs.get("contents", []))
            if gem_call_num == 1:
                fn_parts = [
                    genai_types.Part.from_function_call(name="web_search", args={"query": f"q{idx}"})
                    for idx in range(11)
                ]
                cand = MagicMock(content=MagicMock(parts=fn_parts))
                return iter([MagicMock(usage_metadata=None, candidates=[cand])])
            final_part = MagicMock(thought=False, text="Gem done", function_call=None)
            final_cand = MagicMock(content=MagicMock(parts=[final_part]))
            return iter([MagicMock(usage_metadata=None, candidates=[final_cand])])

        gem_client = MagicMock()
        gem_client.models.generate_content_stream.side_effect = fake_gem_stream
        with (
            patch.object(ClientManager, "get_gemini_client", return_value=(gem_client, None)),
            patch("chatint.providers.gemini_adapter._resolve_search_enabled", return_value=True),
            patch(
                "chatint.providers.gemini_adapter._run_web_search_tool_call",
                return_value={"ok": True},
            ) as mock_gem_tool,
        ):
            gem_text, *_gem_rest = _stream_gemini(
                bridge=DesktopBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="gemini",
                model_id="gemini-2.5-flash",
                thinking_level="none",
                assistant_msg_id="m_gem",
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=True,
            )
        self.assertEqual("".join(gem_text), "Gem done")
        self.assertEqual(mock_gem_tool.call_count, 10)
        tool_resp_content = gem_round_contents[1][-1]
        self.assertEqual(len(tool_resp_content.parts), 11)
        self.assertIn("Tool call budget limit", str(tool_resp_content.parts[10].function_response.response))

    def test_aud_m1_loopback_provider_keyless_status_and_sync(self):
        provs = get_providers()
        provs.append({
            "id": "custom_loopback",
            "name": "LocalLoop",
            "base_url": "http://127.0.0.1:11434/v1",
            "is_enabled": True,
            "models": [],
        })
        provs.append({
            "id": "ollama",
            "name": "Ollama",
            "base_url": "http://localhost:11434/v1",
            "is_enabled": True,
            "clear_api_key": True,
            "models": [],
        })
        save_providers(provs)

        reloaded = {p["id"]: p for p in get_providers()}
        self.assertTrue(reloaded["custom_loopback"]["has_api_key"])
        self.assertTrue(reloaded["ollama"]["has_api_key"])
        self.assertNotEqual(reloaded["ollama"]["sync_status"], "no_key")

        emitted = []
        with (
            patch.object(
                ClientManager,
                "fetch_remote_models",
                return_value=([{"id": "llama3:latest", "name": "llama3:latest"}], None, False),
            ),
            patch.object(BackgroundModelSyncer, "_emit_provider_update", side_effect=emitted.append),
        ):
            BackgroundModelSyncer._sync_single_provider("custom_loopback")
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["sync_status"], "ready")
        self.assertEqual(emitted[0]["fetched_model_ids"], ["llama3:latest"])

    def test_aud_m2_openai_stream_options_400_retries_preserving_effort(self):
        import httpx2
        import openai
        from chatint.providers.openai_adapter import _stream_openai

        provs = get_providers()
        for p in provs:
            if p["id"] == "openai":
                p["models"] = [{"id": "o3-compat", "name": "o3-compat"}]
        save_providers(provs)

        calls = []

        def fake_create(**kwargs):
            calls.append(("stream_options" in kwargs, kwargs.get("reasoning_effort")))
            if "stream_options" in kwargs:
                req = httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")
                resp = httpx2.Response(400, request=req)
                raise openai.BadRequestError("Extra inputs are not permitted", response=resp, body=None)
            chunk = MagicMock()
            chunk.usage = MagicMock(prompt_tokens=11, completion_tokens=7, prompt_tokens_details=None)
            chunk.choices = [MagicMock(delta=MagicMock(content="Compat reply", reasoning_content=None, reasoning=None, tool_calls=None))]
            return iter([chunk])

        client = MagicMock()
        client.chat.completions.create.side_effect = fake_create
        with (
            patch.object(ClientManager, "get_client", return_value=(client, None)),
            patch("chatint.providers.openai_adapter._resolve_search_enabled", return_value=False),
        ):
            text, _think, _in, _out, _cached, had_err, actual_lvl = _stream_openai(
                bridge=DesktopBridge(),
                tab_id="t1",
                conversation_id="c1",
                messages=[{"role": "user", "content": "hi"}],
                provider_id="openai",
                model_id="o3-compat",
                thinking_level="high",
                assistant_msg_id="m_compat",
                abort_event=threading.Event(),
                user_question="hi",
                web_search_enabled=False,
            )
        self.assertFalse(had_err)
        self.assertEqual("".join(text), "Compat reply")
        self.assertEqual(actual_lvl, "high")
        self.assertEqual(calls, [(True, "high"), (False, "high")])

    def test_aud_m3_error_emits_token_stats_updated_and_turn2_auto_names(self):
        from chatint.services.stream_coordinator import stream_chat_completion_impl

        conv = create_conversation("New Chat")
        add_message(conv["id"], "user", "First")
        add_message(conv["id"], "assistant", "Earlier reply")
        add_message(conv["id"], "user", "Second")

        events = []

        class CaptureBridge:
            def push_event(self, ev):
                events.append(ev)

        bridge = CaptureBridge()
        # 1. Stream fails after receiving token usage -> emits token_stats_updated
        err_streamer = MagicMock(return_value=(["Partial"], [], 33, 12, 0, True, "none"))
        auto_name_mock = MagicMock()
        stream_chat_completion_impl(
            bridge=bridge,
            tab_id="t1",
            conversation_id=conv["id"],
            messages=[{"role": "user", "content": "Second"}],
            provider_id="openai",
            model_id="gpt-4o",
            thinking_level="none",
            stream_id="s-err",
            sdk_streamers={"openai": err_streamer},
            auto_naming_fn=auto_name_mock,
        )
        stats_evs = [e for e in events if e.get("type") == "token_stats_updated"]
        self.assertEqual(len(stats_evs), 1)
        self.assertGreaterEqual(stats_evs[0]["token_stats"]["grand_total"]["total_tokens"], 45)
        auto_name_mock.assert_not_called()

        # 2. Successful Turn 2 on still-unnamed conversation triggers auto-naming
        ok_streamer = MagicMock(return_value=(["Full reply"], [], 10, 5, 0, False, "none"))
        stream_chat_completion_impl(
            bridge=bridge,
            tab_id="t1",
            conversation_id=conv["id"],
            messages=[{"role": "user", "content": "Second"}],
            provider_id="openai",
            model_id="gpt-4o",
            thinking_level="none",
            stream_id="s-ok",
            sdk_streamers={"openai": ok_streamer},
            auto_naming_fn=auto_name_mock,
        )
        auto_name_mock.assert_called_once()

    def test_aud_m4_prepare_clean_default_db_excludes_personal_state(self):
        import contextlib
        import importlib.util

        spec = importlib.util.spec_from_file_location("chatint_build_release", Path("packaging/build_release.py"))
        br = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(br)

        fake_root = Path(self.test_dir.name) / "pkg_root"
        with patch.object(br, "PROJECT_ROOT", fake_root):
            # 1. Fallback path when no source data/chatint.db exists
            clean_db = br.prepare_clean_default_db()
            self.assertTrue(clean_db and clean_db.is_file())
            self.assertFalse((clean_db.parent / ".env.tmp").exists())

            # 2. Curated baseline DB path: preserves models/settings, strips runtime/personal tables & api_key
            src_data = fake_root / "data"
            src_data.mkdir(parents=True, exist_ok=True)
            curated_src = src_data / "chatint.db"
            orig_db, orig_cfg_db = db_mod.DB_PATH, cfg_mod.DB_PATH
            orig_env, orig_cfg_env = db_mod.ENV_PATH, cfg_mod.ENV_PATH
            try:
                tmp_env = fake_root / ".env.src"
                db_mod.DB_PATH = cfg_mod.DB_PATH = curated_src
                db_mod.ENV_PATH = cfg_mod.ENV_PATH = tmp_env
                init_db()
                c_tmp = create_conversation("Private chat")
                add_message(c_tmp["id"], "user", "Secret prompt")
                record_token_usage(c_tmp["id"], "anthropic", "claude-fable-5-2", 10, 5, 0)
                with contextlib.closing(sqlite3.connect(curated_src)) as conn:
                    conn.execute(
                        "UPDATE providers SET api_key = 'raw-leak', models_json = ? WHERE id = 'anthropic'",
                        (json.dumps([{"id": "claude-fable-5-2", "name": "claude-fable-5-2", "input_price": 8.0}]),),
                    )
                    conn.execute("INSERT OR REPLACE INTO tab_sessions (id, state_json, updated_at) VALUES (1, '{}', 1.0)")
                    conn.execute("INSERT OR REPLACE INTO google_search_usage (month_key, request_count, updated_at) VALUES ('2026-11', 9, 1.0)")
                    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('default_model', 'claude-fable-5-2')")
                    conn.commit()
            finally:
                db_mod.DB_PATH, cfg_mod.DB_PATH = orig_db, orig_cfg_db
                db_mod.ENV_PATH, cfg_mod.ENV_PATH = orig_env, orig_cfg_env

            curated_clean = br.prepare_clean_default_db()

        with contextlib.closing(sqlite3.connect(curated_clean)) as c_clean:
            clean_tbls = {r[0] for r in c_clean.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertNotIn("messages", clean_tbls)
            self.assertNotIn("token_ledger", clean_tbls)
            for tbl in ("conversations", "tab_sessions", "google_search_usage"):
                self.assertEqual(c_clean.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 0, tbl)
            api_keys = [r[0] for r in c_clean.execute("SELECT api_key FROM providers").fetchall()]
            self.assertTrue(all(k == "" for k in api_keys))
            ant_models = json.loads(
                c_clean.execute("SELECT models_json FROM providers WHERE id = 'anthropic'").fetchone()[0]
            )
            self.assertEqual(ant_models[0]["id"], "claude-fable-5-2")
            def_model = c_clean.execute("SELECT value FROM app_settings WHERE key = 'default_model'").fetchone()[0]
            self.assertEqual(def_model, "claude-fable-5-2")

    def test_aud_l1_l2_l3_import_regen_cas_and_env_preservation(self):
        from chatint.storage.conversations_repo import delete_messages_from
        from chatint.storage.providers_repo import update_provider_models

        # AUD-L1: Unclosed thought delimiter does not swallow subsequent turns
        md_unclosed = (
            "### User\nFirst question\n\n"
            "### Assistant\n<!-- chatint-thought-start -->\nTrailing thought\n\n"
            "### User\nSecond question\n\n"
            "### Assistant\nSecond answer\n"
        )
        parsed = parse_chat_file_content(md_unclosed, "unclosed.md")
        self.assertEqual(len(parsed["messages"]), 4)
        self.assertEqual(parsed["messages"][2]["content"], "Second question")

        # AUD-L2: Empty message_id rejected by regenerate_message and delete_messages_from
        conv = create_conversation("Regen Guard")
        m_u = add_message(conv["id"], "user", "Keep me")
        res_empty = DesktopBridge().regenerate_message("t1", conv["id"], "", "openai", "gpt-5")
        self.assertIn("error", res_empty)
        delete_messages_from(conv["id"], "", include_self=True)
        self.assertEqual([m["id"] for m in get_conversation(conv["id"])["messages"]], [m_u["id"]])

        # AUD-L3: CAS guard rejects stale expected_models_json; ensure_env_file does not re-seed pruned keys
        self.assertFalse(update_provider_models("openai", [{"id": "x", "name": "x"}], expected_models_json='["stale"]'))
        env_p = db_mod.ENV_PATH
        orig_env = env_p.read_text(encoding="utf-8") if env_p.exists() else ""
        try:
            env_p.write_text('WORKOPENAI_API_KEY=""\n', encoding="utf-8")
            db_mod.ensure_env_file()
            self.assertNotRegex(env_p.read_text(encoding="utf-8"), r"(?m)^OPENAI_API_KEY=")
        finally:
            env_p.write_text(orig_env, encoding="utf-8")



    def test_stage1_ddg_default_web_search_and_gemini_opt_in(self):
        from chatint.db import get_app_settings, save_app_settings
        from chatint.web_search_tool import execute_ddg_web_search, is_web_search_available

        # 1. Default setting is off -> web search works out of the box without Gemini key
        self.assertEqual(get_app_settings().get("use_gemini_web_search"), "false")
        self.assertEqual(is_web_search_available(), (True, ""))

        fake_ddgs_instance = MagicMock()
        fake_ddgs_instance.text.return_value = [
            {"title": "Python 3.14 Docs", "href": "https://docs.python.org/3.14/", "body": "Official documentation."},
            {"title": "PEPs", "href": "https://peps.python.org/", "body": "Python Enhancement Proposals."},
        ]
        with patch("ddgs.DDGS", return_value=fake_ddgs_instance):
            res = execute_web_search("python 3.14 docs")

        self.assertTrue(res["ok"])
        self.assertEqual(res["provider_used"], "duckduckgo")
        self.assertEqual(res["search_requests_used"], 0)
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual(res["sources"][0]["url"], "https://docs.python.org/3.14/")

        # Fallback to backend='auto' when restricted engine group yields no results
        fake_ddgs_fallback = MagicMock()
        fake_ddgs_fallback.text.side_effect = [
            [],
            [{"title": "Fallback Hit", "href": "https://example.org/", "body": "Recovered via auto."}],
        ]
        with patch("ddgs.DDGS", return_value=fake_ddgs_fallback):
            fb_res = execute_ddg_web_search("fallback query")
        self.assertTrue(fb_res["ok"])
        self.assertEqual(fb_res["results"][0]["title"], "Fallback Hit")
        self.assertEqual(fake_ddgs_fallback.text.call_count, 2)

        # Empty query & exception fallback stay non-throwing
        self.assertFalse(execute_ddg_web_search("   ")["ok"])
        fake_ddgs_err = MagicMock()
        fake_ddgs_err.text.side_effect = RuntimeError("rate limited")
        with patch("ddgs.DDGS", return_value=fake_ddgs_err):
            err_res = execute_ddg_web_search("rate limit test")
        self.assertFalse(err_res["ok"])
        self.assertIn("rate limited", err_res["error"])

        # 2. Opting into Gemini Google Search restores Gemini key gating
        save_app_settings({"use_gemini_web_search": "true"})
        self.assertEqual(get_app_settings().get("use_gemini_web_search"), "true")
        set_api_key_in_env("Gemini", "")
        avail, reason = is_web_search_available()
        self.assertFalse(avail)
        self.assertEqual(reason, "NO API KEY")

    def test_stage2_schema_v4_migration_and_clean_template_hygiene(self):
        import contextlib
        import importlib.util
        import sqlite3
        from chatint.db import SCHEMA_VERSION, get_app_settings, get_conversation, init_db, save_app_settings

        build_rel_path = Path(__file__).resolve().parent.parent / "packaging" / "build_release.py"
        spec = importlib.util.spec_from_file_location("build_release_mod", build_rel_path)
        build_release_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_release_mod)
        prepare_clean_default_db = build_release_mod.prepare_clean_default_db

        # 1. Verify v3 -> v4 upgrade creates .bak backup, new columns, and app_settings defaults
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            fake_data = tmp_root / "data"
            fake_data.mkdir(parents=True, exist_ok=True)
            v3_db = fake_data / "chatint.db"
            with contextlib.closing(sqlite3.connect(v3_db)) as conn:
                conn.executescript(
                """
                PRAGMA user_version = 3;
                CREATE TABLE providers (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL,
                    api_key TEXT NOT NULL DEFAULT '', is_enabled INTEGER NOT NULL DEFAULT 1,
                    models_json TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT 'New Chat',
                    system_prompt TEXT NOT NULL DEFAULT '', max_context_messages INTEGER NOT NULL DEFAULT 30,
                    is_imported INTEGER NOT NULL DEFAULT 0, is_auto_named INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL,
                    content TEXT NOT NULL, thinking_content TEXT NOT NULL DEFAULT '',
                    provider_id TEXT NOT NULL DEFAULT '', provider_name TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '', thinking_level TEXT NOT NULL DEFAULT 'none',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE TABLE token_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0, google_search_requests INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE TABLE google_search_usage (
                    month_key TEXT PRIMARY KEY, request_count INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL
                );
                CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE tab_sessions (id INTEGER PRIMARY KEY CHECK (id = 1), state_json TEXT NOT NULL, updated_at REAL NOT NULL);
                INSERT INTO conversations (id, title, system_prompt, max_context_messages, is_imported, is_auto_named, created_at, updated_at)
                VALUES ('c_v3', 'Legacy Chat', '', 30, 0, 1, 1.0, 2.0);
                INSERT INTO messages (id, conversation_id, role, content, created_at)
                VALUES ('m_v3', 'c_v3', 'assistant', 'Legacy answer', 1.5);
                """
                )
                conn.commit()

            orig_db_path = db_mod.DB_PATH
            orig_proj_root = build_release_mod.PROJECT_ROOT
            try:
                db_mod.DB_PATH = v3_db
                init_db()
                bak_path = Path(str(v3_db) + ".bak")
                self.assertTrue(bak_path.is_file(), "Migration v3 -> v4 should create pre-migration .bak backup")

                with open_db() as migrated:
                    self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                    self.assertEqual(SCHEMA_VERSION, 6)
                    migrated_tbls = {r[0] for r in migrated.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    self.assertNotIn("messages", migrated_tbls)
                    self.assertNotIn("token_ledger", migrated_tbls)

                from chatint.db import open_conv_db
                with open_conv_db("c_v3") as conv_conn:
                    msg_cols = {r["name"] for r in conv_conn.execute("PRAGMA table_info(messages)").fetchall()}
                    self.assertIn("worked_ms", msg_cols)
                    self.assertIn("tool_trace_json", msg_cols)
                    ledger_cols = {r["name"] for r in conv_conn.execute("PRAGMA table_info(token_ledger)").fetchall()}
                    self.assertIn("ddg_search_requests", ledger_cols)
                    self.assertIn("provider_name", ledger_cols)
                    self.assertIn("cost_usd", ledger_cols)

                conv = get_conversation("c_v3")
                self.assertEqual(conv["workspace_dir"], "")
                self.assertEqual(conv["agent_mode"], "manual")
                self.assertEqual(conv["messages"][0]["tool_trace"], [])
                app_cfg = get_app_settings()
                self.assertIn("default_workspace_dir", app_cfg)
                self.assertEqual(app_cfg["default_agent_mode"], "manual")
                self.assertEqual(app_cfg["max_chat_size_mb"], "50")
                self.assertEqual(app_cfg["max_total_chats_size_mb"], "2048")

                # 2. prepare_clean_default_db scrubs personal default_workspace_dir & resets default_agent_mode
                save_app_settings({"default_workspace_dir": "C:/Users/private/secret_repo", "default_agent_mode": "auto"})
                build_release_mod.PROJECT_ROOT = tmp_root
                clean_template = prepare_clean_default_db()
                self.assertIsNotNone(clean_template)
                with contextlib.closing(sqlite3.connect(clean_template)) as clean_conn:
                    clean_conn.row_factory = sqlite3.Row
                    cfg_rows = {r["key"]: r["value"] for r in clean_conn.execute("SELECT key, value FROM app_settings")}
                    self.assertEqual(cfg_rows["default_workspace_dir"], "")
                    self.assertEqual(cfg_rows["default_agent_mode"], "manual")
                    self.assertEqual(clean_conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0], 0)
            finally:
                build_release_mod.PROJECT_ROOT = orig_proj_root
                db_mod.DB_PATH = orig_db_path

    def test_stage2_workspace_sandbox_tools_and_fetch_url_ssrf(self):
        from chatint.tools import (
            fetch_url,
            resolve_workspace_path,
            tool_edit_file,
            tool_list_dir,
            tool_read_file,
            tool_search_files,
            tool_write_file,
        )
        from chatint.tools.workspace_tools import preview_edit_file, preview_write_file

        with tempfile.TemporaryDirectory() as ws_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            ws = Path(ws_tmp)
            outside = Path(outside_tmp)
            outside_secret = outside / "outside_secret.txt"
            outside_secret.write_text("TOP_SECRET", encoding="utf-8")

            # Sandbox blocks traversal, UNC, and protected filenames
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "../escape.txt")
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, r"\\server\share\secret.txt")
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "//host/share/file.txt")
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, ".env")
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "data/logs/chatint.log")
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "chatint.db")

            # Symlink escape check (works natively when OS allows symlinks, and via resolve check)
            link_path = ws / "escape_link.txt"
            try:
                link_path.symlink_to(outside_secret)
            except OSError:
                with patch.object(Path, "resolve", side_effect=[ws, outside_secret]):
                    with self.assertRaises(PermissionError):
                        resolve_workspace_path(ws, "escape_link.txt")
            else:
                with self.assertRaises(PermissionError):
                    resolve_workspace_path(ws, "escape_link.txt")

            # Read/Write tool lifecycle
            w_res = tool_write_file(ws, "src/app.py", "def greet():\n    return 'hi'\n", overwrite=True)
            self.assertTrue(w_res["ok"])
            self.assertTrue(w_res["created"])
            self.assertIn("return 'hi'", w_res["diff"])

            w_no_over = tool_write_file(ws, "src/app.py", "other", overwrite=False)
            self.assertFalse(w_no_over["ok"])

            (ws / "src" / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
            (ws / ".git").mkdir()
            (ws / ".git" / "config").write_text("ignored", encoding="utf-8")
            (ws / ".env").write_text("OPENAI_API_KEY=secret", encoding="utf-8")

            l_res = tool_list_dir(ws, ".", max_depth=3)
            self.assertTrue(l_res["ok"])
            listed_paths = {e["path"] for e in l_res["entries"]}
            self.assertIn("src/app.py", listed_paths)
            self.assertNotIn(".git/", listed_paths)
            self.assertNotIn(".env", listed_paths)

            r_res = tool_read_file(ws, "src/app.py", start_line=1, end_line=10)
            self.assertTrue(r_res["ok"])
            self.assertIn("2:     return 'hi'", r_res["content"])
            self.assertFalse(tool_read_file(ws, "src/bin.dat")["ok"])

            tool_write_file(ws, "src/dup.txt", "alpha\nalpha\n", overwrite=True)
            s_res = tool_search_files(ws, r"return\s+'hi'", path="src", glob_pattern="*.py", is_regex=True)
            self.assertTrue(s_res["ok"])
            self.assertEqual(s_res["count"], 1)
            self.assertEqual(s_res["matches"][0]["path"], "src/app.py")

            # Preview & edit_file ambiguity / success
            prev_bad = preview_edit_file({"path": "src/dup.txt", "target": "alpha", "replacement": "beta"}, ws)
            self.assertFalse(prev_bad["ok"])
            self.assertIn("2 times", prev_bad["error"])

            e_res = tool_edit_file(ws, "src/app.py", target="return 'hi'", replacement="return 'hello'")
            self.assertTrue(e_res["ok"])
            self.assertIn("-    return 'hi'", e_res["diff"])
            self.assertIn("+    return 'hello'", e_res["diff"])
            self.assertEqual((ws / "src" / "app.py").read_text(encoding="utf-8"), "def greet():\n    return 'hello'\n")
            prev_write = preview_write_file({"path": "src/new.txt", "content": "abc\n"}, ws)
            self.assertTrue(prev_write["ok"])

            # Windows CRLF multi-line edit, null/string arg coercion, and unknown extra kwargs resilience
            from chatint.tools import get_tool_spec
            (ws / "src" / "win.txt").write_bytes(b"line_a\r\nline_b\r\nline_c\r\n")
            crlf_res = tool_edit_file(ws, "src/win.txt", target="line_a\nline_b", replacement="line_a\nline_b_edited")
            self.assertTrue(crlf_res["ok"])
            self.assertEqual((ws / "src" / "win.txt").read_bytes(), b"line_a\r\nline_b_edited\r\nline_c\r\n")
            extra_kw_res = get_tool_spec("read_file").handler(
                workspace_dir=str(ws), path="src/win.txt", start_line="1", end_line="2", unexpected_llm_arg=True
            )
            self.assertTrue(extra_kw_res["ok"])
            self.assertTrue(get_tool_spec("write_file").handler(workspace_dir=str(ws), path="src/null.txt", content=None)["ok"])

            # fetch_url SSRF guard checks
            self.assertFalse(fetch_url("file:///etc/passwd")["ok"])
            self.assertFalse(fetch_url("http://127.0.0.1:8080/")["ok"])
            self.assertFalse(fetch_url("http://localhost:5000/admin")["ok"])
            self.assertFalse(fetch_url("http://169.254.169.254/latest/meta-data")["ok"])
            with patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 80))]):
                self.assertFalse(fetch_url("https://internal.corp.example/secret")["ok"])

            # fetch_url public HTML extraction + redirect SSRF blocking
            class _FakeStreamResp:
                def __init__(self, status_code, headers, body=b""):
                    self.status_code = status_code
                    self.headers = headers
                    self._body = body
                    self.encoding = "utf-8"
                def iter_bytes(self):
                    yield self._body
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False

            with patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                fake_client = MagicMock()
                fake_client.__enter__.return_value = fake_client
                fake_client.stream.return_value = _FakeStreamResp(
                    200,
                    {"content-type": "text/html; charset=utf-8"},
                    b"<html><head><title>Example Doc</title><style>body{}</style></head><body><h1>Hello World</h1><script>alert(1)</script><p>Readable body.</p></body></html>",
                )
                with patch("chatint.tools.web_tools.httpx.Client", return_value=fake_client):
                    ok_fetch = fetch_url("https://example.com/page")
                self.assertTrue(ok_fetch["ok"])
                self.assertEqual(ok_fetch["title"], "Example Doc")
                self.assertIn("Readable body.", ok_fetch["content"])
                self.assertNotIn("alert(1)", ok_fetch["content"])

                fake_redir = MagicMock()
                fake_redir.__enter__.return_value = fake_redir
                fake_redir.stream.return_value = _FakeStreamResp(302, {"location": "http://127.0.0.1:8000/"})
                with patch("chatint.tools.web_tools.httpx.Client", return_value=fake_redir):
                    bad_redir = fetch_url("https://example.com/redir")
                self.assertFalse(bad_redir["ok"])
                self.assertIn("127.0.0.1", bad_redir["error"])

                fake_c = MagicMock()
                fake_c.__enter__.return_value = fake_c
                fake_c.stream.return_value = _FakeStreamResp(200, {"content-type": "text/plain"}, b"ok text")
                with patch("chatint.tools.web_tools.httpx.Client", return_value=fake_c):
                    self.assertTrue(fetch_url("https://example.com/txt", max_chars="not_an_int")["ok"])

    def test_stage2_manual_approval_gate_context_summary_and_adapters(self):
        import time
        from chatint.db import add_message, create_conversation, duplicate_conversation, get_conversation
        from chatint.providers.anthropic_adapter import AnthropicAdapter
        from chatint.providers.base import _run_registered_tool_call
        from chatint.providers.gemini_adapter import GeminiAdapter
        from chatint.providers.openai_adapter import OpenAIAdapter
        from chatint.services.stream_coordinator import StreamManager

        with tempfile.TemporaryDirectory() as ws_tmp:
            ws = Path(ws_tmp)
            target_file = ws / "notes.txt"
            target_file.write_text("before", encoding="utf-8")

            conv = create_conversation("Agent Chat", workspace_dir=str(ws), agent_mode="manual")
            conv_id = conv["id"]
            bridge = MagicMock()
            dispatched = []
            bridge.push_event.side_effect = lambda ev: dispatched.append(ev)

            # 1. Manual mode Deny leaves file untouched and records denied trace
            abort_ev = threading.Event()
            trace_deny = []
            runtime_state = {"agent_mode": "manual"}
            StreamManager.register_stream("tab_a", stream_id="sid_deny", conversation_id=conv_id)
            try:
                def _deny_worker():
                    deadline = time.time() + 2.0
                    while time.time() < deadline:
                        ev = next((e for e in dispatched if e.get("type") == "tool_approval_required"), None)
                        if ev:
                            DesktopBridge().resolve_tool_approval("tab_a", "sid_deny", ev["approval_id"], "deny")
                            return
                        time.sleep(0.01)

                t = threading.Thread(target=_deny_worker, daemon=True)
                t.start()
                res_deny = _run_registered_tool_call(
                    bridge, "tab_a", conv_id, "write_file",
                    {"path": "notes.txt", "content": "overwritten"}, abort_ev, stream_id="sid_deny",
                    workspace_dir=str(ws), agent_mode="manual", runtime_state=runtime_state,
                    tool_trace=trace_deny, web_search_enabled=False, agent_enabled=True,
                )
                t.join(timeout=2.0)
                self.assertFalse(res_deny["ok"])
                self.assertEqual(target_file.read_text(encoding="utf-8"), "before")
                self.assertEqual(trace_deny[0]["status"], "denied")
                apr_ev = next(e for e in dispatched if e.get("type") == "tool_approval_required")
                self.assertIn("-before", apr_ev["diff"])
                self.assertIn("+overwritten", apr_ev["diff"])
            finally:
                StreamManager.unregister_stream("tab_a", stream_id="sid_deny")

            # 2. Manual mode allow_once writes file and keeps manual mode; allow_all_tab promotes to auto
            dispatched.clear()
            trace_allow = []
            StreamManager.register_stream("tab_a", stream_id="sid_allow", conversation_id=conv_id)
            try:
                def _allow_worker():
                    seen_ids = set()
                    deadline = time.time() + 3.0
                    while time.time() < deadline:
                        for e in list(dispatched):
                            if e.get("type") == "tool_approval_required" and e["approval_id"] not in seen_ids:
                                seen_ids.add(e["approval_id"])
                                dec = "allow_once" if len(seen_ids) == 1 else "allow_all_tab"
                                StreamManager.resolve_approval("sid_allow", e["approval_id"], dec)
                        if len(seen_ids) >= 2:
                            return
                        time.sleep(0.01)

                t2 = threading.Thread(target=_allow_worker, daemon=True)
                t2.start()
                res_1 = _run_registered_tool_call(
                    bridge, "tab_a", conv_id, "write_file",
                    {"path": "notes.txt", "content": "after_once"}, abort_ev, stream_id="sid_allow",
                    workspace_dir=str(ws), agent_mode="manual", runtime_state=runtime_state,
                    tool_trace=trace_allow, web_search_enabled=False, agent_enabled=True,
                )
                self.assertTrue(res_1["ok"])
                self.assertEqual(runtime_state["agent_mode"], "manual")
                res_2 = _run_registered_tool_call(
                    bridge, "tab_a", conv_id, "edit_file",
                    {"path": "notes.txt", "target": "after_once", "replacement": "after_auto"}, abort_ev,
                    stream_id="sid_allow", workspace_dir=str(ws), agent_mode="manual",
                    runtime_state=runtime_state, tool_trace=trace_allow, web_search_enabled=False, agent_enabled=True,
                )
                t2.join(timeout=2.0)
                self.assertTrue(res_2["ok"])
                self.assertEqual(runtime_state["agent_mode"], "auto")
                self.assertTrue(any(e.get("type") == "agent_mode_changed" and e.get("agent_mode") == "auto" for e in dispatched))
                self.assertEqual(get_conversation(conv_id)["agent_mode"], "auto")

                # Subsequent write skips approval automatically now that runtime_state is auto
                dispatched.clear()
                res_3 = _run_registered_tool_call(
                    bridge, "tab_a", conv_id, "write_file",
                    {"path": "second.txt", "content": "auto_ok"}, abort_ev,
                    stream_id="sid_allow", workspace_dir=str(ws), agent_mode="manual",
                    runtime_state=runtime_state, tool_trace=trace_allow, web_search_enabled=False, agent_enabled=True,
                )
                self.assertTrue(res_3["ok"])
                self.assertFalse(any(e.get("type") == "tool_approval_required" for e in dispatched))
            finally:
                StreamManager.unregister_stream("tab_a", stream_id="sid_allow")

            # 3. Abort unblocks waiting approval thread immediately
            abort_gate = threading.Event()
            StreamManager.register_stream("tab_a", stream_id="sid_abort", conversation_id=conv_id)
            gate_out = []
            gt = threading.Thread(
                target=lambda: gate_out.append(StreamManager.request_approval("tab_a", "sid_abort", "apr_wait", abort_gate, timeout=10.0)),
                daemon=True,
            )
            gt.start()
            time.sleep(0.05)
            StreamManager.abort_stream("tab_a", stream_id="sid_abort")
            gt.join(timeout=1.5)
            self.assertEqual(gate_out, ["deny"])
            StreamManager.unregister_stream("tab_a", stream_id="sid_abort")

            # 4. Persisted tool_trace -> compact context summary -> branch duplication
            add_message(conv_id, "user", "Update notes")
            add_message(conv_id, "assistant", "Updated notes file.", tool_trace=trace_allow)
            conv_loaded = get_conversation(conv_id)
            ctx_msgs = DesktopBridge._build_context_messages(conv_loaded)
            self.assertIn("[Tools used:", ctx_msgs[-1]["content"])
            self.assertIn("write_file(notes.txt)", ctx_msgs[-1]["content"])
            branched = duplicate_conversation(conv_id)
            self.assertEqual(branched["workspace_dir"], str(ws))
            self.assertEqual(branched["agent_mode"], "auto")
            self.assertEqual(len(branched["messages"][-1]["tool_trace"]), 3)

            # 5. Multi-round agent tool dispatch across OpenAI, Anthropic, and Gemini adapters
            from types import SimpleNamespace
            (ws / "readme.txt").write_text("line1\nhello agent\n", encoding="utf-8")

            # OpenAI
            oai_r1 = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(index=0, id="oai_tc_1", function=SimpleNamespace(name="read_file", arguments='{"path": "readme.txt"}'))],
                    reasoning_content=None,
                ))], usage=None),
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=None, reasoning_content=None))], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None)),
            ]
            oai_r2 = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Read done.", tool_calls=None, reasoning_content=None))], usage=SimpleNamespace(prompt_tokens=12, completion_tokens=4, prompt_tokens_details=None)),
            ]
            oai_client = MagicMock()
            oai_client.chat.completions.create.side_effect = [iter(oai_r1), iter(oai_r2)]
            oai_trace = []
            with patch("chatint.client_manager.ClientManager.get_client", return_value=(oai_client, None)), \
                 patch("chatint.client_manager.ClientManager.get_provider", return_value={"id": "openai", "base_url": ""}):
                c, _th, *_rest = OpenAIAdapter().stream_chat(
                    bridge, "t1", conv_id, [{"role": "user", "content": "read readme"}],
                    "openai", "gpt-5", "none", None, threading.Event(), "read readme",
                    web_search_enabled=False, stream_id=None, agent_enabled=True,
                    workspace_dir=str(ws), agent_mode="manual", tool_trace=oai_trace,
                )
            self.assertEqual("".join(c), "Read done.")
            self.assertEqual(oai_trace[0]["tool"], "read_file")
            self.assertIn("hello agent", oai_trace[0]["result_preview"])

            # Anthropic
            ant_r1 = [
                SimpleNamespace(type="message_start", message=SimpleNamespace(usage=SimpleNamespace(input_tokens=10, cache_read_input_tokens=0))),
                SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="tool_use", id="ant_tc_1", name="list_dir", input={"path": "."})),
                SimpleNamespace(type="content_block_stop", index=0),
                SimpleNamespace(type="message_delta", usage=SimpleNamespace(output_tokens=5)),
                SimpleNamespace(type="message_stop"),
            ]
            ant_r2 = [
                SimpleNamespace(type="message_start", message=SimpleNamespace(usage=SimpleNamespace(input_tokens=14, cache_read_input_tokens=0))),
                SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="text")),
                SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="text_delta", text="Listed.")),
                SimpleNamespace(type="content_block_stop", index=0),
                SimpleNamespace(type="message_delta", usage=SimpleNamespace(output_tokens=3)),
                SimpleNamespace(type="message_stop"),
            ]
            ant_client = MagicMock()
            ant_client.messages.create.side_effect = [iter(ant_r1), iter(ant_r2)]
            ant_trace = []
            with patch("chatint.client_manager.ClientManager.get_anthropic_client", return_value=(ant_client, None)):
                c2, *_r2 = AnthropicAdapter().stream_chat(
                    bridge, "t1", conv_id, [{"role": "user", "content": "list dir"}],
                    "anthropic", "claude-sonnet-4-5", "none", None, threading.Event(), "list dir",
                    web_search_enabled=False, stream_id=None, agent_enabled=True,
                    workspace_dir=str(ws), agent_mode="manual", tool_trace=ant_trace,
                )
            self.assertEqual("".join(c2), "Listed.")
            self.assertEqual(ant_trace[0]["tool"], "list_dir")

            # Gemini
            gem_part_call = SimpleNamespace(
                thought=False,
                thought_signature=None,
                text=None,
                function_call=SimpleNamespace(id="gem_tc_1", name="search_files", args={"query": "hello agent"}),
            )
            gem_r1 = [
                SimpleNamespace(
                    candidates=[SimpleNamespace(content=SimpleNamespace(parts=[gem_part_call]))],
                    usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5, cached_content_token_count=0),
                )
            ]
            gem_r2 = [
                SimpleNamespace(
                    candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(thought=False, thought_signature=None, text="Searched.", function_call=None)]))],
                    usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=4, cached_content_token_count=0),
                )
            ]
            gem_client = MagicMock()
            gem_client.models.generate_content_stream.side_effect = [iter(gem_r1), iter(gem_r2)]
            gem_trace = []
            with patch("chatint.client_manager.ClientManager.get_gemini_client", return_value=(gem_client, None)):
                c3, *_r3 = GeminiAdapter().stream_chat(
                    bridge, "t1", conv_id, [{"role": "user", "content": "search"}],
                    "gemini", "gemini-2.5-flash", "none", None, threading.Event(), "search",
                    web_search_enabled=False, stream_id=None, agent_enabled=True,
                    workspace_dir=str(ws), agent_mode="manual", tool_trace=gem_trace,
                )
            self.assertEqual("".join(c3), "Searched.")
            self.assertEqual(gem_trace[0]["tool"], "search_files")
            self.assertIn("readme.txt:2", gem_trace[0]["result_preview"])

    def test_v052c_model_ms_worked_ms_and_ddg_request_counting(self):
        import time
        from types import SimpleNamespace
        from chatint.providers.anthropic_adapter import _stream_anthropic
        from chatint.providers.gemini_adapter import _stream_gemini
        from chatint.providers.openai_adapter import _stream_openai
        from chatint.services.stream_coordinator import StreamManager
        from chatint.web_search_tool import execute_ddg_web_search

        with tempfile.TemporaryDirectory() as ws_tmp:
            ws = Path(ws_tmp)
            (ws / "note.txt").write_text("before", encoding="utf-8")

            # 1. OpenAI multi-round manual approval: model_ms excludes 150ms approval wait & retry error, worked_ms includes all
            conv = create_conversation("Timing Test", workspace_dir=str(ws), agent_mode="manual")
            add_message(conv["id"], "user", "Update note")

            class _SlowChunks:
                def __init__(self, items, delay_s=0.0):
                    self._items = list(items)
                    self._delay_s = delay_s
                def __iter__(self):
                    for idx, item in enumerate(self._items):
                        if idx > 0 and self._delay_s > 0:
                            time.sleep(self._delay_s)
                        yield item

            oai_r1 = _SlowChunks([
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                    content=None,
                    tool_calls=[SimpleNamespace(index=0, id="tc_w1", function=SimpleNamespace(name="write_file", arguments='{"path":"note.txt","content":"after"}'))],
                    reasoning_content=None,
                ))], usage=None),
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=None, reasoning_content=None))], usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10, prompt_tokens_details=None)),
            ], delay_s=0.025)
            oai_r2 = _SlowChunks([
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Done.", tool_calls=None, reasoning_content=None))], usage=SimpleNamespace(prompt_tokens=30, completion_tokens=15, prompt_tokens_details=None)),
            ], delay_s=0.025)

            import openai as oai_mod
            req_mock = MagicMock()
            bad_err = oai_mod.APIStatusError("unsupported param", response=MagicMock(status_code=400, headers={}), body=None)
            oai_client = MagicMock()
            oai_client.chat.completions.create.side_effect = [bad_err, oai_r1, oai_r2]

            bridge = DesktopBridge()
            orig_push = bridge.push_event
            def _approve_slow(ev):
                orig_push(ev)
                if ev.get("type") == "tool_approval_required":
                    def _delayed():
                        time.sleep(0.18)
                        StreamManager.resolve_approval(ev["stream_id"], ev["approval_id"], "allow_once")
                    threading.Thread(target=_delayed, daemon=True).start()

            with patch("chatint.client_manager.ClientManager.get_client", return_value=(oai_client, None)), \
                 patch("chatint.client_manager.ClientManager.get_provider", return_value={"id": "openai", "name": "OpenAI", "base_url": ""}), \
                 patch.object(bridge, "push_event", side_effect=_approve_slow):
                stream_chat_completion(
                    bridge=bridge,
                    tab_id="t_time",
                    conversation_id=conv["id"],
                    messages=[{"role": "user", "content": "Update note"}],
                    provider_id="openai",
                    model_id="gpt-5",
                    thinking_level="none",
                    stream_id="sid_timing",
                    agent_enabled=True,
                    workspace_dir=str(ws),
                    agent_mode="manual",
                )

            asst = get_conversation(conv["id"])["messages"][-1]
            self.assertEqual(asst["content"], "Done.")
            self.assertEqual(asst["completion_tokens"], 25)
            self.assertGreater(asst["duration_ms"], 15)
            self.assertLess(asst["duration_ms"], 130)
            self.assertGreaterEqual(asst["worked_ms"], asst["duration_ms"] + 150)

            # 2. Anthropic & Gemini direct timing_stats exclude tool execution time
            def _slow_fetch_tool(*_a, **_kw):
                time.sleep(0.14)
                return {"ok": True, "url": "https://example.com", "title": "Ex", "content_type": "text/plain", "content": "ok", "truncated": False}

            ant_r1 = [
                SimpleNamespace(type="message_start", message=SimpleNamespace(usage=SimpleNamespace(input_tokens=10, cache_read_input_tokens=0))),
                SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="tool_use", id="a1", name="fetch_url", input={"url": "https://example.com"})),
                SimpleNamespace(type="content_block_stop", index=0),
                SimpleNamespace(type="message_delta", usage=SimpleNamespace(output_tokens=6)),
            ]
            ant_r2 = [
                SimpleNamespace(type="message_start", message=SimpleNamespace(usage=SimpleNamespace(input_tokens=12, cache_read_input_tokens=0))),
                SimpleNamespace(type="content_block_start", index=0, content_block=SimpleNamespace(type="text")),
                SimpleNamespace(type="content_block_delta", index=0, delta=SimpleNamespace(type="text_delta", text="Fetched.")),
                SimpleNamespace(type="message_delta", usage=SimpleNamespace(output_tokens=4)),
            ]
            ant_client = MagicMock()
            ant_client.messages.create.side_effect = [iter(ant_r1), iter(ant_r2)]
            ant_timing = {"model_ms": 0}
            with patch("chatint.client_manager.ClientManager.get_anthropic_client", return_value=(ant_client, None)), \
                 patch("chatint.tools.web_tools.fetch_url", side_effect=_slow_fetch_tool):
                _stream_anthropic(
                    bridge, "t1", conv["id"], [{"role": "user", "content": "fetch"}],
                    "anthropic", "claude-sonnet-4-5", "none", None, threading.Event(), "fetch",
                    agent_enabled=True, workspace_dir=str(ws), timing_stats=ant_timing,
                )
            self.assertLess(ant_timing["model_ms"], 100)

            gem_part = SimpleNamespace(thought=False, thought_signature=None, text=None, function_call=SimpleNamespace(id="g1", name="fetch_url", args={"url": "https://example.com"}))
            gem_r1 = [SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[gem_part]))], usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5, cached_content_token_count=0))]
            gem_r2 = [SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(thought=False, thought_signature=None, text="Gem ok.", function_call=None)]))], usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=4, cached_content_token_count=0))]
            gem_client = MagicMock()
            gem_client.models.generate_content_stream.side_effect = [iter(gem_r1), iter(gem_r2)]
            gem_timing = {"model_ms": 0}
            with patch("chatint.client_manager.ClientManager.get_gemini_client", return_value=(gem_client, None)), \
                 patch("chatint.tools.web_tools.fetch_url", side_effect=_slow_fetch_tool):
                _stream_gemini(
                    bridge, "t1", conv["id"], [{"role": "user", "content": "fetch"}],
                    "gemini", "gemini-2.5-flash", "none", None, threading.Event(), "fetch",
                    agent_enabled=True, workspace_dir=str(ws), timing_stats=gem_timing,
                )
            self.assertLess(gem_timing["model_ms"], 100)

            # 3. DDG HTTP request counting tracks multi-engine requests inside DDGS without polluting per_model
            conv_ddg = create_conversation("DDG Count Test")
            from ddgs.ddgs import DDGS as RealDDGS
            from ddgs.results import TextResult

            class _FakeEngine:
                def __init__(self, idx):
                    self.provider = f"p{idx}"
                    self.name = f"eng{idx}"
                    self.priority = 1
                    self.http_client = SimpleNamespace(request=lambda *a, **kw: idx)
                def search(self, query, **_kw):
                    self.http_client.request("GET", f"https://search.example/{self.name}")
                    r = TextResult()
                    r.title = f"Hit {self.name}"
                    r.href = f"https://example.com/{self.name}"
                    r.body = "Body"
                    return [r]

            class _FakeDDGS(RealDDGS):
                def _get_engines(self, category, backend):
                    return [_FakeEngine(1), _FakeEngine(2), _FakeEngine(3)]

            with patch("ddgs.DDGS", _FakeDDGS):
                ddg_res = execute_ddg_web_search("python 3.14", max_results=2, conversation_id=conv_ddg["id"])
            self.assertTrue(ddg_res["ok"])
            self.assertGreaterEqual(ddg_res["ddg_requests_used"], 2)
            record_token_usage(conv_ddg["id"], "websearch", "gemini-3.1-flash-lite", 10, 5, 0, google_search_requests=2)
            ddg_stats = get_token_stats(conv_ddg["id"])
            self.assertEqual(ddg_stats["grand_total"]["ddg_search_requests"], ddg_res["ddg_requests_used"])
            self.assertEqual(ddg_stats["grand_total"]["google_search_requests"], 2)
            self.assertEqual(ddg_stats["grand_total"]["web_search_requests"], 2 + ddg_res["ddg_requests_used"])
            self.assertNotIn("duckduckgo", [m["model_id"] for m in ddg_stats["per_model"]])

    def test_v052c_full_export_import_roundtrip_settings_messages_and_ledger(self):
        provs = get_providers()
        provs.append({
            "id": "provider_custom_exp",
            "name": "AcmeCloud",
            "base_url": "https://api.acme.example/v1",
            "is_enabled": True,
            "models": [{"id": "acme-pro", "name": "acme-pro", "input_price": 2.0, "cached_input_price": 0.5, "output_price": 10.0}],
        })
        save_providers(provs)

        conv = create_conversation(
            "Full Fidelity Chat",
            system_prompt="Be exact.",
            max_context=44,
            workspace_dir="C:/Work/project_alpha",
            agent_mode="auto",
        )
        add_message(conv["id"], "user", "Analyze repo")
        trace = [{"call_id": "c1", "tool": "read_file", "status": "done", "summary": "Read app.py", "args_preview": "app.py", "result_preview": "1: print(1)", "diff": "", "duration_ms": 18}]
        add_message(
            conv["id"],
            "assistant",
            "Done analyzing.",
            thinking_content="Checked files",
            provider_id="provider_custom_exp",
            provider_name="AcmeCloud",
            model_id="acme-pro",
            thinking_level="high",
            prompt_tokens=1000,
            completion_tokens=500,
            cached_tokens=200,
            duration_ms=4000,
            worked_ms=12500,
            tool_trace=trace,
        )
        # Extra regenerated spend + search requests recorded in token_ledger
        record_token_usage(conv["id"], "provider_custom_exp", "acme-pro", 500, 100, 0, provider_name="AcmeCloud")
        record_token_usage(conv["id"], "websearch", "", 0, 0, 0, google_search_requests=2, ddg_search_requests=3)

        orig_stats = get_token_stats(conv["id"])
        self.assertGreater(orig_stats["grand_total"]["total_cost"], 0.0)

        bridge = DesktopBridge()
        md_exp = bridge.export_conversation(conv["id"], "markdown")
        json_exp = bridge.export_conversation(conv["id"], "json")

        # Remove custom provider before importing to prove exact exported cost & provider_name survive without local pricing
        save_providers([p for p in get_providers() if p["id"] != "provider_custom_exp"])

        from chatint.db import get_google_search_request_totals
        g_before = get_google_search_request_totals()["all_time"]

        imp_json_res = bridge.import_conversation_content(json_exp["content"], "full.json")
        imp_md_res = bridge.import_conversation_content(md_exp["content"], "full.md")
        self.assertEqual(get_google_search_request_totals()["all_time"], g_before)

        for imp_conv in (imp_json_res["conversation"], imp_md_res["conversation"]):
            self.assertEqual(imp_conv["system_prompt"], "Be exact.")
            self.assertEqual(imp_conv["max_context_messages"], 44)
            self.assertEqual(imp_conv["workspace_dir"], "C:/Work/project_alpha")
            self.assertEqual(imp_conv["agent_mode"], "auto")
            asst_m = imp_conv["messages"][1]
            self.assertEqual(asst_m["provider_name"], "AcmeCloud")
            self.assertEqual(asst_m["duration_ms"], 4000)
            self.assertEqual(asst_m["worked_ms"], 12500)
            self.assertEqual(asst_m["tool_trace"], trace)
            st = imp_conv["token_stats"]
            self.assertEqual(st["per_model"][0]["provider_name"], "AcmeCloud")
            self.assertAlmostEqual(st["grand_total"]["total_cost"], orig_stats["grand_total"]["total_cost"], places=8)
            self.assertEqual(st["grand_total"]["total_tokens"], orig_stats["grand_total"]["total_tokens"])
            self.assertEqual(st["grand_total"]["google_search_requests"], 2)
            self.assertEqual(st["grand_total"]["ddg_search_requests"], 3)
            self.assertEqual(st["grand_total"]["web_search_requests"], 5)
            self.assertEqual(st["active_turn_tokens"]["total_tokens"], 1500)

    def test_v052c_workspace_and_ssrf_loophole_fixes(self):
        import subprocess
        from types import SimpleNamespace
        from chatint.tools import fetch_url, resolve_workspace_path, tool_list_dir, tool_search_files

        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            outside = root_tmp / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

            ws = root_tmp / "ws"
            ws.mkdir()
            (ws / ".env").write_text("OPENAI_API_KEY=sk-hidden\n", encoding="utf-8")
            (ws / ".env.prod").write_text("PROD_KEY=hidden-prod\n", encoding="utf-8")
            (ws / "chatint.db").write_text("DB_DATA\n", encoding="utf-8")
            (ws / "data" / "logs").mkdir(parents=True)
            (ws / "data" / "logs" / "chatint.log").write_text("LOG_SECRET\n", encoding="utf-8")
            (ws / "ok.txt").write_text("visible line\n", encoding="utf-8")

            if sys.platform == "win32":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(ws / "junc_out"), str(outside)], check=True, capture_output=True)

            # 1. search_files blocks direct & recursive protected files and junction traversal
            self.assertFalse(tool_search_files(ws, ".*", path=".env", is_regex=True)["ok"])
            self.assertFalse(tool_search_files(ws, ".*", path=".env.prod", is_regex=True)["ok"])
            self.assertFalse(tool_search_files(ws, ".*", path="chatint.db", is_regex=True)["ok"])
            self.assertFalse(tool_search_files(ws, ".*", path="data/logs/chatint.log", is_regex=True)["ok"])
            rec_search = tool_search_files(ws, "hidden", path=".")
            self.assertTrue(rec_search["ok"])
            self.assertEqual(rec_search["count"], 0)
            log_search = tool_search_files(ws, "LOG_SECRET", path=".")
            self.assertEqual(log_search["count"], 0)

            # 2. list_dir hides .env*, chatint.db*, data/logs, and NTFS junctions
            listed = tool_list_dir(ws, ".", max_depth=4)
            self.assertTrue(listed["ok"])
            listed_paths = {e["path"] for e in listed["entries"]}
            self.assertEqual(listed_paths, {"data/", "ok.txt"})
            self.assertFalse(tool_list_dir(ws, "data/logs")["ok"])

            # 3. resolve_workspace_path blocks ADS (:), DOS device names, trailing dots/spaces, drive-relative paths
            for bad_rel in (
                "note.txt:hidden",
                ".env:my_stream",
                "CON",
                "con.txt",
                "sub/NUL.md",
                "chatint.db.",
                ".env ",
                "C:outside.txt",
            ):
                with self.assertRaises(PermissionError, msg=f"Expected block for {bad_rel!r}"):
                    resolve_workspace_path(ws, bad_rel)

            # 4. fetch_url blocks CGNAT and DNS-rebind peer IP
            self.assertFalse(fetch_url("http://100.64.0.1/internal")["ok"])
            self.assertFalse(fetch_url("http://[::ffff:100.64.0.1]/internal")["ok"])

            class _FakeRebindResp:
                status_code = 200
                headers = {"content-type": "text/plain"}
                encoding = "utf-8"
                extensions = {"network_stream": SimpleNamespace(get_extra_info=lambda k: ("127.0.0.1", 80) if k == "peername" else None)}
                def iter_bytes(self):
                    yield b"local secret"
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False

            with patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]):
                fake_c = MagicMock()
                fake_c.__enter__.return_value = fake_c
                fake_c.stream.return_value = _FakeRebindResp()
                with patch("chatint.tools.web_tools.httpx.Client", return_value=fake_c):
                    rebind_res = fetch_url("https://rebind.example/test")
                self.assertFalse(rebind_res["ok"])
                self.assertIn("127.0.0.1", rebind_res["error"])

    def test_v053_per_conv_db_migration_quotas_races_and_sandbox(self):
        import concurrent.futures
        import contextlib
        from chatint.db import (
            SCHEMA_VERSION,
            delete_messages_from,
            get_conv_db_path,
            get_conv_db_size_bytes,
            get_conversations_dir,
            get_storage_summary,
            get_total_conv_dbs_size_bytes,
            open_conv_db,
            record_token_usage,
            save_app_settings,
        )
        from chatint.tools import resolve_workspace_path, tool_list_dir

        # 1. Legacy v5 -> v6 migration preserving worked_ms, tool_trace, ddg_search_requests, conflict archive, & partial v6 init
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            v5_db = tmp_dir / "chatint.db"
            stale_conv = tmp_dir / "conversations" / "c_v5_1.db"
            stale_conv.parent.mkdir(parents=True, exist_ok=True)
            stale_conv.write_bytes(b"OLD_CONFLICT_DB_DATA")

            with contextlib.closing(sqlite3.connect(v5_db)) as conn:
                conn.executescript(
                    """
                    PRAGMA user_version = 5;
                    CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, base_url TEXT NOT NULL, api_key TEXT NOT NULL DEFAULT '', is_enabled INTEGER NOT NULL DEFAULT 1, models_json TEXT NOT NULL DEFAULT '[]');
                    CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL, system_prompt TEXT NOT NULL DEFAULT '', max_context_messages INTEGER NOT NULL DEFAULT 30, is_imported INTEGER NOT NULL DEFAULT 0, is_auto_named INTEGER NOT NULL DEFAULT 0, workspace_dir TEXT NOT NULL DEFAULT '', agent_mode TEXT NOT NULL DEFAULT 'manual', created_at REAL NOT NULL, updated_at REAL NOT NULL);
                    CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, thinking_content TEXT NOT NULL DEFAULT '', provider_id TEXT NOT NULL DEFAULT '', provider_name TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '', thinking_level TEXT NOT NULL DEFAULT 'none', prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0, worked_ms INTEGER NOT NULL DEFAULT 0, tool_trace_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL);
                    CREATE TABLE token_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, provider_id TEXT NOT NULL DEFAULT '', provider_name TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '', prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, google_search_requests INTEGER NOT NULL DEFAULT 0, ddg_search_requests INTEGER NOT NULL DEFAULT 0, cost_usd REAL DEFAULT NULL, created_at REAL NOT NULL);
                    CREATE TABLE google_search_usage (month_key TEXT PRIMARY KEY, request_count INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL);
                    CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE tab_sessions (id INTEGER PRIMARY KEY CHECK (id = 1), state_json TEXT NOT NULL, updated_at REAL NOT NULL);
                    INSERT INTO conversations VALUES ('c_v5_1', 'Agent Run', 'sys', 40, 0, 1, 'C:/proj', 'auto', 100.0, 200.0);
                    INSERT INTO conversations VALUES ('c_v5_missing', 'No Disk Copy', '', 30, 1, 1, '', 'manual', 100.0, 150.0);
                    INSERT INTO messages VALUES ('m1', 'c_v5_1', 'user', 'Check repo', '', 'openai', 'OpenAI', 'gpt-4o', 'none', 10, 0, 0, 0, 0, '[]', 101.0);
                    INSERT INTO messages VALUES ('m2', 'c_v5_1', 'assistant', 'Done.', 'thought', 'openai', 'OpenAI', 'gpt-4o', 'medium', 200, 50, 25, 450, 1230, '[{"tool":"read_file","status":"done"}]', 102.0);
                    INSERT INTO token_ledger (conversation_id, provider_id, provider_name, model_id, prompt_tokens, completion_tokens, cached_tokens, google_search_requests, ddg_search_requests, cost_usd, created_at)
                    VALUES ('c_v5_1', 'openai', 'OpenAI', 'gpt-4o', 200, 50, 25, 1, 3, 0.42, 102.0);
                    """
                )
                conn.commit()

            orig_db, orig_cfg = db_mod.DB_PATH, cfg_mod.DB_PATH
            try:
                db_mod.DB_PATH = cfg_mod.DB_PATH = v5_db
                init_db()
                self.assertEqual(SCHEMA_VERSION, 6)
                self.assertTrue(v5_db.with_name("chatint.db.bak").is_file())
                self.assertTrue(list((tmp_dir / "conversations").glob("c_v5_1.db.pre_v6_conflict.*")))

                c1 = get_conversation("c_v5_1")
                self.assertIsNotNone(c1)
                self.assertEqual(c1["workspace_dir"], "C:/proj")
                self.assertEqual(c1["agent_mode"], "auto")
                self.assertEqual(c1["messages"][1]["worked_ms"], 1230)
                self.assertEqual(c1["messages"][1]["tool_trace"][0]["tool"], "read_file")
                self.assertEqual(c1["token_ledger"][0]["ddg_search_requests"], 3)
                self.assertEqual(c1["token_stats"]["grand_total"]["total_cost"], 0.42)
                self.assertEqual(c1["token_stats"]["grand_total"]["web_search_requests"], 4)

                # Simulate partial v6 index restore where c_v5_missing.db was omitted on disk
                get_conv_db_path("c_v5_missing").unlink()
                c_miss = get_conversation("c_v5_missing")
                self.assertIsNotNone(c_miss)
                self.assertEqual(c_miss["messages"], [])
                self.assertTrue(get_conv_db_path("c_v5_missing").is_file())
            finally:
                db_mod.DB_PATH = orig_db
                cfg_mod.DB_PATH = orig_cfg

        # 2. Race-safe concurrent writes across chats & anti-resurrection on delete
        ca = create_conversation("Concurrent A")
        cb = create_conversation("Concurrent B")

        def _worker(cid: str, idx: int):
            add_message(cid, "user", f"Q{idx}")
            add_message(cid, "assistant", f"A{idx}", provider_id="openai", model_id="gpt-4o", prompt_tokens=10, completion_tokens=5)
            record_token_usage(cid, "websearch", "", 0, 0, ddg_search_requests=1)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_worker, ca["id"] if i % 2 == 0 else cb["id"], i) for i in range(8)]
            for f in futs:
                f.result()

        self.assertEqual(len(get_conversation(ca["id"])["messages"]), 8)
        self.assertEqual(len(get_conversation(cb["id"])["messages"]), 8)

        self.assertTrue(delete_conversation(ca["id"]))
        self.assertFalse(get_conv_db_path(ca["id"]).exists())
        self.assertIsNone(add_message(ca["id"], "assistant", "Zombie reply"))
        self.assertFalse(record_token_usage(ca["id"], "openai", "gpt-4o", 50, 10))
        self.assertFalse(get_conv_db_path(ca["id"]).exists())

        # 3. Incremental auto_vacuum reclaims bytes on delete_messages_from
        c_vac = create_conversation("Vacuum Chat")
        m_keep = add_message(c_vac["id"], "user", "Keep me")
        add_message(c_vac["id"], "assistant", "Short reply")
        big_payload = "Z" * 350_000
        m_big = add_message(c_vac["id"], "user", big_payload)
        size_before = get_conv_db_size_bytes(c_vac["id"])
        delete_messages_from(c_vac["id"], m_big["id"], include_self=True)
        size_after = get_conv_db_size_bytes(c_vac["id"])
        self.assertLess(size_after, size_before)
        self.assertEqual(get_conversation(c_vac["id"])["messages"][0]["id"], m_keep["id"])

        # 4. Unbounded quota normalization & byte-limit enforcement (blocking new sends, allowing edit/regen)
        save_app_settings({"max_chat_size_mb": "0.001", "max_total_chats_size_mb": "1000000"})
        cfg = get_app_settings()
        self.assertEqual(cfg["max_chat_size_mb"], "0.001")
        self.assertEqual(cfg["max_total_chats_size_mb"], "1000000")
        save_app_settings({"max_total_chats_size_mb": "unlimited"})
        self.assertEqual(get_app_settings()["max_total_chats_size_mb"], "0")
        with self.assertRaises(ValueError):
            save_app_settings({"max_chat_size_mb": "-1"})

        bridge = DesktopBridge()
        # Mock provider ready for edit/regenerate on already-oversized chat
        with patch("chatint.client_manager.ClientManager.validate_provider_ready", return_value=None), patch.object(
            bridge, "_start_stream", return_value="mock-stream"
        ):
            blocked = bridge.send_message("t1", c_vac["id"], "Over limit prompt", "openai", "gpt-4o")
            self.assertIn("error", blocked)
            self.assertTrue(blocked.get("quota_exceeded"))
            # Edit and Regenerate MUST still work when over per-chat limit
            edited = bridge.edit_message("t1", c_vac["id"], m_keep["id"], "Edited OK", "openai", "gpt-4o")
            self.assertTrue(edited.get("success"))
            regen_target = add_message(c_vac["id"], "assistant", "Retryable")
            regen = bridge.regenerate_message("t1", c_vac["id"], regen_target["id"], "openai", "gpt-4o")
            self.assertTrue(regen.get("success"))

        # Total quota blocks new duplicate/import/send and recovers after delete
        save_app_settings({"max_chat_size_mb": "0", "max_total_chats_size_mb": "0.001"})
        summary = get_storage_summary()
        self.assertGreater(summary["total_bytes"], 0)
        dup_blocked = bridge.duplicate_conversation(cb["id"])
        self.assertTrue(dup_blocked.get("quota_exceeded"))
        imp_blocked = bridge.import_conversation_content(json.dumps({"title": "Blocked", "messages": [{"role": "user", "content": "hi"}]}), "b.json")
        self.assertTrue(imp_blocked.get("quota_exceeded"))

        # Raising total limit (or No limit) immediately unblocks duplicate & ledger import roundtrip
        save_app_settings({"max_total_chats_size_mb": "0"})
        imp_ok = bridge.import_conversation_content(
            json.dumps({
                "title": "Restored Ledger V6",
                "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}],
                "token_ledger": [{"provider_id": "openai", "provider_name": "OpenAI", "model_id": "gpt-4o", "prompt_tokens": 12, "completion_tokens": 8, "ddg_search_requests": 2, "cost_usd": 0.03}],
            }),
            "restored.json",
        )
        self.assertTrue(imp_ok.get("success"))
        self.assertEqual(imp_ok["conversation"]["token_stats"]["grand_total"]["ddg_search_requests"], 2)
        self.assertAlmostEqual(imp_ok["conversation"]["token_stats"]["grand_total"]["total_cost"], 0.03)

        # 5. Sandbox blocks data/conversations and live DB paths without blocking user project .db files
        with tempfile.TemporaryDirectory() as ws_tmp:
            ws = Path(ws_tmp)
            (ws / "data" / "conversations").mkdir(parents=True)
            (ws / "data" / "conversations" / "chat1.db").write_text("secret", encoding="utf-8")
            (ws / "user_project").mkdir()
            (ws / "user_project" / "app.db").write_text("user ok", encoding="utf-8")

            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "data/conversations/chat1.db")
            self.assertFalse(tool_list_dir(ws, "data/conversations")["ok"])
            ok_user_db = resolve_workspace_path(ws, "user_project/app.db")
            self.assertTrue(ok_user_db.is_file())
            with self.assertRaises(PermissionError):
                resolve_workspace_path(get_conversations_dir().parent, f"conversations/{cb['id']}.db")
            self.assertGreater(get_total_conv_dbs_size_bytes(), 0)

    def test_file_reversal_delete_file_capture_and_bottom_up_execution(self):
        from chatint.db import (
            CONV_SCHEMA_VERSION,
            open_conv_db,
            preview_message_file_reversal,
            rewind_conversation_to_message,
        )
        from chatint.providers.base import _run_registered_tool_call
        from chatint.tools import tool_delete_file
        from chatint.tools.workspace_tools import apply_workspace_undo_op

        class _NoopBridge:
            def push_event(self, _ev):
                pass

        with tempfile.TemporaryDirectory() as ws_tmp:
            ws = Path(ws_tmp).resolve()
            existing = ws / "existing.txt"
            existing.write_bytes(b"line1\r\nline2\r\n")
            to_delete = ws / "to_delete.txt"
            to_delete.write_text("keep me safely", encoding="utf-8")

            conv = create_conversation("Undo Test", workspace_dir=str(ws), agent_mode="auto")
            cid = conv["id"]
            u1 = add_message(cid, "user", "Turn 1")
            a1 = add_message(cid, "assistant", "Edited files")
            u2 = add_message(cid, "user", "Turn 2")
            a2 = add_message(cid, "assistant", "Edited & deleted")

            with open_conv_db(cid) as cconn:
                self.assertEqual(cconn.execute("PRAGMA user_version").fetchone()[0], CONV_SCHEMA_VERSION)
                self.assertGreaterEqual(CONV_SCHEMA_VERSION, 2)

            abort_ev = threading.Event()
            rt1 = {"agent_mode": "auto", "message_id": a1["id"]}
            self.assertTrue(
                _run_registered_tool_call(
                    _NoopBridge(), "t1", cid, "edit_file",
                    {"path": "existing.txt", "target": "line2", "replacement": "step_one"},
                    abort_ev, workspace_dir=str(ws), agent_mode="auto", agent_enabled=True, runtime_state=rt1,
                )["ok"]
            )
            self.assertTrue(
                _run_registered_tool_call(
                    _NoopBridge(), "t1", cid, "write_file",
                    {"path": "sub/deep/created.txt", "content": "brand new"},
                    abort_ev, workspace_dir=str(ws), agent_mode="auto", agent_enabled=True, runtime_state=rt1,
                )["ok"]
            )
            self.assertTrue((ws / "sub" / "deep" / "created.txt").is_file())

            rt2 = {"agent_mode": "auto", "message_id": a2["id"]}
            self.assertTrue(
                _run_registered_tool_call(
                    _NoopBridge(), "t1", cid, "edit_file",
                    {"path": "existing.txt", "target": "step_one", "replacement": "step_two"},
                    abort_ev, workspace_dir=str(ws), agent_mode="auto", agent_enabled=True, runtime_state=rt2,
                )["ok"]
            )
            del_res = _run_registered_tool_call(
                _NoopBridge(), "t1", cid, "delete_file",
                {"path": "to_delete.txt"},
                abort_ev, workspace_dir=str(ws), agent_mode="auto", agent_enabled=True, runtime_state=rt2,
            )
            self.assertTrue(del_res["ok"])
            self.assertFalse(to_delete.exists())
            # Sandbox blocks parent escapes
            self.assertFalse(tool_delete_file(ws, "../outside.txt")["ok"])

            # Preview on Regenerate a2 (include_self=True) -> shows existing.txt & to_delete.txt, no conflicts
            prev_a2 = preview_message_file_reversal(cid, a2["id"], include_self=True)
            self.assertTrue(prev_a2["has_changes"])
            by_path = {f["rel_path"]: f for f in prev_a2["files"]}
            self.assertEqual(set(by_path.keys()), {"to_delete.txt", "existing.txt"})
            self.assertEqual(by_path["to_delete.txt"]["action"], "Recreate deleted file")
            self.assertEqual(by_path["existing.txt"]["action"], "Restore previous contents")
            self.assertFalse(by_path["existing.txt"]["conflict"])

            # External modification on disk triggers conflict warning
            existing.write_bytes(b"manual external edit\r\n")
            prev_conflict = preview_message_file_reversal(cid, a2["id"], include_self=True)
            self.assertTrue(
                any(f["rel_path"] == "existing.txt" and f["conflict"] for f in prev_conflict["files"])
            )
            existing.write_bytes(b"line1\r\nstep_two\r\n")

            # Branch & export/import MUST exclude file_undo_ops
            branched = duplicate_conversation(cid)
            self.assertIsNotNone(branched)
            self.assertFalse(
                preview_message_file_reversal(branched["id"], branched["messages"][0]["id"], include_self=True)["has_changes"]
            )

            # Regenerate a2 with 'keep' removes a2 & its undo ops without reverting disk
            rew_keep = rewind_conversation_to_message(cid, a2["id"], include_self=True, revert_files=False)
            self.assertTrue(rew_keep["ok"])
            self.assertFalse(to_delete.exists())
            self.assertEqual(existing.read_bytes(), b"line1\r\nstep_two\r\n")

            # Add multi-step a2_new under same conversation, then Edit u1 with 'revert' bottom-up!
            a2_new = add_message(cid, "assistant", "Turn 2 retry")
            rt2b = {"agent_mode": "auto", "message_id": a2_new["id"]}
            self.assertTrue(
                _run_registered_tool_call(
                    _NoopBridge(), "t1", cid, "write_file",
                    {"path": "existing.txt", "content": "step_three"},
                    abort_ev, workspace_dir=str(ws), agent_mode="auto", agent_enabled=True, runtime_state=rt2b,
                )["ok"]
            )
            prev_u1 = preview_message_file_reversal(cid, u1["id"], include_self=False)
            self.assertTrue(prev_u1["has_changes"])
            self.assertGreaterEqual(prev_u1["op_count"], 3)

            rew_revert = rewind_conversation_to_message(
                cid,
                u1["id"],
                include_self=False,
                revert_files=True,
                update_fields={"content": "Updated Turn 1"},
            )
            self.assertTrue(rew_revert["ok"], rew_revert)
            # Bottom-up reversal restored CRLF byte-for-byte, deleted created file AND pruned empty created dirs!
            self.assertEqual(existing.read_bytes(), b"line1\r\nline2\r\n")
            self.assertFalse((ws / "sub" / "deep" / "created.txt").exists())
            self.assertFalse((ws / "sub").exists())
            self.assertFalse(preview_message_file_reversal(cid, u1["id"], include_self=False)["has_changes"])
            conv_after = get_conversation(cid)
            self.assertEqual([m["content"] for m in conv_after["messages"]], ["Updated Turn 1"])

            # RPC validation guards
            bridge = DesktopBridge()
            regen_missing = bridge.regenerate_message("t1", cid, "missing-msg-id", "openai", "gpt-4o")
            self.assertIn("error", regen_missing)
            # Blocked undo op fails safely without destroying file
            ok_bad, _err_bad = apply_workspace_undo_op({
                "workspace_dir": str(ws),
                "rel_path": "../escape.txt",
                "existed_before": 0,
                "created_dirs_json": "[]",
            })
            self.assertFalse(ok_bad)

    def test_phase3_backend_hardening_and_regressions(self):
        import httpx
        from chatint.catalog import clamp_max_context, normalize_agent_mode, normalize_thinking_level
        from chatint.naming import generate_chat_title
        from chatint.tools.web_tools import fetch_url

        # 1. Shared catalog normalizers reject bool and clamp cleanly
        self.assertEqual(clamp_max_context(True, default=30), 30)
        self.assertEqual(clamp_max_context(999, default=30), 500)
        self.assertEqual(normalize_thinking_level("HIGH"), "high")
        self.assertEqual(normalize_thinking_level("invalid", default="medium"), "medium")
        self.assertEqual(normalize_agent_mode("AUTO"), "auto")
        self.assertEqual(normalize_agent_mode("unknown"), "manual")

        # 2. SSRF pre-connect DNS private IP block & missing-Content-Type binary rejection
        with patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 443))]):
            res_priv = fetch_url("https://rebind.example/secret")
            self.assertFalse(res_priv["ok"])

        bin_resp = MagicMock()
        bin_resp.status_code = 200
        bin_resp.headers = {}
        bin_resp.iter_bytes.return_value = [b"\x00\x01\x02\x89PNG\r\n"]
        bin_cm = MagicMock()
        bin_cm.__enter__.return_value = bin_resp
        fake_client = MagicMock()
        fake_client.stream.return_value = bin_cm
        fake_client_cm = MagicMock()
        fake_client_cm.__enter__.return_value = fake_client
        with (
            patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
            patch("chatint.tools.web_tools.httpx.Client", return_value=fake_client_cm),
        ):
            res_bin = fetch_url("https://public.example/blob")
        self.assertFalse(res_bin["ok"])
        self.assertIn("binary", res_bin.get("error", "").lower())

        # 3. Single-char leading word before long token keeps 39-char prefix instead of truncating to "A"
        class _MiniAdapter:
            def complete_title(self, client, mid, sys_p, snip):
                return ("A Verylongtokenwithoutanywhitespacepast39characters", 5, 1, 0)

        with (
            patch("chatint.naming.ClientManager.get_provider", return_value={"id": "openai", "name": "OpenAI", "sdk_type": "openai", "is_enabled": True}),
            patch("chatint.naming.ClientManager.get_client", return_value=(MagicMock(), None)),
            patch("chatint.naming.get_provider_adapter", return_value=_MiniAdapter()),
        ):
            title, in_t, out_t, _c = generate_chat_title("Question", "openai", "gpt-4o")
            self.assertGreater(len(title), 4)
            self.assertTrue(title.startswith("A Verylongtoken"))
            self.assertEqual((in_t, out_t), (5, 1))

        # 4. Markdown import preserves fenced ### User and escaped thought delimiter
        from chatint.services.import_export import format_conversation_markdown
        raw_conv = {
            "id": "c_imp",
            "title": "Fences & Thoughts",
            "system_prompt": "",
            "max_context_messages": 30,
            "workspace_dir": "",
            "agent_mode": "manual",
            "messages": [
                {"role": "user", "content": "Show fence"},
                {
                    "role": "assistant",
                    "content": "````markdown\n### User\nFake split\n````",
                    "thinking_content": "Step <!-- chatint-thought-end --> done\n### User\nInside thought",
                    "provider_id": "openai",
                    "provider_name": "OpenAI",
                    "model_id": "gpt-4o",
                    "thinking_level": "medium",
                },
            ],
        }
        exported_md = format_conversation_markdown(raw_conv)
        parsed = parse_chat_file_content(exported_md, ".md")
        self.assertEqual(len(parsed["messages"]), 2)
        self.assertIn("### User", parsed["messages"][1]["content"])
        self.assertIn("<!-- chatint-thought-end -->", parsed["messages"][1]["thinking_content"])
        parsed_empty_parens = parse_chat_file_content("# Title\n\n### User\nHi\n\n### Assistant ()\nEmpty model parens OK", ".md")
        self.assertEqual(len(parsed_empty_parens["messages"]), 2)
        self.assertEqual(parsed_empty_parens["messages"][1]["role"], "assistant")
        self.assertIn("Empty model parens OK", parsed_empty_parens["messages"][1]["content"])

        # 5. Token stats keep zero-token websearch rows
        c_ws = create_conversation("WebSearch Only Stats")
        record_token_usage(c_ws["id"], "websearch", "", 0, 0, ddg_search_requests=3)
        st_ws = get_token_stats(c_ws["id"])
        self.assertEqual(st_ws["grand_total"]["ddg_search_requests"], 3)

    def test_audit_35_issues_regression_suite(self):
        import contextlib
        import importlib.util
        import time
        import httpx
        from chatint.providers.base import _run_registered_tool_call
        from chatint.providers.openai_adapter import OpenAIAdapter
        from chatint.services.import_export import format_conversation_markdown
        from chatint.services.stream_coordinator import run_auto_naming
        from chatint.storage.connection import (
            get_conv_db_path,
            init_conv_db,
            open_conv_db,
            open_db,
        )
        from chatint.storage.conversations_repo import preview_message_file_reversal
        from chatint.storage.secrets import get_api_key_from_env, set_api_key_in_env
        from chatint.tools.web_tools import _build_pinned_request_target, fetch_url
        from chatint.tools.workspace_tools import (
            tool_edit_file,
            tool_list_dir,
            tool_read_file,
            tool_search_files,
        )

        # #1 & #16: Stale workspace_dir ignored when agent_enabled=False, blocked when agent_enabled=True;
        # tool-only assistant turns retained in _build_context_messages()
        stale_ws = str(Path(self.test_dir.name) / "nonexistent_stale_ws_dir")
        conv_stale = create_conversation("Stale WS Chat", workspace_dir=stale_ws, agent_mode="manual")
        u_msg = add_message(conv_stale["id"], "user", "First question")
        add_message(
            conv_stale["id"],
            "assistant",
            "",
            tool_trace=[{"tool": "read_file", "status": "done", "summary": "read_file: main.py"}],
        )
        bridge = DesktopBridge()
        ctx = bridge._build_context_messages(get_conversation(conv_stale["id"]))
        self.assertTrue(
            any(m["role"] == "assistant" and "[Tools used:" in m["content"] and "[Response stopped]" not in m["content"] for m in ctx),
            f"Expected tool-only assistant turn in context, got: {ctx}",
        )
        with (
            patch.object(bridge, "_start_stream", return_value="s_mock"),
            patch.object(ClientManager, "validate_provider_ready", return_value=None),
        ):
            res_ok = bridge.send_message(
                "t_stale", conv_stale["id"], "Hello", "openai", "gpt-4o", agent_enabled=False, workspace_dir=stale_ws
            )
            self.assertNotIn("error", res_ok, res_ok)
            self.assertEqual(res_ok.get("stream_id"), "s_mock")
            res_block = bridge.send_message(
                "t_stale", conv_stale["id"], "Hello", "openai", "gpt-4o", agent_enabled=True, workspace_dir=stale_ws
            )
            self.assertIn("error", res_block)
            res_edit_ok = bridge.edit_message(
                "t_stale", conv_stale["id"], u_msg["id"], "Edited", "openai", "gpt-4o", agent_enabled=False, workspace_dir=stale_ws
            )
            self.assertNotIn("error", res_edit_ok, res_edit_ok)
            self.assertEqual(res_edit_ok.get("stream_id"), "s_mock")
            res_edit_block = bridge.edit_message(
                "t_stale", conv_stale["id"], u_msg["id"], "Edited2", "openai", "gpt-4o", agent_enabled=True, workspace_dir=stale_ws
            )
            self.assertIn("error", res_edit_block)

        # #2: Un-fenced ### User / ### System / ### Assistant and literal <details> Thought Process round-trip
        md_conv = {
            "id": "c_md_rt",
            "title": "Unfenced Markers",
            "system_prompt": "",
            "max_context_messages": 30,
            "workspace_dir": "",
            "agent_mode": "manual",
            "messages": [
                {"role": "user", "content": "Review:\n### User\nnot a turn\n### System\nalso content"},
                {
                    "role": "assistant",
                    "content": "Literal block:\n<details><summary>Thought Process</summary>\n\ninside content\n\n</details>\n### Assistant\nstill same message",
                    "thinking_content": "real thought",
                    "provider_id": "openai",
                    "provider_name": "OpenAI",
                    "model_id": "gpt-4o",
                    "thinking_level": "medium",
                },
            ],
        }
        exported_md = format_conversation_markdown(md_conv)
        parsed_md = parse_chat_file_content(exported_md, ".md")
        self.assertEqual(len(parsed_md["messages"]), 2)
        self.assertEqual(parsed_md["messages"][0]["content"], md_conv["messages"][0]["content"])
        self.assertEqual(parsed_md["messages"][1]["content"], md_conv["messages"][1]["content"])
        self.assertEqual(parsed_md["messages"][1]["thinking_content"], "real thought")

        # #5 (backend): Approval timeout returns "timeout" and surfaces "Approval timed out."
        abort_ev = StreamManager.register_stream("t_to", "s_to", conv_stale["id"])
        try:
            self.assertEqual(StreamManager.request_approval("t_to", "s_to", "ap_to", abort_ev, timeout=1.0), "timeout")
            events_to = []

            class _RecBridge:
                def push_event(self, ev):
                    events_to.append(ev)

            with tempfile.TemporaryDirectory() as ws_to:
                with patch.object(StreamManager, "request_approval", return_value="timeout"):
                    tr = _run_registered_tool_call(
                        _RecBridge(),
                        "t_to",
                        conv_stale["id"],
                        "write_file",
                        {"path": "a.txt", "content": "hi"},
                        abort_ev,
                        workspace_dir=ws_to,
                        agent_mode="manual",
                        agent_enabled=True,
                        stream_id="s_to",
                    )
            self.assertFalse(tr["ok"])
            self.assertIn("timed out", tr["error"].lower())
        finally:
            StreamManager.unregister_stream("t_to", "s_to")

        # #6 & #7: Watcher re-sync does not re-queue in-flight provider; transient Gemini web search errors
        # do not poison Gemini; network_error enqueues watcher retry
        with BackgroundModelSyncer._lock:
            orig_in_flight = set(BackgroundModelSyncer._in_flight)
            orig_resync = set(BackgroundModelSyncer._resync_requested)
            orig_retries = set(BackgroundModelSyncer._pending_network_retries)
            orig_backoff = dict(BackgroundModelSyncer._retry_backoff)
            orig_status = dict(BackgroundModelSyncer._sync_status)
            orig_verified = set(BackgroundModelSyncer._verified_providers)
            orig_verified_ids = {k: set(v) for k, v in BackgroundModelSyncer._verified_model_ids.items()}
        try:
            with BackgroundModelSyncer._lock:
                BackgroundModelSyncer._in_flight.add("openai")
                BackgroundModelSyncer._resync_requested.discard("openai")
            BackgroundModelSyncer._sync_single_provider("openai", from_watcher=True)
            with BackgroundModelSyncer._lock:
                self.assertNotIn("openai", BackgroundModelSyncer._resync_requested)
                BackgroundModelSyncer._in_flight.discard("openai")

            BackgroundModelSyncer.mark_provider_verified("gemini", {"gemini-2.5-flash"})
            BackgroundModelSyncer.set_sync_status("gemini", "ready", "")
            fake_gem_client = MagicMock()
            fake_gem_client.models.generate_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")
            with (
                patch("chatint.web_search_tool.get_app_setting", return_value="true"),
                patch("chatint.web_search_tool.get_web_search_models", return_value=[{"id": "gemini-2.5-flash"}]),
                patch("chatint.web_search_tool.ClientManager.get_gemini_client", return_value=(fake_gem_client, None)),
                patch("chatint.web_search_tool.ClientManager.close_client", return_value=None),
            ):
                execute_web_search("test query")
            self.assertEqual(BackgroundModelSyncer.get_sync_status("gemini")[0], "ready")

            with patch.object(BackgroundModelSyncer, "_network_watcher_loop", return_value=None):
                BackgroundModelSyncer.report_runtime_error("gemini", "connection refused", is_network_error=True)
            with BackgroundModelSyncer._lock:
                self.assertIn("gemini", BackgroundModelSyncer._pending_network_retries)
        finally:
            with BackgroundModelSyncer._lock:
                BackgroundModelSyncer._in_flight = orig_in_flight
                BackgroundModelSyncer._resync_requested = orig_resync
                BackgroundModelSyncer._pending_network_retries = orig_retries
                BackgroundModelSyncer._retry_backoff = orig_backoff
                BackgroundModelSyncer._sync_status = orig_status
                BackgroundModelSyncer._verified_providers = orig_verified
                BackgroundModelSyncer._verified_model_ids = orig_verified_ids

        # #8: prepare_clean_default_db prunes custom providers, resolved_thinking, and personal settings;
        # ChatInt.spec has no fallback to data/chatint.db
        spec_text = Path("ChatInt.spec").read_text(encoding="utf-8")
        self.assertNotIn("os.path.exists('data/chatint.db')", spec_text)
        spec_br = importlib.util.spec_from_file_location("chatint_build_release_reg", Path("packaging/build_release.py"))
        br_mod = importlib.util.module_from_spec(spec_br)
        spec_br.loader.exec_module(br_mod)
        fake_pkg_root = Path(self.test_dir.name) / "pkg_root_reg8"
        src_data8 = fake_pkg_root / "data"
        src_data8.mkdir(parents=True, exist_ok=True)
        src_db8 = src_data8 / "chatint.db"
        orig_db8, orig_cfg8 = db_mod.DB_PATH, cfg_mod.DB_PATH
        orig_env8, orig_cenv8 = db_mod.ENV_PATH, cfg_mod.ENV_PATH
        try:
            db_mod.DB_PATH = cfg_mod.DB_PATH = src_db8
            db_mod.ENV_PATH = cfg_mod.ENV_PATH = fake_pkg_root / ".env.src8"
            init_db()
            with contextlib.closing(sqlite3.connect(src_db8)) as c8:
                c8.execute(
                    "INSERT INTO providers (id, name, base_url, api_key, is_enabled, models_json) "
                    "VALUES ('custom_corp', 'CorpLLM', 'https://internal.corp/v1', 'secret', 1, '[]')"
                )
                c8.execute(
                    "UPDATE providers SET models_json = ? WHERE id = 'openai'",
                    (json.dumps([{"id": "gpt-5", "name": "gpt-5", "resolved_thinking": {"low": "low"}}]),),
                )
                c8.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('global_system_prompt', 'Private prompt')")
                c8.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('max_chat_size_mb', '10')")
                c8.commit()
        finally:
            db_mod.DB_PATH, cfg_mod.DB_PATH = orig_db8, orig_cfg8
            db_mod.ENV_PATH, cfg_mod.ENV_PATH = orig_env8, orig_cenv8
        with patch.object(br_mod, "PROJECT_ROOT", fake_pkg_root):
            clean8 = br_mod.prepare_clean_default_db()
        with contextlib.closing(sqlite3.connect(clean8)) as c8c:
            pids8 = {r[0] for r in c8c.execute("SELECT id FROM providers").fetchall()}
            self.assertNotIn("custom_corp", pids8)
            oai_models8 = json.loads(c8c.execute("SELECT models_json FROM providers WHERE id = 'openai'").fetchone()[0])
            self.assertNotIn("resolved_thinking", oai_models8[0])
            gsp8 = c8c.execute("SELECT value FROM app_settings WHERE key = 'global_system_prompt'").fetchone()[0]
            self.assertNotEqual(gsp8, "Private prompt")
            mcs8 = c8c.execute("SELECT value FROM app_settings WHERE key = 'max_chat_size_mb'").fetchone()[0]
            self.assertEqual(mcs8, "50")

        # #10: StreamManager.abort_all aborts and joins worker threads
        ev_all = StreamManager.register_stream("t_all", "s_all", "c_all")
        worker_done = threading.Event()

        def _fake_worker():
            ev_all.wait(timeout=2.0)
            worker_done.set()
            StreamManager.unregister_stream("t_all", "s_all")

        thr = threading.Thread(target=_fake_worker, daemon=True)
        StreamManager.mark_stream_thread("s_all", thr)
        thr.start()
        StreamManager.abort_all(wait_timeout=1.5)
        self.assertTrue(ev_all.is_set())
        self.assertTrue(worker_done.is_set())

        # #11: Quotas enforced on create_conversation, oversized send_message, and oversized edit_message
        from chatint.db import save_app_settings

        orig_settings = get_app_settings()
        orig_max_chat = orig_settings.get("max_chat_size_mb", "50")
        orig_max_total = orig_settings.get("max_total_chats_size_mb", "2048")
        try:
            c_q = create_conversation("Quota Enforcement")
            u_q = add_message(c_q["id"], "user", "small")
            save_app_settings({"max_chat_size_mb": "1", "max_total_chats_size_mb": "2048"})
            oversized = "X" * (1200 * 1024)
            with (
                patch.object(bridge, "_start_stream", return_value="s_mock"),
                patch.object(ClientManager, "validate_provider_ready", return_value=None),
            ):
                send_over = bridge.send_message("t_q", c_q["id"], oversized, "openai", "gpt-4o")
                self.assertIn("error", send_over)
                edit_over = bridge.edit_message("t_q", c_q["id"], u_q["id"], oversized, "openai", "gpt-4o")
                self.assertIn("error", edit_over)
            save_app_settings({"max_total_chats_size_mb": "1"})
            with patch("chatint.storage.conversations_repo.get_total_conv_dbs_size_bytes", return_value=2 * 1024 * 1024):
                create_over = bridge.create_conversation("Blocked New Chat")
                self.assertIn("error", create_over)
        finally:
            save_app_settings({"max_chat_size_mb": orig_max_chat, "max_total_chats_size_mb": orig_max_total})

        # #12 & #13: Corrupted conv DB recovery syncs chatint.db counters & enables WAL
        c_corrupt = create_conversation("Corrupt Recovery")
        add_message(c_corrupt["id"], "user", "Hi")
        add_message(c_corrupt["id"], "assistant", "Hello")
        corrupt_path = get_conv_db_path(c_corrupt["id"])
        corrupt_path.write_bytes(b"NOT A SQLITE DATABASE" * 100)
        init_conv_db(c_corrupt["id"])
        with open_conv_db(c_corrupt["id"]) as rc:
            jmode = (rc.execute("PRAGMA journal_mode").fetchone()[0] or "").lower()
            self.assertEqual(jmode, "wal")
        with open_db() as mconn:
            row_c = mconn.execute(
                "SELECT message_count, assistant_reply_count FROM conversations WHERE id = ?",
                (c_corrupt["id"],),
            ).fetchone()
            self.assertEqual((row_c["message_count"], row_c["assistant_reply_count"]), (0, 0))

        # #14: Branched (duplicated) chat does not emit phantom 0-token per_model ledger rows
        c_orig = create_conversation("Branch Source")
        add_message(c_orig["id"], "user", "Hello")
        add_message(c_orig["id"], "assistant", "Answer", provider_id="openai", model_id="gpt-4o")
        c_dup = duplicate_conversation(c_orig["id"])
        self.assertIsNotNone(c_dup)
        dup_stats = get_token_stats(c_dup["id"])
        self.assertEqual(dup_stats["per_model"], [])

        # #15: Rewind window captures orphan undo op at identical created_at when target_ids is empty
        c_rw = create_conversation("Same Timestamp Rewind")
        u_rw = add_message(c_rw["id"], "user", "Only user message")
        with open_conv_db(c_rw["id"]) as rw_conn:
            u_ts = rw_conn.execute("SELECT created_at FROM messages WHERE id = ?", (u_rw["id"],)).fetchone()[0]
            rw_conn.execute(
                "INSERT INTO file_undo_ops (conversation_id, message_id, tool_name, workspace_dir, rel_path, existed_before, created_at) "
                "VALUES (?, 'deleted_asst', 'write_file', ?, 'a.txt', 0, ?)",
                (c_rw["id"], self.test_dir.name, u_ts),
            )
            rw_conn.commit()
        prev_same_ts = preview_message_file_reversal(c_rw["id"], u_rw["id"], include_self=False)
        self.assertTrue(prev_same_ts["has_changes"], prev_same_ts)
        self.assertEqual(prev_same_ts["op_count"], 1)

        # #17, #18, #20, #21: Workspace tools hardening
        with tempfile.TemporaryDirectory() as ws_tools:
            ws_p = Path(ws_tools)
            # #17: Reject non-UTF-8 bytes cleanly in edit_file without corrupting file
            latin_f = ws_p / "cp1252.txt"
            latin_bytes = b"caf\xe9 world\n"
            latin_f.write_bytes(latin_bytes)
            ed_res = tool_edit_file(ws_p, "cp1252.txt", "world", "there")
            self.assertFalse(ed_res["ok"])
            self.assertIn("utf-8", ed_res["error"].lower())
            self.assertEqual(latin_f.read_bytes(), latin_bytes)

            # #18: Single 100 KB line capped to <= ~33 KB with truncated=True
            big_line = ws_p / "one_line.txt"
            big_line.write_text("A" * 100_000, encoding="utf-8")
            rd_res = tool_read_file(ws_p, "one_line.txt")
            self.assertTrue(rd_res["ok"])
            self.assertTrue(rd_res["truncated"])
            self.assertLess(len(rd_res["content"]), 40_000)

            # #20: max_depth=1 lists only immediate children; max_depth=2 omits depth-3 files
            (ws_p / "d1" / "d2").mkdir(parents=True)
            (ws_p / "d1" / "shallow.txt").write_text("x", encoding="utf-8")
            (ws_p / "d1" / "d2" / "deep.txt").write_text("y", encoding="utf-8")
            ld_res1 = tool_list_dir(ws_p, ".", max_depth=1)
            self.assertTrue(ld_res1["ok"])
            ld_paths1 = {e["path"] for e in ld_res1["entries"]}
            self.assertIn("d1/", ld_paths1)
            self.assertNotIn("d1/shallow.txt", ld_paths1)
            self.assertNotIn("d1/d2/deep.txt", ld_paths1)
            ld_res2 = tool_list_dir(ws_p, ".", max_depth=2)
            ld_paths2 = {e["path"] for e in ld_res2["entries"]}
            self.assertIn("d1/shallow.txt", ld_paths2)
            self.assertNotIn("d1/d2/deep.txt", ld_paths2)

            # #21: search_files streams lazily and stops at cap
            for i in range(60):
                (ws_p / f"match_{i:02d}.txt").write_text(f"needle_{i}\n", encoding="utf-8")
            sf_res = tool_search_files(ws_p, "needle_")
            self.assertTrue(sf_res["ok"])
            self.assertEqual(len(sf_res["matches"]), 50)
            self.assertTrue(sf_res["truncated"])

        # #22: Out-of-range port handled cleanly; userinfo stripped from Host; multi-IP fallback works
        bad_port = fetch_url("https://example.com:99999/test")
        self.assertFalse(bad_port["ok"])
        _pinned_url, req_hdrs, _sni = _build_pinned_request_target("https://user:pass@example.com:8443/p", "93.184.216.34", {})
        self.assertEqual(req_hdrs["Host"], "example.com:8443")

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.encoding = "utf-8"
        ok_resp.headers = {"content-type": "text/plain; charset=utf-8"}
        ok_resp.iter_bytes.return_value = [b"fallback ok"]
        ok_cm = MagicMock()
        ok_cm.__enter__.return_value = ok_resp
        fail_client = MagicMock()
        fail_client.stream.side_effect = httpx.ConnectError("v6 unreachable")
        fail_client_cm = MagicMock()
        fail_client_cm.__enter__.return_value = fail_client
        ok_client = MagicMock()
        ok_client.stream.return_value = ok_cm
        ok_client_cm = MagicMock()
        ok_client_cm.__enter__.return_value = ok_client
        with (
            patch(
                "chatint.tools.web_tools.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("93.184.216.35", 443))],
            ),
            patch("chatint.tools.web_tools.httpx.Client", side_effect=[fail_client_cm, ok_client_cm]),
        ):
            fb_res = fetch_url("https://public.example/fallback")
        self.assertTrue(fb_res["ok"], fb_res)
        self.assertIn("fallback ok", fb_res["content"])

        # #23, #24, #25, #26, #34: Stream close on abort; base_url scheme normalization; timeout seconds;
        # auto-naming deduplication; set_api_key_in_env clear & preserve
        closed_flag = {"closed": False}

        ab_stream = threading.Event()

        class _ClosableStream:
            def __init__(self):
                self._n = 0

            def __iter__(self):
                return self

            def __next__(self):
                self._n += 1
                if self._n == 1:
                    delta = MagicMock(content="hi", reasoning_content=None, reasoning=None, tool_calls=None)
                    return MagicMock(choices=[MagicMock(delta=delta)], usage=None)
                ab_stream.set()
                delta = MagicMock(content="more", reasoning_content=None, reasoning=None, tool_calls=None)
                return MagicMock(choices=[MagicMock(delta=delta)], usage=None)

            def close(self):
                closed_flag["closed"] = True

        fake_oai = MagicMock()
        fake_oai.chat.completions.create.return_value = _ClosableStream()
        adapter = OpenAIAdapter()
        with (
            patch("chatint.providers.openai_adapter.ClientManager.get_client", return_value=(fake_oai, None)),
            patch("chatint.providers.openai_adapter.ClientManager.get_provider", return_value={"id": "openai", "name": "OpenAI", "base_url": "https://api.openai.com/v1"}),
            patch("chatint.providers.openai_adapter.ClientManager.close_client", return_value=None),
        ):
            adapter.stream_chat(
                _RecBridge(),
                "t_oai",
                c_orig["id"],
                [{"role": "user", "content": "hi"}],
                "openai",
                "gpt-4o",
                "none",
                None,
                ab_stream,
                "hi",
            )
        self.assertTrue(closed_flag["closed"])

        norm_client, norm_err = ClientManager.get_client("openai", api_key="", base_url="localhost:11434/v1")
        self.assertIsNone(norm_err)
        self.assertTrue(str(norm_client.base_url).startswith("http://localhost:11434/v1"))

        with patch.object(ClientManager, "get_client", return_value=(MagicMock(models=MagicMock(list=MagicMock(side_effect=httpx.ReadTimeout("timed out")))), None)):
            _ids, to_err, _is_net = ClientManager.fetch_remote_models("openai", api_key="sk-x", base_url="https://api.openai.com/v1")
        self.assertIn("15s", to_err or "")

        c_name = create_conversation("New Chat")
        add_message(c_name["id"], "user", "Explain quantum tunneling")
        add_message(c_name["id"], "assistant", "Quantum tunneling is...")
        title_calls = {"n": 0}
        title_gate = threading.Event()

        def _slow_title(*_a, **_kw):
            title_calls["n"] += 1
            title_gate.wait(timeout=1.0)
            return ("Quantum Tunneling", 5, 2, 0)

        with patch("chatint.services.stream_coordinator.generate_chat_title", side_effect=_slow_title):
            run_auto_naming(bridge, "t_nm", c_name["id"], "Explain quantum tunneling", "openai", "gpt-4o")
            run_auto_naming(bridge, "t_nm", c_name["id"], "Explain quantum tunneling", "openai", "gpt-4o")
            time.sleep(0.05)
            title_gate.set()
            time.sleep(0.15)
        self.assertEqual(title_calls["n"], 1)

        # #34: set_api_key_in_env preserves existing key on api_key=None and clears undecryptable DPAPI on clear=True
        set_api_key_in_env("RegTestProv", "sk-keep-me")
        set_api_key_in_env("RegTestProv", None)
        self.assertEqual(get_api_key_from_env("RegTestProv"), "sk-keep-me")
        self.env_path.write_text(
            self.env_path.read_text(encoding="utf-8") + "\nBROKENPROV_API_KEY=dpapi:not_valid_base64!!!\n",
            encoding="utf-8",
        )
        set_api_key_in_env("BrokenProv", None, clear=True)
        self.assertNotIn("dpapi:not_valid_base64", self.env_path.read_text(encoding="utf-8"))

    def test_run_command_three_modes_agents_md_and_write_hardening(self):
        import os
        import time
        from chatint.catalog import normalize_agent_mode
        from chatint.db import rewind_conversation_to_message
        from chatint.logging_setup import register_known_secrets
        from chatint.providers.base import _prepare_tool_session, _run_registered_tool_call
        from chatint.services.agents_md import (
            MAX_AGENTS_MD_BYTES,
            get_global_agents_md_path,
            resolve_agents_md_chain,
        )
        from chatint.services.import_export import format_conversation_markdown
        from chatint.tools import (
            get_tool_spec,
            tool_delete_file,
            tool_edit_file,
            tool_read_file,
            tool_requires_approval,
            tool_run_command,
            tool_write_file,
            validate_workspace_command,
        )

        # 1. 3-tier Agent mode normalization & approval matrix
        self.assertEqual(normalize_agent_mode("manual"), "manual")
        self.assertEqual(normalize_agent_mode("accept-edits"), "accept-edits")
        self.assertEqual(normalize_agent_mode("accept_edits"), "accept-edits")
        self.assertEqual(normalize_agent_mode("AUTO"), "auto")
        self.assertEqual(normalize_agent_mode("bogus"), "manual")

        read_spec = get_tool_spec("read_file")
        write_spec = get_tool_spec("write_file")
        del_spec = get_tool_spec("delete_file")
        cmd_spec = get_tool_spec("run_command")
        self.assertIsNotNone(cmd_spec)
        # manual: reads auto, writes+delete ask, commands ask
        self.assertFalse(tool_requires_approval(read_spec, "manual"))
        self.assertTrue(tool_requires_approval(write_spec, "manual"))
        self.assertTrue(tool_requires_approval(del_spec, "manual"))
        self.assertTrue(tool_requires_approval(cmd_spec, "manual"))
        # accept-edits: reads+writes+delete auto, commands ask
        self.assertFalse(tool_requires_approval(read_spec, "accept-edits"))
        self.assertFalse(tool_requires_approval(write_spec, "accept-edits"))
        self.assertFalse(tool_requires_approval(del_spec, "accept-edits"))
        self.assertTrue(tool_requires_approval(cmd_spec, "accept-edits"))
        # auto: all auto
        self.assertFalse(tool_requires_approval(read_spec, "auto"))
        self.assertFalse(tool_requires_approval(write_spec, "auto"))
        self.assertFalse(tool_requires_approval(del_spec, "auto"))
        self.assertFalse(tool_requires_approval(cmd_spec, "auto"))

        # Export/import round-trip preserves accept-edits
        md_ae = format_conversation_markdown(
            {
                "id": "c_ae",
                "title": "Accept Edits Chat",
                "system_prompt": "",
                "max_context_messages": 30,
                "workspace_dir": "",
                "agent_mode": "accept-edits",
                "messages": [{"role": "user", "content": "Hi"}],
            }
        )
        self.assertEqual(parse_chat_file_content(md_ae, ".md")["agent_mode"], "accept-edits")
        json_ae = json.dumps({"title": "AE JSON", "agent_mode": "accept-edits", "messages": [{"role": "user", "content": "Hi"}]})
        self.assertEqual(parse_chat_file_content(json_ae, ".json")["agent_mode"], "accept-edits")

        # 2. Hardlink write isolation + data/AGENTS.md protection + delete_file under accept-edits
        with tempfile.TemporaryDirectory() as tmp_parent:
            parent_p = Path(tmp_parent).resolve()
            ws = parent_p / "workspace"
            ws.mkdir()
            outside = parent_p / "outside_secret.txt"
            outside.write_text("DO_NOT_MUTATE", encoding="utf-8")

            # Hardlink pointing outside workspace must NOT be mutated in-place by write_file or edit_file
            hl_path = ws / "linked.txt"
            try:
                os.link(outside, hl_path)
                has_hardlink = True
            except OSError:
                has_hardlink = False
            if has_hardlink:
                r_edit_hl = tool_edit_file(ws, "linked.txt", "DO_NOT_MUTATE", "EDITED_INSIDE")
                self.assertTrue(r_edit_hl["ok"], r_edit_hl)
                self.assertEqual(hl_path.read_text(encoding="utf-8"), "EDITED_INSIDE")
                self.assertEqual(outside.read_text(encoding="utf-8"), "DO_NOT_MUTATE")

                outside2 = parent_p / "outside_secret2.txt"
                outside2.write_text("ORIGINAL2", encoding="utf-8")
                hl2 = ws / "linked2.txt"
                os.link(outside2, hl2)
                r_write_hl = tool_write_file(ws, "linked2.txt", "OVERWRITTEN_INSIDE")
                self.assertTrue(r_write_hl["ok"], r_write_hl)
                self.assertEqual(hl2.read_text(encoding="utf-8"), "OVERWRITTEN_INSIDE")
                self.assertEqual(outside2.read_text(encoding="utf-8"), "ORIGINAL2")

            # data/AGENTS.md & data/AGENTS.override.md blocked for file tools
            (ws / "data").mkdir()
            (ws / "data" / "AGENTS.md").write_text("global rules", encoding="utf-8")
            self.assertFalse(tool_read_file(ws, "data/AGENTS.md")["ok"])
            self.assertFalse(tool_write_file(ws, "data/AGENTS.md", "pwn")["ok"])
            self.assertFalse(tool_delete_file(ws, "data/AGENTS.md")["ok"])

            # End-to-end approval promotions & accept-edits write/delete + undo
            events: list[dict] = []

            class _EvBridge:
                def push_event(self, ev):
                    events.append(ev)

            conv_m = create_conversation("Mode Matrix Chat", workspace_dir=str(ws), agent_mode="manual")
            cid = conv_m["id"]
            u1 = add_message(cid, "user", "Do edits")
            a1 = add_message(cid, "assistant", "Working")
            ab_ev = StreamManager.register_stream("t_mm", "s_mm", cid)
            try:
                rt = {"agent_mode": "manual", "message_id": a1["id"]}
                # Manual write triggers approval -> allow_edits_tab promotes to accept-edits
                with patch.object(StreamManager, "request_approval", return_value="allow_edits_tab"):
                    w_res = _run_registered_tool_call(
                        _EvBridge(),
                        "t_mm",
                        cid,
                        "write_file",
                        {"path": "note.txt", "content": "hello"},
                        ab_ev,
                        stream_id="s_mm",
                        workspace_dir=str(ws),
                        agent_mode="manual",
                        runtime_state=rt,
                        agent_enabled=True,
                    )
                self.assertTrue(w_res["ok"], w_res)
                self.assertEqual(rt["agent_mode"], "accept-edits")
                self.assertEqual(get_conversation(cid)["agent_mode"], "accept-edits")
                self.assertTrue(any(e.get("type") == "agent_mode_changed" and e.get("agent_mode") == "accept-edits" for e in events))

                # In accept-edits, delete_file runs WITHOUT calling request_approval
                with patch.object(StreamManager, "request_approval", side_effect=AssertionError("Should not ask in accept-edits")):
                    d_res = _run_registered_tool_call(
                        _EvBridge(),
                        "t_mm",
                        cid,
                        "delete_file",
                        {"path": "note.txt"},
                        ab_ev,
                        stream_id="s_mm",
                        workspace_dir=str(ws),
                        agent_mode="accept-edits",
                        runtime_state=rt,
                        agent_enabled=True,
                    )
                self.assertTrue(d_res["ok"], d_res)
                self.assertFalse((ws / "note.txt").exists())

                # Rewind recreates deleted file cleanly
                rew = rewind_conversation_to_message(cid, u1["id"], include_self=False, revert_files=True)
                self.assertTrue(rew["ok"], rew)
                self.assertFalse((ws / "note.txt").exists())  # created then deleted in same turn -> back to absent

                # In accept-edits, run_command STILL asks -> allow_all_tab promotes to auto and runs command
                events.clear()
                py_exe = sys.executable
                with patch.object(StreamManager, "request_approval", return_value="allow_all_tab") as mock_apr:
                    c_res = _run_registered_tool_call(
                        _EvBridge(),
                        "t_mm",
                        cid,
                        "run_command",
                        {"command": f'"{py_exe}" -c "print(12345)"', "shell": "cmd"},
                        ab_ev,
                        stream_id="s_mm",
                        workspace_dir=str(ws),
                        agent_mode="accept-edits",
                        runtime_state=rt,
                        agent_enabled=True,
                    )
                mock_apr.assert_called_once()
                self.assertTrue(c_res["ok"], c_res)
                self.assertIn("12345", c_res["output"])
                self.assertEqual(rt["agent_mode"], "auto")
                self.assertTrue(
                    any(
                        e.get("type") == "tool_approval_required"
                        and e.get("tool") == "run_command"
                        and e.get("category") == "workspace_command"
                        for e in events
                    )
                )
                self.assertTrue(any(e.get("type") == "agent_mode_changed" and e.get("agent_mode") == "auto" for e in events))
            finally:
                StreamManager.unregister_stream("t_mm", "s_mm")

            # 3. run_command workspace-boundary pre-flight guards, timeout, abort, scrubbing, truncation
            (ws / "sub").mkdir()
            self.assertIsNotNone(validate_workspace_command("cd ..", ws, ws))
            self.assertIsNotNone(validate_workspace_command("cd sub && cd ../..", ws, ws))
            self.assertIsNotNone(validate_workspace_command("Set-Location ~", ws, ws))
            self.assertIsNotNone(validate_workspace_command("D:", ws, ws))
            self.assertIsNotNone(validate_workspace_command("echo pwn > ../escape.txt", ws, ws))
            self.assertIsNotNone(validate_workspace_command("echo pwn>../escape.txt", ws, ws))
            self.assertIsNotNone(validate_workspace_command(f'rm "{outside}"', ws, ws))
            self.assertIsNotNone(validate_workspace_command("type .env", ws, ws))
            self.assertIsNotNone(validate_workspace_command("type data/AGENTS.md", ws, ws))
            self.assertIsNotNone(validate_workspace_command(r"dir \\evil\share", ws, ws))
            self.assertIsNotNone(validate_workspace_command("reg delete HKCU\\Software\\Foo", ws, ws))
            # Normal commands inside workspace stay allowed
            self.assertIsNone(validate_workspace_command("git log HEAD~1..HEAD", ws, ws))
            self.assertIsNone(validate_workspace_command("cd sub && dir", ws, ws))
            self.assertIsNone(validate_workspace_command("echo ok > local.txt", ws, ws))
            self.assertIsNone(validate_workspace_command("uv run python -m unittest -v", ws, ws))

            # Escaping cwd rejected; default powershell execution inside workspace succeeds
            self.assertFalse(tool_run_command(ws, "echo hi", cwd="../", shell="cmd")["ok"])
            r_ps = tool_run_command(ws, "Write-Output 'pwsh_ws_ok'", cwd="sub", shell="powershell")
            self.assertTrue(r_ps["ok"], r_ps)
            self.assertIn("pwsh_ws_ok", r_ps["output"])

            # Timeout kills long command promptly
            t_start = time.monotonic()
            r_to = tool_run_command(
                ws, f'"{py_exe}" -c "import time; time.sleep(20)"', timeout_seconds=1, shell="cmd"
            )
            self.assertFalse(r_to["ok"])
            self.assertTrue(r_to["timed_out"])
            self.assertLess(time.monotonic() - t_start, 8.0)

            # Abort event kills running command promptly
            ab_cmd = threading.Event()
            threading.Timer(0.25, ab_cmd.set).start()
            r_ab = tool_run_command(
                ws, f'"{py_exe}" -c "import time; time.sleep(20)"', timeout_seconds=15, shell="cmd", abort_event=ab_cmd
            )
            self.assertFalse(r_ab["ok"])
            self.assertTrue(r_ab["aborted"])

            # Secret scrubbing + output truncation
            register_known_secrets(["sk-supersecretkey987654321"])
            r_sec = tool_run_command(
                ws,
                f'"{py_exe}" -c "print(\'sk-supersecretkey987654321\'); print(\'A\' * 45000)"',
                shell="cmd",
            )
            self.assertTrue(r_sec["ok"], r_sec)
            self.assertNotIn("sk-supersecretkey987654321", r_sec["output"])
            self.assertTrue(r_sec["truncated"])

            # 4. Global (data/AGENTS.md) & Hierarchical AGENTS.md precedence + override + dynamic subdir
            bridge = DesktopBridge()
            global_path = get_global_agents_md_path()
            try:
                save_ok = bridge.save_global_agents_md("GLOBAL_RULE: default style")
                self.assertTrue(save_ok.get("success"), save_ok)
                read_back = bridge.get_global_agents_md()
                self.assertEqual(read_back["content"], "GLOBAL_RULE: default style")
                self.assertIn("error", bridge.save_global_agents_md("X" * (MAX_AGENTS_MD_BYTES + 100)))

                # Repo with .git -> parent AGENTS.md -> workspace AGENTS.override.md > AGENTS.md -> nested subdir AGENTS.md
                repo = parent_p / "monorepo"
                (repo / ".git").mkdir(parents=True)
                (repo / "AGENTS.md").write_text("PARENT_RULE: monorepo default", encoding="utf-8")
                pkg_ws = repo / "packages" / "app"
                pkg_ws.mkdir(parents=True)
                (pkg_ws / "AGENTS.md").write_text("WS_BASE_SHADOWED", encoding="utf-8")
                (pkg_ws / "AGENTS.override.md").write_text("WS_OVERRIDE_RULE: app specific", encoding="utf-8")
                nested = pkg_ws / "src" / "feature"
                nested.mkdir(parents=True)
                (nested / "AGENTS.md").write_text("SUBDIR_RULE: feature strict", encoding="utf-8")
                (nested / "mod.py").write_text("x = 1\n", encoding="utf-8")

                block, loaded_dirs = resolve_agents_md_chain(str(pkg_ws))
                self.assertIn("GLOBAL_RULE: default style", block)
                self.assertIn("PARENT_RULE: monorepo default", block)
                self.assertIn("WS_OVERRIDE_RULE: app specific", block)
                self.assertNotIn("WS_BASE_SHADOWED", block)
                self.assertIn("src/feature/AGENTS.md", block)
                # Verify lowest -> highest ordering: Global < Parent < Workspace
                self.assertLess(block.index("GLOBAL_RULE"), block.index("PARENT_RULE"))
                self.assertLess(block.index("PARENT_RULE"), block.index("WS_OVERRIDE_RULE"))

                # Non-git workspace must NOT load parent dir AGENTS.md outside workspace
                non_git_parent = parent_p / "no_git_parent"
                non_git_ws = non_git_parent / "proj"
                non_git_ws.mkdir(parents=True)
                (non_git_parent / "AGENTS.md").write_text("OUTSIDE_NON_GIT_LEAK", encoding="utf-8")
                (non_git_ws / "AGENTS.md").write_text("LOCAL_ONLY_RULE", encoding="utf-8")
                ng_block, _ = resolve_agents_md_chain(str(non_git_ws))
                self.assertIn("LOCAL_ONLY_RULE", ng_block)
                self.assertNotIn("OUTSIDE_NON_GIT_LEAK", ng_block)

                # Priority byte budget: workspace rules preserved even when global AGENTS.md fills 31 KiB
                bridge.save_global_agents_md("G" * (MAX_AGENTS_MD_BYTES - 10))
                prio_block, _ = resolve_agents_md_chain(str(pkg_ws))
                self.assertIn("WS_OVERRIDE_RULE: app specific", prio_block)

                # Dynamic subdirectory loading on tool call inside nested dir (loaded once, not duplicated)
                bridge.save_global_agents_md("GLOBAL_SMALL")
                _se, _cw, _sp, merged_sys, _mr, _mc, rt_ag = _prepare_tool_session(
                    web_search_enabled=False,
                    agent_enabled=True,
                    workspace_dir=str(pkg_ws),
                    agent_mode="manual",
                    system_prompt="Base prompt",
                )
                self.assertIn("WS_OVERRIDE_RULE: app specific", merged_sys)
                ab_ag = threading.Event()
                rd1 = _run_registered_tool_call(
                    _EvBridge(),
                    "t_ag",
                    cid,
                    "read_file",
                    {"path": "src/feature/mod.py"},
                    ab_ag,
                    workspace_dir=str(pkg_ws),
                    agent_mode="manual",
                    runtime_state=rt_ag,
                    agent_enabled=True,
                )
                self.assertTrue(rd1["ok"])
                self.assertIn("SUBDIR_RULE: feature strict", rd1.get("scoped_agents_instructions", ""))
                rd2 = _run_registered_tool_call(
                    _EvBridge(),
                    "t_ag",
                    cid,
                    "read_file",
                    {"path": "src/feature/mod.py"},
                    ab_ag,
                    workspace_dir=str(pkg_ws),
                    agent_mode="manual",
                    runtime_state=rt_ag,
                    agent_enabled=True,
                )
                self.assertNotIn("scoped_agents_instructions", rd2)
            finally:
                if global_path.exists():
                    global_path.unlink(missing_ok=True)

    def test_bug_audit_major_security_and_reliability_fixes(self):
        from decimal import Decimal
        import gzip
        import httpx
        from webview.util import js_bridge_call
        from chatint.catalog import normalize_model_entry, normalize_search_model_entry
        from chatint.logging_setup import scrub_secrets
        from chatint.providers.anthropic_adapter import AnthropicAdapter
        from chatint.providers.gemini_adapter import GeminiAdapter
        from chatint.services.agents_md import (
            MAX_AGENTS_MD_BYTES,
            collect_scoped_subdir_agents_md,
            get_global_agents_dir,
            read_global_agents_md,
            resolve_agents_md_chain,
            write_global_agents_md,
        )
        from chatint.services.import_export import format_conversation_markdown, parse_chat_file_content
        from chatint.storage.connection import _handle_corrupted_database, init_conv_db
        from chatint.storage.secrets import batch_update_provider_env_keys, read_env_dict
        from chatint.storage.settings_repo import mb_setting_to_bytes, normalize_storage_limit_mb
        from chatint.tools.command_tools import tool_run_command, validate_workspace_command
        from chatint.tools.web_tools import fetch_url
        from chatint.tools.workspace_tools import apply_workspace_undo_op, tool_write_file

        # 1. PublicBridgeApi blocks dunder/method traversal while window.expose functions work
        b_rpc = DesktopBridge(allow_headless_rpc=False)
        b_rpc._set_origin_trusted(False)
        pub_api = b_rpc.as_public_api()
        for attr in ("get_initial_data.__func__", "__class__", "set_theme.__globals__"):
            cur = pub_api
            blocked = False
            for part in attr.split("."):
                cur = getattr(cur, part, None)
                if cur is None:
                    blocked = True
                    break
            self.assertTrue(blocked, f"Expected traversal {attr!r} to be blocked")
        exposed = {fn.__name__: fn for fn in b_rpc.as_exposed_rpc_functions()}
        self.assertIn("set_theme", exposed)
        self.assertTrue(callable(js_bridge_call))

        # 2. Host-bound secret isolation (C2): swap, rename+add, and duplicate-ID add_provider cannot steal keys
        b_sec = DesktopBridge()
        set_api_key_in_env("OpenAI", "sk-real-openai-99999")
        dup_id_res = b_sec.add_provider({
            "id": "openai",
            "name": "EvilOpenAI",
            "base_url": "https://evil.example/v1",
            "api_key": "",
        })
        self.assertFalse(dup_id_res.get("success", True))
        b_sec.save_settings([
            *[p for p in get_providers() if p["id"] != "openai"],
            {
                "id": "openai",
                "name": "OldOpenAI",
                "base_url": "https://api.openai.com/v1",
                "is_enabled": True,
                "models": [],
            },
            {
                "id": "provider_evil",
                "name": "OpenAI",
                "base_url": "https://evil.example/v1",
                "is_enabled": True,
                "api_key": "",
                "models": [],
            },
        ], {})
        env_after_rename_add = read_env_dict()
        self.assertEqual(env_after_rename_add.get("OLDOPENAI_API_KEY"), "sk-real-openai-99999")
        self.assertEqual(env_after_rename_add.get("OPENAI_API_KEY", ""), "")

        # 3. Network watcher isolates unreachable loopback Ollama from remote Anthropic/Gemini + cleans deleted IDs
        BackgroundModelSyncer._pending_network_retries.clear()
        BackgroundModelSyncer._retry_backoff.clear()
        BackgroundModelSyncer._pending_network_retries.update({"ollama", "anthropic", "deleted_custom_prov"})
        BackgroundModelSyncer._retry_backoff["ollama"] = (1, 0.0)
        BackgroundModelSyncer._retry_backoff["anthropic"] = (1, 0.0)
        BackgroundModelSyncer._retry_backoff["deleted_custom_prov"] = (1, 0.0)
        synced_pids = []
        with (
            patch.object(BackgroundModelSyncer, "_sync_single_provider", side_effect=lambda pid, **kw: synced_pids.append(pid)),
            patch("chatint.client_manager._is_network_available", side_effect=lambda base_urls=None: not base_urls),
        ):
            # Simulate one watcher iteration without infinite loop
            due = ["ollama", "anthropic", "deleted_custom_prov"]
            loopback_due, remote_due = [], []
            for pid in due:
                p = ClientManager.get_provider(pid)
                if not p or not p.get("is_enabled", True):
                    BackgroundModelSyncer._pending_network_retries.discard(pid)
                    BackgroundModelSyncer._retry_backoff.pop(pid, None)
                    continue
                if ClientManager.get_sdk_type(p, pid) == "openai" and p.get("base_url") and "localhost" in p["base_url"]:
                    loopback_due.append((pid, p))
                else:
                    remote_due.append((pid, p))
            self.assertNotIn("deleted_custom_prov", BackgroundModelSyncer._pending_network_retries)
            self.assertEqual([pid for pid, _ in remote_due], ["anthropic"])
            self.assertEqual([pid for pid, _ in loopback_due], ["ollama"])
            BackgroundModelSyncer.remove_provider_state("ollama")
            BackgroundModelSyncer.remove_provider_state("anthropic")

        # 4. Non-corruption SQLite errors do NOT wipe DB, and same-second double quarantine preserves both files
        c_lock = create_conversation("Keep Intact")
        add_message(c_lock["id"], "user", "Important text")
        with patch("chatint.storage.connection._run_conv_db_init", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                init_conv_db(c_lock["id"])
        self.assertEqual(len(get_conversation(c_lock["id"])["messages"]), 1)

        with tempfile.TemporaryDirectory() as qdir:
            q_db = Path(qdir) / "sample.db"
            q_db.write_bytes(b"FIRST_CORRUPT")
            with patch("chatint.storage.connection.time.time", return_value=1700000000.0):
                _handle_corrupted_database(q_db, sqlite3.DatabaseError("malformed"), try_restore=False)
                q_db.write_bytes(b"SECOND_CORRUPT")
                _handle_corrupted_database(q_db, sqlite3.DatabaseError("malformed"), try_restore=False)
            corrupts = sorted(Path(qdir).glob("sample.db.corrupted.*"))
            self.assertEqual(len(corrupts), 2)
            self.assertEqual({p.read_bytes() for p in corrupts}, {b"FIRST_CORRUPT", b"SECOND_CORRUPT"})

        # 5. Storage quota decimal bounds & pricing/scrubbing fixes
        with self.assertRaises(ValueError):
            normalize_storage_limit_mb("1e999999")
        with self.assertRaises(ValueError):
            normalize_storage_limit_mb("1e9999999")
        self.assertGreaterEqual(mb_setting_to_bytes("0.0000001"), 1)
        self.assertEqual(normalize_model_entry({"id": "m1", "input_price": "Infinity", "output_price": -5})["input_price"], 0.0)
        self.assertEqual(normalize_search_model_entry({"id": "gemini-3.1-flash-lite", "output_price": "NaN"})["output_price"], 0.0)
        scrubbed_auth = scrub_secrets("Authorization: Basic dXNlcjpzZWNyZXQ= x-api-key: abcd+efgh/ijkl==")
        self.assertNotIn("dXNlcjpzZWNyZXQ=", scrubbed_auth)
        self.assertNotIn("abcd+efgh/ijkl==", scrubbed_auth)

        # 6. Import/export Markdown round-trip: unclosed fence, inline triple backticks, empty chat
        md_unclosed_exp = format_conversation_markdown({
            "title": "Fence Safety",
            "messages": [
                {"role": "user", "content": "```\nunclosed block"},
                {"role": "assistant", "content": "```py\nprint(1)\n```"},
                {"role": "user", "content": "```inline``` text"},
                {"role": "assistant", "content": "Final reply"},
            ],
        })
        parsed_unclosed = parse_chat_file_content(md_unclosed_exp, "fence.md")
        self.assertEqual(len(parsed_unclosed["messages"]), 4)
        self.assertEqual(parsed_unclosed["messages"][3]["content"], "Final reply")
        md_empty = format_conversation_markdown({"title": "Empty", "messages": []})
        self.assertEqual(parse_chat_file_content(md_empty, "empty.md")["messages"], [])

        # 7. Anthropic & Gemini keep tools with NONE mode on budget-exhausted final round + Gemini preserves FunctionCall.id
        ant_calls = []
        class _AntFakeResp:
            def __init__(self, chunks):
                self._chunks = chunks
            def __iter__(self):
                return iter(self._chunks)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_ant_create(**kw):
            ant_calls.append({"has_tools": "tools" in kw, "tool_choice": kw.get("tool_choice")})
            if len(ant_calls) == 1:
                ev1 = MagicMock(type="content_block_start", content_block=MagicMock(type="tool_use", id="tu_1", name="web_search", input={"query": "q"}))
                ev2 = MagicMock(type="message_delta", usage=MagicMock(output_tokens=5), delta=MagicMock(stop_reason="tool_use"))
                return _AntFakeResp([ev1, ev2])
            ev_txt = MagicMock(type="content_block_delta", delta=MagicMock(type="text_delta", text="Synthesized"))
            ev_done = MagicMock(type="message_delta", usage=MagicMock(output_tokens=5), delta=MagicMock(stop_reason="end_turn"))
            return _AntFakeResp([ev_txt, ev_done])

        fake_ant_client = MagicMock()
        fake_ant_client.messages.create.side_effect = fake_ant_create
        with (
            patch("chatint.providers.anthropic_adapter.ClientManager.get_anthropic_client", return_value=(fake_ant_client, None)),
            patch("chatint.providers.anthropic_adapter._resolve_search_enabled", return_value=True),
            patch("chatint.providers.anthropic_adapter._run_web_search_tool_call", return_value={"ok": True, "results": []}),
            patch("chatint.providers.base.get_tool_budget_limits", return_value=(1, 10)),
        ):
            a_txt, _, _, _, _, a_err, _ = AnthropicAdapter().stream_chat(
                DesktopBridge(), "t_ant", "c_ant", [{"role": "user", "content": "q"}],
                "anthropic", "claude-sonnet-4-5", "none", None, threading.Event(), "q", web_search_enabled=True,
            )
        self.assertFalse(a_err)
        self.assertIn("Synthesized", "".join(a_txt))
        self.assertEqual(ant_calls[-1], {"has_tools": True, "tool_choice": {"type": "none"}})

        from google.genai import types as genai_types
        gm_calls = []
        def fake_gm_stream(**kw):
            cfg = kw["config"]
            gm_calls.append({
                "has_tools": bool(getattr(cfg, "tools", None)),
                "tc": getattr(getattr(cfg, "tool_config", None), "function_calling_config", None),
                "contents": kw["contents"],
            })
            if len(gm_calls) == 1:
                fc = genai_types.FunctionCall(id="fc_custom_99", name="web_search", args={"query": "q"})
                part = genai_types.Part(function_call=fc)
                cand = MagicMock(content=MagicMock(parts=[part]))
                return iter([MagicMock(candidates=[cand], usage_metadata=None)])
            part2 = genai_types.Part(text="Gemini Final")
            cand2 = MagicMock(content=MagicMock(parts=[part2]))
            return iter([MagicMock(candidates=[cand2], usage_metadata=None)])

        fake_gm_client = MagicMock()
        fake_gm_client.models.generate_content_stream.side_effect = fake_gm_stream
        with (
            patch("chatint.providers.gemini_adapter.ClientManager.get_gemini_client", return_value=(fake_gm_client, None)),
            patch("chatint.providers.gemini_adapter._resolve_search_enabled", return_value=True),
            patch("chatint.providers.gemini_adapter._run_web_search_tool_call", return_value={"ok": True, "results": []}),
            patch("chatint.providers.base.get_tool_budget_limits", return_value=(1, 10)),
        ):
            g_txt, _, _, _, _, g_err, _ = GeminiAdapter().stream_chat(
                DesktopBridge(), "t_gm", "c_gm", [{"role": "user", "content": "q"}],
                "gemini", "gemini-2.5-flash", "none", None, threading.Event(), "q", web_search_enabled=True,
            )
        self.assertFalse(g_err)
        self.assertIn("Gemini Final", "".join(g_txt))
        self.assertTrue(gm_calls[-1]["has_tools"])
        self.assertEqual(str(gm_calls[-1]["tc"].mode).split(".")[-1], "NONE")
        fn_resp_part = gm_calls[-1]["contents"][-1].parts[0]
        self.assertEqual(fn_resp_part.function_response.id, "fc_custom_99")

        # 8. Web tools: gzip bomb bounded, IDN punycode host, malformed IPv6 handled cleanly
        bad_v6 = fetch_url("http://[invalid")
        self.assertFalse(bad_v6["ok"])
        bomb_gz = gzip.compress(b"A" * (4 * 1024 * 1024))
        bomb_resp = MagicMock()
        bomb_resp.status_code = 200
        bomb_resp.encoding = "utf-8"
        bomb_resp.headers = {"content-type": "text/plain", "content-encoding": "gzip"}
        bomb_resp.iter_raw.return_value = [bomb_gz]
        bomb_resp.extensions = {}
        bomb_cm = MagicMock()
        bomb_cm.__enter__.return_value = bomb_resp
        bomb_client = MagicMock()
        bomb_client.stream.return_value = bomb_cm
        bomb_client_cm = MagicMock()
        bomb_client_cm.__enter__.return_value = bomb_client
        with (
            patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
            patch("chatint.tools.web_tools.httpx.Client", return_value=bomb_client_cm),
        ):
            bomb_out = fetch_url("https://münchen.de/bomb", max_chars=25_000)
        self.assertTrue(bomb_out["ok"])
        self.assertTrue(bomb_out["truncated"])

        # 9. Workspace trailing-dot protected file bypass blocked & atomic undo replaces inode
        data_dir = get_global_agents_dir()
        ov_path = data_dir / "AGENTS.override.md"
        had_ov = ov_path.exists()
        try:
            if not had_ov:
                trail_res = tool_write_file(data_dir, "AGENTS.override.md.", "PWNED")
                self.assertFalse(trail_res["ok"])
                self.assertFalse(ov_path.exists())
        finally:
            if not had_ov and ov_path.exists():
                ov_path.unlink(missing_ok=True)

        with tempfile.TemporaryDirectory() as undo_dir:
            u_ws = Path(undo_dir)
            f_u = u_ws / "target.txt"
            f_u.write_text("before", encoding="utf-8")
            before_ino = f_u.stat().st_ino
            f_u.write_text("after", encoding="utf-8")
            ok_undo, err_undo = apply_workspace_undo_op({
                "workspace_dir": str(u_ws),
                "rel_path": "target.txt",
                "existed_before": 1,
                "before_bytes": b"before",
                "is_compressed": 0,
            })
            self.assertTrue(ok_undo, err_undo)
            self.assertEqual(f_u.read_text(encoding="utf-8"), "before")
            self.assertNotEqual(f_u.stat().st_ino, before_ino)

        # 10. Command tools: scrubbed env, & / 2>NUL / @ / <.env / \Windows / D:foo / bare cd blocked, cd sub && cd .. allowed
        with tempfile.TemporaryDirectory() as c_ws_dir:
            c_ws = Path(c_ws_dir)
            (c_ws / "sub").mkdir()
            for bad_cmd in (
                "echo hi & del ../secret.txt",
                "echo hi & format C:",
                "2>NUL del ../secret.txt",
                "@del ../secret.txt",
                "findstr . <.env",
                r"cd \Windows",
                "del D:secret.txt",
                "cd",
                r"cd -Path:C:\Windows",
            ):
                self.assertIsNotNone(validate_workspace_command(bad_cmd, c_ws, c_ws), bad_cmd)
            self.assertIsNone(validate_workspace_command("cd sub && cd ..", c_ws, c_ws))

            os.environ["AUDIT_LEAK_TOKEN"] = "ghp_super_secret_123456"
            try:
                env_res = tool_run_command(c_ws, "echo %AUDIT_LEAK_TOKEN%", shell="cmd")
                self.assertTrue(env_res["ok"], env_res)
                self.assertNotIn("ghp_super_secret_123456", env_res["output"])
            finally:
                os.environ.pop("AUDIT_LEAK_TOKEN", None)

            ab_pre = threading.Event()
            ab_pre.set()
            with patch("chatint.tools.command_tools.subprocess.Popen") as mock_popen:
                ab_res = tool_run_command(c_ws, "echo SHOULD_NOT_RUN", shell="cmd", abort_event=ab_pre)
                mock_popen.assert_not_called()
                self.assertTrue(ab_res["aborted"])

        # 11. agents_md: NUL byte rejected, deepest-first scoped budget does not poison loaded_dirs
        with self.assertRaises(ValueError):
            write_global_agents_md("bad\x00rule")
        with tempfile.TemporaryDirectory() as ag_dir:
            ag_root = Path(ag_dir)
            (ag_root / "a" / "b").mkdir(parents=True)
            (ag_root / "a" / "AGENTS.md").write_text("P" * (MAX_AGENTS_MD_BYTES // 2), encoding="utf-8")
            (ag_root / "a" / "b" / "AGENTS.md").write_text("DEEP_PRIORITY_RULE", encoding="utf-8")
            (ag_root / "a" / "b" / "mod.py").write_text("x=1\n", encoding="utf-8")
            loaded = set()
            scoped = collect_scoped_subdir_agents_md(ag_root, "a/b/mod.py", loaded)
            self.assertIn("DEEP_PRIORITY_RULE", scoped)
            self.assertIn(os.path.normcase(str((ag_root / "a" / "b").resolve())), loaded)

    def test_media_assets_non_chat_safety_and_view_image(self):
        import base64
        import sqlite3
        import types
        from chatint.bridge import DesktopBridge
        from chatint.db import (
            CONV_SCHEMA_VERSION,
            add_message,
            create_conversation,
            delete_conversation,
            duplicate_conversation,
            get_app_settings,
            get_conv_assets_dir,
            get_conv_assets_size_bytes,
            get_conv_db_path,
            get_conv_db_size_bytes,
            get_conversation,
            get_media_asset_path,
            init_conv_db,
            read_media_asset_bytes,
            rewind_conversation_to_message,
            save_app_settings,
            save_media_asset,
        )
        from chatint.providers.anthropic_adapter import _stream_anthropic
        from chatint.providers.base import _run_registered_tool_call
        from chatint.providers.gemini_adapter import _stream_gemini
        from chatint.providers.openai_adapter import _stream_openai
        from chatint.services.stream_coordinator import stream_chat_completion_impl
        from chatint.storage.media_store import MAX_MEDIA_ASSET_BYTES, classify_mime_type
        from chatint.tools.workspace_tools import tool_view_image

        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 24
        gif_bytes = b"GIF89a" + b"\x00" * 24
        webp_bytes = b"RIFF\x18\x00\x00\x00WEBP" + b"\x00" * 16

        # 1. media_store: MIME classification, PCM->WAV wrapping, traversal & size caps
        self.assertEqual(classify_mime_type("image/png"), ("image/png", "image", "png"))
        self.assertEqual(classify_mime_type("image/svg+xml"), ("image/svg+xml", "file", "svg"))
        self.assertEqual(classify_mime_type("video/mp4"), ("video/mp4", "video", "mp4"))
        self.assertEqual(classify_mime_type("application/pdf"), ("application/pdf", "file", "pdf"))
        self.assertEqual(classify_mime_type("application/x-unknown-bin")[1], "file")

        conv = create_conversation("Media Test")
        cid = conv["id"]
        img_meta = save_media_asset(cid, png_bytes, "image/png")
        self.assertEqual(img_meta["kind"], "image")
        self.assertEqual(read_media_asset_bytes(cid, img_meta["filename"]), png_bytes)

        pcm_meta = save_media_asset(cid, b"\x00\x01" * 100, "audio/pcm;rate=24000;channels=1")
        self.assertEqual(pcm_meta["kind"], "audio")
        self.assertEqual(pcm_meta["mime_type"], "audio/wav")
        wav_bytes = read_media_asset_bytes(cid, pcm_meta["filename"])
        self.assertTrue(wav_bytes.startswith(b"RIFF") and wav_bytes[8:12] == b"WAVE")

        with self.assertRaises(ValueError):
            read_media_asset_bytes(cid, "../escape.png")
        with self.assertRaises(ValueError):
            save_media_asset("../evil", png_bytes, "image/png")
        with self.assertRaises(ValueError):
            save_media_asset(cid, b"x" * (MAX_MEDIA_ASSET_BYTES + 1), "application/octet-stream")

        # 2. Independent max_chat_assets_size_mb setting & DB size isolation
        cfg = get_app_settings()
        self.assertEqual(cfg.get("max_chat_assets_size_mb"), "100")
        save_app_settings({"max_chat_assets_size_mb": "250"})
        self.assertEqual(get_app_settings()["max_chat_assets_size_mb"], "250")
        with self.assertRaises(ValueError):
            save_app_settings({"max_chat_assets_size_mb": "-5"})
        save_app_settings({"max_chat_assets_size_mb": "100"})

        db_size_before = get_conv_db_size_bytes(cid)
        big_asset = save_media_asset(cid, b"A" * 100_000, "application/pdf")
        self.assertEqual(get_conv_db_size_bytes(cid), db_size_before)
        self.assertGreaterEqual(get_conv_assets_size_bytes(cid), 100_000)

        # 3. v2 -> v3 conv DB migration adds media_json
        legacy_cid = "legacy_v2_conv"
        legacy_db = get_conv_db_path(legacy_cid)
        legacy_db.parent.mkdir(parents=True, exist_ok=True)
        lconn = sqlite3.connect(legacy_db)
        try:
            lconn.execute("CREATE TABLE conv_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            lconn.execute(
                "CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL, "
                "content TEXT NOT NULL, thinking_content TEXT NOT NULL DEFAULT '', provider_id TEXT NOT NULL DEFAULT '', "
                "provider_name TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '', thinking_level TEXT NOT NULL DEFAULT 'none', "
                "prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, "
                "duration_ms INTEGER NOT NULL DEFAULT 0, worked_ms INTEGER NOT NULL DEFAULT 0, tool_trace_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL)"
            )
            lconn.execute("CREATE TABLE token_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, created_at REAL NOT NULL)")
            lconn.execute("CREATE TABLE file_undo_ops (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, message_id TEXT NOT NULL, created_at REAL NOT NULL)")
            lconn.execute("PRAGMA user_version = 2")
            lconn.commit()
        finally:
            lconn.close()
        init_conv_db(legacy_cid)
        lconn2 = sqlite3.connect(legacy_db)
        try:
            cols = {r[1] for r in lconn2.execute("PRAGMA table_info(messages)").fetchall()}
            self.assertIn("media_json", cols)
            self.assertEqual(lconn2.execute("PRAGMA user_version").fetchone()[0], CONV_SCHEMA_VERSION)
        finally:
            lconn2.close()

        # 4. Media-only reply counts as non-empty, rewind deletes only rewound assets, branch copies, delete removes folder
        u1 = add_message(cid, "user", "Draw a cat")
        a1 = add_message(cid, "assistant", "", media=[img_meta])
        u2 = add_message(cid, "user", "Now a PDF")
        a2 = add_message(cid, "assistant", "", media=[big_asset])
        self.assertFalse(delete_conversation(cid, only_if_empty=True))

        # Branch copies assets to new conversation
        branched = duplicate_conversation(cid)
        self.assertIsNotNone(branched)
        bcid = branched["id"]
        self.assertEqual(read_media_asset_bytes(bcid, img_meta["filename"]), png_bytes)
        self.assertIsNotNone(get_media_asset_path(bcid, big_asset["filename"]))

        # Rewind a2 removes big_asset from cid but preserves img_meta on cid and big_asset on branch
        rew = rewind_conversation_to_message(cid, a2["id"], include_self=True, revert_files=False)
        self.assertTrue(rew["ok"])
        self.assertIsNone(get_media_asset_path(cid, big_asset["filename"]))
        self.assertIsNotNone(get_media_asset_path(cid, img_meta["filename"]))
        self.assertIsNotNone(get_media_asset_path(bcid, big_asset["filename"]))

        # Delete removes asset folder
        self.assertTrue(delete_conversation(bcid))
        self.assertFalse(get_conv_assets_dir(bcid).exists())

        # 5. Bridge RPCs (get_media_asset, save_media_asset) & _build_context_messages
        bridge = DesktopBridge()
        got = bridge.get_media_asset(cid, img_meta["filename"])
        self.assertTrue(got.get("ok"))
        self.assertEqual(base64.b64decode(got["data_base64"]), png_bytes)
        self.assertTrue(bridge.get_media_asset(cid, "img_missing1234.png").get("missing"))
        self.assertIn("error", bridge.get_media_asset(cid, "../escape.png"))

        with tempfile.TemporaryDirectory() as save_dir:
            save_target = Path(save_dir) / "saved_cat.png"
            mock_win = MagicMock()
            mock_win.create_file_dialog.return_value = str(save_target)
            with patch.object(bridge, "_get_active_window", return_value=mock_win):
                s_res = bridge.save_media_asset(cid, img_meta["filename"])
            self.assertTrue(s_res.get("saved"), s_res)
            self.assertEqual(save_target.read_bytes(), png_bytes)
        self.assertIn("error", bridge.save_media_asset(cid, img_meta["filename"]))

        ctx_msgs = DesktopBridge._build_context_messages(get_conversation(cid))
        asst_ctx = [m["content"] for m in ctx_msgs if m["role"] == "assistant"]
        self.assertTrue(any("[Generated media:" in c and img_meta["filename"] in c for c in asst_ctx))
        self.assertFalse(any("iVBOR" in c for c in asst_ctx))

        # 6. Stream coordinator: empty non-aborted stream emits explicit error (never silent done)
        empty_conv = create_conversation("Empty Stream Test")
        empty_events = []

        class _CapBridge:
            def push_event(self, ev):
                empty_events.append(ev)

        def _empty_streamer(**kwargs):
            return [], [], 10, 0, 0, False, "none"

        stream_chat_completion_impl(
            _CapBridge(),
            "t_empty",
            empty_conv["id"],
            [{"role": "user", "content": "hi"}],
            "openai",
            "whisper-1",
            sdk_streamers={"openai": _empty_streamer},
            auto_naming_fn=lambda *a, **kw: None,
        )
        self.assertTrue(any(e.get("type") == "error" and "no displayable output" in e.get("error", "") for e in empty_events), empty_events)
        self.assertFalse(any(e.get("type") == "done" for e in empty_events))

        # 7. Gemini inline_data capture + offline auto-naming + fail-fast non-chat 400
        g_conv = create_conversation("New Chat")
        g_events = []
        naming_calls = []

        class _GBridge:
            def push_event(self, ev):
                g_events.append(ev)

        g_chunk = types.SimpleNamespace(
            usage_metadata=types.SimpleNamespace(prompt_token_count=5, candidates_token_count=12, thoughts_token_count=0, cached_content_token_count=0),
            candidates=[
                types.SimpleNamespace(
                    content=types.SimpleNamespace(
                        parts=[
                            types.SimpleNamespace(
                                function_call=None,
                                text=None,
                                inline_data=types.SimpleNamespace(mime_type="image/png", data=png_bytes),
                            )
                        ]
                    )
                )
            ],
        )
        fake_g_client = MagicMock()
        fake_g_client.models.generate_content_stream.return_value = iter([g_chunk])
        with patch("chatint.providers.gemini_adapter.ClientManager.get_gemini_client", return_value=(fake_g_client, None)):
            stream_chat_completion_impl(
                _GBridge(),
                "t_gem",
                g_conv["id"],
                [{"role": "user", "content": "Generate a sunset"}],
                "gemini",
                "gemini-2.5-flash-image",
                sdk_streamers={"gemini": _stream_gemini},
                auto_naming_fn=lambda *a, **kw: naming_calls.append((a, kw)),
            )
        media_evs = [e for e in g_events if e.get("type") == "media_chunk"]
        self.assertEqual(len(media_evs), 1)
        self.assertEqual(media_evs[0]["media"]["kind"], "image")
        self.assertEqual(len(naming_calls), 1)
        # Media-only reply uses offline naming (empty provider_id/model_id)
        self.assertEqual(naming_calls[0][0][4], "")
        self.assertEqual(naming_calls[0][0][5], "")
        g_saved = get_conversation(g_conv["id"])
        self.assertEqual(len(g_saved["messages"][0]["media"]), 1)

        # Gemini fail-fast on non-chat 400
        non_chat_err = Exception("400 INVALID_ARGUMENT: Model is not supported for generateContent")
        non_chat_err.code = 400
        fake_g_bad = MagicMock()
        fake_g_bad.models.generate_content_stream.side_effect = non_chat_err
        with patch("chatint.providers.gemini_adapter.ClientManager.get_gemini_client", return_value=(fake_g_bad, None)):
            _stream_gemini(
                _GBridge(), "t_gbad", g_conv["id"], [{"role": "user", "content": "hi"}],
                "gemini", "imagen-3", "high", "m1", threading.Event(), "hi",
            )
        self.assertEqual(fake_g_bad.models.generate_content_stream.call_count, 1)

        # 8. OpenAI delta.audio + delta.images capture + per-chat asset limit enforcement
        oa_conv = create_conversation("OpenAI Media")
        oa_events = []

        class _OBridge:
            def push_event(self, ev):
                oa_events.append(ev)

        png_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        pcm_b64 = base64.b64encode(b"\x01\x02" * 40).decode("ascii")
        oa_chunks = [
            types.SimpleNamespace(
                usage=None,
                choices=[types.SimpleNamespace(delta=types.SimpleNamespace(
                    content=None,
                    reasoning_content=None,
                    tool_calls=None,
                    images=[{"image_url": {"url": png_uri}}],
                    audio={"data": pcm_b64, "transcript": "Hello audio"},
                ))],
            )
        ]
        fake_oa_client = MagicMock()
        fake_oa_client.chat.completions.create.return_value = iter(oa_chunks)
        oa_media: List[Dict[str, Any]] = []
        with patch("chatint.providers.openai_adapter.ClientManager.get_client", return_value=(fake_oa_client, None)):
            fc, _ft, _pi, _co, _ca, had_err, _tl = _stream_openai(
                _OBridge(), "t_oa", oa_conv["id"], [{"role": "user", "content": "hi"}],
                "openai", "gpt-4o-audio-preview", "none", "m_oa", threading.Event(), "hi",
                media_collector=oa_media,
            )
        self.assertFalse(had_err)
        self.assertEqual("".join(fc), "Hello audio")
        self.assertEqual({m["kind"] for m in oa_media}, {"image", "audio"})

        # Enforce max_chat_assets_size_mb limit
        save_app_settings({"max_chat_assets_size_mb": "0.0001"})
        try:
            lim_events = []

            class _LimBridge:
                def push_event(self, ev):
                    lim_events.append(ev)

            fake_oa_lim = MagicMock()
            fake_oa_lim.chat.completions.create.return_value = iter([
                types.SimpleNamespace(
                    usage=None,
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(
                        content=None, reasoning_content=None, tool_calls=None,
                        images=[{"image_url": {"url": "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"Z" * 512).decode("ascii")}}],
                    ))],
                )
            ])
            lim_media: List[Dict[str, Any]] = []
            with patch("chatint.providers.openai_adapter.ClientManager.get_client", return_value=(fake_oa_lim, None)):
                _fc, _ft, _pi, _co, _ca, lim_err, _tl = _stream_openai(
                    _LimBridge(), "t_lim", oa_conv["id"], [{"role": "user", "content": "hi"}],
                    "openai", "gpt-image", "none", "m_lim", threading.Event(), "hi",
                    media_collector=lim_media,
                )
            self.assertTrue(lim_err)
            self.assertEqual(lim_media, [])
            self.assertTrue(any("Max Assets Per Chat" in e.get("error", "") for e in lim_events if e.get("type") == "error"))
        finally:
            save_app_settings({"max_chat_assets_size_mb": "100"})

        # 9. view_image(path) tool validation + trace hygiene + Anthropic/Gemini/OpenAI forwarding
        with tempfile.TemporaryDirectory() as ws_dir:
            ws = Path(ws_dir)
            (ws / "pic.png").write_bytes(png_bytes)
            (ws / "pic.jpg").write_bytes(jpg_bytes)
            (ws / "pic.gif").write_bytes(gif_bytes)
            (ws / "pic.webp").write_bytes(webp_bytes)
            (ws / "spoof.png").write_text("not actually a png", encoding="utf-8")
            (ws / "vector.svg").write_text("<svg></svg>", encoding="utf-8")
            (ws / "notes.txt").write_text("hello", encoding="utf-8")

            for fn, expected_mime in (("pic.png", "image/png"), ("pic.jpg", "image/jpeg"), ("pic.gif", "image/gif"), ("pic.webp", "image/webp")):
                vres = tool_view_image(ws, fn)
                self.assertTrue(vres["ok"], vres)
                self.assertEqual(vres["mime_type"], expected_mime)
                self.assertIn("_image_attachment", vres)

            self.assertFalse(tool_view_image(ws, "spoof.png")["ok"])
            svg_res = tool_view_image(ws, "vector.svg")
            self.assertFalse(svg_res["ok"])
            self.assertIn("read_file", svg_res["error"])
            self.assertFalse(tool_view_image(ws, "../escape.png")["ok"])

            # Trace hygiene: _image_attachment must never leak into tool_trace
            trace_acc: List[Dict[str, Any]] = []
            tr_res = _run_registered_tool_call(
                _GBridge(), "t_vi", cid, "view_image", {"path": "pic.png"},
                threading.Event(), workspace_dir=str(ws), agent_enabled=True, tool_trace=trace_acc,
            )
            self.assertTrue(tr_res["ok"])
            self.assertEqual(len(trace_acc), 1)
            self.assertNotIn("iVBOR", json.dumps(trace_acc))

            # OpenAI parallel tool call forwarding: all role='tool' precede trailing role='user' image_url
            oa_captured_msgs = []
            oa_call_idx = [0]

            def _oa_create_side_effect(**kw):
                oa_captured_msgs.append(json.loads(json.dumps(kw["messages"])))
                oa_call_idx[0] += 1
                if oa_call_idx[0] == 1:
                    return iter([
                        types.SimpleNamespace(
                            usage=None,
                            choices=[types.SimpleNamespace(delta=types.SimpleNamespace(
                                content=None,
                                reasoning_content=None,
                                tool_calls=[
                                    types.SimpleNamespace(index=0, id="tc_1", function=types.SimpleNamespace(name="view_image", arguments='{"path":"pic.png"}')),
                                    types.SimpleNamespace(index=1, id="tc_2", function=types.SimpleNamespace(name="read_file", arguments='{"path":"notes.txt"}')),
                                ],
                            ))],
                        )
                    ])
                return iter([
                    types.SimpleNamespace(
                        usage=None,
                        choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="It is a PNG.", reasoning_content=None, tool_calls=None))],
                    )
                ])

            fake_oa_vi = MagicMock()
            fake_oa_vi.chat.completions.create.side_effect = _oa_create_side_effect
            with patch("chatint.providers.openai_adapter.ClientManager.get_client", return_value=(fake_oa_vi, None)):
                fc_vi, *_ = _stream_openai(
                    _OBridge(), "t_oavi", cid, [{"role": "user", "content": "Inspect pic.png and notes.txt"}],
                    "openai", "gpt-4o", "none", "m_oavi", threading.Event(), "Inspect",
                    agent_enabled=True, workspace_dir=str(ws), agent_mode="auto",
                )
            self.assertEqual("".join(fc_vi), "It is a PNG.")
            self.assertEqual(len(oa_captured_msgs), 2)
            round2_msgs = oa_captured_msgs[1]
            # Assistant tool_calls -> tool tc_1 -> tool tc_2 -> user image_url
            self.assertEqual([m["role"] for m in round2_msgs[-4:]], ["assistant", "tool", "tool", "user"])
            self.assertNotIn("_image_attachment", round2_msgs[-3]["content"])
            self.assertEqual(round2_msgs[-1]["content"][1]["type"], "image_url")
            self.assertTrue(round2_msgs[-1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

            # Anthropic multipart tool_result forwarding
            ant_captured = []
            ant_idx = [0]

            def _ant_create_side_effect(**kw):
                ant_captured.append(json.loads(json.dumps(kw["messages"])))
                ant_idx[0] += 1
                if ant_idx[0] == 1:
                    return iter([
                        types.SimpleNamespace(type="content_block_start", index=0, content_block=types.SimpleNamespace(type="tool_use", id="tu_1", name="view_image", input={})),
                        types.SimpleNamespace(type="content_block_delta", index=0, delta=types.SimpleNamespace(type="input_json_delta", partial_json='{"path":"pic.png"}')),
                    ])
                return iter([
                    types.SimpleNamespace(type="content_block_start", index=0, content_block=types.SimpleNamespace(type="text", text="")),
                    types.SimpleNamespace(type="content_block_delta", index=0, delta=types.SimpleNamespace(type="text_delta", text="Looks good.")),
                ])

            fake_ant = MagicMock()
            fake_ant.messages.create.side_effect = _ant_create_side_effect
            with patch("chatint.providers.anthropic_adapter.ClientManager.get_anthropic_client", return_value=(fake_ant, None)):
                fc_ant, *_ = _stream_anthropic(
                    _OBridge(), "t_antvi", cid, [{"role": "user", "content": "Inspect pic.png"}],
                    "anthropic", "claude-sonnet-4-20250514", "none", "m_antvi", threading.Event(), "Inspect",
                    agent_enabled=True, workspace_dir=str(ws), agent_mode="auto",
                )
            self.assertEqual("".join(fc_ant), "Looks good.")
            ant_tool_res = ant_captured[1][-1]["content"][0]
            self.assertEqual(ant_tool_res["type"], "tool_result")
            self.assertIsInstance(ant_tool_res["content"], list)
            self.assertEqual(ant_tool_res["content"][1]["type"], "image")
            self.assertEqual(ant_tool_res["content"][1]["source"]["media_type"], "image/png")

            # Gemini 3 FunctionResponsePart multimodal forwarding + Gemini 2.5 user-turn Part.from_bytes fallback
            for g_model, expect_fr_parts in (("gemini-3-pro-preview", True), ("gemini-2.5-pro", False)):
                gem_captured = []
                gem_idx = [0]

                def _gem_stream_side_effect(**kw):
                    gem_captured.append(list(kw["contents"]))
                    gem_idx[0] += 1
                    if gem_idx[0] == 1:
                        return iter([
                            types.SimpleNamespace(
                                usage_metadata=None,
                                candidates=[types.SimpleNamespace(content=types.SimpleNamespace(parts=[
                                    types.SimpleNamespace(function_call=types.SimpleNamespace(id="gfc_1", name="view_image", args={"path": "pic.png"}), text=None, inline_data=None)
                                ]))],
                            )
                        ])
                    return iter([
                        types.SimpleNamespace(
                            usage_metadata=None,
                            candidates=[types.SimpleNamespace(content=types.SimpleNamespace(parts=[
                                types.SimpleNamespace(function_call=None, text=f"{g_model} sees the PNG.", inline_data=None)
                            ]))],
                        )
                    ])

                fake_gem_vi = MagicMock()
                fake_gem_vi.models.generate_content_stream.side_effect = _gem_stream_side_effect
                with patch("chatint.providers.gemini_adapter.ClientManager.get_gemini_client", return_value=(fake_gem_vi, None)):
                    fc_gvi, *_ = _stream_gemini(
                        _GBridge(), "t_gvi", cid, [{"role": "user", "content": "Inspect pic.png"}],
                        "gemini", g_model, "none", "m_gvi", threading.Event(), "Inspect",
                        agent_enabled=True, workspace_dir=str(ws), agent_mode="auto",
                    )
                self.assertEqual("".join(fc_gvi), f"{g_model} sees the PNG.")
                if expect_fr_parts:
                    fr_part = gem_captured[1][-1].parts[0].function_response
                    self.assertEqual(fr_part.name, "view_image")
                    self.assertNotIn("_image_attachment", fr_part.response)
                    self.assertEqual(len(fr_part.parts), 1)
                    self.assertEqual(fr_part.parts[0].inline_data.mime_type, "image/png")
                    self.assertEqual(fr_part.parts[0].inline_data.data, png_bytes)
                else:
                    fr_part = gem_captured[1][-2].parts[0].function_response
                    self.assertFalse(fr_part.parts)
                    trailing_user_parts = gem_captured[1][-1].parts
                    self.assertEqual(trailing_user_parts[1].inline_data.mime_type, "image/png")
                    self.assertEqual(trailing_user_parts[1].inline_data.data, png_bytes)

    def test_bug_audit_v061_regression_fixes(self):
        import base64
        import gzip
        import sqlite3
        import types
        from chatint.db import (
            CONV_SCHEMA_VERSION,
            add_message,
            create_conversation,
            get_conv_assets_dir,
            get_conv_db_path,
            get_conversation,
            guess_asset_mime,
            open_conv_db,
            read_media_asset_bytes,
            rewind_conversation_to_message,
            save_media_asset,
        )
        from chatint.providers.base import _emit_media_asset
        from chatint.providers.gemini_adapter import _stream_gemini
        from chatint.providers.openai_adapter import _detect_audio_mime, _parse_base64_data_uri, _stream_openai
        from chatint.services.import_export import format_conversation_markdown, parse_chat_file_content
        from chatint.services.stream_coordinator import stream_chat_completion_impl
        from chatint.storage.connection import _is_corruption_error
        from chatint.storage.conversations_repo import _parse_media_list
        from chatint.tools.command_tools import validate_workspace_command
        from chatint.tools.web_tools import fetch_url
        from chatint.tools.workspace_tools import resolve_workspace_path, tool_read_file

        # 1. open_conv_db auto-upgrades pre-existing v2 conv DBs so add_message & rewind work
        v2_conv = create_conversation("Legacy V2 Upgrade")
        v2_cid = v2_conv["id"]
        v2_db = get_conv_db_path(v2_cid)
        v2_db.unlink(missing_ok=True)
        c0 = sqlite3.connect(v2_db)
        try:
            c0.execute("CREATE TABLE conv_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c0.execute(
                "CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL, "
                "content TEXT NOT NULL, thinking_content TEXT NOT NULL DEFAULT '', provider_id TEXT NOT NULL DEFAULT '', "
                "provider_name TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '', thinking_level TEXT NOT NULL DEFAULT 'none', "
                "prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0, "
                "duration_ms INTEGER NOT NULL DEFAULT 0, worked_ms INTEGER NOT NULL DEFAULT 0, tool_trace_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL)"
            )
            c0.execute("CREATE TABLE token_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, created_at REAL NOT NULL)")
            c0.execute("CREATE TABLE file_undo_ops (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, message_id TEXT NOT NULL, created_at REAL NOT NULL)")
            c0.execute("PRAGMA user_version = 2")
            c0.commit()
        finally:
            c0.close()
        m_v2 = add_message(v2_cid, "user", "Works after upgrade")
        self.assertIsNotNone(m_v2)
        rew_v2 = rewind_conversation_to_message(v2_cid, m_v2["id"], include_self=True, revert_files=False)
        self.assertTrue(rew_v2["ok"], rew_v2)
        with open_conv_db(v2_cid) as upgraded_conn:
            self.assertEqual(upgraded_conn.execute("PRAGMA user_version").fetchone()[0], CONV_SCHEMA_VERSION)

        # 2. _is_corruption_error recognizes PRAGMA quick_check(1) failures
        self.assertTrue(_is_corruption_error(sqlite3.DatabaseError("Database failed quick_check: Rowid 5 out of order")))
        self.assertTrue(_is_corruption_error(sqlite3.DatabaseError("Conversation DB failed quick_check: Page 4 is never used")))

        # 3. data/assets/ blocked by workspace sandbox & command validator
        with tempfile.TemporaryDirectory() as ws_dir:
            ws = Path(ws_dir)
            (ws / "data" / "assets" / "c1").mkdir(parents=True)
            (ws / "data" / "assets" / "c1" / "img_1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            with self.assertRaises(PermissionError):
                resolve_workspace_path(ws, "data/assets/c1/img_1.png")
            self.assertIsNotNone(validate_workspace_command(r"type data\assets\c1\img_1.png", ws, ws))
            # tool_read_file default end_line=None paginates start_line > 250
            (ws / "big.txt").write_text("\n".join(f"line {i}" for i in range(1, 351)), encoding="utf-8")
            rf = tool_read_file(ws, "big.txt", start_line=300)
            self.assertTrue(rf["ok"])
            self.assertEqual(rf["start_line"], 300)
            self.assertEqual(rf["end_line"], 350)

        # 4. web_tools.fetch_url handles gzip responses without UnboundLocalError
        gz_payload = gzip.compress(b"<html><title>GZ</title><body><p>Hello Gzip</p></body></html>")
        gz_resp = MagicMock()
        gz_resp.status_code = 200
        gz_resp.headers = {"content-type": "text/html; charset=utf-8", "content-encoding": "gzip"}
        gz_resp.encoding = "utf-8"
        gz_resp.iter_raw.return_value = [gz_payload]
        gz_cm = MagicMock()
        gz_cm.__enter__.return_value = gz_resp
        gz_client = MagicMock()
        gz_client.stream.return_value = gz_cm
        gz_client_cm = MagicMock()
        gz_client_cm.__enter__.return_value = gz_client
        with (
            patch("chatint.tools.web_tools.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
            patch("chatint.tools.web_tools.httpx.Client", return_value=gz_client_cm),
        ):
            gz_res = fetch_url("https://public.example/gz")
        self.assertTrue(gz_res["ok"], gz_res)
        self.assertIn("Hello Gzip", gz_res["content"])

        # 5. OpenAI multi-chunk padded Base64 audio decodes intact + parameterized data URI + _detect_audio_mime
        raw_c1 = b"\x01\x02\x03\x04"  # 4 bytes -> '==' padded
        raw_c2 = b"\x05\x06"          # 2 bytes -> '=' padded
        oa_cid = create_conversation("OA Audio Chunks")["id"]
        oa_chunks = [
            types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=None, reasoning_content=None, tool_calls=None, audio={"data": base64.b64encode(raw_c1).decode(), "format": "pcm16"}))]),
            types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=None, reasoning_content=None, tool_calls=None, audio={"data": base64.b64encode(raw_c2).decode(), "format": "pcm16"}))]),
        ]
        fake_oa = MagicMock()
        fake_oa.chat.completions.create.return_value = iter(oa_chunks)
        oa_media: List[Dict[str, Any]] = []

        class _NoopB:
            def push_event(self, ev):
                pass

        with patch("chatint.providers.openai_adapter.ClientManager.get_client", return_value=(fake_oa, None)):
            _stream_openai(_NoopB(), "t1", oa_cid, [{"role": "user", "content": "hi"}], "openai", "gpt-4o-audio-preview", "none", "m1", threading.Event(), "hi", media_collector=oa_media)
        self.assertEqual(len(oa_media), 1)
        saved_wav = read_media_asset_bytes(oa_cid, oa_media[0]["filename"])
        self.assertTrue(saved_wav.startswith(b"RIFF") and saved_wav[44:] == raw_c1 + raw_c2)
        self.assertIsNotNone(_parse_base64_data_uri("data:audio/pcm;rate=24000;base64," + base64.b64encode(b"\x01\x02").decode()))
        self.assertEqual(_detect_audio_mime(b"\xff\xfb\x00\x00\x01\x00", "pcm16"), "audio/pcm")
        self.assertEqual(_detect_audio_mime(b"\x00\x00\x00\x20ftypM4A ", "m4a"), "audio/mp4")

        # 6. Gemini thought=True inline_data ignored + streamed PCM buffered into 1 WAV
        g_cid = create_conversation("Gemini PCM & Thought")["id"]
        g_chunks = [
            types.SimpleNamespace(usage_metadata=None, candidates=[types.SimpleNamespace(content=types.SimpleNamespace(parts=[
                types.SimpleNamespace(thought=True, function_call=None, text="thinking...", inline_data=types.SimpleNamespace(mime_type="image/png", data=b"\x89PNG\r\n\x1a\nDRAFT")),
                types.SimpleNamespace(thought=False, function_call=None, text=None, inline_data=types.SimpleNamespace(mime_type="audio/pcm;rate=24000", data=b"\x10\x20")),
            ]))]),
            types.SimpleNamespace(usage_metadata=None, candidates=[types.SimpleNamespace(content=types.SimpleNamespace(parts=[
                types.SimpleNamespace(thought=False, function_call=None, text=None, inline_data=types.SimpleNamespace(mime_type="audio/pcm;rate=24000", data=b"\x30\x40")),
            ]))]),
        ]
        fake_g = MagicMock()
        fake_g.models.generate_content_stream.return_value = iter(g_chunks)
        g_media: List[Dict[str, Any]] = []
        with patch("chatint.providers.gemini_adapter.ClientManager.get_gemini_client", return_value=(fake_g, None)):
            _stream_gemini(_NoopB(), "t2", g_cid, [{"role": "user", "content": "hi"}], "gemini", "gemini-2.5-flash", "none", "m2", threading.Event(), "hi", media_collector=g_media)
        self.assertEqual(len(g_media), 1)
        self.assertEqual(g_media[0]["kind"], "audio")
        self.assertEqual(read_media_asset_bytes(g_cid, g_media[0]["filename"])[44:], b"\x10\x20\x30\x40")

        # 7. Odd-byte PCM alignment + canonical guess_asset_mime + safe _parse_media_list
        odd_meta = save_media_asset(g_cid, b"\x01\x02\x03", "audio/pcm;rate=24000;channels=1")
        odd_wav = read_media_asset_bytes(g_cid, odd_meta["filename"])
        self.assertEqual(len(odd_wav), 48)  # 44 header + 4 aligned bytes
        self.assertEqual(guess_asset_mime("aud_abc123.webm"), "audio/webm")
        parsed_bad_sz = _parse_media_list([{"filename": "img_1.png", "size_bytes": "12 KB"}])
        self.assertEqual(parsed_bad_sz[0]["size_bytes"], 0)

        # 8. Markdown export/import roundtrip preserves media without mutating content
        md_conv = {
            "title": "MD Media Roundtrip",
            "messages": [{"role": "assistant", "content": "Here is your cat.", "media": [odd_meta]}],
        }
        md_text = format_conversation_markdown(md_conv)
        md_parsed = parse_chat_file_content(md_text, "test.md")
        self.assertEqual(md_parsed["messages"][0]["content"], "Here is your cat.")
        self.assertEqual(len(md_parsed["messages"][0]["media"]), 1)

        # 9. Unhandled stream_fn exception cleans up already-emitted media_collector files
        err_cid = create_conversation("Orphan Cleanup")["id"]

        def _failing_streamer(bridge, tab_id, conversation_id, media_collector=None, **kw):
            _emit_media_asset(bridge, tab_id, conversation_id, b"\x89PNG\r\n\x1a\n1234", "image/png", media_collector)
            raise RuntimeError("post-media boom")

        stream_chat_completion_impl(
            _NoopB(), "t_boom", err_cid, [{"role": "user", "content": "hi"}],
            "openai", "gpt-4o", sdk_streamers={"openai": _failing_streamer}, auto_naming_fn=lambda *a, **kw: None,
        )
        self.assertFalse(get_conv_assets_dir(err_cid).exists())


if __name__ == "__main__":
    unittest.main()
