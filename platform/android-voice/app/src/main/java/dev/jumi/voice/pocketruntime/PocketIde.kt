package dev.jumi.voice.pocketruntime

import java.util.Locale

/**
 * Pure-JVM model for the phone IDE (gap #5): bounded open views, stale-safe
 * save gate, line numbers/jump targets, back navigation and the diagnostic
 * list wording. No Android types, no I/O: the Activity parses JSON and renders
 * views, while every decision and label lives here so it can be pinned
 * off-device.
 */
object PocketIde {
    const val MAX_EDITABLE_BYTES = 512 * 1024
    const val NO_DIAGNOSTICS = "No diagnostics recorded"
    const val EMPTY_RUN_TEXT = "Last recorded run had no diagnostics"

    data class OpenFile(
        val relativePath: String,
        val content: String,
        val sha256: String,
        val size: Int,
        val lineCount: Int,
        val readOnly: Boolean,
        val capReason: String,
        val truncated: Boolean,
        val binary: Boolean,
        val exists: Boolean,
        val editable: Boolean,
    )

    data class JumpTarget(val relativePath: String, val line: Int, val column: Int = 0) {
        val label: String get() = "$relativePath:$line"
    }

    data class DiagnosticRow(
        val severity: String,
        val message: String,
        val path: String,
        val line: Int,
        val column: Int = 0,
    ) {
        val label: String get() = "$path:$line  $message"
    }

    /** Human label for the read-only cap. Never claims truncation silently. */
    fun capLabel(readOnly: Boolean, capReason: String): String = when {
        !readOnly -> "Editable"
        capReason == "binary" -> "Read-only: binary file (content is not loaded into the editor)"
        capReason == "oversize" -> "Read-only: file is larger than 512 KB (preview capped, file untouched)"
        capReason == "missing" -> "Read-only: file not found on disk"
        else -> "Read-only"
    }

    fun openStatusLine(open: OpenFile): String {
        if (!open.exists) return "${open.relativePath}: not found on disk"
        val edit = if (open.editable) "editable" else "read-only"
        return "${open.relativePath} · ${open.lineCount} lines · ${open.size} bytes · $edit · " +
            "sha ${open.sha256.take(12)}"
    }

    fun isDirty(diskContent: String, draft: String): Boolean = draft != diskContent

    /** Clear unsaved-changes indicator text; empty when the buffer matches disk. */
    fun dirtyIndicator(diskContent: String, draft: String): String =
        if (isDirty(diskContent, draft)) "UNSAVED CHANGES" else ""

    fun dirtyLabel(diskContent: String, draft: String, readOnly: Boolean): String = when {
        readOnly -> "READ-ONLY"
        isDirty(diskContent, draft) -> "UNSAVED CHANGES"
        else -> "SAVED"
    }

    fun lineNumbers(text: String): String {
        val count = totalLines(text)
        return (1..count).joinToString("\n")
    }

    fun totalLines(text: String): Int {
        if (text.isEmpty()) return 1
        var lines = 1
        for (ch in text) if (ch == '\n') lines++
        return if (text.endsWith("\n")) lines - 1 else lines
    }

    fun clampLine(line: Int, total: Int): Int {
        val upper = if (total < 1) 1 else total
        return when {
            line < 1 -> 1
            line > upper -> upper
            else -> line
        }
    }

    /** 1-based line number for a character offset in the editor text. */
    fun lineOfOffset(text: String, offset: Int): Int {
        val end = offset.coerceIn(0, text.length)
        var line = 1
        for (i in 0 until end) if (text[i] == '\n') line++
        return line
    }

    /** Character offset where a 1-based line begins (clamped to real lines). */
    fun offsetOfLine(text: String, line: Int): Int {
        val target = clampLine(line, totalLines(text))
        if (target <= 1) return 0
        var seen = 1
        for (i in text.indices) {
            if (text[i] == '\n') {
                seen++
                if (seen == target) return i + 1
            }
        }
        return 0
    }

    /** Selection pair (start, end) for a whole line, excluding the newline. */
    fun lineSelection(text: String, line: Int): Pair<Int, Int> {
        val start = offsetOfLine(text, line)
        val next = text.indexOf('\n', start)
        val end = if (next < 0) text.length else next
        return start to end
    }

    fun jumpStatus(target: JumpTarget): String = "Jumped to ${target.label}"

    /** Empty when a save may enter the #2 preview; otherwise a visible reason. */
    fun saveGateReason(open: OpenFile?, draft: String, baseSha256: String): String? = when {
        open == null -> "Open a file first."
        !open.exists -> "File is missing on disk. Reload or discard only."
        open.readOnly -> capLabel(true, open.capReason)
        baseSha256.isBlank() || baseSha256 != open.sha256 -> "Reload the file before saving."
        !isDirty(open.content, draft) -> "No unsaved changes."
        else -> null
    }

    fun staleConflictText(relativePath: String): String =
        "$relativePath changed on disk while you were editing. Overwrite refused (zero writes). " +
            "Reload from disk or discard your draft."

    fun conflictWarning(relativePath: String, diskSha: String): String =
        "Conflict on $relativePath: the file on disk is now ${diskSha.take(12)}. " +
            "Only reload or discard is offered."

    fun diagnosticsEmpty(hasRun: Boolean): String = if (hasRun) EMPTY_RUN_TEXT else NO_DIAGNOSTICS

    fun diagnosticsHeader(count: Int, hasRun: Boolean): String = when {
        count > 0 -> "$count diagnostic${if (count == 1) "" else "s"} recorded — tap a row to jump"
        hasRun -> EMPTY_RUN_TEXT
        else -> NO_DIAGNOSTICS
    }

    fun diagnosticRowText(row: DiagnosticRow): String =
        "${row.severity.uppercase(Locale.US)} ${row.path}:${row.line}  ${row.message}"

    /** Back navigation stack for jumps inside the editor. */
    class BackStack(private val limit: Int = 32) {
        private val entries = mutableListOf<JumpTarget>()

        fun push(target: JumpTarget) {
            entries.add(target)
            while (entries.size > limit) entries.removeAt(0)
        }

        fun pop(): JumpTarget? = if (entries.isEmpty()) null else entries.removeAt(entries.size - 1)

        fun canPop(): Boolean = entries.isNotEmpty()

        fun size(): Int = entries.size

        fun clear() {
            entries.clear()
        }
    }
}
