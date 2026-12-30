package dev.jumi.voice.pocketruntime

/**
 * Off-device rules for Codes completion notifications (gap #4) and the bounded
 * plan preview / round budget text (gap #5).
 *
 * Pattern-only Jumi code: no upstream notification code is copied. The Activity
 * posts through the already-bundled AndroidX Core library
 * (`androidx.core.app.NotificationCompat` / `NotificationManagerCompat`, which
 * ships with `androidx.core:core-ktx`), and every decision below — one notice
 * per resting point, plain-words text, permission/foreground suppression,
 * stable id so a repost replaces instead of duplicating — is Jumi's own.
 *
 * Pure JVM: no Android imports, so this is pinned by the off-device seat test.
 */
object PocketCompletion {
    const val CHANNEL_ID = "pocket_codes_completion"
    const val CHANNEL_NAME = "Coding task results"
    const val CHANNEL_DESCRIPTION =
        "One notice when a Pocket coding task finishes: done, failed, or needs your approval."

    const val EXTRA_OPEN_TASK_ID = "pocket_open_task_id"
    const val EXTRA_OPEN_WORKSPACE_ID = "pocket_open_workspace_id"
    const val EXTRA_OPEN_NOTICE_ID = "pocket_open_notice_id"

    const val VIA_POSTED = "posted"
    const val VIA_FOREGROUND = "foreground_result"
    const val VIA_PERMISSION = "permission_denied"
    const val VIA_DISABLED = "disabled"

    const val DECISION_POST = "post"
    const val DECISION_FOREGROUND = "suppressed_foreground"
    const val DECISION_PERMISSION = "suppressed_permission"
    const val DECISION_DISABLED = "suppressed_disabled"

    const val PERMISSION_UNKNOWN = "unknown"
    const val PERMISSION_GRANTED = "granted"
    const val PERMISSION_DENIED = "denied"
    const val PERMISSION_PERMANENT = "permanently_denied"
    const val PERMISSION_NOT_REQUIRED = "not_required"

    data class Notice(
        val notificationId: String,
        val taskId: String,
        val workspaceId: String,
        val outcome: String,
        val title: String,
        val body: String,
        val round: Int,
        val roundLimit: Int,
    )

    /** Plain-words result used by the notification and in-app state lines. */
    fun resultWords(outcome: String): String = when (outcome) {
        "done" -> "done"
        "failed" -> "failed"
        "needs_approval" -> "needs your approval"
        else -> "updated"
    }

    /** Stable non-negative id: the same notice reposts in place, never duplicates. */
    fun notificationIdFor(notificationId: String): Int {
        var hash = 0x811c9dc5.toInt()
        for (ch in notificationId) {
            hash = hash xor ch.code
            hash *= 16777619
        }
        return hash and 0x7fffffff
    }

    fun notificationTag(notificationId: String): String = "pocket_codes_$notificationId"

    /** Notification text must stay one plain line: never diffs, code or secrets. */
    fun isPlainText(text: String): Boolean =
        text.isNotBlank() && !text.contains('\n') && !text.contains('\r') && text.length <= 200

    fun bodyLooksLikeCode(body: String): Boolean =
        body.contains("```") || body.contains("diff --git") || body.contains("@@ -")

    /**
     * Decide what happens to one pending notice. The foreground result wins, then
     * the stored on/off choice, then the real system permission: nothing is ever
     * posted without permission, and never twice for a result already on screen.
     */
    fun deliveryDecision(
        foregroundShowingTask: Boolean,
        notificationEnabled: Boolean,
        permissionGranted: Boolean,
    ): String = when {
        foregroundShowingTask -> DECISION_FOREGROUND
        !notificationEnabled -> DECISION_DISABLED
        !permissionGranted -> DECISION_PERMISSION
        else -> DECISION_POST
    }

