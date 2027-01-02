package dev.jumi.voice

import dev.jumi.voice.pocketruntime.DeviceThermalProbe
import dev.jumi.voice.pocketruntime.PocketChangeSet
import java.io.File

/**
 * Off-device seat for Pocket Runtime on-phone git wiring.
 *
 * Pure-JVM checks of the thermal/battery pacing decision plus source
 * contracts that keep the host wiring (device state, git log/status, job
 * control, clone state, no-model fast path) attached to the transport and
 * activity. No device behaviour is claimed from this test.
 */
object PocketDeviceSeatTest {
    private var passed = 0
    private var failed = 0

    private fun check(label: String, condition: Boolean) {
        if (condition) {
            passed++
            println("  ok $label")
        } else {
            failed++
            println("  FAIL $label")
        }
    }

    private fun read(path: String): String? = File(path).takeIf { it.isFile }?.readText()

    private fun decide(t: Int, b: Int, c: Boolean, valid: Boolean = true) =
        DeviceThermalProbe.decide(DeviceThermalProbe.PacingInput(t, b, c, valid))

    @JvmStatic
    fun main(args: Array<String>) {
        check("normal thermal runs", decide(0, 80, false).action == "run")
        check("light thermal runs", decide(1, 80, true).action == "run")
        check("moderate thermal not charging throttles",
            decide(2, 80, false).let { it.action == "throttle" && it.delaySeconds == 0.5 })
        check("moderate thermal charging runs", decide(2, 80, true).action == "run")
        check("severe thermal throttles",
            decide(3, 80, true).let { it.action == "throttle" && it.reason == "thermal_severe" })
        check("critical thermal pauses",
            decide(4, 80, true).let { it.action == "pause" && it.reason == "thermal_critical" })
        check("emergency thermal stops",
            decide(5, 80, true).let { it.action == "stop" && it.reason == "thermal_emergency" })
        check("shutdown thermal stops", decide(6, 80, true).action == "stop")
        check("low battery not charging pauses",
            decide(0, 8, false).let { it.action == "pause" && it.reason == "battery_low" })
        check("low battery charging runs", decide(0, 8, true).action == "run")
        check("battery saver throttles",
            decide(0, 15, false).let { it.action == "throttle" && it.reason == "battery_saver" })
        check("critical thermal beats charging", decide(4, 90, true).action == "pause")
        check("invalid host state falls back to run",
            decide(-1, -1, false, valid = false).let { it.action == "run" && it.reason == "host_state_unknown" })
        val input = DeviceThermalProbe.PacingInput(2, 34, false)
        val decision = DeviceThermalProbe.decide(input)
        check("visible string carries state",
            DeviceThermalProbe.visible(input, decision).contains("thermal=2") &&
                DeviceThermalProbe.visible(input, decision).contains("battery=34%"))
        check("state json carries action",
            DeviceThermalProbe.stateJson(input).contains("\"action\":\"throttle\""))

        val chaquopy = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt") ?: ""
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt") ?: ""
        val bridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt") ?: ""
        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt") ?: ""
        val layout = read("app/src/main/res/layout/activity_pocket_runtime.xml") ?: ""

        check("transport exposes device state call", chaquopy.contains("\"pocket_device_state\""))
        check("transport exposes git log call", chaquopy.contains("\"pocket_git_log\""))
        check("transport exposes git status call", chaquopy.contains("\"pocket_git_status\""))
        check("transport exposes job control call", chaquopy.contains("\"pocket_job_control\""))
        check("reflective host wires device state", runtime.contains("wireMap(\"pocket_device_state\""))
        check("reflective host wires git log", runtime.contains("wireMap(\"pocket_git_log\""))
        check("reflective host wires job control", runtime.contains("wireMap(\"pocket_job_control\""))
        check("bridge interface has pocketDeviceState", bridge.contains("fun pocketDeviceState("))
        check("bridge interface has pocketGitLog", bridge.contains("fun pocketGitLog("))
        check("bridge interface has pocketJobControl", bridge.contains("fun pocketJobControl("))
        check("reply parser maps source_mode", bridge.contains("map[\"source_mode\"]"))
        check("reply parser maps pacing_state", bridge.contains("map[\"pacing_state\"]"))
        check("activity reads device thermal probe", activity.contains("DeviceThermalProbe"))
        check("activity sends device state before inspect", activity.contains("pocketDeviceState("))
        // #8 memory pressure signals: real platform API read, honest null when unknown.
        val memoryInput = DeviceThermalProbe.PacingInput(
            0, 80, false, true, memoryLow = false, memoryAvailRatio = 0.25,
        )
        val memoryJson = DeviceThermalProbe.stateJson(memoryInput)
        check("state json carries memory signals",
            memoryJson.contains("\"memory_low\":false") &&
                memoryJson.contains("\"memory_avail_ratio\":0.2500"))
        val unknownMemoryJson = DeviceThermalProbe.stateJson(DeviceThermalProbe.PacingInput(0, 80, false))
        check("unknown memory stays null, never 0",
            unknownMemoryJson.contains("\"memory_low\":null") &&
                unknownMemoryJson.contains("\"memory_avail_ratio\":null"))
        check("activity reads ActivityManager memory info",
            activity.contains("ACTIVITY_SERVICE") && activity.contains("MemoryInfo") &&
                activity.contains("memoryAvailRatio"))
        check("transport forwards memory signals",
            chaquopy.contains("memoryLow") && runtime.contains("memoryLow"))
        check("activity shows git clone mode", activity.contains("sourceMode"))
        check("activity wires git log button", activity.contains("pocket_git_log_button"))
        check("activity wires pause/resume/take-control", activity.contains("take_control"))
        check("layout has git log button", layout.contains("@+id/pocket_git_log_button"))
        check("layout has git status button", layout.contains("@+id/pocket_git_status_button"))
        check("layout has job control buttons", layout.contains("@+id/pocket_pause_button") &&
            layout.contains("@+id/pocket_resume_button") && layout.contains("@+id/pocket_take_control_button"))

        // Multi-file change set + editor + live preview seat (pure JVM logic
        // plus source contracts; no device behaviour is claimed here).
        check("diff counts add/remove lines", PocketChangeSet.countDiff("--- a\n+++ b\n+x\n-y\n+z") == (2 to 1))
        check("diff ignores file headers", PocketChangeSet.countDiff("--- a/x\n+++ b/x") == (0 to 0))
        val changes = PocketChangeSet.fromDiffs(
            listOf("app/a.py" to "--- a\n+++ b\n+one\n-old", "app/b.py" to "+++ b\n+two")
        )
        val summary = PocketChangeSet.summary(changes)
        check("change set totals", summary.startsWith("Change set: 2 files (+2 -1)"))
        check("change set lists files", summary.contains("app/a.py  +1 -1") && summary.contains("app/b.py  +1 -0"))
        check("single-file label", PocketChangeSet.summary(listOf(PocketChangeSet.FileChange("a.py", 1, 0)))
            .startsWith("Change set: 1 file (+1 -0)"))
        check("empty change set has no summary", PocketChangeSet.summary(emptyList()) == "")
        check("gate blocks without pending patch",
            PocketChangeSet.gateBlockReason(hasPendingPatch = false, approvalTicked = true) != null)
        check("gate blocks without explicit tick",
            PocketChangeSet.gateBlockReason(hasPendingPatch = true, approvalTicked = false) != null)
        check("gate allows reviewed + ticked change set",
            PocketChangeSet.gateBlockReason(hasPendingPatch = true, approvalTicked = true) == null)
        check("reject needs a pending patch", PocketChangeSet.rejectBlockReason(false) != null &&
            PocketChangeSet.rejectBlockReason(true) == null)

        check("transport exposes reject call", chaquopy.contains("\"pocket_reject_patch\""))
        check("transport exposes references call", chaquopy.contains("\"pocket_find_references\""))
        check("transport exposes preview call", chaquopy.contains("\"pocket_preview\""))
        check("reflective host wires reject", runtime.contains("wireMap(\"pocket_reject_patch\""))
        check("reflective host wires references", runtime.contains("wireMap(\"pocket_find_references\""))
        check("reflective host wires preview", runtime.contains("wireMap(\"pocket_preview\""))
        check("bridge interface has pocketRejectPatch", bridge.contains("fun pocketRejectPatch("))
        check("bridge interface has pocketFindReferences", bridge.contains("fun pocketFindReferences("))
        check("bridge interface has pocketPreview", bridge.contains("fun pocketPreview("))
        check("reply parser maps patch_files_json", bridge.contains("map[\"patch_files_json\"]"))
        check("activity renders multi-file change list",
            activity.contains("renderChangeList(") && activity.contains("loadPatchFiles("))
        check("activity uses PocketChangeSet gate", activity.contains("PocketChangeSet.gateBlockReason("))
        check("activity wires reject button", activity.contains("pocketRejectPatch("))
        check("activity wires file tree", activity.contains("populateFileTree("))
        check("activity wires references lookup", activity.contains("pocketFindReferences("))
        check("activity wires live preview", activity.contains("pocketPreview("))
        check("activity disables JS in preview", activity.contains("javaScriptEnabled = false"))
        check("activity blocks network in preview", activity.contains("blockNetworkLoads = true") &&
            activity.contains("shouldInterceptRequest("))
        check("layout has change list views", layout.contains("@+id/pocket_change_list_text") &&
            layout.contains("@+id/pocket_change_list_container"))
        check("layout has patch approval checkbox", layout.contains("@+id/pocket_patch_approval_checkbox"))
        check("layout has reject button", layout.contains("@+id/pocket_reject_patch_button"))
        check("layout has file tree container", layout.contains("@+id/pocket_file_tree_container"))
        check("layout has preview webview + controls", layout.contains("@+id/pocket_preview_webview") &&
            layout.contains("@+id/pocket_preview_button") && layout.contains("@+id/pocket_preview_close_button"))

        // Project rules auto-load seat (gap #1): detected rules files, active/inactive
        // state and a per-repo toggle wired across bridge, both hosts and the UI.
        check("transport exposes rules state call", chaquopy.contains("\"pocket_rules_state\""))
        check("transport exposes rules toggle call", chaquopy.contains("\"pocket_rules_toggle\""))
        check("reflective host wires rules state", runtime.contains("wireMap(\"pocket_rules_state\""))
        check("reflective host wires rules toggle", runtime.contains("wireMap(\"pocket_rules_toggle\""))
        check("bridge interface has pocketRulesState", bridge.contains("fun pocketRulesState("))
        check("bridge interface has pocketRulesToggle", bridge.contains("fun pocketRulesToggle("))
        check("reply parser maps rules_files_json", bridge.contains("map[\"rules_files_json\"]"))
        check("reply parser maps rules_enabled", bridge.contains("map[\"rules_enabled\"]"))
        check("reply parser maps rules_active", bridge.contains("map[\"rules_active\"]"))
        check("activity queries rules state", activity.contains("pocketRulesState("))
        check("activity toggles rules", activity.contains("pocketRulesToggle("))
        check("activity renders rules state", activity.contains("renderRulesState(") && activity.contains("rulesFilesJson"))
        check("layout has rules state text", layout.contains("@+id/pocket_rules_state_text"))
        check("layout has rules refresh + toggle buttons",
            layout.contains("@+id/pocket_rules_refresh_button") && layout.contains("@+id/pocket_rules_toggle_button"))

        println("PocketDeviceSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketDeviceSeatTest failed=$failed")
        }
    }
}
