package dev.jumi.voice.pocketruntime

/**
 * Pure-JVM formatting and gate decisions for a multi-file Pocket change set.
 *
 * The Android activity renders one row per proposed file and one combined
 * diff; the arithmetic and the accept/reject gate wording live here so they
 * can be pinned off-device. No Android types, no I/O.
 */
object PocketChangeSet {
    data class FileChange(val path: String, val added: Int, val removed: Int)

    /** Count unified-diff added/removed lines for one file. */
    fun countDiff(diff: String): Pair<Int, Int> {
        var added = 0
        var removed = 0
        for (line in diff.lineSequence()) {
            if (line.startsWith("+++") || line.startsWith("---")) continue
            if (line.startsWith("+")) added++
            else if (line.startsWith("-")) removed++
        }
        return added to removed
    }

    fun fromDiffs(files: List<Pair<String, String>>): List<FileChange> =
        files.map { (path, diff) ->
            val (added, removed) = countDiff(diff)
            FileChange(path, added, removed)
        }

    /** Combined change list: totals first, then one line per file. */
    fun summary(changes: List<FileChange>): String {
        if (changes.isEmpty()) return ""
        val files = changes.size
        val label = if (files == 1) "1 file" else "$files files"
        val added = changes.sumOf { it.added }
        val removed = changes.sumOf { it.removed }
        val lines = mutableListOf("Change set: $label (+$added -$removed)")
        for (change in changes) {
            lines.add("  ${change.path}  +${change.added} -${change.removed}")
        }
        return lines.joinToString("\n")
    }

    /**
     * Exact-gate check before apply: the user must have reviewed the current
     * change list (no pending patch means nothing to accept) and ticked the
     * approval box. Returns null when applying is allowed.
     */
    fun gateBlockReason(hasPendingPatch: Boolean, approvalTicked: Boolean): String? = when {
        !hasPendingPatch -> "Generate and review a diff preview before applying."
        !approvalTicked -> "Tick the approval box to confirm this exact file set and diff."
        else -> null
    }

    fun rejectBlockReason(hasPendingPatch: Boolean): String? =
        if (hasPendingPatch) null else "There is no pending change set to reject."
}
