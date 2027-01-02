package dev.jumi.voice.pocketruntime

/**
 * Pure-JVM wording and gate decisions for the full Git workflow (gap #6):
 * explicit staging, branch create/switch, conflict state, diff-check blocking
 * and the no-force push gate. No Android types, no I/O. Every write action is
 * gated by explicit user confirmation mirrored here.
 */
object PocketGitWorkflow {
    data class ConflictState(
        val conflicted: List<String>,
        val operation: String,
        val inProgress: Boolean,
    )

    fun hasConflicts(state: ConflictState): Boolean = state.conflicted.isNotEmpty()

    /** Mirrors the engine's check-ref-format style branch validation. */
    fun branchNameError(raw: String): String? {
        val name = raw.trim()
        if (name.isEmpty()) return "Enter a branch name."
        if (name.length > 100) return "Branch name is too long (max 100)."
        if (name.startsWith("-") || name.startsWith(".") || name.startsWith("/") ||
            name.endsWith("/") || name.endsWith(".") || name.endsWith(".lock")
        ) return "Invalid branch name."
        if (".." in name || "//" in name || "@{" in name || name == "@") return "Invalid branch name."
        val bad = setOf(' ', '~', '^', ':', '?', '*', '[', '\\')
        if (name.any { it in bad || it.code < 32 }) return "Invalid branch name."
        for (part in name.split("/")) {
            if (part.isEmpty() || part.startsWith(".") || part.endsWith(".lock")) return "Invalid branch name."
        }
        return null
    }

    /** Exact Git wording used when a dirty worktree blocks a branch switch. */
    fun dirtySwitchRefusal(dirtyFiles: List<String>): String {
        val lines = mutableListOf(
            "Your local changes to the following files would be overwritten by checkout:"
        )
        for (path in dirtyFiles) lines.add("\t$path")
        lines.add("Please commit your changes or stash them before you switch branches.")
        lines.add("Aborting")
        return lines.joinToString("\n")
    }

    fun conflictBanner(state: ConflictState): String {
        if (state.operation.isBlank() && !state.inProgress) return ""
        val op = state.operation.ifBlank { "operation" }
        return when {
            state.conflicted.isEmpty() ->
                "All conflicts resolved, but a $op is still in progress. Commit and push stay blocked " +
                    "(merge-completion commits are not fabricated); abort it explicitly to continue."
            else ->
                "$op in progress — conflicted files block commit and push: ${state.conflicted.joinToString(", ")}. " +
                    "Resolve in the editor (through the patch gate), then mark each file resolved, or abort."
        }
    }

    fun markResolvedConfirmText(relativePath: String): String =
        "Mark $relativePath as resolved? Its current editor content is staged at the index."

    fun abortConfirmText(state: ConflictState): String {
        val op = state.operation.ifBlank { "operation" }
        val files = if (state.conflicted.isEmpty()) "no conflicted files" else state.conflicted.joinToString(", ")
        return "Abort the in-progress $op? HEAD content is restored for tracked files ($files) and the $op state is cleared. " +
            "Untracked files are untouched."
    }

    fun commitGateReason(
        hasPreview: Boolean,
        approvalTicked: Boolean,
        message: String,
        checkOutput: String,
        state: ConflictState,
    ): String? = when {
        hasConflicts(state) -> "Resolve and mark conflicted files before committing."
        state.inProgress -> "A ${state.operation.ifBlank { "git" }} is in progress; commit is blocked."
        checkOutput.isNotBlank() -> "git diff --check failed:\n$checkOutput"
        !hasPreview -> "Review the exact commit diff first."
        message.trim().isEmpty() -> "Write a commit message first."
        !approvalTicked -> "Tick the commit approval box to confirm this exact diff, file list, branch and HEAD."
        else -> null
    }

    fun stageGateReason(checkedPaths: List<String>): String? =
        if (checkedPaths.isEmpty()) "Tick at least one changed file to stage — there is no add-all." else null

    fun branchSwitchConfirmText(name: String): String =
        "Switch to branch $name? Uncommitted changes block the switch; nothing is discarded."

    fun branchCreateConfirmText(name: String): String =
        "Create branch $name at the current HEAD? The current branch is unchanged."

    fun pushGateReason(
        state: ConflictState,
        status: String,
        aheadCount: Int,
        branch: String,
        networkTicked: Boolean,
        previewId: String,
    ): String? = when {
        hasConflicts(state) -> "Conflicted files block push."
        state.inProgress -> "A ${state.operation.ifBlank { "git" }} is in progress; push is blocked."
        previewId.isBlank() || status != "ready" -> "Preview the push first (fast-forward only, no force-push)."
        aheadCount <= 0 -> "Nothing to push."
        branch.isBlank() -> "No current branch."
        !networkTicked -> "Tick the push approval + network permission box for this push only."
        else -> null
    }

    fun statusSummary(
        branch: String,
        staged: List<String>,
        state: ConflictState,
        modified: List<String>,
        deleted: List<String>,
        untracked: List<String>,
        ahead: Int,
        behind: Int,
    ): String {
        val lines = mutableListOf<String>()
        lines.add("Branch: ${branch.ifBlank { "(detached)" }} | Ahead: $ahead | Behind: $behind")
        lines.add(
            "Staged: ${staged.size} | Modified: ${modified.size} | Deleted: ${deleted.size} | " +
                "Untracked: ${untracked.size} | Conflicted: ${state.conflicted.size}"
        )
        if (state.inProgress) lines.add("In progress: ${state.operation.ifBlank { "git" }}")
        val banner = conflictBanner(state)
        if (banner.isNotBlank()) lines.add(banner)
        return lines.joinToString("\n")
    }
}
