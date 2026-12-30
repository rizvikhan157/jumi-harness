package dev.jumi.voice

import dev.jumi.voice.tinyasr.TinyAsrStateMachine
import dev.jumi.voice.tinyasr.TinyAsrStatus
import java.io.File
import java.security.MessageDigest

/**
 * Off-device seat for the seated TinyASR native engine (30 Dec 2026).
 *
 * Pure-JVM checks of the Kotlin engine state machine (ready / unavailable /
 * error transitions + provider labelling) and source contracts pinning the
 * JNI bridge, the Kotlin engine, the session + entry-activity wiring, the
 * Rust wrapper crate (pinned tinyasr commit, pinned jni, serialized decode),
 * the TTS fixture manifest/hashes and the CI native-build + decode steps.
 */
object TinyAsrSeatTest {
    private var passed = 0
    private var failed = 0

    private fun check(label: String, condition: Boolean) {
        if (condition) {
            passed++
            println("  ok $label")
        } else {
            failed++
            println("  FAIL $label")
        }
    }

    private fun read(path: String): String? = File(path).takeIf { it.isFile }?.readText()

    private fun sha256(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val n = input.read(buf)
                if (n <= 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    @JvmStatic
    fun main(args: Array<String>) {
        // --- state machine: ready / unavailable / error / release --------
        val idle = TinyAsrStateMachine.notLoaded()
        check("not loaded has status NOT_LOADED", idle.status == TinyAsrStatus.NOT_LOADED)
        check("not loaded is not ready and has no provider claim",
            !idle.ready && idle.label == "none")

        val ready = TinyAsrStateMachine.afterInitSuccess("bn", "bn", "bn", 1001)
        check("init success is READY", ready.ready && ready.status == TinyAsrStatus.READY)
        check("init success provider label says tinyasr only when ready",
            ready.provider == "tinyasr" && ready.label == "tinyasr")
        check("ready state keeps pack, lang, langs and api",
            ready.packId == "bn" && ready.lang == "bn" && ready.langs == "bn" && ready.wrapperApi == 1001)

        val noPack = TinyAsrStateMachine.afterInitFailure("tinyasr_pack_missing")
        check("init failure is UNAVAILABLE", noPack.status == TinyAsrStatus.UNAVAILABLE && !noPack.ready)
        check("init failure label is the labelled fallback",
            noPack.provider == "jumi_asr_fallback" && noPack.label == "jumi_asr_fallback")
        check("init failure keeps the reason", noPack.reason == "tinyasr_pack_missing")
        check("blank failure reason gets a default",
            TinyAsrStateMachine.afterInitFailure("  ").reason == "tinyasr_unavailable")

        val decoded = TinyAsrStateMachine.afterDecodeSuccess(ready, "kal meeting")
        check("decode success stays READY with tinyasr label",
            decoded.ready && decoded.label == "tinyasr" && decoded.reason == "ok")
        val empty = TinyAsrStateMachine.afterDecodeSuccess(ready, "   ")
        check("empty decode is an error, not a fake transcript",
            empty.status == TinyAsrStatus.ERROR && !empty.ready &&
                empty.reason == "empty_transcript" && empty.label == "jumi_asr_fallback")
        val broken = TinyAsrStateMachine.afterDecodeFailure(ready, "tinyasr_decode_failed")
        check("decode failure is ERROR + fallback label",
            broken.status == TinyAsrStatus.ERROR && broken.label == "jumi_asr_fallback" &&
                broken.reason == "tinyasr_decode_failed")
        val released = TinyAsrStateMachine.afterRelease()
        check("release returns to NOT_LOADED", released.status == TinyAsrStatus.NOT_LOADED)

        // --- Kotlin bridge + engine source contracts ---------------------
        val native = read("app/src/main/java/dev/jumi/voice/tinyasr/TinyAsrNative.kt") ?: ""
        check("JNI bindings load libjumi_tinyasr guarded",
            native.contains("System.loadLibrary(\"jumi_tinyasr\")") &&
                native.contains("catch (t: Throwable)"))
        for (fn in listOf("nativeVersion", "nativeInit", "nativeDecode", "nativeLangs",
                          "nativeRelease", "nativeLastError")) {
            check("JNI declares $fn", native.contains("external fun $fn("))
        }

        val engine = read("app/src/main/java/dev/jumi/voice/tinyasr/TinyAsrEngine.kt") ?: ""
        check("engine uses the app-private pack dir and VAD file",
            engine.contains("PACK_DIR = \"tinyasr_packs\"") &&
                engine.contains("VAD_FILE = \"silero_vad.onnx.gz\""))
        check("engine recognises exactly bn/en/hi packs",
            engine.contains("\"bn\" to \"bn.tzf.gz\"") &&
                engine.contains("\"en\" to \"en-ru-uk.tzf.gz\"") &&
                engine.contains("\"hi\" to \"hi-mr-ur.tzf.gz\"") &&
                engine.contains("val PACK_FILES: Map<String, String> = mapOf("))
        check("engine gunzips to app code cache with GZIPInputStream",
            engine.contains("GZIPInputStream") && engine.contains("codeCacheDir"))
        check("engine serializes lifecycle with @Synchronized",
            engine.contains("@Synchronized") && engine.contains("private var handle: Long = 0L"))
        check("engine fails closed on missing library/pack/corrupt",
            engine.contains("tinyasr_native_library_missing") &&
                engine.contains("tinyasr_pack_missing") &&
                engine.contains("tinyasr_pack_corrupt"))
        check("engine has no network path",
            !engine.contains("HttpURLConnection") && !engine.contains("okhttp") &&
                !engine.contains("java.net.URL"))

        // --- session + entry wiring: provider labels ---------------------
        val session = read("app/src/main/java/dev/jumi/voice/JumiVoiceInteractionSession.kt") ?: ""
        check("assistant session tries TinyASR before JumiAsr",
            session.contains("TinyAsrEngine.shared") && session.contains("provider=tinyasr"))
        check("assistant session labels the JumiAsr fallback explicitly",
            session.contains("provider=jumi_asr_fallback"))
        check("assistant session keeps the existing JumiAsr fallback lines",
            session.contains("trying fallback") && session.contains("fallback_model"))
        val entry = read("app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt") ?: ""
        check("PiP entry activity tries TinyASR and labels fallback",
            entry.contains("TinyAsrEngine.shared") && entry.contains("provider=tinyasr") &&
                entry.contains("provider=jumi_asr_fallback"))
        val androidBridge = read("app/src/main/python/jumi_runtime/android_bridge.py") ?: ""
        check("bridge exposes engine_ready + native_library_present",
            androidBridge.contains("native_library_present") &&
                androidBridge.contains("\"engine_ready\""))

        // --- Rust wrapper crate + pinned deps ----------------------------
        val cargo = read("rust/jumi-tinyasr/Cargo.toml") ?: ""
        check("crate pins the tinyasr git commit",
            cargo.contains("rev = \"c2e03f26442ab2e4b9e14c3919a85eede2f86d84\""))
        check("crate pins jni 0.21.1 and builds a cdylib",
            cargo.contains("jni = \"=0.21.1\"") && cargo.contains("\"cdylib\""))
        val lock = read("rust/jumi-tinyasr/Cargo.lock") ?: ""
        check("Cargo.lock pins tinyasr + jni",
            lock.contains("name = \"tinyasr\"") && lock.contains("name = \"jni\"") &&
                lock.contains("version = \"0.21.1\""))
        val lib = read("rust/jumi-tinyasr/src/lib.rs") ?: ""
        check("wrapper exports JNI entry points for TinyAsrNative",
            lib.contains("Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeInit") &&
                lib.contains("Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeDecode") &&
                lib.contains("Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeRelease"))
        check("wrapper serializes decode and rejects bad input",
            lib.contains("models: Mutex<Models>") && lib.contains("no language given") &&
                lib.contains("model load failed"))

        // --- TTS decode fixtures: present + pinned sha256 ----------------
        val fixturesDir = File("rust/jumi-tinyasr/tests/fixtures")
        val manifest = read("rust/jumi-tinyasr/tests/fixtures/manifest.json") ?: ""
        check("fixture manifest states TTS-generated source",
            manifest.contains("TTS-generated") && manifest.contains("NOT human recordings"))
        for ((name, sha) in listOf(
            "tts_en_meeting_2026-12-30.wav" to "1d21b3c0f179a44ffac5220194ac5f704bfa5e3d5dc1084a848b7ac8c0bcc72b",
            "tts_bn_meeting_2026-12-30.wav" to "aa0b605e851b6f928eb6308c62473fcbc6837238b7a22cfb638bcf6589281693",
            "tts_hi_meeting_2026-12-30.wav" to "1abf2e3fb8bc32976a2247559d0e7adf3fbd840b6b3757ca867474a1ee28b265",
        )) {
            val f = File(fixturesDir, name)
            check("fixture $name present with pinned sha256",
                f.isFile && sha256(f) == sha && manifest.contains(sha))
        }
        check("decode fixture script exists",
            File("rust/jumi-tinyasr/scripts/decode_fixture.py").isFile)

        // --- CI workflow: pinned native toolchain + decode --------------
        val workflow = read("../../.github/workflows/android-build.yml") ?: ""
        check("CI has the tinyasr-native job",
            workflow.contains("tinyasr-native:") && workflow.contains("cargo ndk"))
        check("CI pins rust 1.89.0 + android target + cargo-ndk + NDK",
            workflow.contains("1.89.0") && workflow.contains("aarch64-linux-android") &&
                workflow.contains("cargo-ndk") && workflow.contains("ndk;27.0.12077973"))
        check("CI runs host decode fixtures + checks the APK contains the .so",
            workflow.contains("decode_fixture.py") && workflow.contains("libjumi_tinyasr.so") &&
                workflow.contains("unzip -l"))
        check("CI keeps packs out of the repo (temp download + hash check)",
            workflow.contains("RUNNER_TEMP") && workflow.contains("sha256sum -c"))

        // --- auto-managed voice pack (30 Dec 2026, no manual download) ----
        val pack = read("app/src/main/java/dev/jumi/voice/JumiVoicePack.kt") ?: ""
        check("JumiVoicePack calls the auto ensure bridge with device locale",
            pack.contains("voicePackEnsure") && pack.contains("deviceLocale") &&
                pack.contains("JumiVoicePack.ensureWithRetry") == false)
        check("JumiVoicePack retries only offline/failed with bounded attempts",
            pack.contains("ensureWithRetry") && pack.contains("\"offline\", \"failed\"") &&
                pack.contains("maxAttempts"))
        check("JumiVoicePack never claims ready on empty runtime reply",
            pack.contains("runtime_unavailable") && pack.contains("ready = bool(\"ready\")"))
        val transportKt = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt") ?: ""
        check("transport exposes voicePackEnsure -> voice_pack_auto_ensure",
            transportKt.contains("fun voicePackEnsure") &&
                transportKt.contains("voice_pack_auto_ensure"))
        check("strings carry the honest preparing + storage status lines",
            (read("app/src/main/res/values/strings.xml") ?: "").contains("voice ready hocche...") &&
                (read("app/src/main/res/values/strings.xml") ?: "").contains("voice pack er jayga nai"))
        check("entry activity ensures the pack before any mic capture",
            entry.contains("prepareVoicePackAndCapture") && entry.contains("voice_preparing") &&
                entry.contains("voice_pack_no_storage") &&
                entry.contains("if (state.ready) {"))
        check("assistant session ensures the pack before any mic capture",
            session.contains("prepareVoicePackAndCapture") && session.contains("voice_preparing") &&
                session.contains("if (state.ready) {"))
        check("entry activity can cancel a pending pack wait on destroy",
            entry.contains("startingEntryPack = false"))
        check("engine drops stale unpacked packs when switching language",
            engine.contains("Exactly one unpacked pack at a time"))
        val manager = read("app/src/main/python/jumi_runtime/voice_pack_manager.py") ?: ""
        check("auto manager enforces one-active-pack, storage text and consent",
            manager.contains("def _delete_other_packs") &&
                manager.contains("voice pack er jayga nai") &&
                manager.contains("network_consent_missing") &&
                manager.contains("blocked_storage") &&
                manager.contains("next_retry_at"))
        check("auto manager only uses pinned URLs (no http literal)",
            !manager.contains("http://") && !manager.contains("https://"))
        check("bridge exposes voice_pack_auto_ensure + voice_pack_auto_status",
            androidBridge.contains("def voice_pack_auto_ensure(") &&
                androidBridge.contains("def voice_pack_auto_status("))

        println("tinyasr seat: passed=$passed failed=$failed")
        if (failed > 0) {
            kotlin.system.exitProcess(1)
        }
    }
}
