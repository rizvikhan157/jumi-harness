package dev.jumi.voice.pocketruntime

import android.app.Service
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.os.Message
import android.os.Messenger
import android.os.ParcelFileDescriptor
import android.os.Process
import android.util.Log
import com.chaquo.python.Python
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import java.util.zip.ZipInputStream

/**
 * Isolated runner for untrusted cloned-project test execution.
 *
 * Declared in AndroidManifest.xml with `android:isolatedProcess="true"` and
 * `android:exported="false"`: Android runs it under a unique isolated UID with
 * no permissions of its own (no INTERNET) and no access to Jumi's app-private
 * storage.  The request and disposable project snapshot arrive over Binder
 * (Messenger + ParcelFileDescriptor) from PocketIsolatedRunnerClient; results
 * go back through a result file descriptor.  Nothing here runs in Jumi's main
 * process.
 *
 * Each run gets a fresh disposable directory when the isolated process
 * actually exposes writable storage; if it does not, the run is BLOCKED with
 * `android_isolated_runner_no_writable_storage` rather than faked.  The
 * process self-terminates after one run so the Python audit-hook confinement
 * and snapshot jail never leak into a later request.
 */
class PocketIsolatedRunnerService : Service() {

    private lateinit var handlerThread: HandlerThread
    private lateinit var messenger: Messenger
    private val currentRunDir = AtomicReference<File?>(null)
    private val finished = AtomicBoolean(false)
    private val killRequested = AtomicBoolean(false)

    companion object {
        private const val TAG = "PocketIsolatedRunner"
        const val MSG_RUN = 1
        const val MSG_CAPABILITIES = 2
        const val MSG_KILL = 3
        const val MSG_REPLY = 4
        private const val MAX_SNAPSHOT_BYTES = 64L * 1024L * 1024L
        private const val MAX_RESULT_BYTES = 1024 * 1024

        fun defaultCapabilitiesJson(): String =
            PocketIsolatedRunnerContract.isolationReportJson(false, false)
    }

    override fun onCreate() {
        super.onCreate()
        handlerThread = HandlerThread("pocket-isolated-runner")
        handlerThread.start()
        val handler = object : Handler(handlerThread.looper) {
            override fun handleMessage(msg: Message) {
                when (msg.what) {
                    MSG_CAPABILITIES -> handleCapabilities(msg)
                    MSG_KILL -> handleKill(msg)
                    MSG_RUN -> {
                        val data = msg.data ?: Bundle()
                        val replyTo = msg.replyTo
                        Thread { handleRun(data, replyTo) }.start()
                    }
                }
            }
        }
        messenger = Messenger(handler)
    }

    override fun onBind(intent: Intent?): IBinder = messenger.binder

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_NOT_STICKY

    override fun onDestroy() {
        cleanupCurrentRun()
        handlerThread.quit()
        super.onDestroy()
    }

    private fun handleCapabilities(msg: Message) {
        // Chaquopy is started once per process by JumiApplication; report the
        // real state of this isolated process instead of assuming it worked.
        val pythonAvailable = try {
            Python.isStarted()
        } catch (t: Throwable) {
            false
        }
        val report = PocketIsolatedRunnerContract.isolationReportJson(true, pythonAvailable)
        reply(msg.replyTo, Bundle().apply { putString("capabilities_json", report) })
    }

    private fun handleKill(msg: Message) {
        killRequested.set(true)
        val cleanupOk = cleanupCurrentRun()
        reply(msg.replyTo, Bundle().apply {
            putString("status", "killed")
            putBoolean("cleanup_ok", cleanupOk)
        })
        scheduleSelfKill(80)
    }

    private fun reply(replyTo: Messenger?, data: Bundle) {
        if (replyTo == null) return
        try {
            val out = Message.obtain(null, MSG_REPLY)
            out.data = data
            replyTo.send(out)
        } catch (t: Throwable) {
            Log.w(TAG, "reply failed", t)
        }
    }

