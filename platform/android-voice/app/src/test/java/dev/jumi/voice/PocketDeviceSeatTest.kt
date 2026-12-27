package dev.jumi.voice

import dev.jumi.voice.pocketruntime.DeviceThermalProbe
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
        check("activity shows git clone mode", activity.contains("sourceMode"))
        check("activity wires git log button", activity.contains("pocket_git_log_button"))
        check("activity wires pause/resume/take-control", activity.contains("take_control"))
        check("layout has git log button", layout.contains("@+id/pocket_git_log_button"))
        check("layout has git status button", layout.contains("@+id/pocket_git_status_button"))
        check("layout has job control buttons", layout.contains("@+id/pocket_pause_button") &&
            layout.contains("@+id/pocket_resume_button") && layout.contains("@+id/pocket_take_control_button"))

        println("PocketDeviceSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketDeviceSeatTest failed=$failed")
        }
    }
}
