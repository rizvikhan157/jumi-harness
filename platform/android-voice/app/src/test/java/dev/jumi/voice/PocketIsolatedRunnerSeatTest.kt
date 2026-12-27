package dev.jumi.voice

import dev.jumi.voice.pocketruntime.PocketIsolatedRunnerContract
import java.io.File

/**
 * Off-device seat for the untrusted-code isolated runner boundary.
 *
 * Pure-JVM checks of the strict runner contract schema plus source contracts
 * that keep the android:isolatedProcess service, manifest flags, kill switch,
 * timeout and Python bridge wiring attached. No device behaviour is claimed
 * from this test; the APK build proves the Android service compiles.
 */
object PocketIsolatedRunnerSeatTest {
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

    private fun read(path: String): String = File(path).takeIf { it.isFile }?.readText() ?: ""

    @JvmStatic
    fun main(args: Array<String>) {
        val c = PocketIsolatedRunnerContract
        val py = "python3"
        val base = mapOf<String, Any?>("snapshot_ref" to "abcdef123456", "timeout_seconds" to 30)

        // -- strict contract: accepted allowlisted commands ------------------
        check(
            "accept python_unittest",
            c.validate(
                base + mapOf("toolchain" to "python_unittest"),
                listOf(py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")
            ).ok
        )
        check(
            "accept python_pytest",
            c.validate(
                base + mapOf("toolchain" to "python_pytest"),
                listOf(py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests")
            ).ok
        )
        check(
            "accept python_script",
            c.validate(base + mapOf("toolchain" to "python_script"), listOf(py, "app.py")).ok
        )
        check(
            "accept node --test schema",
            c.validate(
                base + mapOf("toolchain" to "node_test"),
                listOf("node", "--test", "a.test.js")
            ).ok
        )
        check(
            "accept node file schema",
            c.validate(base + mapOf("toolchain" to "node_test"), listOf("node", "a.test.js")).ok
        )

        // -- strict contract: rejected adversarial shapes --------------------
        check(
            "reject shell program",
            !c.validate(base + mapOf("toolchain" to "python_script"), listOf("bash", "-c", "ls")).ok
        )
        check(
            "reject shell metacharacters",
            !c.validate(base + mapOf("toolchain" to "python_script"), listOf(py, "app.py;rm -rf /")).ok
        )
        check(
            "reject python -c",
            !c.validate(base + mapOf("toolchain" to "python_script"), listOf(py, "-c", "print(1)")).ok
        )
        check(
            "reject node -e",
            !c.validate(base + mapOf("toolchain" to "node_test"), listOf("node", "-e", "1")).ok
        )
        check(
            "reject absolute path argument",
            !c.validate(base + mapOf("toolchain" to "python_script"), listOf(py, "/etc/passwd")).ok
        )
        check(
            "reject path traversal",
            !c.validate(base + mapOf("toolchain" to "python_script"), listOf(py, "../app.py")).ok
        )
        check(
            "reject network policy allowed",
            !c.validate(
                base + mapOf("toolchain" to "python_script", "network_policy" to "allowed"),
                listOf(py, "app.py")
            ).ok
        )
        check(
            "reject unknown field",
            !c.validate(
                base + mapOf("toolchain" to "python_script", "shell" to true),
                listOf(py, "app.py")
            ).ok
        )
        check(
            "reject bad snapshot ref",
            !c.validate(
                base + mapOf("snapshot_ref" to "../escape", "toolchain" to "python_script"),
                listOf(py, "app.py")
            ).ok
        )
        check(
            "reject timeout out of range",
            !c.validate(
                base + mapOf("timeout_seconds" to 999, "toolchain" to "python_script"),
                listOf(py, "app.py")
            ).ok
        )
        check(
            "reject boolean timeout",
            !c.validate(
                base + mapOf("timeout_seconds" to true, "toolchain" to "python_script"),
                listOf(py, "app.py")
            ).ok
        )

        // -- platform truth ---------------------------------------------------
        check(
            "host and android isolation levels are distinct and labelled",
            c.HOST_CI_ISOLATION_LEVEL != c.ANDROID_ISOLATION_LEVEL &&
                c.ANDROID_ISOLATION_LEVEL ==
                "android_isolated_process_service_no_permissions_no_app_private_access"
        )
        check(
            "android hosts python toolchains only; node is not hosted",
            c.ANDROID_HOSTED_TOOLCHAINS.contains("python_unittest") &&
                c.ANDROID_HOSTED_TOOLCHAINS.contains("python_pytest") &&
                !c.ANDROID_HOSTED_TOOLCHAINS.contains("node_test")
        )
        check("timeout millis clamped", c.timeoutMillis(999) == 120_000L && c.timeoutMillis(0) == 1000L)
        check(
            "scrub redacts token",
            c.scrub("token=ghp_" + "A".repeat(32)).contains("[REDACTED]")
        )
        check("clip bounds output", c.clip("abcdef", 3) == "abc")
        val blocked = c.blockedResultJson("android_isolated_toolchain_unavailable:node_test", "node_test", true)
        check(
            "blocked result carries honest status/isolation/cleanup",
            blocked.contains("blocked:android_isolated_toolchain_unavailable:node_test") &&
                blocked.contains(c.ANDROID_ISOLATION_LEVEL) &&
                blocked.contains("\"disposable_workspace_removed\":true")
        )
        check(
            "timed out result is honest",
            c.timedOutResultJson().contains("\"timed_out\":true")
        )
        check(
            "isolation report capabilities mark node false",
            c.isolationReportJson(true, true).contains("\"node_test\":false") &&
                c.isolationReportJson(true, true).contains(c.ANDROID_ISOLATION_LEVEL)
        )

        // -- source contracts: manifest + Kotlin wiring ----------------------
        val manifest = read("app/src/main/AndroidManifest.xml")
        val nameIdx = manifest.indexOf("android:name=\".pocketruntime.PocketIsolatedRunnerService\"")
        val startIdx = if (nameIdx >= 0) manifest.lastIndexOf("<service", nameIdx) else -1
        val endIdx = if (nameIdx >= 0) manifest.indexOf("/>", nameIdx) else -1
        val serviceBlock = if (startIdx >= 0 && endIdx > startIdx) {
            manifest.substring(startIdx, endIdx + 2)
        } else ""
        check("manifest declares isolated runner service", nameIdx >= 0)
        check("service is isolatedProcess", serviceBlock.contains("android:isolatedProcess=\"true\""))
        check("service is not exported", serviceBlock.contains("android:exported=\"false\""))
        check(
            "service declares no permission of its own",
            !serviceBlock.contains("android:permission") && !serviceBlock.contains("INTERNET")
        )

        val serviceSrc = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketIsolatedRunnerService.kt")
        check("service self-terminates after one run", serviceSrc.contains("Process.killProcess(Process.myPid())"))
        check("service cleans disposable dir", serviceSrc.contains("deleteRecursively()"))
        check("service blocks when no writable storage", serviceSrc.contains("android_isolated_runner_no_writable_storage"))
        check("service blocks unhosted toolchain", serviceSrc.contains("android_isolated_toolchain_unavailable"))
        check("service receives snapshot over fd", serviceSrc.contains("ParcelFileDescriptor.AutoCloseInputStream"))
        check("service has kill message", serviceSrc.contains("MSG_KILL"))
        check("service has timeout watchdog", serviceSrc.contains("timeoutMillis") && serviceSrc.contains("watchdog"))
        check("service never uses a shell", !serviceSrc.contains("ProcessBuilder") && !serviceSrc.contains("Runtime.getRuntime"))
        check("service routes python into isolated Python entry", serviceSrc.contains("android_isolated_entry"))
        check(
            "service never starts a second Python runtime",
            !serviceSrc.contains("Python.start(") && serviceSrc.contains("Python.isStarted()")
        )

        val clientSrc = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketIsolatedRunnerClient.kt")
        check("client binds isolated service", clientSrc.contains("bindService") && clientSrc.contains("unbindService"))
        check("client passes parcel fds", clientSrc.contains("ParcelFileDescriptor") && clientSrc.contains("result_fd"))
        check("client sends kill on timeout", clientSrc.contains("MSG_KILL") && clientSrc.contains("timedOut"))
        check("client exposes kill switch", clientSrc.contains("fun kill()"))

        val transport = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt")
        check(
            "Chaquopy installs Android isolated runner bridge",
            transport.contains("install_android_isolated_runner") &&
                transport.contains("PocketIsolatedRunnerClient")
        )

        val bridge = read("app/src/main/python/jumi_runtime/android_bridge.py")
        check(
            "Python bridge exposes isolated runner install/isolation/support",
            bridge.contains("def install_android_isolated_runner(") &&
                bridge.contains("def pocket_runner_isolation(") &&
                bridge.contains("def pocket_runner_support(")
        )

        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt")
        check("activity shows runner state/isolation", activity.contains("runnerBadge()") && activity.contains("onRunnerState("))
        check("activity supports concurrent kill switch", activity.contains("Executors.newFixedThreadPool(2)"))
        check(
            "activity wires tests, control and kill switch",
            activity.contains("pocketRunTests(") &&
                activity.contains("pocketTestControl(") &&
                activity.contains("pocketStop()")
        )
        check(
            "activity report states isolatedProcess boundary truthfully",
            activity.contains("isolatedProcess runner boundary") &&
                !activity.contains("blocked until a real kernel-isolated runner")
        )
        val controller = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeUiController.kt")
        check(
            "controller exposes visible running/paused/stopped runner state",
            controller.contains("runnerState") &&
                controller.contains("runnerIsolationLevel") &&
                controller.contains("runnerBadge")
        )

        val runnerDocs = read("../../docs/ISOLATED_RUNNER.md")
        check(
            "docs label host/CI and Android isolation levels separately",
            runnerDocs.contains(c.HOST_CI_ISOLATION_LEVEL) &&
                runnerDocs.contains(c.ANDROID_ISOLATION_LEVEL) &&
                runnerDocs.contains("estimate_only_unmeasured")
        )

        println("PocketIsolatedRunnerSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketIsolatedRunnerSeatTest failed=$failed")
        }
    }
}
