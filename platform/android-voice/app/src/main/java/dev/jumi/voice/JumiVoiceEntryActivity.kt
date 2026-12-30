package dev.jumi.voice

import android.app.PictureInPictureParams
import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Build
import android.os.Bundle
import android.util.Log
import android.util.Rational
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import dev.jumi.voice.tinyasr.TinyAsrEngine
import java.util.Locale
import kotlin.concurrent.thread

/**
 * Light entry surface for the Coworker voice flow: a small PiP-capable activity
 * that goes straight to the microphone, offline ASR, the existing plan bridge
 * and the Ask & Act confirm buttons - without opening the main app screen.
 *
 * Entry: the Quick Settings tile ([JumiTileService] -> [JumiVoiceEntry])
 * launches this activity directly; a PiP-capable launcher can start it too.
 *
 * Security contract (unchanged from the assistant session):
 *  - spoken text is untrusted input and goes through the same
 *    [JumiCoreBridge.handle] seam (existing plan -> permission gate ->
 *    execute -> verify);
 *  - the microphone is claimed through [MicGate] and released in `finally`;
 *  - a missing microphone permission stops with an honest message and no
 *    listening at all; a missing offline model is reported by [JumiAsr]
 *    rather than faked;
 *  - confirmation is only possible through the fresh on-screen buttons,
 *    never by voice;
 *  - raw audio stays in a short-lived in-memory buffer and is zeroed after
 *    transcription; no transcript is persisted by this activity.
 */
class JumiVoiceEntryActivity : AppCompatActivity() {

    private lateinit var asr: JumiAsr
    private lateinit var tts: JumiTts
    private lateinit var prefs: JumiPrefs
    private lateinit var coreBridge: JumiCoreBridge
    private val appContext: Context get() = applicationContext

    private var statusView: TextView? = null
    private var confirmRow: LinearLayout? = null
    private var approveButton: Button? = null
    private var declineButton: Button? = null

    @Volatile private var pendingToken: String? = null
    @Volatile private var capturing = false
    @Volatile private var pipRequested = false
    @Volatile private var startingEntryPack = true
    private var record: AudioRecord? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = JumiPrefs(this)
        asr = JumiAsr(this)
        tts = JumiTts.get(this)
        coreBridge = JumiCoreBridge(this)
        coreBridge.attach(JumiRuntime.install(this))
        buildUi()

        val source = intent?.getStringExtra(JumiVoiceEntry.EXTRA_SOURCE) ?: JumiVoiceEntry.SOURCE_PIP
        JumiTranscriptLog.record("voice_entry", "created source=$source")

