package dev.jumi.voice.pocketruntime

/**
 * Pure-JVM formatting, swipe and gate decisions for hunk-level patch review
 * and one-tap undo.
 *
 * Pattern-only Jumi implementation (no third-party code; see
 * docs/HUNK_SWIPE_AND_UNDO.md): the Activity parses the JSON payloads and
 * renders views, while the wording, swipe direction, gate rules and undo
 * confirmation text live here so they can be pinned off-device. No Android
 * types, no I/O.
 */
object PocketHunkReview {
    const val STATE_PENDING = "pending"
    const val STATE_ACCEPTED = "accepted"
    const val STATE_REJECTED = "rejected"

    data class Hunk(
        val id: String,
        val fileIndex: Int,
        val hunkIndex: Int,
        val header: String,
        val added: Int,
        val removed: Int,
        val text: String,
        val state: String = STATE_PENDING,
    )

    data class ReviewFile(val relativePath: String, val hunks: List<Hunk>)

    data class ReviewState(
        val patchId: String,
        val status: String,
        val files: List<ReviewFile>,
        val approvalDigest: String,
        val canApply: Boolean,
        val acceptedHunkCount: Int,
        val rejectedHunkCount: Int,
        val pendingHunkCount: Int,
        val acceptedFiles: List<String>,
    ) {
        val acceptedFilesLabel: String
            get() = if (acceptedFiles.isEmpty()) "no files" else acceptedFiles.joinToString(", ")
    }

    fun hunkId(fileIndex: Int, hunkIndex: Int): String = "$fileIndex:$hunkIndex"

    /** Card title: file name, hunk header, +added / -removed counts, state. */
    fun cardTitle(file: String, hunk: Hunk): String =
        "$file  ${hunk.header}  +${hunk.added} -${hunk.removed}  ${stateLabel(hunk.state)}"

    fun stateLabel(state: String): String = when (state) {
        STATE_ACCEPTED -> "ACCEPTED"
        STATE_REJECTED -> "REJECTED"
        else -> "PENDING"
    }

    fun countsLabel(accepted: Int, rejected: Int, pending: Int): String =
        "$accepted accepted · $rejected rejected · $pending pending"

    /**
     * Swipe outcome for a horizontal drag: right accepts, left rejects, and a
     * drag below the threshold does nothing (the same action stays on the
     * visible Accept/Reject buttons — swipe is never the only way).
     */
    fun swipeOutcome(dx: Float, threshold: Float): String? = when {
        threshold <= 0f -> null
        dx >= threshold -> STATE_ACCEPTED
        dx <= -threshold -> STATE_REJECTED
        else -> null
    }

    fun hunkWord(count: Int): String = if (count == 1) "hunk" else "hunks"

    /** Final Apply button label: names the accepted-hunk count. */
    fun applyButtonLabel(state: ReviewState): String =
        "Apply ${state.acceptedHunkCount} accepted ${hunkWord(state.acceptedHunkCount)}"

    /** Approval tick wording: names the files and the accepted-hunk count. */
    fun approvalLabel(state: ReviewState): String =
        "I approve applying ${state.acceptedHunkCount} accepted " +
            "${hunkWord(state.acceptedHunkCount)} to: ${state.acceptedFilesLabel}"

    /**
     * Null when the final hunk apply may run; otherwise a visible reason, so
     * the button is disabled with an explanation until a real proposal with
     * accepted hunks exists.
     */
    fun applyGateReason(hasPendingPatch: Boolean, state: ReviewState?, approvalTicked: Boolean): String? = when {
        !hasPendingPatch || state == null -> "Generate a diff preview first."
        state.status != "previewed" -> "This patch is no longer awaiting approval."
        state.acceptedHunkCount <= 0 -> "Accept at least one hunk before applying."
        state.approvalDigest.isBlank() -> "Hunk approval binding is missing."
        !approvalTicked -> "Tick the approval box naming the files and accepted hunks."
        else -> null
    }

    // ---- one-tap undo ------------------------------------------------------

    data class UndoEntry(
        val undoId: String,
        val taskLabel: String,
        val status: String,
        val appliedTs: Double,
        val baseHead: String,
        val baseBranch: String,
        val restoreFiles: List<String>,
        val removeFiles: List<String>,
        val files: List<String>,
        val canUndo: Boolean,
    )

    fun undoHistoryLine(entry: UndoEntry): String {
        val head = if (entry.baseHead.isBlank()) "no HEAD" else entry.baseHead.take(7)
        val files = if (entry.files.isEmpty()) "no files" else entry.files.joinToString(", ")
        val label = entry.taskLabel.ifBlank { "change" }
        val when_ = timeLabel(if (entry.appliedTs > 0.0) entry.appliedTs else 0.0)
        return "${entry.status.uppercase()} · $when_ · $label · $files · base $head"
    }

    /** Local timestamp label for undo history (epoch seconds, never "now"). */
    fun timeLabel(epochSeconds: Double): String {
        if (epochSeconds <= 0.0) return "no time"
        val format = java.text.SimpleDateFormat("yyyy-MM-dd HH:mm", java.util.Locale.US)
        return format.format(java.util.Date((epochSeconds * 1000.0).toLong()))
    }

    fun undoConfirmationTitle(): String = "Undo this change?"

    /** Confirmation text naming exactly which files will be restored or removed. */
    fun undoConfirmationText(entry: UndoEntry): String {
        val lines = mutableListOf<String>()
        if (entry.restoreFiles.isNotEmpty()) {
            lines.add("Restore to the pre-apply content:")
            for (path in entry.restoreFiles) lines.add("- $path")
        }
        if (entry.removeFiles.isNotEmpty()) {
            lines.add("Remove (did not exist before this change):")
            for (path in entry.removeFiles) lines.add("- $path")
        }
        if (lines.isEmpty()) lines.add("No files to change.")
        lines.add("Undo runs only if every file hash and the branch/HEAD still match the applied state.")
        return lines.joinToString("\n")
    }

    fun canUndo(status: String, hasEntry: Boolean): Boolean = hasEntry && status == "applied"

    fun undoGateReason(entry: UndoEntry?, confirmed: Boolean): String? = when {
        entry == null -> "Nothing to undo."
        entry.status == "undone" -> "This change was already undone."
        entry.status != "applied" -> "Only an applied change can be undone."
        !confirmed -> "Confirmation is required before undo."
        else -> null
    }
}
