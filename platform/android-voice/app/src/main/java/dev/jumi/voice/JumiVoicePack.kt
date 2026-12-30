package dev.jumi.voice

import android.content.Context
import android.content.res.Configuration
import android.util.Log
import dev.jumi.voice.tinyasr.TinyAsrNative
import java.util.Locale

/**
 * Auto-managed TinyASR voice pack for the tile / assistant / PiP voice entry
 * (30 Dec 2026): no manual download page, no download button, no pack in the
 * APK.
 *
 * Every entry asks Python's `voice_pack_auto_ensure` (the seated
 * TinyAsrPackStore: pinned upstream URLs only, exact size + SHA-256 verify,
 * peak-storage check, exactly one active pack, persisted job + bounded
 * backoff). Already ready -> no download. Missing pack -> the one needed pack
 * is fetched in the background for the selected language or device locale
 * (bn/en/hi; otherwise bn). Network consent is taken once at first-entry
 * setup (after the microphone permission is granted); it is persisted by
 * Python, never asked per download.
 *
 * Until `State.ready` is true the surfaces show "voice ready hocche..." and
 * NEVER start the microphone or show a fake transcript.
 */
object JumiVoicePack {

    data class State(
        val ready: Boolean = false,
        val status: String = "unavailable",
        val reason: String = "",
        val packId: String = "",
        val userStatus: String = "",
        val nextRetryIn: Int = 0,
        val fetched: Boolean = false,
    )

    private const val TAG = "JumiVoicePack"
    private const val DEFAULT_RETRY_SECONDS = 30
    private const val MAX_RETRY_WAIT_SECONDS = 45

    fun deviceLocale(context: Context): String {
        return try {
            val cfg: Configuration = context.resources.configuration
            val locale: Locale = if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.N) {
                cfg.locales[0] ?: Locale.getDefault()
            } else {
                @Suppress("DEPRECATION")
                cfg.locale ?: Locale.getDefault()
            }
            locale.toLanguageTag().ifBlank { locale.language }
        } catch (t: Throwable) {
            Locale.getDefault().language
        }
    }

    private fun transport(context: Context): ChaquopyVoiceTransport? {
        return try {
            JumiRuntime.install(context) as? ChaquopyVoiceTransport
        } catch (t: Throwable) {
            Log.w(TAG, "runtime unavailable", t)
            null
        }
    }

    /** One auto-pack call. Never throws; failure returns an honest non-ready state. */
    fun ensure(context: Context, language: String, firstEntryConsent: Boolean): State {
        val t = transport(context)
            ?: return State(false, "unavailable", "runtime_unavailable", "", "Voice pack setup is unavailable on this build.")
        val nativeLoaded = try {
            TinyAsrNative.ensureLoaded()
        } catch (_: Throwable) {
            false
        }
        val map = t.voicePackEnsure(
            language, deviceLocale(context), firstEntryConsent, nativeLoaded,
        )
        if (map.isEmpty()) {
            return State(false, "unavailable", "runtime_unavailable", "", "Voice pack setup is unavailable on this build.")
        }
        fun str(key: String): String = map[key]?.toString().orEmpty()
        fun bool(key: String): Boolean = map[key]?.toString().equals("true", ignoreCase = true)
        return State(
            ready = bool("ready"),
            status = str("status").ifBlank { "unknown" },
            reason = str("reason"),
            packId = str("pack_id"),
            userStatus = str("user_status"),
            nextRetryIn = map["next_retry_in"]?.toString()?.toIntOrNull() ?: 0,
            fetched = bool("fetched"),
        )
    }

    /**
     * Bounded auto-retry: only offline/failed states retry (with the
     * backoff wait Python scheduled); storage block / missing library /
     * consent stop immediately with the honest status.
     */
    fun ensureWithRetry(
        context: Context,
        language: String,
        firstEntryConsent: Boolean,
        isActive: () -> Boolean,
        onProgress: (State) -> Unit = {},
        maxAttempts: Int = 3,
        sleepFn: (Long) -> Unit = { Thread.sleep(it) },
    ): State {
        var state = ensure(context, language, firstEntryConsent)
        var attempt = 1
        while (attempt < maxAttempts && isActive() && state.status in setOf("offline", "failed")) {
            onProgress(state)
            val waitSeconds = (if (state.nextRetryIn > 0) state.nextRetryIn else DEFAULT_RETRY_SECONDS)
                .coerceAtMost(MAX_RETRY_WAIT_SECONDS)
            try {
                sleepFn(waitSeconds * 1000L)
            } catch (_: Throwable) {
                break
            }
            if (!isActive()) break
            state = ensure(context, language, false)
            attempt++
        }
        return state
    }
}
