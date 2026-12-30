package dev.jumi.voice.voiceentry

/**
 * Pure entry policy for the Coworker voice entry (tile / assistant / light PiP / app).
 *
 * Tile and PiP start the voice flow directly without the full app's first screen;
 * the assistant source uses the system voice session; the app source keeps the
 * existing foreground rule. A missing microphone permission, a blocked tile
 * start, an unsupported language or a missing offline pack fails closed with a
 * plain next step - no fake listening and no fake transcript.
 *
 * Mirrors `jumi_runtime/phone_control/voice_flow.py` (the Python bridge is
 * authoritative for runtime decisions; this copy keeps the tile/PiP surfaces
 * usable without a Python round trip). No Android imports, so this seat runs
 * on the JVM in CI.
 */
enum class VoiceEntrySource(val wire: String) {
    TILE("tile"),
    ASSISTANT("assistant"),
    PIP("pip"),
    APP("app");

    companion object {
        fun fromWire(value: String?): VoiceEntrySource? {
            val clean = value?.trim()?.lowercase() ?: return null
            return VoiceEntrySource.entries.firstOrNull { it.wire == clean }
        }
    }
}

data class VoiceEntryInput(
    val source: String,
    val recordAudioGranted: Boolean,
    val appInForeground: Boolean = false,
    val wakeServiceRunning: Boolean = false,
    val androidBackgroundMicAllowed: Boolean = false,
    val tileStartAllowed: Boolean = true,
    val packId: String = "bn",
    val packReady: Boolean = false,
)

data class VoiceEntryDecision(
    val allowed: Boolean,
    val startsVoiceFlow: Boolean,
    val startsMic: Boolean,
    val needsAppOpen: Boolean,
    val pipeline: String,
    val entryUi: String,
    val reason: String,
    val userExplanation: String,
)

object JumiVoiceEntryPolicy {

    /** Locked language scope: only these three pack ids are selectable. */
    val SUPPORTED_PACKS: List<String> = listOf("bn", "en", "hi")
    const val MAX_TRANSCRIPT_CHARS = 500
    const val ENTRY_UI_PIP = "JumiVoiceEntryActivity"

    private fun deny(reason: String, explanation: String) = VoiceEntryDecision(
        allowed = false,
        startsVoiceFlow = false,
        startsMic = false,
        needsAppOpen = false,
        pipeline = "none",
        entryUi = "",
        reason = reason,
        userExplanation = explanation,
    )

    fun decide(input: VoiceEntryInput): VoiceEntryDecision {
        val source = VoiceEntrySource.fromWire(input.source)
            ?: return deny("unknown_entry_source", "That voice entry is not supported.")
        if (!input.recordAudioGranted) {
            return deny(
                "record_audio_permission_missing",
                "Microphone permission is not granted. Allow the microphone for Jumi in Android Settings, then try again.",
            )
        }
        val pipeline: String = when (source) {
            VoiceEntrySource.TILE -> {
                if (!input.tileStartAllowed) {
                    return deny(
                        "tile_start_blocked",
                        "Android did not allow the tile to start the microphone. Open Jumi once, then tap the tile again.",
                    )
                }
                "tile_foreground_mic"
            }
            VoiceEntrySource.ASSISTANT -> "assistant_session"
            VoiceEntrySource.PIP -> "pip_foreground_mic"
            VoiceEntrySource.APP -> when {
                input.appInForeground -> "foreground_session"
                input.wakeServiceRunning && input.androidBackgroundMicAllowed ->
                    "existing_wake_foreground_service"
                else -> return deny(
                    "android_blocks_background_mic",
                    "Android blocks starting microphone capture silently from the background. Open Jumi or enable the foreground/wake service to start voice input.",
                )
            }
        }
        val packId = input.packId.trim().lowercase()
        if (packId !in SUPPORTED_PACKS) {
            return deny(
                "language_pack_not_allowed",
                "Only Bengali, English and Hindi voice packs are supported right now.",
            )
        }
        if (!input.packReady) {
            return deny(
                "asr_pack_unavailable",
                "The offline voice pack is not installed yet. Download the $packId pack in Jumi voice settings, then try again.",
            )
        }
        val ui = when (source) {
            VoiceEntrySource.TILE, VoiceEntrySource.PIP -> ENTRY_UI_PIP
            VoiceEntrySource.ASSISTANT -> "assistant_session"
            VoiceEntrySource.APP -> "MainActivity"
        }
        return VoiceEntryDecision(
            allowed = true,
            startsVoiceFlow = true,
            startsMic = true,
            needsAppOpen = source == VoiceEntrySource.APP,
            pipeline = pipeline,
            entryUi = ui,
            reason = "ok",
            userExplanation = "Listening offline...",
        )
    }

    /** Same transcript rule as `validate_transcript` on the Python side. */
    fun transcriptUsable(raw: String?): Boolean {
        if (raw == null) return false
        val clean = raw.trim().replace(Regex("\\s+"), " ")
        if (clean.isEmpty() || clean.length > MAX_TRANSCRIPT_CHARS) return false
        if (clean.any { it.code < 32 }) return false
        return clean.any { it.isLetterOrDigit() }
    }

    /** Honest short status label; "Done" requires a verified result. */
    fun statusLabel(status: String, verified: Boolean): String = when {
        status == "done" && verified -> "Done (verified)"
        status == "needs_confirmation" -> "Needs confirmation"
        status == "cancelled" -> "Cancelled"
        else -> "Not done"
    }
}
