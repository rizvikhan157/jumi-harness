package dev.jumi.voice.tinyasr

import android.content.Context
import android.util.Log
import dev.jumi.voice.JumiTranscriptLog
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.util.zip.GZIPInputStream

/**
 * Kotlin side of the seated TinyASR offline engine.
 *
 * Lifecycle: the verified (size + SHA-256 checked by Python's
 * `TinyAsrPackStore`) pack `filesDir/tinyasr_packs/<file>.tzf.gz` plus the
 * shared `silero_vad.onnx.gz` are gunzipped into app-private `code_cache` and
 * handed to `libjumi_tinyasr.so` (`TinyAsrNative`). One engine instance is
 * shared per process so only ONE pack is loaded at a time; init/decode/release
 * are synchronized so packs can never cross.
 *
 * Fail-closed: a missing pack, missing .so, decompression failure, init error
 * or empty decode returns null / a non-ready state with a named reason. No
 * transcript is ever invented and no network path exists here.
 */
class TinyAsrEngine private constructor(private val context: Context) {

    private var handle: Long = 0L
    private var loadedPack: String = ""
    private var loadedLang: String = ""

    @Volatile
    var state: TinyAsrState = TinyAsrStateMachine.notLoaded()
        private set

    @Synchronized
    fun ensureReady(packId: String, language: String): TinyAsrState {
        val lang = normalizeLang(language)
        if (packId !in PACK_FILES || lang.isEmpty()) {
            return fail("language_pack_not_allowed")
        }
        if (handle != 0L && loadedPack == packId && loadedLang == lang) return state
        releaseLocked()

        val packDir = File(context.filesDir, PACK_DIR)
        val packGz = File(packDir, PACK_FILES.getValue(packId))
        val vadGz = File(packDir, VAD_FILE)
        if (!packGz.isFile || !vadGz.isFile) {
            return fail("tinyasr_pack_missing")
        }
        if (!TinyAsrNative.ensureLoaded()) {
            return fail("tinyasr_native_library_missing")
        }
        val outDir = File(context.codeCacheDir, "tinyasr_unpacked").apply { mkdirs() }
        // Exactly one unpacked pack at a time: drop stale .tzf files of other packs.
        try {
            outDir.listFiles()?.forEach { f ->
                if (f.isFile && (f.name.endsWith(".tzf") || f.name.endsWith(".tzf.part")) &&
                    f.name != "$packId.tzf" && f.name != "$packId.tzf.part") {
                    f.delete()
                }
            }
        } catch (_: Throwable) {
        }
        val asrRaw = File(outDir, "$packId.tzf")
        val vadRaw = File(outDir, "silero_vad.onnx")
        try {
            if (!asrRaw.isFile || asrRaw.length() == 0L) gunzip(packGz, asrRaw)
            if (!vadRaw.isFile || vadRaw.length() == 0L) gunzip(vadGz, vadRaw)
        } catch (t: Throwable) {
            Log.w(TAG, "tinyasr unpack failed", t)
            cleanup(asrRaw)
            cleanup(vadRaw)
            return fail("tinyasr_pack_corrupt")
        }
        val newHandle = try {
            TinyAsrNative.nativeInit(asrRaw.absolutePath, vadRaw.absolutePath, lang, THREADS)
        } catch (t: Throwable) {
            Log.w(TAG, "tinyasr init threw", t)
            0L
        }
        if (newHandle == 0L) {
            val err = try {
                TinyAsrNative.nativeLastError()
            } catch (_: Throwable) {
                ""
            }
            cleanup(asrRaw)
            cleanup(vadRaw)
            return fail(if (err.isBlank()) "tinyasr_init_failed" else err.take(120))
        }
        handle = newHandle
        loadedPack = packId
        loadedLang = lang
        val langs = try {
            TinyAsrNative.nativeLangs(newHandle)
        } catch (_: Throwable) {
            ""
        }
        val api = try {
            TinyAsrNative.nativeVersion()
        } catch (_: Throwable) {
            0
        }
        state = TinyAsrStateMachine.afterInitSuccess(packId, lang, langs, api)
        JumiTinyAsrLogRecord("tinyasr_ready pack=$packId lang=$lang api=$api")
        return state
    }

