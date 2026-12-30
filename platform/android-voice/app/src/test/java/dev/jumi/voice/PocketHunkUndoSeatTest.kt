package dev.jumi.voice

import dev.jumi.voice.pocketruntime.PocketHunkReview
import java.io.File

/**
 * Off-device seat for hunk swipe review (gap #2) and one-tap undo (gap #3).
 *
 * Pure-JVM checks of the card wording, swipe direction, apply gate and undo
 * confirmation text, plus source contracts that keep the hunk cards, swipe
 * handler, bound apply, undo history and mandatory confirmation dialog wired
 * across bridge, both hosts and the Activity. No device behaviour is claimed.
 */
object PocketHunkUndoSeatTest {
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

    private fun hunk(id: String, state: String = PocketHunkReview.STATE_PENDING) =
        PocketHunkReview.Hunk(
            id = id,
            fileIndex = 0,
            hunkIndex = 0,
            header = "@@ -1,6 +1,6 @@",
            added = 1,
            removed = 1,
            text = "@@ -1,6 +1,6 @@\n line 1\n-line 3\n+line 3 changed\n line 4\n",
            state = state,
        )

    private fun state(
        accepted: Int,
        rejected: Int,
        pending: Int,
        digest: String = "digest",
        status: String = "previewed",
        files: List<String> = listOf("app/calc.py"),
    ) = PocketHunkReview.ReviewState(
        patchId = "patch1234567",
        status = status,
        files = listOf(PocketHunkReview.ReviewFile("app/calc.py", listOf(hunk("0:0")))),
        approvalDigest = digest,
        canApply = accepted > 0 && status == "previewed",
        acceptedHunkCount = accepted,
        rejectedHunkCount = rejected,
        pendingHunkCount = pending,
        acceptedFiles = files,
    )

    private fun undoEntry(
        status: String = "applied",
        restore: List<String> = listOf("app/calc.py"),
        remove: List<String> = emptyList(),
    ) = PocketHunkReview.UndoEntry(
        undoId = "abc123def456",
        taskLabel = "fix calc (hunk apply)",
        status = status,
        appliedTs = 10.0,
        baseHead = "68d56d20962467dc0152f1cf195517dfecd04fec",
        baseBranch = "main",
        restoreFiles = restore,
        removeFiles = remove,
        files = restore + remove,
        canUndo = status == "applied",
    )

