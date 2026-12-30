package dev.jumi.voice.pocketruntime

import android.graphics.Bitmap
import android.graphics.Canvas
import android.net.Uri
import android.os.Handler
import android.os.HandlerThread
import android.util.Base64
import android.webkit.ConsoleMessage
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import java.io.BufferedInputStream
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.json.JSONObject
import org.json.JSONTokener

/**
 * On-device live-preview driver for proof-soho-fix (Codes web apps).
 *
 * It speaks the same newline-free JSON request/reply protocol as the
 * desktop/CI harness (`jumi_runtime/pocket_runtime/proof_web_driver.mjs`),
 * so `jumi_runtime.pocket_runtime.proof.ProofService` treats both drivers
 * identically:
 *
 *   {"cmd":"begin","workspace":"<abs dir>","entry":"index.html"}
 *   {"cmd":"step","action":"click","text":"Save"}
 *   {"cmd":"step","action":"click_selector","selector":"#save"}
 *   {"cmd":"step","action":"expect_text","text":"Saved"}
 *   {"cmd":"snapshot"}   -> {dom_text, console, screenshot_b64}
 *   {"cmd":"end"}
 *
 * The workspace is served ONLY over 127.0.0.1 from a confined thread; every
 * request to any other host is blocked in shouldInterceptRequest, so the
 * preview cannot reach the network. JavaScript is enabled because a real
 * interaction proof needs the page's own handlers to run. The WebView lives
 * on its own HandlerThread so `exchange` can block the Python worker thread
 * without ever touching the main thread. Any failure answers `ok=false` with
 * a fixed reason token - the caller then fails closed as proof-unavailable.
 */
class PocketProofWebDriver {

    private val lock = Any()
    private var thread: HandlerThread? = null
    private var webView: WebView? = null
    private var server: ServerSocket? = null
    private var serverThread: Thread? = null
    private var rootPath: String = ""
    private var port: Int = 0
    private val consoleLines = ArrayList<String>()

    fun exchange(requestJson: String): String = synchronized(lock) {
        val request = try {
            JSONObject(requestJson)
        } catch (t: Throwable) {
            return reply(false, "bad_json")
        }
        try {
            when (request.optString("cmd")) {
                "ping" -> reply(true, "ok")
                "begin" -> begin(request)
                "step" -> step(request)
                "snapshot" -> snapshot()
                "end" -> end()
                else -> reply(false, "unknown_cmd")
            }
        } catch (t: Throwable) {
            reply(false, "driver_failed")
        }
    }

    private fun reply(ok: Boolean, reason: String): String =
        JSONObject().put("ok", ok).put("reason", reason.take(48)).toString()

    // -- lifecycle ---------------------------------------------------------

