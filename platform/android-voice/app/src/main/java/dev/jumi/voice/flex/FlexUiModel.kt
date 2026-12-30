package dev.jumi.voice.flex

/**
 * Pure-JVM model for the Jumi Flex model pill + "Choose a model" sheet.
 *
 * The sheet has EXACTLY two rows, in this order:
 *   1. Jumi^2    - Default
 *   2. Jumi Flex - Bring your API to power Jumi Harness
 *
 * Provider presets are never rows of this picker; they live on the Flex
 * setup screen. Product name stays Jumi Harness. No Android imports here so
 * the seat runs on the JVM in CI.
 */
enum class FlexModel(
    val id: String,
    val pillLabel: String,
    val title: String,
    val subtitle: String,
) {
    JUMI2("jumi2", "Jumi^2", "Jumi^2", "Default"),
    FLEX("flex", "Jumi Flex", "Jumi Flex", "Bring your API to power Jumi Harness"),
}

data class FlexPickerRow(
    val model: FlexModel,
    val title: String,
    val subtitle: String,
    val selected: Boolean,
    val checkmark: String,
)

/** Persistence seam for the active model choice (SharedPreferences on Android). */
interface FlexModelPrefs {
    fun activeModel(): String?

    fun saveActiveModel(id: String)
}

object FlexUiModel {
    /** Exactly the two picker rows, in the required order. */
    val ROW_ORDER: List<FlexModel> = listOf(FlexModel.JUMI2, FlexModel.FLEX)

    const val CHECKMARK = "\u2713"
    const val DEFAULT_MODEL_ID = "jumi2"

    fun fromId(id: String?): FlexModel =
        ROW_ORDER.firstOrNull { it.id == id?.trim()?.lowercase() } ?: FlexModel.JUMI2

    /** Pill label showing the active model ("Jumi^2" or "Jumi Flex"). */
    fun pillLabel(activeId: String?): String = fromId(activeId).pillLabel

    /** Rows for the sheet: exactly 2, checkmark only on the selected row. */
    fun rows(selectedId: String?): List<FlexPickerRow> {
        val selected = fromId(selectedId).id
        return ROW_ORDER.map { model ->
            val isSelected = model.id == selected
            FlexPickerRow(
                model = model,
                title = model.title,
                subtitle = model.subtitle,
                selected = isSelected,
                checkmark = if (isSelected) CHECKMARK else "",
            )
        }
    }

    /** Done tap: persist the selection and return it (pill updates from it). */
    fun finishPicker(selected: FlexModel, prefs: FlexModelPrefs): FlexModel {
        prefs.saveActiveModel(selected.id)
        return selected
    }
}

enum class FlexMode(val id: String, val label: String) {
    OFF("off", "Off"),
    ASK("ask", "Ask"),
    AUTO("auto", "Auto");

    companion object {
        /** Ask is the default: a call always needs the user's confirmation. */
        val DEFAULT: FlexMode = ASK

        fun fromId(id: String?): FlexMode =
            entries.firstOrNull { it.id == id?.trim()?.lowercase() } ?: DEFAULT
    }
}

data class FlexProviderPreset(
    val id: String,
    val label: String,
    val defaultBaseUrl: String,
    val format: String,
)

/**
 * Six provider presets. Presets only fill the base URL + request format; the
 * model name is always typed/edited by the user on the setup screen (no model
 * name is hard-coded here).
 */
val PROVIDER_PRESETS: List<FlexProviderPreset> = listOf(
    FlexProviderPreset("openai", "OpenAI", "https://api.openai.com/v1", "openai"),
    FlexProviderPreset("anthropic", "Anthropic", "https://api.anthropic.com/v1", "anthropic"),
    FlexProviderPreset(
        "google_gemini", "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta", "gemini",
    ),
    FlexProviderPreset("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "openai"),
    FlexProviderPreset("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "openai"),
    FlexProviderPreset(
        "generic", "Generic OpenAI-compatible (custom base URL)", "", "openai",
    ),
)

val FLEX_PRESETS: List<FlexProviderPreset> = PROVIDER_PRESETS
val FLEX_PRESET_LABELS: List<String> = PROVIDER_PRESETS.map { it.label }

object FlexPresets {
    val ids: List<String> = PROVIDER_PRESETS.map { it.id }

    fun byId(id: String?): FlexProviderPreset? =
        PROVIDER_PRESETS.firstOrNull { it.id == id?.trim()?.lowercase() }

    fun labels(): List<String> = PROVIDER_PRESETS.map { it.label }
}
