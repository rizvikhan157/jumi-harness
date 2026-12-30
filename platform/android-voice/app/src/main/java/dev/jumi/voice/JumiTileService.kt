package dev.jumi.voice

import android.content.Intent
import android.graphics.drawable.Icon
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService
import android.util.Log

/**
 * Quick Settings tile: one tap starts the Coworker voice flow without opening
 * the app's main screen.
 *
 * Seat adapted from the SkydivePhone tile entry pattern
 * (`irrfanworldwide-rgb/SkydivePhone` `SkyDiveTileService.kt`, MIT, commit
 * `b1d008cfe2b9fb5a8c3c19f3a0c177bcf86f44ad`); the code here is Jumi's own,
 * with Jumi's permission gate and voice entry flow.
 *
 * It never starts the microphone itself: it asks [JumiVoiceEntry], which
 * either asks the platform for a voice session (when Jumi is the active
 * assistant) or launches the light PiP-capable entry activity directly. The
 * microphone permission check and pack check happen in that entry path; a
 * denial stops with an honest status and no listening.
 */
class JumiTileService : TileService() {

    override fun onStartListening() {
        super.onStartListening()
        updateTile()
    }

    override fun onClick() {
        super.onClick()
        val started = JumiVoiceEntry.requestFromTile(this)
        Log.i(TAG, "tile click started=$started")
        JumiTranscriptLog.record("tile", if (started) "voice_entry_requested" else "voice_entry_denied")
        updateTile()
    }

    private fun updateTile() {
        try {
            val tile: Tile = qsTile ?: return
            tile.label = getString(R.string.voice_tile_label)
            tile.contentDescription = getString(R.string.voice_tile_label)
            val hasMic = JumiVoiceEntry.hasMicrophonePermission(this)
            // Active only means "ready to start the voice flow"; the flow
            // itself still validates permission and the offline pack.
            tile.state = if (hasMic) Tile.STATE_INACTIVE else Tile.STATE_UNAVAILABLE
            try {
                tile.icon = Icon.createWithResource(this, R.drawable.ic_tile_voice)
            } catch (_: Throwable) {
            }
            tile.updateTile()
        } catch (t: Throwable) {
            Log.w(TAG, "tile update failed", t)
        }
    }

    private companion object {
        private const val TAG = "JumiTileService"
    }
}