    private fun begin(request: JSONObject): String {
        end()
        val workspace = request.optString("workspace")
        val entry = request.optString("entry", "index.html")
        if (workspace.isBlank() || entry.isBlank()) return reply(false, "preview_entry_not_found")
        rootPath = workspace
        val socket = bindLoopback()
        server = socket
        port = socket.localPort
        startServerThread(socket)

        val ready = CountDownLatch(1)
        val worker = HandlerThread("jumi-proof-web")
        worker.start()
        thread = worker
        val handler = Handler(worker.looper)
        handler.post {
            try {
                val view = WebView(appContext())
                view.settings.javaScriptEnabled = true
                view.settings.domStorageEnabled = true
                view.settings.allowFileAccess = false
                view.settings.allowContentAccess = false
                view.settings.blockNetworkLoads = false
                view.webChromeClient = object : WebChromeClient() {
                    override fun onConsoleMessage(message: ConsoleMessage): Boolean {
                        recordConsole("${message.messageLevel()}: ${message.message().take(200)}")
                        return true
                    }
                }
                view.webViewClient = object : WebViewClient() {
                    override fun shouldInterceptRequest(
                        view: WebView?,
                        request: WebResourceRequest?,
                    ): WebResourceResponse? {
                        val host = request?.url?.host.orEmpty()
                        if (host != "127.0.0.1" && host != "localhost") {
                            return blocked()
                        }
                        return null
                    }

                    override fun onPageFinished(view: WebView?, url: String?) {
                        view?.evaluateJavascript(
                            "window.__jumiErrors = [];" +
                                "window.addEventListener('error', function (e) {" +
                                "window.__jumiErrors.push(String(e.message || 'error').slice(0, 200));" +
                                "});",
                            null,
                        )
                        ready.countDown()
                    }
                }
                webView = view
                view.loadUrl("http://127.0.0.1:$port/$entry")
            } catch (t: Throwable) {
                ready.countDown()
            }
        }
        val finished = ready.await(PAGE_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        return JSONObject()
            .put("ok", finished && webView != null)
            .put("reason", if (finished && webView != null) "ok" else "preview_start_failed")
            .put("url", "http://127.0.0.1:$port/$entry")
            .put("loaded", finished)
            .toString()
    }

    private fun end(): String {
        val view = webView
        webView = null
        if (view != null) {
            val done = CountDownLatch(1)
            view.post {
                try { view.destroy() } catch (_: Throwable) {}
                done.countDown()
            }
            done.await(2, TimeUnit.SECONDS)
        }
        thread?.quitSafely()
        thread = null
        try { server?.close() } catch (_: Throwable) {}
        server = null
        serverThread?.interrupt()
        serverThread = null
        consoleLines.clear()
        return reply(true, "ok")
    }

    // -- steps -------------------------------------------------------------

    private fun step(request: JSONObject): String {
        val view = webView ?: return reply(false, "no_live_preview")
        val action = request.optString("action")
        val target = when (action) {
            "click" -> JSONObject.quote(request.optString("text"))
            "expect_text" -> JSONObject.quote(request.optString("text"))
            "click_selector" -> JSONObject.quote(request.optString("selector"))
            else -> return reply(false, "unknown_action")
        }
        val script = when (action) {
            "click" -> """
                (function () {
                  var wanted = $target.trim();
                  var nodes = Array.prototype.slice.call(document.querySelectorAll(
                    'button, a, input[type=submit], input[type=button], [role=button], [onclick], summary, label'));
                  var norm = function (n) { return (n.innerText || n.value || n.textContent || '').replace(/\s+/g, ' ').trim(); };
                  var el = null;
                  for (var i = 0; i < nodes.length; i++) { if (norm(nodes[i]) === wanted) { el = nodes[i]; break; } }
                  if (!el) { for (var j = 0; j < nodes.length; j++) { if (norm(nodes[j]).indexOf(wanted) >= 0) { el = nodes[j]; break; } } }
                  if (!el) { return JSON.stringify({ ok: false, reason: 'element_not_found' }); }
                  el.click();
                  return JSON.stringify({ ok: true, reason: 'ok' });
                })()
            """.trimIndent()
            "click_selector" -> """
                (function () {
                  var el = null;
                  try { el = document.querySelector($target); } catch (e) { return JSON.stringify({ ok: false, reason: 'bad_selector' }); }
                  if (!el) { return JSON.stringify({ ok: false, reason: 'element_not_found' }); }
                  el.click();
                  return JSON.stringify({ ok: true, reason: 'ok' });
                })()
            """.trimIndent()
            else -> """
                (function () {
                  var body = document.body ? (document.body.innerText || document.body.textContent || '') : '';
                  var wanted = $target.replace(/\s+/g, ' ').trim();
                  var hay = body.replace(/\s+/g, ' ');
                  return JSON.stringify(wanted && hay.indexOf(wanted) >= 0
                    ? { ok: true, reason: 'ok' } : { ok: false, reason: 'text_not_found' });
                })()
            """.trimIndent()
        }
        val raw = evaluate(view, script) ?: return reply(false, "step_failed")
        val parsed = try { JSONObject(raw) } catch (t: Throwable) { null }
            ?: return reply(false, "step_failed")
        if (action != "expect_text") sleepQuietly(150)
        return JSONObject()
            .put("ok", parsed.optBoolean("ok"))
            .put("reason", parsed.optString("reason", "failed").take(48))
            .toString()
    }

    private fun snapshot(): String {
        val view = webView ?: return reply(false, "no_live_preview")
        val domScript = """
            (function () {
              var t = document.body ? (document.body.innerText || document.body.textContent || '') : '';
              var errs = (window.__jumiErrors || []).slice(-10);
              return JSON.stringify({ dom: t.slice(0, $MAX_DOM_CHARS), errors: errs });
            })()
        """.trimIndent()
        val raw = evaluate(view, domScript) ?: ""
        var dom = ""
        val errors = ArrayList<String>()
        try {
            val parsed = JSONObject(raw)
            dom = parsed.optString("dom", "")
            val arr = parsed.optJSONArray("errors")
            if (arr != null) {
                for (i in 0 until arr.length()) errors.add("exception: " + arr.optString(i))
            }
        } catch (_: Throwable) {}
        if (errors.isNotEmpty()) {
            consoleLines.addAll(errors)
        }
        while (consoleLines.size > MAX_CONSOLE_LINES) consoleLines.removeAt(0)
        val screenshot = captureScreenshot(view)
        val reply = JSONObject()
            .put("ok", true)
            .put("reason", "ok")
            .put("dom_text", dom)
            .put("console", org.json.JSONArray(consoleLines.toList()))
            .put("screenshot_b64", screenshot)
            .put("url", "http://127.0.0.1:$port")
        return reply.toString()
    }

    private fun captureScreenshot(view: WebView): String {
        val done = CountDownLatch(1)
        var encoded = ""
        view.post {
            try {
                val picture = view.capturePicture()
                val sourceWidth = picture.width.coerceAtLeast(1)
                val sourceHeight = picture.height.coerceAtLeast(1)
                val width = sourceWidth.coerceAtMost(MAX_SHOT_WIDTH)
                val scaledHeight = (sourceHeight.toLong() * width / sourceWidth).toInt()
                val height = scaledHeight.coerceIn(1, MAX_SHOT_HEIGHT)
                val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
                val canvas = Canvas(bitmap)
                canvas.scale(width.toFloat() / sourceWidth, height.toFloat() / sourceHeight)
                picture.draw(canvas)
                val bytes = ByteArrayOutputStream()
                bitmap.compress(Bitmap.CompressFormat.PNG, 100, bytes)
                val data = bytes.toByteArray()
                if (data.size <= MAX_SHOT_BYTES) {
                    encoded = Base64.encodeToString(data, Base64.NO_WRAP)
                }
            } catch (_: Throwable) {
                encoded = ""
            } finally {
                done.countDown()
            }
        }
        done.await(5, TimeUnit.SECONDS)
        return encoded
    }

    private fun evaluate(view: WebView, script: String): String? {
        val done = CountDownLatch(1)
        var result: String? = null
        view.post {
            try {
                view.evaluateJavascript(script) { value ->
                    result = try {
                        val decoded = JSONTokener(value).nextValue()
                        decoded as? String ?: ""
                    } catch (_: Throwable) {
                        ""
                    }
                    done.countDown()
                }
            } catch (_: Throwable) {
                done.countDown()
            }
        }
        if (!done.await(EVAL_TIMEOUT_MS, TimeUnit.MILLISECONDS)) return null
        return result
    }

    // -- confined loopback preview server -----------------------------------

    private fun bindLoopback(): ServerSocket {
        val socket = ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"))
        return socket
    }

    private fun startServerThread(socket: ServerSocket) {
        val t = Thread({
            while (!socket.isClosed) {
                val client: Socket = try { socket.accept() } catch (t: Throwable) { break }
                try { serve(client) } catch (_: Throwable) {} finally {
                    try { client.close() } catch (_: Throwable) {}
                }
            }
        }, "jumi-proof-http")
        t.isDaemon = true
        t.start()
        serverThread = t
    }

    private fun serve(client: Socket) {
        val input = BufferedInputStream(client.getInputStream())
        val line = StringBuilder()
        while (true) {
            val b = input.read()
            if (b == -1 || b == '\n'.code) break
            if (b != '\r'.code) line.append(b.toChar())
        }
        val parts = line.toString().split(" ")
        val method = parts.getOrNull(0).orEmpty()
        val rawPath = parts.getOrNull(1).orEmpty()
        val output = client.getOutputStream()
        if (method != "GET") {
            writeResponse(output, 405, "text/plain", "method".toByteArray())
            return
        }
        val rel = Uri.decode(rawPath).trimStart('/').ifEmpty { "index.html" }
        if (rel == "favicon.ico") {
            writeResponse(output, 204, "text/plain", ByteArray(0))
            return
        }
        val root = java.io.File(rootPath).canonicalFile
        val target = java.io.File(root, rel).canonicalFile
        if (!target.path.startsWith(root.path + java.io.File.separator) || !target.isFile ||
            target.length() > MAX_SERVE_BYTES
        ) {
            writeResponse(output, 404, "text/plain", "not found".toByteArray())
            return
        }
        val body = target.readBytes()
        writeResponse(output, 200, mimeFor(target.name), body)
    }

    private fun writeResponse(output: OutputStream, code: Int, mime: String, body: ByteArray) {
        val header = "HTTP/1.1 $code OK\r\nContent-Type: $mime\r\nContent-Length: ${body.size}\r\n" +
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n"
        output.write(header.toByteArray())
        output.write(body)
        output.flush()
    }

    private fun mimeFor(name: String): String = when (name.substringAfterLast('.', "").lowercase()) {
        "html", "htm" -> "text/html; charset=utf-8"
        "js", "mjs" -> "text/javascript; charset=utf-8"
        "css" -> "text/css; charset=utf-8"
        "json" -> "application/json; charset=utf-8"
        "svg" -> "image/svg+xml"
        "png" -> "image/png"
        "txt" -> "text/plain; charset=utf-8"
        else -> "application/octet-stream"
    }

    private fun blocked(): WebResourceResponse =
        WebResourceResponse(
            "text/plain", "utf-8", 403, "blocked",
            mapOf("Cache-Control" to "no-store"),
            ByteArrayInputStream("blocked_by_preview".toByteArray()),
        )

    private fun recordConsole(line: String) {
        consoleLines.add(line.take(240))
        while (consoleLines.size > MAX_CONSOLE_LINES) consoleLines.removeAt(0)
    }

    private fun sleepQuietly(ms: Long) {
        try { Thread.sleep(ms) } catch (_: InterruptedException) {}
    }

    private fun appContext(): android.content.Context = appContextHolder
        ?: throw IllegalStateException("proof_driver_no_context")

    companion object {
        const val PAGE_TIMEOUT_MS = 12_000L
        const val EVAL_TIMEOUT_MS = 6_000L
        const val MAX_DOM_CHARS = 20_000
        const val MAX_CONSOLE_LINES = 40
        const val MAX_SHOT_WIDTH = 720
        const val MAX_SHOT_HEIGHT = 1600
        const val MAX_SHOT_BYTES = 256 * 1024
        const val MAX_SERVE_BYTES = 1024 * 1024

        /** Set once at startup by ChaquopyVoiceTransport.configure(). */
        @Volatile
        var appContextHolder: android.content.Context? = null
    }
}
