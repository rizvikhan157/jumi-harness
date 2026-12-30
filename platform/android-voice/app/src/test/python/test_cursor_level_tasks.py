"""Cursor-level pocket code jobs tests (30 Dec 2026).

Code-side / CI proof only - no phone, live model weights, API key, benchmark
or Cursor-parity claim. All API, runner and CI HTTP calls use injected fakes;
no test touches the network.

Covered:
  * Task 1 capability-aware routing: easy -> local with no API prompt; hard ->
    bounded local best effort then API prompt with the honest reason and the
    bad patch NOT applied; test-fail -> stop before apply; obvious-big ->
    up-front API recommendation; ask/auto settings, own-key cost/token/time
    cap, no-key fail closed; redacted payload (no secrets/.env sent); API mock
    result still goes through the verify gate before apply.
  * Task 2 dynamic preview + dependency: lockfile-only plan, default-deny
    egress grant + ledger, scrubbed env, storage/time cap, cleanup on every
    failure, missing runner/preview honest fail-closed.
  * Task 3 user-repo CI hookup: trigger/status/logs/cancel/artifacts with a
    mock GitHub client, token never stored/leaked, honest workflow_missing /
    permission_denied, poll backoff + persisted resume, summary-only
    artifacts with no auto-install.
  * Task 4 rename/refactor: whole-repo multi-file diff preview, no write
    before approval, per-file/hunk approval, undo restore, stale-base stop,
    ambiguous/dynamic/non-code references stop and ask.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime.capability_routing import (  # noqa: E402
    API_PROMPT,
    AttemptResult,
    DemandSignals,
    FailureAttempt,
    LocalJumi2Slot,
    OpenAiCompatibleAdapter,
    RoutingSettings,
    RoutingSettingsStore,
    decide_route,
    estimate_demand,
    prepare_api_payload,
    route_and_attempt,
    self_check,
    validate_settings,
)
from jumi_runtime.pocket_runtime.ci_hookup import (  # noqa: E402
    CiWatchService,
    GitHubActionsClient,
)
from jumi_runtime.pocket_runtime.dynamic_preview import (  # noqa: E402
    DEPENDENCY_EGRESS_HOSTS,
    DynamicPreviewLimits,
    DynamicPreviewService,
    plan_dynamic_install,
)
from jumi_runtime.pocket_runtime.egress import EgressLedger, EgressPolicy  # noqa: E402
from jumi_runtime.pocket_runtime.refactor import RefactorService  # noqa: E402


class FakeSlotProvider:
    """Test double for a loaded local Jumi^2 provider (no reasoning)."""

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


class TestCapabilityRouting(unittest.TestCase):
    def test_easy_fixture_runs_local_with_no_api_prompt(self) -> None:
        class NoApi:
            def __init__(self):
                self.calls = 0

            def key_available(self):
                return True

            def complete(self, payload):
                self.calls += 1
                raise AssertionError("API must not be called for an easy job")

        api = NoApi()
        gate_calls = []
        result = route_and_attempt(
            DemandSignals(scope_files=1, context_chars=2000, ambiguity=0.1,
                          capability=0.95),
            RoutingSettings(),
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            local_attempt=lambda est: _attempt(),
            api_adapter=api,
            verify_gate=lambda a: gate_calls.append(a) or True,
        )
        self.assertEqual(result["route"], "local")
        self.assertFalse(result["api_prompt"])
        self.assertTrue(result["verified"])
        self.assertTrue(result["apply_allowed"])
        self.assertEqual(result["final_source"], "local")
        self.assertEqual(api.calls, 0)
        self.assertEqual(len(gate_calls), 1)
        self.assertEqual(result["reason_code"], "ok")

    def test_hard_fixture_bounded_effort_then_api_prompt_bad_patch_not_applied(self) -> None:
        calls = {"local": 0, "gate": 0}

        def local_attempt(est):
            calls["local"] += 1
            return _attempt(confidence=0.2, tests_passed=True)  # weak candidate

        result = route_and_attempt(
            DemandSignals(scope_files=2, context_chars=5000, ambiguity=0.65,
                          capability=0.9),
            RoutingSettings(mode="ask_before_api"),
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            local_attempt=local_attempt,
            verify_gate=lambda a: calls.__setitem__("gate", calls["gate"] + 1) or True,
        )
        self.assertEqual(calls["local"], 1)  # bounded best effort ran first
        self.assertTrue(result["api_prompt"])
        self.assertIn(API_PROMPT, result["api_message"])
        self.assertEqual(result["reason_code"], "low_confidence")
        self.assertFalse(result["verified"])
        self.assertFalse(result["apply_allowed"])
        self.assertTrue(result["stopped_before_apply"])
        self.assertEqual(calls["gate"], 0)  # bad patch never reached apply gate
        self.assertEqual(result["best_effort"]["source"], "local")

    def test_test_fail_fixture_stops_before_apply(self) -> None:
        calls = {"gate": 0}
        result = route_and_attempt(
            DemandSignals(scope_files=2, context_chars=4000, ambiguity=0.65),
            RoutingSettings(),
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            local_attempt=lambda est: _attempt(tests_passed=False, confidence=0.9),
            verify_gate=lambda a: calls.__setitem__("gate", calls["gate"] + 1) or True,
        )
        self.assertEqual(result["reason_code"], "test_failed")
        self.assertFalse(result["apply_allowed"])
        self.assertTrue(result["stopped_before_apply"])
        self.assertEqual(calls["gate"], 0)
        self.assertTrue(result["api_prompt"])
        self.assertFalse(result["best_effort"]["tests_passed"])

    def test_obvious_big_job_recommends_api_up_front_with_bounded_plan(self) -> None:
        result = route_and_attempt(
            DemandSignals(scope_files=14, context_chars=2000, ambiguity=0.2,
                          scope_kind="architecture"),
            RoutingSettings(mode="ask_before_api"),
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            local_attempt=lambda est: _attempt(confidence=0.9),
            verify_gate=lambda a: True,
        )
        self.assertEqual(result["route"], "api_recommended")
        self.assertTrue(result["api_prompt"])
        self.assertIn(result["reason_code"], ("scope_too_large", "capability_limit"))
        self.assertFalse(result["apply_allowed"])
        self.assertIn("best_effort", result)  # bounded plan may be shown, never applied

    def test_estimate_and_route_rules_never_over_escalate(self) -> None:
        easy = estimate_demand(DemandSignals(scope_files=1, context_chars=2000))
        self.assertFalse(easy.hard)
        self.assertEqual(decide_route(easy, RoutingSettings())["route"], "local")
        big = estimate_demand(DemandSignals(scope_files=7, context_chars=1000))
        self.assertTrue(big.hard and big.obvious_big is False)
        self.assertEqual(big.primary_reason, "scope_too_large")
        architecture = estimate_demand(DemandSignals(scope_kind="architecture"))
        self.assertTrue(architecture.hard and architecture.obvious_big)
        local_only = decide_route(architecture, RoutingSettings(mode="local_only"))
        self.assertFalse(local_only["api_prompt"])
        self.assertEqual(local_only["reason"], "cloud_disabled_local_only")
        budget = estimate_demand(DemandSignals(token_budget=9000, remaining_tokens=1000))
        self.assertIn("budget_exceeded", budget.reasons)
        lowcap = estimate_demand(DemandSignals(capability=0.3))
        self.assertEqual(lowcap.primary_reason, "capability_limit")

    def test_settings_defaults_validation_and_no_raw_key_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RoutingSettingsStore(Path(tmp) / "routing.json")
            self.assertEqual(store.load().mode, "ask_before_api")
            bad, errors = validate_settings({"mode": "cloud_always",
                                             "api_cost_cap_usd": -1})
            self.assertIn("unknown_mode", errors)
            self.assertIn("bad_api_cost_cap_usd", errors)
            ok = store.save(RoutingSettings(mode="auto_with_key", api_cost_cap_usd=1.5,
                                            api_token_cap=5000, key_handle="custody:gh"))
            self.assertTrue(ok["ok"])
            raw = (Path(tmp) / "routing.json").read_text(encoding="utf-8")
            loaded = store.load()
            self.assertEqual(loaded.mode, "auto_with_key")
            self.assertEqual(loaded.key_handle, "custody:gh")
            # a raw key-looking value is never persisted
            self.assertNotIn("sk-", raw)
            self.assertNotIn("ghp_", raw)

    def test_no_key_fails_closed_and_auto_with_key_respects_costs(self) -> None:
        # auto mode without a key -> bounded local, honest api_key_missing.
        out = route_and_attempt(
            DemandSignals(scope_files=8), RoutingSettings(mode="auto_with_key"),
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            local_attempt=lambda est: _attempt(confidence=0.3),
            verify_gate=lambda a: True,
        )
        self.assertEqual(out["reason_code"], "api_key_missing")
        self.assertFalse(out["apply_allowed"])
        self.assertFalse(out["api_prompt"])

        # auto with key but cap already spent -> stop, budget_exceeded, no call.
        calls = {"n": 0}

        def transport(request):
            calls["n"] += 1
            raise AssertionError("must not call when cap exceeded")

        settings = RoutingSettings(mode="auto_with_key", api_cost_cap_usd=0.01,
                                   spent_cost_usd=0.01)
        adapter = OpenAiCompatibleAdapter(
            endpoint="https://api.example.com/v1", model="m",
            key_provider=lambda: "sk-test-transient", transport=transport,
            settings=settings,
        )
        stopped = route_and_attempt(
            DemandSignals(scope_kind="architecture"),
            settings,
            local_slot=LocalJumi2Slot(FakeSlotProvider()),
            api_adapter=adapter,
            api_payload={"messages": [], "files": {}, "model": "m"},
            api_parse=lambda text: _attempt(source="api"),
            verify_gate=lambda a: True,
        )
        self.assertEqual(stopped["route"], "stop")
        self.assertEqual(stopped["reason_code"], "budget_exceeded")
        self.assertTrue(stopped["api_prompt"])
        self.assertFalse(stopped["api_used"])
        self.assertEqual(calls["n"], 0)

    def test_secrets_and_env_never_sent_api_preview_is_redacted(self) -> None:
        payload = prepare_api_payload(
            instruction="fix auth using password=hunter2 and token ghp_abcdefgh12345678",
            files={
                ".env": "API_KEY=sk-live-secret\n",
                "config/.env.local": "DB_PASS=topsecret\n",
                "app.py": "def run():\n    token = 'abc'\n    # api_key=abcd1234\n",
            },
            model="gpt-x",
        )
        blob = json.dumps(payload)
        self.assertTrue(payload["redacted"])
        self.assertIn(".env", payload["blocked_secret_files"])
        self.assertNotIn("hunter2", blob)
        self.assertNotIn("ghp_abcdefgh12345678", blob)
        self.assertNotIn("sk-live-secret", blob)
        self.assertNotIn("topsecret", blob)
        self.assertNotIn("abcd1234", blob)
        self.assertEqual(sorted(payload["files"].keys()), ["app.py"])

    def test_api_mock_result_still_needs_verify_gate_and_redacted_request(self) -> None:
        sent = []

        def transport(request):
            sent.append(request)
            body = request["body"]
            self.assertEqual(body["model"], "gpt-x")
            return {
                "status": 200,
                "json": {
                    "choices": [{"message": {"content": "patched"}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                    "cost_usd": 0.02,
                },
            }

        settings = RoutingSettings(mode="auto_with_key", api_cost_cap_usd=1.0,
                                   api_token_cap=1000, api_time_cap_s=60)
        adapter = OpenAiCompatibleAdapter(
            endpoint="https://api.example.com/v1", model="gpt-x",
            key_provider=lambda: "sk-mock-key-123", transport=transport,
            settings=settings,
        )
        payload = prepare_api_payload(
            instruction="rename helper", files={".env": "SECRET=zzz", "a.py": "x"},
            model="gpt-x",
        )
        gate = []
        out = route_and_attempt(
            DemandSignals(scope_kind="design_decision"),
            settings,
            local_slot=LocalJumi2Slot(None),
            api_adapter=adapter,
            api_payload=payload,
            api_parse=lambda text: _attempt(source="api", summary="api patch"),
            api_confirmed=True,
            verify_gate=lambda a: gate.append(a) or True,
        )
        self.assertTrue(out["api_used"], out)
        self.assertTrue(out["apply_allowed"])
        self.assertEqual(out["final_source"], "api")
        self.assertEqual(len(gate), 1)  # API candidate went through verify gate
        self.assertEqual(out["api_preview"]["redacted"], True)
        self.assertIn(".env", out["api_preview"]["blocked_secret_files"])
        self.assertEqual(len(sent), 1)
        # the key is only in the transient Authorization header, never the body
        self.assertNotIn("sk-mock-key-123", json.dumps(sent[0]["body"]))
        self.assertNotIn("sk-mock-key-123", json.dumps(out))
        self.assertEqual(settings.spent_tokens, 20)
        self.assertAlmostEqual(settings.spent_cost_usd, 0.02)
        # a failing verify gate still blocks apply even for a good API result
        out2 = route_and_attempt(
            DemandSignals(scope_kind="design_decision"), settings,
            local_slot=LocalJumi2Slot(None), api_adapter=adapter,
            api_payload=payload,
            api_parse=lambda text: _attempt(source="api"),
            api_confirmed=True,
            verify_gate=lambda a: False,
        )
        self.assertFalse(out2["apply_allowed"])
        self.assertTrue(out2["stopped_before_apply"])
        self.assertEqual(out2["reason_code"], "test_failed")
        # a bad API candidate (tests fail) is rejected by self_check first
        gate_bad = []
        out3 = route_and_attempt(
            DemandSignals(scope_kind="design_decision"), settings,
            local_slot=LocalJumi2Slot(None), api_adapter=adapter,
            api_payload=payload,
            api_parse=lambda text: _attempt(source="api", tests_passed=False),
            api_confirmed=True,
            verify_gate=lambda a: gate_bad.append(a) or True,
        )
        self.assertFalse(out3["apply_allowed"])
        self.assertEqual(out3["reason_code"], "test_failed")
        self.assertEqual(gate_bad, [])

    def test_api_adapter_fail_closed_without_transport_or_key(self) -> None:
        no_transport = OpenAiCompatibleAdapter(
            endpoint="https://api.example.com/v1", model="m",
            key_provider=lambda: "k", transport=None,
        )
        res = no_transport.complete({"messages": [], "files": {}})
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "api_transport_unavailable")
        no_key = OpenAiCompatibleAdapter(
            endpoint="https://api.example.com/v1", model="m", key_provider=lambda: "",
            transport=lambda r: {"status": 200, "json": {}},
        )
        res2 = no_key.complete({"messages": [], "files": {}})
        self.assertEqual(res2["reason"], "api_key_missing")

    def test_local_slot_unavailable_fails_closed_without_fake_apply(self) -> None:
        calls = {"gate": 0}
        out = route_and_attempt(
            DemandSignals(scope_files=1), RoutingSettings(),
            local_slot=LocalJumi2Slot(None),
            local_attempt=lambda est: _attempt(),
            verify_gate=lambda a: calls.__setitem__("gate", calls["gate"] + 1) or True,
        )
        self.assertFalse(out["apply_allowed"])
        self.assertTrue(out["stopped_before_apply"])
        self.assertEqual(out["reason_code"], "capability_limit")
        self.assertEqual(calls["gate"], 0)
        chk = self_check(FailureAttempt("jumi2_slot_not_loaded"),
                         estimate_demand(DemandSignals()))
        self.assertFalse(chk["ok"])
        self.assertEqual(chk["reason_code"], "capability_limit")


class TestDynamicPreview(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.ledger = EgressLedger(self.root / "egress.jsonl")
        self.egress = EgressPolicy(self.ledger)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _js_ws(self) -> None:
        (self.ws / "package.json").write_text('{"name":"demo","scripts":{"dev":"node server.js"}}',
                                              encoding="utf-8")
        (self.ws / "package-lock.json").write_text('{"lockfileVersion":3}', encoding="utf-8")
        (self.ws / "server.js").write_text("console.log('hi')\n", encoding="utf-8")
        (self.ws / ".env").write_text("STRIPE_SECRET=should-not-copy\n", encoding="utf-8")

    def test_plan_requires_lockfile_and_json_marker(self) -> None:
        self.assertFalse(plan_dynamic_install(self.ws)["dynamic"])
        (self.ws / "package.json").write_text("{}", encoding="utf-8")
        no_lock = plan_dynamic_install(self.ws)
        self.assertFalse(no_lock["ok"])
        self.assertEqual(no_lock["reason"], "lockfile_required")
        (self.ws / "package-lock.json").write_text("{}", encoding="utf-8")
        plan = plan_dynamic_install(self.ws)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["command"][:2], ["npm", "ci"])
        self.assertIn("--ignore-scripts", plan["command"])
        self.assertEqual(plan["egress_hosts"], list(DEPENDENCY_EGRESS_HOSTS))

    def test_install_requires_egress_permission_and_scrubs_env(self) -> None:
        self._js_ws()
        seen = {}

        def fake_runner(req):
            seen.update(req)
            env_keys = set(req["env"].keys())
            for secret in ("STRIPE_SECRET", "GITHUB_TOKEN", "JUMI_TEST_SECRET"):
                self.assertNotIn(secret, env_keys)
            return {"exit_code": 0, "stdout": "", "stderr": "", "duration_s": 0.1,
                    "storage_bytes": 128}

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_x", "JUMI_TEST_SECRET": "s3"}):
            svc = DynamicPreviewService(self.root / "tmp", dependency_runner=fake_runner)
            denied = svc.install_dependencies(self.ws, "ws1", egress=self.egress,
                                              user_confirmed=False)
            self.assertFalse(denied["ok"])
            self.assertTrue(denied["reason"].startswith("egress_denied"))
            self.assertTrue(denied["temp_cleaned"])
            self.assertEqual(seen, {})
            allowed = svc.install_dependencies(self.ws, "ws1", egress=self.egress,
                                               user_confirmed=True)
        self.assertTrue(allowed["ok"], allowed)
        self.assertTrue(allowed["installed"])
        self.assertFalse(allowed["secret_env_passed"])
        self.assertEqual(seen["command"][:2], ["npm", "ci"])
        self.assertIn("registry.npmjs.org", seen["allowed_hosts"])
        copy_dir = Path(allowed["cwd"])
        self.assertTrue(copy_dir.is_dir())
        self.assertFalse((copy_dir / ".env").exists())  # secrets never copied
        # egress ledger recorded the allowed transfer authorization
        entries = self.ledger.entries()
        self.assertTrue(any(e.allowed for e in entries))
        # stop removes the disposable copy
        stopped = svc.stop("ws1")
        self.assertTrue(stopped["temp_cleaned"])
        self.assertFalse(copy_dir.exists())

    def test_install_caps_and_cleanup_on_failure_paths(self) -> None:
        self._js_ws()
        cases = [
            (lambda req: {"exit_code": 1, "stderr": "npm ERR! boom", "duration_s": 0.1},
             "install_failed"),
            (lambda req: {"exit_code": 0, "duration_s": 0.1, "storage_bytes": 10_000},
             "storage_cap_exceeded"),
            (lambda req: (_ for _ in ()).throw(subprocess.TimeoutExpired("npm", 1)),
             "install_timeout"),
            (lambda req: {"exit_code": 0, "duration_s": 99.0},
             "time_cap_exceeded"),
        ]
        for runner, expected in cases:
            svc = DynamicPreviewService(self.root / "tmp", dependency_runner=runner)
            out = svc.install_dependencies(
                self.ws, "ws1", egress=EgressPolicy(EgressLedger(self.root / "e2.jsonl")),
                user_confirmed=True, limits=DynamicPreviewLimits(max_storage_bytes=512),
            )
            self.assertFalse(out["ok"], expected)
            self.assertEqual(out["reason"], expected)
            self.assertTrue(out["temp_cleaned"])
            leftovers = list((self.root / "tmp").glob("jumi-dyn-*"))
            self.assertEqual(leftovers, [])

    def test_missing_runner_and_missing_preview_fail_closed(self) -> None:
        self._js_ws()
        with mock.patch("shutil.which", return_value=None):
            svc = DynamicPreviewService(self.root / "tmp")
            out = svc.install_dependencies(self.ws, "ws1", egress=self.egress,
                                           user_confirmed=True)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "dependency_toolchain_unavailable")
        self.assertTrue(out["temp_cleaned"])

        svc2 = DynamicPreviewService(
            self.root / "tmp2",
            dependency_runner=lambda req: {"exit_code": 0, "duration_s": 0.01,
                                           "storage_bytes": 10},
            preview_runner=None,
        )
        out2 = svc2.start(self.ws, "ws2", egress=self.egress, user_confirmed=True)
        self.assertFalse(out2["ok"])
        self.assertFalse(out2["running"])
        self.assertEqual(out2["reason"], "preview_runner_unavailable")
        self.assertTrue(out2["temp_cleaned"])

    def test_dynamic_preview_runs_and_stops_with_limits(self) -> None:
        self._js_ws()
        previews = []

        def preview_runner(req):
            previews.append(req)
            return {"ok": True, "url": "http://127.0.0.1:4173/"}

        svc = DynamicPreviewService(
            self.root / "tmp",
            dependency_runner=lambda req: {"exit_code": 0, "duration_s": 0.01,
                                           "storage_bytes": 64},
            preview_runner=preview_runner,
        )
        out = svc.start(self.ws, "ws3", egress=self.egress, user_confirmed=True)
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["running"])
        self.assertEqual(out["url"], "http://127.0.0.1:4173/")
        self.assertFalse(out["phone_gradle_build_claimed"])
        self.assertEqual(len(previews), 1)
        self.assertTrue((Path(previews[0]["cwd"]) / "server.js").is_file())
        stopped = svc.stop("ws3")
        self.assertTrue(stopped["temp_cleaned"])
        self.assertFalse(Path(previews[0]["cwd"]).exists())

        # static workspace -> no dynamic preview claimed
        static_ws = self.root / "static"
        static_ws.mkdir()
        (static_ws / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
        out_static = svc.start(static_ws, "ws4", egress=self.egress, user_confirmed=True)
        self.assertFalse(out_static["dynamic"])
        self.assertEqual(out_static["status"], "static_only")


class TestCiHookup(unittest.TestCase):
    def _client(self, transport, *, token="ghp_tok_secret_value", repo="me/app"):
        return GitHubActionsClient(
            allowed_repo=repo,
            token_provider=lambda: token,
            transport=transport,
        )

    def test_repo_pin_and_trigger_status_logs_cancel_artifacts(self) -> None:
        calls = []

        def transport(method, url, headers, body):
            calls.append((method, url, headers, body))
            if url.endswith("/dispatches"):
                return {"status": 204, "json": None, "text": ""}
            if "/runs?branch=" in url:
                return {"status": 200, "json": {"workflow_runs": [{"id": 99}]}}
            if url.endswith("/runs/99"):
                return {"status": 200, "json": {"status": "completed",
                                                "conclusion": "success",
                                                "html_url": "https://github.com/me/app/actions/runs/99"}}
            if url.endswith("/runs/99/logs"):
                return {"status": 200, "json": None,
                        "text": "log line token=ghp_tok_secret_value gh=ghp_othersecret12345678"}
            if url.endswith("/cancel"):
                return {"status": 202, "json": None, "text": ""}
            if url.endswith("/artifacts"):
                return {"status": 200, "json": {"artifacts": [
                    {"id": 7, "name": "apk", "size_in_bytes": 1234, "expired": False,
                     "html_url": "https://github.com/me/app/suites/1/artifacts/7"}]}}
            return {"status": 404, "json": None, "text": ""}

        client = self._client(transport)
        trig = client.trigger("android.yml", "main", {"note": "hello password=hunter2"})
        self.assertTrue(trig["ok"], trig)
        self.assertEqual(trig["status"], "triggered")
        self.assertEqual(trig["run_id"], "99")
        self.assertFalse(trig["token_included"])
        self.assertNotIn("hunter2", json.dumps(calls[0][3]))  # inputs scrubbed
        self.assertIn("ghp_tok_secret_value", calls[0][2]["Authorization"])  # transient header
        status = client.status("99")
        self.assertTrue(status["ok"])
        self.assertEqual(status["status"], "success")
        logs = client.logs("99")
        self.assertTrue(logs["ok"])
        self.assertNotIn("ghp_tok_secret_value", logs["text"])
        self.assertIn("[REDACTED]", logs["text"])
        cancel = client.cancel("99")
        self.assertEqual(cancel["status"], "cancel_requested")
        arts = client.artifacts("99")
        self.assertTrue(arts["ok"])
        self.assertTrue(arts["summary_only"])
        self.assertFalse(arts["auto_install"])
        self.assertFalse(arts["download_started"])
        self.assertEqual(arts["artifacts"][0]["name"], "apk")

    def test_honest_states_no_fake_green(self) -> None:
        def t404(method, url, headers, body):
            return {"status": 404, "json": None, "text": ""}

        c404 = self._client(t404)
        wf = c404.trigger("missing.yml", "main")
        self.assertFalse(wf["ok"])
        self.assertEqual(wf["status"], "workflow_missing")

        def t401(method, url, headers, body):
            return {"status": 401, "json": None, "text": ""}

        c401 = self._client(t401)
        self.assertEqual(c401.trigger("android.yml", "main")["status"], "permission_denied")

        def t_unknown(method, url, headers, body):
            return {"status": 200, "json": {"status": "completed",
                                            "conclusion": "something_unknown"}}

        st = self._client(t_unknown).status("5")
        self.assertEqual(st["status"], "pending")  # never green without success

        def t_pending(method, url, headers, body):
            return {"status": 200, "json": {"status": "in_progress", "conclusion": None}}

        self.assertEqual(self._client(t_pending).status("5")["status"], "pending")

        no_token = GitHubActionsClient(allowed_repo="me/app", token_provider=lambda: "",
                                       transport=t404)
        res = no_token.trigger("android.yml", "main")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "token_missing")
        with self.assertRaises(ValueError):
            GitHubActionsClient(allowed_repo="bad repo!!", token_provider=lambda: "x")

    def test_watch_service_backoff_resume_cancel_and_no_token_leak(self) -> None:
        clock = {"now": 1000.0}
        token = "ghp_super_secret_token_123"
        polls = {"status": 0}

        def transport(method, url, headers, body):
            if url.endswith("/dispatches"):
                return {"status": 204, "json": None, "text": ""}
            if "/runs?branch=" in url:
                return {"status": 200, "json": {"workflow_runs": [{"id": 55}]}}
            if url.endswith("/runs/55"):
                polls["status"] += 1
                if polls["status"] == 1:
                    return {"status": 200, "json": {"status": "in_progress", "conclusion": None}}
                return {"status": 200, "json": {"status": "completed", "conclusion": "success"}}
            if url.endswith("/cancel"):
                return {"status": 202, "json": None, "text": ""}
            return {"status": 404, "json": None, "text": ""}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "ci_state.json"
            notifications = []
            client = GitHubActionsClient(allowed_repo="me/app",
                                         token_provider=lambda: token,
                                         transport=transport, clock=lambda: clock["now"])
            svc = CiWatchService(state_path, client, clock=lambda: clock["now"],
                                 poll_base_s=10, poll_max_s=25,
                                 notify=lambda n: notifications.append(n))
            started = svc.start_watch("android.yml", "main", {"k": "v"})
            self.assertTrue(started["ok"])
            watch_id = started["watch_id"]
            self.assertEqual(started["run_id"], "55")
            raw = state_path.read_text(encoding="utf-8")
            self.assertNotIn(token, raw)  # token never persisted
            first = svc.poll(watch_id, now=1000.0)
            self.assertTrue(first["polled"])
            self.assertEqual(first["state"], "pending")
            self.assertEqual(first["next_poll_in"], 10)
            # backoff gate: too early -> no poll
            early = svc.poll(watch_id, now=1005.0)
            self.assertFalse(early["polled"])
            self.assertEqual(early["next_poll_in"], 5)
            # persisted watch resumes in a fresh service instance at due time
            svc2 = CiWatchService(state_path, client, clock=lambda: clock["now"],
                                  poll_base_s=10, poll_max_s=25,
                                  notify=lambda n: notifications.append(n))
            done = svc2.poll(watch_id, now=1011.0)
            self.assertTrue(done["polled"])
            self.assertEqual(done["state"], "success")
            self.assertIsNotNone(done["notification"])
            self.assertFalse(done["notification"]["auto_install"])
            self.assertEqual(len(notifications), 1)
            resumed = svc2.resume(now=2000.0)
            self.assertEqual(resumed["resumed"], 0)  # terminal watch not repolled

            cancel_started = svc2.start_watch("android.yml", "main", {})
            cancel_id = cancel_started["watch_id"]
            # new watch got run 55 already; cancel path honest
            cancelled = svc2.cancel(cancel_id)
            self.assertTrue(cancelled["ok"])
            watches = {w["watch_id"]: w for w in svc2.list_watches()}
            self.assertEqual(watches[cancel_id]["state"], "cancelled")


class TestRefactor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws_id = "a1b2c3d4"
        self.ws = self.root / self.ws_id
        (self.ws / "pkg").mkdir(parents=True)
        (self.ws / "tests").mkdir()
        self.lib = self.ws / "pkg" / "lib.py"
        self.app = self.ws / "pkg" / "app.py"
        self.test = self.ws / "tests" / "test_app.py"
        self.lib.write_text(
            "def calc_total(items):\n    total = 0\n    for i in items:\n        total += i\n    return total\n",
            encoding="utf-8",
        )
        self.app.write_text(
            "from pkg.lib import calc_total\n\n\ndef run():\n    return calc_total([1, 2])\n",
            encoding="utf-8",
        )
        self.test.write_text(
            "from pkg.lib import calc_total\n\n\ndef test_run():\n    assert calc_total([1]) == 1\n",
            encoding="utf-8",
        )
        self.svc = RefactorService(self.root, undo_root=self.root / "_undo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multi_file_diff_preview_no_write_before_approval(self) -> None:
        originals = {p: p.read_text(encoding="utf-8") for p in (self.lib, self.app, self.test)}
        plan = self.svc.plan_rename(self.ws_id, "calc_total", "sum_items")
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["status"], "preview")
        paths = sorted(f["relative_path"] for f in plan["files"])
        self.assertEqual(paths, ["pkg/app.py", "pkg/lib.py", "tests/test_app.py"])
        self.assertEqual(plan["affected_tests"], ["tests/test_app.py"])
        lib_plan = [f for f in plan["files"] if f["relative_path"] == "pkg/lib.py"][0]
        self.assertIn("-def calc_total(items):", lib_plan["diff"])
        self.assertIn("+def sum_items(items):", lib_plan["diff"])
        self.assertTrue(lib_plan["hunks"])
        # preview changed nothing on disk
        for path, text in originals.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text)

        # no approval -> zero writes
        none = self.svc.apply_rename(plan["plan_id"], approvals={}, user_confirmed=True)
        self.assertFalse(none["applied"])
        self.assertEqual(none["reason"], "approval_required")
        for path, text in originals.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text)

        # per-file approval writes only the approved file, then undo restores
        partial = self.svc.apply_rename(
            plan["plan_id"], approvals={"pkg/lib.py": "all"}, user_confirmed=True
        )
        self.assertTrue(partial["applied"], partial)
        self.assertEqual(partial["written"], ["pkg/lib.py"])
        self.assertIn("def sum_items", self.lib.read_text(encoding="utf-8"))
        self.assertIn("calc_total", self.app.read_text(encoding="utf-8"))  # untouched

        undone = self.svc.undo_rename(self.ws_id, partial["undo_id"])
        self.assertTrue(undone["ok"], undone)
        for path, text in originals.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text)
        again = self.svc.undo_rename(self.ws_id, partial["undo_id"])
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "already_undone")

    def test_full_apply_and_undo_restores_all_files(self) -> None:
        originals = {p: p.read_text(encoding="utf-8") for p in (self.lib, self.app, self.test)}
        plan = self.svc.plan_rename(self.ws_id, "calc_total", "sum_items")
        approvals = {f["relative_path"]: "all" for f in plan["files"]}
        applied = self.svc.apply_rename(plan["plan_id"], approvals=approvals,
                                        user_confirmed=True)
        self.assertTrue(applied["applied"], applied)
        self.assertEqual(sorted(applied["written"]),
                         ["pkg/app.py", "pkg/lib.py", "tests/test_app.py"])
        for path in (self.lib, self.app, self.test):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("calc_total", text)
            self.assertIn("sum_items", text)
        undone = self.svc.undo_rename(self.ws_id, applied["undo_id"])
        self.assertTrue(undone["ok"])
        for path, text in originals.items():
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_stale_base_fails_closed_with_zero_writes(self) -> None:
        plan = self.svc.plan_rename(self.ws_id, "calc_total", "sum_items")
        # someone edits one of the files after the preview
        self.app.write_text("from pkg.lib import calc_total\n# changed\n", encoding="utf-8")
        stale_text = self.app.read_text(encoding="utf-8")
        out = self.svc.apply_rename(
            plan["plan_id"],
            approvals={"pkg/app.py": "all", "pkg/lib.py": "all"},
            user_confirmed=True,
        )
        self.assertFalse(out["applied"])
        self.assertEqual(out["reason"], "stale_base")
        self.assertEqual(self.app.read_text(encoding="utf-8"), stale_text)
        self.assertIn("def calc_total", self.lib.read_text(encoding="utf-8"))

    def test_ambiguous_dynamic_and_non_code_references_stop_and_ask(self) -> None:
        # ambiguous: second definition of the same symbol
        (self.ws / "pkg" / "dup.py").write_text("def dup_fn():\n    return 1\n", encoding="utf-8")
        (self.ws / "pkg" / "dup2.py").write_text("def dup_fn():\n    return 2\n", encoding="utf-8")
        amb = self.svc.plan_rename(self.ws_id, "dup_fn", "renamed_fn")
        self.assertFalse(amb["ok"])
        self.assertEqual(amb["status"], "needs_confirmation")
        self.assertEqual(amb["reason"], "ambiguous_reference")
        self.assertEqual(amb["files"], [])

        # dynamic: quoted / reflective reference stops instead of blind replace
        (self.ws / "pkg" / "dyn.py").write_text(
            "def dyn_target():\n    return 1\n\nname = 'dyn_target'\n", encoding="utf-8")
        dyn = self.svc.plan_rename(self.ws_id, "dyn_target", "renamed_target")
        self.assertFalse(dyn["ok"])
        self.assertEqual(dyn["status"], "needs_confirmation")
        self.assertEqual(dyn["reason"], "dynamic_reference")

        # non-code config reference stops and asks
        (self.ws / "config.json").write_text('{"handler": "calc_total"}', encoding="utf-8")
        nonc = self.svc.plan_rename(self.ws_id, "calc_total", "sum_items")
        self.assertFalse(nonc["ok"])
        self.assertEqual(nonc["reason"], "ambiguous_reference")
        self.assertEqual(nonc["detail"], "non_code_references")
        self.assertIn("config.json", nonc["non_code_files"])

    def test_invalid_inputs_and_unknown_symbol(self) -> None:
        self.assertEqual(self.svc.plan_rename(self.ws_id, "not_here", "x")["reason"],
                         "symbol_not_found")
        self.assertEqual(self.svc.plan_rename(self.ws_id, "calc_total", "bad name")["reason"],
                         "invalid_symbol")
        self.assertEqual(self.svc.plan_rename(self.ws_id, "calc_total", "calc_total")["reason"],
                         "same_symbol")
        self.assertEqual(self.svc.apply_rename("rf-nope", approvals={"x": "all"},
                                               user_confirmed=True)["reason"], "unknown_plan")
        plan = self.svc.plan_rename(self.ws_id, "calc_total", "sum_items")
        bad = self.svc.apply_rename(plan["plan_id"], approvals={"pkg/lib.py": [99]},
                                    user_confirmed=True)
        self.assertFalse(bad["applied"])
        self.assertEqual(bad["reason"], "bad_hunk_selection")


if __name__ == "__main__":
    unittest.main()