    @JvmStatic
    fun main(args: Array<String>) {
        // --- card wording ---------------------------------------------------
        val title = PocketHunkReview.cardTitle("app/calc.py", hunk("0:0"))
        check("card title names file", title.contains("app/calc.py"))
        check("card title carries hunk header", title.contains("@@ -1,6 +1,6 @@"))
        check("card title shows +added -removed", title.contains("+1 -1"))
        check("card title shows PENDING state", title.contains("PENDING"))
        check("accepted label", PocketHunkReview.stateLabel("accepted") == "ACCEPTED")
        check("rejected label", PocketHunkReview.stateLabel("rejected") == "REJECTED")
        check("counts label", PocketHunkReview.countsLabel(2, 1, 3) == "2 accepted · 1 rejected · 3 pending")
        check("default hunk state is pending", hunk("x").state == PocketHunkReview.STATE_PENDING)

        // --- swipe direction: right accept, left reject, never the only way ---
        check("swipe right accepts", PocketHunkReview.swipeOutcome(240f, 100f) == "accepted")
        check("swipe left rejects", PocketHunkReview.swipeOutcome(-240f, 100f) == "rejected")
        check("short swipe does nothing", PocketHunkReview.swipeOutcome(40f, 100f) == null)
        check("short negative swipe does nothing", PocketHunkReview.swipeOutcome(-40f, 100f) == null)
        check("zero threshold never swipes", PocketHunkReview.swipeOutcome(999f, 0f) == null)

        // --- final apply gate names files + accepted-hunk count -------------
        val one = state(accepted = 1, rejected = 0, pending = 0)
        val two = state(accepted = 2, rejected = 0, pending = 0, files = listOf("app/calc.py", "app/use.py"))
        check("apply label singular", PocketHunkReview.applyButtonLabel(one) == "Apply 1 accepted hunk")
        check("apply label plural", PocketHunkReview.applyButtonLabel(two) == "Apply 2 accepted hunks")
        check("approval label names count + file", PocketHunkReview.approvalLabel(one)
            .let { it.contains("1 accepted hunk") && it.contains("app/calc.py") })
        check("approval label names every accepted file", PocketHunkReview.approvalLabel(two)
            .let { it.contains("2 accepted hunks") && it.contains("app/calc.py") && it.contains("app/use.py") })
        check("gate blocks without pending patch",
            PocketHunkReview.applyGateReason(false, one, approvalTicked = true) != null)
        check("gate blocks with no state", PocketHunkReview.applyGateReason(true, null, approvalTicked = true) != null)
        check("gate blocks when patch not previewed",
            PocketHunkReview.applyGateReason(true, state(1, 0, 0, status = "stale"), approvalTicked = true) != null)
        check("gate blocks with zero accepted hunks",
            PocketHunkReview.applyGateReason(true, state(0, 1, 2), approvalTicked = true) != null)
        check("gate blocks without digest",
            PocketHunkReview.applyGateReason(true, state(1, 0, 0, digest = ""), approvalTicked = true) != null)
        check("gate blocks without tick",
            PocketHunkReview.applyGateReason(true, one, approvalTicked = false) != null)
        check("gate allows accepted hunks + ticked approval",
            PocketHunkReview.applyGateReason(true, one, approvalTicked = true) == null)

        // --- undo history + confirmation wording ----------------------------
        val entry = undoEntry()
        val line = PocketHunkReview.undoHistoryLine(entry)
        check("history line carries status", line.startsWith("APPLIED"))
        check("history line carries task label", line.contains("fix calc (hunk apply)"))
        check("history line lists files", line.contains("app/calc.py"))
        check("history line carries short base head", line.contains("base 68d56d2"))
        check("history line carries a time",
            line.contains(PocketHunkReview.timeLabel(entry.appliedTs)))
        check("time label is deterministic format",
            PocketHunkReview.timeLabel(1_700_000_000.0).matches(Regex("\\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2}")))
        check("missing time label", PocketHunkReview.timeLabel(0.0) == "no time")
        check("history line handles missing head",
            PocketHunkReview.undoHistoryLine(undoEntry().copy(baseHead = "")).contains("no HEAD"))

        val created = undoEntry(restore = listOf("app/gone.py"), remove = listOf("app/created.py"))
        val confirm = PocketHunkReview.undoConfirmationText(created)
        check("confirmation title", PocketHunkReview.undoConfirmationTitle() == "Undo this change?")
        check("confirmation names restored files", confirm.contains("Restore") && confirm.contains("app/gone.py"))
        check("confirmation names removed files", confirm.contains("Remove") && confirm.contains("app/created.py"))
        check("confirmation states hash/branch guard", confirm.contains("branch/HEAD"))
        check("confirmation with no files still says so",
            PocketHunkReview.undoConfirmationText(undoEntry(restore = emptyList(), remove = emptyList()))
                .contains("No files to change."))

        check("can undo applied entry", PocketHunkReview.canUndo("applied", hasEntry = true))
        check("cannot undo undone entry", !PocketHunkReview.canUndo("undone", hasEntry = true))
        check("cannot undo without entry", !PocketHunkReview.canUndo("applied", hasEntry = false))
        check("undo gate blocks undone", PocketHunkReview.undoGateReason(undoEntry(status = "undone"), true) != null)
        check("undo gate blocks pending", PocketHunkReview.undoGateReason(undoEntry(status = "pending"), true) != null)
        check("undo gate requires confirmation", PocketHunkReview.undoGateReason(entry, false) != null)
        check("undo gate allows confirmed applied", PocketHunkReview.undoGateReason(entry, true) == null)

        // --- source contracts: transport, both hosts, bridge, UI ------------
        val chaquopy = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt") ?: ""
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt") ?: ""
        val bridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt") ?: ""
        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt") ?: ""
        val layout = read("app/src/main/res/layout/activity_pocket_runtime.xml") ?: ""
        val helper = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketHunkReview.kt") ?: ""
        val pyBridge = read("app/src/main/python/jumi_runtime/android_bridge.py") ?: ""
        val servicePy = read("app/src/main/python/jumi_runtime/pocket_runtime/service.py") ?: ""
        val hunksPy = read("app/src/main/python/jumi_runtime/pocket_runtime/hunks.py") ?: ""
        val undoPy = read("app/src/main/python/jumi_runtime/pocket_runtime/undo.py") ?: ""

        for (fn in listOf(
            "pocket_hunk_state", "pocket_hunk_select", "pocket_hunk_select_file",
            "pocket_approve_hunks", "pocket_undo_history", "pocket_undo_apply",
        )) {
            check("transport exposes $fn", chaquopy.contains("\"$fn\""))
            check("reflective host wires $fn", runtime.contains("wireMap(\"$fn\""))
            check("python bridge defines $fn", pyBridge.contains("def $fn("))
        }
        for (method in listOf(
            "fun pocketHunkState(", "fun pocketHunkSelect(", "fun pocketHunkSelectFile(",
            "fun pocketApproveHunks(", "fun pocketUndoHistory(", "fun pocketUndoApply(",
        )) {
            check("bridge interface has $method", bridge.contains(method))
        }
        check("reply parser maps hunk_state_json", bridge.contains("map[\"hunk_state_json\"]"))
        check("reply parser maps undo_id", bridge.contains("map[\"undo_id\"]"))

        check("service exposes hunk review state", servicePy.contains("def hunk_review_state("))
        check("service persists hunk selection", servicePy.contains("def set_hunk_selection("))
        check("service exposes file hunk shortcut", servicePy.contains("def set_file_hunk_selection("))
        check("service applies accepted hunks only", servicePy.contains("def approve_hunks("))
        check("service exposes undo history", servicePy.contains("def undo_history("))
        check("service exposes confirmed undo", servicePy.contains("def undo_apply("))
        check("undo confirmation is mandatory in code",
            servicePy.contains("explicit_undo_confirmation_required"))
        check("undo blocks double undo", servicePy.contains("undo_already_undone"))
        check("hunks engine is labelled pattern-only", hunksPy.contains("pattern-only"))
        check("undo module is labelled pattern-only", undoPy.contains("pattern-only"))

        check("activity loads hunk state", activity.contains("pocketHunkState("))
        check("activity saves hunk selection", activity.contains("pocketHunkSelect("))
        check("activity uses per-file shortcuts", activity.contains("pocketHunkSelectFile("))
        check("activity applies accepted hunks bound to digest", activity.contains("pocketApproveHunks("))
        check("activity binds tick to digest", activity.contains("approvedHunkDigest = if (checked)"))
        check("activity uses hunk apply gate", activity.contains("PocketHunkReview.applyGateReason("))
        check("activity renders hunk cards", activity.contains("renderHunkCards()"))
        check("activity has swipe handler", activity.contains("PocketHunkReview.swipeOutcome("))
        check("activity keeps visible Accept button", activity.contains("Accept hunk"))
        check("activity keeps visible Reject button", activity.contains("Reject hunk"))
        check("activity has per-file accept-all shortcut", activity.contains("Accept all"))
        check("activity has per-file reject-all shortcut", activity.contains("Reject all"))
        check("cards start collapsed", activity.contains("body.visibility = View.GONE"))
        check("tap expands the hunk diff", activity.contains("body.visibility = if (body.visibility == View.VISIBLE) View.GONE else View.VISIBLE"))
        check("activity shows hunk counts", activity.contains("PocketHunkReview.countsLabel("))
        check("activity renders undo history", activity.contains("renderUndoHistory()"))
        check("activity reads undo history", activity.contains("pocketUndoHistory("))
        check("activity calls confirmed undo", activity.contains("pocketUndoApply("))
        check("undo uses a confirmation dialog", activity.contains("AlertDialog.Builder(this)") &&
            activity.contains("PocketHunkReview.undoConfirmationText(entry)"))
        check("undo dialog has Cancel", activity.contains("setNegativeButton(\"Cancel\")"))
        check("undo dialog positive calls undo", activity.contains("setPositiveButton(\"Undo\")") &&
            activity.contains("runUndo(wid, entry.undoId)"))
        check("helper is pure JVM (no android imports)",
            !helper.contains("import android") && !helper.contains("import org.json"))

        check("layout has hunk counts", layout.contains("@+id/pocket_hunk_counts_text"))
        check("layout has hunk container", layout.contains("@+id/pocket_hunk_container"))
        check("layout has undo history text", layout.contains("@+id/pocket_undo_history_text"))
        check("layout has undo history container", layout.contains("@+id/pocket_undo_history_container"))
        check("layout has undo refresh button", layout.contains("@+id/pocket_undo_refresh_button"))

        println("PocketHunkUndoSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketHunkUndoSeatTest failed=$failed")
        }
    }
}
