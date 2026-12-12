"""Offline tests for OpenCode model selection in Telegram."""

import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bot", "telegram"))
with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_ALLOWED_CHAT_IDS": "123,456"}):
    from bloc_bridge import bridge, chat_preferences, request_store
    from bloc_bridge.opencode import api as opencode_api, exchange
    from bloc_bridge.telegram.request_presentation import RequestPresentation


MODEL_DATA = [
    {
        "providerID": "example",
        "modelID": "chat-model",
        "enabled": True,
        "variants": [{"id": "fast"}, {"id": "strong"}],
    },
    {
        "providerID": "example",
        "modelID": "disabled-model",
        "enabled": False,
        "variants": [],
    },
]


class TelegramModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(
            patch.object(
                request_store,
                "REQUESTS_PATH",
                os.path.join(self.directory.name, "requests.sqlite3"),
            )
        )
        patches.enter_context(
            patch.object(
                chat_preferences,
                "CHAT_PREFERENCES_PATH",
                os.path.join(self.directory.name, "chat-preferences.json"),
            )
        )
        request_store.initialize()
        with bridge._REQUEST_PRESENTATIONS_LOCK:
            bridge._REQUEST_PRESENTATIONS.clear()

    def test_api_reads_current_enabled_models_and_variants(self):
        response = {"location": {"directory": "/workspace"}, "data": MODEL_DATA}
        with patch.object(opencode_api, "http", return_value=response) as http:
            models = opencode_api.available_models(timeout=7)

        http.assert_called_once_with(f"{opencode_api.OC}/api/model", timeout=7)
        self.assertEqual(
            models,
            [
                {
                    "providerID": "example",
                    "modelID": "chat-model",
                    "variants": ["fast", "strong"],
                }
            ],
        )

    def test_api_rejects_an_invalid_response_shape(self):
        with patch.object(opencode_api, "http", return_value={"data": [{"modelID": "missing"}]}):
            with self.assertRaisesRegex(RuntimeError, "invalid model list"):
                opencode_api.available_models()

    def test_api_returns_open_code_default_model_or_none(self):
        response = {
            "location": {"directory": "/workspace"},
            "data": {"providerID": "example", "modelID": "default-model"},
        }
        with patch.object(opencode_api, "http", return_value=response) as http:
            model = opencode_api.default_model(timeout=7)

        http.assert_called_once_with(f"{opencode_api.OC}/api/model/default", timeout=7)
        self.assertEqual(model, response["data"])

        with patch.object(opencode_api, "http", return_value={"data": None}):
            self.assertIsNone(opencode_api.default_model())

    def test_models_command_lists_api_ids_and_variant_references(self):
        models = [
            {"providerID": "example", "modelID": "chat-model", "variants": ["fast", "strong"]}
        ]
        with patch.object(bridge.opencode_api, "available_models", return_value=models) as available:
            response = bridge.models_response("/models")

        available.assert_called_once_with(timeout=bridge.OPENCODE_STATUS_TIMEOUT_SECONDS)
        self.assertIn("`example/chat-model`", response)
        self.assertIn("`example/chat-model#fast`", response)
        self.assertIn("`example/chat-model#strong`", response)
        self.assertNotIn("disabled-model", response)

    def test_models_command_filters_case_insensitively_by_full_reference(self):
        models = [
            {"providerID": "example", "modelID": "gpt-6-luna", "variants": ["fast"]},
            {"providerID": "example", "modelID": "other-model", "variants": []},
        ]
        with patch.object(bridge.opencode_api, "available_models", return_value=models):
            response = bridge.models_response("/models LUNA")

        self.assertIn("`example/gpt-6-luna`", response)
        self.assertIn("`example/gpt-6-luna#fast`", response)
        self.assertNotIn("other-model", response)

    def test_models_command_reports_when_filter_has_no_matches(self):
        models = [{"providerID": "example", "modelID": "other-model", "variants": []}]
        with patch.object(bridge.opencode_api, "available_models", return_value=models):
            response = bridge.models_response("/models missing")

        self.assertEqual(response, "No available models match that filter.")

    def test_models_command_reports_api_failures_without_reusing_results(self):
        with patch.object(bridge.opencode_api, "available_models", side_effect=TimeoutError) as available:
            first = bridge.models_response("/models")
            second = bridge.models_response("/models")

        self.assertEqual(first, bridge._model_list_unavailable())
        self.assertEqual(second, bridge._model_list_unavailable())
        self.assertEqual(available.call_count, 2)

    def test_model_selection_is_exact_persisted_and_isolated_per_chat(self):
        models = [
            {"providerID": "example", "modelID": "chat-model", "variants": ["fast", "strong"]}
        ]
        with patch.object(bridge.opencode_api, "available_models", return_value=models):
            response = bridge.model_command_response(123, "/model example/chat-model#strong")

        self.assertIn("example/chat-model#strong", response)
        self.assertEqual(chat_preferences.selected_model(123), "example/chat-model#strong")
        self.assertIsNone(chat_preferences.selected_model(456))
        self.assertEqual(
            bridge.model_command_response(123, "/model"),
            "This chat's selected model is `example/chat-model#strong`.",
        )

    def test_invalid_selection_and_api_failure_preserve_previous_preference(self):
        chat_preferences.set_selected_model(123, "example/chat-model#fast")
        models = [
            {"providerID": "example", "modelID": "chat-model", "variants": ["fast"]}
        ]
        with patch.object(bridge.opencode_api, "available_models", return_value=models):
            response = bridge.model_command_response(123, "/model example/chat-model#strong")
        self.assertIn("not currently available", response)
        self.assertEqual(chat_preferences.selected_model(123), "example/chat-model#fast")

        with patch.object(bridge.opencode_api, "available_models", side_effect=OSError):
            response = bridge.model_command_response(123, "/model example/chat-model")
        self.assertEqual(response, bridge._model_list_unavailable())
        self.assertEqual(chat_preferences.selected_model(123), "example/chat-model#fast")

    def test_reset_restores_configured_default(self):
        chat_preferences.set_selected_model(123, "example/chat-model#fast")
        with patch.object(bridge, "MODEL", "default/provider#balanced"):
            response = bridge.model_command_response(123, "/model reset")
            current = bridge.model_command_response(123, "/model")

        self.assertIn("`default/provider#balanced`", response)
        self.assertEqual(chat_preferences.selected_model(123), None)
        self.assertIn("default/provider#balanced", current)

    def test_reset_reports_open_code_default_when_configured_model_is_empty(self):
        chat_preferences.set_selected_model(123, "example/chat-model#fast")
        default = {"providerID": "example", "modelID": "server-default"}
        with patch.object(bridge, "MODEL", ""):
            with patch.object(bridge.opencode_api, "default_model", return_value=default):
                response = bridge.model_command_response(123, "/model reset")
                current = bridge.model_command_response(123, "/model")

        self.assertIn("`example/server-default`", response)
        self.assertIn("`example/server-default`", current)
        self.assertIsNone(chat_preferences.selected_model(123))

    def test_reset_still_succeeds_when_open_code_default_cannot_be_read(self):
        chat_preferences.set_selected_model(123, "example/chat-model#fast")
        with patch.object(bridge, "MODEL", ""):
            with patch.object(bridge.opencode_api, "default_model", side_effect=TimeoutError):
                response = bridge.model_command_response(123, "/model reset")

        self.assertIn("selection reset", response)
        self.assertIn("name could not be retrieved", response)
        self.assertIsNone(chat_preferences.selected_model(123))

    def test_slash_commands_are_not_admitted_as_model_prompts(self):
        for update_id, prompt in ((201, "/models"), (202, "/model example/chat-model")):
            update = {
                "update_id": update_id,
                "message": {"chat": {"id": 123}, "text": prompt},
            }
            with self.subTest(prompt=prompt):
                with patch.object(bridge, "_enqueue_command") as enqueue:
                    with patch.object(bridge, "_acknowledge_and_enqueue") as acknowledge:
                        bridge.handle_update(update, {})
                enqueue.assert_called_once()
                acknowledge.assert_not_called()

    def test_request_snapshots_selected_model_and_worker_uses_that_snapshot(self):
        selected = "example/chat-model#strong"
        chat_preferences.set_selected_model(123, selected)
        with patch.object(bridge, "send", return_value={"message_id": 900}):
            with patch.object(bridge._REQUEST_EXECUTOR, "submit"):
                with patch.object(bridge._REQUEST_SLOTS, "acquire", return_value=True):
                    bridge._acknowledge_and_enqueue(123, "prompt", {}, 203)

        request = request_store.get_by_update_id(203)
        self.assertEqual(request["model"], selected)
        chat_preferences.set_selected_model(123, "example/chat-model#fast")
        request_store.update(request["reference"], acknowledgement_id=900)

        with patch.object(bridge, "answer_async", return_value="done") as answer:
            with patch.object(bridge, "send"):
                with patch.object(bridge, "_finalize_request_presentation"):
                    with patch.object(bridge, "_forget_request_presentation"):
                        bridge._request_worker(
                            123, "prompt", {}, 203, request["reference"], 900
                        )

        self.assertEqual(answer.call_args.kwargs["model"], selected)

    def test_request_card_shows_only_one_short_effective_model_line(self):
        presentation = RequestPresentation(123, 900, "REF12345")
        presentation.set_effective_models(
            [{"providerID": "example", "modelID": "chat-model"}]
        )

        text, _ = presentation.edit_payload()

        model_lines = [line for line in text.splitlines() if line.startswith("🧠 ")]
        self.assertEqual(model_lines, ["🧠 *Model: example/chat-model*"])
        self.assertNotIn("Selected model", text)

    def test_exchange_submits_the_exact_selected_model_and_variant(self):
        body = {"text": "prompt"}

        exchange._model_options(body, "example/chat-model#strong")

        self.assertEqual(
            body["model"],
            {"providerID": "example", "id": "chat-model", "variant": "strong"},
        )


if __name__ == "__main__":
    unittest.main()
