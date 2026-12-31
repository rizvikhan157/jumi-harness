package dev.jumi.voice

import dev.jumi.voice.ui.JumiUiContract
import java.io.File

/**
 * Off-device seat for the premium black UI contract (31 Dec 2026).
 *
 * Pure-JVM checks of the design contract (touch targets, honest status,
 * no mascot name, mode feature sets) and source contracts pinning the
 * chat-shell controls, the contextual Reach toggle, the Flex setup touch
 * targets and the audit document. No device or visual-parity claim.
 */
object UiSeatTest {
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

    @JvmStatic
    fun main(args: Array<String>) {
        // --- touch targets: 44dp minimum, 48dp primary -------------------
        check("all primary controls meet touch minimums",
            JumiUiContract.allTargetsValid())
        check("minimum touch target is 44dp", JumiUiContract.MIN_TOUCH_DP == 44)
        check("primary buttons are 48dp tall", JumiUiContract.PRIMARY_BUTTON_DP == 48)
        check("a 40dp control is rejected",
            !JumiUiContract.meets(JumiUiContract.TouchTarget("tiny", 48, 40)))
        check("a 44dp secondary control passes",
            JumiUiContract.meets(JumiUiContract.TouchTarget("ok", 44, 44)))
        check("a 44dp primary control is rejected",
            !JumiUiContract.meets(JumiUiContract.TouchTarget("p", 48, 44, true)))

        // --- honest status never lies ------------------------------------
        check("ready needs runtime and model",
            JumiUiContract.canShowReady(true, true) &&
                !JumiUiContract.canShowReady(true, false) &&
                !JumiUiContract.canShowReady(false, true))
        check("READY with missing model becomes Unavailable",
            JumiUiContract.honestLabel(
                JumiUiContract.StatusKind.READY, runtimeAvailable = true,
                modelAvailable = false,
            ) == "Unavailable")
        check("READY with runtime down becomes Unavailable",
            JumiUiContract.honestLabel(
                JumiUiContract.StatusKind.READY, runtimeAvailable = false,
                modelAvailable = true,
            ) == "Unavailable")
        check("READY with both available shows Ready",
            JumiUiContract.honestLabel(
                JumiUiContract.StatusKind.READY, runtimeAvailable = true,
                modelAvailable = true,
            ) == "Ready")
        check("loading / error labels honest",
            JumiUiContract.honestLabel(JumiUiContract.StatusKind.LOADING, true, true) == "Loading" &&
                JumiUiContract.honestLabel(JumiUiContract.StatusKind.ERROR, true, true) == "Error" &&
                JumiUiContract.honestLabel(JumiUiContract.StatusKind.UNAVAILABLE, true, true) == "Unavailable")

        // --- mode sets: Reach Coworker-only, Codes tools separate --------
        check("exactly two mode surfaces", JumiUiContract.SURFACES.size == 2)
        check("Coworker allows Reach", JumiUiContract.reachAllowed("coworker"))
        check("Codes never offers Reach", !JumiUiContract.reachAllowed("codes"))
        check("unknown mode falls back to Coworker surface",
            JumiUiContract.surface("weird") == JumiUiContract.COWORKER)
        check("Coworker carries Reach tools",
            JumiUiContract.COWORKER.tools.containsAll(
                listOf("reach_search", "reach_read", "reach_transcript")))
        check("Codes carries no Reach tools",
            JumiUiContract.CODES.tools.none { it.startsWith("reach_") })
        check("Codes carries its own pocket tools",
            JumiUiContract.CODES.codesTools && !JumiUiContract.COWORKER.codesTools)
        check("product name stays Jumi Harness",
            JumiUiContract.PRODUCT_NAME == "Jumi Harness")

        // --- no mascot names ---------------------------------------------
        check("no Zozo/Grok mascot names allowed",
            JumiUiContract.isForbiddenMascot("Zozo") &&
                JumiUiContract.isForbiddenMascot(" grok ") &&
                !JumiUiContract.isForbiddenMascot("Jumi"))
        val strings = read("app/src/main/res/values/strings.xml") ?: ""
        val main = read("app/src/main/java/dev/jumi/voice/MainActivity.kt") ?: ""
        val mainCode = main.lines().filterNot { line ->
            val trimmed = line.trim()
            trimmed.startsWith("//") || trimmed.startsWith("*") || trimmed.startsWith("/*")
        }.joinToString("\n")
        val lowUi = (strings + "\n" + mainCode).lowercase()
        check("UI carries no Zozo/Grok strings", !lowUi.contains("zozo") && !lowUi.contains("grok"))
        check("UI has no mascot input row",
            !main.contains("agentMascotInput") && !main.contains("agent_mascot_hint"))
        check("no mascot strings remain in app strings",
            !strings.lowercase().contains("mascot") && !strings.lowercase().contains("sparklet"))

        // --- wiring contract complete ------------------------------------
        check("every chat-home control has wiring",
            JumiUiContract.wiringComplete() && JumiUiContract.CHAT_HOME_CONTROLS.size >= 9)

        // --- source contracts: premium shell controls --------------------
        check("menu button stays 48dp",
            main.contains("val headerMenuButton = Button(this)") &&
                main.contains("LinearLayout.LayoutParams(dp(48), dp(48))"))
        check("privacy pulse meets touch minimum",
            main.contains("minimumHeight = dp(JumiUiContract.MIN_TOUCH_DP)"))
        check("composer pill uses the 44dp minimum",
            main.contains("minimumHeight = dp(JumiUiContract.MIN_TOUCH_DP)"))
        check("composer keeps plus -> input -> mic -> call -> send with pill chip row above",
            main.indexOf("composerTop.addView(modelPillButton") > 0 &&
                main.indexOf("composerRow.addView(plusButton)") >
                main.indexOf("composerTop.addView(modelPillButton") &&
                main.indexOf("composerRow.addView(chatInput)") >
                main.indexOf("composerRow.addView(plusButton)") &&
                main.indexOf("composerRow.addView(micButton)") >
                main.indexOf("composerRow.addView(chatInput)") &&
                main.indexOf("composerRow.addView(callButton)") >
                main.indexOf("composerRow.addView(micButton)") &&
                main.indexOf("composerRow.addView(sendButton)") >
                main.indexOf("composerRow.addView(callButton)"))
        check("attach menu is Coworker-only Reach toggle",
            main.contains("currentMode == JumiMode.COWORKER") &&
                main.contains("toggleReachFromComposer") &&
                main.contains("JumiReach.setEnabled"))
        check("mascot field removed from UI, backend variant constant only",
            main.contains("val variant = DEFAULT_AGENT_VARIANT") &&
                main.contains("DEFAULT_AGENT_VARIANT = \"sparklet-dot\""))
        val flex = read("app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt") ?: ""
        check("Flex setup controls are at least 48dp",
            Regex("minimumHeight = dp\\(48\\)").findAll(flex).count() >= 3)
        check("Flex setup fields are at least 52dp",
            Regex("minHeight = dp\\(52\\)").findAll(flex).count() >= 3)
        // --- small-bug fixes (31 Dec 2026) ------------------------------
        check("composer debounces double send",
            main.contains("chatTurnInFlight") && main.contains("lastChatSendAt") &&
                main.contains("now - lastChatSendAt < 400L"))
        check("draft survives background and clears on send",
            main.contains("prefs.chatDraft = chatInput.text.toString()") &&
                main.contains("if (prefs.chatDraft.isNotBlank()) setText(prefs.chatDraft)") &&
                main.contains("prefs.chatDraft = \"\"") &&
                (read("app/src/main/java/dev/jumi/voice/JumiPrefs.kt") ?: "").contains("var chatDraft: String"))
        check("+ menu dismisses keyboard and composer uses adjustResize",
            main.contains("hideSoftKeyboard()") &&
                (read("app/src/main/AndroidManifest.xml") ?: "").contains(
                    "android:windowSoftInputMode=\"adjustResize\""))
        check("auto-scroll only sticks when already near the bottom",
            main.contains("chatNearBottom") && main.contains("if (!chatNearBottom) return@post") &&
                main.contains("setOnScrollChangeListener"))
        check("copy gives instant feedback",
            main.contains("copyChatText(messageId)") && main.contains("R.string.chat_copied"))
        val flexSrc2 = read("app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt") ?: ""
        check("Flex key has show/hide toggle",
            flexSrc2.contains("toggleKeyVisibility()") &&
                flexSrc2.contains("TYPE_TEXT_VARIATION_VISIBLE_PASSWORD"))
        check("Flex remove key needs confirmation",
            flexSrc2.contains("R.string.flex_remove_key_title") &&
                flexSrc2.contains("R.string.flex_remove_key_message") &&
                flexSrc2.contains("performRemoveKey()"))
        check("Flex shows inline validation errors under fields",
            flexSrc2.contains("setFieldError(modelErrorView") &&
                flexSrc2.contains("setFieldError(baseUrlErrorView"))
        check("Flex test connection disables while running",
            flexSrc2.contains("if (testing) return") &&
                flexSrc2.contains("testButton?.isEnabled = false") &&
                flexSrc2.contains("testButton?.isEnabled = true"))
        val pocketSrc = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt") ?: ""
        check("Pocket undo has feedback and accessible description",
            pocketSrc.contains("Undo applied change") && pocketSrc.contains("\"Undone\""))
        check("header is a horizontal bar with compact status chip (no overlap)",
            main.contains("val header = LinearLayout(this).apply {") &&
                main.contains("orientation = LinearLayout.HORIZONTAL") &&
                main.contains("maxWidth = dp(86)") &&
                main.contains("privacy_pulse_missing_compact"))
        check("composer uses two-line layout and vector icons (no emoji)",
            main.contains("composerTop.addView(modelPillButton") &&
                main.contains("composer.addView(composerRow)") &&
                main.contains("R.drawable.ic_mic") &&
                main.contains("R.drawable.ic_call") &&
                main.contains("R.drawable.ic_arrow_up") &&
                !main.contains("\"\uD83C\uDFA4\"") &&
                (read("app/src/main/java/dev/jumi/voice/TouchFeel.kt") ?: "").contains(
                    "if (root is Button) root.isAllCaps = false"))
        check("status bar theme is pure black with light icons",
            (read("app/src/main/res/values/themes.xml") ?: "").contains("android:statusBarColor") &&
                (read("app/src/main/res/values/themes.xml") ?: "").contains(
                    "android:windowLightStatusBar"))
        check("Reach toggle syncs with runtime on resume",
            main.contains("JumiReach.syncRuntime(this)") &&
                (read("app/src/main/java/dev/jumi/voice/JumiReach.kt") ?: "").contains("fun syncRuntime(context: Context)"))
        val docs = read("../../docs/JUMI_UI_AUDIT.md") ?: ""
        check("audit doc exists with inventory and wiring map",
            docs.contains("## Feature inventory") &&
                docs.contains("## UI-to-backend wiring map") &&
                docs.contains("## Small-bug inventory (Phase 1) and fixes"))
        val handover = read("../../docs/JUMI_FINAL_HANDOVER.md") ?: ""
        check("final handover doc covers sequence, build, proof, limits, checklist",
            handover.contains("Architecture sequence audit") &&
                handover.contains("How to build and test") &&
                handover.contains("Known limits") &&
                handover.contains("Owner next-stage checklist"))
        val logoSvg = read("../../docs/logo/jumi-logo-master-white-on-black.svg") ?: ""
        check("logo master SVG is vector-only on pure black",
            logoSvg.contains("<svg") && logoSvg.contains("path") && logoSvg.contains("circle") &&
                logoSvg.contains("#000000") && !logoSvg.lowercase().contains("zozo"))
        val foreground = read("app/src/main/res/drawable/ic_launcher_foreground.xml") ?: ""
        check("launcher foreground vector carries the logo mark",
            foreground.contains("M66,26 V54 A18,18 0 0 1 30,54"))

        println("ui seat: passed=$passed failed=$failed")
        if (failed > 0) {
            kotlin.system.exitProcess(1)
        }
    }
}
