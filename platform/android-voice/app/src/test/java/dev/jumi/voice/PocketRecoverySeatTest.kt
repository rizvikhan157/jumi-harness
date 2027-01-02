package dev.jumi.voice

import dev.jumi.voice.pocketruntime.PocketRecovery
import java.io.File

/**
 * Off-device seat for long-task recovery (gap #7): phase labels, scan rows,
 * honest unavailable wording, explicit confirmation gates and resume result
 * text, plus source contracts pinning the durable store, service gates,
 * bridge wires, Activity controls and layout ids. No device behaviour is
 * claimed.
 */
object PocketRecoverySeatTest {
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

    private fun read(path: String): String = File(path).takeIf { it.isFile }?.readText() ?: ""

    private fun task(
        phase: String = "post_apply",
        status: String = "active",
        resumable: Boolean = true,
        unavailable: Boolean = false,
        reason: String = "",
        lastError: String = "",
        kind: String = "edit_apply",
        opCount: Int = 2,
    ) = PocketRecovery.Task(
        taskId = "a1b2c3d4e5f6",
        kind = kind,
        workspaceId = "ws01",
        phase = phase,
        status = status,
        resumable = resumable,
        unavailable = unavailable,
        reason = reason,
        lastError = lastError,
        opCount = opCount,
    )