    fun markViaFor(decision: String): String = when (decision) {
        DECISION_FOREGROUND -> VIA_FOREGROUND
        DECISION_PERMISSION -> VIA_PERMISSION
        DECISION_DISABLED -> VIA_DISABLED
        else -> VIA_POSTED
    }

    /**
     * Android 13+ POST_NOTIFICATIONS state. Before 13 the permission is not
     * required; a denial after an earlier ask with no rationale available is
     * permanently denied (only the system Settings screen can change it).
     */
    fun permissionState(
        apiLevel: Int,
        granted: Boolean,
        askedBefore: Boolean,
        shouldShowRationale: Boolean,
    ): String = when {
        apiLevel < 33 -> PERMISSION_NOT_REQUIRED
        granted -> PERMISSION_GRANTED
        askedBefore && !shouldShowRationale -> PERMISSION_PERMANENT
        else -> PERMISSION_DENIED
    }

    fun permissionLine(state: String, notificationsEnabled: Boolean): String = when (state) {
        PERMISSION_NOT_REQUIRED ->
            if (notificationsEnabled) "Notifications: on" else "Notifications: off in system settings — nothing will be posted."
        PERMISSION_GRANTED ->
            if (notificationsEnabled) "Notifications: ready" else "Notifications: blocked in system settings — nothing will be posted."
        PERMISSION_DENIED ->
            "Notifications: not allowed yet — tap Allow notifications to turn them on."
        PERMISSION_PERMANENT ->
            "Notifications: turned off for Jumi in system settings. Open notification settings and allow Jumi to get task results."
        else -> "Notifications: checking..."
    }

    fun permissionButtonLabel(state: String): String =
        if (state == PERMISSION_PERMANENT || state == PERMISSION_GRANTED) {
            "Open notification settings"
        } else {
            "Allow notifications"
        }

    fun needsSettingsForPermission(state: String): Boolean =
        state == PERMISSION_PERMANENT || state == PERMISSION_GRANTED

    fun toggleLabel(realEnabled: Boolean): String =
        if (realEnabled) {
            "Notify when a coding task finishes (done / failed / needs approval)"
        } else {
            "Notifications are off for Jumi — nothing will be posted"
        }

    /** Honest in-app line when a completion was recorded but not posted. */
    fun suppressedLine(outcome: String, via: String): String = when (via) {
        VIA_PERMISSION ->
            "Task ${resultWords(outcome)} — notification not shown because notification permission is off."
        VIA_DISABLED ->
            "Task ${resultWords(outcome)} — notification not shown because notifications are switched off here."
        VIA_FOREGROUND ->
            "Task ${resultWords(outcome)} — shown here, so no notification was posted."
        else -> ""
    }

    /** Round counter text, e.g. "Round 2 of 3"; empty when unknown. */
    fun roundLabel(round: Int, limit: Int): String =
        if (round <= 0 || limit <= 0) "" else "Round ${round.coerceAtMost(limit)} of $limit"

    fun planHeader(goal: String): String = if (goal.isBlank()) "Plan" else "Plan: $goal"

    fun planApproveNote(): String =
        "Approve starts generation only. Nothing is applied until you review and approve each hunk."

    fun testLine(label: String, oneLine: String): String {
        val head = label.ifBlank { "Tests" }
        val detail = oneLine.ifBlank { "no detail" }
        return "$head — $detail"
    }

    fun noticeFromMap(map: Map<String, Any?>): Notice? {
        val id = map["notification_id"]?.toString().orEmpty()
        if (id.isBlank()) return null
        return Notice(
            notificationId = id,
            taskId = map["task_id"]?.toString().orEmpty(),
            workspaceId = map["workspace_id"]?.toString().orEmpty(),
            outcome = map["outcome"]?.toString().orEmpty(),
            title = map["title"]?.toString().orEmpty(),
            body = map["body"]?.toString().orEmpty(),
            round = map["round"]?.toString()?.toIntOrNull() ?: 0,
            roundLimit = map["round_limit"]?.toString()?.toIntOrNull() ?: 0,
        )
    }
}
