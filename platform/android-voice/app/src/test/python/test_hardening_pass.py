"""Hardening & finishing pass tests (31 Dec 2026).

Mock hosts/transports only - no phone/device test, no live API/scrape, no
benchmark or parity claim. Covers: Reach own-session host reader wiring and
secret hygiene, CAPTCHA/login fail-closed, Flex HTTP error mapping + labeled
usage estimates, message-menu clutter removal / duplicate-copy fix, and
fast-action dispatcher wiring contracts.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime import android_bridge  # noqa: E402
from jumi_runtime import flex_providers as fp  # noqa: E402
from jumi_runtime import reach  # noqa: E402
from jumi_runtime.reach import HostSessionReader, NullSessionReader  # noqa: E402

REPO = None
for _p in Path(__file__).resolve().parents:
    if (_p / "THIRD_PARTY_NOTICES.md").exists():
        REPO = _p
        break
ANDROID = (REPO or Path(__file__).resolve().parents[3]) / "platform/android-voice"
JAVA = ANDROID / "app/src/main/java/dev/jumi/voice"


class _FakeHost:
    def __init__(self, reply=None, exc=None):
        self.reply = reply
        self.exc = exc
        self.calls = []

    def open(self, channel, action, target):
        self.calls.append((channel, action, target))
        if self.exc is not None:
            raise self.exc
        return self.reply


class TestReachOwnSessionHost(unittest.TestCase):
    def tearDown(self) -> None:
        reach.configure_host_session_reader(None)
        android_bridge.configure_reach_session_host(None)

    def test_host_page_content_only_and_cookie_fields_dropped(self) -> None:
        secret = "AUTH_COOKIE_VALUE_SECRET_123"
        host = _FakeHost({
            "status": "success", "reason": "ok",
            "html": "<html><body>Feed page content</body></html>",
            "url": "https://x.com/home",
            "cookies": secret, "cookie": secret, "set-cookie": secret,
            "authorization": "Bearer " + secret, "token": secret,
            "password": "pw-" + secret, "headers": {"Cookie": secret},
        })
        reader = HostSessionReader(host)
        out = reader.open("twitter", "search", "https://x.com/search?q=a")
        self.assertEqual(out["status"], "success")
        self.assertIn("Feed page content", out["html"])
        self.assertEqual(out["url"], "https://x.com/home")
        dumped = json.dumps(out)
        for bad in (secret, "authorization", "password", "cookies", "token"):
            self.assertNotIn(bad, dumped)
        self.assertEqual(host.calls, [("twitter", "search", "https://x.com/search?q=a")])

    def test_login_wall_and_explicit_login_required_keep_guide(self) -> None:
        login_html = '<html><form><input type="password" name="password"></form></html>'
        out = HostSessionReader(_FakeHost({
            "status": "success", "html": login_html, "url": "https://x.com/i/flow/login"
        })).open("twitter", "search", "https://x.com/search?q=a")
        self.assertEqual(out["status"], "login_required")
        self.assertTrue(out["needs_user"])
        self.assertEqual(out["reason"], "not_logged_in")
        explicit = HostSessionReader(_FakeHost({
            "status": "login_required", "reason": "not_logged_in", "needs_user": True,
            "html": "<html>session expired</html>",
        })).open("reddit", "search", "https://www.reddit.com/search?q=a")
        self.assertEqual(explicit["status"], "login_required")
        self.assertTrue(explicit["needs_user"])

    def test_captcha_always_pauses_never_bypasses(self) -> None:
        for status in ("success", "human_check"):
            out = HostSessionReader(_FakeHost({
                "status": status, "html": "<div class='g-recaptcha'>Verify you are human</div>"
            })).open("twitter", "search", "https://x.com/search?q=a")
            self.assertEqual(out["status"], "human_check")
            self.assertEqual(out["reason"], "captcha_pause_handoff_to_user")
            self.assertEqual(out["handoff"], "human_check")

    def test_host_faults_fail_closed(self) -> None:
        self.assertEqual(HostSessionReader(_FakeHost(exc=OSError("boom"))).open(
            "twitter", "search", "https://x.com/s")["reason"], "session_host_error")
        self.assertEqual(HostSessionReader(_FakeHost(reply=["not", "dict"])).open(
            "twitter", "search", "https://x.com/s")["reason"], "session_host_bad_reply")
        self.assertEqual(HostSessionReader(None).open(
            "twitter", "search", "https://x.com/s")["status"], "login_required")

    def test_bridge_configures_default_reader_from_json_host(self) -> None:
        class KotlinStyleHost:
            def open(self, channel, action, target):
                return json.dumps({
                    "status": "success", "reason": "ok",
                    "html": "<html>own session page</html>", "url": "https://x.com/home",
                    "cookie": "MUST_NOT_CROSS", "token": "MUST_NOT_CROSS",
                })

        res = android_bridge.configure_reach_session_host(KotlinStyleHost())
        self.assertTrue(res["ok"] and res["configured"])
        self.assertIsInstance(reach.get_default_session_reader(), HostSessionReader)
        out = reach.get_default_session_reader().open("twitter", "search", "https://x.com/s")
        self.assertEqual(out["status"], "success")
        self.assertNotIn("MUST_NOT_CROSS", json.dumps(out))
        # ReachService default constructor picks the configured host reader
        svc = reach.ReachService(fetch=lambda *a, **k: {"status": 200, "text": ""})
        self.assertIsInstance(svc._session, HostSessionReader)
        cleared = android_bridge.configure_reach_session_host(None)
        self.assertTrue(cleared["ok"])
        self.assertFalse(cleared["configured"])
        self.assertIsInstance(reach.get_default_session_reader(), NullSessionReader)

    def test_kotlin_host_and_wiring_contracts(self) -> None:
        host = (JAVA / "AndroidReachSessionHost.kt").read_text(encoding="utf-8")
        self.assertIn("CookieManager", host)
        self.assertIn('setRequestProperty("Cookie", cookie)', host)
        self.assertIn("MAX_HOPS = 3", host)
        self.assertIn('uri.scheme.equals("https", ignoreCase = true)', host)
        self.assertIn("isLoopbackAddress", host)
        self.assertIn("isLinkLocalAddress", host)
        self.assertIn("captcha_pause_handoff_to_user", host)
        self.assertIn("login_required", host)
        self.assertIn("rate_limited", host)
        # cookies/tokens never returned in JSON; only page fields are put()
        json_keys = [line.strip() for line in host.splitlines() if ".put(" in line]
        for line in json_keys:
            low = line.lower()
            for bad in ('"cookie"', '"cookies"', '"token"', '"password"', '"authorization"'):
                self.assertNotIn(bad, low, line)
        # jar refresh is kept inside Kotlin only
        self.assertNotIn("return cookie", host)
        transport = (JAVA / "ChaquopyVoiceTransport.kt").read_text(encoding="utf-8")
        self.assertIn("configure_reach_session_host", transport)
        self.assertIn("AndroidReachSessionHost(context.applicationContext)", transport)
        self.assertIn("configure_fast_action_dispatcher", transport)
        self.assertIn("AndroidFastActionDispatcher(context.applicationContext)", transport)
        bridge = (ANDROID / "app/src/main/python/jumi_runtime/android_bridge.py").read_text(
            encoding="utf-8")
        self.assertIn("def configure_reach_session_host", bridge)
        self.assertIn("class _AndroidReachSessionHost", bridge)
        self.assertIn("def configure_fast_action_dispatcher", bridge)
        self.assertTrue((JAVA / "FastActionDispatcher.kt").is_file())


class TestFlexHttpHardening(unittest.TestCase):
    def _adapter(self):
        return fp.adapter_for("openai", model="my-model")

    def test_429_rate_limit_has_honest_retry_hint(self) -> None:
        adapter = self._adapter()
        reply = {"status": 429, "json": {"error": {"message": "slow down"}},
                 "text": "slow down", "headers": {"Retry-After": "30"}}
        out = adapter.parse_reply(reply)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "rate_limited")
        self.assertEqual(out["retry_after_s"], "30")
        self.assertIn("Retry-After: 30s", out["retry_hint"])
        no_header = adapter.parse_reply({"status": 429, "json": {}, "text": ""})
        self.assertEqual(no_header["status"], "rate_limited")
        self.assertIn("Wait", no_header["retry_hint"])

    def test_timeout_and_malformed_json_mapping(self) -> None:
        adapter = self._adapter()
        timeout = adapter.parse_reply({"status": 0, "error": "timeout", "detail": "read timed out"})
        self.assertEqual(timeout["status"], "timeout")
        self.assertFalse(timeout["ok"])
        malformed = adapter.parse_reply({"status": 0, "error": "malformed_json"})
        self.assertEqual(malformed["status"], "bad_response")
        self.assertEqual(malformed["reason"], "malformed_json")
        malformed2 = adapter.parse_reply({"status": 0, "error": "json_decode_failed"})
        self.assertEqual(malformed2["status"], "bad_response")
        net = adapter.parse_reply({"status": 0, "error": "network_failed"})
        self.assertEqual(net["status"], "network_failed")
        self.assertEqual(adapter.parse_reply({"status": 401, "json": {}, "text": ""})["status"],
                         "auth_failed")
        self.assertEqual(adapter.parse_reply({"status": 404, "json": {}, "text": ""})["status"],
                         "model_not_found")

    def test_usage_estimated_flag_never_invents_exact_billing(self) -> None:
        adapter = self._adapter()
        no_usage = {
            "status": 200,
            "json": {"choices": [{"message": {"content": "hello world answer text"}}]},
            "text": "",
        }
        out = adapter.parse_reply(no_usage)
        self.assertTrue(out["ok"])
        self.assertTrue(out["usage"]["estimated"])
        self.assertGreater(out["usage"]["total_tokens"], 0)
        self.assertEqual(out["usage"]["completion_tokens"], len("hello world answer text") // 4)
        with_usage = {
            "status": 200,
            "json": {"choices": [{"message": {"content": "hi"}}],
                     "usage": {"prompt_tokens": 11, "completion_tokens": 4}},
            "text": "",
        }
        real = adapter.parse_reply(with_usage)
        self.assertFalse(real["usage"]["estimated"])
        self.assertEqual(real["usage"]["total_tokens"], 15)


class TestUiClutterAndDedupe(unittest.TestCase):
    def _main(self) -> str:
        return (JAVA / "MainActivity.kt").read_text(encoding="utf-8")

    def test_floating_overflow_chip_removed_long_press_kept(self) -> None:
        main = self._main()
        self.assertNotIn("val overflowButton", main)
        self.assertNotIn("metaRow.addView(overflowButton)", main)
        # clean long-press menu + selectable text + copy feedback stay
        self.assertGreaterEqual(main.count("toggleMessageMenu(messageId)"), 2)
        self.assertIn("setTextIsSelectable(true)", main)
        self.assertIn("Toast.makeText(this, R.string.chat_copied, Toast.LENGTH_SHORT).show()", main)
        self.assertIn("private fun copyChatText(messageId: Int)", main)

    def test_duplicate_model_missing_text_not_shown_twice(self) -> None:
        main = self._main()
        block = main[main.index("if (::headerSubtitleText.isInitialized)"):main.index("if (::privacyPulse.isInitialized)")]
        self.assertIn("R.string.chat_header_setup_hint", block)
        self.assertNotIn("R.string.chat_header_model_missing", block)
        strings = (ANDROID / "app/src/main/res/values/strings.xml").read_text(encoding="utf-8")
        self.assertIn('name="chat_header_setup_hint"', strings)
        # legacy honest string kept for details/contracts
        self.assertIn('name="chat_header_model_missing">Model not installed<', strings)

    def test_header_composer_icon_contracts_still_hold(self) -> None:
        main = self._main()
        for token in (
            "val header = LinearLayout(this).apply {",
            "maxWidth = dp(86)",
            "privacy_pulse_missing_compact",
            "composerTop.addView(modelPillButton",
            "composerRow.addView(plusButton)",
            "composerRow.addView(chatInput)",
            "composerRow.addView(micButton)",
            "composerRow.addView(callButton)",
            "composerRow.addView(sendButton)",
            "R.drawable.ic_mic", "R.drawable.ic_call", "R.drawable.ic_arrow_up",
            "isAllCaps = false",
        ):
            self.assertIn(token, main, token)
        composer = main[main.index("val composer = "):main.index("screenRoot.addView(quoteBar)")]
        self.assertNotIn("🎤", composer)
        self.assertNotIn("☎", composer)


if __name__ == "__main__":
    unittest.main()
