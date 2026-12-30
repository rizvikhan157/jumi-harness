package dev.jumi.voice.pocketruntime

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.view.View
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import dev.jumi.voice.JumiCoreBridge
import dev.jumi.voice.JumiRuntime
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.util.concurrent.Executors

/**
 * Classic Android Views Activity binding PocketRuntimeUiController.
 *
 * Flow: paste https:// repo link -> Inspect -> Compatibility & Security Risk report ->
 * explicit approval (+ separate dependency-download opt-in) -> Run / Stop -> Run receipt.
 * No Compose rewrite; no personal memory/credentials/phone file access.
 */
class PocketRuntimeActivity : Activity() {

    private val controller = PocketRuntimeUiController()
    // Two threads so the kill switch / stop button can act while a test job is
    // still inside the isolated runner on the other thread.
    private val executor = Executors.newFixedThreadPool(2)
    private var previewWebView: WebView? = null
    private var previewHardened = false

    private fun stateField(json: String, key: String): String {
        if (json.isBlank()) return ""
        return try {
            JSONObject(json).optString(key, "")
        } catch (t: Throwable) {
            ""
        }
    }

    private fun runnerIsolationOf(stateText: String): String {
        val direct = stateField(stateText, "isolation_level")
        if (direct.isNotBlank()) return direct
        return try {
            val obj = JSONObject(stateText)
            val test = obj.optJSONObject("test")
            test?.optString("isolation_level", "") ?: ""
        } catch (t: Throwable) {
            ""
        }
    }

    private fun pocketTransport(): JumiCoreBridge.PocketTransport? =
        JumiRuntime.install(applicationContext) as? JumiCoreBridge.PocketTransport

    // Hook injected by host app runtime bridge (Python PocketRuntimeService).
    var onInspectRequested: ((String, (PocketInspectionUiState) -> Unit) -> Unit)? = null
    var onRunRequested: ((String, Boolean, (PocketRunUiState) -> Unit) -> Unit)? = null
    var onStopRequested: ((String) -> Unit)? = null