    @JvmStatic
    fun main(args: Array<String>) {
        // --- labels -------------------------------------------------------------
        check("pre_apply label", PocketRecovery.phaseLabel("pre_apply").contains("Pre-apply"))
        check("mid_apply label", PocketRecovery.phaseLabel("mid_apply").contains("Mid-apply"))
        check("post_apply label", PocketRecovery.phaseLabel("post_apply").contains("Post-apply"))
        check("pre_test label", PocketRecovery.phaseLabel("pre_test").contains("Test"))
        check("kind labels", PocketRecovery.kindLabel("edit_apply") == "Patch apply" &&
            PocketRecovery.kindLabel("coworker_loop") == "Coworker loop" &&
            PocketRecovery.kindLabel("build_retry") == "Build retry")
        check("status resumable", PocketRecovery.statusLabel(task()) == "RESUMABLE")
        check("status unavailable", PocketRecovery.statusLabel(task(unavailable = true, resumable = false)) == "RECOVERY UNAVAILABLE")
        check("status completed", PocketRecovery.statusLabel(task(status = "completed", resumable = false)) == "COMPLETED")
        check("status cancelled", PocketRecovery.statusLabel(task(status = "cancelled", resumable = false)) == "CANCELLED")

        // --- rows + header ------------------------------------------------------
        val row = PocketRecovery.rowText(task(phase = "mid_apply", lastError = "disk full", opCount = 3))
        check("row names kind", row.contains("Patch apply"))
        check("row names phase", row.contains("Mid-apply"))
        check("row names last error", row.contains("last error: disk full"))
        check("row names op count", row.contains("3 ops"))
        check("row singular op", PocketRecovery.rowText(task(opCount = 1)).contains("1 op "))
        check("row without error says no error", PocketRecovery.rowText(task()).contains("no error"))
        val unavailableRow = PocketRecovery.rowText(task(unavailable = true, resumable = false, reason = "checksum_mismatch"))
        check("unavailable row is honest", unavailableRow.contains("Recovery unavailable") &&
            unavailableRow.contains("checksum_mismatch") && unavailableRow.contains("no partial resume"))
        check("empty text", PocketRecovery.emptyText() == "No resumable tasks recorded")
        check("header empty", PocketRecovery.scanHeader(emptyList()) == "No resumable tasks recorded")
        val header = PocketRecovery.scanHeader(listOf(task(), task(), task(unavailable = true, resumable = false)))
        check("header counts tasks", header.contains("3 recorded tasks"))
        check("header counts resumable", header.contains("2 resumable"))
        check("header counts unavailable", header.contains("1 unavailable"))
        check("header says nothing auto resumes", header.contains("nothing resumes without your confirmation"))

        // --- gates + confirmations ------------------------------------------------
        val active = task(phase = "pre_apply")
        check("gate blocks without confirmation", PocketRecovery.resumeGateReason(active, false) != null)
        check("gate allows active + confirmed", PocketRecovery.resumeGateReason(active, true) == null)
        check("gate blocks null task", PocketRecovery.resumeGateReason(null, true) != null)
        check("gate blocks unavailable task",
            PocketRecovery.resumeGateReason(task(unavailable = true, resumable = false), true) != null)
        check("gate blocks finished task",
            PocketRecovery.resumeGateReason(task(status = "completed", resumable = false), true) != null)
        check("confirm title names kind", PocketRecovery.resumeConfirmTitle(active).contains("Patch apply"))
        check("pre_apply confirm says stale rule rechecked",
            PocketRecovery.resumeConfirmText(task(phase = "pre_apply")).contains("stale rule"))
        check("mid_apply confirm says rollback",
            PocketRecovery.resumeConfirmText(task(phase = "mid_apply")).contains("rollback"))
        check("post_apply confirm says no reapply",
            PocketRecovery.resumeConfirmText(task(phase = "post_apply")).contains("without reapplying"))
        check("pre_test confirm says no reapply",
            PocketRecovery.resumeConfirmText(task(phase = "pre_test")).contains("without reapplying"))

        // --- resume result wording -------------------------------------------------
        check("returned to preview text",
            PocketRecovery.resumeResultText("returned_to_preview", "").contains("Returned to preview"))
        check("rolled back text",
            PocketRecovery.resumeResultText("rolled_back", "").contains("Rollback completed"))
        check("continue to test text",
            PocketRecovery.resumeResultText("continue_to_test", "").contains("no operations reapplied"))
        check("needs reapproval text",
            PocketRecovery.resumeResultText("needs_reapproval", "stale_approval").contains("stale_approval") &&
                PocketRecovery.resumeResultText("needs_reapproval", "stale_approval").contains("Nothing was written"))
        check("unavailable text",
            PocketRecovery.resumeResultText("unavailable", "").contains("Recovery unavailable"))
        check("refused text", PocketRecovery.resumeResultText("refused", "resume_in_progress").contains("resume_in_progress"))

        // --- pure model -----------------------------------------------------------
        val model = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRecovery.kt")
        check("PocketRecovery is pure JVM",
            model.isNotEmpty() && !model.contains("import android") && !model.contains("import org.json"))

        // --- store source contracts ----------------------------------------------
        val storePy = read("app/src/main/python/jumi_runtime/pocket_runtime/recovery.py")
        check("recovery.py exists", storePy.isNotEmpty())
        check("store has schema version", storePy.contains("SCHEMA_VERSION = 1"))
        check("store has checksum", storePy.contains("def _checksum(") && storePy.contains("checksum_mismatch"))
        check("store writes atomically", storePy.contains("os.fsync(") && storePy.contains("os.replace("))
        check("store has per-task lock", storePy.contains("def acquire_lock(") && storePy.contains("O_EXCL"))
        check("store fails closed", storePy.contains("class RecoveryUnavailable("))
        check("store has prune", storePy.contains("def prune(") && storePy.contains("kept_active"))
        check("store never prunes active tasks", storePy.contains("status\") == \"active\""))
        check("store has no force-unlink of corrupt journals",
            storePy.contains("corrupt journals are never silently deleted"))

        // --- service contracts ----------------------------------------------------
        val service = read("app/src/main/python/jumi_runtime/pocket_runtime/service.py")
        for (fn in listOf(
            "def recovery_scan(", "def recovery_resume(", "def recovery_prune(",
            "def _recovery_rollback(", "def _recovery_ops_state(", "def _recovery_resume_locked(",
        )) {
            check("service has $fn", service.contains(fn))
        }
        check("scan reports auto_resumed 0", service.contains("\"auto_resumed\": 0"))
        check("resume requires explicit confirmation", service.contains("explicit_resume_confirmation_required"))
        check("resume fails closed unavailable", service.contains("\"reason\": \"recovery_unavailable\""))
        check("resume refuses finished tasks", service.contains("task_already_finished"))
        check("resume refuses concurrent lock", service.contains("resume_in_progress"))
        check("resume phases implemented", service.contains("returned_to_preview") &&
            service.contains("rolled_back") && service.contains("continue_to_test") &&
            service.contains("needs_reapproval"))
        check("apply journal phases present", service.contains("phase=\"pre_apply\"") &&
            service.contains("phase=\"mid_apply\"") && service.contains("phase=\"post_apply\""))
        check("build retry recovery hooked", service.contains("kind=\"build_retry\""))
        check("loop recovery hooked", service.contains("kind=\"coworker_loop\""))

        // --- bridge + runtime wiring ---------------------------------------------
        val bridgePy = read("app/src/main/python/jumi_runtime/android_bridge.py")
        val coreBridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt")
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt")
        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt")
        val layout = read("app/src/main/res/layout/activity_pocket_runtime.xml")
        for (name in listOf("pocketRecoveryScan", "pocketRecoveryResume", "pocketRecoveryPrune")) {
            val snake = name.replace("pocketRecovery", "pocket_recovery_")
                .replace(Regex("([a-z])([A-Z])"), "$1_$2").lowercase()
            check("bridge has $snake", bridgePy.contains("def $snake("))
            check("PocketTransport declares $name", coreBridge.contains("fun $name("))
            check("JumiRuntime overrides $name", runtime.contains("override fun $name("))
            check("runtime wires $snake", runtime.contains("wireMap(\"$snake\""))
        }

        // --- Activity + layout wiring --------------------------------------------
        check("activity scans recovery via transport", activity.contains("transport.pocketRecoveryScan()"))
        check("activity resumes via transport with confirmation", activity.contains("transport.pocketRecoveryResume(task.taskId, true)"))
        check("activity confirms before resume", activity.contains("PocketRecovery.resumeConfirmTitle(task)") &&
            activity.contains("PocketRecovery.resumeConfirmText(task)"))
        check("activity renders recovery rows", activity.contains("renderRecoveryTasks()"))
        check("activity shows resume result text", activity.contains("PocketRecovery.resumeResultText("))
        check("activity scans on entering Codes", activity.contains("refreshRecovery?.invoke()"))
        check("activity does not auto-resume", !activity.contains("pocketRecoveryResume(task.taskId, false)") &&
            activity.contains("setPositiveButton(\"Resume\")"))
        check("layout has recovery status", layout.contains("@+id/pocket_recovery_status_text"))
        check("layout has recovery scan button", layout.contains("@+id/pocket_recovery_scan_button"))
        check("layout has recovery container", layout.contains("@+id/pocket_recovery_container"))

        println("PocketRecoverySeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketRecoverySeatTest failed=$failed")
        }
    }
}
