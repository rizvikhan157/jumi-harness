package dev.jumi.voice

import dev.jumi.voice.voiceentry.JumiVoiceEntryPolicy
import dev.jumi.voice.voiceentry.VoiceEntryInput
import dev.jumi.voice.voiceentry.VoiceEntrySource
import java.io.File

/**
 * Off-device seat for the Coworker voice entry (30 Dec 2026).
 *
 * Pure-JVM checks of [JumiVoiceEntryPolicy] (tile / assistant / light PiP /
 * app entry, microphone permission denied stop, missing or unsupported pack
 * fail-closed, transcript validation, honest done / not-done labels) plus
 * source contracts pinning the Quick Settings tile service, the light
 * PiP-capable entry activity, the manifest declarations (no new permission)
 * and the Python TinyASR pack registry / SafetyGate files.
 *
 * No device, Pixel or phone claim is made. No ASR accuracy is measured here.
 */
object VoiceEntrySeatTest {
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

    private fun tileReady(
        source: String = "tile",
        mic: Boolean = true,
        packReady: Boolean = true,
        packId: String = "bn",
        foreground: Boolean = false,
    ) = JumiVoiceEntryPolicy.decide(
        VoiceEntryInput(
            source = source,
            recordAudioGranted = mic,
            appInForeground = foreground,
            packId = packId,
            packReady = packReady,
        )
    )

