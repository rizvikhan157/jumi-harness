package dev.jumi.voice

import android.content.Context
import android.webkit.CookieManager
import org.json.JSONObject
import java.net.InetAddress
import java.net.URI
import java.net.URL
import javax.net.ssl.HttpsURLConnection

/**
 * Own-session host for Reach login-required channels (twitter/reddit/...).
 *
 * Performs the HTTPS GET with the app's OWN logged-in WebView cookie jar
 * (CookieManager) so cookies never leave the device and never cross into
 * Python, chat, results, logs or the egress ledger. Only page content + status
 * are returned (as JSON to the Python bridge). Private/loopback/metadata hosts
 * and non-HTTPS URLs are refused, and each redirect hop (max 3) is revalidated.
 * Login walls return needed_user + login guide; CAPTCHA/human checks pause with
 * captcha_pause_handoff_to_user and are never solved or bypassed.
 */
class AndroidReachSessionHost(private val context: Context) {

    fun open(channel: String, action: String, target: String): String {
        val safeTarget = target.trim()
        return try {
            val check = validateUrl(safeTarget)
            if (check != null) {
                return fail(check.first, check.second)
            }
            var url = safeTarget
            var hops = 0
            var code = 0
            var body = ""
            var finalUrl = url
            while (true) {
                val conn = openConnection(url)
                code = conn.responseCode
                if (code in 300..399 && hops < MAX_HOPS) {
                    val location = conn.getHeaderField("Location").orEmpty()
                    conn.disconnect()
                    if (location.isBlank()) return fail("unavailable", "redirect_without_location")
                    url = URI(url).resolve(location).toString()
                    val hopCheck = validateUrl(url)
                    if (hopCheck != null) return fail(hopCheck.first, hopCheck.second)
                    hops += 1
                    continue
                }
                finalUrl = url
                val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                body = stream?.bufferedReader(Charsets.UTF_8)?.use { reader ->
                    val buf = StringBuilder()
                    val chunk = CharArray(8192)
                    while (buf.length < MAX_BODY_CHARS) {
                        val n = reader.read(chunk)
                        if (n <= 0) break
                        buf.append(chunk, 0, n)
                    }
                    buf.toString().take(MAX_BODY_CHARS)
                }.orEmpty()
                val headerCookie = conn.getHeaderField("Set-Cookie")
                if (!headerCookie.isNullOrBlank()) {
                    // Persist refreshed session cookies into the app's own jar;
                    // the value itself is never returned or logged.
                    CookieManager.getInstance().setCookie(finalUrl, headerCookie)
                }
                conn.disconnect()
                break
            }
            when {
                code == 401 || code == 403 -> JSONObject()
                    .put("status", "login_required")
                    .put("reason", "not_logged_in")
                    .put("needs_user", "true")
                    .put("final_url", finalUrl)
                    .toString()
                code == 429 -> fail("unavailable", "rate_limited")
                code !in 200..299 -> fail("unavailable", "http_$code")
                else -> classifyBody(body, finalUrl)
            }
        } catch (t: Throwable) {
            // Network/SSL errors: honest unavailable; never include details
            // that could echo request headers or cookies.
            fail("unavailable", "session_host_error")
        }
    }

    private fun classifyBody(body: String, finalUrl: String): String {
        val lower = body.lowercase()
        val captcha = lower.contains("captcha") || lower.contains("recaptcha") ||
            lower.contains("hcaptcha") || lower.contains("verify you are human")
        if (captcha) {
            return JSONObject()
                .put("status", "human_check")
                .put("reason", "captcha_pause_handoff_to_user")
                .put("handoff", "human_check")
                .toString()
        }
        val lowerUrl = finalUrl.lowercase()
        val loginWall = lower.contains("type=\"password\"") ||
            lower.contains("name=\"password\"") ||
            lowerUrl.contains("/login") || lowerUrl.contains("/signin") ||
            lowerUrl.contains("/account/login")
        if (loginWall) {
            return JSONObject()
                .put("status", "login_required")
                .put("reason", "not_logged_in")
                .put("needs_user", "true")
                .put("final_url", finalUrl)
                .toString()
        }
        return JSONObject()
            .put("status", "success")
            .put("reason", "ok")
            .put("url", finalUrl)
            .put("html", body)
            .toString()
    }

    private fun openConnection(url: String): HttpsURLConnection {
        val conn = URL(url).openConnection() as HttpsURLConnection
        conn.requestMethod = "GET"
        conn.connectTimeout = TIMEOUT_MS
        conn.readTimeout = TIMEOUT_MS
        conn.instanceFollowRedirects = false
        conn.setRequestProperty("Accept", "text/html,application/json;q=0.9,*/*;q=0.5")
        conn.setRequestProperty(
            "User-Agent",
            "Mozilla/5.0 (Linux; Android 15; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) " +
                "Chrome/124.0 Mobile Safari/537.36 JumiHarness"
        )
        // The app's own logged-in session cookie for THIS host only. The header
        // is used transiently here and never returned or logged.
        val cookie = try {
            CookieManager.getInstance().apply { setAcceptCookie(true) }
                .getCookie(url).orEmpty()
        } catch (_: Throwable) {
            ""
        }
        if (cookie.isNotBlank()) conn.setRequestProperty("Cookie", cookie)
        return conn
    }

    /** Null when safe; (reason, token) otherwise. */
    private fun validateUrl(raw: String): Pair<String, String>? {
        if (raw.length > 2048) return "endpoint_invalid" to "url_too_long"
        val uri = try {
            URI(raw)
        } catch (_: Throwable) {
            return "endpoint_invalid" to "bad_url"
        }
        if (!uri.scheme.equals("https", ignoreCase = true)) {
            return "endpoint_invalid" to "not_https"
        }
        if (!uri.userInfo.isNullOrBlank()) return "endpoint_invalid" to "userinfo_not_allowed"
        val host = uri.host?.lowercase().orEmpty()
        if (host.isBlank()) return "endpoint_invalid" to "missing_host"
        if (uri.port != -1 && uri.port != 443) return "endpoint_invalid" to "port_not_allowed"
        if (host == "localhost" || host.endsWith(".local") || host.endsWith(".internal")) {
            return "endpoint_invalid" to "private_host"
        }
        val addresses = try {
            InetAddress.getAllByName(host)
        } catch (_: Throwable) {
            return "unavailable" to "dns_failed"
        }
        for (address in addresses) {
            if (address.isLoopbackAddress || address.isLinkLocalAddress ||
                address.isSiteLocalAddress || address.isAnyLocalAddress ||
                address.isMulticastAddress
            ) {
                return "endpoint_invalid" to "private_host"
            }
        }
        return null
    }

    private fun fail(reason: String, token: String): String =
        JSONObject().put("status", "unavailable").put("reason", token).toString()

    companion object {
        private const val TIMEOUT_MS = 12000
        private const val MAX_HOPS = 3
        private const val MAX_BODY_CHARS = 120_000
    }
}
