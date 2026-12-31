package dev.jumi.voice

import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.text.InputType
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import dev.jumi.voice.flex.FlexMode
import dev.jumi.voice.flex.FlexModel
import dev.jumi.voice.flex.FlexUiModel
import dev.jumi.voice.flex.FLEX_PRESETS
import dev.jumi.voice.flex.FLEX_PRESET_LABELS
import kotlin.concurrent.thread

/**
 * Jumi Flex setup screen: connect whichever API provider the user wishes.
 *
 * - Provider presets only fill the base URL + request format
 *   (OpenAI / Anthropic / Google Gemini / DeepSeek / OpenRouter / Generic
 *   OpenAI-compatible custom base URL). The model name is a free editable
 *   field - no model name is hard-coded or locked.
 * - The API key is a masked password box saved into Android Keystore custody
 *   ([FlexTokenStore]). Blank keeps the previously saved key; "Remove key"
 *   deletes it from custody. The key is never logged, echoed in status,
 *   written to prefs files, payload preview or the egress ledger.
 * - "Test connection" sends one light request ONLY on this button tap and
 *   shows an honest status (connected / auth_failed / network_failed /
 *   endpoint_invalid / model_not_found / api_key_missing). "Save & use" is
 *   enabled only after a connected test for the exact provider+model+URL.
 */
class JumiFlexActivity : AppCompatActivity() {

    private var providerSpinner: Spinner? = null
    private var modeSpinner: Spinner? = null
    private var modelInput: EditText? = null
    private var baseUrlInput: EditText? = null
    private var keyInput: EditText? = null
    private var statusView: TextView? = null
    private var testButton: Button? = null
    private var saveAndUseButton: Button? = null
    private var removeKeyButton: Button? = null
    private var keyVisibilityButton: Button? = null
    private var modelErrorView: TextView? = null
    private var baseUrlErrorView: TextView? = null

    @Volatile
    private var testing = false

    @Volatile
    private var keyVisible = false

    @Volatile
    private var connected = false

    @Volatile
    private var connectedSignature = ""

    private val transport: ChaquopyVoiceTransport? by lazy {
        try {
            ChaquopyVoiceTransport().takeIf { it.isReady() }
        } catch (t: Throwable) {
            null
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        buildUi()
        loadSavedConfig()
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun buildUi() {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(20), dp(20), dp(20))
            setBackgroundColor(ContextCompat.getColor(context, R.color.jumi_background))
        }
        val title = TextView(this).apply {
            text = getString(R.string.flex_setup_title)
            textSize = 22f
            setTextColor(ContextCompat.getColor(context, R.color.jumi_text))
        }
        root.addView(title)

        root.addView(fieldLabel(getString(R.string.flex_provider_label)))
        providerSpinner = Spinner(this).apply {
            minimumHeight = dp(48)
            adapter = ArrayAdapter(
                this@JumiFlexActivity,
                android.R.layout.simple_spinner_dropdown_item,
                FLEX_PRESET_LABELS,
            )
            onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
                private var first = true
                override fun onItemSelected(
                    parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long,
                ) {
                    if (first) {
                        first = false
                        return
                    }
                    val preset = FLEX_PRESETS.getOrNull(position) ?: return
                    // Presets only fill base URL + format; model stays user-typed.
                    baseUrlInput?.setText(preset.defaultBaseUrl)
                    markDisconnected()
                }

                override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
            }
        }
        root.addView(providerSpinner)

        root.addView(fieldLabel(getString(R.string.flex_model_label)))
        modelInput = EditText(this).apply {
            hint = getString(R.string.flex_model_hint)
            minHeight = dp(52)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            textSize = 16f
            setTextColor(ContextCompat.getColor(context, R.color.jumi_text))
            setHintTextColor(ContextCompat.getColor(context, R.color.jumi_text_muted))
        }
        root.addView(modelInput)
        modelErrorView = fieldError()
        root.addView(modelErrorView)

        root.addView(fieldLabel(getString(R.string.flex_base_url_label)))
        baseUrlInput = EditText(this).apply {
            hint = getString(R.string.flex_base_url_hint)
            minHeight = dp(52)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            textSize = 15f
            setTextColor(ContextCompat.getColor(context, R.color.jumi_text))
            setHintTextColor(ContextCompat.getColor(context, R.color.jumi_text_muted))
        }
        root.addView(baseUrlInput)
        baseUrlErrorView = fieldError()
        root.addView(baseUrlErrorView)