    private fun handleRun(data: Bundle, replyTo: Messenger?) {
        finished.set(false)
        val requestJson = data.getString("request_json") ?: ""
        val snapshotFd: ParcelFileDescriptor? = data.getParcelable<ParcelFileDescriptor>("snapshot_fd")
        val resultFd: ParcelFileDescriptor? = data.getParcelable<ParcelFileDescriptor>("result_fd")
        var resultJson = PocketIsolatedRunnerContract.blockedResultJson(
            "android_isolated_runner_bad_request", "", false
        )
        var cleanupOk = false
        try {
            val parsed = parseRequest(requestJson)
            if (parsed == null) {
                resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                    "invalid_contract:request_not_json", "", false
                )
                return
            }
            val scalarMap = parsed.first
            val argv = parsed.second
            val toolchain = (scalarMap["toolchain"] as? String) ?: ""
            val validation = PocketIsolatedRunnerContract.validate(scalarMap, argv)
            if (!validation.ok) {
                resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                    "invalid_contract:${validation.reason}", toolchain, false
                )
                return
            }
            if (toolchain !in PocketIsolatedRunnerContract.ANDROID_HOSTED_TOOLCHAINS) {
                resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                    "android_isolated_toolchain_unavailable:$toolchain", toolchain, false
                )
                return
            }
            if (snapshotFd == null) {
                resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                    "android_isolated_snapshot_missing", toolchain, false
                )
                return
            }
            val base = createRunDir()
            if (base == null) {
                resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                    "android_isolated_runner_no_writable_storage", toolchain, false
                )
                return
            }
            currentRunDir.set(base)
            if (!extractZip(snapshotFd, base)) {
                resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                    "android_isolated_snapshot_extract_failed", toolchain, false
                )
                return
            }
            val timeoutSeconds = when (val raw = scalarMap["timeout_seconds"]) {
                is Int -> raw
                is Long -> raw.toInt()
                else -> 60
            }
            val timeoutMs = PocketIsolatedRunnerContract.timeoutMillis(timeoutSeconds)
            val watchdog = Thread(Runnable {
                try {
                    Thread.sleep(timeoutMs + 750L)
                } catch (t: InterruptedException) {
                    return@Runnable
                }
                if (!finished.get()) {
                    killRequested.set(true)
                    cleanupCurrentRun()
                    scheduleSelfKill(0)
                }
            })
            watchdog.isDaemon = true
            watchdog.start()
            resultJson = if (toolchain.startsWith("python")) {
                runPython(requestJson, base, toolchain)
            } else {
                PocketIsolatedRunnerContract.blockedResultJson(
                    "android_isolated_toolchain_unavailable:$toolchain", toolchain, false
                )
            }
        } catch (t: Throwable) {
            Log.w(TAG, "isolated run failed", t)
            resultJson = PocketIsolatedRunnerContract.blockedResultJson(
                "android_isolated_runner_failed:${t.javaClass.simpleName}", "", false
            )
        } finally {
            finished.set(true)
            cleanupOk = cleanupCurrentRun()
            val finalJson = applyCleanup(resultJson, cleanupOk)
            writeResult(resultFd, finalJson)
            reply(replyTo, Bundle().apply {
                putString("status", "done")
                putBoolean("cleanup_ok", cleanupOk)
            })
            closeQuietly(snapshotFd)
            // Fresh isolated process per run: the audit-hook confinement is
            // installed for one snapshot jail only.
            scheduleSelfKill(350)
        }
    }

    private fun parseRequest(requestJson: String): Pair<MutableMap<String, Any?>, List<String>>? {
        return try {
            val obj = JSONObject(requestJson)
            val map = mutableMapOf<String, Any?>()
            var argvList: List<String> = emptyList()
            val keys = obj.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                val value = obj.get(key)
                if (key == "argv") {
                    if (value !is JSONArray) return null
                    val list = mutableListOf<String>()
                    for (i in 0 until value.length()) {
                        val item = value.get(i)
                        if (item !is String) return null
                        list.add(item)
                    }
                    argvList = list
                } else {
                    map[key] = when (value) {
                        null -> null
                        is String, is Number, is Boolean -> value
                        else -> {
                            val typeName = try { value.javaClass.simpleName } catch (t: Throwable) { "" }
                            if (typeName == "Null") null else return null
                        }
                    }
                }
            }
            Pair(map, argvList)
        } catch (t: Throwable) {
            null
        }
    }

    private fun createRunDir(): File? {
        return try {
            val base = File(cacheDir, "pocket_isolated_${UUID.randomUUID().toString().replace("-", "")}")
            if (!base.exists() && !base.mkdirs()) return null
            if (!base.isDirectory || !base.canWrite()) return null
            base
        } catch (t: Throwable) {
            // isolatedProcess may expose no writable storage at all.
            null
        }
    }

    private fun extractZip(fd: ParcelFileDescriptor, base: File): Boolean {
        val basePath = base.canonicalPath
        var total = 0L
        return try {
            ZipInputStream(ParcelFileDescriptor.AutoCloseInputStream(fd)).use { zip ->
                while (true) {
                    val entry = zip.nextEntry ?: break
                    val name = entry.name.replace('\\', '/')
                    if (name.isEmpty() || name.startsWith("/") || name.split("/").any { it == ".." }) {
                        return false
                    }
                    val target = File(base, name).canonicalFile
                    if (!(target.path == basePath || target.path.startsWith(basePath + File.separator))) {
                        return false
                    }
                    if (entry.isDirectory) {
                        target.mkdirs()
                    } else {
                        target.parentFile?.mkdirs()
                        FileOutputStream(target).use { out ->
                            val buf = ByteArray(8192)
                            while (true) {
                                val n = zip.read(buf)
                                if (n <= 0) break
                                total += n
                                if (total > MAX_SNAPSHOT_BYTES) return false
                                out.write(buf, 0, n)
                            }
                        }
                    }
                    zip.closeEntry()
                }
            }
            true
        } catch (t: Throwable) {
            Log.w(TAG, "snapshot extract failed", t)
            false
        }
    }

    private fun runPython(requestJson: String, base: File, toolchain: String): String {
        return try {
            // JumiApplication starts Chaquopy once per process. If the isolated
            // process did not get a working Python runtime (e.g. no writable
            // storage), fail closed rather than faking a run.
            if (!Python.isStarted()) {
                return PocketIsolatedRunnerContract.blockedResultJson(
                    "android_isolated_toolchain_unavailable:python_runtime_not_hosted_in_isolated_process",
                    toolchain,
                    false
                )
            }
            val module = Python.getInstance().getModule(
                "jumi_runtime.pocket_runtime.android_isolated_entry"
            )
            module.callAttr("run_confined", requestJson, base.absolutePath).toString()
        } catch (t: Throwable) {
            Log.w(TAG, "python runtime unavailable in isolated process", t)
            PocketIsolatedRunnerContract.blockedResultJson(
                "android_isolated_toolchain_unavailable:python_runtime_not_hosted_in_isolated_process",
                toolchain,
                false
            )
        }
    }

    private fun applyCleanup(resultJson: String, cleanupOk: Boolean): String {
        return try {
            val obj = JSONObject(resultJson)
            obj.put(
                "cleanup",
                JSONObject()
                    .put("disposable_workspace_removed", cleanupOk)
                    .put("runner_scratch_removed", cleanupOk)
            )
            if (!cleanupOk && obj.optString("status") == "completed") {
                obj.put("status", "failed:cleanup_incomplete")
            }
            obj.toString()
        } catch (t: Throwable) {
            if (cleanupOk) resultJson
            else PocketIsolatedRunnerContract.blockedResultJson("cleanup_incomplete", "", false)
        }
    }

    private fun writeResult(fd: ParcelFileDescriptor?, json: String) {
        if (fd == null) return
        try {
            val bytes = PocketIsolatedRunnerContract.clip(json, MAX_RESULT_BYTES).toByteArray(Charsets.UTF_8)
            ParcelFileDescriptor.AutoCloseOutputStream(fd).use { out ->
                out.write(bytes)
                out.flush()
            }
        } catch (t: Throwable) {
            Log.w(TAG, "result write failed", t)
        }
    }

    private fun cleanupCurrentRun(): Boolean {
        val dir = currentRunDir.getAndSet(null) ?: return true
        return try {
            if (dir.exists()) dir.deleteRecursively() else true
        } catch (t: Throwable) {
            false
        }
    }

    private fun closeQuietly(fd: ParcelFileDescriptor?) {
        try {
            fd?.close()
        } catch (t: Throwable) {
            // already closed by AutoCloseInputStream
        }
    }

    private fun scheduleSelfKill(delayMs: Long) {
        try {
            Handler(Looper.getMainLooper()).postDelayed({
                try {
                    killRequested.set(true)
                    Process.killProcess(Process.myPid())
                } catch (t: Throwable) {
                    Log.w(TAG, "self kill failed", t)
                }
            }, delayMs)
        } catch (t: Throwable) {
            Log.w(TAG, "self kill schedule failed", t)
        }
    }
}
