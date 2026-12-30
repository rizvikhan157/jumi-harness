package dev.jumi.voice.phonecontrol

import org.json.JSONObject

/**
 * Host adapter that gives each Coworker parallel lane agent its own hidden
 * display session through the seated [JumiPhoneSessions] path.
 *
 * Python (`jumi_runtime.hidden_sessions`) calls [openDisplay] once per lane
 * agent before any sub-task is dispatched and [closeDisplay] when the plan
 * has nothing left to run. A display is created only when the seated
 * fail-closed gate passes (accessibility service running, permissions not
 * revoked, typed plan present, capture consent granted); otherwise the
 * JSON reply carries the real failure reason and Python fails that plan
 * closed with no fallback to the main display or to another agent.
 */
class JumiHiddenDisplayProvider {

    fun openDisplay(agentId: String): String {
        val id = agentId.trim()
        if (id.isEmpty() || id.length > MAX_AGENT_ID_CHARS) {
            return reply(false, "missing_agent_id", -1, "")
        }
        val started = JumiPhoneSessions.execute(
            id, "session_start", emptyMap(), TYPED_PLAN_REASON,
        )
        if (!started.first) return reply(false, started.second, -1, id)
        val created = JumiPhoneSessions.execute(
            id,
            "agent_display_create",
            mapOf("width" to DISPLAY_WIDTH, "height" to DISPLAY_HEIGHT, "dpi" to DISPLAY_DPI),
            TYPED_PLAN_REASON,
        )
        if (!created.first) return reply(false, created.second, -1, id)
        val displayId = DISPLAY_ID_RE.find(created.second)?.groupValues?.get(1)?.toIntOrNull() ?: -1
        if (displayId < 0) return reply(false, "hidden_display_id_missing", -1, id)
        return reply(true, "ok", displayId, id)
    }

    fun closeDisplay(agentId: String): String {
        val id = agentId.trim()
        if (id.isEmpty()) return reply(false, "missing_agent_id", -1, "")
        val released = JumiPhoneSessions.execute(id, "agent_display_release", emptyMap(), "")
        return reply(released.first, released.second, -1, id)
    }

    private fun reply(ok: Boolean, reason: String, displayId: Int, sessionTag: String): String =
        JSONObject()
            .put("ok", ok)
            .put("reason", reason.take(64))
            .put("display_id", displayId)
            .put("session_tag", sessionTag)
            .toString()

    private companion object {
        const val MAX_AGENT_ID_CHARS = 96
        const val DISPLAY_WIDTH = "720"
        const val DISPLAY_HEIGHT = "1280"
        const val DISPLAY_DPI = "320"
        const val TYPED_PLAN_REASON = "coworker hidden display session"
        val DISPLAY_ID_RE = Regex("agent_display_created_id=(\\d+)")
    }
}
