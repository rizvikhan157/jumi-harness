package dev.jumi.voice.tinyasr

/**
 * Pure-Kotlin state for the seated TinyASR native engine (no Android imports).
 *
 * Provider labelling rule: [TinyAsrState.label] says `tinyasr` ONLY when the
 * TinyASR engine actually decoded (status READY). Any unavailability/error
 * reports `jumi_asr_fallback`, so the existing JumiAsr engine is never
 * relabelled as TinyASR.
 */
enum class TinyAsrStatus { NOT_LOADED, READY, UNAVAILABLE, ERROR }

data class TinyAsrState(
    val status: TinyAsrStatus = TinyAsrStatus.NOT_LOADED,
    val provider: String = "none",
    val reason: String = "",
    val packId: String = "",
    val lang: String = "",
    val langs: String = "",
    val wrapperApi: Int = 0,
) {
    val ready: Boolean get() = status == TinyAsrStatus.READY

    /** Honest provider label for logs / transcripts / tests. */
    val label: String
        get() = when (status) {
            TinyAsrStatus.READY -> TinyAsrStateMachine.PROVIDER
            TinyAsrStatus.NOT_LOADED -> "none"
            else -> TinyAsrStateMachine.FALLBACK_PROVIDER
        }
}

object TinyAsrStateMachine {
    const val PROVIDER = "tinyasr"
    const val FALLBACK_PROVIDER = "jumi_asr_fallback"
    const val PACKS: List<String> = listOf("bn", "en", "hi")

    fun notLoaded(): TinyAsrState = TinyAsrState()

    fun afterInitSuccess(
        packId: String,
        lang: String,
        langs: String,
        wrapperApi: Int,
    ): TinyAsrState = TinyAsrState(
        status = TinyAsrStatus.READY,
        provider = PROVIDER,
        reason = "ok",
        packId = packId,
        lang = lang,
        langs = langs,
        wrapperApi = wrapperApi,
    )

    fun afterInitFailure(reason: String): TinyAsrState = TinyAsrState(
        status = TinyAsrStatus.UNAVAILABLE,
        provider = FALLBACK_PROVIDER,
        reason = reason.ifBlank { "tinyasr_unavailable" },
    )

    fun afterDecodeSuccess(state: TinyAsrState, text: String?): TinyAsrState = when {
        !state.ready -> state
        text.isNullOrBlank() -> afterDecodeFailure(state, "empty_transcript")
        else -> state.copy(status = TinyAsrStatus.READY, provider = PROVIDER, reason = "ok")
    }

    fun afterDecodeFailure(state: TinyAsrState, reason: String): TinyAsrState =
        state.copy(
            status = TinyAsrStatus.ERROR,
            provider = FALLBACK_PROVIDER,
            reason = reason.ifBlank { "tinyasr_decode_failed" },
        )

    fun afterRelease(): TinyAsrState = notLoaded()
}
