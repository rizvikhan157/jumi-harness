package dev.jumi.voice

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.util.Log
import androidx.core.content.ContextCompat

/**
 * Coworker voice entry without opening the app's main screen.
 *
 * Two entry surfaces reach the same voice flow (mic -> offline ASR ->
 * transcript -> existing plan -> permission gate -> Ask & Act confirm ->
 * execute -> verify -> honest status):
 *
 *  - [JumiTileService] (Quick Settings tile) calls [requestFromTile].
 *  - The light PiP-capable [JumiVoiceEntryActivity] can be launched directly.
 *
 * When Jumi is the active assistant, [requestFromTile] asks the platform for a
 * voice session first (`JumiVoiceInteractionService.requestSession`), which
 * shows the system voice session without the app UI. Otherwise it launches the
 * light entry activity directly - never the launcher screen first.
 */
object JumiVoiceEntry {

    const val ACTION_VOICE_ENTRY = "dev.jumi.voice.action.VOICE_ENTRY"
    const val EXTRA_SOURCE = "entry_source"
    const val SOURCE_TILE = "tile"
    const val SOURCE_PIP = "pip"

    private const val TAG = "JumiVoiceEntry"

    fun hasMicrophonePermission(context: Context): Boolean =
        ContextCompat.checkSelfPermission(
            context, Manifest.permission.RECORD_AUDIO,
        ) == PackageManager.PERMISSION_GRANTED

    /** Tile click entry: assistant session when active, else light PiP entry. */
    fun requestFromTile(context: Context): Boolean {
        if (JumiVoiceInteractionService.requestSession()) {
            JumiTranscriptLog.record("tile", "assistant_session_requested")
            return true
        }
        return launchLightEntry(context, SOURCE_TILE)
    }

    /** Starts the light PiP-capable voice entry activity (no main screen). */
    fun launchLightEntry(context: Context, source: String): Boolean {
        val intent = Intent(context, JumiVoiceEntryActivity::class.java).apply {
            action = ACTION_VOICE_ENTRY
            putExtra(EXTRA_SOURCE, source)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        }
        return try {
            context.startActivity(intent)
            true
        } catch (t: Throwable) {
            Log.e(TAG, "voice entry launch failed", t)
            JumiTranscriptLog.error("voice_entry_launch_failed: ${t.javaClass.simpleName}")
            false
        }
    }
}
