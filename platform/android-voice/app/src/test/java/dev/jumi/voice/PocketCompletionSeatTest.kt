package dev.jumi.voice

import dev.jumi.voice.pocketruntime.PocketCompletion
import java.io.File

/**
 * Off-device seat for Codes completion notifications (gap #4) and the bounded
 * 3-round loop with plan preview (gap #5).
 *
 * Pure-JVM checks of the wording, stable ids, delivery decision table,
 * Android 13 permission state mapping and round/plan labels, plus source
 * contracts that pin the plan-first UI, notification channel, immutable tap
 * intent, foreground suppression, permission button/Settings path, resume and
 * notice delivery wiring across bridge, both hosts, Python bridge and Activity.
 * No device behaviour is claimed.
 */
object PocketCompletionSeatTest {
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

    @JvmStatic
    fun main(args: Array<String>) {
        // --- plain words only ------------------------------------------------
        check("done word", PocketCompletion.resultWords("done") == "done")
        check("failed word", PocketCompletion.resultWords("failed") == "failed")
        check("needs approval word", PocketCompletion.resultWords("needs_approval") == "needs your approval")
        check("unknown outcome is neutral", PocketCompletion.resultWords("weird") == "updated")
        check("single plain line accepted", PocketCompletion.isPlainText("Coding task done — tests passed."))
        check("newline rejected", !PocketCompletion.isPlainText("line one\nline two"))
        check("carriage return rejected", !PocketCompletion.isPlainText("line one\rline two"))
        check("blank rejected", !PocketCompletion.isPlainText("   "))
        check("oversize rejected", !PocketCompletion.isPlainText("x".repeat(201)))
        check("code fence detected", PocketCompletion.bodyLooksLikeCode("```diff"))
        check("diff header detected", PocketCompletion.bodyLooksLikeCode("diff --git a/x b/x"))
        check("hunk header detected", PocketCompletion.bodyLooksLikeCode("@@ -1,2 +1,2 @@"))
        check("plain body is not code", !PocketCompletion.bodyLooksLikeCode("Coding task failed — tests failed."))

        // --- stable id: same notice replaces, never duplicates ---------------
        val idA = PocketCompletion.notificationIdFor("0123456789abcdef")
        val idB = PocketCompletion.notificationIdFor("0123456789abcdef")
        val idC = PocketCompletion.notificationIdFor("fedcba9876543210")
        check("notification id is stable", idA == idB)
        check("notification id is non-negative", idA >= 0)
        check("different notices differ", idA != idC || idB != idC)
        check("tag names the notice", PocketCompletion.notificationTag("abc") == "pocket_codes_abc")
        check("channel id is the single codes channel", PocketCompletion.CHANNEL_ID == "pocket_codes_completion")

        // --- delivery decision table -----------------------------------------
        check(
            "foreground result wins over everything",
            PocketCompletion.deliveryDecision(true, true, true) == PocketCompletion.DECISION_FOREGROUND &&
                PocketCompletion.deliveryDecision(true, false, false) == PocketCompletion.DECISION_FOREGROUND,
        )
        check(
            "stored off leaves nothing posted",
            PocketCompletion.deliveryDecision(false, false, true) == PocketCompletion.DECISION_DISABLED,
        )
        check(
            "permission denied leaves nothing posted",
            PocketCompletion.deliveryDecision(false, true, false) == PocketCompletion.DECISION_PERMISSION,
        )
        check(
            "all clear posts",
            PocketCompletion.deliveryDecision(false, true, true) == PocketCompletion.DECISION_POST,
        )
        check("via for post", PocketCompletion.markViaFor(PocketCompletion.DECISION_POST) == "posted")
        check("via for foreground", PocketCompletion.markViaFor(PocketCompletion.DECISION_FOREGROUND) == "foreground_result")
        check("via for permission", PocketCompletion.markViaFor(PocketCompletion.DECISION_PERMISSION) == "permission_denied")
        check("via for disabled", PocketCompletion.markViaFor(PocketCompletion.DECISION_DISABLED) == "disabled")

        // --- Android 13 POST_NOTIFICATIONS state mapping ----------------------
        check(
            "pre-13 needs no permission",
            PocketCompletion.permissionState(32, false, false, false) == PocketCompletion.PERMISSION_NOT_REQUIRED,
        )
        check(
            "granted",
            PocketCompletion.permissionState(33, true, true, false) == PocketCompletion.PERMISSION_GRANTED,
        )
        check(
            "not asked yet is denied (requestable)",
            PocketCompletion.permissionState(33, false, false, false) == PocketCompletion.PERMISSION_DENIED,
        )
        check(
            "asked, rationale available stays requestable",
            PocketCompletion.permissionState(33, false, true, true) == PocketCompletion.PERMISSION_DENIED,
        )
        check(
            "asked and no rationale is permanent",
            PocketCompletion.permissionState(33, false, true, false) == PocketCompletion.PERMISSION_PERMANENT,
        )
        check(
            "denied line mentions allowing",
            PocketCompletion.permissionLine(PocketCompletion.PERMISSION_DENIED, false).contains("Allow notifications"),
        )
        check(
            "permanent line points to system settings",
            PocketCompletion.permissionLine(PocketCompletion.PERMISSION_PERMANENT, false).contains("system settings"),
        )
        check(
            "blocked-in-settings line is honest",
            PocketCompletion.permissionLine(PocketCompletion.PERMISSION_GRANTED, false).contains("nothing will be posted"),
        )
        check("ready line", PocketCompletion.permissionLine(PocketCompletion.PERMISSION_GRANTED, true) == "Notifications: ready")
        check(
            "denied button requests permission",
            PocketCompletion.permissionButtonLabel(PocketCompletion.PERMISSION_DENIED) == "Allow notifications" &&
                !PocketCompletion.needsSettingsForPermission(PocketCompletion.PERMISSION_DENIED),
        )
        check(
            "permanent button opens settings",
            PocketCompletion.permissionButtonLabel(PocketCompletion.PERMISSION_PERMANENT) == "Open notification settings" &&
                PocketCompletion.needsSettingsForPermission(PocketCompletion.PERMISSION_PERMANENT),
        )
        check(
            "toggle label reflects real disabled state",
            PocketCompletion.toggleLabel(false).contains("nothing will be posted") &&
                PocketCompletion.toggleLabel(true).contains("Notify when a coding task finishes"),
        )

        // --- honest suppressed lines -----------------------------------------
        check(
            "permission-suppressed line is honest",
            PocketCompletion.suppressedLine("done", "permission_denied")
                .let { it.contains("notification permission is off") && it.contains("done") },
        )
        check(
            "disabled-suppressed line is honest",
            PocketCompletion.suppressedLine("failed", "disabled").contains("switched off here"),
        )
        check(
            "foreground line says no notification",
            PocketCompletion.suppressedLine("needs_approval", "foreground_result").contains("no notification was posted"),
        )
        check("posted has no suppressed line", PocketCompletion.suppressedLine("done", "posted") == "")

        // --- plan + round labels ---------------------------------------------
        check("round label", PocketCompletion.roundLabel(2, 3) == "Round 2 of 3")
        check("round label clamps", PocketCompletion.roundLabel(9, 3) == "Round 3 of 3")
        check("round label unknown", PocketCompletion.roundLabel(0, 3) == "")
        check("plan header names goal", PocketCompletion.planHeader("fix double") == "Plan: fix double")
        check("plan header fallback", PocketCompletion.planHeader("") == "Plan")
        check(
            "plan approve note says generation only",
            PocketCompletion.planApproveNote().contains("Approve starts generation only") &&
                PocketCompletion.planApproveNote().contains("Nothing is applied"),
        )
        check("test line simple", PocketCompletion.testLine("Failed", "AssertionError: 2 != 8") == "Failed — AssertionError: 2 != 8")
        check("test line default label", PocketCompletion.testLine("", "timed out") == "Tests — timed out")

        // --- notice parsing ---------------------------------------------------
        val notice = PocketCompletion.noticeFromMap(
            mapOf(
                "notification_id" to "abc123",
                "task_id" to "task1",
                "workspace_id" to "ws1",
                "outcome" to "done",
                "title" to "Jumi Codes",
                "body" to "Coding task done — tests passed.",
                "round" to "2",
                "round_limit" to "3",
            ),
        )
        check("notice parsed", notice != null && notice.notificationId == "abc123" && notice.taskId == "task1")
        check("notice round fields", notice != null && notice.round == 2 && notice.roundLimit == 3)
        check("notice without id is rejected", PocketCompletion.noticeFromMap(mapOf("task_id" to "x")) == null)

        // --- source contracts --------------------------------------------------
        val chaquopy = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt") ?: ""
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt") ?: ""
        val bridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt") ?: ""
        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt") ?: ""
        val layout = read("app/src/main/res/layout/activity_pocket_runtime.xml") ?: ""
        val manifest = read("app/src/main/AndroidManifest.xml") ?: ""
        val helper = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketCompletion.kt") ?: ""
        val pyBridge = read("app/src/main/python/jumi_runtime/android_bridge.py") ?: ""
        val servicePy = read("app/src/main/python/jumi_runtime/pocket_runtime/service.py") ?: ""
        val codeloopPy = read("app/src/main/python/jumi_runtime/pocket_runtime/codeloop.py") ?: ""
        val notifyPy = read("app/src/main/python/jumi_runtime/pocket_runtime/notify.py") ?: ""

        for (fn in listOf(
            "pocket_plan_task", "pocket_approve_plan", "pocket_cancel_plan",
            "pocket_workspace_card", "pocket_resume_task",
            "pocket_notifications_pending", "pocket_mark_notification",
        )) {
            check("transport exposes $fn", chaquopy.contains("\"$fn\""))
            check("reflective host wires $fn", runtime.contains("wireMap(\"$fn\""))
            check("python bridge defines $fn", pyBridge.contains("def $fn("))
        }
        for (method in listOf(
            "fun pocketPlanTask(", "fun pocketApprovePlan(", "fun pocketCancelPlan(",
            "fun pocketWorkspaceCard(", "fun pocketResumeTask(",
            "fun pocketNotificationsPending(", "fun pocketMarkNotification(",
        )) {
            check("bridge interface has $method", bridge.contains(method))
        }
        for (field in listOf("val planId:", "val planState:", "val planText:", "val planJson:", "val noticesJson:", "val resumeAction:", "val testSummary:")) {
            check("reply has $field", bridge.contains(field))
        }
        for (mapped in listOf("map[\"plan_id\"]", "map[\"plan_text\"]", "map[\"notices_json\"]", "map[\"resume_action\"]", "map[\"test_summary\"]")) {
            check("reply parser maps $mapped", bridge.contains(mapped))
        }

        check("service exposes plan_task", servicePy.contains("def plan_task("))
        check("service exposes approve_plan", servicePy.contains("def approve_plan("))
        check("plan approval is mandatory in code", servicePy.contains("explicit_plan_approval_required"))
        check("service exposes cancel_plan", servicePy.contains("def cancel_plan("))
        check("service exposes resume_task", servicePy.contains("def resume_task("))
        check("service exposes workspace_card", servicePy.contains("def workspace_card("))
        check("service exposes pending_notifications", servicePy.contains("def pending_notifications("))
        check("service exposes mark_notification_delivered", servicePy.contains("def mark_notification_delivered("))
        check("service records notifications", servicePy.contains("def _record_notification("))
        check("service finalizes once", servicePy.contains("def _finalize_task("))
        check("service settles superseded notices", servicePy.contains("def _settle_task_notices("))
        check("codeloop labels pattern-only", codeloopPy.contains("pattern-only"))
        check("codeloop caps rounds at 3", codeloopPy.contains("MAX_TASK_ROUNDS = 3"))
        check("codeloop fix rounds derived", codeloopPy.contains("MAX_FIX_ROUNDS = MAX_TASK_ROUNDS - 1"))
        check("codeloop model call budget", codeloopPy.contains("MAX_TASK_MODEL_CALLS = 12"))
        check("codeloop stops on repeated error", codeloopPy.contains("\"repeated_error\""))
        check("codeloop stops on round budget", codeloopPy.contains("\"round_budget_exhausted\""))
        check("codeloop stops on model budget", codeloopPy.contains("\"model_call_budget_exhausted\""))
        check("notify module labelled pattern-only", notifyPy.contains("pattern-only"))
        check("notify wording: done", notifyPy.contains("Coding task done — tests passed."))
        check("notify wording: needs approval", notifyPy.contains("Coding task needs your approval"))
        check("notify wording: failed", notifyPy.contains("Coding task failed"))

        // Activity: plan preview first.
        check("activity previews a plan", activity.contains("transport.pocketPlanTask("))
        check("activity approves a plan", activity.contains("transport.pocketApprovePlan("))
        check("activity cancels a plan", activity.contains("transport.pocketCancelPlan("))
        check("plan cancel message is honest", activity.contains("Nothing was generated, written or tested."))
        check("plan approve asks for confirmation arg", activity.contains("pocketApprovePlan(wid, planId, true)"))
        check("activity has plan approve button listener", activity.contains("planApproveBtn.setOnClickListener"))
        check("activity has plan cancel button listener", activity.contains("planCancelBtn.setOnClickListener"))

        // Activity: completion notifications.
        check("activity imports NotificationCompat", activity.contains("import androidx.core.app.NotificationCompat"))
        check("activity imports NotificationManagerCompat", activity.contains("import androidx.core.app.NotificationManagerCompat"))
        check("activity creates the single channel", activity.contains("NotificationChannel(") &&
            activity.contains("PocketCompletion.CHANNEL_ID") && activity.contains("PocketCompletion.CHANNEL_NAME"))
        check("activity builds a notification", activity.contains("NotificationCompat.Builder(this, PocketCompletion.CHANNEL_ID)"))
        check("activity sets content intent", activity.contains(".setContentIntent(pending)"))
        check("activity sets auto cancel", activity.contains(".setAutoCancel(true)"))
        check("tap intent is immutable", activity.contains("PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE"))
        check("tap intent carries task id", activity.contains("putExtra(PocketCompletion.EXTRA_OPEN_TASK_ID, notice.taskId)"))
        check("tap intent carries workspace id", activity.contains("putExtra(PocketCompletion.EXTRA_OPEN_WORKSPACE_ID, notice.workspaceId)"))
        check("activity reads tap extras", activity.contains("getStringExtra(PocketCompletion.EXTRA_OPEN_TASK_ID)") &&
            activity.contains("getStringExtra(PocketCompletion.EXTRA_OPEN_WORKSPACE_ID)"))
        check("activity handles onNewIntent", activity.contains("override fun onNewIntent("))
        check("tap opens task result", activity.contains("transport.pocketResumeTask(workspaceId, taskId)") &&
            activity.contains("transport.pocketTaskStatus(workspaceId, taskId)"))
        check("tap recovers workspace", activity.contains("transport.pocketWorkspaceCard(workspaceId)") &&
            activity.contains("controller.onInspectionLoaded(state)"))
        check("activity checks foreground result", activity.contains("activityResumed && activeTaskId.isNotBlank() && activeTaskId == notice.taskId"))
        check("activity uses delivery decision", activity.contains("PocketCompletion.deliveryDecision("))
        check("activity marks each notice", activity.contains("transport.pocketMarkNotification(notice.notificationId, via)"))
        check("activity fetches pending notices", activity.contains("transport.pocketNotificationsPending()"))
        check("activity rejects code-looking bodies", activity.contains("PocketCompletion.bodyLooksLikeCode(notice.body)"))
        check("activity uses plain text guard", activity.contains("PocketCompletion.isPlainText(notice.title)"))
        check("activity requests POST_NOTIFICATIONS", activity.contains("requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_POST_NOTIFICATIONS)"))
        check("activity handles permission result", activity.contains("override fun onRequestPermissionsResult("))
        check("activity opens app notification settings", activity.contains("Settings.ACTION_APP_NOTIFICATION_SETTINGS") &&
            activity.contains("Settings.EXTRA_APP_PACKAGE"))
        check("settings path has a fallback (no dead button)", activity.contains("Settings.ACTION_APPLICATION_DETAILS_SETTINGS"))
        check("toggle enabled only after real state read", activity.contains("noticeToggle.isEnabled = true"))
        check("toggle uses pocket permission state", activity.contains("PocketCompletion.permissionState("))
        check("toggle label uses real state", activity.contains("PocketCompletion.toggleLabel(real)"))
        check("permission line uses real state", activity.contains("PocketCompletion.permissionLine(state, real)"))
        check("permission button label", activity.contains("PocketCompletion.permissionButtonLabel(state)"))
        check("suppressed state shown in app", activity.contains("PocketCompletion.suppressedLine(notice.outcome, via)"))
        check("delivery runs on resume", activity.contains("activityResumeHook = {"))
        check("settings intent uses package", activity.contains(".putExtra(Settings.EXTRA_APP_PACKAGE, packageName)"))

        // Activity: bounded loop UI.
        check("activity shows round label", activity.contains("PocketCompletion.roundLabel("))
        check("activity shows simple test summary", activity.contains("showTestSummary(reply.testSummary)"))
        check("activity binds test summary JSON", activity.contains("PocketCompletion.testLine(label, oneLine)"))
        check("test details collapsed by default", activity.contains("testDetailsText.visibility = View.GONE"))
        check("test details toggle works", activity.contains("testDetailsBtn.setOnClickListener") &&
            activity.contains("testDetailsText.visibility = if (testDetailsShown) View.VISIBLE else View.GONE"))
        check("activity resumes task", activity.contains("resumeTaskBtn.setOnClickListener") &&
            activity.contains("transport.pocketResumeTask(wid, taskId)"))
        check("fix round is bounded copy", activity.contains("Every round needs its own approval."))

        // Helper stays pure JVM.
        check("helper is pure JVM (no android imports)", !helper.contains("import android"))

        // Layout ids.
        for (viewId in listOf(
            "pocket_plan_text", "pocket_plan_approve_button", "pocket_plan_cancel_button",
            "pocket_test_summary_text", "pocket_test_details_button", "pocket_test_details_text",
            "pocket_resume_task_button", "pocket_notice_state_text", "pocket_notice_toggle",
            "pocket_notice_permission_button",
        )) {
            check("layout has $viewId", layout.contains("@+id/$viewId"))
        }
        check(
            "notice toggle starts disabled (no fake state)",
            layout.contains("@+id/pocket_notice_toggle") && layout.contains("android:enabled=\"false\"") &&
                layout.contains("android:checked=\"false\""),
        )
        check("plan panel starts hidden", layout.contains("android:visibility=\"gone\""))

        // Manifest.
        check("manifest declares POST_NOTIFICATIONS", manifest.contains("android.permission.POST_NOTIFICATIONS"))
        check(
            "pocket activity is singleTop for tap reuse",
            manifest.contains("android:name=\".pocketruntime.PocketRuntimeActivity\"") &&
                manifest.contains("android:launchMode=\"singleTop\""),
        )

        println("PocketCompletionSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketCompletionSeatTest failed=$failed")
        }
    }
}
