package dev.jumi.voice.pocketruntime

/**
 * Pure-JVM strict contract for the untrusted-code isolated runner.
 *
 * The Python side validates the same request; this is defence-in-depth for the
 * Android isolatedProcess boundary and is unit-testable off-device without any
 * Android or JSON dependency (the service parses JSON and passes maps here).
 */
object PocketIsolatedRunnerContract {
    const val CONTRACT_VERSION = 1
    const val HOST_CI_ISOLATION_LEVEL =
        "host_ci_separate_process_disposable_copy_rlimit_env_scrub_interpreter_audit"
    const val ANDROID_ISOLATION_LEVEL =
        "android_isolated_process_service_no_permissions_no_app_private_access"
    const val ANDROID_UNAVAILABLE_REASON = "android_isolated_runner_unavailable"

    val TOOLCHAINS: Set<String> = setOf("python_unittest", "python_pytest", "python_script", "node_test")
    val ANDROID_HOSTED_TOOLCHAINS: Set<String> = setOf("python_unittest", "python_pytest", "python_script")
    val ALLOWED_KEYS: Set<String> = setOf(
        "snapshot_ref", "toolchain", "argv", "timeout_seconds", "max_cpu_seconds",
        "max_memory_mb", "max_log_bytes", "network_policy"
    )

    private val SNAPSHOT_RE = Regex("^[0-9a-f]{8,32}$")
    private val SHELL_META = Regex("[;&|`$<>(){}\\[\\]\\\\\"'\\n\\r\\u0000]")
    private val SAFE_TOKEN = Regex("^[A-Za-z0-9_./*:@+=-]+$")
    private val PYTHON_PROG = Regex("^python(?:3(?:\\.\\d+)?)?$")
    private val REL_SCRIPT = Regex("^[A-Za-z0-9_][A-Za-z0-9_./-]*\\.(?:py|js|mjs|cjs)$")

    data class Validation(val ok: Boolean, val reason: String)

    private fun ok() = Validation(true, "ok")
    private fun bad(reason: String) = Validation(false, reason)

    private fun isInt(value: Any?): Boolean = value is Int || value is Long || value is Short

    private fun intOrNull(value: Any?): Long? {
        if (value is Boolean) return null
        if (isInt(value)) return (value as Number).toLong()
        return null
    }

    private fun validRelative(value: String): Boolean {
        if (value.isEmpty() || value.contains("\\") || value.startsWith("/") || !SAFE_TOKEN.matches(value)) return false
        val parts = value.split("/")
        return parts.none { it.isEmpty() || it == "." || it == ".." }
    }

    private fun programAllowed(program: String, toolchain: String): Boolean {
        val base = program.substringAfterLast('/')
        return if (toolchain.startsWith("node")) {
            base == "node"
        } else {
            PYTHON_PROG.matches(base)
        }
    }

