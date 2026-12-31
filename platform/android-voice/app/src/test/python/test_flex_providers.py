"""Jumi Flex (bring-your-own-key) + model pill tests (30 Dec 2026).

Mock provider only: no live API key, no network, no phone/device claim and no
benchmark or Cursor-parity claim. All provider replies come from injected
mock transports.

Covered:
  * provider presets (exactly 6), per-preset adapter wire shape success +
    auth fail (OpenAI, Anthropic, Google Gemini, DeepSeek, OpenRouter,
    Generic OpenAI-compatible custom endpoint);
  * endpoint safety rejections (http, private, loopback, link-local/metadata,
    userinfo `@` trick, bad port, redirect re-validation);
  * key custody: masked input saved to custody only, blank keeps the saved
    key, remove deletes it; key never in settings/state/preview/ledger/logs/
    repo;
  * test connection honest statuses + Save & use only after connected;
  * Flex mode Off / Ask (preview then confirm) / Auto (inside caps; cap hit
    stops budget_exceeded); no-key fail-closed; local work still runs;
  * seated routing reused: easy task 0 API calls; hard low-confidence stops
    before apply with the honest message; .env/token files blocked from the
    payload; a mock API bad patch is still blocked by the verify gate;
  * source contracts for the chat composer model pill, the 2-row
    "Choose a model" sheet, the Flex setup screen, Keystore custody and the
    manifest/strings.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.flex_providers import (  # noqa: E402
    ACTIVE_MODELS,
    ADAPTERS,
    DEFAULT_ACTIVE_MODEL,
    DEFAULT_FLEX_MODE,
    FLEX_MODES,
    PRESET_BY_ID,
    PROVIDER_PRESETS,
    AnthropicAdapter,
    DeepSeekAdapter,
    EndpointInvalid,
    FlexHttpTransport,
    FlexKeyCustody,
    FlexService,
    FlexSettingsStore,
    GeminiAdapter,
    GenericOpenAiCompatibleAdapter,
    MemoryKeyCustody,
    NullKeyCustody,
    OpenAiAdapter,
    OpenRouterAdapter,
    _ValidatedRedirectHandler,
    adapter_for,
    flex_route_and_attempt,
    validate_flex_settings,
    validate_provider_endpoint,
)
from jumi_runtime.pocket_runtime.capability_routing import (  # noqa: E402
    API_PROMPT,
    AttemptResult,
    DemandSignals,
    LocalJumi2Slot,
    RoutingSettings,
)
from jumi_runtime.pocket_runtime.egress import EgressLedger  # noqa: E402

REPO_ROOT = None
for _p in Path(__file__).resolve().parents:
    if (_p / "THIRD_PARTY_NOTICES.md").exists():
        REPO_ROOT = _p
        break
ANDROID = (REPO_ROOT or Path(__file__).resolve().parents[3]) / "platform/android-voice"


class FakeSlotProvider:
    def propose(self, prompt, tools):
        raise AssertionError("routing tests never call the model directly")


def _attempt(**overrides) -> AttemptResult:
    base = dict(
        source="local",
        summary="plan: edit 1 file",
        tool_schema_valid=True,
        diff_files=1,
        confidence=0.9,
        tests_passed=True,
        postcondition_verified=True,
    )
    base.update(overrides)
    return AttemptResult(**base)


def _success_reply(fmt: str, text: str = "mock answer") -> dict:
    if fmt == "anthropic":
        body = {"content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 7, "output_tokens": 3}}
    elif fmt == "gemini":
        body = {"candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}}
    else:
        body = {"choices": [{"message": {"content": text}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    return {"status": 200, "json": body, "text": json.dumps(body)}


class MockTransport:
    """Deterministic transport double; records every request (no network)."""

    def __init__(self, reply=None, exc: Exception | None = None) -> None:
        self.requests: list[dict] = []
        self._reply = reply
        self._exc = exc

    def __call__(self, method: str, url: str, headers: dict, body: dict | None) -> dict:
        self.requests.append({"method": method, "url": url,
                              "headers": dict(headers), "body": body})
        if self._exc is not None:
            raise self._exc
        if callable(self._reply):
            return self._reply(method, url, headers, body)
        return self._reply if self._reply is not None else _success_reply("openai")


def _service(tmp: Path, *, custody=None, reply=None, mode: str | None = None,
             provider: str = "openai", model: str = "my-model", base_url: str = "",
             key: str | None = "sk-test-runtime-key", ledger: bool = True):
    store = FlexSettingsStore(tmp / "flex_settings.json")
    custody = custody if custody is not None else MemoryKeyCustody()
    transport = MockTransport(reply=reply)
    ledger_obj = EgressLedger(tmp / "flex_egress.jsonl") if ledger else None
    service = FlexService(store, custody=custody, transport=transport, ledger=ledger_obj)
    saved = service.save_config(provider, model, base_url, api_key_input=key or "")
    assert saved["ok"], saved
    if mode:
        assert service.set_mode(mode)["ok"]
    return service, custody, transport, store, ledger_obj


def _connected_service(tmp: Path, **kwargs):
    fmt = PRESET_BY_ID[kwargs.get("provider", "openai")].format
    kwargs.setdefault("reply", _success_reply(fmt))
    service, custody, transport, store, ledger = _service(tmp, **kwargs)
    test = service.test_connection(service.status()["provider_id"],
                                   service.status()["model"], user_tapped=True)
    assert test["connected"], test
    transport.requests.clear()
    return service, custody, transport, store, ledger


# ---------------------------------------------------------------------------
# Presets + adapters
# ---------------------------------------------------------------------------


class TestPresetsAndAdapters(unittest.TestCase):
    def test_exactly_six_presets_and_no_hardcoded_model_names(self) -> None:
        self.assertEqual([p.id for p in PROVIDER_PRESETS],
                         ["openai", "anthropic", "google_gemini", "deepseek",
                          "openrouter", "generic"])
        self.assertEqual(set(ADAPTERS.keys()),
                         {"openai", "anthropic", "google_gemini", "deepseek",
                          "openrouter", "generic"})
        self.assertEqual(PRESET_BY_ID["generic"].base_url, "")
        for preset in PROVIDER_PRESETS:
            self.assertFalse(hasattr(preset, "model"))
            self.assertIn(preset.format, ("openai", "anthropic", "gemini"))
        # Model names are user input, never preset defaults.
        service_settings, errors = validate_flex_settings({})
        self.assertEqual(errors, [])
        self.assertEqual(service_settings.model, "")
        self.assertEqual(DEFAULT_ACTIVE_MODEL, "jumi2")
        self.assertEqual(DEFAULT_FLEX_MODE, "ask")
        self.assertEqual(ACTIVE_MODELS, ("jumi2", "flex"))
        self.assertEqual(FLEX_MODES, ("off", "ask", "auto"))

    def test_each_preset_adapter_success_and_auth_fail(self) -> None:
        expected_formats = {
            "openai": OpenAiAdapter, "anthropic": AnthropicAdapter,
            "google_gemini": GeminiAdapter, "deepseek": DeepSeekAdapter,
            "openrouter": OpenRouterAdapter, "generic": GenericOpenAiCompatibleAdapter,
        }
        for preset in PROVIDER_PRESETS:
            base = "https://custom-llm.example.com/v1" if preset.id == "generic" else None
            adapter = adapter_for(preset.id, model="user-typed-model", base_url=base)
            self.assertIsInstance(adapter, expected_formats[preset.id])
            request = adapter.build_request("sk-secret-value", "hello", max_tokens=128)
            self.assertEqual(request["method"], "POST")
            self.assertTrue(request["url"].startswith("https://"))
            if preset.id == "anthropic":
                self.assertTrue(request["url"].endswith("/messages"))
                self.assertEqual(request["headers"]["x-api-key"], "sk-secret-value")
                self.assertIn("anthropic-version", request["headers"])
                self.assertEqual(request["body"]["model"], "user-typed-model")
                self.assertEqual(request["body"]["messages"][0]["content"], "hello")
            elif preset.id == "google_gemini":
                self.assertIn("/models/user-typed-model:generateContent", request["url"])
                self.assertEqual(request["headers"]["x-goog-api-key"], "sk-secret-value")
                self.assertEqual(
                    request["body"]["contents"][0]["parts"][0]["text"], "hello")
            else:
                self.assertTrue(request["url"].endswith("/chat/completions"))
                self.assertEqual(request["headers"]["Authorization"],
                                 "Bearer sk-secret-value")
                self.assertEqual(request["body"]["model"], "user-typed-model")
                self.assertEqual(request["body"]["messages"][0]["content"], "hello")
            if preset.id == "generic":
                self.assertTrue(request["url"].startswith("https://custom-llm.example.com/v1/"))
            ok = adapter.parse_reply(_success_reply(preset.format))
            self.assertTrue(ok["ok"], preset.id)
            self.assertEqual(ok["text"], "mock answer")
            self.assertEqual(ok["status"], "connected")
            self.assertGreater(ok["usage"]["total_tokens"], 0)
            for http in (401, 403):
                denied = adapter.parse_reply({"status": http,
                                              "json": {"error": {"message": "bad key"}},
                                              "text": '{"error":"bad key"}'})
                self.assertFalse(denied["ok"], preset.id)
                self.assertEqual(denied["status"], "auth_failed", preset.id)
                self.assertEqual(denied["text"], "")
            missing = adapter.parse_reply({"status": 404, "json": {}, "text": ""})
            self.assertEqual(missing["status"], "model_not_found")
            bad = adapter.parse_reply({"status": 400,
                                       "json": {"error": {"message": "unknown model"}},
                                       "text": '{"error":"unknown model"}'})
            self.assertEqual(bad["status"], "model_not_found")
            net = adapter.parse_reply({"status": 0, "error": "network_failed",
                                       "detail": "URLError"})
            self.assertEqual(net["status"], "network_failed")

    def test_generic_needs_custom_base_url_and_bad_model_rejected(self) -> None:
        with self.assertRaises(EndpointInvalid):
            adapter_for("generic", model="m1")
        with self.assertRaises(EndpointInvalid):
            adapter_for("unknown_vendor", model="m1")
        adapter = adapter_for("generic", model="has spaces!", base_url="https://x.example.com/v1")
        self.assertFalse(adapter.model_valid)
        reply = adapter.parse_reply(_success_reply("openai"))
        # adapter parse does not know model validity; service checks it.
        self.assertTrue(reply["ok"])


class TestEndpointSafety(unittest.TestCase):
    def test_rejects_unsafe_endpoints(self) -> None:
        bad = [
            "http://api.openai.com/v1",
            "ftp://api.openai.com/v1",
            "https://10.0.0.1/v1",
            "https://192.168.1.20/v1",
            "https://172.16.5.4/v1",
            "https://127.0.0.1/v1",
            "https://localhost/v1",
            "https://[::1]/v1",
            "https://169.254.169.254/latest/meta-data",
            "https://[fe80::1]/v1",
            "https://user:pass@api.openai.com/v1",
            "https://api.openai.com@evil.example.com/v1",
            "https://api.openai.com:8443/v1",
            "https://printer.local/v1",
            "https://svc.internal/v1",
            "https://api.openai.com/v1?x=1",
            "https://api.openai.com/v1#frag",
            "",
            "not a url",
            "https://api.openai.com/v1\nheader: x",
        ]
        for url in bad:
            with self.assertRaises(EndpointInvalid, msg=url):
                validate_provider_endpoint(url)
        self.assertEqual(validate_provider_endpoint("https://api.openai.com/v1/"),
                         "https://api.openai.com/v1")
        with self.assertRaises(EndpointInvalid):
            validate_provider_endpoint("https://localhost/v1")
        # CI/mock transport flag only; saved settings never use it.
        self.assertEqual(validate_provider_endpoint("https://localhost/v1",
                                                    allow_localhost=True),
                         "https://localhost/v1")

    def test_redirect_destination_is_revalidated(self) -> None:
        handler = _ValidatedRedirectHandler()
        req = mock.Mock()
        for target in ("http://api.openai.com/v2", "https://127.0.0.1/v2",
                       "https://169.254.169.254/v2", "https://user@evil.example.com/v2"):
            with self.assertRaises(EndpointInvalid, msg=target):
                handler.redirect_request(req, None, 302, "Found", {}, target)
        handler.hops = 3
        with self.assertRaises(EndpointInvalid):
            handler.redirect_request(req, None, 302, "Found", {},
                                     "https://api.openai.com/v2")
        transport = FlexHttpTransport()
        out = transport("POST", "http://api.openai.com/v1/chat/completions", {}, {})
        self.assertEqual(out["error"], "endpoint_invalid")
        self.assertEqual(out["status"], 0)


# ---------------------------------------------------------------------------
# Setup, custody, test connection
# ---------------------------------------------------------------------------


class TestFlexSetupAndCustody(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_save_config_validates_provider_model_endpoint(self) -> None:
        service, _, transport, _, _ = _service(self.tmp)
        bad_provider = service.save_config("mystery", "m1", api_key_input="k")
        self.assertEqual(bad_provider["reason"], "unknown_provider")
        bad_model = service.save_config("openai", "", api_key_input="k")
        self.assertEqual(bad_model["reason"], "model_not_found")
        bad_chars = service.save_config("openai", "model with space", api_key_input="k")
        self.assertEqual(bad_chars["reason"], "model_not_found")
        for url in ("http://api.openai.com/v1", "https://10.1.2.3/v1",
                    "https://169.254.169.254/v1", "https://u:p@api.openai.com/v1"):
            res = service.save_config("openai", "m1", url, api_key_input="k")
            self.assertEqual(res["reason"], "endpoint_invalid", url)
        self.assertEqual(transport.requests, [])

    def test_key_blank_keeps_and_remove_deletes(self) -> None:
        key = "sk-blank-keep-" + uuid.uuid4().hex
        service, custody, transport, store, _ = _service(self.tmp, key=key)
        self.assertTrue(custody.has_key())
        self.assertEqual(custody.load_key(), key)
        self.assertTrue(service.status()["key_present"])
        # blank key field keeps the previously saved key
        kept = service.save_config("openai", "second-model", api_key_input="")
        self.assertTrue(kept["ok"])
        self.assertTrue(kept["key_present"])
        self.assertTrue(custody.has_key())
        self.assertEqual(custody.load_key(), key)
        # remove key deletes from custody
        removed = service.save_config("openai", "second-model", remove_key=True)
        self.assertTrue(removed["ok"])
        self.assertFalse(removed["key_present"])
        self.assertFalse(custody.has_key())
        self.assertEqual(custody.load_key(), "")
        self.assertFalse(service.status()["key_present"])
        # configured metadata never contains the key
        raw = (self.tmp / "flex_settings.json").read_text(encoding="utf-8")
        self.assertNotIn(key, raw)
        self.assertEqual(transport.requests, [])

    def test_null_custody_fails_closed_for_key(self) -> None:
        service = FlexService(FlexSettingsStore(self.tmp / "s.json"),
                              custody=NullKeyCustody(),
                              transport=MockTransport())
        with_key = service.save_config("openai", "m1", api_key_input="k")
        self.assertFalse(with_key["ok"])
        self.assertEqual(with_key["reason"], "custody_unavailable")
        saved = service.save_config("openai", "m1")
        self.assertTrue(saved["ok"])
        self.assertFalse(saved["key_present"])
        tested = service.test_connection("openai", "m1", user_tapped=True)
        self.assertEqual(tested["status"], "api_key_missing")
        self.assertFalse(tested["connected"])
        self.assertEqual(service.save_and_use()["reason"], "api_key_missing")

    def test_test_connection_only_on_user_tap_and_honest_statuses(self) -> None:
        service, custody, transport, store, _ = _service(
            self.tmp, reply={"status": 401, "json": {"error": {"message": "bad key"}},
                             "text": '{"error":"bad key"}'}, key="sk-invalid-key")
        not_tapped = service.test_connection("openai", "my-model", user_tapped=False)
        self.assertEqual(not_tapped["status"], "not_tested")
        self.assertFalse(not_tapped["connected"])
        self.assertEqual(transport.requests, [])

        auth_fail = service.test_connection("openai", "my-model", user_tapped=True)
        self.assertEqual(auth_fail["status"], "auth_failed")
        self.assertFalse(auth_fail["connected"])
        self.assertFalse(service.status()["verified"])
        self.assertEqual(service.save_and_use()["reason"], "not_connected")
        self.assertEqual(len(transport.requests), 1)
        # request was a light test call only
        body = transport.requests[0]["body"]
        self.assertEqual(body.get("max_tokens"), 1)
        self.assertEqual(body["messages"][0]["content"], "ping")

        # 404 -> model_not_found
        transport._reply = {"status": 404, "json": {}, "text": ""}
        missing = service.test_connection("openai", "no-such-model", user_tapped=True)
        self.assertEqual(missing["status"], "model_not_found")
        self.assertFalse(missing["connected"])
        # network fault -> network_failed, never connected
        transport._exc = OSError("offline")
        net = service.test_connection("openai", "my-model", user_tapped=True)
        self.assertEqual(net["status"], "network_failed")
        self.assertFalse(net["connected"])
        # invalid endpoint -> endpoint_invalid and no request
        before = len(transport.requests)
        bad_ep = service.test_connection("openai", "my-model",
                                         "https://10.0.0.5/v1", user_tapped=True)
        self.assertEqual(bad_ep["status"], "endpoint_invalid")
        self.assertEqual(len(transport.requests), before)

    def test_connected_then_save_and_use_and_config_change_invalidates(self) -> None:
        service, custody, transport, store, _ = _connected_service(self.tmp)
        status = service.status()
        self.assertTrue(status["verified"])
        self.assertTrue(status["key_present"])
        self.assertEqual(status["provider_id"], "openai")
        self.assertEqual(status["model"], "my-model")
        saved = service.save_and_use()
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["active_model"], "flex")
        self.assertEqual(saved["pill_label"], "Jumi Flex")
        self.assertEqual(saved["flex_mode"], "ask")
        # persists across restart (new store + service on same files)
        store2 = FlexSettingsStore(self.tmp / "flex_settings.json")
        self.assertEqual(store2.load().active_model, "flex")
        self.assertEqual(store2.load().flex_mode, "ask")
        # changing model invalidates the connection proof
        changed = service.save_config("openai", "another-model", api_key_input="")
        self.assertTrue(changed["ok"])
        self.assertFalse(service.status()["verified"])
        # choose back Jumi^2 always allowed
        self.assertTrue(service.set_active_model("jumi2")["ok"])
        # Flex without verified connection is refused
        self.assertEqual(service.set_active_model("flex")["reason"], "not_connected")

    def test_modes_off_ask_auto_and_defaults(self) -> None:
        service, _, _, _, _ = _service(self.tmp)
        self.assertEqual(service.status()["flex_mode"], "ask")
        self.assertEqual(service.status()["active_model"], "jumi2")
        for mode in ("off", "ask", "auto"):
            res = service.set_mode(mode)
            self.assertTrue(res["ok"])
            self.assertEqual(service.status()["flex_mode"], mode)
        self.assertEqual(service.set_mode("always").reason if False else
                         service.set_mode("always")["reason"], "unknown_flex_mode")

    def test_flex_active_requires_ready_key(self) -> None:
        service = FlexService(FlexSettingsStore(self.tmp / "s.json"),
                              custody=MemoryKeyCustody(),
                              transport=MockTransport())
        self.assertTrue(service.save_config("openai", "my-model")["ok"])
        res = service.set_active_model("flex")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "api_key_missing")
        self.assertEqual(service.save_and_use()["reason"], "api_key_missing")


# ---------------------------------------------------------------------------
# Payload safety, secret scan, egress ledger
# ---------------------------------------------------------------------------


class TestFlexPayloadAndSecrets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_env_and_token_files_blocked_from_payload_preview(self) -> None:
        service, _, _, _, _ = _service(self.tmp)
        files = {
            ".env": "OPENAI_API_KEY=sk-env-secret-value-123456\n",
            "prod/.env.local": "RELAY_TOKEN=relay-secret-999999\n",
            "src/app.py": "API_KEY = 'sk-app-secret-123456789'\nprint('ok')\n",
            "README.md": "docs",
        }
        preview = service.build_ask_preview(
            "fix the login bug token=ghp_abcdefgh12345678", files)
        self.assertTrue(preview["redacted"])
        self.assertFalse(preview["key_included"])
        self.assertIn(".env", preview["blocked_files"])
        self.assertIn("prod/.env.local", preview["blocked_files"])
        self.assertNotIn(".env", preview["files"])
        self.assertIn("src/app.py", preview["files"])
        sent = json.dumps(preview["payload"])
        for secret in ("sk-env-secret-value-123456", "relay-secret-999999",
                       "ghp_abcdefgh12345678", "sk-app-secret-123456789"):
            self.assertNotIn(secret, sent)
        self.assertIn("[REDACTED]", sent)
        self.assertNotIn("sk-app-secret", preview["task"])

    def test_runtime_key_never_in_state_preview_logs_ledger_or_repo(self) -> None:
        key = "sk-flex-" + uuid.uuid4().hex + "SECRETTAIL"
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            service, custody, transport, store, ledger = _service(
                self.tmp, key=key,
                reply={"status": 401, "json": {"error": {"message": "bad key " + key}},
                       "text": "bad key " + key})
            auth_fail = service.test_connection("openai", "my-model", user_tapped=True)
            self.assertEqual(auth_fail["status"], "auth_failed")
            transport._reply = _success_reply("openai", text="model answer")
            tested = service.test_connection("openai", "my-model", user_tapped=True)
            self.assertTrue(tested["connected"])
            transport.requests.clear()
            transport._reply = _success_reply("openai", text="patched " + key)
            preview = service.build_ask_preview("change app.py", {"src/app.py": "x = 1"})
            service.save_and_use()
            completed = service.complete("change app.py", {"src/app.py": "x = 1"},
                                         user_confirmed=True)
            status = service.status()
        self.assertTrue(completed["ok"], completed)
        # The provider's echoed key is scrubbed from any returned text.
        self.assertNotIn(key, json.dumps(completed))
        self.assertNotIn(key, json.dumps(preview))
        self.assertNotIn(key, json.dumps(status))
        self.assertNotIn(key, json.dumps(auth_fail))
        self.assertNotIn(key, json.dumps(tested))
        self.assertNotIn(key, out_buf.getvalue())
        self.assertNotIn(key, err_buf.getvalue())
        for path in (self.tmp / "flex_settings.json", self.tmp / "flex_egress.jsonl"):
            self.assertTrue(path.exists(), path)
            self.assertNotIn(key, path.read_text(encoding="utf-8"))
        entries = ledger.entries() if hasattr(ledger, "entries") else []
        for entry in entries:
            self.assertNotIn(key, json.dumps(entry.__dict__ if hasattr(entry, "__dict__") else str(entry)))
        # key is not present in the repository working tree either
        found = []
        for path in ANDROID.rglob("*"):
            if not path.is_file() or path.suffix.lower() in (".pyc", ".jar", ".aar", ".apk"):
                continue
            if "test_flex_providers" in path.name:
                continue  # generated at runtime; nothing hardcoded
            try:
                if key in path.read_text(encoding="utf-8", errors="ignore"):
                    found.append(str(path))
            except OSError:
                continue
        self.assertEqual(found, [])

    def test_egress_ledger_records_without_key(self) -> None:
        key = "sk-ledger-" + uuid.uuid4().hex
        service, custody, transport, store, ledger = _connected_service(self.tmp, key=key)
        service.save_and_use()
        transport._reply = _success_reply("openai", text="done")
        res = service.complete("edit app.py", {"src/app.py": "x=1"}, user_confirmed=True)
        self.assertTrue(res["ok"])
        raw = (self.tmp / "flex_egress.jsonl").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
        purposes = {row.get("purpose") for row in lines}
        self.assertIn("flex_test_connection", purposes)
        self.assertIn("flex_api_call", purposes)
        self.assertNotIn(key, raw)
        for row in lines:
            if row.get("purpose") == "flex_api_call":
                self.assertEqual(row.get("destination"), "api.openai.com")
                self.assertEqual(row.get("port"), 443)
                self.assertIn("my-model", str(row.get("detail") or ""))
        # the key only rides the transient auth header, never the URL/body
        self.assertNotIn(key, json.dumps([r["url"] for r in transport.requests]))
        self.assertNotIn(key, json.dumps([r["body"] for r in transport.requests]))


# ---------------------------------------------------------------------------
# Completion + caps
# ---------------------------------------------------------------------------


class TestFlexCompleteAndCaps(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_off_mode_and_ask_unconfirmed_never_call(self) -> None:
        service, _, transport, _, _ = _connected_service(self.tmp)
        ask_unconfirmed = service.complete("edit", user_confirmed=False)
        self.assertEqual(ask_unconfirmed["status"], "confirmation_required")
        self.assertFalse(ask_unconfirmed["called"])
        self.assertEqual(transport.requests, [])
        service.set_mode("off")
        blocked = service.complete("edit", user_confirmed=True)
        self.assertEqual(blocked["status"], "flex_off")
        self.assertFalse(blocked["called"])
        self.assertEqual(transport.requests, [])

    def test_auto_calls_inside_caps_and_cap_hit_stops(self) -> None:
        service, _, transport, store, _ = _connected_service(self.tmp, mode="auto")
        ok = service.complete("edit app.py", {"src/app.py": "x=1"}, user_confirmed=False)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(service.status()["spent_tokens"], 10)  # 7 + 3 from mock
        # cap hit: token cap reached -> budget_exceeded, no further call
        settings = store.load()
        settings.token_cap = 10
        store.save(settings)
        hit = service.complete("edit again", {"src/app.py": "x=2"}, user_confirmed=False)
        self.assertEqual(hit["status"], "budget_exceeded")
        self.assertFalse(hit["called"])
        self.assertEqual(len(transport.requests), 1)

    def test_no_key_and_auth_fail_fail_closed(self) -> None:
        service, custody, transport, _, _ = _connected_service(self.tmp, mode="auto")
        custody.delete_key()
        res = service.complete("edit", {"src/app.py": "x=1"}, user_confirmed=False)
        self.assertEqual(res["status"], "api_key_missing")
        self.assertEqual(transport.requests, [])
        # wrong key on the wire -> auth_failed, never a fake result
        service2, _, transport2, _, _ = _service(
            self.tmp / "second", mode="auto", key="sk-wrong-key",
            reply={"status": 401, "json": {"error": {"message": "unauthorized"}},
                   "text": "unauthorized"})
        res2 = service2.complete("edit", user_confirmed=False)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["status"], "auth_failed")
        self.assertEqual(len(transport2.requests), 1)


# ---------------------------------------------------------------------------
# Routing + consent integration (seated routing reused)
# ---------------------------------------------------------------------------


class TestFlexRouting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, service, signals, *, mode="ask", user_confirmed=False,
             local_attempt=None, api_parse=None, verify_gate=None,
             files=None, instruction="edit app.py", api_key=None):
        flex_settings = service._store.load()
        settings = service._store.load()
        settings.flex_mode = mode
        service._store.save(settings)
        flex_settings = service._store.load()
        return flex_route_and_attempt(
            signals, RoutingSettings(mode="ask_before_api"), flex_settings, service,
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            local_attempt=local_attempt,
            api_parse=api_parse,
            verify_gate=verify_gate,
            instruction=instruction,
            files=files or {"src/app.py": "x = 1"},
            user_confirmed=user_confirmed,
            api_key=api_key,
        )

    def test_easy_task_never_calls_api(self) -> None:
        for mode in ("ask", "auto"):
            service, _, transport, _, _ = _connected_service(
                self.tmp / mode, mode=mode)
            out = self._run(
                service,
                DemandSignals(scope_files=1, context_chars=2000, ambiguity=0.1,
                              capability=0.95),
                mode=mode,
                local_attempt=lambda est: _attempt(),
                verify_gate=lambda a: True,
            )
            self.assertEqual(out["route"], "local", mode)
            self.assertTrue(out["verified"], mode)
            self.assertTrue(out["apply_allowed"], mode)
            self.assertFalse(out["api_used"], mode)
            self.assertEqual(out["api_calls_allowed"], 1 if mode == "auto" else 0, mode)
            self.assertEqual(transport.requests, [], mode)

    def test_hard_low_confidence_ask_zero_calls_then_confirmed_one_call(self) -> None:
        service, _, transport, _, _ = _connected_service(self.tmp, mode="ask")
        calls = {"local": 0, "gate": 0}

        def weak(est):
            calls["local"] += 1
            return _attempt(confidence=0.2)

        hard = DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65,
                             capability=0.9)
        first = self._run(service, hard, mode="ask", user_confirmed=False,
                          local_attempt=weak,
                          verify_gate=lambda a: calls.__setitem__("gate", calls["gate"] + 1) or True)
        self.assertEqual(calls["local"], 1)
        self.assertTrue(first["api_prompt"])
        self.assertIn(API_PROMPT, first["api_message"])
        self.assertEqual(first["reason_code"], "low_confidence")
        self.assertFalse(first["verified"])
        self.assertFalse(first["apply_allowed"])
        self.assertTrue(first["stopped_before_apply"])
        self.assertEqual(first["api_calls_allowed"], 0)
        self.assertEqual(calls["gate"], 0)
        self.assertEqual(transport.requests, [])
        preview = first["api_preview"]
        self.assertEqual(preview["model"], "my-model")
        self.assertIn("src/app.py", preview["files"])
        self.assertTrue(preview["redacted"])
        self.assertIn("blocked_secret_files", preview)
        ask = first["api_ask_preview"]
        self.assertIn("task", ask)
        self.assertIn("files", ask)
        self.assertIn("blocked_files", ask)
        self.assertFalse(ask["key_included"])

        confirmed = self._run(
            service, hard, mode="ask", user_confirmed=True,
            local_attempt=weak,
            api_parse=lambda text: _attempt(source="api", confidence=0.92),
            verify_gate=lambda a: calls.__setitem__("gate", calls["gate"] + 1) or True,
        )
        self.assertEqual(len(transport.requests), 1)
        self.assertTrue(confirmed["api_used"])
        self.assertTrue(confirmed["verified"])
        self.assertTrue(confirmed["apply_allowed"])
        self.assertEqual(confirmed["final_source"], "api")
        self.assertEqual(confirmed["api_calls_allowed"], 1)

    def test_auto_calls_inside_cap_and_stops_on_cap_hit(self) -> None:
        service, _, transport, store, _ = _connected_service(self.tmp, mode="auto")
        hard = DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65)
        ok = self._run(service, hard, mode="auto", local_attempt=lambda est: _attempt(confidence=0.2),
                       api_parse=lambda text: _attempt(source="api"),
                       verify_gate=lambda a: True)
        self.assertEqual(len(transport.requests), 1)
        self.assertTrue(ok["verified"])
        self.assertTrue(ok["apply_allowed"])
        self.assertTrue(ok["api_used"])
        # cap hit: spent tokens already at cap -> stop, zero further calls
        settings = store.load()
        settings.spent_tokens = settings.token_cap
        store.save(settings)
        transport.requests.clear()
        hit = self._run(service, hard, mode="auto", local_attempt=lambda est: _attempt(confidence=0.2),
                        api_parse=lambda text: _attempt(source="api"),
                        verify_gate=lambda a: True)
        self.assertEqual(len(transport.requests), 0)
        self.assertEqual(hit["reason_code"], "budget_exceeded")
        self.assertTrue(hit["api_prompt"])
        self.assertFalse(hit["apply_allowed"])
        self.assertTrue(hit["stopped_before_apply"])
        self.assertFalse(hit["api_used"])

    def test_off_mode_never_calls_api(self) -> None:
        service, _, transport, _, _ = _connected_service(self.tmp, mode="off")
        hard = DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65)
        out = self._run(service, hard, mode="off", user_confirmed=True,
                        local_attempt=lambda est: _attempt(confidence=0.2),
                        api_parse=lambda text: _attempt(source="api"),
                        verify_gate=lambda a: True)
        self.assertEqual(transport.requests, [])
        self.assertEqual(out["flex_mode"], "off")
        self.assertEqual(out["api_calls_allowed"], 0)
        self.assertFalse(out["api_prompt"])
        self.assertFalse(out["api_used"])
        self.assertFalse(out["apply_allowed"])

    def test_no_key_fails_closed_local_still_runs(self) -> None:
        service = FlexService(FlexSettingsStore(self.tmp / "nokey.json"),
                              custody=MemoryKeyCustody(), transport=MockTransport())
        service.save_config("openai", "my-model")
        service.set_mode("auto")
        hard = DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65)
        out = self._run(service, hard, mode="auto",
                        local_attempt=lambda est: _attempt(confidence=0.2),
                        api_parse=lambda text: _attempt(source="api"),
                        verify_gate=lambda a: True)
        self.assertEqual(service.status()["provider_id"], "openai")
        self.assertFalse(service.status()["key_present"])
        self.assertEqual(out["reason_code"], "api_key_missing")
        self.assertFalse(out["api_used"])
        self.assertFalse(out["apply_allowed"])
        # local easy work still succeeds without any key
        easy = self._run(service, DemandSignals(scope_files=1, context_chars=1000),
                         mode="auto", local_attempt=lambda est: _attempt(),
                         verify_gate=lambda a: True)
        self.assertTrue(easy["verified"])
        self.assertTrue(easy["apply_allowed"])
        self.assertFalse(easy["api_used"])

    def test_ask_confirmed_without_key_makes_no_call(self) -> None:
        service = FlexService(FlexSettingsStore(self.tmp / "nokey2.json"),
                              custody=MemoryKeyCustody(), transport=MockTransport())
        service.save_config("openai", "my-model")
        hard = DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65)
        out = self._run(service, hard, mode="ask", user_confirmed=True,
                        local_attempt=lambda est: _attempt(confidence=0.2),
                        api_parse=lambda text: _attempt(source="api"),
                        verify_gate=lambda a: True)
        self.assertEqual(out["reason_code"], "api_key_missing")
        self.assertFalse(out["api_used"])
        self.assertFalse(out["apply_allowed"])

    def test_mock_api_bad_patch_blocked_at_verify_gate(self) -> None:
        service, _, transport, _, _ = _connected_service(self.tmp, mode="ask")
        hard = DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65)
        # (a) API candidate fails self-check (tests not passed) -> gate not called
        gate_calls = {"n": 0}
        bad_tests = self._run(
            service, hard, mode="ask", user_confirmed=True,
            local_attempt=lambda est: _attempt(confidence=0.2),
            api_parse=lambda text: _attempt(source="api", tests_passed=False),
            verify_gate=lambda a: gate_calls.__setitem__("n", gate_calls["n"] + 1) or True,
        )
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(bad_tests["reason_code"], "test_failed")
        self.assertFalse(bad_tests["verified"])
        self.assertFalse(bad_tests["apply_allowed"])
        self.assertTrue(bad_tests["stopped_before_apply"])
        self.assertEqual(gate_calls["n"], 0)
        # (b) API candidate passes self-check but the verify gate refuses
        transport.requests.clear()
        refused = self._run(
            service, hard, mode="ask", user_confirmed=True,
            local_attempt=lambda est: _attempt(confidence=0.2),
            api_parse=lambda text: _attempt(source="api", confidence=0.95),
            verify_gate=lambda a: False,
        )
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(refused["reason_code"], "test_failed")
        self.assertFalse(refused["verified"])
        self.assertFalse(refused["apply_allowed"])
        self.assertTrue(refused["stopped_before_apply"])


# ---------------------------------------------------------------------------
# Kotlin / manifest / strings source contracts (composer pill + sheet + setup)
# ---------------------------------------------------------------------------


class TestFlexUiSourceContracts(unittest.TestCase):
    def _read(self, rel: str) -> str:
        return (ANDROID / rel).read_text(encoding="utf-8")

    def test_composer_pill_beside_plus_and_controls_unchanged(self) -> None:
        main = self._read("app/src/main/java/dev/jumi/voice/MainActivity.kt")
        self.assertIn("modelPillButton", main)
        # two-line composer: compact model chip row above the input row
        pill_add = main.index("composerTop.addView(modelPillButton")
        plus_idx = main.index("composerRow.addView(plusButton)", pill_add)
        input_idx = main.index("composerRow.addView(chatInput)", plus_idx)
        mic_idx = main.index("composerRow.addView(micButton)", input_idx)
        call_idx = main.index("composerRow.addView(callButton)", mic_idx)
        send_idx = main.index("composerRow.addView(sendButton)", call_idx)
        self.assertLess(plus_idx, input_idx)
        self.assertLess(input_idx, mic_idx)
        self.assertLess(call_idx, send_idx)
        self.assertIn("composer.addView(composerTop)", main)
        self.assertIn("composer.addView(composerRow)", main)
        # no emoji icons in the composer (vector ImageButtons instead)
        composer = main[main.index("val composer = "):main.index("screenRoot.addView(quoteBar)")]
        self.assertNotIn("🎤", composer)
        self.assertNotIn("☎", composer)
        self.assertIn("R.drawable.ic_mic", composer)
        self.assertIn("R.drawable.ic_call", composer)
        self.assertIn("R.drawable.ic_arrow_up", composer)
        # pill label shows the active model
        self.assertIn("updateModelPill", main)
        self.assertIn("FlexUiModel.pillLabel", main)
        # sheet: exactly the 2-row model, Done persists, no preset rows
        self.assertIn("showModelPickerSheet", main)
        self.assertIn("FlexUiModel.rows(", main)
        self.assertIn("flex_model_picker_title", main)
        self.assertIn("FlexUiModel.finishPicker", main)
        self.assertIn("AndroidFlexModelPrefs", main)
        sheet = main[main.index("private fun showModelPickerSheet"):]
        sheet = sheet[: sheet.index("\n    }\n") + 1]
        for preset_id in ("openai", "anthropic", "google_gemini", "deepseek",
                          "openrouter", "generic"):
            self.assertNotIn(preset_id, sheet)
        self.assertNotIn("PROVIDER_PRESETS", sheet)

    def test_choose_model_sheet_copy_exactly_two_rows(self) -> None:
        strings = self._read("app/src/main/res/values/strings.xml")
        self.assertIn("Choose a model", strings)
        self.assertIn(">Jumi^2<", strings)
        self.assertIn(">Jumi Flex<", strings)
        self.assertIn(">Default<", strings)
        self.assertIn(">Bring your API to power Jumi Harness<", strings)
        self.assertIn(">Done<", strings)
        ui = self._read("app/src/main/java/dev/jumi/voice/flex/FlexUiModel.kt")
        self.assertIn('"Jumi^2"', ui)
        self.assertIn('"Jumi Flex"', ui)
        self.assertIn('"Default"', ui)
        self.assertIn('"Bring your API to power Jumi Harness"', ui)
        self.assertIn("listOf(FlexModel.JUMI2, FlexModel.FLEX)", ui)
        enum_block = ui[ui.index("enum class FlexModel"): ui.index("data class FlexPickerRow")]
        for provider in ("OpenAI", "Anthropic", "Gemini", "DeepSeek", "OpenRouter"):
            self.assertNotIn(provider, enum_block)

    def test_flex_setup_screen_and_keystore_custody_contracts(self) -> None:
        activity = self._read("app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt")
        normalized = " ".join(activity.split())
        self.assertIn("FlexTokenStore", activity)
        self.assertIn(
            "inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD",
            normalized,
        )
        self.assertIn("onTestConnectionTapped", activity)
        self.assertIn("flexTest(", activity)
        self.assertIn("onSaveAndUseTapped", activity)
        self.assertIn("connectedSignature", activity)
        self.assertIn("flexSaveAndUse", activity)
        self.assertIn("onRemoveKeyTapped", activity)
        self.assertIn("FLEX_PRESET_LABELS", activity)
        self.assertIn("flex_model_hint", activity)
        self.assertNotIn("Log.", activity)
        token = self._read("app/src/main/java/dev/jumi/voice/FlexTokenStore.kt")
        self.assertIn("AndroidKeyStore", token)
        self.assertIn("AES/GCM/NoPadding", token)
        self.assertNotIn("Log.", token)
        manifest = self._read("app/src/main/AndroidManifest.xml")
        self.assertIn('.JumiFlexActivity', manifest)
        strings = self._read("app/src/main/res/values/strings.xml")
        for label in ("Jumi Flex setup", "Test connection", "Save &amp; use",
                      "Remove key", ">Off<", ">Ask<", ">Auto<"):
            self.assertIn(label, strings)
        presets = self._read("app/src/main/java/dev/jumi/voice/flex/FlexUiModel.kt")
        for provider in ("OpenAI", "Anthropic", "Google Gemini", "DeepSeek",
                         "OpenRouter", "Generic OpenAI-compatible"):
            self.assertIn(provider, presets)


if __name__ == "__main__":
    unittest.main()