    @JvmStatic
    fun main(args: Array<String>) {
        // --- entry sources start the same voice flow ---------------------
        val tile = tileReady("tile")
        check("tile entry allowed", tile.allowed && tile.startsVoiceFlow && tile.startsMic)
        check("tile pipeline is foreground mic", tile.pipeline == "tile_foreground_mic")
        check("tile does not open the app first", !tile.needsAppOpen)
        check("tile entry UI is the light entry activity",
            tile.entryUi == JumiVoiceEntryPolicy.ENTRY_UI_PIP)

        val assistant = tileReady("assistant")
        check("assistant entry allowed", assistant.allowed && assistant.startsVoiceFlow)
        check("assistant pipeline is the system session", assistant.pipeline == "assistant_session")
        check("assistant does not open the app", !assistant.needsAppOpen)

        val pip = tileReady("pip")
        check("PiP entry allowed", pip.allowed && pip.startsMic)
        check("PiP pipeline is foreground mic", pip.pipeline == "pip_foreground_mic")
        check("PiP does not open the app", !pip.needsAppOpen)

        val app = tileReady("app", foreground = true)
        check("app entry keeps the foreground rule",
            app.allowed && app.pipeline == "foreground_session" && app.needsAppOpen)
        val appBg = tileReady("app", foreground = false)
        check("app background entry fails closed",
            !appBg.allowed && appBg.reason == "android_blocks_background_mic" && !appBg.startsMic)

        // --- permission-denied path stops --------------------------------
        val noMic = tileReady("tile", mic = false)
        check("mic permission denied stops the flow",
            !noMic.allowed && !noMic.startsMic && !noMic.startsVoiceFlow)
        check("mic denial names the reason",
            noMic.reason == "record_audio_permission_missing" &&
                noMic.userExplanation.contains("Microphone permission"))
        val noMicAssistant = tileReady("assistant", mic = false)
        check("assistant mic denial also stops", !noMicAssistant.allowed && !noMicAssistant.startsMic)

        // --- tile start blocked + unknown source fail closed ------------
        val blockedTile = JumiVoiceEntryPolicy.decide(
            VoiceEntryInput("tile", recordAudioGranted = true, tileStartAllowed = false, packReady = true)
        )
        check("blocked tile start fails closed",
            !blockedTile.allowed && blockedTile.reason == "tile_start_blocked")
        val unknown = tileReady("homescreen-widget")
        check("unknown entry source fails closed",
            !unknown.allowed && unknown.reason == "unknown_entry_source")
        check("source parser accepts known wires only",
            VoiceEntrySource.fromWire(" TILE ") == VoiceEntrySource.TILE &&
                VoiceEntrySource.fromWire("pip") == VoiceEntrySource.PIP &&
                VoiceEntrySource.fromWire("assistant") == VoiceEntrySource.ASSISTANT &&
                VoiceEntrySource.fromWire("app") == VoiceEntrySource.APP &&
                VoiceEntrySource.fromWire("widget") == null &&
                VoiceEntrySource.fromWire(null) == null)

        // --- locked language scope + pack fail-closed --------------------
        check("exactly bn/en/hi packs are allowed",
            JumiVoiceEntryPolicy.SUPPORTED_PACKS == listOf("bn", "en", "hi"))
        check("English pack allowed", tileReady("tile", packId = "en").allowed)
        check("Hindi pack allowed", tileReady("tile", packId = "hi").allowed)
        val ru = tileReady("tile", packId = "ru")
        check("other languages fail closed", !ru.allowed && ru.reason == "language_pack_not_allowed")
        val missingPack = tileReady("tile", packReady = false)
        check("missing pack fails closed without starting the mic",
            !missingPack.allowed && !missingPack.startsMic && missingPack.reason == "asr_pack_unavailable")
        check("missing pack gives the exact next step",
            missingPack.userExplanation.contains("Download") &&
                missingPack.userExplanation.contains("bn"))

        // --- transcript validation + honest status labels ----------------
        check("valid Bangla transcript passes", JumiVoiceEntryPolicy.transcriptUsable("কালকের মিটিং কয়টা?"))
        check("valid English transcript passes", JumiVoiceEntryPolicy.transcriptUsable("call mom at seven"))
        check("valid Hindi transcript passes", JumiVoiceEntryPolicy.transcriptUsable("मीटिंग कितने बजे है"))
        check("mixed bn/en transcript passes as-is",
            JumiVoiceEntryPolicy.transcriptUsable("kal meeting ta 5pm e shift koro"))
        check("empty transcript fails closed", !JumiVoiceEntryPolicy.transcriptUsable(""))
        check("blank transcript fails closed", !JumiVoiceEntryPolicy.transcriptUsable("   "))
        check("null transcript fails closed", !JumiVoiceEntryPolicy.transcriptUsable(null))
        check("punctuation-only transcript fails closed",
            !JumiVoiceEntryPolicy.transcriptUsable("... ??? !!!"))
        check("over-long transcript fails closed",
            !JumiVoiceEntryPolicy.transcriptUsable("a".repeat(JumiVoiceEntryPolicy.MAX_TRANSCRIPT_CHARS + 1)))
        check("control characters fail closed", !JumiVoiceEntryPolicy.transcriptUsable("hi\u0007there"))
        check("done label requires verified=true",
            JumiVoiceEntryPolicy.statusLabel("done", true) == "Done (verified)" &&
                JumiVoiceEntryPolicy.statusLabel("done", false) == "Not done")
        check("confirmation label is not a done claim",
            JumiVoiceEntryPolicy.statusLabel("needs_confirmation", false) == "Needs confirmation")
        check("cancelled label is honest",
            JumiVoiceEntryPolicy.statusLabel("cancelled", false) == "Cancelled")

        // --- source contracts: tile + light PiP entry --------------------
        val manifest = read("app/src/main/AndroidManifest.xml") ?: ""
        check("manifest declares the Quick Settings tile",
            manifest.contains("android:name=\".JumiTileService\"") &&
                manifest.contains("android.permission.BIND_QUICK_SETTINGS_TILE") &&
                manifest.contains("android.service.quicksettings.action.QS_TILE"))
        check("manifest declares the light PiP entry activity",
            manifest.contains("android:name=\".JumiVoiceEntryActivity\"") &&
                manifest.contains("android:supportsPictureInPicture=\"true\"") &&
                manifest.contains("android:resizeableActivity=\"true\""))
        check("manifest does not add SPECIAL_USE or extra microphone permissions",
            !manifest.contains("FOREGROUND_SERVICE_SPECIAL_USE") &&
                manifest.contains("android.permission.RECORD_AUDIO"))

        val tileSrc = read("app/src/main/java/dev/jumi/voice/JumiTileService.kt") ?: ""
        check("tile starts the voice entry flow",
            tileSrc.contains("JumiVoiceEntry.requestFromTile") && tileSrc.contains("TileService"))
        check("tile never opens the main app activity", !tileSrc.contains("MainActivity"))

        val launchSrc = read("app/src/main/java/dev/jumi/voice/JumiVoiceEntry.kt") ?: ""
        check("voice entry prefers the assistant session",
            launchSrc.contains("JumiVoiceInteractionService.requestSession"))
        check("voice entry launches the light entry activity",
            launchSrc.contains("JumiVoiceEntryActivity"))
        check("voice entry never routes through MainActivity first",
            !launchSrc.contains("MainActivity"))

        val actSrc = read("app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt") ?: ""
        check("entry activity enters PiP safely",
            actSrc.contains("enterPictureInPictureMode") && actSrc.contains("PictureInPictureParams"))
        check("entry activity checks microphone permission before capture",
            actSrc.contains("JumiVoiceEntry.hasMicrophonePermission") && actSrc.contains("voice_entry_no_mic"))
        check("entry activity shares MicGate",
            actSrc.contains("MicGate.awaitFree") && actSrc.contains("MicGate.release"))
        check("entry activity routes through the existing core bridge",
            actSrc.contains("coreBridge.handle") && actSrc.contains("coreBridge.confirm") &&
                actSrc.contains("coreBridge.decline"))
        check("entry activity has fresh confirm/cancel buttons",
            actSrc.contains("voice_entry_confirm") && actSrc.contains("voice_entry_cancel") &&
                actSrc.contains("approvePending") && actSrc.contains("declinePending"))
        check("entry activity never opens MainActivity", !actSrc.contains("MainActivity"))

        // --- source contracts: Python pack registry + SafetyGate ---------
        val packs = read("app/src/main/python/jumi_runtime/tinyasr_packs.py") ?: ""
        check("pack registry pins the TinyASR commit",
            packs.contains("c2e03f26442ab2e4b9e14c3919a85eede2f86d84"))
        check("exactly three packs with sizes + sha256 are registered",
            packs.contains("bn.tzf.gz") && packs.contains("en-ru-uk.tzf.gz") &&
                packs.contains("hi-mr-ur.tzf.gz") &&
                packs.contains("acf676cdf33b97072f83224a5af7af105f1a4d86d7e448b6a4afc5d387cba791") &&
                packs.contains("5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53") &&
                packs.contains("5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840"))
        check("packs are not bundled and have no network fallback",
            packs.contains("bundled_in_apk") && packs.contains("\"network_asr_fallback\": False") &&
                packs.contains("SUPPORTED_PACK_IDS: tuple[str, ...] = (\"bn\", \"en\", \"hi\")"))
        val safety = read("app/src/main/python/jumi_runtime/phone_control/safety_gate.py") ?: ""
        check("SafetyGate blocks password fields, payment and stale screens",
            safety.contains("private_field") && safety.contains("payment") &&
                safety.contains("stale_screen") && safety.contains("requires_confirmation"))
        val gate = read("app/src/main/python/jumi_runtime/phone_control/gate.py") ?: ""
        check("SafetyGate is called inside the existing permission gate",
            gate.contains("safety_context") && gate.contains("denied_safety_gate") &&
                gate.contains("needs_confirmation"))
        val bridge = read("app/src/main/python/jumi_runtime/android_bridge.py") ?: ""
        check("bridge exposes voice entry intent + pack status/download/verify",
            bridge.contains("def voice_entry_intent(") &&
                bridge.contains("def tinyasr_pack_status(") &&
                bridge.contains("def tinyasr_pack_download(") &&
                bridge.contains("def tinyasr_pack_verify("))

        println("voice entry seat: passed=$passed failed=$failed")
        if (failed > 0) {
            kotlin.system.exitProcess(1)
        }
    }
}