    /**
     * Decode 16 kHz mono float samples with the active pack for [language].
     * Returns null (and a non-ready state) when the pack/library is missing or
     * decoding fails - the caller then falls back to JumiAsr, clearly labelled.
     */
    @Synchronized
    fun transcribe(samples: FloatArray, language: String): String? {
        val packId = resolvePackId(language) ?: return null
        val lang = normalizeLang(language)
        val current = ensureReady(packId, lang)
        if (!current.ready || handle == 0L) return null
        if (samples.isEmpty()) {
            state = TinyAsrStateMachine.afterDecodeFailure(current, "no_audio_samples")
            return null
        }
        return try {
            val text = TinyAsrNative.nativeDecode(handle, samples)
            state = TinyAsrStateMachine.afterDecodeSuccess(current, text)
            if (state.ready) text else null
        } catch (t: Throwable) {
            Log.w(TAG, "tinyasr decode threw", t)
            state = TinyAsrStateMachine.afterDecodeFailure(current, "tinyasr_decode_failed")
            null
        }
    }

    @Synchronized
    fun release() {
        releaseLocked()
        state = TinyAsrStateMachine.afterRelease()
    }

    private fun releaseLocked() {
        if (handle != 0L) {
            try {
                TinyAsrNative.nativeRelease(handle)
            } catch (_: Throwable) {
            }
        }
        handle = 0L
        loadedPack = ""
        loadedLang = ""
    }

    private fun fail(reason: String): TinyAsrState {
        if (reason != "tinyasr_pack_missing") Log.w(TAG, "tinyasr unavailable: $reason")
        state = TinyAsrStateMachine.afterInitFailure(reason)
        return state
    }

    private fun gunzip(src: File, dst: File) {
        val tmp = File(dst.parentFile, dst.name + ".part")
        GZIPInputStream(FileInputStream(src)).use { input ->
            FileOutputStream(tmp).use { out -> input.copyTo(out, 128 * 1024) }
        }
        if (!tmp.renameTo(dst)) {
            tmp.copyTo(dst, overwrite = true)
            tmp.delete()
        }
    }

    private fun cleanup(file: File) {
        try {
            if (file.exists()) file.delete()
        } catch (_: Throwable) {
        }
    }

    private fun JumiTinyAsrLogRecord(detail: String) {
        try {
            JumiTranscriptLog.record("asr", detail)
        } catch (_: Throwable) {
        }
    }

    companion object {
        private const val TAG = "TinyAsrEngine"
        const val PACK_DIR = "tinyasr_packs"
        const val VAD_FILE = "silero_vad.onnx.gz"
        const val THREADS = 2

        /** Locked language scope: only these three pack files are recognised. */
        val PACK_FILES: Map<String, String> = mapOf(
            "bn" to "bn.tzf.gz",
            "en" to "en-ru-uk.tzf.gz",
            "hi" to "hi-mr-ur.tzf.gz",
        )

        @Volatile
        private var sharedInstance: TinyAsrEngine? = null

        fun shared(context: Context): TinyAsrEngine =
            sharedInstance ?: synchronized(this) {
                sharedInstance ?: TinyAsrEngine(context.applicationContext).also { sharedInstance = it }
            }

        fun resolvePackId(language: String?): String? {
            val primary = normalizeLang(language)
            return if (primary in PACK_FILES) primary else null
        }

        fun normalizeLang(language: String?): String {
            val clean = language?.trim()?.lowercase() ?: return ""
            return clean.substringBefore("-").substringBefore("_")
        }
    }
}
