package dev.jumi.voice.pocketruntime

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.Message
import android.os.Messenger
import android.os.ParcelFileDescriptor
import org.json.JSONObject
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * Main-process client for the isolated runner service.
 *
 * Holds no runner code itself: it binds the `android:isolatedProcess="true"`
 * service, streams the disposable snapshot ZIP over a ParcelFileDescriptor,
 * waits with a timeout (sending MSG_KILL on timeout), and reads the scrubbed
 * JSON result written back over a result file descriptor.  Python receives
 * this object through Chaquopy and only ever talks to the isolated boundary.
 */
class PocketIsolatedRunnerClient(context: Context) {
    private val appContext = context.applicationContext

    @Volatile
    private var serviceMessenger: Messenger? = null

    private class ReplyHandler(
        private val latch: CountDownLatch,
        private val response: AtomicReference<Bundle?>,
    ) : Handler(Looper.getMainLooper()) {
        override fun handleMessage(msg: Message) {
            response.set(msg.data)
            latch.countDown()
        }
    }

    private fun bind(onConnected: (Messenger?) -> Unit): ServiceConnection {
        val connection = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName?, service: IBinder?) {
                val messenger = service?.let { Messenger(it) }
                serviceMessenger = messenger
                onConnected(messenger)
            }

            override fun onServiceDisconnected(name: ComponentName?) {
                serviceMessenger = null
            }
        }
        val intent = Intent(appContext, PocketIsolatedRunnerService::class.java)
        val bound = try {
            appContext.bindService(intent, connection, Context.BIND_AUTO_CREATE)
        } catch (t: Throwable) {
            false
        }
        if (!bound) onConnected(null)
        return connection
    }

    private fun safeUnbind(connection: ServiceConnection) {
        try {
            appContext.unbindService(connection)
        } catch (t: Throwable) {
            // service already unbound/destroyed
        }
    }

    /** Capabilities handshake: JSON with hosted toolchains + isolation level. */
    fun capabilities(): String {
        val latch = CountDownLatch(1)
        val response = AtomicReference<Bundle?>(null)
        val replyTo = Messenger(ReplyHandler(latch, response))
        val connection = bind { messenger ->
            if (messenger == null) {
                latch.countDown()
                return@bind
            }
            try {
                val msg = Message.obtain(null, PocketIsolatedRunnerService.MSG_CAPABILITIES)
                msg.replyTo = replyTo
                messenger.send(msg)
            } catch (t: Throwable) {
                latch.countDown()
            }
        }
        try {
            latch.await(5, TimeUnit.SECONDS)
        } catch (t: InterruptedException) {
            Thread.currentThread().interrupt()
        }
        safeUnbind(connection)
        return response.get()?.getString("capabilities_json")
            ?: PocketIsolatedRunnerService.defaultCapabilitiesJson()
    }

    /** Run one request on the isolated process; returns scrubbed result JSON. */
    fun run(requestJson: String, snapshotZipPath: String): String {
        val timeoutSeconds = try {
            JSONObject(requestJson).optInt("timeout_seconds", 60).coerceIn(1, 120)
        } catch (t: Throwable) {
            60
        }
        val latch = CountDownLatch(1)
        val response = AtomicReference<Bundle?>(null)
        val replyTo = Messenger(ReplyHandler(latch, response))
        var snapshotFd: ParcelFileDescriptor? = null
        var resultFd: ParcelFileDescriptor? = null
        val resultFile = File(appContext.cacheDir, "pocket_iso_result_${System.nanoTime()}.json")
        val connection = bind { messenger ->
            if (messenger == null) {
                latch.countDown()
                return@bind
            }
            try {
                snapshotFd = ParcelFileDescriptor.open(
                    File(snapshotZipPath),
                    ParcelFileDescriptor.MODE_READ_ONLY
                )
                resultFd = ParcelFileDescriptor.open(
                    resultFile,
                    ParcelFileDescriptor.MODE_WRITE_ONLY or
                        ParcelFileDescriptor.MODE_CREATE or
                        ParcelFileDescriptor.MODE_TRUNCATE
                )
                val msg = Message.obtain(null, PocketIsolatedRunnerService.MSG_RUN)
                msg.replyTo = replyTo
                val data = Bundle()
                data.putString("request_json", requestJson)
                data.putParcelable("snapshot_fd", snapshotFd)
                data.putParcelable("result_fd", resultFd)
                msg.data = data
                messenger.send(msg)
            } catch (t: Throwable) {
                latch.countDown()
            }
        }
        var timedOut = false
        try {
            timedOut = !latch.await((timeoutSeconds + 5).toLong(), TimeUnit.SECONDS)
        } catch (t: InterruptedException) {
            Thread.currentThread().interrupt()
        }
        if (timedOut) {
            kill()
            try {
                latch.await(2, TimeUnit.SECONDS)
            } catch (t: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }
        val rawResult = try {
            if (resultFile.isFile) resultFile.readText(Charsets.UTF_8) else ""
        } catch (t: Throwable) {
            ""
        }
        closeQuietly(snapshotFd)
        closeQuietly(resultFd)
        try {
            resultFile.delete()
        } catch (t: Throwable) {
            // best effort cleanup of the transfer file
        }
        safeUnbind(connection)
        if (rawResult.isNotBlank()) return rawResult
        return if (timedOut) {
            PocketIsolatedRunnerContract.timedOutResultJson()
        } else {
            PocketIsolatedRunnerContract.blockedResultJson("android_isolated_runner_no_result", "", false)
        }
    }

    /** Kill switch: ask the isolated process to clean up and terminate itself. */
    fun kill() {
        try {
            serviceMessenger?.send(Message.obtain(null, PocketIsolatedRunnerService.MSG_KILL))
        } catch (t: Throwable) {
            // isolated process already gone
        }
    }

    private fun closeQuietly(fd: ParcelFileDescriptor?) {
        try {
            fd?.close()
        } catch (t: Throwable) {
            // already closed
        }
    }
}
