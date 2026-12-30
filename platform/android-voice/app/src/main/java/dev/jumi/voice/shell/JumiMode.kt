package dev.jumi.voice.shell

/**
 * Coworker | Codes shell modes: two modes side by side in one app with
 * one shared core underneath and a separate permission / execution
 * boundary per mode.
 *
 * Pattern-only Jumi code: the segmented-control shape was read from the
 * Material 3 SegmentedButton / MaterialButtonToggleGroup pattern and
 * the owner's Chat|Work reference layout, then re-implemented in Jumi's
 * own pure-Kotlin model and framework views. No upstream code is
 * copied (see docs/OPEN_SOURCE_REUSE_AUDIT.md).
 */
enum class JumiMode(val id: String, val label: String) {
    COWORKER("coworker", "Coworker"),
    CODES("codes", "Codes");

    companion object {
        /** Coworker is selected on first launch. */
        val DEFAULT: JumiMode = COWORKER

        /** Left-to-right order of the segmented pill. */
        val ORDERED: List<JumiMode> = listOf(COWORKER, CODES)

        fun fromId(raw: String?): JumiMode {
            val wanted = raw?.trim()?.lowercase() ?: return DEFAULT
            for (mode in values()) {
                if (mode.id == wanted) return mode
            }
            return DEFAULT
        }

        fun other(mode: JumiMode): JumiMode =
            if (mode == COWORKER) CODES else COWORKER
    }
}

/** Pure rules shared by the shell views, the seat tests and the docs. */
object JumiShell {
    const val PREFS_NAME = "jumi_shell"
    const val KEY_MODE = "mode"

    /** Segment-switch micro-transition window (150-250ms). */
    const val TRANSITION_MS = 180L
    const val TOUCH_TARGET_DP = 48
    const val PILL_RADIUS_DP = 24
    const val SELECTED_RADIUS_DP = 20
    const val SELECTED_INSET_DP = 4

    /** First launch (no saved value) always lands on Coworker. */
    fun savedMode(raw: String?): JumiMode = JumiMode.fromId(raw)

    fun rememberedValue(mode: JumiMode): String = mode.id

    /** Reduced motion turns the switch transition off entirely. */
    fun transitionMs(reducedMotion: Boolean): Long =
        if (reducedMotion) 0L else TRANSITION_MS

    /** The last choice is remembered per device: Codes reopens Codes. */
    fun launchCodesOnStart(mode: JumiMode): Boolean = mode == JumiMode.CODES

    /** A tap on the already-selected segment is a no-op. */
    fun changesMode(current: JumiMode, tapped: JumiMode): Boolean = current != tapped

    fun segmentDescription(mode: JumiMode, selected: Boolean): String =
        mode.label + " tab, " + if (selected) "selected" else "not selected"

    fun modeDescription(mode: JumiMode): String = when (mode) {
        JumiMode.COWORKER ->
            "Coworker mode: personal tasks with live agent progress"
        JumiMode.CODES ->
            "Codes mode: coding projects in the pocket runtime"
    }
}

/**
 * Pure two-mode state: switching only changes which surface is active.
 * Neither mode's task surface is touched, cancelled or duplicated.
 */
class JumiModeState(initial: JumiMode = JumiMode.DEFAULT) {
    var mode: JumiMode = initial
        private set

    private val activations = mutableMapOf(
        JumiMode.COWORKER to 0,
        JumiMode.CODES to 0,
    )

    /** Returns true when the mode actually changed. */
    fun select(next: JumiMode): Boolean {
        if (next == mode) return false
        mode = next
        return true
    }

    fun activate(next: JumiMode) {
        activations[next] = (activations[next] ?: 0) + 1
    }

    fun activationCount(mode: JumiMode): Int = activations[mode] ?: 0
}

/**
 * One mode's own task surface. Both surfaces live side by side under
 * the one shell; switching the pill never touches the other surface.
 */
class JumiModeSurface(val mode: JumiMode) {
    var activeTask: String = ""
        private set
    var running: Boolean = false
        private set
    var finished: Int = 0
        private set

    fun start(task: String): Boolean {
        if (running || task.isBlank()) return false
        activeTask = task
        running = true
        return true
    }

    fun finish(): Boolean {
        if (!running) return false
        running = false
        activeTask = ""
        finished += 1
        return true
    }
}
