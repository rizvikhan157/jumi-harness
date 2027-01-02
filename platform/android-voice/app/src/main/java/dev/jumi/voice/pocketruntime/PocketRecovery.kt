package dev.jumi.voice.pocketruntime

/**
 * Pure-JVM wording and gate decisions for long-task recovery (gap #7):
 * startup scan rows, phase labels, honest "recovery unavailable" text and the
 * explicit confirmation gates. Nothing resumes automatically on boot.
 */
object PocketRecovery {
    const val EMPTY_TEXT = "No resumable tasks recorded"

    data class Task(
        val taskId: String,
        val kind: String,
        val workspaceId: String,
        val phase: String,
        val status: String,
        val resumable: Boolean,
        val unavailable: Boolean,
        val reason: String,
        val lastError: String,
        val opCount: Int,
    )

    fun phaseLabel(phase: String): String = when (phase) {
        "pre_apply" -> "Pre-apply preview"
        "mid_apply" -> "Mid-apply (rollback pending)"
        "post_apply" -> "Post-apply (continue to test)"
        "pre_test" -> "Test phase"
        "completed" -> "Completed"
        else -> phase.ifBlank { "unknown phase" }
    }

    fun kindLabel(kind: String): String = when (kind) {
        "edit_apply" -> "Patch apply"
        "coworker_loop" -> "Coworker loop"
        "build_retry" -> "Build retry"
        else -> kind.ifBlank { "task" }
    }

    fun statusLabel(task: Task): String = when {
        task.unavailable -> "RECOVERY UNAVAILABLE"
        task.resumable -> "RESUMABLE"
        task.status == "completed" -> "COMPLETED"
        task.status == "cancelled" -> "CANCELLED"
        else -> task.status.uppercase()
    }

    fun unavailableText(task: Task): String =
        "Recovery unavailable for ${task.taskId} (${task.reason.ifBlank { "corrupt" }}) — no partial resume."

    fun rowText(task: Task): String {
        if (task.unavailable) return unavailableText(task)
        val error = if (task.lastError.isBlank()) "no error" else task.lastError.take(80)
        return "${kindLabel(task.kind)} ${task.taskId.take(12)} · ${phaseLabel(task.phase)} · " +
            "${statusLabel(task)} · ${task.opCount} op${if (task.opCount == 1) "" else "s"} · last error: $error"
    }

    fun emptyText(): String = EMPTY_TEXT

    fun scanHeader(tasks: List<Task>): String {
        if (tasks.isEmpty()) return EMPTY_TEXT
        val resumable = tasks.count { it.resumable }
        val unavailable = tasks.count { it.unavailable }
        val parts = mutableListOf("$resumable resumable")
        if (unavailable > 0) parts.add("$unavailable unavailable")
        return "${tasks.size} recorded task${if (tasks.size == 1) "" else "s"} (" + parts.joinToString(", ") + ") " +
            "— nothing resumes without your confirmation"
    }

    fun resumeGateReason(task: Task?, confirmed: Boolean): String? = when {
        task == null -> "Choose a task first."
        task.unavailable -> unavailableText(task)
        !task.resumable -> "This task is ${task.status}; only an active task can resume."
        !confirmed -> "Confirmation is required before resume."
        else -> null
    }

    fun resumeConfirmTitle(task: Task): String = "Resume ${kindLabel(task.kind)}?"

    fun resumeConfirmText(task: Task): String = when (task.phase) {
        "pre_apply" -> "Return to the diff preview. Approval is rechecked with the stale rule; nothing is written."
        "mid_apply" -> "Complete the rollback from the journal so files are all-or-nothing restored to pre-apply bytes."
        "post_apply", "pre_test" -> "Continue at the test phase without reapplying (already-applied steps are skipped)."
        else -> "Continue the recorded phase ${phaseLabel(task.phase)}. Nothing is applied automatically."
    }

    fun resumeResultText(status: String, reason: String): String = when (status) {
        "returned_to_preview" -> "Returned to preview — approval must be granted again."
        "rolled_back" -> "Rollback completed — all files restored to pre-apply bytes."
        "continue_to_test" -> "Continued at the test phase — no operations reapplied."
        "needs_reapproval" -> "Needs fresh approval (${reason.ifBlank { "stale" }}). Nothing was written."
        "rollback_unavailable" -> "Rollback unavailable (${reason.ifBlank { "unknown" }}). Files were not changed."
        "unavailable" -> "Recovery unavailable — corrupt or unreadable state, no partial resume."
        "refused" -> "Resume refused: ${reason.ifBlank { "not allowed" }}."
        else -> "Resume result: ${status.ifBlank { "unknown" }}${if (reason.isBlank()) "" else " ($reason)"}"
    }
}
