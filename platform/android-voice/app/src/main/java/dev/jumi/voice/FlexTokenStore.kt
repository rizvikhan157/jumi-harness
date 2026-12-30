package dev.jumi.voice

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import dev.jumi.voice.flex.FlexModelPrefs
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * User API key at rest for Jumi Flex: AES-256-GCM under an AndroidKeyStore
 * key (alias `jumi_flex_api_key_v1`), stored as Base64(IV || ciphertext+tag)
 * in the `jumi_flex` prefs. Same seated custody pattern as [RelayTokenStore].
 *
 * The plaintext key is never written to prefs, files, logs, chat, status,
 * payload preview, error text or the egress ledger. Blank field = keep the
 * saved key; [clear] removes it from custody. [load] returns "" on any
 * failure (fail-closed: the Flex call then reports api_key_missing).
 */
object FlexTokenStore {
    private const val PREFS = "jumi_flex"
    private const val KEY_API_KEY_ENC = "api_key_enc"
    private const val KEY_ALIAS = "jumi_flex_api_key_v1"
    private const val IV_BYTES = 12
    private const val GCM_TAG_BITS = 128

    @Volatile
    private var cachedKey: SecretKey? = null

    private fun secretKey(): SecretKey {
        cachedKey?.let { return it }
        val keyStore = KeyStore.getInstance("AndroidKeyStore")
        keyStore.load(null)
        val existing = keyStore.getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry
        val key = existing?.secretKey ?: run {
            val generator = KeyGenerator.getInstance(
                KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore",
            )
            generator.init(
                KeyGenParameterSpec.Builder(
                    KEY_ALIAS,
                    KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
                )
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build(),
            )
            generator.generateKey()
        }
        cachedKey = key
        return key
    }

    /** Saves the key in Keystore custody. Blank input keeps nothing changed. */
    fun save(context: Context, apiKey: String): Boolean {
        val clean = apiKey.trim()
        if (clean.isEmpty()) return false
        return try {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, secretKey())
            val iv = cipher.iv
            val sealed = cipher.doFinal(clean.toByteArray(Charsets.UTF_8))
            val blob = Base64.encodeToString(iv + sealed, Base64.NO_WRAP)
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .edit().putString(KEY_API_KEY_ENC, blob).apply()
            true
        } catch (t: Throwable) {
            false
        }
    }

    /** True when a decryptable key exists (never exposes the key itself). */
    fun hasKey(context: Context): Boolean = load(context).isNotEmpty()

    /** Decrypted key, or "" when unset/undecryptable (fail-closed). */
    fun load(context: Context): String {
        return try {
            val stored = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .getString(KEY_API_KEY_ENC, "").orEmpty()
            if (stored.isEmpty()) {
                ""
            } else {
                val sealed = Base64.decode(stored, Base64.NO_WRAP)
                if (sealed.size > IV_BYTES) {
                    val cipher = Cipher.getInstance("AES/GCM/NoPadding")
                    cipher.init(
                        Cipher.DECRYPT_MODE,
                        secretKey(),
                        GCMParameterSpec(
                            GCM_TAG_BITS,
                            sealed.copyOfRange(0, IV_BYTES),
                        ),
                    )
                    val plain = cipher.doFinal(sealed.copyOfRange(IV_BYTES, sealed.size))
                    String(plain, Charsets.UTF_8)
                } else {
                    ""
                }
            }
        } catch (t: Throwable) {
            ""
        }
    }

    /** Removes the key from custody ("Remove key"). */
    fun clear(context: Context) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit().remove(KEY_API_KEY_ENC).apply()
    }
}

/**
 * Non-secret Flex prefs: active model pill choice, provider/model/base URL
 * and Off/Ask/Auto mode. The API key lives only in [FlexTokenStore].
 */
object FlexPrefs {
    private const val PREFS = "jumi_flex"
    private const val KEY_ACTIVE_MODEL = "active_model"
    private const val KEY_FLEX_MODE = "flex_mode"
    private const val KEY_PROVIDER = "provider_id"
    private const val KEY_MODEL = "model"
    private const val KEY_BASE_URL = "base_url"
    private const val KEY_VERIFIED = "verified"

    private fun p(context: Context) = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun activeModel(context: Context): String =
        p(context).getString(KEY_ACTIVE_MODEL, "jumi2") ?: "jumi2"

    fun saveActiveModel(context: Context, id: String) {
        p(context).edit().putString(KEY_ACTIVE_MODEL, id).apply()
    }

    fun flexMode(context: Context): String =
        p(context).getString(KEY_FLEX_MODE, "ask") ?: "ask"

    fun saveFlexMode(context: Context, mode: String) {
        p(context).edit().putString(KEY_FLEX_MODE, mode).apply()
    }

    fun providerId(context: Context): String =
        p(context).getString(KEY_PROVIDER, "openai") ?: "openai"

    fun model(context: Context): String = p(context).getString(KEY_MODEL, "") ?: ""

    fun baseUrl(context: Context): String = p(context).getString(KEY_BASE_URL, "") ?: ""

    fun saveConfig(context: Context, providerId: String, model: String, baseUrl: String) {
        p(context).edit()
            .putString(KEY_PROVIDER, providerId)
            .putString(KEY_MODEL, model)
            .putString(KEY_BASE_URL, baseUrl)
            .apply()
    }

    fun verified(context: Context): Boolean =
        p(context).getBoolean(KEY_VERIFIED, false)

    fun saveVerified(context: Context, verified: Boolean) {
        p(context).edit().putBoolean(KEY_VERIFIED, verified).apply()
    }
}

/** SharedPreferences-backed [FlexModelPrefs] for the picker Done button. */
class AndroidFlexModelPrefs(private val context: Context) : FlexModelPrefs {
    override fun activeModel(): String? = FlexPrefs.activeModel(context)

    override fun saveActiveModel(id: String) {
        FlexPrefs.saveActiveModel(context, id)
    }
}