    private fun readDevicePacingInput(): DeviceThermalProbe.PacingInput {
        val batteryManager = getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        val percent = batteryManager?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) ?: -1
        val sticky = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val status = sticky?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val charging = status == BatteryManager.BATTERY_STATUS_CHARGING ||
            status == BatteryManager.BATTERY_STATUS_FULL
        val thermal = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            (getSystemService(Context.POWER_SERVICE) as? PowerManager)?.currentThermalStatus
                ?: DeviceThermalProbe.THERMAL_NONE
        } else {
            DeviceThermalProbe.THERMAL_NONE
        }
        val valid = percent in 0..100 && thermal in 0..6
        return DeviceThermalProbe.PacingInput(
            thermalStatus = thermal.coerceIn(0, 6),
            batteryPercent = if (percent in 0..100) percent else 100,
            charging = charging,
            valid = valid,
        )
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(resources.getIdentifier("activity_pocket_runtime", "layout", packageName))

        val repoInput = findViewById<EditText>(id("pocket_repo_url_input"))
        val inspectBtn = findViewById<Button>(id("pocket_inspect_button"))
        val reportText = findViewById<TextView>(id("pocket_report_text"))
        val approveBox = findViewById<CheckBox>(id("pocket_approve_run_checkbox"))
        val depsBox = findViewById<CheckBox>(id("pocket_approve_deps_checkbox"))
        val runBtn = findViewById<Button>(id("pocket_run_button"))
        val stopBtn = findViewById<Button>(id("pocket_stop_button"))
        val receiptText = findViewById<TextView>(id("pocket_receipt_text"))
        val searchInput = findViewById<EditText>(id("pocket_search_input"))
        val filePathInput = findViewById<EditText>(id("pocket_file_path_input"))
        val fileEditor = findViewById<EditText>(id("pocket_file_editor"))
        val diffText = findViewById<TextView>(id("pocket_diff_text"))
        val listFilesBtn = findViewById<Button>(id("pocket_list_files_button"))
        val gitLogBtn = findViewById<Button>(id("pocket_git_log_button"))
        val gitStatusBtn = findViewById<Button>(id("pocket_git_status_button"))
        val pauseBtn = findViewById<Button>(id("pocket_pause_button"))
        val resumeBtn = findViewById<Button>(id("pocket_resume_button"))
        val takeControlBtn = findViewById<Button>(id("pocket_take_control_button"))
        val searchBtn = findViewById<Button>(id("pocket_search_button"))
        val readFileBtn = findViewById<Button>(id("pocket_read_file_button"))
        val previewEditBtn = findViewById<Button>(id("pocket_preview_edit_button"))
        val applyEditBtn = findViewById<Button>(id("pocket_apply_edit_button"))
        val instructionInput = findViewById<EditText>(id("pocket_instruction_input"))
        val generateBtn = findViewById<Button>(id("pocket_generate_button"))
        val approvePatchBtn = findViewById<Button>(id("pocket_approve_patch_button"))
        val runTestsBtn = findViewById<Button>(id("pocket_run_tests_button"))
        val fixBtn = findViewById<Button>(id("pocket_fix_button"))
        val taskStatusBtn = findViewById<Button>(id("pocket_task_status_button"))
        val stopTestsBtn = findViewById<Button>(id("pocket_stop_tests_button"))
        val gitStateText = findViewById<TextView>(id("pocket_git_state_text"))
        val gitRefreshBtn = findViewById<Button>(id("pocket_git_refresh_button"))
        val commitPreviewBtn = findViewById<Button>(id("pocket_commit_preview_button"))
        val commitMessageInput = findViewById<EditText>(id("pocket_commit_message_input"))
        val commitFilesContainer = findViewById<LinearLayout>(id("pocket_commit_files_container"))
        val commitApprovalBox = findViewById<CheckBox>(id("pocket_commit_approval_checkbox"))
        val commitBtn = findViewById<Button>(id("pocket_commit_button"))
        val pushPreviewBtn = findViewById<Button>(id("pocket_push_preview_button"))
        val pushBtn = findViewById<Button>(id("pocket_push_button"))
        val pushNetworkBox = findViewById<CheckBox>(id("pocket_push_network_checkbox"))
        val changeListText = findViewById<TextView>(id("pocket_change_list_text"))
        val changeListContainer = findViewById<LinearLayout>(id("pocket_change_list_container"))
        val patchApprovalBox = findViewById<CheckBox>(id("pocket_patch_approval_checkbox"))
        val rejectPatchBtn = findViewById<Button>(id("pocket_reject_patch_button"))
        val fileTreeContainer = findViewById<LinearLayout>(id("pocket_file_tree_container"))
        val referencesBtn = findViewById<Button>(id("pocket_references_button"))
        val previewBtn = findViewById<Button>(id("pocket_preview_button"))
        val previewCloseBtn = findViewById<Button>(id("pocket_preview_close_button"))
        val previewStatusText = findViewById<TextView>(id("pocket_preview_status_text"))
        val rulesStateText = findViewById<TextView>(id("pocket_rules_state_text"))
        val rulesRefreshBtn = findViewById<Button>(id("pocket_rules_refresh_button"))
        val rulesToggleBtn = findViewById<Button>(id("pocket_rules_toggle_button"))
        val previewView = findViewById<WebView>(id("pocket_preview_webview"))
        previewWebView = previewView
        var pendingEditSha = ""
        var pendingEditPath = ""
        var pendingEditText = ""
        var pendingPatchId = ""
        var pendingPatchFiles: List<Pair<String, String>> = emptyList()
        var activeTaskId = ""
        var pendingCommitPreviewId = ""
        var pendingCommitPathsJson = ""
        var pendingCommitSuggestion = ""
        var pendingPushPreviewId = ""
        var pendingPushBranch = ""
        var populatingCommitFiles = false
        var rulesEnabledState = false

        fun parseJsonArray(raw: String): JSONArray = try {
            JSONArray(raw)
        } catch (t: Throwable) {
            JSONArray()
        }

        fun renderChangeList() {
            changeListContainer.removeAllViews()
            if (pendingPatchFiles.isEmpty()) {
                changeListText.text = ""
                return
            }
            changeListText.text = PocketChangeSet.summary(PocketChangeSet.fromDiffs(pendingPatchFiles))
            for ((path, diff) in pendingPatchFiles) {
                val row = Button(this)
                row.text = path
                row.isAllCaps = false
                row.layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                )
                row.setOnClickListener {
                    diffText.text = diff.ifBlank { "No textual difference for $path." }
                }
                changeListContainer.addView(row)
            }
        }

        fun clearChangeSet() {
            pendingPatchFiles = emptyList()
            patchApprovalBox.isChecked = false
            renderChangeList()
        }

        fun loadPatchFiles(filesJson: String) {
            val arr = parseJsonArray(filesJson)
            val files = mutableListOf<Pair<String, String>>()
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                val path = obj.optString("relative_path", "")
                if (path.isBlank()) continue
                files.add(path to obj.optString("diff", ""))
            }
            pendingPatchFiles = files
            patchApprovalBox.isChecked = false
            renderChangeList()
        }

        fun populateFileTree(paths: List<String>) {
            fileTreeContainer.removeAllViews()
            for (path in paths.take(80)) {
                val row = Button(this)
                row.text = path
                row.isAllCaps = false
                row.layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                )
                row.setOnClickListener {
                    filePathInput.setText(path)
                    readFileBtn.performClick()
                }
                fileTreeContainer.addView(row)
            }
        }

        fun hardenPreviewOnce() {
            if (previewHardened) return
            previewHardened = true
            val settings = previewView.settings
            settings.javaScriptEnabled = false
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.domStorageEnabled = false
            settings.blockNetworkLoads = true
            settings.blockNetworkImage = true
            previewView.webViewClient = object : WebViewClient() {
                // Every subresource request is refused: the preview can only
                // render the HTML it was handed, never reach the network.
                override fun shouldInterceptRequest(
                    view: WebView?,
                    request: WebResourceRequest?,
                ): WebResourceResponse =
                    WebResourceResponse("text/plain", "utf-8", ByteArrayInputStream(ByteArray(0)))
            }
        }

        fun collectSelectedCommitPaths(): String {
            val checked = JSONArray()
            for (i in 0 until commitFilesContainer.childCount) {
                val child = commitFilesContainer.getChildAt(i)
                if (child is CheckBox && child.isChecked) {
                    val path = child.tag as? String ?: ""
                    if (path.isNotBlank()) checked.put(path)
                }
            }
            return checked.toString()
        }

        fun populateCommitFiles(filesJson: String) {
            populatingCommitFiles = true
            commitFilesContainer.removeAllViews()
            val arr = parseJsonArray(filesJson)
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                val path = obj.optString("path", "")
                if (path.isBlank()) continue
                val selected = obj.optBoolean("selected", false)
                val blocked = obj.optBoolean("blocked", false)
                val blockReason = obj.optString("block_reason", "")
                val change = obj.optString("change", "modified")
                val box = CheckBox(this)
                box.tag = path
                box.text = if (blocked) "$change $path  [blocked: $blockReason]" else "$change $path"
                box.isChecked = selected
                box.layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                )
                box.setOnCheckedChangeListener { _, _ ->
                    if (populatingCommitFiles) return@setOnCheckedChangeListener
                    if (pendingCommitPreviewId.isNotBlank()) {
                        pendingCommitPreviewId = ""
                        diffText.text = "Selection changed — tap Review commit again to bind a fresh approval to the exact diff."
                    }
                }
                commitFilesContainer.addView(box)
            }
            populatingCommitFiles = false
        }

        fun renderGitState(reply: JumiCoreBridge.PocketReply) {
            if (!reply.ok) {
                gitStateText.text = "Git state unavailable: ${reply.reason.ifBlank { "unknown" }}"
                return
            }
            val branch = reply.branch.ifBlank { "(detached)" }
            val lastCommit = reply.lastCommitSha.take(7).ifBlank { "none" }
            val result = reply.lastResult.ifBlank { "none" }
            gitStateText.text =
                "Branch: $branch | Ahead: ${reply.aheadCount} | Behind: ${reply.behindCount}\n" +
                "Last commit: $lastCommit | Last result: $result\n" +
                "Remote: ${reply.remote.ifBlank { "none" }} | Head: ${reply.headCommit.take(7)}"
        }

        fun refreshGitState(workspaceId: String) {
            val transport = pocketTransport()
            if (transport == null) {
                gitStateText.text = "Pocket Runtime transport unavailable."
                return
            }
            executor.execute {
                val reply = transport.pocketGitState(workspaceId)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId == workspaceId) {
                        renderGitState(reply)
                    }
                }
            }
        }

        fun renderRulesState(reply: JumiCoreBridge.PocketReply) {
            if (!reply.ok) {
                rulesEnabledState = false
                rulesToggleBtn.isEnabled = false
                rulesToggleBtn.text = "Rules: unavailable"
                rulesStateText.text = "Project rules unavailable: ${reply.reason.ifBlank { "unknown" }}"
                return
            }
            rulesEnabledState = reply.rulesEnabled
            rulesToggleBtn.isEnabled = true
            rulesToggleBtn.text = if (reply.rulesEnabled) "Rules: on (tap to disable)" else "Rules: off (tap to enable)"
            val files = try {
                JSONArray(reply.rulesFilesJson)
            } catch (t: Throwable) {
                JSONArray()
            }
            if (files.length() == 0) {
                rulesStateText.text =
                    "Project rules: no supported rules file found (AGENTS.md, CLAUDE.md, .cursorrules, " +
                        ".github/muse-instructions.md, .cursor/rules/*, .jumi/rules/*). Nothing is injected."
                return
            }
            val lines = mutableListOf<String>()
            for (i in 0 until files.length()) {
                val f = files.optJSONObject(i) ?: continue
                val status = f.optString("status", "blocked")
                val label = when {
                    status == "blocked" -> "blocked: ${f.optString("reason").ifBlank { "blocked" }}"
                    !reply.rulesEnabled -> "inactive (toggle off)"
                    status == "truncated" -> "active, truncated: ${f.optString("reason").ifBlank { "bounded" }}"
                    else -> "active"
                }
                lines.add(
                    "${f.optString("path")} — $label (${f.optInt("chars")} chars, sha ${f.optString("sha256").take(12)})"
                )
            }
            val header = when {
                !reply.rulesEnabled -> "Project rules: OFF for this repo — nothing is injected."
                reply.rulesActive -> "Project rules: ACTIVE — injected into every generation context as untrusted guidance."
                else -> "Project rules: found but nothing active."
            }
            rulesStateText.text = header + "\n" + lines.joinToString("\n")
        }

        fun refreshRulesState(workspaceId: String, refresh: Boolean = false) {
            val transport = pocketTransport()
            if (transport == null) {
                rulesStateText.text = "Pocket Runtime transport unavailable."
                return
            }
            executor.execute {
                val reply = transport.pocketRulesState(workspaceId, refresh)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId == workspaceId) {
                        renderRulesState(reply)
                    }
                }
            }
        }

        runBtn.isEnabled = false
        depsBox.isEnabled = false

        inspectBtn.setOnClickListener {
            val (ok, result) = controller.validateHttpsRepoLink(repoInput.text.toString())
            if (!ok) {
                reportText.text = "Blocked: $result"
                runBtn.isEnabled = false
                return@setOnClickListener
            }
            val hook = onInspectRequested
            if (hook != null) {
                hook(result) { state ->
                    controller.onInspectionLoaded(state)
                    reportText.text = buildReportText(state)
                    approveBox.isChecked = false
                    depsBox.isChecked = false
                    runBtn.isEnabled = false
                    pendingPatchId = ""
                    clearChangeSet()
                    fileTreeContainer.removeAllViews()
                    pendingCommitPreviewId = ""
                    pendingCommitPathsJson = ""
                    pendingPushPreviewId = ""
                    pendingPushBranch = ""
                    commitFilesContainer.removeAllViews()
                    commitApprovalBox.isChecked = false
                    pushNetworkBox.isChecked = false
                    refreshGitState(state.workspaceId)
                    refreshRulesState(state.workspaceId)
                }
                return@setOnClickListener
            }
            // Real host dispatch: Python PocketRuntimeService + HttpsRepoTransport
            // (off the main thread; network fetch happens in Python).
            val transport = pocketTransport()
            if (transport == null) {
                reportText.text = "Runtime not available on this build (HTTPS link validated: $result)."
                return@setOnClickListener
            }
            val pacingInput = readDevicePacingInput()
            val localPacing = DeviceThermalProbe.visible(pacingInput, DeviceThermalProbe.decide(pacingInput))
            reportText.text = "Inspecting on-device (Git clone) in isolated workspace...\nPacing: $localPacing"
            executor.execute {
                val pacingReply = transport.pocketDeviceState(
                    pacingInput.thermalStatus, pacingInput.batteryPercent, pacingInput.charging,
                )
                val reply = transport.pocketInspect(result)
                runOnUiThread {
                    if (!reply.ok) {
                        val blockedPacing = pacingReply.pacingState.ifBlank { localPacing }
                        reportText.text = "Blocked: ${reply.reason.ifBlank { "inspect_failed" }}\nPacing: $blockedPacing"
                        runBtn.isEnabled = false
                        return@runOnUiThread
                    }
                    val state = PocketInspectionUiState(
                        workspaceId = reply.workspaceId,
                        sourceLabel = reply.sourceLabel,
                        category = reply.category,
                        supportLevel = reply.supportLevel,
                        detectedLanguages = parseStringArray(reply.detectedLanguagesJson),
                        detectedDependencies = parseStringArray(reply.detectedDependenciesJson),
                        compatibilityReason = reply.compatibilityReason,
                        securityOverallSeverity = reply.securityOverallSeverity,
                        securityFindings = parseFindings(reply.securityFindingsJson),
                        networkPolicy = reply.networkPolicy.ifBlank { "denied_by_default" },
                        personalMemoryAccess = reply.personalMemoryAccess,
                        credentialsAccess = reply.credentialsAccess,
                        sourceMode = reply.sourceMode,
                        cloneState = reply.cloneState,
                        historyAvailable = reply.historyAvailable,
                        indexFiles = reply.indexFiles,
                        branch = reply.branch,
                        headCommit = reply.headCommit,
                        jobId = reply.jobId,
                        pacingState = pacingReply.pacingState.ifBlank { reply.pacingState.ifBlank { localPacing } },
                    )
                    controller.onInspectionLoaded(state)
                    reportText.text = buildReportText(state)
                    approveBox.isChecked = false
                    depsBox.isChecked = false
                    runBtn.isEnabled = false
                    pendingPatchId = ""
                    clearChangeSet()
                    fileTreeContainer.removeAllViews()
                    pendingCommitPreviewId = ""
                    pendingCommitPathsJson = ""
                    pendingPushPreviewId = ""
                    pendingPushBranch = ""
                    commitFilesContainer.removeAllViews()
                    commitApprovalBox.isChecked = false
                    pushNetworkBox.isChecked = false
                    refreshGitState(reply.workspaceId)
                    refreshRulesState(reply.workspaceId)
                }
            }
        }

        listFilesBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Listing imported workspace files..."
            executor.execute {
                val reply = transport.pocketListFiles(wid)
                runOnUiThread {
                    if (reply.ok) {
                        val files = parseStringArray(reply.filesJson)
                        populateFileTree(files)
                        diffText.text = if (files.isEmpty()) "No files in this workspace."
                        else "${files.size} files indexed. Tap a file in the tree to open it."
                    } else {
                        diffText.text = "Blocked: ${reply.reason}"
                    }
                }
            }
        }

        referencesBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val symbol = searchInput.text.toString().trim()
            if (symbol.isEmpty()) {
                diffText.text = "Type a symbol name in the search box first."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Looking up usages of $symbol in the project index..."
            executor.execute {
                val reply = transport.pocketFindReferences(wid, symbol)
                runOnUiThread {
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason}"
                    } else {
                        val lines = parseStringArray(reply.historyJson)
                        diffText.text = if (lines.isEmpty()) "No definitions or usages of $symbol in the index."
                        else "Usages of $symbol:\n" + lines.joinToString("\n")
                    }
                }
            }
        }

        searchBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val query = searchInput.text.toString()
            diffText.text = "Searching imported workspace..."
            executor.execute {
                val reply = transport.pocketSearchFiles(wid, query)
                runOnUiThread {
                    diffText.text = if (reply.ok) parseStringArray(reply.filesJson).joinToString("\n")
                    else "Blocked: ${reply.reason}"
                }
            }
        }

        readFileBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val path = filePathInput.text.toString()
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            executor.execute {
                val reply = transport.pocketReadFile(wid, path)
                runOnUiThread {
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason}"
                    } else {
                        fileEditor.setText(reply.fileContent)
                        pendingEditSha = reply.fileSha256
                        pendingEditPath = path
                        pendingEditText = reply.fileContent
                        diffText.text = "Opened $path (${reply.fileSha256.take(12)})."
                    }
                }
            }
        }

        previewEditBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val path = filePathInput.text.toString()
            val replacement = fileEditor.text.toString()
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Preparing a read-only diff preview..."
            executor.execute {
                val reply = transport.pocketPreviewEdit(wid, path, replacement)
                runOnUiThread {
                    if (!reply.ok) {
                        pendingEditSha = ""
                        diffText.text = "Blocked: ${reply.reason}"
                    } else {
                        pendingEditSha = reply.fileSha256
                        pendingEditPath = path
                        pendingEditText = replacement
                        diffText.text = reply.diffText.ifBlank { "No file changes in this diff." }
                    }
                }
            }
        }

        applyEditBtn.setOnClickListener {
            val inspection = controller.activeInspection ?: return@setOnClickListener
            val path = filePathInput.text.toString()
            val replacement = fileEditor.text.toString()
            if (pendingEditSha.isBlank() || path != pendingEditPath || replacement != pendingEditText) {
                diffText.text = "Preview the current file contents before applying."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Applying the explicitly approved diff..."
            executor.execute {
                val reply = transport.pocketApplyEdit(
                    inspection.workspaceId, path, replacement, pendingEditSha, true,
                )
                runOnUiThread {
                    pendingEditSha = ""
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason}"
                    } else {
                        approveBox.isChecked = false
                        controller.onUserApprovalChanged(false, false)
                        runBtn.isEnabled = false
                        diffText.text = "Edit applied (${reply.newSha256.take(12)}). Re-inspect before running."
                    }
                }
            }
        }

        generateBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val instruction = instructionInput.text.toString().trim()
            if (instruction.isEmpty()) {
                diffText.text = "Write an instruction first (Bangla / Banglish / English)."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Reading project index and generating a diff preview..."
            executor.execute {
                val reply = transport.pocketGeneratePatch(wid, instruction)
                runOnUiThread {
                    if (!reply.ok) {
                        pendingPatchId = ""
                        clearChangeSet()
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "generation_failed" }}"
                    } else {
                        pendingPatchId = reply.patchId
                        if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
                        approveBox.isChecked = false
                        controller.onUserApprovalChanged(false, false)
                        runBtn.isEnabled = false
                        loadPatchFiles(reply.patchFilesJson)
                        val baseNote = if (reply.branch.isNotBlank() || reply.headCommit.isNotBlank()) {
                            "\nBound to branch ${reply.branch.ifBlank { "(detached)" }} @ ${reply.headCommit.take(7)}."
                        } else {
                            "\nSnapshot workspace (no Git history)."
                        }
                        diffText.text = reply.diffText.ifBlank { "No file changes in this diff." } + baseNote +
                            "\n\nReview the diff, then tap Approve & apply patch."
                    }
                }
            }
        }

        approvePatchBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val blocked = PocketChangeSet.gateBlockReason(pendingPatchId.isNotBlank(), patchApprovalBox.isChecked)
            if (blocked != null) {
                diffText.text = blocked
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val patchId = pendingPatchId
            diffText.text = "Applying the explicitly approved change set..."
            executor.execute {
                val reply = transport.pocketApprovePatch(wid, patchId, true)
                runOnUiThread {
                    pendingPatchId = ""
                    clearChangeSet()
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason}"
                    } else {
                        if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
                        approveBox.isChecked = false
                        controller.onUserApprovalChanged(false, false)
                        runBtn.isEnabled = false
                        diffText.text = "Change set applied and verified (${reply.newSha256.take(12)}). " +
                            "An edit clears run approval: check the approval box again before running tests."
                    }
                }
            }
        }

        rejectPatchBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val blocked = PocketChangeSet.rejectBlockReason(pendingPatchId.isNotBlank())
            if (blocked != null) {
                diffText.text = blocked
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val patchId = pendingPatchId
            executor.execute {
                val reply = transport.pocketRejectPatch(wid, patchId)
                runOnUiThread {
                    pendingPatchId = ""
                    clearChangeSet()
                    diffText.text = if (reply.ok) {
                        "Patch rejected. Nothing was written to the workspace."
                    } else {
                        "Blocked: ${reply.reason}"
                    }
                }
            }
        }

        runTestsBtn.setOnClickListener {
            val inspection = controller.activeInspection ?: return@setOnClickListener
            if (!approveBox.isChecked) {
                receiptText.text = "Blocked: check the run approval box first."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                receiptText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val pacingInput = readDevicePacingInput()
            controller.onRunnerState("running", controller.runnerIsolationLevel, "isolated runner")
            receiptText.text = "Runner: running | ${controller.runnerIsolationLevel}\nRunning project tests in a background job..."
            executor.execute {
                transport.pocketDeviceState(
                    pacingInput.thermalStatus,
                    pacingInput.batteryPercent,
                    pacingInput.charging,
                )
                val approved = transport.pocketApproveRun(
                    inspection.workspaceId,
                    true,
                    inspection.dependencyDownloadApproved,
                )
                if (!approved.ok) {
                    runOnUiThread {
                        controller.onRunnerState("stopped", controller.runnerIsolationLevel, "blocked")
                        receiptText.text = "Runner: stopped | Blocked: ${approved.reason.ifBlank { approved.blockReason }}"
                    }
                    return@execute
                }
                val reply = transport.pocketRunTests(inspection.workspaceId, 0, "")
                runOnUiThread {
                    if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
                    val status = reply.testStatus.ifBlank { reply.status }.ifBlank { reply.reason }
                    val isolation = runnerIsolationOf(reply.stateText)
                    val jobState = stateField(reply.filesJson, "job_state")
                    val visible = when {
                        status == "paused" -> "paused"
                        reply.timedOut -> "stopped"
                        status == "blocked" -> "stopped"
                        else -> "stopped"
                    }
                    controller.onRunnerState(
                        visible,
                        isolation,
                        if (jobState.isNotBlank()) "job $jobState" else status,
                    )
                    receiptText.text =
                        "${controller.runnerBadge()}\nTests: $status | exit=${reply.exitCode} | ${reply.durationSeconds}s\n" +
                            reply.stdoutLog + "\n" + reply.stderrLog
                }
            }
        }

        fixBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            if (activeTaskId.isBlank()) {
                diffText.text = "Generate and run a task first."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val taskId = activeTaskId
            diffText.text = "Preparing one bounded fix from the real failure output..."
            executor.execute {
                val reply = transport.pocketTaskFix(wid, taskId)
                runOnUiThread {
                    if (!reply.ok) {
                        clearChangeSet()
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "fix_failed" }}"
                    } else {
                        pendingPatchId = reply.patchId
                        if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
                        loadPatchFiles(reply.patchFilesJson)
                        diffText.text = reply.diffText.ifBlank { "No file changes in this fix." } +
                            "\n\nReview the fix diff, then tap Approve & apply patch."
                    }
                }
            }
        }

        taskStatusBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                receiptText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            executor.execute {
                val reply = transport.pocketTaskStatus(wid, activeTaskId)
                runOnUiThread {
                    receiptText.text = if (reply.ok) {
                        "Task: ${reply.status}\n${reply.stateText}"
                    } else {
                        "Blocked: ${reply.reason}"
                    }
                }
            }
        }

        stopTestsBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                receiptText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            controller.onRunnerState("stopped", controller.runnerIsolationLevel, "stop requested")
            executor.execute {
                val reply = transport.pocketTestControl(wid, "stop", "")
                runOnUiThread {
                    controller.onRunnerState("stopped", controller.runnerIsolationLevel, "stopped")
                    receiptText.text = if (reply.ok) {
                        "${controller.runnerBadge()}\nTests: ${reply.testStatus.ifBlank { "stopped" }}"
                    } else {
                        "Runner: stopped | Blocked: ${reply.reason}"
                    }
                }
            }
        }

        val syncApproval = {
            controller.onUserApprovalChanged(
                approved = approveBox.isChecked,
                allowDependencyDownload = depsBox.isChecked,
            )
            runBtn.isEnabled = controller.activeInspection?.canRun == true
        }
        approveBox.setOnCheckedChangeListener { _, _ -> syncApproval() }
        depsBox.setOnCheckedChangeListener { _, _ -> syncApproval() }

        runBtn.setOnClickListener {
            val inspection = controller.activeInspection ?: return@setOnClickListener
            if (!inspection.canRun) {
                receiptText.text = "Blocked: ${inspection.blockReason}"
                return@setOnClickListener
            }
            val hook = onRunRequested
            if (hook != null) {
                hook(inspection.workspaceId, inspection.dependencyDownloadApproved) { runState ->
                    controller.onRunResult(runState)
                    receiptText.text =
                        "Status: ${runState.status} | exit=${runState.exitCode} | ${runState.durationSeconds}s\n${runState.stdoutLog}\n${runState.stderrLog}"
                }
                return@setOnClickListener
            }
            val transport = pocketTransport()
            if (transport == null) {
                receiptText.text = "Runtime not available on this build."
                return@setOnClickListener
            }
            receiptText.text = "Checking whether this phone has a real isolated runner..."
            executor.execute {
                val approved = transport.pocketApproveRun(
                    inspection.workspaceId,
                    true,
                    inspection.dependencyDownloadApproved,
                )
                if (!approved.ok) {
                    runOnUiThread {
                        receiptText.text = "Blocked: ${approved.reason.ifBlank { approved.blockReason }}"
                    }
                    return@execute
                }
                val reply = transport.pocketRun(
                    inspection.workspaceId,
                    "[]",
                )
                val runState = PocketRunUiState(
                    workspaceId = reply.workspaceId.ifBlank { inspection.workspaceId },
                    status = reply.status.ifBlank { reply.reason },
                    exitCode = reply.exitCode,
                    stdoutLog = reply.stdoutLog,
                    stderrLog = reply.stderrLog,
                    durationSeconds = reply.durationSeconds,
                    killedBySwitch = reply.killedBySwitch,
                    timedOut = reply.timedOut,
                )
                runOnUiThread {
                    controller.onRunResult(runState)
                    receiptText.text =
                        "Status: ${runState.status} | exit=${runState.exitCode} | ${runState.durationSeconds}s\n${runState.stdoutLog}\n${runState.stderrLog}"
                }
            }
        }

        stopBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            controller.onRunnerState("stopped", controller.runnerIsolationLevel, "kill switch")
            val hook = onStopRequested
            if (hook != null) {
                hook(wid)
            } else {
                executor.execute { pocketTransport()?.pocketStop() }
            }
            receiptText.text = "Kill switch sent for workspace $wid. Runner: stopped | ${controller.runnerIsolationLevel}"
        }

        gitLogBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Reading Git history..."
            executor.execute {
                val reply = transport.pocketGitLog(wid)
                runOnUiThread {
                    diffText.text = if (reply.ok) {
                        parseStringArray(reply.filesJson).joinToString("\n").ifBlank { "No commits." }
                    } else {
                        "Blocked: ${reply.reason}"
                    }
                }
            }
        }

        gitStatusBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Reading Git status..."
            executor.execute {
                val reply = transport.pocketGitStatus(wid)
                runOnUiThread {
                    diffText.text = if (reply.ok) {
                        parseStringArray(reply.filesJson).joinToString("\n").ifBlank { "clean" }
                    } else {
                        "Blocked: ${reply.reason}"
                    }
                }
            }
        }

        gitRefreshBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                gitStateText.text = "Inspect a repository first."
            } else {
                gitStateText.text = "Reading Git state..."
                refreshGitState(wid)
            }
        }

        rulesRefreshBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                rulesStateText.text = "Inspect a repository first."
            } else {
                rulesStateText.text = "Re-reading project rules files..."
                refreshRulesState(wid, true)
            }
        }

        rulesToggleBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                rulesStateText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val next = !rulesEnabledState
            rulesStateText.text = if (next) "Turning project rules on..." else "Turning project rules off..."
            executor.execute {
                val reply = transport.pocketRulesToggle(wid, next)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId == wid) renderRulesState(reply)
                }
            }
        }

        commitPreviewBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                diffText.text = "Inspect a repository first."
                return@setOnClickListener
            }
            val transport = pocketTransport()
            if (transport == null) {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val selectedJson = if (commitFilesContainer.childCount > 0) collectSelectedCommitPaths() else ""
            pendingCommitPreviewId = ""
            diffText.text = "Building commit preview (selected diff + secret guard)..."
            executor.execute {
                val reply = transport.pocketGitCommitPreview(wid, selectedJson)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    if (!reply.ok) {
                        pendingCommitPreviewId = ""
                        commitFilesContainer.removeAllViews()
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "commit_preview_failed" }}"
                    } else {
                        populateCommitFiles(reply.filesJson)
                        pendingCommitPathsJson = reply.selectedPathsJson
                        pendingCommitPreviewId = reply.previewId
                        if (reply.messageSuggestion.isNotBlank() &&
                            (commitMessageInput.text.isBlank() || commitMessageInput.text.toString() == pendingCommitSuggestion)
                        ) {
                            commitMessageInput.setText(reply.messageSuggestion)
                        }
                        pendingCommitSuggestion = reply.messageSuggestion
                        commitApprovalBox.isChecked = false
                        if (reply.status == "ready") {
                            diffText.text = reply.diffText.ifBlank { "No file changes in this diff." } +
                                "\n\nSelected: ${reply.selectedPathsJson}\n" +
                                "Uncheck any file to exclude it, edit the message, tick the commit approval box, then Approve & commit."
                        } else {
                            diffText.text = "Commit blocked: ${reply.reason.ifBlank { "unknown" }}\n" +
                                "Blocked files: ${reply.blockedFilesJson}\n" +
                                "Uncheck blocked files and tap Review commit again. Secrets are never displayed.\n\n" +
                                reply.diffText
                        }
                    }
                    refreshGitState(wid)
                }
            }
        }

        commitBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                diffText.text = "Inspect a repository first."
                return@setOnClickListener
            }
            if (pendingCommitPreviewId.isBlank()) {
                diffText.text = "Review the exact commit diff first."
                return@setOnClickListener
            }
            if (!commitApprovalBox.isChecked) {
                diffText.text = "Tick the commit approval box to confirm this exact diff, file list, branch and HEAD."
                return@setOnClickListener
            }
            val message = commitMessageInput.text.toString().trim()
            if (message.isEmpty()) {
                diffText.text = "Write a commit message first."
                return@setOnClickListener
            }
            val selectedJson = if (commitFilesContainer.childCount > 0) {
                collectSelectedCommitPaths()
            } else {
                pendingCommitPathsJson
            }
            if (commitFilesContainer.childCount > 0 && selectedJson != pendingCommitPathsJson) {
                pendingCommitPreviewId = ""
                diffText.text = "Selection changed since preview — tap Review commit again."
                return@setOnClickListener
            }
            val transport = pocketTransport()
            if (transport == null) {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val previewId = pendingCommitPreviewId
            diffText.text = "Committing the approved changes locally..."
            executor.execute {
                val reply = transport.pocketGitCommit(wid, message, selectedJson, previewId, true)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    pendingCommitPreviewId = ""
                    commitApprovalBox.isChecked = false
                    if (!reply.ok) {
                        diffText.text = "Commit failed: ${reply.reason.ifBlank { "unknown" }}. Local HEAD was not changed."
                    } else {
                        commitFilesContainer.removeAllViews()
                        commitMessageInput.setText("")
                        pendingCommitSuggestion = ""
                        diffText.text = "Committed ${reply.commitSha.take(7)} on ${reply.branch}. " +
                            "Local only — review the push separately."
                    }
                    refreshGitState(wid)
                }
            }
        }

        pushPreviewBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                diffText.text = "Inspect a repository first."
                return@setOnClickListener
            }
            val transport = pocketTransport()
            if (transport == null) {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            pendingPushPreviewId = ""
            pendingPushBranch = ""
            diffText.text = "Preparing push preview..."
            executor.execute {
                val reply = transport.pocketGitPushPreview(wid, "")
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    if (!reply.ok) {
                        pendingPushPreviewId = ""
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "push_preview_failed" }}"
                    } else {
                        val lines = parseStringArray(reply.filesJson)
                        val header = "Push preview: ${reply.status}" +
                            (if (reply.reason.isNotBlank()) " (${reply.reason})" else "") + "\n" +
                            "Remote: ${reply.remote.ifBlank { "none" }} | Branch: ${reply.branch}\n" +
                            "Ahead: ${reply.aheadCount} | Behind: ${reply.behindCount} | Remote ref: ${reply.remoteSha.take(7)}\n"
                        if (reply.status == "ready") {
                            pendingPushPreviewId = reply.previewId
                            pendingPushBranch = reply.branch
                            pushNetworkBox.isChecked = false
                            diffText.text = header +
                                (if (lines.isEmpty()) "No commits ahead." else lines.joinToString("\n")) +
                                "\n\nSeparate approval required: tick the push approval + network permission box, then Approve & push."
                        } else {
                            diffText.text = header +
                                (if (lines.isEmpty()) "" else lines.joinToString("\n") + "\n") +
                                "Push is blocked until this is resolved. No force-push is available."
                        }
                    }
                    refreshGitState(wid)
                }
            }
        }

        pushBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                diffText.text = "Inspect a repository first."
                return@setOnClickListener
            }
            if (pendingPushPreviewId.isBlank()) {
                diffText.text = "Review the push first."
                return@setOnClickListener
            }
            if (!pushNetworkBox.isChecked) {
                diffText.text = "Tick the push approval + network permission box for this push only."
                return@setOnClickListener
            }
            val transport = pocketTransport()
            if (transport == null) {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val previewId = pendingPushPreviewId
            val branch = pendingPushBranch
            diffText.text = "Checking the remote ref before push (no force-push)..."
            executor.execute {
                val reply = transport.pocketGitPush(wid, branch, previewId, true)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    pendingPushPreviewId = ""
                    if (!reply.ok) {
                        diffText.text = "Push failed at ${reply.stage.ifBlank { "push" }}: ${reply.reason.ifBlank { "unknown" }}.\n" +
                            "Local commit was kept. Tap Review push for a fresh preview before retrying."
                    } else {
                        pushNetworkBox.isChecked = false
                        diffText.text = "Pushed ${reply.branch} to ${reply.remote} (${reply.commitSha.take(7)}) — remote verified: ${reply.verified}"
                    }
                    refreshGitState(wid)
                }
            }
        }

        previewBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                previewStatusText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            previewStatusText.text = "Checking whether this project type can be previewed..."
            executor.execute {
                val reply = transport.pocketPreview(wid)
                runOnUiThread {
                    if (!reply.ok) {
                        previewView.visibility = View.GONE
                        val detail = reply.blockReason.ifBlank { reply.reason.ifBlank { "preview_not_supported" } }
                        previewStatusText.text = "Preview blocked: ${reply.reason.ifBlank { "unsupported" }}\n$detail"
                    } else {
                        hardenPreviewOnce()
                        previewView.loadDataWithBaseURL("about:blank", reply.fileContent, "text/html", "utf-8", null)
                        previewView.visibility = View.VISIBLE
                        previewStatusText.text = "Live preview (${reply.category.ifBlank { "static_html" }})" +
                            previewMeta(reply.filesJson) +
                            "\nJavaScript is disabled and network requests are blocked in this preview."
                    }
                }
            }
        }

        previewCloseBtn.setOnClickListener {
            previewView.loadDataWithBaseURL("about:blank", "", "text/html", "utf-8", null)
            previewView.visibility = View.GONE
            previewStatusText.text = ""
        }

        val runJobControl: (String) -> Unit = { action ->
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                receiptText.text = "Inspect a repository first."
            } else {
                val transport = pocketTransport()
                if (transport == null) {
                    receiptText.text = "Pocket Runtime transport unavailable."
                } else {
                    receiptText.text = "Job $action requested..."
                    val pacingInput = readDevicePacingInput()
                    executor.execute {
                        transport.pocketDeviceState(
                            pacingInput.thermalStatus,
                            pacingInput.batteryPercent,
                            pacingInput.charging,
                        )
                        val reply = transport.pocketJobControl(wid, action)
                        runOnUiThread {
                            val jobState = stateField(reply.stateText, "state")
                            val isolation = stateField(reply.stateText, "isolation_level")
                            val visible = when {
                                action == "pause" || jobState == "paused" -> "paused"
                                action == "resume" -> "running"
                                else -> "stopped"
                            }
                            controller.onRunnerState(visible, isolation, "job ${reply.status.ifBlank { jobState }}")
                            receiptText.text = if (reply.ok) {
                                "${controller.runnerBadge()}\nJob ${reply.status.ifBlank { "ok" }} (${reply.jobId})\n${reply.stateText}"
                            } else {
                                "Runner: ${controller.runnerState} | Blocked: ${reply.reason}"
                            }
                        }
                    }
                }
            }
        }
        pauseBtn.setOnClickListener { runJobControl("pause") }
        resumeBtn.setOnClickListener { runJobControl("resume") }
        takeControlBtn.setOnClickListener { runJobControl("take_control") }
    }

    private fun buildReportText(s: PocketInspectionUiState): String = buildString {
        appendLine("Workspace: ${s.workspaceId} (${s.category} / ${s.supportLevel})")
        appendLine("Compatibility: ${s.compatibilityReason}")
        appendLine("Security Risk: ${s.securityOverallSeverity} (${s.securityFindings.size} findings)")
        if (s.sourceMode == "git_clone") {
            appendLine(
                "Source: Git clone with history | branch ${s.branch} | head ${s.headCommit.take(12)} | " +
                    "index ${s.indexFiles} files",
            )
        } else {
            val mode = s.sourceMode.ifBlank { "archive_snapshot_fallback" }
            appendLine("Source: $mode (snapshot fallback: Git history is not included)")
        }
        if (s.cloneState.isNotBlank()) {
            val jobSuffix = if (s.jobId.isNotBlank()) " (job ${s.jobId})" else ""
            appendLine("Clone state: ${s.cloneState}$jobSuffix")
        }
        if (s.pacingState.isNotBlank()) appendLine("Pacing: ${s.pacingState}")
        appendLine("Network: ${s.networkPolicy} | outbound attempts recorded in egress ledger")
        appendLine("Personal memory: ${s.personalMemoryAccess} | Credentials: ${s.credentialsAccess}")
        appendLine(
            "Phone execution: isolatedProcess runner boundary (unique UID, no permissions, no app-private access); " +
                "toolchains it cannot host stay blocked with the exact reason.",
        )
        if (s.blockReason.isNotBlank()) appendLine("Status: ${s.blockReason}")
    }

    private fun previewMeta(json: String): String {
        if (json.isBlank()) return ""
        return try {
            val obj = JSONObject(json)
            val parts = mutableListOf<String>()
            val entry = obj.optString("entry_path", "")
            if (entry.isNotBlank()) parts.add("entry $entry")
            if (obj.optBoolean("scripts_blocked", false)) parts.add("scripts disabled")
            val blocked = obj.optJSONArray("blocked_assets")?.length() ?: 0
            if (blocked > 0) parts.add("$blocked external assets not loaded")
            if (parts.isEmpty()) "" else " | " + parts.joinToString(", ")
        } catch (t: Throwable) {
            ""
        }
    }

    override fun onDestroy() {
        previewWebView?.destroy()
        previewWebView = null
        executor.shutdownNow()
        super.onDestroy()
    }

    private fun parseStringArray(json: String): List<String> {
        if (json.isBlank()) return emptyList()
        return try {
            val arr = JSONArray(json)
            List(arr.length()) { arr.optString(it) }
        } catch (t: Throwable) {
            emptyList()
        }
    }

    private fun parseFindings(json: String): List<SecurityFindingUi> {
        if (json.isBlank()) return emptyList()
        return try {
            val arr = JSONArray(json)
            val out = mutableListOf<SecurityFindingUi>()
            for (i in 0 until arr.length()) {
                val o: JSONObject = arr.optJSONObject(i) ?: continue
                out.add(
                    SecurityFindingUi(
                        code = o.optString("code"),
                        severity = o.optString("severity"),
                        file = o.optString("file"),
                        detail = o.optString("detail"),
                    )
                )
            }
            out
        } catch (t: Throwable) {
            emptyList()
        }
    }

    private fun id(name: String): Int = resources.getIdentifier(name, "id", packageName)
}
