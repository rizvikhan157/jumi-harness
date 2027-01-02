package dev.jumi.voice.pocketruntime

import android.Manifest
import android.app.Activity
import android.app.ActivityManager
import android.app.AlertDialog
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.BatteryManager
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import dev.jumi.voice.JumiCoreBridge
import dev.jumi.voice.JumiRuntime
import dev.jumi.voice.MainActivity
import dev.jumi.voice.shell.JumiMode
import dev.jumi.voice.shell.JumiModeBarView
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.util.concurrent.Executors
import kotlin.math.abs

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

    // Gap #4/#5 lifecycle state: only real system state is ever reported.
    private var activityResumed = false
    private var notificationAsked = false
    private var refreshNotificationUi: (() -> Unit)? = null
    private var activityResumeHook: (() -> Unit)? = null
    private var openTaskFromNotice: ((Intent?) -> Unit)? = null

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
        // Real platform memory signals; null per-signal when unavailable.
        val memory = try {
            val activityManager = getSystemService(Context.ACTIVITY_SERVICE) as? ActivityManager
            if (activityManager != null) {
                val info = ActivityManager.MemoryInfo()
                activityManager.getMemoryInfo(info)
                val ratio = if (info.totalMem > 0L) {
                    info.availMem.toDouble() / info.totalMem.toDouble()
                } else {
                    null
                }
                info.lowMemory to ratio
            } else {
                null
            }
        } catch (t: Throwable) {
            null
        }
        val memoryLow = memory?.first
        val memoryAvailRatio = memory?.second
        val valid = percent in 0..100 && thermal in 0..6
        return DeviceThermalProbe.PacingInput(
            thermalStatus = thermal.coerceIn(0, 6),
            batteryPercent = if (percent in 0..100) percent else 100,
            charging = charging,
            valid = valid,
            memoryLow = memoryLow,
            memoryAvailRatio = memoryAvailRatio,
        )
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(resources.getIdentifier("activity_pocket_runtime", "layout", packageName))

        // Coworker | Codes shell (30 Dec 2026): the seated Codes screen
        // keeps its own surface; the shared pill switches back to the
        // Coworker screen without cancelling or duplicating Codes work.
        JumiModeBarView.installSlot(
            this,
            findViewById(id("jumi_mode_bar_slot")),
            JumiMode.CODES,
        ) { mode ->
            if (mode == JumiMode.COWORKER) openCoworkerFromShell()
        }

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
        val hunkCountsText = findViewById<TextView>(id("pocket_hunk_counts_text"))
        val hunkContainer = findViewById<LinearLayout>(id("pocket_hunk_container"))
        val undoHistoryText = findViewById<TextView>(id("pocket_undo_history_text"))
        val undoRefreshBtn = findViewById<Button>(id("pocket_undo_refresh_button"))
        val undoHistoryContainer = findViewById<LinearLayout>(id("pocket_undo_history_container"))
        val planText = findViewById<TextView>(id("pocket_plan_text"))
        val planApproveBtn = findViewById<Button>(id("pocket_plan_approve_button"))
        val planCancelBtn = findViewById<Button>(id("pocket_plan_cancel_button"))
        val testSummaryText = findViewById<TextView>(id("pocket_test_summary_text"))
        val testDetailsBtn = findViewById<Button>(id("pocket_test_details_button"))
        val testDetailsText = findViewById<TextView>(id("pocket_test_details_text"))
        val resumeTaskBtn = findViewById<Button>(id("pocket_resume_task_button"))
        val noticeStateText = findViewById<TextView>(id("pocket_notice_state_text"))
        val noticeToggle = findViewById<CheckBox>(id("pocket_notice_toggle"))
        val noticePermissionBtn = findViewById<Button>(id("pocket_notice_permission_button"))
        // Gap #5 phone IDE, gap #6 git workflow and gap #7 recovery views.
        val ideStatusText = findViewById<TextView>(id("pocket_ide_status_text"))
        val ideLineNumbers = findViewById<TextView>(id("pocket_ide_line_numbers"))
        val ideLineInput = findViewById<EditText>(id("pocket_ide_line_input"))
        val ideJumpBtn = findViewById<Button>(id("pocket_ide_jump_button"))
        val ideBackBtn = findViewById<Button>(id("pocket_ide_back_button"))
        val ideDiagnosticsBtn = findViewById<Button>(id("pocket_ide_diagnostics_button"))
        val ideDiagnosticsContainer = findViewById<LinearLayout>(id("pocket_ide_diagnostics_container"))
        val gitBranchInput = findViewById<EditText>(id("pocket_git_branch_input"))
        val gitStageBtn = findViewById<Button>(id("pocket_git_stage_button"))
        val gitBranchCreateBtn = findViewById<Button>(id("pocket_git_branch_create_button"))
        val gitBranchSwitchBtn = findViewById<Button>(id("pocket_git_branch_switch_button"))
        val gitConflictText = findViewById<TextView>(id("pocket_git_conflict_text"))
        val gitConflictContainer = findViewById<LinearLayout>(id("pocket_git_conflict_container"))
        val gitAbortBtn = findViewById<Button>(id("pocket_git_abort_button"))
        val recoveryStatusText = findViewById<TextView>(id("pocket_recovery_status_text"))
        val recoveryScanBtn = findViewById<Button>(id("pocket_recovery_scan_button"))
        val recoveryContainer = findViewById<LinearLayout>(id("pocket_recovery_container"))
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
        // Hunk swipe review (gap #2) + one-tap undo (gap #3) state.
        var pendingHunkState: PocketHunkReview.ReviewState? = null
        var approvedHunkDigest = ""
        var undoEntries: List<PocketHunkReview.UndoEntry> = emptyList()
        // Gap #5 (plan preview) + gap #4 (completion notifications) state.
        var pendingPlanId = ""
        // Gap #5 IDE state: opened file, disk base sha, back stack and jump target.
        var ideOpen: PocketIde.OpenFile? = null
        var ideBaseSha = ""
        var idePath = ""
        var ideSyncingEditor = false
        val ideBackStack = PocketIde.BackStack()
        // Gap #6 git workflow state and gap #7 recovery state.
        var gitConflictState = PocketGitWorkflow.ConflictState(emptyList(), "", false)
        var gitAheadCount = 0
        var recoveryTasks: List<PocketRecovery.Task> = emptyList()
        var refreshRecovery: (() -> Unit)? = null
        var openIdeFile: ((String, String, Int) -> Unit)? = null
        var refreshGitStateFn: ((String) -> Unit)? = null
        var openedTaskKey = ""
        var syncingNoticeToggle = false
        var testDetailsShown = false
        val noticePrefs = getSharedPreferences("jumi_pocket_notifications", Context.MODE_PRIVATE)

        fun notificationPermissionGranted(): Boolean =
            Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
                ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
                PackageManager.PERMISSION_GRANTED

        fun notificationRealEnabled(): Boolean =
            notificationPermissionGranted() && NotificationManagerCompat.from(this).areNotificationsEnabled()

        fun notificationPrefEnabled(): Boolean =
            noticePrefs.getBoolean("codes_completion_enabled", true)

        fun noticePermissionState(): String {
            val asked = notificationAsked || noticePrefs.getBoolean("asked", false)
            val rationale = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !notificationPermissionGranted()) {
                shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)
            } else {
                false
            }
            return PocketCompletion.permissionState(
                apiLevel = Build.VERSION.SDK_INT,
                granted = notificationPermissionGranted(),
                askedBefore = asked,
                shouldShowRationale = rationale,
            )
        }

        fun openNotificationSettings() {
            val opened = try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    startActivity(
                        Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                            .putExtra(Settings.EXTRA_APP_PACKAGE, packageName),
                    )
                } else {
                    startActivity(
                        Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")),
                    )
                }
                true
            } catch (t: Throwable) {
                false
            }
            if (!opened) {
                try {
                    startActivity(
                        Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")),
                    )
                } catch (t: Throwable) {
                    noticeStateText.text = "Could not open system notification settings on this device."
                }
            }
        }

        fun requestNotificationPermissionOrSettings() {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !notificationPermissionGranted()) {
                if (noticePermissionState() == PocketCompletion.PERMISSION_PERMANENT) {
                    openNotificationSettings()
                    return
                }
                notificationAsked = true
                noticePrefs.edit().putBoolean("asked", true).apply()
                requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_POST_NOTIFICATIONS)
                return
            }
            openNotificationSettings()
        }

        fun refreshNotificationState() {
            val state = noticePermissionState()
            val real = notificationRealEnabled()
            syncingNoticeToggle = true
            // Enabled only now that a real system state has been read.
            noticeToggle.isEnabled = true
            noticeToggle.isChecked = notificationPrefEnabled() && real
            noticeToggle.text = PocketCompletion.toggleLabel(real)
            syncingNoticeToggle = false
            noticeStateText.text = PocketCompletion.permissionLine(state, real)
            noticePermissionBtn.isEnabled = true
            noticePermissionBtn.text = PocketCompletion.permissionButtonLabel(state)
        }

        fun ensureCompletionChannel() {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
            val manager = getSystemService(NotificationManager::class.java)
            if (manager?.getNotificationChannel(PocketCompletion.CHANNEL_ID) == null) {
                val channel = NotificationChannel(
                    PocketCompletion.CHANNEL_ID,
                    PocketCompletion.CHANNEL_NAME,
                    NotificationManager.IMPORTANCE_DEFAULT,
                )
                channel.description = PocketCompletion.CHANNEL_DESCRIPTION
                NotificationManagerCompat.from(this).createNotificationChannel(channel)
            }
        }

        fun postCompletionNotice(notice: PocketCompletion.Notice): Boolean {
            if (!PocketCompletion.isPlainText(notice.title) || !PocketCompletion.isPlainText(notice.body)) return false
            if (PocketCompletion.bodyLooksLikeCode(notice.body)) return false
            ensureCompletionChannel()
            val open = Intent(this, PocketRuntimeActivity::class.java).apply {
                addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
                putExtra(PocketCompletion.EXTRA_OPEN_TASK_ID, notice.taskId)
                putExtra(PocketCompletion.EXTRA_OPEN_WORKSPACE_ID, notice.workspaceId)
                putExtra(PocketCompletion.EXTRA_OPEN_NOTICE_ID, notice.notificationId)
            }
            val pending = PendingIntent.getActivity(
                this,
                PocketCompletion.notificationIdFor(notice.notificationId),
                open,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val built = NotificationCompat.Builder(this, PocketCompletion.CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle(notice.title)
                .setContentText(notice.body)
                .setStyle(NotificationCompat.BigTextStyle().bigText(notice.body))
                .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                .setContentIntent(pending)
                .setAutoCancel(true)
                .setOnlyAlertOnce(true)
                .setCategory(NotificationCompat.CATEGORY_STATUS)
                .build()
            return try {
                NotificationManagerCompat.from(this).notify(
                    PocketCompletion.notificationTag(notice.notificationId),
                    PocketCompletion.notificationIdFor(notice.notificationId),
                    built,
                )
                true
            } catch (t: SecurityException) {
                false
            }
        }

        fun deliverPendingNotices() {
            val transport = pocketTransport() ?: return
            executor.execute {
                val reply = transport.pocketNotificationsPending()
                if (!reply.ok || reply.noticesJson.isBlank()) return@execute
                for (notice in parseNotices(reply.noticesJson)) {
                    val showingHere = activityResumed && activeTaskId.isNotBlank() && activeTaskId == notice.taskId
                    val decision = PocketCompletion.deliveryDecision(
                        foregroundShowingTask = showingHere,
                        notificationEnabled = notificationPrefEnabled(),
                        permissionGranted = notificationPermissionGranted(),
                    )
                    val posted = decision == PocketCompletion.DECISION_POST && postCompletionNotice(notice)
                    val via = if (decision == PocketCompletion.DECISION_POST && !posted) {
                        PocketCompletion.VIA_PERMISSION
                    } else {
                        PocketCompletion.markViaFor(decision)
                    }
                    transport.pocketMarkNotification(notice.notificationId, via)
                    val line = if (via == PocketCompletion.VIA_POSTED) {
                        "Task ${PocketCompletion.resultWords(notice.outcome)} — notification posted."
                    } else {
                        PocketCompletion.suppressedLine(notice.outcome, via)
                    }
                    if (line.isNotBlank()) {
                        runOnUiThread { noticeStateText.text = line }
                    }
                }
            }
        }

        fun showTestSummary(rawJson: String) {
            if (rawJson.isBlank()) return
            try {
                val obj = JSONObject(rawJson)
                val label = obj.optString("label", "")
                val oneLine = obj.optString("one_line", "")
                val details = obj.optString("details_bounded", "")
                if (label.isBlank() && oneLine.isBlank()) return
                testSummaryText.text = PocketCompletion.testLine(label, oneLine)
                testDetailsShown = false
                testDetailsText.text = details
                testDetailsText.visibility = View.GONE
                testDetailsBtn.visibility = View.VISIBLE
                testDetailsBtn.isEnabled = details.isNotBlank()
                testDetailsBtn.text = "Show test details"
            } catch (t: Throwable) {
                testSummaryText.text = rawJson.take(200)
            }
        }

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

        fun clearHunkReview() {
            pendingHunkState = null
            approvedHunkDigest = ""
            hunkContainer.removeAllViews()
            hunkCountsText.text = ""
            approvePatchBtn.isEnabled = true
            approvePatchBtn.text = "Approve & apply patch"
            patchApprovalBox.isChecked = false
            patchApprovalBox.text = "I reviewed this exact file set, diff, branch and HEAD"
        }

        fun clearChangeSet() {
            pendingPatchFiles = emptyList()
            patchApprovalBox.isChecked = false
            renderChangeList()
            clearHunkReview()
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

        fun renderGitConflictRows(wid: String) {
            gitConflictContainer.removeAllViews()
            val banner = PocketGitWorkflow.conflictBanner(gitConflictState)
            gitConflictText.text = banner
            gitAbortBtn.isEnabled = gitConflictState.inProgress
            for (path in gitConflictState.conflicted) {
                val row = LinearLayout(this)
                row.orientation = LinearLayout.HORIZONTAL
                val label = TextView(this)
                label.text = path
                label.layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                row.addView(label)
                val resolveBtn = Button(this)
                resolveBtn.text = "Mark resolved"
                resolveBtn.isAllCaps = false
                resolveBtn.setOnClickListener {
                    AlertDialog.Builder(this)
                        .setTitle("Mark resolved?")
                        .setMessage(PocketGitWorkflow.markResolvedConfirmText(path))
                        .setPositiveButton("Mark resolved") { _, _ ->
                            val transport = pocketTransport() ?: return@setPositiveButton
                            executor.execute {
                                val reply = transport.pocketGitMarkResolved(wid, path, true)
                                runOnUiThread {
                                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                                    diffText.text = if (reply.ok) {
                                        val remaining = parseStringArray(reply.filesJson)
                                        "Marked $path resolved. Conflicted remaining: " +
                                            if (remaining.isEmpty()) "none (abort the in-progress merge to continue)" else remaining.joinToString(", ")
                                    } else {
                                        "Mark resolved refused: ${reply.reason.ifBlank { "unknown" }}"
                                    }
                                    refreshGitStateFn?.invoke(wid)
                                }
                            }
                        }
                        .setNegativeButton("Cancel", null)
                        .show()
                }
                row.addView(resolveBtn)
                gitConflictContainer.addView(row)
            }
        }

        fun renderGitState(reply: JumiCoreBridge.PocketReply) {
            if (!reply.ok) {
                gitStateText.text = "Git state unavailable: ${reply.reason.ifBlank { "unknown" }}"
                return
            }
            // state_text carries the full workflow state: staged, conflicted, in-progress.
            var staged: List<String> = emptyList()
            var conflicted: List<String> = emptyList()
            var modified: List<String> = emptyList()
            var deleted: List<String> = emptyList()
            var untracked: List<String> = emptyList()
            var operation = ""
            var inProgress = false
            try {
                val state = JSONObject(reply.stateText.ifBlank { "{}" })
                staged = parseStringArray(state.optJSONArray("staged")?.toString() ?: "[]")
                conflicted = parseStringArray(state.optJSONArray("conflicted")?.toString() ?: "[]")
                modified = parseStringArray(state.optJSONArray("modified")?.toString() ?: "[]")
                deleted = parseStringArray(state.optJSONArray("deleted")?.toString() ?: "[]")
                untracked = parseStringArray(state.optJSONArray("untracked")?.toString() ?: "[]")
                val inProgressObj = state.optJSONObject("in_progress") ?: JSONObject()
                inProgress = inProgressObj.optBoolean("in_progress", false)
                operation = inProgressObj.optString("operation", "")
            } catch (t: Throwable) {
                // keep empty lists: an unreadable state never invents conflicts
            }
            gitConflictState = PocketGitWorkflow.ConflictState(conflicted, operation, inProgress)
            val wid = controller.activeInspection?.workspaceId ?: ""
            renderGitConflictRows(wid)
            val lastCommit = reply.lastCommitSha.take(7).ifBlank { "none" }
            val result = reply.lastResult.ifBlank { "none" }
            gitStateText.text = PocketGitWorkflow.statusSummary(
                branch = reply.branch,
                staged = staged,
                state = gitConflictState,
                modified = modified,
                deleted = deleted,
                untracked = untracked,
                ahead = reply.aheadCount,
                behind = reply.behindCount,
            ) + "\nLast commit: $lastCommit | Last result: $result\n" +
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
        refreshGitStateFn = { wid -> refreshGitState(wid) }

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

        // -- hunk swipe review (gap #2) + one-tap undo (gap #3) --------------
        // Kotlin local functions cannot forward-reference each other, so the
        // three mutually-calling steps are held in typed lambdas declared first.
        var handleHunkStateReply: (JumiCoreBridge.PocketReply) -> Unit = {}
        var submitHunkSelection: (String, String, String?) -> Unit = { _, _, _ -> }
        var confirmUndo: (PocketHunkReview.UndoEntry) -> Unit = {}

        fun parseHunkState(raw: String): PocketHunkReview.ReviewState? {
            if (raw.isBlank()) return null
            return try {
                val obj = JSONObject(raw)
                val filesArr = obj.optJSONArray("files") ?: JSONArray()
                val files = mutableListOf<PocketHunkReview.ReviewFile>()
                val acceptedFiles = mutableListOf<String>()
                var accepted = 0
                var rejected = 0
                var pending = 0
                for (i in 0 until filesArr.length()) {
                    val f = filesArr.optJSONObject(i) ?: continue
                    val path = f.optString("relative_path", "")
                    val hunkArr = f.optJSONArray("hunks") ?: JSONArray()
                    val hunks = mutableListOf<PocketHunkReview.Hunk>()
                    var fileAccepted = 0
                    for (j in 0 until hunkArr.length()) {
                        val h = hunkArr.optJSONObject(j) ?: continue
                        val hunkState = h.optString("state", PocketHunkReview.STATE_PENDING)
                        if (hunkState == PocketHunkReview.STATE_ACCEPTED) {
                            accepted++
                            fileAccepted++
                        } else if (hunkState == PocketHunkReview.STATE_REJECTED) {
                            rejected++
                        } else {
                            pending++
                        }
                        hunks.add(
                            PocketHunkReview.Hunk(
                                id = h.optString("id", ""),
                                fileIndex = h.optInt("file_index", i),
                                hunkIndex = h.optInt("index", j),
                                header = h.optString("header", ""),
                                added = h.optInt("added", 0),
                                removed = h.optInt("removed", 0),
                                text = h.optString("text", ""),
                                state = hunkState,
                            )
                        )
                    }
                    if (fileAccepted > 0) acceptedFiles.add(path)
                    files.add(PocketHunkReview.ReviewFile(path, hunks))
                }
                PocketHunkReview.ReviewState(
                    patchId = obj.optString("patch_id", ""),
                    status = obj.optString("status", ""),
                    files = files,
                    approvalDigest = obj.optString("approval_digest", ""),
                    canApply = obj.optBoolean("can_apply", false),
                    acceptedHunkCount = accepted,
                    rejectedHunkCount = rejected,
                    pendingHunkCount = pending,
                    acceptedFiles = acceptedFiles,
                )
            } catch (t: Throwable) {
                null
            }
        }

        fun hunkStateColor(hunkState: String): Int = when (hunkState) {
            PocketHunkReview.STATE_ACCEPTED -> Color.parseColor("#7BD88F")
            PocketHunkReview.STATE_REJECTED -> Color.parseColor("#F28B82")
            else -> Color.parseColor("#D0D0D0")
        }

        fun renderHunkCards() {
            hunkContainer.removeAllViews()
            val state = pendingHunkState
            if (state == null || pendingPatchId.isBlank()) {
                hunkCountsText.text = ""
                return
            }
            hunkCountsText.text =
                "Hunks: " + PocketHunkReview.countsLabel(
                    state.acceptedHunkCount,
                    state.rejectedHunkCount,
                    state.pendingHunkCount,
                ) + "\n" + PocketHunkReview.applyButtonLabel(state) +
                " · swipe right = accept, left = reject, or use the buttons."
            approvePatchBtn.text = PocketHunkReview.applyButtonLabel(state)
            approvePatchBtn.isEnabled = state.canApply
            patchApprovalBox.text = PocketHunkReview.approvalLabel(state)
            val swipeThreshold = ViewConfiguration.get(this).scaledTouchSlop * 4f
            for (file in state.files) {
                if (file.hunks.isEmpty()) continue
                val fileLabel = TextView(this)
                fileLabel.text = file.relativePath
                fileLabel.setTypeface(Typeface.MONOSPACE, Typeface.BOLD)
                fileLabel.textSize = 13f
                hunkContainer.addView(fileLabel)
                val shortcutRow = LinearLayout(this)
                shortcutRow.orientation = LinearLayout.HORIZONTAL
                val acceptAll = Button(this)
                acceptAll.text = "Accept all"
                acceptAll.isAllCaps = false
                acceptAll.isEnabled = state.status == "previewed"
                acceptAll.setOnClickListener {
                    submitHunkSelection("", PocketHunkReview.STATE_ACCEPTED, file.relativePath)
                }
                val rejectAll = Button(this)
                rejectAll.text = "Reject all"
                rejectAll.isAllCaps = false
                rejectAll.isEnabled = state.status == "previewed"
                rejectAll.setOnClickListener {
                    submitHunkSelection("", PocketHunkReview.STATE_REJECTED, file.relativePath)
                }
                shortcutRow.addView(acceptAll)
                shortcutRow.addView(rejectAll)
                hunkContainer.addView(shortcutRow)
                for (hunk in file.hunks) {
                    val card = LinearLayout(this)
                    card.orientation = LinearLayout.VERTICAL
                    card.setPadding(20, 14, 20, 14)
                    card.setBackgroundColor(Color.parseColor("#141414"))
                    val cardParams = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT,
                    )
                    cardParams.setMargins(0, 8, 0, 8)
                    card.layoutParams = cardParams
                    val title = TextView(this)
                    title.text = PocketHunkReview.cardTitle(file.relativePath, hunk)
                    title.setTextColor(hunkStateColor(hunk.state))
                    title.textSize = 13f
                    title.setTypeface(Typeface.MONOSPACE)
                    title.setPadding(0, 0, 0, 8)
                    val body = TextView(this)
                    body.text = hunk.text
                    // Collapsed by default; tap the title (or swipe) to review it.
                    body.visibility = View.GONE
                    body.textSize = 12f
                    body.setTypeface(Typeface.MONOSPACE)
                    val actions = LinearLayout(this)
                    actions.orientation = LinearLayout.HORIZONTAL
                    val acceptBtn = Button(this)
                    acceptBtn.text = "Accept hunk"
                    acceptBtn.isAllCaps = false
                    acceptBtn.isEnabled = state.status == "previewed"
                    acceptBtn.setOnClickListener {
                        submitHunkSelection(hunk.id, PocketHunkReview.STATE_ACCEPTED, null)
                    }
                    val rejectBtn = Button(this)
                    rejectBtn.text = "Reject hunk"
                    rejectBtn.isAllCaps = false
                    rejectBtn.isEnabled = state.status == "previewed"
                    rejectBtn.setOnClickListener {
                        submitHunkSelection(hunk.id, PocketHunkReview.STATE_REJECTED, null)
                    }
                    actions.addView(acceptBtn)
                    actions.addView(rejectBtn)
                    card.addView(title)
                    card.addView(body)
                    card.addView(actions)

                    fun attachSwipe(target: View, onTap: () -> Unit) {
                        var downX = 0f
                        var downY = 0f
                        target.setOnTouchListener { _, event ->
                            when (event.actionMasked) {
                                MotionEvent.ACTION_DOWN -> {
                                    downX = event.rawX
                                    downY = event.rawY
                                    true
                                }
                                MotionEvent.ACTION_UP -> {
                                    val dx = event.rawX - downX
                                    val dy = event.rawY - downY
                                    val outcome = if (abs(dy) < abs(dx) / 2f) {
                                        PocketHunkReview.swipeOutcome(dx, swipeThreshold)
                                    } else {
                                        null
                                    }
                                    if (outcome != null) {
                                        submitHunkSelection(hunk.id, outcome, null)
                                    } else {
                                        onTap()
                                    }
                                    true
                                }
                                else -> true
                            }
                        }
                    }
                    attachSwipe(title) {
                        body.visibility = if (body.visibility == View.VISIBLE) View.GONE else View.VISIBLE
                    }
                    attachSwipe(card) { }
                    hunkContainer.addView(card)
                }
            }
        }

        handleHunkStateReply = fun(reply: JumiCoreBridge.PocketReply) {
            if (!reply.ok) {
                hunkCountsText.text = "Hunk review unavailable: ${reply.reason.ifBlank { "unknown" }}"
                return
            }
            val parsed = parseHunkState(reply.hunkStateJson)
            if (parsed == null) {
                hunkCountsText.text = "Hunk review unavailable: unreadable state"
                return
            }
            pendingHunkState = parsed
            renderHunkCards()
        }

        fun refreshHunkState(wid: String, patchId: String) {
            if (patchId.isBlank()) return
            val transport = pocketTransport() ?: return
            executor.execute {
                val reply = transport.pocketHunkState(wid, patchId)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId == wid && pendingPatchId == patchId) {
                        handleHunkStateReply(reply)
                    }
                }
            }
        }

        submitHunkSelection = fun(hunkId: String, newState: String, filePath: String?) {
            val wid = controller.activeInspection?.workspaceId ?: return
            val state = pendingHunkState ?: return
            val patchId = pendingPatchId.ifBlank { state.patchId }
            if (patchId.isBlank()) return
            val transport = pocketTransport() ?: run {
                hunkCountsText.text = "Pocket Runtime transport unavailable."
                return
            }
            if (state.status != "previewed") {
                hunkCountsText.text = "This patch is no longer awaiting hunk review."
                return
            }
            // A selection change invalidates any ticked approval: the digest
            // is bound to the exact accepted-hunk set.
            patchApprovalBox.isChecked = false
            approvedHunkDigest = ""
            hunkCountsText.text = "Saving hunk selection..."
            executor.execute {
                val reply = if (filePath != null) {
                    transport.pocketHunkSelectFile(wid, patchId, filePath, newState)
                } else {
                    transport.pocketHunkSelect(wid, patchId, hunkId, newState)
                }
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId == wid && pendingPatchId == patchId) {
                        handleHunkStateReply(reply)
                    }
                }
            }
        }

        fun parseStringList(obj: JSONObject, key: String): List<String> {
            val arr = obj.optJSONArray(key) ?: return emptyList()
            val out = mutableListOf<String>()
            for (i in 0 until arr.length()) {
                val value = arr.optString(i, "")
                if (value.isNotBlank()) out.add(value)
            }
            return out
        }

        fun parseUndoFilePaths(obj: JSONObject): List<String> {
            val arr = obj.optJSONArray("files") ?: return emptyList()
            val out = mutableListOf<String>()
            for (i in 0 until arr.length()) {
                val f = arr.optJSONObject(i) ?: continue
                val path = f.optString("relative_path", "")
                if (path.isNotBlank()) out.add(path)
            }
            return out
        }

        fun parseUndoEntries(raw: String): List<PocketHunkReview.UndoEntry> {
            val arr = parseJsonArray(raw)
            val out = mutableListOf<PocketHunkReview.UndoEntry>()
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                out.add(
                    PocketHunkReview.UndoEntry(
                        undoId = o.optString("undo_id", ""),
                        taskLabel = o.optString("task_label", ""),
                        status = o.optString("status", ""),
                        appliedTs = o.optDouble("applied_ts", 0.0),
                        baseHead = o.optString("base_head", ""),
                        baseBranch = o.optString("base_branch", ""),
                        restoreFiles = parseStringList(o, "restore_files"),
                        removeFiles = parseStringList(o, "remove_files"),
                        files = parseUndoFilePaths(o),
                        canUndo = o.optBoolean("can_undo", false),
                    )
                )
            }
            return out
        }

        fun renderUndoHistory() {
            undoHistoryContainer.removeAllViews()
            if (undoEntries.isEmpty()) {
                undoHistoryText.text = "Undo history: no applied changes yet."
                return
            }
            undoHistoryText.text = "Undo history (latest first)"
            for (entry in undoEntries) {
                val row = LinearLayout(this)
                row.orientation = LinearLayout.HORIZONTAL
                val label = TextView(this)
                label.text = PocketHunkReview.undoHistoryLine(entry)
                label.textSize = 12f
                label.setTypeface(Typeface.MONOSPACE)
                label.layoutParams = LinearLayout.LayoutParams(
                    0,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    1f,
                )
                val undoBtn = Button(this)
                undoBtn.text = if (entry.status == "undone") "Undone" else "Undo"
                undoBtn.isAllCaps = false
                undoBtn.isEnabled = PocketHunkReview.canUndo(entry.status, entry.undoId.isNotBlank())
                undoBtn.contentDescription = if (undoBtn.isEnabled) {
                    "Undo applied change: ${entry.taskLabel.ifBlank { "task" }}"
                } else {
                    "Undo unavailable for this change"
                }
                undoBtn.setOnClickListener { confirmUndo(entry) }
                row.addView(label)
                row.addView(undoBtn)
                undoHistoryContainer.addView(row)
            }
        }

        fun refreshUndoHistory(wid: String) {
            val transport = pocketTransport() ?: return
            executor.execute {
                val reply = transport.pocketUndoHistory(wid)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    if (!reply.ok) {
                        undoHistoryText.text = "Undo history unavailable: ${reply.reason.ifBlank { "unknown" }}"
                        return@runOnUiThread
                    }
                    undoEntries = parseUndoEntries(reply.historyJson)
                    renderUndoHistory()
                }
            }
        }

        fun runUndo(wid: String, undoId: String) {
            val transport = pocketTransport() ?: run {
                undoHistoryText.text = "Pocket Runtime transport unavailable."
                return
            }
            undoHistoryText.text = "Restoring pre-apply files (checking hashes + branch/HEAD)..."
            executor.execute {
                val reply = transport.pocketUndoApply(wid, undoId, true)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    if (!reply.ok) {
                        undoHistoryText.text =
                            "Undo blocked: ${reply.reason.ifBlank { "unknown" }}. Nothing was written."
                        Toast.makeText(
                            this@PocketRuntimeActivity,
                            "Undo blocked: ${reply.reason.ifBlank { "unknown" }}",
                            Toast.LENGTH_LONG,
                        ).show()
                    } else {
                        undoHistoryText.text = "Undone and verified (${reply.undoId})."
                        Toast.makeText(
                            this@PocketRuntimeActivity, "Undone", Toast.LENGTH_SHORT,
                        ).show()
                        refreshGitState(wid)
                    }
                    refreshUndoHistory(wid)
                }
            }
        }

        // Notification tap / app-kill resume: recover the workspace card (no
        // network) and open the exact task result or the preview waiting for
        // approval. Nothing is re-generated, re-applied or re-tested here.
        fun openTaskFromIntent(raw: Intent?) {
            val taskId = raw?.getStringExtra(PocketCompletion.EXTRA_OPEN_TASK_ID).orEmpty()
            val workspaceId = raw?.getStringExtra(PocketCompletion.EXTRA_OPEN_WORKSPACE_ID).orEmpty()
            if (taskId.isBlank() || workspaceId.isBlank()) return
            val openKey = "$workspaceId:$taskId"
            if (openedTaskKey == openKey) return
            openedTaskKey = openKey
            activeTaskId = taskId
            val transport = pocketTransport() ?: run {
                receiptText.text = "Task result unavailable: Pocket Runtime transport not loaded."
                return
            }
            receiptText.text = "Opening the task result..."
            executor.execute {
                val card = transport.pocketWorkspaceCard(workspaceId)
                val resume = transport.pocketResumeTask(workspaceId, taskId)
                val status = transport.pocketTaskStatus(workspaceId, taskId)
                runOnUiThread {
                    if (card.ok) {
                        val state = PocketInspectionUiState(
                            workspaceId = card.workspaceId,
                            sourceLabel = card.sourceLabel,
                            category = card.category,
                            supportLevel = card.supportLevel,
                            detectedLanguages = parseStringArray(card.detectedLanguagesJson),
                            detectedDependencies = parseStringArray(card.detectedDependenciesJson),
                            compatibilityReason = card.compatibilityReason,
                            securityOverallSeverity = card.securityOverallSeverity,
                            securityFindings = parseFindings(card.securityFindingsJson),
                            networkPolicy = card.networkPolicy.ifBlank { "denied_by_default" },
                            personalMemoryAccess = card.personalMemoryAccess,
                            credentialsAccess = card.credentialsAccess,
                            sourceMode = card.sourceMode,
                            cloneState = card.cloneState,
                            historyAvailable = card.historyAvailable,
                            indexFiles = card.indexFiles,
                            branch = card.branch,
                            headCommit = card.headCommit,
                            jobId = card.jobId,
                            pacingState = card.pacingState,
                        )
                        controller.onInspectionLoaded(state)
                        refreshRecovery?.invoke()
                        reportText.text = buildReportText(state)
                        approveBox.isChecked = false
                        depsBox.isChecked = false
                        runBtn.isEnabled = false
                        refreshGitState(workspaceId)
                        refreshRulesState(workspaceId)
                        refreshUndoHistory(workspaceId)
                    }
                    receiptText.text = if (status.ok) {
                        "Task result: ${status.status}\n${status.stateText}"
                    } else {
                        "Task result unavailable: ${status.reason.ifBlank { resume.reason.ifBlank { "unknown_task" } }}"
                    }
                    if (resume.ok) {
                        diffText.text = "Resume: ${resume.status} (next: ${resume.resumeAction.ifBlank { "none" }})\n${resume.stateText}"
                        if (resume.patchId.isNotBlank()) {
                            pendingPatchId = resume.patchId
                            refreshHunkState(workspaceId, resume.patchId)
                        }
                    }
                    if (status.ok) showTestSummary(status.testSummary)
                    deliverPendingNotices()
                }
            }
        }
        openTaskFromNotice = { raw -> openTaskFromIntent(raw) }

        // Mandatory confirmation every time: undo restores/deletes files, and
        // only the positive button of this dialog calls the undo transport.
        confirmUndo = fun(entry: PocketHunkReview.UndoEntry) {
            val wid = controller.activeInspection?.workspaceId ?: return
            val gate = PocketHunkReview.undoGateReason(entry, confirmed = true)
            if (gate != null) {
                undoHistoryText.text = gate
                return
            }
            val dialog = AlertDialog.Builder(this)
                .setTitle(PocketHunkReview.undoConfirmationTitle())
                .setMessage(PocketHunkReview.undoConfirmationText(entry))
                .setNegativeButton("Cancel") { d, _ -> d.dismiss() }
                .setPositiveButton("Undo") { d, _ ->
                    d.dismiss()
                    runUndo(wid, entry.undoId)
                }
                .create()
            dialog.show()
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
                    refreshRecovery?.invoke()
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
                    refreshUndoHistory(state.workspaceId)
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
                    pacingInput.memoryLow, pacingInput.memoryAvailRatio,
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
                    refreshRecovery?.invoke()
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
                    refreshUndoHistory(reply.workspaceId)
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
                    if (reply.ok) {
                        val files = parseStringArray(reply.filesJson)
                        populateFileTree(files)
                        diffText.text = if (files.isEmpty()) "No matching files."
                        else "${files.size} matching files. Tap a file in the tree to open it."
                    } else {
                        diffText.text = "Blocked: ${reply.reason}"
                    }
                }
            }
        }

        // Gap #5: IDE open view. Bounded content + explicit read-only cap for
        // binary/oversize files; the full disk sha becomes the save base.
        fileEditor.addTextChangedListener(object : android.text.TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) {}
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) {}
            override fun afterTextChanged(s: android.text.Editable?) {
                if (ideSyncingEditor) return
                val text = s?.toString() ?: ""
                ideLineNumbers.text = PocketIde.lineNumbers(text)
                val open = ideOpen ?: return
                ideStatusText.text = PocketIde.openStatusLine(open) + "\n" +
                    PocketIde.dirtyLabel(open.content, text, open.readOnly)
            }
        })

        openIdeFile = { wid, path, line ->
            val transport = pocketTransport()
            if (transport == null) {
                ideStatusText.text = "Pocket Runtime transport unavailable."
            } else {
                executor.execute {
                    val reply = transport.pocketIdeOpen(wid, path)
                    runOnUiThread {
                        if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                        if (!reply.ok) {
                            ideStatusText.text = "Open failed: ${reply.reason.ifBlank { "unknown" }}"
                        } else {
                            val meta = try {
                                JSONObject(reply.filesJson.ifBlank { "{}" })
                            } catch (t: Throwable) {
                                JSONObject()
                            }
                            val open = PocketIde.OpenFile(
                                relativePath = meta.optString("relative_path", path),
                                content = reply.fileContent,
                                sha256 = reply.fileSha256,
                                size = meta.optInt("size", 0),
                                lineCount = meta.optInt("line_count", PocketIde.totalLines(reply.fileContent)),
                                readOnly = meta.optBoolean("read_only", false),
                                capReason = meta.optString("cap_reason", ""),
                                truncated = meta.optBoolean("truncated", false),
                                binary = meta.optBoolean("binary", false),
                                exists = meta.optBoolean("exists", true),
                                editable = meta.optBoolean("editable", false),
                            )
                            ideOpen = open
                            ideBaseSha = open.sha256
                            idePath = open.relativePath
                            val shown = if (open.editable) open.content else if (open.binary) "" else open.content
                            ideSyncingEditor = true
                            fileEditor.setText(shown)
                            ideSyncingEditor = false
                            fileEditor.isEnabled = open.editable
                            fileEditor.isFocusable = open.editable
                            pendingEditSha = open.sha256
                            pendingEditPath = open.relativePath
                            pendingEditText = shown
                            val total = PocketIde.totalLines(shown)
                            val target = PocketIde.clampLine(line, total)
                            val sel = PocketIde.lineSelection(shown, target)
                            fileEditor.setSelection(sel.first, sel.second)
                            fileEditor.requestFocus()
                            ideLineNumbers.visibility = View.VISIBLE
                            ideLineNumbers.text = PocketIde.lineNumbers(shown)
                            diffText.text = PocketIde.capLabel(open.readOnly, open.capReason)
                            ideStatusText.text = PocketIde.openStatusLine(open) + "\n" +
                                PocketIde.dirtyLabel(open.content, shown, open.readOnly) +
                                (if (line > 1) "\n" + PocketIde.jumpStatus(PocketIde.JumpTarget(open.relativePath, target)) else "")
                        }
                    }
                }
            }
        }

        readFileBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val path = filePathInput.text.toString()
            openIdeFile?.invoke(wid, path, 1)
        }

        ideJumpBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val path = idePath.ifBlank { filePathInput.text.toString() }
            if (path.isBlank()) {
                ideStatusText.text = "Open a file before jumping."
                return@setOnClickListener
            }
            val wanted = ideLineInput.text.toString().trim().toIntOrNull() ?: 1
            val current = ideOpen
            if (current != null && current.relativePath == path) {
                ideBackStack.push(PocketIde.JumpTarget(path, PocketIde.lineOfOffset(fileEditor.text.toString(), fileEditor.selectionStart)))
                val text = fileEditor.text.toString()
                val target = PocketIde.clampLine(wanted, PocketIde.totalLines(text))
                val sel = PocketIde.lineSelection(text, target)
                fileEditor.setSelection(sel.first, sel.second)
                fileEditor.requestFocus()
                ideBackBtn.isEnabled = ideBackStack.canPop()
                ideStatusText.text = PocketIde.openStatusLine(current) + "\n" +
                    PocketIde.dirtyLabel(current.content, text, current.readOnly) + "\n" +
                    PocketIde.jumpStatus(PocketIde.JumpTarget(path, target))
            } else {
                ideBackStack.push(PocketIde.JumpTarget(path, wanted))
                openIdeFile?.invoke(wid, path, wanted)
            }
        }

        ideBackBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val target = ideBackStack.pop()
            ideBackBtn.isEnabled = ideBackStack.canPop()
            if (target == null) {
                ideStatusText.text = "No previous location."
            } else {
                openIdeFile?.invoke(wid, target.relativePath, target.line)
            }
        }

        ideDiagnosticsBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val transport = pocketTransport() ?: run {
                ideDiagnosticsContainer.removeAllViews()
                val row = TextView(this)
                row.text = "Pocket Runtime transport unavailable."
                ideDiagnosticsContainer.addView(row)
                return@setOnClickListener
            }
            executor.execute {
                val reply = transport.pocketIdeDiagnostics(wid)
                runOnUiThread {
                    ideDiagnosticsContainer.removeAllViews()
                    if (!reply.ok) {
                        val row = TextView(this)
                        row.text = "Diagnostics unavailable: ${reply.reason.ifBlank { "unknown" }}"
                        ideDiagnosticsContainer.addView(row)
                        return@runOnUiThread
                    }
                    var hasRun = reply.status != "none"
                    val rows = mutableListOf<PocketIde.DiagnosticRow>()
                    val arr = parseJsonArray(reply.filesJson)
                    for (i in 0 until arr.length()) {
                        val obj = arr.optJSONObject(i) ?: continue
                        val path = obj.optString("path", "")
                        val line = obj.optInt("line", 0)
                        if (path.isBlank() || line <= 0) continue
                        if (obj.optString("source", "").isNotBlank()) hasRun = true
                        rows.add(
                            PocketIde.DiagnosticRow(
                                severity = obj.optString("severity", "error"),
                                message = obj.optString("message", ""),
                                path = path,
                                line = line,
                                column = obj.optInt("column", 0),
                            )
                        )
                    }
                    val header = TextView(this)
                    header.text = reply.fileContent.ifBlank { PocketIde.diagnosticsHeader(rows.size, hasRun) }
                    ideDiagnosticsContainer.addView(header)
                    if (rows.isEmpty() && reply.fileContent.isBlank()) {
                        val empty = TextView(this)
                        empty.text = PocketIde.diagnosticsEmpty(hasRun)
                        ideDiagnosticsContainer.addView(empty)
                    }
                    for (row in rows.take(80)) {
                        val button = Button(this)
                        button.isAllCaps = false
                        button.text = PocketIde.diagnosticRowText(row)
                        button.setOnClickListener {
                            ideBackStack.push(PocketIde.JumpTarget(idePath.ifBlank { row.path }, ideLineInput.text.toString().toIntOrNull() ?: 1))
                            ideBackBtn.isEnabled = ideBackStack.canPop()
                            openIdeFile?.invoke(wid, row.path, row.line)
                        }
                        ideDiagnosticsContainer.addView(button)
                    }
                }
            }
        }

        previewEditBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val open = ideOpen
            val path = idePath.ifBlank { filePathInput.text.toString() }
            val draft = fileEditor.text.toString()
            if (path.isBlank()) {
                diffText.text = "Open a file first."
                return@setOnClickListener
            }
            val gate = PocketIde.saveGateReason(open, draft, ideBaseSha)
            if (gate != null) {
                diffText.text = gate
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Preparing a diff preview through the patch gate..."
            executor.execute {
                val reply = transport.pocketIdeSavePreview(wid, path, draft, ideBaseSha)
                runOnUiThread {
                    if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "unknown" }}"
                        return@runOnUiThread
                    }
                    when (reply.status) {
                        "conflict" -> {
                            // Stale base: overwrite refused with zero writes; only reload/discard.
                            ideBaseSha = ""
                            pendingEditSha = ""
                            diffText.text = PocketIde.conflictWarning(path, reply.fileSha256) + "\n" +
                                PocketIde.staleConflictText(path)
                            ideStatusText.text = "Save refused — reload or discard only."
                        }
                        "refused" -> diffText.text = "Save refused: ${reply.reason.ifBlank { "read-only" }}"
                        "unchanged" -> diffText.text = "No unsaved changes."
                        "preview" -> {
                            // Draft now lives in a #2 patch preview: hunks + exact approval binding apply it.
                            pendingEditSha = ""
                            pendingEditPath = path
                            pendingEditText = draft
                            pendingPatchId = reply.patchId
                            try {
                                val arr = JSONArray()
                                val entry = JSONObject()
                                entry.put("relative_path", path)
                                entry.put("diff", reply.diffText)
                                arr.put(entry)
                                loadPatchFiles(arr.toString())
                            } catch (t: Throwable) {
                                // change list is display-only; hunk state below is authoritative
                            }
                            refreshHunkState(wid, reply.patchId)
                            diffText.text = (reply.diffText.ifBlank { "No file changes in this diff." }) +
                                "\n\nPreview only — nothing written yet. Review hunks, tick approval and apply."
                        }
                        else -> diffText.text = "Save status: ${reply.status.ifBlank { "unknown" }}"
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
                        refreshUndoHistory(inspection.workspaceId)
                    }
                }
            }
        }

        fun clearPlan() {
            pendingPlanId = ""
            planApproveBtn.isEnabled = false
            planCancelBtn.isEnabled = false
            planText.visibility = View.GONE
            planText.text = ""
        }

        fun applyGenerationReply(wid: String, reply: JumiCoreBridge.PocketReply) {
            if (!reply.ok) {
                pendingPatchId = ""
                clearChangeSet()
                diffText.text = "Blocked: ${reply.reason.ifBlank { "generation_failed" }}"
                return
            }
            pendingPatchId = reply.patchId
            if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
            approveBox.isChecked = false
            controller.onUserApprovalChanged(false, false)
            runBtn.isEnabled = false
            loadPatchFiles(reply.patchFilesJson)
            refreshHunkState(wid, reply.patchId)
            val roundLine = if (reply.patchId.isNotBlank()) {
                "\n${PocketCompletion.roundLabel(reply.roundNo + 1, 3)}."
            } else {
                ""
            }
            val baseNote = if (reply.branch.isNotBlank() || reply.headCommit.isNotBlank()) {
                "\nBound to branch ${reply.branch.ifBlank { "(detached)" }} @ ${reply.headCommit.take(7)}."
            } else {
                "\nSnapshot workspace (no Git history)."
            }
            diffText.text = reply.diffText.ifBlank { "No file changes in this diff." } + baseNote + roundLine +
                "\n\nReview each hunk card: swipe right to accept, left to reject (or use the buttons), " +
                "then tick approval and tap Apply. Every round needs its own approval."
        }

        // Gap #5: plan preview first. Cancel = zero generation, zero writes,
        // zero tests. Approve starts generation only (not apply approval).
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
            clearPlan()
            diffText.text = "Building a plan preview (read-only, no model call)..."
            executor.execute {
                val reply = transport.pocketPlanTask(wid, instruction)
                runOnUiThread {
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "plan_failed" }}"
                    } else {
                        pendingPlanId = reply.planId
                        planText.text = reply.planText.ifBlank { reply.planJson }
                        planText.visibility = View.VISIBLE
                        planApproveBtn.isEnabled = reply.planId.isNotBlank()
                        planCancelBtn.isEnabled = reply.planId.isNotBlank()
                        diffText.text = PocketCompletion.planApproveNote()
                    }
                }
            }
        }

        planCancelBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val planId = pendingPlanId
            if (planId.isBlank()) {
                diffText.text = "No plan is waiting for review."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            executor.execute {
                val reply = transport.pocketCancelPlan(wid, planId)
                runOnUiThread {
                    clearPlan()
                    diffText.text = if (reply.ok) {
                        "Plan cancelled. Nothing was generated, written or tested."
                    } else {
                        "Blocked: ${reply.reason.ifBlank { "plan_cancel_failed" }}"
                    }
                }
            }
        }

        planApproveBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val planId = pendingPlanId
            if (planId.isBlank()) {
                diffText.text = "Preview a plan first."
                return@setOnClickListener
            }
            planApproveBtn.isEnabled = false
            planCancelBtn.isEnabled = false
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            diffText.text = "Plan approved — generating round 1 of 3 (nothing is applied yet)..."
            executor.execute {
                val reply = transport.pocketApprovePlan(wid, planId, true)
                runOnUiThread {
                    clearPlan()
                    applyGenerationReply(wid, reply)
                    deliverPendingNotices()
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
            val hunkState = pendingHunkState
            if (hunkState == null) {
                // No hunk cards for this patch record: fall back to the
                // existing file-level apply path (still explicit approval and
                // still snapshotted for one-tap undo).
                val transport = pocketTransport() ?: run {
                    diffText.text = "Pocket Runtime transport unavailable."
                    return@setOnClickListener
                }
                val patchId = pendingPatchId
                diffText.text = "Applying the explicitly approved change set (file-level)..."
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
                                "An undo entry was saved — see Undo history."
                            refreshGitState(wid)
                            refreshUndoHistory(wid)
                            deliverPendingNotices()
                        }
                    }
                }
                return@setOnClickListener
            }
            val hunkBlocked = PocketHunkReview.applyGateReason(
                pendingPatchId.isNotBlank(), hunkState, patchApprovalBox.isChecked,
            )
            if (hunkBlocked != null) {
                diffText.text = hunkBlocked
                return@setOnClickListener
            }
            // The approval tap names the files and accepted-hunk count and is
            // bound to the digest captured when the box was ticked. If the
            // selection changed after ticking, the digest no longer matches.
            val digest = approvedHunkDigest
            if (digest.isBlank() || digest != hunkState.approvalDigest) {
                patchApprovalBox.isChecked = false
                approvedHunkDigest = ""
                diffText.text = "The accepted hunk set changed — tick the approval box again for the current selection."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                diffText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val patchId = pendingPatchId
            val acceptedCount = hunkState.acceptedHunkCount
            val filesLabel = hunkState.acceptedFilesLabel
            diffText.text = "Applying $acceptedCount accepted ${PocketHunkReview.hunkWord(acceptedCount)} to: $filesLabel..."
            executor.execute {
                val reply = transport.pocketApproveHunks(wid, patchId, digest, true)
                runOnUiThread {
                    pendingPatchId = ""
                    clearChangeSet()
                    if (!reply.ok) {
                        diffText.text = "Blocked: ${reply.reason.ifBlank { "apply_failed" }}. Nothing was written."
                    } else {
                        if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
                        approveBox.isChecked = false
                        controller.onUserApprovalChanged(false, false)
                        runBtn.isEnabled = false
                        diffText.text = "Applied $acceptedCount accepted ${PocketHunkReview.hunkWord(acceptedCount)} " +
                            "and verified (${reply.newSha256.take(12)}). An undo entry was saved — see Undo history. " +
                            "An edit clears run approval: check the approval box again before running tests."
                        refreshGitState(wid)
                        refreshUndoHistory(wid)
                        deliverPendingNotices()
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
                    showTestSummary(reply.testSummary)
                    deliverPendingNotices()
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
            diffText.text = "Preparing the next bounded fix round from the real failure output..."
            executor.execute {
                val reply = transport.pocketTaskFix(wid, taskId)
                runOnUiThread {
                    applyGenerationReply(wid, reply)
                    deliverPendingNotices()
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

        // Ticking binds the approval to the exact accepted-hunk set of that
        // moment; any later selection change unticks and clears the digest.
        patchApprovalBox.setOnCheckedChangeListener { _, checked ->
            approvedHunkDigest = if (checked) (pendingHunkState?.approvalDigest ?: "") else ""
        }

        undoRefreshBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId
            if (wid == null) {
                undoHistoryText.text = "Inspect a repository first."
            } else {
                undoHistoryText.text = "Reading undo history..."
                refreshUndoHistory(wid)
            }
        }

        // Gap #5: resume from the persisted checkpoint after an app kill.
        resumeTaskBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: run {
                receiptText.text = "Inspect a repository first (or tap the task notification)."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: run {
                receiptText.text = "Pocket Runtime transport unavailable."
                return@setOnClickListener
            }
            val taskId = activeTaskId
            receiptText.text = "Reading the task checkpoint..."
            executor.execute {
                val reply = transport.pocketResumeTask(wid, taskId)
                runOnUiThread {
                    if (!reply.ok) {
                        receiptText.text = "Blocked: ${reply.reason.ifBlank { "resume_failed" }}"
                    } else {
                        if (reply.taskId.isNotBlank()) activeTaskId = reply.taskId
                        val roundText = PocketCompletion.roundLabel(reply.roundNo + 1, 3)
                        receiptText.text = listOf(roundText, "next: ${reply.resumeAction.ifBlank { "none" }}")
                            .filter { it.isNotBlank() }.joinToString(" | ") + "\n" + reply.stateText
                        if (reply.patchId.isNotBlank()) {
                            pendingPatchId = reply.patchId
                            refreshHunkState(wid, reply.patchId)
                        }
                        deliverPendingNotices()
                    }
                }
            }
        }

        // Gap #4: the stored toggle reflects the real system state; it is only
        // enabled after that state was read, and permission denial shares the
        // same honest line (request system permission, else open Settings).
        noticeToggle.setOnCheckedChangeListener { _, checked ->
            if (syncingNoticeToggle) return@setOnCheckedChangeListener
            noticePrefs.edit().putBoolean("codes_completion_enabled", checked).apply()
            if (checked) {
                requestNotificationPermissionOrSettings()
            } else {
                refreshNotificationState()
            }
        }
        noticePermissionBtn.setOnClickListener { requestNotificationPermissionOrSettings() }
        testDetailsBtn.setOnClickListener {
            testDetailsShown = !testDetailsShown
            testDetailsText.visibility = if (testDetailsShown) View.VISIBLE else View.GONE
            testDetailsBtn.text = if (testDetailsShown) "Hide test details" else "Show test details"
        }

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

        // Gap #6: explicit stage selection (never add-all), gated branch create/switch, gated abort.
        gitStageBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val checked = parseStringArray(if (commitFilesContainer.childCount > 0) collectSelectedCommitPaths() else "[]")
            val gate = PocketGitWorkflow.stageGateReason(checked)
            if (gate != null) {
                diffText.text = gate
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: return@setOnClickListener
            executor.execute {
                val reply = transport.pocketGitStage(wid, JSONArray(checked).toString(), true)
                runOnUiThread {
                    diffText.text = if (reply.ok) {
                        "Staged: ${parseStringArray(reply.selectedPathsJson).joinToString(", ").ifBlank { "none" }}"
                    } else {
                        "Stage refused: ${reply.reason.ifBlank { "unknown" }}"
                    }
                    refreshGitState(wid)
                }
            }
        }

        gitBranchCreateBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val name = gitBranchInput.text.toString().trim()
            val invalid = PocketGitWorkflow.branchNameError(name)
            if (invalid != null) {
                diffText.text = invalid
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: return@setOnClickListener
            AlertDialog.Builder(this)
                .setTitle("Create branch?")
                .setMessage(PocketGitWorkflow.branchCreateConfirmText(name))
                .setPositiveButton("Create") { _, _ ->
                    executor.execute {
                        val reply = transport.pocketGitBranchCreate(wid, name, true)
                        runOnUiThread {
                            if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                            diffText.text = if (reply.ok) "Created branch ${reply.branch} at ${reply.headCommit.take(7)}."
                            else "Branch create refused: ${reply.reason.ifBlank { "unknown" }}"
                            refreshGitState(wid)
                        }
                    }
                }
                .setNegativeButton("Cancel", null)
                .show()
        }

        gitBranchSwitchBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            val name = gitBranchInput.text.toString().trim()
            val invalid = PocketGitWorkflow.branchNameError(name)
            if (invalid != null) {
                diffText.text = invalid
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: return@setOnClickListener
            AlertDialog.Builder(this)
                .setTitle("Switch branch?")
                .setMessage(PocketGitWorkflow.branchSwitchConfirmText(name))
                .setPositiveButton("Switch") { _, _ ->
                    executor.execute {
                        val reply = transport.pocketGitBranchSwitch(wid, name, true)
                        runOnUiThread {
                            if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                            diffText.text = if (reply.ok) {
                                "Now on ${reply.branch} (${reply.headCommit.take(7)})."
                            } else if (reply.reason == "checkout_dirty_worktree") {
                                "Switch refused — uncommitted changes:\n" + stateField(reply.stateText, "detail")
                            } else {
                                "Switch refused: ${reply.reason.ifBlank { "unknown" }}"
                            }
                            refreshGitState(wid)
                        }
                    }
                }
                .setNegativeButton("Cancel", null)
                .show()
        }

        gitAbortBtn.setOnClickListener {
            val wid = controller.activeInspection?.workspaceId ?: return@setOnClickListener
            if (!gitConflictState.inProgress) {
                diffText.text = "No merge/rebase is in progress."
                return@setOnClickListener
            }
            val transport = pocketTransport() ?: return@setOnClickListener
            AlertDialog.Builder(this)
                .setTitle("Abort in-progress operation?")
                .setMessage(PocketGitWorkflow.abortConfirmText(gitConflictState))
                .setPositiveButton("Abort") { _, _ ->
                    executor.execute {
                        val reply = transport.pocketGitAbort(wid, true)
                        runOnUiThread {
                            if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                            diffText.text = if (reply.ok) {
                                "Aborted. Restored: ${parseStringArray(reply.filesJson).joinToString(", ").ifBlank { "none" }}"
                            } else {
                                "Abort refused: ${reply.reason.ifBlank { "unknown" }}"
                            }
                            refreshGitState(wid)
                        }
                    }
                }
                .setNegativeButton("Cancel", null)
                .show()
        }

        // Gap #7: recovery scan lists tasks; resume only after explicit confirmation.
        fun renderRecoveryTasks() {
            recoveryContainer.removeAllViews()
            recoveryStatusText.text = PocketRecovery.scanHeader(recoveryTasks)
            for (task in recoveryTasks) {
                val row = LinearLayout(this)
                row.orientation = LinearLayout.VERTICAL
                val label = TextView(this)
                label.text = PocketRecovery.rowText(task)
                row.addView(label)
                if (task.resumable) {
                    val resumeBtn = Button(this)
                    resumeBtn.text = "Resume"
                    resumeBtn.isAllCaps = false
                    resumeBtn.setOnClickListener {
                        val transport = pocketTransport() ?: return@setOnClickListener
                        AlertDialog.Builder(this)
                            .setTitle(PocketRecovery.resumeConfirmTitle(task))
                            .setMessage(PocketRecovery.resumeConfirmText(task))
                            .setPositiveButton("Resume") { _, _ ->
                                executor.execute {
                                    val reply = transport.pocketRecoveryResume(task.taskId, true)
                                    runOnUiThread {
                                        val status = if (reply.ok) reply.status else "refused"
                                        val reason = if (reply.ok) reply.reason else reply.reason.ifBlank { "unknown" }
                                        recoveryStatusText.text = PocketRecovery.resumeResultText(status, reason)
                                        refreshRecovery?.invoke()
                                    }
                                }
                            }
                            .setNegativeButton("Cancel", null)
                            .show()
                    }
                    row.addView(resumeBtn)
                }
                recoveryContainer.addView(row)
            }
        }

        refreshRecovery = {
            val transport = pocketTransport()
            if (transport == null) {
                recoveryStatusText.text = "Pocket Runtime transport unavailable."
            } else {
                executor.execute {
                    val reply = transport.pocketRecoveryScan()
                    runOnUiThread {
                        if (!reply.ok) {
                            recoveryStatusText.text = "Recovery scan unavailable: ${reply.reason.ifBlank { "unknown" }}"
                            return@runOnUiThread
                        }
                        val tasks = mutableListOf<PocketRecovery.Task>()
                        val arr = parseJsonArray(reply.filesJson)
                        for (i in 0 until arr.length()) {
                            val obj = arr.optJSONObject(i) ?: continue
                            tasks.add(
                                PocketRecovery.Task(
                                    taskId = obj.optString("task_id", ""),
                                    kind = obj.optString("kind", ""),
                                    workspaceId = obj.optString("workspace_id", ""),
                                    phase = obj.optString("phase", ""),
                                    status = obj.optString("status", ""),
                                    resumable = obj.optBoolean("resumable", false),
                                    unavailable = obj.optBoolean("unavailable", false),
                                    reason = obj.optString("reason", ""),
                                    lastError = obj.optString("last_error", ""),
                                    opCount = obj.optInt("op_count", 0),
                                )
                            )
                        }
                        recoveryTasks = tasks
                        renderRecoveryTasks()
                    }
                }
            }
        }

        recoveryScanBtn.setOnClickListener { refreshRecovery?.invoke() }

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
            if (commitFilesContainer.childCount == 0) {
                // First tap lists changed files so the user ticks an explicit selection;
                // a blank payload is never an implicit add-all.
                diffText.text = "Loading changed files — tick the files to commit first."
                executor.execute {
                    val stateReply = transport.pocketGitState(wid)
                    runOnUiThread {
                        if (controller.activeInspection?.workspaceId != wid) return@runOnUiThread
                        if (!stateReply.ok) {
                            diffText.text = "Git state unavailable: ${stateReply.reason.ifBlank { "unknown" }}"
                            return@runOnUiThread
                        }
                        val state = try {
                            JSONObject(stateReply.stateText.ifBlank { "{}" })
                        } catch (t: Throwable) {
                            JSONObject()
                        }
                        val stagedSet = parseStringArray(state.optJSONArray("staged")?.toString() ?: "[]").toSet()
                        val changed = mutableListOf<Pair<String, String>>()
                        for (path in parseStringArray(state.optJSONArray("modified")?.toString() ?: "[]")) changed.add(path to "modified")
                        for (path in parseStringArray(state.optJSONArray("deleted")?.toString() ?: "[]")) changed.add(path to "deleted")
                        for (path in parseStringArray(state.optJSONArray("untracked")?.toString() ?: "[]")) changed.add(path to "added")
                        val arr = JSONArray()
                        for ((path, change) in changed) {
                            val obj = JSONObject()
                            obj.put("path", path)
                            obj.put("change", change)
                            obj.put("selected", stagedSet.contains(path))
                            obj.put("blocked", false)
                            arr.put(obj)
                        }
                        populateCommitFiles(arr.toString())
                        diffText.text = if (changed.isEmpty()) {
                            "Nothing to commit."
                        } else {
                            "Tick the exact files to commit (staged files are preselected), then tap Review commit again. " +
                                "There is no add-all."
                        }
                    }
                }
                return@setOnClickListener
            }
            val selectedJson = collectSelectedCommitPaths()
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
                            val checkText = if (reply.reason == "diff_check_failed" && reply.stderrLog.isNotBlank()) {
                                "git diff --check output:\n${reply.stderrLog}\n"
                            } else {
                                ""
                            }
                            diffText.text = "Commit blocked: ${reply.reason.ifBlank { "unknown" }}\n" +
                                "Blocked files: ${reply.blockedFilesJson}\n" + checkText +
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
            val commitGate = PocketGitWorkflow.commitGateReason(
                pendingCommitPreviewId.isNotBlank(), commitApprovalBox.isChecked, message, "", gitConflictState,
            )
            if (commitGate != null) {
                diffText.text = commitGate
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
                            gitAheadCount = reply.aheadCount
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
            val flowGate = PocketGitWorkflow.pushGateReason(
                gitConflictState, "ready", gitAheadCount.coerceAtLeast(1), pendingPushBranch, true, pendingPushPreviewId,
            )
            if (flowGate != null) {
                diffText.text = flowGate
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

        // Gap #4: read the real system notification state first, then deliver
        // any pending notice (including one recorded before an app kill —
        // delivered at most once; a result already on screen is not re-posted).
        refreshNotificationUi = { refreshNotificationState() }
        activityResumeHook = {
            refreshNotificationState()
            deliverPendingNotices()
            openTaskFromNotice?.invoke(intent)
        }
        refreshNotificationState()
        openTaskFromNotice?.invoke(intent)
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

    // Coworker | Codes shell: the pill's Coworker segment returns to the
    // existing chat screen in the same task (REORDER_TO_FRONT keeps both
    // surfaces and their state instead of recreating or cancelling work).
    private fun openCoworkerFromShell() {
        JumiModeBarView.remember(this, JumiMode.COWORKER)
        startActivity(
            Intent(this, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT)
        )
        @Suppress("DEPRECATION")
        overridePendingTransition(android.R.anim.fade_in, android.R.anim.fade_out)
    }

    override fun onResume() {
        super.onResume()
        activityResumed = true
        activityResumeHook?.invoke()
    }

    override fun onPause() {
        activityResumed = false
        super.onPause()
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        setIntent(intent)
        openTaskFromNotice?.invoke(intent)
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQUEST_POST_NOTIFICATIONS) {
            refreshNotificationUi?.invoke()
        }
    }

    override fun onDestroy() {
        previewWebView?.destroy()
        previewWebView = null
        executor.shutdownNow()
        super.onDestroy()
    }

    private fun parseNotices(raw: String): List<PocketCompletion.Notice> {
        if (raw.isBlank()) return emptyList()
        val out = mutableListOf<PocketCompletion.Notice>()
        return try {
            val arr = JSONArray(raw)
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                val map = mutableMapOf<String, Any?>()
                val keys = obj.keys()
                while (keys.hasNext()) {
                    val key = keys.next()
                    val value = obj.opt(key)
                    if (value != null && value != JSONObject.NULL) map[key] = value
                }
                PocketCompletion.noticeFromMap(map)?.let { out.add(it) }
            }
            out
        } catch (t: Throwable) {
            emptyList()
        }
    }

    companion object {
        private const val REQUEST_POST_NOTIFICATIONS = 4107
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