        root.addView(fieldLabel(getString(R.string.flex_api_key_label)))
        keyInput = EditText(this).apply {
            hint = getString(R.string.flex_api_key_hint)
            minHeight = dp(52)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            textSize = 16f
            setSingleLine(true)
            setTextColor(ContextCompat.getColor(context, R.color.jumi_text))
            setHintTextColor(ContextCompat.getColor(context, R.color.jumi_text_muted))
        }
        root.addView(keyInput)
        root.addView(hintText(getString(R.string.flex_api_key_note)))
        keyVisibilityButton = Button(this).apply {
            text = getString(R.string.flex_key_show)
            contentDescription = getString(R.string.flex_key_toggle_desc)
            minimumHeight = dp(48)
            setOnClickListener { toggleKeyVisibility() }
        }
        root.addView(keyVisibilityButton)

        root.addView(fieldLabel(getString(R.string.flex_mode_label)))
        modeSpinner = Spinner(this).apply {
            minimumHeight = dp(48)
            adapter = ArrayAdapter(
                this@JumiFlexActivity,
                android.R.layout.simple_spinner_dropdown_item,
                FlexMode.entries.map { it.label },
            )
            onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
                override fun onItemSelected(
                    parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long,
                ) {
                    val mode = FlexMode.entries.getOrNull(position) ?: FlexMode.DEFAULT
                    FlexPrefs.saveFlexMode(this@JumiFlexActivity, mode.id)
                    thread(name = "jumi-flex-mode") {
                        transport?.flexSetMode(mode.id)
                    }
                }

                override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
            }
        }
        root.addView(modeSpinner)
        root.addView(hintText(getString(R.string.flex_mode_hint)))

        statusView = TextView(this).apply {
            text = getString(R.string.flex_status_idle)
            textSize = 15f
            setPadding(dp(16), dp(14), dp(16), dp(14))
            setTextColor(ContextCompat.getColor(context, R.color.jumi_text))
            background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = dp(18).toFloat()
                setColor(ContextCompat.getColor(context, R.color.jumi_surface_raised))
                setStroke(dp(1), ContextCompat.getColor(context, R.color.jumi_border))
            }
        }
        root.addView(statusView)
        root.addView(TextView(this).apply { text = ""; height = dp(10) })

        testButton = Button(this).apply {
            text = getString(R.string.flex_test_button)
            minimumHeight = dp(48)
            setOnClickListener { onTestConnectionTapped() }
        }
        root.addView(testButton)

        saveAndUseButton = Button(this).apply {
            text = getString(R.string.flex_save_and_use_button)
            minimumHeight = dp(48)
            isEnabled = false
            setOnClickListener { onSaveAndUseTapped() }
        }
        root.addView(saveAndUseButton)

        removeKeyButton = Button(this).apply {
            text = getString(R.string.flex_remove_key_button)
            minimumHeight = dp(48)
            setOnClickListener { onRemoveKeyTapped() }
        }
        root.addView(removeKeyButton)

        setContentView(ScrollView(this).apply { addView(root) })
    }

    private fun fieldLabel(text: String): TextView = TextView(this).apply {
        this.text = text
        textSize = 14f
        setPadding(0, dp(14), 0, dp(4))
        setTextColor(ContextCompat.getColor(context, R.color.jumi_text_muted))
    }

    private fun hintText(text: String): TextView = TextView(this).apply {
        this.text = text
        textSize = 12f
        setTextColor(ContextCompat.getColor(context, R.color.jumi_text_muted))
    }

    /** Inline field error shown directly under its field (empty = hidden). */
    private fun fieldError(): TextView = TextView(this).apply {
        text = ""
        textSize = 12f
        visibility = View.GONE
        setPadding(0, dp(4), 0, 0)
        setTextColor(ContextCompat.getColor(context, R.color.jumi_danger_red))
    }

    private fun setFieldError(view: TextView?, message: String) {
        view?.text = message
        view?.visibility = if (message.isBlank()) View.GONE else View.VISIBLE
    }

    private fun toggleKeyVisibility() {
        keyVisible = !keyVisible
        keyInput?.inputType = if (keyVisible) {
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
        } else {
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        keyInput?.selectionEnd?.let { end ->
            if (end >= 0) keyInput?.setSelection(minOf(end, keyInput?.text?.length ?: 0))
        }
        keyVisibilityButton?.text = getString(
            if (keyVisible) R.string.flex_key_hide else R.string.flex_key_show
        )
    }

    /** Client-side form hints; the Python side stays authoritative. */
    private fun validateForm(): Boolean {
        val model = modelInput?.text?.toString().orEmpty().trim()
        var ok = true
        if (model.isEmpty()) {
            setFieldError(modelErrorView, getString(R.string.flex_error_model_required))
            ok = false
        } else if (!Regex("[A-Za-z0-9][A-Za-z0-9._:/\\-]{0,119}").matches(model)) {
            setFieldError(modelErrorView, getString(R.string.flex_error_model_chars))
            ok = false
        } else {
            setFieldError(modelErrorView, "")
        }
        val presetDefault = FLEX_PRESETS.getOrNull(
            providerSpinner?.selectedItemPosition ?: 0
        )?.defaultBaseUrl.orEmpty()
        val baseUrl = baseUrlInput?.text?.toString().orEmpty().trim().ifEmpty { presetDefault }
        val lowerHost = baseUrl.lowercase()
        val badHost = listOf(
            "http://", "https://localhost", "https://127.", "https://10.",
            "https://192.168.", "https://172.16.", "https://169.254.",
            "@", " ",
        ).any { lowerHost.contains(it) }
        if (!baseUrl.startsWith("https://") || badHost) {
            setFieldError(baseUrlErrorView, getString(R.string.flex_error_base_url))
            ok = false
        } else {
            setFieldError(baseUrlErrorView, "")
        }
        return ok
    }

    private fun loadSavedConfig() {
        val savedProvider = FlexPrefs.providerId(this)
        val index = FLEX_PRESETS.indexOfFirst { it.id == savedProvider }.coerceAtLeast(0)
        providerSpinner?.setSelection(index, false)
        val presetDefault = FLEX_PRESETS.getOrNull(index)?.defaultBaseUrl.orEmpty()
        modelInput?.setText(FlexPrefs.model(this))
        baseUrlInput?.setText(FlexPrefs.baseUrl(this).ifBlank { presetDefault })
        val modeIndex = FlexMode.entries.indexOfFirst {
            it.id == FlexPrefs.flexMode(this)
        }.coerceAtLeast(0)
        modeSpinner?.setSelection(modeIndex, false)
        thread(name = "jumi-flex-status") {
            val map = transport?.flexStatus() ?: return@thread
            runOnUiThread {
                if (map["provider_id"].orEmpty().isNotBlank()) {
                    val idx = FLEX_PRESETS.indexOfFirst { it.id == map["provider_id"] }
                    if (idx >= 0) providerSpinner?.setSelection(idx, false)
                }
                if (map["model"].orEmpty().isNotBlank() && modelInput?.text.isNullOrBlank()) {
                    modelInput?.setText(map["model"].orEmpty())
                }
                val base = map["base_url"].orEmpty()
                if (base.isNotBlank() && baseUrlInput?.text.isNullOrBlank()) {
                    baseUrlInput?.setText(base)
                }
            }
        }
    }

    private fun currentProviderId(): String {
        val position = providerSpinner?.selectedItemPosition ?: 0
        return FLEX_PRESETS.getOrNull(position)?.id ?: "openai"
    }

    private fun currentSignature(): String =
        currentProviderId() + "|" + modelInput?.text?.toString().orEmpty().trim() + "|" +
            baseUrlInput?.text?.toString().orEmpty().trim()

    private fun markDisconnected() {
        connected = false
        connectedSignature = ""
        saveAndUseButton?.isEnabled = false
    }

    private fun setStatus(text: String) {
        statusView?.text = text
    }

    private fun statusLabel(status: String): String = when (status) {
        "connected" -> getString(R.string.flex_status_connected)
        "auth_failed" -> getString(R.string.flex_status_auth_failed)
        "network_failed" -> getString(R.string.flex_status_network_failed)
        "endpoint_invalid" -> getString(R.string.flex_status_endpoint_invalid)
        "model_not_found" -> getString(R.string.flex_status_model_not_found)
        "api_key_missing" -> getString(R.string.flex_status_api_key_missing)
        "runtime_not_loaded" -> getString(R.string.flex_status_runtime_unavailable)
        else -> status
    }

    /** One light test request, ONLY from this user tap. */
    private fun onTestConnectionTapped() {
        if (testing) return
        if (!validateForm()) return
        val provider = currentProviderId()
        val model = modelInput?.text?.toString().orEmpty().trim()
        val baseUrl = baseUrlInput?.text?.toString().orEmpty().trim()
        // Blank key field keeps the saved key from Keystore custody.
        val typedKey = keyInput?.text?.toString().orEmpty().trim()
        val transientKey = typedKey.ifEmpty { FlexTokenStore.load(this) }
        markDisconnected()
        testing = true
        testButton?.isEnabled = false
        setStatus(getString(R.string.flex_status_testing))
        thread(name = "jumi-flex-test") {
            val map = try {
                transport?.flexTest(provider, model, baseUrl, transientKey, true)
                    ?: mapOf("status" to "runtime_not_loaded", "connected" to "false")
            } catch (t: Throwable) {
                mapOf("status" to "network_failed", "connected" to "false")
            }
            val status = map["status"].orEmpty().ifEmpty { "network_failed" }
            val ok = status == "connected" && map["connected"].orEmpty() == "true"
            runOnUiThread {
                testing = false
                testButton?.isEnabled = true
                connected = ok
                connectedSignature = if (ok) currentSignature() else ""
                setStatus(statusLabel(status))
                saveAndUseButton?.isEnabled = ok && currentSignature() == connectedSignature
            }
        }
    }

    /** Only reachable after a connected test for the exact provider/model/URL. */
    private fun onSaveAndUseTapped() {
        if (!validateForm()) return
        val provider = currentProviderId()
        val model = modelInput?.text?.toString().orEmpty().trim()
        val baseUrl = baseUrlInput?.text?.toString().orEmpty().trim()
        if (!connected || currentSignature() != connectedSignature) {
            markDisconnected()
            setStatus(getString(R.string.flex_status_need_test))
            return
        }
        val typedKey = keyInput?.text?.toString().orEmpty().trim()
        var keyPresent = FlexTokenStore.hasKey(this)
        if (typedKey.isNotEmpty()) {
            keyPresent = FlexTokenStore.save(this, typedKey)
            keyInput?.setText("")
        }
        val mode = FlexMode.fromId(FlexPrefs.flexMode(this)).id
        FlexPrefs.saveConfig(this, provider, model, baseUrl)
        FlexPrefs.saveFlexMode(this, mode)
        setStatus(getString(R.string.flex_status_saving))
        thread(name = "jumi-flex-save") {
            val t = transport
            if (t == null) {
                runOnUiThread { setStatus(statusLabel("runtime_not_loaded")) }
                return@thread
            }
            val saved = t.flexSave(provider, model, baseUrl, keyPresent, false)
            t.flexSetMode(mode)
            val used = if (saved["ok"] == "true") {
                t.flexSaveAndUse(mode)
            } else {
                mapOf("ok" to "false", "reason" to saved["reason"].orEmpty())
            }
            val ok = used["ok"] == "true"
            if (ok) {
                FlexUiModel.finishPicker(FlexModel.FLEX, AndroidFlexModelPrefs(this))
                FlexPrefs.saveVerified(this, true)
            }
            runOnUiThread {
                if (ok) {
                    setStatus(getString(R.string.flex_status_saved_active))
                    finish()
                } else {
                    FlexPrefs.saveVerified(this, false)
                    setStatus(getString(R.string.flex_status_save_failed) + " " + used["reason"].orEmpty())
                }
            }
        }
    }

    private fun onRemoveKeyTapped() {
        // Destructive custody action: always needs an explicit confirmation.
        val hadKey = FlexTokenStore.hasKey(this) || FlexPrefs.verified(this)
        if (!hadKey) {
            Toast.makeText(this, R.string.flex_status_key_removed, Toast.LENGTH_SHORT).show()
            return
        }
        androidx.appcompat.app.AlertDialog.Builder(this)
            .setTitle(R.string.flex_remove_key_title)
            .setMessage(R.string.flex_remove_key_message)
            .setNegativeButton(R.string.chat_cancel, null)
            .setPositiveButton(R.string.flex_remove_key_confirm) { _, _ ->
                performRemoveKey()
            }
            .show()
    }

    private fun performRemoveKey() {
        FlexTokenStore.clear(this)
        FlexPrefs.saveVerified(this, false)
        keyInput?.setText("")
        markDisconnected()
        setStatus(getString(R.string.flex_status_key_removed))
        Toast.makeText(this, R.string.flex_status_key_removed, Toast.LENGTH_SHORT).show()
        val provider = currentProviderId()
        val model = modelInput?.text?.toString().orEmpty().trim()
        val baseUrl = baseUrlInput?.text?.toString().orEmpty().trim()
        thread(name = "jumi-flex-remove") {
            transport?.flexSave(provider, model, baseUrl, false, true)
        }
    }
}
