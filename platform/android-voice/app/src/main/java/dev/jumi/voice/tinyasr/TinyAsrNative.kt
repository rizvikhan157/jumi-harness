package dev.jumi.voice.tinyasr

/**
 * JNI bridge to `libjumi_tinyasr.so` (built from `rust/jumi-tinyasr` for
 * arm64-v8a only; wrapper around the pinned tinyasr crate, Apache-2.0).
 *
 * `System.loadLibrary` is attempted lazily and guarded: a build without the
 * library returns false and the caller reports an honest unavailable state -
 * no crash, no fake transcript.
 */
object TinyAsrNative {

    @Volatile
    private var loaded: Boolean = false

    @Volatile
    var loadError: String = ""
        private set

    fun ensureLoaded(): Boolean {
        if (loaded) return true
        synchronized(this) {
            if (loaded) return true
            return try {
                System.loadLibrary("jumi_tinyasr")
                loaded = true
                loadError = ""
                true
            } catch (t: Throwable) {
                loadError = t.javaClass.simpleName + ": " + (t.message ?: "")
                false
            }
        }
    }

    fun isLoaded(): Boolean = loaded

    /** Returns wrapper api version (tinyasr api * 100 + wrapper version), 0 on failure. */
    external fun nativeVersion(): Int

    /** Returns an engine handle, or 0 on failure (see [nativeLastError]). */
    external fun nativeInit(asrPath: String, vadPath: String, lang: String, threads: Int): Long

    /** Returns the transcript, or null on failure (see [nativeLastError]). */
    external fun nativeDecode(handle: Long, pcm: FloatArray): String?

    /** Comma-separated language codes the loaded pack names. */
    external fun nativeLangs(handle: Long): String

    external fun nativeRelease(handle: Long)

    external fun nativeLastError(): String
}
