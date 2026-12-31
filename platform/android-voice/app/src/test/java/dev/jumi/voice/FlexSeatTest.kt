package dev.jumi.voice

import dev.jumi.voice.flex.FLEX_PRESETS
import dev.jumi.voice.flex.FlexMode
import dev.jumi.voice.flex.FlexModel
import dev.jumi.voice.flex.FlexModelPrefs
import dev.jumi.voice.flex.FlexPresets
import dev.jumi.voice.flex.FlexUiModel
import java.io.File

/**
 * Off-device seat for the Jumi Flex model pill + "Choose a model" sheet
 * (30 Dec 2026). Pure-JVM checks of the 2-row picker model, pill label,
 * checkmark + Done persistence, Off/Ask/Auto mode and the six provider
 * presets (no hard-coded model names), plus source contracts for the
 * composer placement, the Flex setup screen, Keystore custody, the manifest
 * and strings. No device, live API or network claim.
 */
object FlexSeatTest {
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

    private class FakePrefs(private var stored: String? = null) : FlexModelPrefs {
        var saves = 0
            private set

        override fun activeModel(): String? = stored

        override fun saveActiveModel(id: String) {
            stored = id
            saves++
        }
    }

    @JvmStatic
    fun main(args: Array<String>) {
        // --- 2-row picker: exact order, titles, subtitles ----------------
        val order = FlexUiModel.ROW_ORDER
        check("picker has exactly 2 rows", order.size == 2)
        check("row 1 is Jumi^2", order[0] == FlexModel.JUMI2 &&
            order[0].title == "Jumi^2" && order[0].subtitle == "Default")
        check("row 2 is Jumi Flex", order[1] == FlexModel.FLEX &&
            order[1].title == "Jumi Flex" &&
            order[1].subtitle == "Bring your API to power Jumi Harness")
        check("ids are jumi2 and flex",
            order.map { it.id } == listOf("jumi2", "flex"))
        val rows = FlexUiModel.rows("jumi2")
        check("rows keep the exact order", rows.size == 2 &&
            rows[0].title == "Jumi^2" && rows[1].title == "Jumi Flex")
        check("selected row carries the checkmark only",
            rows[0].selected && rows[0].checkmark == FlexUiModel.CHECKMARK &&
                !rows[1].selected && rows[1].checkmark.isEmpty())
        val rowsFlex = FlexUiModel.rows("flex")
        check("selecting Flex moves the checkmark",
            !rowsFlex[0].selected && rowsFlex[0].checkmark.isEmpty() &&
                rowsFlex[1].selected && rowsFlex[1].checkmark == FlexUiModel.CHECKMARK)
        val rowsBogus = FlexUiModel.rows("bogus")
        check("unknown selection falls back to Jumi^2", rowsBogus[0].selected &&
            rowsBogus[1].checkmark.isEmpty())

        // --- pill label shows active model ------------------------------
        check("default pill label is Jumi^2", FlexUiModel.pillLabel(null) == "Jumi^2")
        check("blank pill label is Jumi^2", FlexUiModel.pillLabel("  ") == "Jumi^2")
        check("bogus pill label is Jumi^2", FlexUiModel.pillLabel("openai") == "Jumi^2")
        check("flex pill label is Jumi Flex", FlexUiModel.pillLabel("flex") == "Jumi Flex")
        check("flex pill label is case-insensitive", FlexUiModel.pillLabel(" FLEX ") == "Jumi Flex")

        // --- Done persists selection and pill updates -------------------
        val prefs = FakePrefs("jumi2")
        val picked = FlexUiModel.finishPicker(FlexModel.FLEX, prefs)
        check("Done returns the picked model", picked == FlexModel.FLEX)
        check("Done persists the selection once", prefs.saves == 1 && prefs.activeModel() == "flex")
        check("pill label updates after Done",
            FlexUiModel.pillLabel(prefs.activeModel()) == "Jumi Flex")
        FlexUiModel.finishPicker(FlexModel.JUMI2, prefs)
        check("switching back persists Jumi^2",
            prefs.activeModel() == "jumi2" &&
                FlexUiModel.pillLabel(prefs.activeModel()) == "Jumi^2")

        // --- Flex mode default Ask + Off/Ask/Auto -----------------------
        check("default Flex mode is Ask", FlexMode.DEFAULT == FlexMode.ASK)
        check("modes are Off / Ask / Auto",
            FlexMode.entries.map { it.id } == listOf("off", "ask", "auto") &&
                FlexMode.entries.map { it.label } == listOf("Off", "Ask", "Auto"))
        check("mode parsing falls back to Ask",
            FlexMode.fromId("off") == FlexMode.OFF &&
                FlexMode.fromId("auto") == FlexMode.AUTO &&
                FlexMode.fromId("always") == FlexMode.ASK &&
                FlexMode.fromId(null) == FlexMode.ASK)

        // --- six provider presets, model never hard-coded ---------------
        check("exactly six provider presets",
            FLEX_PRESETS.size == 6)
        check("provider preset order",
            FLEX_PRESETS.map { it.id } == listOf(
                "openai", "anthropic", "google_gemini", "deepseek", "openrouter", "generic",
            ))
        check("preset labels",
            FLEX_PRESETS.map { it.label } == listOf(
                "OpenAI", "Anthropic", "Google Gemini", "DeepSeek", "OpenRouter",
                "Generic OpenAI-compatible (custom base URL)",
            ))
        check("generic preset has empty default base URL",
            FlexPresets.byId("generic")?.defaultBaseUrl == "")
        check("preset formats fill request shape only",
            FlexPresets.byId("anthropic")?.format == "anthropic" &&
                FlexPresets.byId("google_gemini")?.format == "gemini" &&
                FlexPresets.byId("openai")?.format == "openai" &&
                FlexPresets.byId("deepseek")?.format == "openai" &&
                FlexPresets.byId("openrouter")?.format == "openai" &&
                FlexPresets.byId("generic")?.format == "openai")
        check("preset base URLs contain no model path",
            FLEX_PRESETS.none { it.defaultBaseUrl.contains("/models/") })
        check("preset lookup unknown is null", FlexPresets.byId("mystery") == null)

        // --- source contracts: composer pill + sheet placement ----------
        val main = read("app/src/main/java/dev/jumi/voice/MainActivity.kt") ?: ""
        val pillAt = main.indexOf("composerTop.addView(modelPillButton")
        val plusAt = main.indexOf("composerRow.addView(plusButton)", pillAt)
        val inputAt = main.indexOf("composerRow.addView(chatInput)", plusAt)
        // Two-line composer: pill chip row sits above the input row; the
        // input row keeps + -> input -> mic -> call -> send.
        check("model pill chip row sits above + and text input",
            pillAt >= 0 && plusAt > pillAt && inputAt > plusAt)
        val micAt = main.indexOf("composerRow.addView(micButton)", inputAt)
        val callAt = main.indexOf("composerRow.addView(callButton)", micAt)
        val sendAt = main.indexOf("composerRow.addView(sendButton)", callAt)
        check("mic / call / send controls stay on the right",
            micAt > inputAt && callAt > micAt && sendAt > callAt)
        check("pill label uses active model", main.contains("FlexUiModel.pillLabel"))
        check("sheet built from the 2-row model",
            main.contains("FlexUiModel.rows(") && main.contains("R.string.flex_model_picker_title"))
        check("Done persists and opens Flex setup when needed",
            main.contains("FlexUiModel.finishPicker") &&
                main.contains("AndroidFlexModelPrefs") &&
                main.contains("JumiFlexActivity::class.java"))

        // --- source contracts: Flex setup screen + custody --------------
        val activity = read("app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt") ?: ""
        check("setup screen saves the key through FlexTokenStore",
            activity.contains("FlexTokenStore.save") && activity.contains("FlexTokenStore.load") &&
                activity.contains("FlexTokenStore.hasKey") && activity.contains("FlexTokenStore.clear"))
        val normalized = activity.replace(Regex("\\s+"), " ")
        check("API key field is a masked password box",
            normalized.contains(
                "inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD"
            ))
        check("test connection only from the button tap",
            activity.contains("onTestConnectionTapped") && activity.contains("flexTest(") &&
                activity.contains(", true)"))
        check("save & use gated on a connected test",
            activity.contains("onSaveAndUseTapped") && activity.contains("connectedSignature") &&
                activity.contains("flexSaveAndUse"))
        check("remove key deletes custody",
            activity.contains("onRemoveKeyTapped") && activity.contains("flexSave(") &&
                activity.contains("false, true"))
        check("setup screen shows provider presets + free model field",
            activity.contains("FLEX_PRESET_LABELS") && activity.contains("flex_model_hint"))
        check("setup screen never logs the key", !activity.contains("Log."))
        val token = read("app/src/main/java/dev/jumi/voice/FlexTokenStore.kt") ?: ""
        check("key custody uses AndroidKeyStore AES-GCM",
            token.contains("AndroidKeyStore") && token.contains("AES/GCM/NoPadding") &&
                token.contains("KeyProperties.BLOCK_MODE_GCM"))
        check("key custody never logs", !token.contains("Log."))
        val uiModel = read("app/src/main/java/dev/jumi/voice/flex/FlexUiModel.kt") ?: ""
        val enumBlock = uiModel.substringAfter("enum class FlexModel").substringBefore("data class FlexPickerRow")
        check("picker rows contain no provider names",
            !enumBlock.contains("OpenAI") && !enumBlock.contains("Anthropic") &&
                !enumBlock.contains("Gemini") && !enumBlock.contains("DeepSeek") &&
                !enumBlock.contains("OpenRouter"))
        check("picker order is hard-coded to the 2 rows",
            uiModel.contains("listOf(FlexModel.JUMI2, FlexModel.FLEX)"))
        val strings = read("app/src/main/res/values/strings.xml") ?: ""
        check("strings carry the sheet copy",
            strings.contains(">Choose a model<") && strings.contains(">Jumi^2<") &&
                strings.contains(">Jumi Flex<") && strings.contains(">Default<") &&
                strings.contains(">Bring your API to power Jumi Harness<") &&
                strings.contains(">Done<"))
        check("strings carry the setup copy",
            strings.contains(">Jumi Flex setup<") && strings.contains(">Test connection<") &&
                strings.contains(">Save &amp; use<") && strings.contains(">Remove key<") &&
                strings.contains(">Off<") && strings.contains(">Ask<") && strings.contains(">Auto<"))
        val manifest = read("app/src/main/AndroidManifest.xml") ?: ""
        check("manifest registers the internal Flex setup activity",
            manifest.contains("android:name=\".JumiFlexActivity\"") &&
                manifest.indexOf(".JumiFlexActivity") >= 0)
        val flexManifest = manifest.substringAfter("android:name=\".JumiFlexActivity\"")
            .substringBefore("/>")
        check("Flex setup activity is not exported", flexManifest.contains("android:exported=\"false\""))

        println("flex seat: passed=$passed failed=$failed")
        if (failed > 0) {
            kotlin.system.exitProcess(1)
        }
    }
}
