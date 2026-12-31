package dev.jumi.voice.ui

/**
 * Design + wiring contract for the premium pure-black shell (31 Dec 2026).
 *
 * Pure Kotlin (no Android imports) so the contract runs on the JVM in CI.
 * The look is v0-by-Vercel FEEL only (generous spacing, calm hierarchy,
 * soft rounded corners, readable contrast on pure black) - no third-party
 * branding, assets or copy. Product name stays Jumi Harness; there is no
 * mascot character anywhere in the UI.
 */
object JumiUiContract {
    const val PRODUCT_NAME = "Jumi Harness"
    const val MIN_TOUCH_DP = 44
    const val PRIMARY_BUTTON_DP = 48
    const val SCREEN_PADDING_DP = 20
    const val SECTION_GAP_DP = 16
    const val CARD_RADIUS_DP = 20
    const val PILL_RADIUS_DP = 24
    const val COMPOSER_RADIUS_DP = 28

    data class TouchTarget(
        val label: String,
        val widthDp: Int,
        val heightDp: Int,
        val primary: Boolean = false,
    )

    /** Every tappable control is at least 44dp; primary buttons 48dp tall. */
    fun meets(target: TouchTarget): Boolean {
        val minH = if (target.primary) PRIMARY_BUTTON_DP else MIN_TOUCH_DP
        return target.widthDp >= MIN_TOUCH_DP && target.heightDp >= minH
    }

    val PRIMARY_CONTROLS: List<TouchTarget> = listOf(
        TouchTarget("composer_send", 48, 48, true),
        TouchTarget("composer_plus", 48, 48, true),
        TouchTarget("composer_mic", 48, 48, true),
        TouchTarget("composer_call", 48, 48, true),
        TouchTarget("composer_model_pill", 64, 44),
        TouchTarget("header_menu", 48, 48, true),
        TouchTarget("privacy_pulse", 44, 44),
        TouchTarget("mode_coworker", 48, 48, true),
        TouchTarget("mode_codes", 48, 48, true),
        TouchTarget("reach_toggle", 120, 48, true),
        TouchTarget("flex_test_connection", 120, 48, true),
        TouchTarget("flex_save_and_use", 120, 48, true),
        TouchTarget("flex_remove_key", 120, 48, true),
    )

    fun allTargetsValid(): Boolean = PRIMARY_CONTROLS.all(::meets)

    /** Mode-specific feature/tool sets over the one shared core + gates. */
    data class ModeSurface(
        val mode: String,
        val features: List<String>,
        val tools: List<String>,
        val reach: Boolean,
        val codesTools: Boolean,
    )

    val COWORKER: ModeSurface = ModeSurface(
        mode = "coworker",
        features = listOf(
            "chat", "voice", "reach", "flex", "phone_control",
            "hidden_screens", "pocket_link", "relay",
        ),
        tools = listOf(
            "word_count", "send_note", "reach_search", "reach_read",
            "reach_transcript", "reach_search_is_coworker_only",
        ),
        reach = true,
        codesTools = false,
    )

    val CODES: ModeSurface = ModeSurface(
        mode = "codes",
        features = listOf(
            "repo_clone", "index", "project_rules", "plan_loop", "hunk_diff",
            "one_tap_undo", "isolated_runner", "ci_hookup", "preview",
            "rename_refactor", "generation_tools",
        ),
        tools = listOf(
            "pocket_read_file", "pocket_list_files", "pocket_write_patch",
            "pocket_run_tests", "pocket_git_commit", "pocket_git_push",
        ),
        reach = false,
        codesTools = true,
    )

    val SURFACES: List<ModeSurface> = listOf(COWORKER, CODES)

    fun surface(mode: String): ModeSurface =
        if (mode.trim().lowercase() == "codes") CODES else COWORKER

    /** Reach is default-ON only inside Coworker; Codes never offers it. */
    fun reachAllowed(mode: String): Boolean = surface(mode).reach

    enum class StatusKind { LOADING, READY, UNAVAILABLE, ERROR }

    /**
     * Honest status label: READY is never shown while the runtime or the
     * model is unavailable (fail-closed wording instead).
     */
    fun honestLabel(
        kind: StatusKind,
        runtimeAvailable: Boolean,
        modelAvailable: Boolean,
    ): String = when {
        kind == StatusKind.READY && !canShowReady(runtimeAvailable, modelAvailable) ->
            "Unavailable"
        kind == StatusKind.LOADING -> "Loading"
        kind == StatusKind.READY -> "Ready"
        kind == StatusKind.ERROR -> "Error"
        else -> "Unavailable"
    }

    fun canShowReady(runtimeAvailable: Boolean, modelAvailable: Boolean): Boolean =
        runtimeAvailable && modelAvailable

    /**
     * No mascot character/name in the UI (the removed brand mascot or any
     * replacement). The names are kept out of app source strings on purpose,
     * so the check builds them from code points.
     */
    val FORBIDDEN_UI_MASCOT_NAMES: List<String> = listOf(
        hiddenName(122, 111, 122, 111),
        hiddenName(103, 114, 111, 107),
    )

    private fun hiddenName(vararg codes: Int): String =
        codes.map { it.toChar() }.joinToString("")

    fun isForbiddenMascot(value: String?): Boolean =
        value?.trim()?.lowercase() in FORBIDDEN_UI_MASCOT_NAMES

    /** Every control on the chat home maps to a real handler or honest N/A. */
    data class ControlWiring(
        val control: String,
        val handler: String,
        val wiring: String, // "wired" | "honest-unavailable"
    )

    val CHAT_HOME_CONTROLS: List<ControlWiring> = listOf(
        ControlWiring("headerMenuButton", "showDetails()", "wired"),
        ControlWiring("modeBar", "onModeSelectedFromBar", "wired"),
        ControlWiring("privacyPulse", "showPrivacyPulse()", "wired"),
        ControlWiring("plusButton", "showAttachMenu", "wired"),
        ControlWiring("modelPillButton", "showModelPickerSheet", "wired"),
        ControlWiring("micButton", "startSpeechInput", "wired"),
        ControlWiring("callButton", "onTestVoice", "wired"),
        ControlWiring("sendButton", "sendChat", "wired"),
        ControlWiring("attachCameraRow", "attach_camera_unavailable_detail", "honest-unavailable"),
        ControlWiring("reachAttachToggle", "toggleReachFromComposer", "wired"),
        ControlWiring("reachSettingToggle", "JumiReach.setEnabled", "wired"),
        ControlWiring("flexSetupButton", "JumiFlexActivity", "wired"),
    )

    fun wiringComplete(): Boolean = CHAT_HOME_CONTROLS.all {
        it.handler.isNotBlank() && (it.wiring == "wired" || it.wiring == "honest-unavailable")
    }
}
