package dev.jumi.voice

import android.content.Context

/**
 * Jumi Reach settings bridge (30 Dec 2026).
 *
 * Reach is DEFAULT-ON inside Coworker: no install step, no manual enable, no
 * marketplace add. This is the single user toggle (default ON); turning it
 * off persists in [JumiPrefs] and tells the Python Reach service, which then
 * registers no tools and refuses every channel call with
 * `reach_disabled_by_user`. Login-using channels only ever read the phone's
 * own logged-in session; no password or cookie is stored or sent here.
 */
object JumiReach {
    const val DEFAULT_ENABLED = true

    fun isEnabled(context: Context): Boolean = JumiPrefs(context).reachEnabled

    fun setEnabled(context: Context, enabled: Boolean): Boolean {
        var actual = enabled
        try {
            val transport = ChaquopyVoiceTransport().takeIf { it.isReady() }
            if (transport != null) {
                val map = transport.reachSetEnabled(enabled)
                // The toggle shows what the runtime actually accepted.
                if (map["ok"] == "true") actual = map["reach_enabled"] == "true"
            }
        } catch (t: Throwable) {
            actual = enabled
        }
        JumiPrefs(context).reachEnabled = actual
        return actual
    }

    /**
     * Push the persisted toggle to the runtime whenever the host resumes or
     * the Python runtime becomes available, so the setting can never drift
     * (OFF stays OFF across restarts and runtime reloads).
     */
    fun syncRuntime(context: Context) {
        try {
            val transport = ChaquopyVoiceTransport().takeIf { it.isReady() } ?: return
            transport.reachSetEnabled(isEnabled(context))
        } catch (t: Throwable) {
            // Runtime absent: the persisted pref is applied on the next sync.
        }
    }

    fun status(context: Context): Map<String, String> {
        return try {
            ChaquopyVoiceTransport().takeIf { it.isReady() }?.reachStatus()
                ?: mapOf(
                    "ok" to "false",
                    "reach_enabled" to if (isEnabled(context)) "true" else "false",
                )
        } catch (t: Throwable) {
            mapOf(
                "ok" to "false",
                "reach_enabled" to if (isEnabled(context)) "true" else "false",
            )
        }
    }
}