    fun validateArgv(argv: List<String>, toolchain: String): Validation {
        if (argv.isEmpty() || argv.size > 64) return bad("argv_length")
        for (token in argv) {
            if (token.isEmpty() || token.length > 512) return bad("argv_item_invalid")
            if (SHELL_META.containsMatchIn(token) || token.any { it.isWhitespace() }) {
                return bad("shell_metacharacters_rejected")
            }
            if (!SAFE_TOKEN.matches(token) && token != "-") return bad("argv_token_not_allowlisted")
        }
        val program = argv[0]
        val rest = argv.drop(1)
        if (!programAllowed(program, toolchain)) return bad("program_not_allowlisted")
        for (token in rest) {
            if (token.startsWith("/")) return bad("absolute_path_rejected")
            if (token == ".." || token.contains("/../") || token.endsWith("/..") || token.startsWith("../")) {
                return bad("path_traversal_rejected")
            }
        }
        return when (toolchain) {
            "python_unittest" -> {
                if (rest.size < 4 || rest[0] != "-m" || rest[1] != "unittest" || rest[2] != "discover") {
                    return bad("python_unittest_shape")
                }
                for (token in rest.drop(3)) {
                    if (token.startsWith("-")) {
                        if (token !in setOf("-s", "-p", "-t", "-v", "-q", "-k", "-f")) {
                            return bad("python_unittest_flag_not_allowlisted")
                        }
                    } else if (!validRelative(token) && !Regex("^test_[A-Za-z0-9_.*-]*\\.py$").matches(token)) {
                        return bad("python_unittest_target_not_allowlisted")
                    }
                }
                ok()
            }
            "python_pytest" -> {
                if (rest.size < 2 || rest[0] != "-m" || rest[1] != "pytest") return bad("python_pytest_shape")
                for (token in rest.drop(2)) {
                    if (token.startsWith("-")) {
                        if (token !in setOf("-q", "-p", "-x", "-v", "-k", "--tb=short")) {
                            return bad("python_pytest_flag_not_allowlisted")
                        }
                    } else if (!validRelative(token)) {
                        return bad("python_pytest_target_not_allowlisted")
                    }
                }
                ok()
            }
            "python_script" -> {
                if (rest.isEmpty()) return bad("python_script_missing_script")
                val script = rest[0]
                if (script.startsWith("-") || !REL_SCRIPT.matches(script) || !script.endsWith(".py")) {
                    return bad("python_script_not_allowlisted")
                }
                if (rest.drop(1).any { it.startsWith("-") }) return bad("python_script_flags_not_allowlisted")
                ok()
            }
            "node_test" -> {
                if (rest.isEmpty()) return bad("node_missing_args")
                if (rest[0] == "--test") {
                    for (token in rest.drop(1)) {
                        if (token.startsWith("-")) {
                            if (token !in setOf("--test-isolation=none", "--test-reporter=spec")) {
                                return bad("node_test_flag_not_allowlisted")
                            }
                        } else if (!validRelative(token)) {
                            return bad("node_test_target_not_allowlisted")
                        }
                    }
                    ok()
                } else {
                    val script = rest[0]
                    if (!REL_SCRIPT.matches(script) || !Regex("\\.(?:js|mjs|cjs)$").containsMatchIn(script)) {
                        return bad("node_script_not_allowlisted")
                    }
                    if (rest.drop(1).any { it.startsWith("-") }) return bad("node_script_flags_not_allowlisted")
                    ok()
                }
            }
            else -> bad("toolchain_not_allowlisted")
        }
    }

    /** Validate a parsed request (scalars + argv) with strict types and ranges. */
    fun validate(request: Map<String, Any?>, argv: List<String>): Validation {
        val unknown = request.keys.filter { it !in ALLOWED_KEYS }
        if (unknown.isNotEmpty()) return bad("unknown_request_field")
        val snapshot = request["snapshot_ref"]
        if (snapshot !is String || !SNAPSHOT_RE.matches(snapshot)) return bad("invalid_value")
        val toolchain = request["toolchain"]
        if (toolchain !is String || toolchain !in TOOLCHAINS) return bad("invalid_value")
        for (key in listOf("timeout_seconds", "max_cpu_seconds", "max_memory_mb", "max_log_bytes")) {
            if (!request.containsKey(key)) continue
            val raw = request[key]
            val asLong = intOrNull(raw) ?: return bad("invalid_type")
            val min: Long
            val max: Long
            when (key) {
                "timeout_seconds", "max_cpu_seconds" -> { min = 1; max = 120 }
                "max_memory_mb" -> { min = 32; max = 1024 }
                else -> { min = 1024; max = 131072 }
            }
            if (asLong < min || asLong > max) return bad("invalid_value")
        }
        val network = request["network_policy"]
        if (network != null && network != "denied") return bad("invalid_value")
        return validateArgv(argv, toolchain)
    }

    fun timeoutMillis(timeoutSeconds: Int): Long = timeoutSeconds.coerceIn(1, 120) * 1000L

    private fun jstr(value: String): String {
        val sb = StringBuilder("\"")
        for (ch in value) {
            when (ch) {
                '\\' -> sb.append("\\\\")
                '"' -> sb.append("\\\"")
                '\n' -> sb.append("\\n")
                '\r' -> sb.append("\\r")
                '\t' -> sb.append("\\t")
                else -> if (ch.code < 0x20) sb.append(String.format("\\u%04x", ch.code)) else sb.append(ch)
            }
        }
        sb.append("\"")
        return sb.toString()
    }