        if (!JumiVoiceEntry.hasMicrophonePermission(this)) {
            JumiStateHolder.set(JumiState.UNAVAILABLE)
            JumiTranscriptLog.error("voice_entry_no_mic_permission")
            showStatus(getString(R.string.voice_entry_no_mic))
            return
        }
        // Auto voice pack: show "voice ready hocche..." and fetch the one
        // needed pack in the background when missing. The mic is NOT started
        // (and no transcript is shown) until pack + VAD + native .so verify.
        JumiStateHolder.set(JumiState.SETTING_UP)
        showStatus(getString(R.string.voice_preparing))
        prepareVoicePackAndCapture()
    }

    /** Auto-triggers the one needed TinyASR pack, then starts the mic only on ready. */
    private fun prepareVoicePackAndCapture() {
        val language = prefs.responseLanguage
        thread(name = "jumi-entry-pack") {
            val state = JumiVoicePack.ensureWithRetry(
                context = appContext,
                language = language,
                firstEntryConsent = true,
                isActive = { !isFinishing && !isDestroyed && startingEntryPack },
                onProgress = { st ->
                    if (st.status == "blocked_storage") {
                        showStatus(getString(R.string.voice_pack_no_storage))
                    } else {
                        showStatus(getString(R.string.voice_preparing))
                    }
                },
            )
            if (!startingEntryPack) return@thread
            startingEntryPack = false
            if (state.ready) {
                JumiStateHolder.set(JumiState.LISTENING)
                showStatus("Listening...")
                startCapture()
            } else {
                JumiStateHolder.set(JumiState.UNAVAILABLE)
                JumiTranscriptLog.record("voice_entry", "pack_state=${state.status} reason=${state.reason}")
                val msg = when {
                    state.status == "blocked_storage" -> getString(R.string.voice_pack_no_storage)
                    state.userStatus.isNotBlank() -> state.userStatus
                    else -> getString(R.string.voice_pack_unavailable)
                }
                showStatus(msg)
            }
        }
    }

    override fun onResume() {
        super.onResume()
        if (!pipRequested) {
            pipRequested = true
            enterPipSafely()
        }
    }

    private fun buildUi() {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(32, 32, 32, 32)
        }
        statusView = TextView(this).apply {
            textSize = 16f
            gravity = Gravity.CENTER
        }
        root.addView(statusView)
        confirmRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            visibility = View.GONE
        }
        approveButton = Button(this).apply {
            text = getString(R.string.voice_entry_confirm)
            setOnClickListener { approvePending() }
        }
        declineButton = Button(this).apply {
            text = getString(R.string.voice_entry_cancel)
            setOnClickListener { declinePending() }
        }
        confirmRow?.addView(approveButton)
        confirmRow?.addView(declineButton)
        root.addView(confirmRow)
        setContentView(root)
    }

    private fun enterPipSafely() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        try {
            val params = PictureInPictureParams.Builder()
                .setAspectRatio(Rational(16, 9))
                .build()
            val entered = enterPictureInPictureMode(params)
            Log.i(TAG, "pip entered=$entered")
        } catch (t: Throwable) {
            // A device without PiP support keeps the small activity on screen.
            Log.w(TAG, "pip unavailable", t)
        }
    }

    private fun showStatus(text: String) {
        runOnUiThread {
            try {
                statusView?.text = text
            } catch (_: Throwable) {
            }
        }
    }

    private fun showConfirmButtons(visible: Boolean) {
        runOnUiThread {
            try {
                confirmRow?.visibility = if (visible) View.VISIBLE else View.GONE
            } catch (_: Throwable) {
            }
        }
    }

    private fun startCapture() {
        if (capturing) return
        capturing = true
        thread(name = "jumi-entry-capture") {
            var rec: AudioRecord? = null
            var holdsGate = false
            try {
                if (!MicGate.awaitFree(MIC_WAIT_MS)) {
                    fail(getString(R.string.voice_entry_mic_busy))
                    return@thread
                }
                MicGate.acquire(MicGate.OWNER_SESSION)
                holdsGate = true

                val minBuf = AudioRecord.getMinBufferSize(SR, CHANNEL, ENCODING)
                if (minBuf <= 0) {
                    fail(getString(R.string.voice_entry_no_mic))
                    return@thread
                }
                rec = AudioRecord(
                    MediaRecorder.AudioSource.VOICE_RECOGNITION, SR, CHANNEL, ENCODING,
                    maxOf(minBuf, SR),
                )
                if (rec.state != AudioRecord.STATE_INITIALIZED) {
                    fail(getString(R.string.voice_entry_no_mic))
                    return@thread
                }
                record = rec
                rec.startRecording()
                if (rec.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                    fail(getString(R.string.voice_entry_no_mic))
                    return@thread
                }

                val collected = ArrayList<Float>(SR * 8)
                val shortBuf = ShortArray(FRAME_SAMPLES)
                val floatBuf = FloatArray(FRAME_SAMPLES)
                val endpoint = JumiEndpoint(sampleRate = SR)
                var decision = JumiEndpoint.Decision.CONTINUE
                var nonZeroFrames = 0
                while (capturing && decision == JumiEndpoint.Decision.CONTINUE) {
                    val n = rec.read(shortBuf, 0, shortBuf.size)
                    if (n <= 0) continue
                    var peak = 0
                    for (i in 0 until n) {
                        val s = shortBuf[i].toInt()
                        if (s > peak) peak = s
                        if (-s > peak) peak = -s
                        floatBuf[i] = shortBuf[i] / 32768.0f
                    }
                    if (peak > 0) nonZeroFrames++
                    val frame = if (n == floatBuf.size) floatBuf else floatBuf.copyOf(n)
                    for (v in frame) collected.add(v)
                    decision = endpoint.accept(frame)
                }
                if (nonZeroFrames == 0 && endpoint.elapsedDurationMs() > 500) {
                    fail("The microphone returned no audio at all. Another app may be using it.")
                    return@thread
                }
                if (!endpoint.hasSpeech()) {
                    fail("Sorry, I did not catch that.")
                    return@thread
                }
                JumiStateHolder.set(JumiState.PROCESSING)
                showStatus("Processing...")
                val samples = FloatArray(collected.size) { collected[it] }
                collected.clear()
                val transcript = transcribe(samples)
                java.util.Arrays.fill(samples, 0f)
                if (transcript.isNullOrBlank()) {
                    fail("Sorry, I did not catch that.")
                } else {
                    handleTranscript(transcript)
                }
            } catch (t: Throwable) {
                Log.e(TAG, "capture failed", t)
                JumiTranscriptLog.error("voice_entry_capture_failed: ${t.javaClass.simpleName}")
                fail("Sorry, something went wrong while listening.")
            } finally {
                capturing = false
                try {
                    rec?.stop()
                } catch (_: Throwable) {
                }
                try {
                    rec?.release()
                } catch (_: Throwable) {
                }
                record = null
                if (holdsGate) MicGate.release(MicGate.OWNER_SESSION)
            }
        }
    }

    private fun transcribe(samples: FloatArray): String? {
        val preferred = prefs.responseLanguage
        // Seated TinyASR engine first (verified pack required); JumiAsr below
        // is only a clearly-labelled local fallback, never relabelled.
        if (TinyAsrEngine.resolvePackId(preferred) != null) {
            val tiny = TinyAsrEngine.shared(appContext)
            val tinyText = tiny.transcribe(samples, preferred)
            if (!tinyText.isNullOrBlank()) {
                JumiTranscriptLog.record("asr", "provider=tinyasr pack=${tiny.state.packId}")
                return tinyText
            }
            JumiTranscriptLog.record(
                "asr",
                "provider=tinyasr_unavailable reason=" +
                    tiny.state.reason.ifBlank { "tinyasr_pack_missing" },
            )
        }
        if (asr.load(preferred)) {
            JumiTranscriptLog.record("asr", "provider=jumi_asr_fallback reason=tinyasr_unavailable")
            return asr.transcribe(samples)
        }
        val fallback = JumiAsr.SUPPORTED.firstOrNull { it != preferred && asr.load(it) }
        if (fallback == null) {
            JumiTranscriptLog.error("asr_no_model")
            return null
        }
        JumiTranscriptLog.record("asr", "fallback_model:$fallback")
        return asr.transcribe(samples)
    }

    private fun handleTranscript(transcript: String) {
        val t = BanglishNormalizer.of(transcript)
        JumiTranscriptLog.transcript(t.raw)
        val locked = !isDeviceUnlocked()
        val result = coreBridge.handle(t.raw, locked)
        when (result) {
            is JumiCoreBridge.Result.Ok -> {
                JumiStateHolder.set(JumiState.READY)
                finishWithSpeech(result.spoken)
            }
            is JumiCoreBridge.Result.NeedsApproval -> {
                pendingToken = result.token
                JumiStateHolder.set(JumiState.NEEDS_APPROVAL)
                showStatus(result.spoken)
                showConfirmButtons(true)
            }
            is JumiCoreBridge.Result.Refused -> {
                JumiStateHolder.set(JumiState.READY)
                finishWithSpeech(result.spoken)
            }
            is JumiCoreBridge.Result.Unavailable -> {
                JumiStateHolder.set(JumiState.UNAVAILABLE)
                val heard = t.raw.trim()
                finishWithSpeech(
                    if (heard.isNotEmpty()) "I heard: $heard. ${result.spoken}" else result.spoken
                )
            }
        }
    }

    /** Fresh on-screen tap only; voice can never reach this path. */
    fun approvePending() {
        val token = pendingToken ?: return
        pendingToken = null
        showConfirmButtons(false)
        val result = coreBridge.confirm(token, locked = !isDeviceUnlocked())
        if (result is JumiCoreBridge.Result.NeedsApproval) {
            pendingToken = result.token
            JumiStateHolder.set(JumiState.NEEDS_APPROVAL)
            showStatus(result.spoken)
            showConfirmButtons(true)
            return
        }
        JumiStateHolder.set(JumiState.READY)
        finishWithSpeech(result.spoken)
    }

    /** Discards the pending action. Nothing is executed. */
    fun declinePending() {
        val token = pendingToken ?: return
        pendingToken = null
        showConfirmButtons(false)
        coreBridge.decline(token)
        JumiStateHolder.set(JumiState.READY)
        finishWithSpeech("Okay, cancelled.")
    }

    private fun isDeviceUnlocked(): Boolean {
        val km = getSystemService(Context.KEYGUARD_SERVICE) as android.app.KeyguardManager
        return km.isKeyguardLocked.not()
    }

    private fun finishWithSpeech(text: String) {
        JumiTranscriptLog.response(text)
        showStatus(text)
        JumiStateHolder.set(JumiState.PROCESSING)
        var ok = tts.speakBlocking(text, localeFor(prefs.responseLanguage), TTS_TIMEOUT_MS)
        if (!ok && prefs.responseLanguage != "en") {
            ok = tts.speakBlocking(text, Locale.US, TTS_TIMEOUT_MS)
        }
        if (!ok) {
            val err = tts.lastError() ?: "unknown"
            JumiTranscriptLog.error("tts_failed_entry: $err")
        }
        JumiStateHolder.set(JumiState.READY)
        finish()
    }

    private fun fail(message: String) {
        Log.w(TAG, "voice entry stop: $message")
        JumiTranscriptLog.error(message)
        finishWithSpeech(message)
    }

    private fun localeFor(lang: String): Locale = when (lang) {
        "bn" -> Locale("bn", "BD")
        else -> Locale.US
    }

    override fun onDestroy() {
        capturing = false
        startingEntryPack = false
        pendingToken = null
        try {
            record?.stop()
        } catch (_: Throwable) {
        }
        try {
            record?.release()
        } catch (_: Throwable) {
        }
        record = null
        asr.release()
        try {
            TinyAsrEngine.shared(appContext).release()
        } catch (_: Throwable) {
        }
        if (prefs.alwaysReadyEnabled && !prefs.microphonePaused) {
            JumiMicForegroundService.rearm(appContext)
        }
        super.onDestroy()
    }

    private companion object {
        private const val TAG = "JumiVoiceEntryAct"
        private const val SR = 16_000
        private const val CHANNEL = AudioFormat.CHANNEL_IN_MONO
        private const val ENCODING = AudioFormat.ENCODING_PCM_16BIT
        private const val FRAME_SAMPLES = 320
        private const val TTS_TIMEOUT_MS = 20_000L
        private const val MIC_WAIT_MS = 2_500L
    }
}
