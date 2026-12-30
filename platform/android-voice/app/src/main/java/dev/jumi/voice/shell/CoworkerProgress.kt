package dev.jumi.voice.shell

/**
 * Plain-word wording for the Coworker auto multi-agent surface.
 *
 * Every string maps an actual runtime token (strategy / state / fixed
 * reason) to honest plain words. Nothing here invents a ready state or
 * a success: unknown reasons read "did not finish". Mirrors
 * jumi_runtime/coworker_auto.py so Python and Kotlin agree.
 */
object CoworkerProgress {
    const val STRATEGY_SINGLE = "single"
    const val STRATEGY_SEQUENTIAL = "sequential"
    const val STRATEGY_PARALLEL = "parallel"
    const val REASON_SINGLE_AGENT = "single_agent"

    /** True only when the system chose more than the single-agent path. */
    fun usesTeam(strategy: String): Boolean =
        strategy == STRATEGY_PARALLEL || strategy == STRATEGY_SEQUENTIAL

    fun strategyWord(strategy: String): String = when (strategy) {
        STRATEGY_PARALLEL -> "in parallel"
        STRATEGY_SEQUENTIAL -> "one step at a time"
        else -> "single agent"
    }

    fun headline(strategy: String, agentCount: Int): String {
        val agents = if (agentCount < 1) 1 else agentCount
        val noun = if (agents == 1) "agent" else "agents"
        return "$agents $noun, ${strategyWord(strategy)}"
    }

    fun agentsWorkingLabel(working: Int): String = when {
        working <= 0 -> "No agent working"
        working == 1 -> "1 agent working"
        else -> "$working agents working"
    }

    /** Finished only when nothing is queued, running or paused. */
    fun isFinished(queued: Int, running: Int, paused: Int): Boolean =
        queued <= 0 && running <= 0 && paused <= 0

    fun pauseLabel(queued: Int, running: Int): String =
        if (queued + running <= 0) "Nothing to pause" else "Pause"

    fun resumeLabel(paused: Int): String =
        if (paused <= 0) "Nothing to resume" else "Resume"

    fun stopLabel(): String = "Stop"

    /** Fixed failure token -> plain words (never claims success). */
    fun plainReason(reason: String): String = when (reason) {
        "ok" -> "done"
        "executor_needs_confirmation", "needs_confirmation", "confirmation_required" ->
            "needs your approval"
        "executor_blocked", "executor_denied", "gateway_denied", "gateway_error", "no_gateway" ->
            "blocked by permission"
        "specialist_disabled" -> "agent turned off"
        "specialist_revoked" -> "agent revoked"
        "agent_not_found", "task_not_assigned" -> "no agent available"
        "concurrency_limit" -> "waiting for a free agent"
        "agent_budget_exhausted", "iteration_budget_exhausted" ->
            "agent step limit reached"
        "tool_unmapped", "executor_unavailable" ->
            "not available on this device"
        "executor_partial" -> "partly done"
        "executor_timeout" -> "timed out"
        "out_of_scope_resource", "out_of_scope_capability",
        "out_of_scope_memory_scope", "out_of_scope_project",
        "scope_invalid", "scope_error" -> "outside the agent's allowed scope"
        "paused" -> "paused"
        "cancelled" -> "stopped"
        "hidden_display_unavailable" -> "hidden screen unavailable"
        "hidden_display_limit_reached" -> "no free hidden screen"
        "hidden_display_conflict" -> "hidden screen conflict"
        "hidden_display_closed" -> "hidden screen closed"
        "parallel_cap_exceeded" -> "too many independent parts for hidden screens"
        else -> "did not finish"
    }
}
