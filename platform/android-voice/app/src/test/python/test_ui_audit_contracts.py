"""UI/UX audit + premium black shell contract tests (31 Dec 2026).

Code/CI only: no phone/device test, no live API/scrape, no benchmark or
visual-parity claim. These tests pin the audit document, the control wiring
map (dead-control inventory), the no-mascot rule, touch targets, mode tool
sets, Reach default-ON/Coworker-only behavior, honest unavailable states and
the pill sheet contract.
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime.pocket_runtime.tool_schema import (  # noqa: E402
    GENERATION_TOOL_SPECS,
    TOOL_SPECS,
)
from jumi_runtime.reach import CHANNELS, ReachService  # noqa: E402

REPO = None
for _p in Path(__file__).resolve().parents:
    if (_p / "THIRD_PARTY_NOTICES.md").exists():
        REPO = _p
        break
ANDROID = (REPO or Path(__file__).resolve().parents[3]) / "platform/android-voice"
MAIN = "platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt"
FLEX = "platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt"
VOICE_ENTRY = "platform/android-voice/app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt"
MODE_BAR = "platform/android-voice/app/src/main/java/dev/jumi/voice/shell/JumiModeBarView.kt"
MODE = "platform/android-voice/app/src/main/java/dev/jumi/voice/shell/JumiMode.kt"
TILE = "platform/android-voice/app/src/main/java/dev/jumi/voice/JumiTileService.kt"
POCKET = "platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt"
CONTRACT = "platform/android-voice/app/src/main/java/dev/jumi/voice/ui/JumiUiContract.kt"

ALLOWED_STATUSES = (
    "working-in-code", "mock-only", "deferred", "missing", "broken",
    "dead-button", "fake-status",
)


def _audit() -> str:
    return (REPO / "docs/JUMI_UI_AUDIT.md").read_text(encoding="utf-8")


def _inventory_rows() -> list[list[str]]:
    text = _audit()
    section = text.split("## Feature inventory")[1].split("## Gaps found")[0]
    rows: list[list[str]] = []
    for line in section.splitlines():
        if not line.startswith("| "):
            continue
        if line.startswith("| Area ") or line.startswith("| ---"):
            continue
        safe = line.replace("\\|", "/")
        rows.append([c.strip() for c in safe.strip("|").split("|")])
    return rows


def _wiring_rows() -> list[list[str]]:
    text = _audit()
    section = text.split("## UI-to-backend wiring map")[1].split("## What was rebuilt")[0]
    rows: list[list[str]] = []
    for line in section.splitlines():
        if not line.startswith("| "):
            continue
        if line.startswith("| Control ") or line.startswith("| ---"):
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) >= 4:
            rows.append(cols[:4])
    return rows


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


class TestAuditDocument(unittest.TestCase):
    REQUIRED_AREAS = (
        "mode toggle", "chat composer", "model pill", "Flex setup",
        "custody", "Reach default-ON", "Reach channels", "login channels",
        "experimental", "voice entry", "TinyASR", "Hidden screens",
        "Fast local tools", "postcondition verify", "secretfree", "Pocket Runtime",
        "isolated runner", "CI hookup", "rename/refactor", "bundled skills",
        "Web Design Reviewer", "Network", "Phone control", "Permissions",
        "Privacy Pulse", "Jumi-1", "describe-photo", "mascot",
    )

    def test_document_structure_and_verdict_counts(self) -> None:
        text = _audit()
        for heading in ("## Audit verdict counts", "## Feature inventory",
                        "## Gaps found", "## UI-to-backend wiring map",
                        "## What was rebuilt this task", "## Limits"):
            self.assertIn(heading, text, heading)
        rows = _inventory_rows()
        self.assertGreaterEqual(len(rows), 30)
        counts: dict[str, int] = {}
        for cols in rows:
            self.assertTrue(len(cols) >= 4, cols)
            status = cols[1]
            self.assertIn(status, ALLOWED_STATUSES, cols[0])
            counts[status] = counts.get(status, 0) + 1
            self.assertTrue(cols[2].strip(), cols[0])  # evidence column filled
        declared = dict(re.findall(r"(\w[\w-]*)=(\d+)", text.split("Audit verdicts:")[1].splitlines()[0]))
        for key in ALLOWED_STATUSES:
            self.assertEqual(counts.get(key, 0), int(declared.get(key, "0")), key)
        # honest audit found no broken/dead/fake-status controls
        self.assertEqual(counts.get("broken", 0), 0)
        self.assertEqual(counts.get("dead-button", 0), 0)
        self.assertEqual(counts.get("fake-status", 0), 0)
        self.assertGreaterEqual(counts.get("working-in-code", 0), 20)
        self.assertEqual(counts.get("mock-only", 0), 3)
        # 1 Jan 2027: Web Design Reviewer + describe-photo + Jumi^2 slot
        # seated (working-in-code); only the trained weights stay missing.
        self.assertEqual(counts.get("deferred", 0), 0)
        self.assertEqual(counts.get("missing", 0), 1)

    def test_all_required_feature_areas_present(self) -> None:
        joined = "\n".join(r[0] + " " + (r[3] if len(r) > 3 else "")
                           for r in _inventory_rows()).lower()
        for needle in self.REQUIRED_AREAS:
            self.assertIn(needle.lower(), joined, needle)
        text = " ".join(_audit().lower().split())
        self.assertIn("no mascot", text)
        self.assertIn("no phone/device test", text)
        self.assertIn("no benchmark", text)

    def test_gaps_listed_honestly(self) -> None:
        gaps = _audit().split("## Gaps found")[1].split("## UI-to-backend wiring map")[0]
        for needle in ("login-channel host reader", "mock transports", "Jumi-1",
                       "describe-photo", "Web Design Reviewer", "cost cap"):
            self.assertIn(needle.lower(), gaps.lower(), needle)


class TestDeadControlInventory(unittest.TestCase):
    REQUIRED_CONTROLS = (
        "headerMenuButton", "modeBar", "privacyPulse", "plusButton",
        "modelPillButton", "micButton", "callButton", "sendButton",
        "attachPhotoRow", "attachCameraRow", "attachFilesRow",
        "attachGithubImportRow", "attachShareProjectRow", "reachAttachToggle",
        "reachToggleButton", "flexSetupButton", "secureInputSubmit",
        "confirmButton", "declineButton", "detailsSearchButton",
        "detailsMediaButton", "detailsGoalsButton", "detailsThemeButton",
        "noticesButton", "sharedProjectsButton", "pocketButton",
        "copilotButton", "phoneControlButton", "memoryInspectButton",
        "allowOnceButton", "revokeButton", "agentAddButton",
        "modeSegmentCoworker", "modeSegmentCodes", "flexProviderPicker",
        "flexModelField", "flexTestButton", "flexSaveAndUseButton",
        "flexRemoveKeyButton", "flexModePicker", "voiceEntryApproveButton",
        "voiceEntryDeclineButton", "voiceTile", "codesRejectAll",
        "codesAcceptAll", "codesUndo", "runtimeUnavailableStatus",
        "keyVisibilityButton", "removeKeyConfirm", "modelErrorView",
        "memberUndoButton", "composerDraft", "chatSendDebounce",
    )

    def test_every_wiring_map_row_maps_to_real_code_or_honest_unavailable(self) -> None:
        rows = _wiring_rows()
        self.assertGreaterEqual(len(rows), 40)
        seen = set()
        for control, rel, handler, status in rows:
            self.assertIn(status, ("wired", "honest-unavailable"), control)
            path = REPO / rel
            self.assertTrue(path.is_file(), rel)
            source = path.read_text(encoding="utf-8")
            self.assertIn(handler, source, f"{control} -> {handler} missing in {rel}")
            seen.add(control)
            if status == "honest-unavailable":
                low = source.lower()
                self.assertTrue(
                    "unavailable" in low or "not available" in low,
                    f"{control} claims honest-unavailable without wording",
                )
        for required in self.REQUIRED_CONTROLS:
            self.assertIn(required, seen, required)

    def test_no_empty_click_handlers_or_placeholder_actions_in_ui(self) -> None:
        for rel in (MAIN, FLEX, VOICE_ENTRY, TILE, POCKET, MODE_BAR):
            src = _read(rel)
            self.assertNotIn("setOnClickListener { }", src, rel)
            self.assertNotIn("TODO(", src, rel)
            self.assertNotIn("coming soon", src.lower(), rel)
            self.assertNotIn("not implemented yet", src.lower(), rel)

    def test_camera_attach_is_honest_unavailable_not_a_dead_button(self) -> None:
        main = _read(MAIN)
        self.assertIn("attach_camera_unavailable", main)
        self.assertIn("attach_camera_unavailable_detail", main)

    def test_kotlin_contract_wiring_table_covers_chat_home(self) -> None:
        contract = _read(CONTRACT)
        for handler in ("showDetails", "onModeSelectedFromBar", "showPrivacyPulse",
                        "showAttachMenu", "showModelPickerSheet", "sendChat",
                        "toggleReachFromComposer", "JumiReach.setEnabled",
                        "JumiFlexActivity"):
            self.assertIn(handler, contract, handler)
        self.assertIn("fun wiringComplete()", contract)


class TestMascotAndTouchTargets(unittest.TestCase):
    def test_no_zozo_or_mascot_in_app_ui(self) -> None:
        strings = _read("platform/android-voice/app/src/main/res/values/strings.xml")
        low_strings = strings.lower()
        for word in ("zozo", "grok", "mascot", "sparklet"):
            self.assertNotIn(word, low_strings, word)
        for rel in (MAIN, FLEX, VOICE_ENTRY, TILE):
            code_lines = []
            for line in _read(rel).splitlines():
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("/*"):
                    continue
                code_lines.append(line)
            low = "\n".join(code_lines).lower()
            self.assertNotIn("zozo", low, rel)
            self.assertNotIn("grok", low, rel)
            self.assertNotIn("agent_mascot_hint", low, rel)
            self.assertNotIn("agentmascotinput", low, rel)
        # no mascot image assets in the UI drawables / launcher resources
        res = ANDROID / "app/src/main/res"
        for path in res.rglob("*"):
            if path.is_file():
                self.assertNotIn("mascot", path.name.lower())
                self.assertNotIn("zozo", path.name.lower())
        self.assertTrue((ANDROID / "app/src/main/java/dev/jumi/voice/ui/JumiUiContract.kt").is_file())
        contract = _read(CONTRACT)
        self.assertIn("FORBIDDEN_UI_MASCOT_NAMES: List<String>", contract)
        self.assertIn("fun isForbiddenMascot(value: String?)", contract)
        # the forbidden names are not written as literal app source strings
        self.assertNotIn("zozo", contract.lower())

    def test_touch_target_minimums_and_primary_sizes(self) -> None:
        contract = _read(CONTRACT)
        self.assertIn("const val MIN_TOUCH_DP = 44", contract)
        self.assertIn("const val PRIMARY_BUTTON_DP = 48", contract)
        for target in ("composer_send", "composer_plus", "composer_mic",
                       "composer_call", "composer_model_pill", "header_menu",
                       "privacy_pulse", "reach_toggle", "flex_test_connection",
                       "flex_save_and_use", "flex_remove_key"):
            self.assertIn('"%s"' % target, contract, target)
        self.assertIn("fun meets(target: TouchTarget)", contract)
        main = _read(MAIN)
        # composer primary buttons 48dp; pill + privacy pulse use 44dp minimum
        self.assertGreaterEqual(main.count("LayoutParams(dp(48), dp(48))"), 4)
        self.assertIn("minimumHeight = dp(JumiUiContract.MIN_TOUCH_DP)", main)
        self.assertIn("minWidth = dp(JumiUiContract.MIN_TOUCH_DP)", main)
        flex = _read(FLEX)
        self.assertGreaterEqual(len(re.findall(r"minimumHeight = dp\(48\)", flex)), 3)
        self.assertGreaterEqual(len(re.findall(r"minHeight = dp\(52\)", flex)), 3)
        mode = _read(MODE)
        self.assertIn("const val TOUCH_TARGET_DP = 48", mode)
        bar = _read(MODE_BAR)
        self.assertIn("minimumHeight = dp(JumiShell.TOUCH_TARGET_DP)", bar)
        self.assertIn("minHeight = dp(JumiShell.TOUCH_TARGET_DP)", bar)

    def test_mode_toggle_persists_and_switches_feature_sets(self) -> None:
        mode = _read(MODE)
        self.assertIn('COWORKER("coworker", "Coworker")', mode)
        self.assertIn('CODES("codes", "Codes")', mode)
        self.assertIn("val ORDERED: List<JumiMode> = listOf(COWORKER, CODES)", mode)
        self.assertIn("val DEFAULT: JumiMode = COWORKER", mode)
        bar = _read(MODE_BAR)
        self.assertIn("remember(activity, mode)", bar)
        main = _read(MAIN)
        self.assertIn("JumiModeBarView.remember(this, mode)", main)
        self.assertIn("if (mode == JumiMode.CODES)", main)
        self.assertIn("openCodesMode()", main)
        contract = _read(CONTRACT)
        self.assertIn("fun reachAllowed(mode: String): Boolean = surface(mode).reach", contract)
        # Codes tool schemas never include Reach tools (Codes unchanged)
        for name in list(TOOL_SPECS) + list(GENERATION_TOOL_SPECS):
            self.assertFalse(name.startswith("reach_"), name)


class TestReachAndHonestStatusContracts(unittest.TestCase):
    def test_reach_toggle_default_on_off_removes_tools_zero_calls(self) -> None:
        calls = []

        def fetch(url, headers, timeout_s, max_bytes):
            calls.append(url)
            return {"status": 200, "text": "<html>ok</html>"}

        svc = ReachService(fetch=fetch)
        self.assertTrue(svc.enabled)
        self.assertEqual(
            [t["name"] for t in svc.tool_specs()],
            ["reach_search", "reach_read", "reach_transcript"],
        )
        self.assertEqual(len(svc.status()["channels"]), len(CHANNELS))
        off = svc.set_enabled(False)
        self.assertTrue(off["ok"])
        self.assertEqual(svc.tool_specs(), [])
        blocked = svc.search("jumi", "web")
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["reason"], "reach_disabled_by_user")
        self.assertEqual(calls, [])
        for action in (lambda: svc.read("web", "https://example.com/a"),
                       lambda: svc.transcript("https://www.youtube.com/watch?v=abc12345678")):
            res = action()
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "reach_disabled_by_user")
        self.assertEqual(calls, [])

    def test_reach_contextual_toggle_is_coworker_only(self) -> None:
        main = _read(MAIN)
        self.assertIn("val coworker = currentMode == JumiMode.COWORKER", main)
        menu = main[main.index("private fun showAttachMenu"):main.index("private fun maybeShowFirstLaunchSetup")]
        self.assertIn("if (coworker) labels.add(reachToggleMenuLabel())", menu)
        self.assertIn("toggleReachFromComposer()", menu)
        self.assertIn("labels.toTypedArray()", menu)
        self.assertIn("R.string.attach_camera_unavailable_detail", menu)
        self.assertIn("R.string.reach_toggle_label", main)
        self.assertIn("var reachEnabled: Boolean", _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiPrefs.kt"))
        self.assertIn("getBoolean(KEY_REACH_ENABLED, true)", _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiPrefs.kt"))
        self.assertIn("const val DEFAULT_ENABLED = true", _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiReach.kt"))

    def test_pill_sheet_contract_strictly_two_rows(self) -> None:
        ui = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/flex/FlexUiModel.kt")
        enum_block = ui[ui.index("enum class FlexModel"):ui.index("data class FlexPickerRow")]
        self.assertIn('JUMI2("jumi2", "Jumi^2", "Jumi^2", "Default")', enum_block)
        self.assertIn(
            'FLEX("flex", "Jumi Flex", "Jumi Flex", "Bring your API to power Jumi Harness")',
            enum_block,
        )
        self.assertIn("val ROW_ORDER: List<FlexModel> = listOf(FlexModel.JUMI2, FlexModel.FLEX)", ui)
        main = _read(MAIN)
        sheet = main[main.index("private fun showModelPickerSheet"):]
        for preset in ("openai", "anthropic", "google_gemini", "deepseek", "openrouter"):
            self.assertNotIn(preset, sheet.split("private fun ")[0], preset)
        self.assertIn("FlexUiModel.finishPicker", sheet)

    def test_honest_status_when_runtime_or_model_unavailable(self) -> None:
        contract = _read(CONTRACT)
        self.assertIn('kind == StatusKind.READY && !canShowReady(runtimeAvailable, modelAvailable)', contract)
        self.assertIn('"Unavailable"', contract)
        self.assertIn("fun canShowReady(runtimeAvailable: Boolean, modelAvailable: Boolean): Boolean", contract)
        strings = _read("platform/android-voice/app/src/main/res/values/strings.xml")
        self.assertIn("flex_status_runtime_unavailable", strings)
        self.assertIn("voice_pack_unavailable", strings)
        self.assertIn("chat_header_model_missing", strings)
        # Kotlin bridge fallbacks report ok=false when the Python runtime is absent
        flex_kt = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt")
        self.assertIn("runtime_not_loaded", flex_kt)
        reach_kt = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiReach.kt")
        self.assertIn('"ok" to "false"', reach_kt)
        voice_kt = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt")
        self.assertIn("voice_entry_no_mic", voice_kt)

    def test_policy_rows_keep_reach_read_only_and_gated(self) -> None:
        policy = _read("platform/android-voice/app/src/main/python/jumi_runtime/policy.py")
        for tool in ("reach_search", "reach_read", "reach_transcript"):
            self.assertIn('ToolPolicy("%s", ALLOW, ROUTINE' % tool, policy)
        # destructive/payment permission gate unchanged: SafetyGate rows exist
        safety = _read("platform/android-voice/app/src/main/python/jumi_runtime/phone_control/safety_gate.py")
        for marker in ("private_field", "payment", "destructive", "stale_screen"):
            self.assertIn(marker, safety)
        # API/Reach answers stay proposals: verify gate in route_and_attempt
        routing = _read("platform/android-voice/app/src/main/python/jumi_runtime/pocket_runtime/capability_routing.py")
        self.assertIn("verify_gate", routing)
        self.assertIn('"apply_allowed": False', routing)


class TestSmallBugFixes(unittest.TestCase):
    def test_copy_feedback_and_selectable_output(self) -> None:
        main = _read(MAIN)
        self.assertIn("private fun copyChatText(messageId: Int)", main)
        self.assertIn("clipboard.setPrimaryClip(ClipData.newPlainText(\"Jumi message\", text))", main)
        self.assertIn("Toast.makeText(this, R.string.chat_copied, Toast.LENGTH_SHORT).show()", main)
        self.assertIn("setTextIsSelectable(true)", main)
        self.assertIn("R.string.chat_copy", main)
        # Edit/Retry/Share have no backend handler -> not shown as dead buttons
        menu = main[main.index("private fun toggleMessageMenu"):main.index("private fun showDeleteConfirm")]
        for absent in ("chat_retry", "chat_share", "chat_edit"):
            self.assertNotIn(absent, menu, absent)

    def test_composer_debounce_draft_keyboard_and_scroll(self) -> None:
        main = _read(MAIN)
        self.assertIn("chatTurnInFlight", main)
        self.assertIn("lastChatSendAt", main)
        self.assertIn("SystemClock.elapsedRealtime()", main)
        self.assertIn("if (chatTurnInFlight || now - lastChatSendAt < 400L) return", main)
        self.assertIn("chatTurnInFlight = false", main)
        self.assertIn("prefs.chatDraft = \"\"", main)
        self.assertIn("prefs.chatDraft = chatInput.text.toString()", main)
        self.assertIn("if (prefs.chatDraft.isNotBlank()) setText(prefs.chatDraft)", main)
        prefs = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/JumiPrefs.kt")
        self.assertIn("var chatDraft: String", prefs)
        self.assertIn('const val KEY_CHAT_DRAFT = "chat_draft"', prefs)
        self.assertIn("override fun onPause()", main)
        self.assertIn("private fun hideSoftKeyboard()", main)
        menu = main[main.index("private fun showAttachMenu"):main.index("private fun maybeShowFirstLaunchSetup")]
        self.assertIn("hideSoftKeyboard()", menu)
        manifest = _read("platform/android-voice/app/src/main/AndroidManifest.xml")
        self.assertIn('android:windowSoftInputMode="adjustResize"', manifest)
        scroll = main[main.index("private fun scrollChatToBottom()"):main.index("private fun scrollChatToView")]
        self.assertIn("if (!chatNearBottom) return@post", scroll)
        self.assertIn("stick to the bottom", scroll.lower())
        self.assertIn("chatNearBottom", main)
        self.assertIn("setOnScrollChangeListener", main)
        self.assertIn("JumiReach.syncRuntime(this)", main)
        # Enter sends via IME_ACTION_SEND (existing), no duplicate send path
        self.assertIn("EditorInfo.IME_ACTION_SEND", main)
        self.assertIn("composerRow.addView(micButton)", main)
        self.assertIn("composerRow.addView(callButton)", main)
        self.assertIn("composerRow.addView(sendButton)", main)
        self.assertIn("composerTop.addView(modelPillButton", main)
        # no emoji icons: vector ImageButtons for mic/call/send
        self.assertIn("R.drawable.ic_mic", main)
        self.assertIn("R.drawable.ic_call", main)
        self.assertIn("R.drawable.ic_arrow_up", main)
        self.assertNotIn("text = \"🎤\"", main)
        self.assertNotIn("text = \"☎\"", main)

    def test_flex_key_toggle_remove_confirm_validation_and_loading(self) -> None:
        flex = _read(FLEX)
        self.assertIn("private fun toggleKeyVisibility()", flex)
        self.assertIn("TYPE_TEXT_VARIATION_VISIBLE_PASSWORD", flex)
        self.assertIn("keyVisibilityButton", flex)
        self.assertIn('contentDescription = getString(R.string.flex_key_toggle_desc)', flex)
        self.assertIn("minimumHeight = dp(48)", flex)
        # remove key asks confirmation before clearing custody
        remove = flex[flex.index("private fun onRemoveKeyTapped()"):flex.index("private fun performRemoveKey()")]
        self.assertIn("AlertDialog.Builder(this)", remove)
        self.assertIn("R.string.flex_remove_key_title", remove)
        self.assertIn("R.string.flex_remove_key_message", remove)
        self.assertIn("performRemoveKey()", remove)
        self.assertIn("FlexTokenStore.clear(this)", flex)
        # inline validation errors under fields
        self.assertIn("private fun validateForm(): Boolean", flex)
        self.assertIn("private fun fieldError(): TextView", flex)
        self.assertIn("setFieldError(modelErrorView", flex)
        self.assertIn("setFieldError(baseUrlErrorView", flex)
        self.assertIn("R.string.flex_error_model_required", flex)
        self.assertIn("R.string.flex_error_base_url", flex)
        # test connection disables during request and re-enables
        test = flex[flex.index("private fun onTestConnectionTapped()"):flex.index("private fun onSaveAndUseTapped()")]
        self.assertIn("if (testing) return", test)
        self.assertIn("testButton?.isEnabled = false", test)
        self.assertIn("testing = false", test)
        self.assertIn("testButton?.isEnabled = true", test)
        self.assertIn("if (!validateForm()) return", test)
        save = flex[flex.index("private fun onSaveAndUseTapped()"):flex.index("private fun onRemoveKeyTapped()")]
        self.assertIn("if (!validateForm()) return", save)
        # key never echoed in toasts/status strings
        for bad in ("typedKey", "transientKey"):
            for line in flex.splitlines():
                if "Toast" in line:
                    self.assertNotIn(bad, line)

    def test_pocket_undo_feedback_and_accessibility(self) -> None:
        pocket = _read(POCKET)
        self.assertIn('undoBtn.contentDescription =', pocket)
        self.assertIn("Undo applied change", pocket)
        self.assertIn('this@PocketRuntimeActivity, "Undone", Toast.LENGTH_SHORT', pocket)
        self.assertIn('Toast.makeText(', pocket)
        self.assertIn('"Undo blocked: ', pocket)
        self.assertIn("import android.widget.Toast", pocket)
        # honest states remain: blocked undo writes nothing
        self.assertIn("Nothing was written.", pocket)

    def test_small_bug_audit_doc_section_and_new_strings(self) -> None:
        doc = _audit()
        self.assertIn("## Small-bug inventory (Phase 1) and fixes", doc)
        for area in ("Copy output", "Composer & keyboard", "Chat list & scroll",
                     "Sheets & menus", "Toggles & settings", "Jumi Flex fields",
                     "Codes diff/undo", "States", "Accessibility & touch",
                     "Known honest gap"):
            self.assertIn(area, doc, area)
        strings = _read("platform/android-voice/app/src/main/res/values/strings.xml")
        for key in ("flex_key_show", "flex_key_hide", "flex_key_toggle_desc",
                    "flex_error_model_required", "flex_error_model_chars",
                    "flex_error_base_url", "flex_remove_key_title",
                    "flex_remove_key_message", "flex_remove_key_confirm"):
            self.assertIn(key, strings, key)


class TestHeaderAndComposerPolish(unittest.TestCase):
    def test_header_does_not_overlap_mode_bar(self) -> None:
        main = _read(MAIN)
        header = main[main.index("val header = LinearLayout(this).apply {"):main.index("detailsPanel = buildDetailsPanel()")]
        self.assertIn("orientation = LinearLayout.HORIZONTAL", header)
        self.assertNotIn("FrameLayout(this).apply {\n            minimumHeight = dp(56)", header)
        self.assertIn("header.addView(headerMenuButton)", header)
        self.assertIn("header.addView(modeSlot)", header)
        self.assertIn("header.addView(privacyPulse)", header)
        self.assertIn("maxWidth = dp(86)", header)
        self.assertIn("isAllCaps = false", header)
        # mode slot gets the freed width with weight 1
        self.assertIn("1f", header)

    def test_privacy_pulse_compact_labels_and_honest_full_description(self) -> None:
        main = _read(MAIN)
        block = main[main.index("if (::privacyPulse.isInitialized)"):main.index("if (::homeGreetingText.isInitialized)")]
        for key in ("privacy_pulse_unavailable_compact", "privacy_pulse_missing_compact",
                    "privacy_pulse_local_compact"):
            self.assertIn(key, block, key)
        self.assertIn("privacyPulse.contentDescription =", block)
        strings = _read("platform/android-voice/app/src/main/res/values/strings.xml")
        for key in ("privacy_pulse_loading_compact", "privacy_pulse_unavailable_compact",
                    "privacy_pulse_missing_compact", "privacy_pulse_local_compact"):
            self.assertIn(key, strings, key)
        # legacy full labels stay present for details/legacy contracts
        for key in ("privacy_pulse_local", "privacy_pulse_model_missing",
                    "privacy_pulse_unavailable"):
            self.assertIn(key, strings, key)

    def test_buttons_are_never_all_caps_and_status_bar_is_black(self) -> None:
        touch = _read("platform/android-voice/app/src/main/java/dev/jumi/voice/TouchFeel.kt")
        self.assertIn("if (root is Button) root.isAllCaps = false", touch)
        themes = _read("platform/android-voice/app/src/main/res/values/themes.xml")
        self.assertIn("android:statusBarColor", themes)
        self.assertIn("android:windowLightStatusBar", themes)
        main = _read(MAIN)
        for token in ("isAllCaps = false",):
            self.assertIn(token, main)

    def test_vector_icons_are_committed_and_used(self) -> None:
        for name in ("ic_mic", "ic_call", "ic_arrow_up"):
            raw = _read(f"platform/android-voice/app/src/main/res/drawable/{name}.xml")
            self.assertIn("<vector", raw)
            self.assertIn("android:pathData", raw)
            self.assertIn("24dp", raw)


if __name__ == "__main__":
    unittest.main()
