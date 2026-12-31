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
        JumiPrefs(context).reachEnabled = enabled
        return try {
            val transport = ChaquopyVoiceTransport().takeIf { it.isReady() }
                ?: return enabled
            val map = transport.reachSetEnabled(enabled)
            if (map["ok"] == "true") map["reach_enabled"] == "true" else enabled
        } catch (t: Throwable) {
            enabled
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