    fun isolationReportJson(boundaryInstalled: Boolean, pythonRuntimeAvailable: Boolean): String {
        val caps = "{" +
            "\"python_unittest\":$pythonRuntimeAvailable," +
            "\"python_pytest\":$pythonRuntimeAvailable," +
            "\"python_script\":$pythonRuntimeAvailable," +
            "\"node_test\":false}"
        return "{" +
            "\"isolation_level\":${jstr(ANDROID_ISOLATION_LEVEL)}," +
            "\"boundary\":\"android:isolatedProcess=true service\"," +
            "\"boundary_installed\":$boundaryInstalled," +
            "\"unique_uid_no_permissions\":true," +
            "\"no_internet_permission\":true," +
            "\"app_private_storage_access\":false," +
            "\"capabilities\":$caps}"
    }

    private val SECRET_PATTERNS = listOf(
        Regex("\\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\\b", RegexOption.IGNORE_CASE),
        Regex("\\bgithub_pat_[A-Za-z0-9_]{20,}\\b", RegexOption.IGNORE_CASE),
        Regex("\\bsk-[A-Za-z0-9_-]{16,}\\b", RegexOption.IGNORE_CASE),
        Regex("\\bAKIA[0-9A-Z]{16}\\b"),
        Regex("\\bxox[baprs]-[A-Za-z0-9-]{10,}\\b", RegexOption.IGNORE_CASE),
        Regex("(?i)\\bbearer\\s+[A-Za-z0-9._-]{6,}"),
        Regex("(?i)\\b(?:password|passwd|secret|token|api[_-]?key|credential|authorization)\\b\\s*[:=]\\s*['\"]?[^\\s'\";,]{3,}")
    )

    fun scrub(text: String, maxChars: Int = 32768): String {
        var value = text
        for (pattern in SECRET_PATTERNS) value = pattern.replace(value, "[REDACTED]")
        return if (maxChars > 0 && value.length > maxChars) value.substring(0, maxChars) else value
    }

    fun clip(text: String, maxBytes: Int): String {
        val bytes = text.toByteArray(Charsets.UTF_8)
        if (bytes.size <= maxBytes) return text
        return String(bytes, 0, maxBytes, Charsets.UTF_8)
    }

    fun blockedResultJson(reason: String, toolchain: String = "", cleanupOk: Boolean = false): String {
        return "{" +
            "\"contract_version\":$CONTRACT_VERSION," +
            "\"status\":${jstr("blocked:$reason")}," +
            "\"exit_code\":null," +
            "\"duration_seconds\":0.0," +
            "\"setup_seconds\":0.0," +
            "\"total_seconds\":0.0," +
            "\"stdout_log\":\"\"," +
            "\"stderr_log\":${jstr(reason)}," +
            "\"timed_out\":false," +
            "\"killed_by_switch\":false," +
            "\"network_allowed\":false," +
            "\"network_isolation\":\"isolated_process_no_internet_permission\"," +
            "\"isolation_level\":${jstr(ANDROID_ISOLATION_LEVEL)}," +
            "\"toolchain\":${jstr(toolchain)}," +
            "\"proposed_diffs\":[]," +
            "\"denied_attempts\":{}," +
            "\"cleanup\":{\"disposable_workspace_removed\":$cleanupOk,\"runner_scratch_removed\":$cleanupOk}," +
            "\"schema_version\":$CONTRACT_VERSION}"
    }

    fun timedOutResultJson(toolchain: String = ""): String {
        return "{" +
            "\"contract_version\":$CONTRACT_VERSION," +
            "\"status\":\"timed_out\"," +
            "\"exit_code\":null," +
            "\"duration_seconds\":0.0," +
            "\"setup_seconds\":0.0," +
            "\"total_seconds\":0.0," +
            "\"stdout_log\":\"\"," +
            "\"stderr_log\":\"timeout_kill_isolated_process\"," +
            "\"timed_out\":true," +
            "\"killed_by_switch\":false," +
            "\"network_allowed\":false," +
            "\"network_isolation\":\"isolated_process_no_internet_permission\"," +
            "\"isolation_level\":${jstr(ANDROID_ISOLATION_LEVEL)}," +
            "\"toolchain\":${jstr(toolchain)}," +
            "\"proposed_diffs\":[]," +
            "\"denied_attempts\":{}," +
            "\"cleanup\":{\"disposable_workspace_removed\":false,\"runner_scratch_removed\":false}," +
            "\"schema_version\":$CONTRACT_VERSION}"
    }
}
