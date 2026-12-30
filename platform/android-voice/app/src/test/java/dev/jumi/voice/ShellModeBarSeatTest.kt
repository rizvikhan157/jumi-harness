package dev.jumi.voice

import dev.jumi.voice.shell.CoworkerProgress
import dev.jumi.voice.shell.JumiMode
import dev.jumi.voice.shell.JumiModeState
import dev.jumi.voice.shell.JumiModeSurface
import dev.jumi.voice.shell.JumiShell
import java.io.File
import java.util.Locale

/**
 * Off-device seat for the Coworker | Codes mode bar (30 Dec 2026).
 *
 * Pure-JVM checks of the mode model (Coworker default first launch,
 * remembered choice, switching preserves both modes' task state with no
 * loss / duplication / cancel), the Coworker plain-word progress
 * wording, and source contracts that pin the segmented pill, the real
 * mode paths, the zero-Zozo UI rule and the auto multi-agent wiring
 * across MainActivity, PocketRuntimeActivity, the layouts, both bridge
 * hosts and the Python bridge.
 *
 * The segmented pill is pattern-only Jumi code (no library code copied);
 * see docs/OPEN_SOURCE_REUSE_AUDIT.md.
 */
object ShellModeBarSeatTest {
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

    private fun read(path: String): String? = File(path).takeIf { it.isFile }?.readText()

    private fun filesUnder(root: String, suffix: String): List<File> =
        File(root).takeIf { it.isDirectory }?.walkTopDown()
            ?.filter { it.isFile && it.name.endsWith(suffix) }
            ?.toList() ?: emptyList()

    @JvmStatic
    fun main(args: Array<String>) {
        // --- mode model: Coworker default first launch ---------------------
        check("default mode is Coworker", JumiMode.DEFAULT == JumiMode.COWORKER)
        check("ordered pill is Coworker then Codes",
            JumiMode.ORDERED == listOf(JumiMode.COWORKER, JumiMode.CODES))
        check("no saved value lands on Coworker",
            JumiShell.savedMode(null) == JumiMode.COWORKER)
        check("blank saved value lands on Coworker",
            JumiShell.savedMode("   ") == JumiMode.COWORKER)
        check("saved Codes is remembered",
            JumiShell.savedMode("codes") == JumiMode.CODES)
        check("saved value is case-insensitive",
            JumiShell.savedMode(" COWORKER ") == JumiMode.COWORKER)
        check("unknown saved value fails to Coworker",
            JumiShell.savedMode("pocket") == JumiMode.COWORKER)
        check("remembered value round-trips",
            JumiShell.savedMode(JumiShell.rememberedValue(JumiMode.CODES)) == JumiMode.CODES)
        check("Codes reopens Codes on start",
            JumiShell.launchCodesOnStart(JumiMode.CODES))
        check("Coworker does not launch Codes",
            !JumiShell.launchCodesOnStart(JumiMode.COWORKER))
        check("tap on same segment changes nothing",
            !JumiShell.changesMode(JumiMode.COWORKER, JumiMode.COWORKER))
        check("tap on other segment changes mode",
            JumiShell.changesMode(JumiMode.COWORKER, JumiMode.CODES))
        check("segment description states selected",
            JumiShell.segmentDescription(JumiMode.COWORKER, true) == "Coworker tab, selected")
        check("segment description states not selected",
            JumiShell.segmentDescription(JumiMode.CODES, false) == "Codes tab, not selected")
        check("mode descriptions name both modes",
            JumiShell.modeDescription(JumiMode.COWORKER).contains("Coworker") &&
                JumiShell.modeDescription(JumiMode.CODES).contains("Codes"))

        // --- transition window + reduced motion ----------------------------
        check("transition inside 150-250ms window",
            JumiShell.TRANSITION_MS in 150L..250L && JumiShell.TRANSITION_MS == 180L)
        check("reduced motion turns transition off",
            JumiShell.transitionMs(true) == 0L)
        check("normal motion uses the window",
            JumiShell.transitionMs(false) == JumiShell.TRANSITION_MS)
        check("touch target is at least 48dp", JumiShell.TOUCH_TARGET_DP >= 48)

        // --- switching preserves both modes' task state ---------------------
        val state = JumiModeState()
        check("state starts at Coworker", state.mode == JumiMode.COWORKER)
        val coworkerSurface = JumiModeSurface(JumiMode.COWORKER)
        val codesSurface = JumiModeSurface(JumiMode.CODES)
        check("start a Coworker task", coworkerSurface.start("book a table"))
        check("start a Codes task", codesSurface.start("fix calc.py"))
        check("select Codes switches once", state.select(JumiMode.CODES))
        check("selecting Codes again is a no-op", !state.select(JumiMode.CODES))
        check("Coworker task survives the switch",
            coworkerSurface.running && coworkerSurface.activeTask == "book a table")
        check("Codes task survives the switch",
            codesSurface.running && codesSurface.activeTask == "fix calc.py")
        check("no finished task appeared from switching",
            coworkerSurface.finished == 0 && codesSurface.finished == 0)
        check("select Coworker switches back", state.select(JumiMode.COWORKER))
        check("Coworker task still running after switching back",
            coworkerSurface.running && coworkerSurface.activeTask == "book a table")
        check("Codes task still running after switching back",
            codesSurface.running && codesSurface.activeTask == "fix calc.py")
        check("no duplicate Coworker task can start",
            !coworkerSurface.start("second task") && coworkerSurface.activeTask == "book a table")
        check("Coworker task finishes once", coworkerSurface.finish())
        check("Coworker finish is not duplicated", !coworkerSurface.finish())
        check("Codes task finishes once", codesSurface.finish())
        check("Codes finish is not duplicated", !codesSurface.finish())
        check("one finished task per mode",
            coworkerSurface.finished == 1 && codesSurface.finished == 1)
        state.activate(JumiMode.COWORKER)
        state.activate(JumiMode.CODES)
        check("activations are counted per mode",
            state.activationCount(JumiMode.COWORKER) == 1 &&
                state.activationCount(JumiMode.CODES) == 1)

        // --- Coworker plain-word progress wording ---------------------------
        check("team strategies use team", CoworkerProgress.usesTeam("parallel") &&
            CoworkerProgress.usesTeam("sequential"))
        check("single strategy is not a team", !CoworkerProgress.usesTeam("single"))
        check("parallel headline", CoworkerProgress.headline("parallel", 2) == "2 agents, in parallel")
        check("sequential headline", CoworkerProgress.headline("sequential", 1) == "1 agent, one step at a time")
        check("single headline falls back to 1 agent",
            CoworkerProgress.headline("single", 0) == "1 agent, single agent")
        check("agents working label", CoworkerProgress.agentsWorkingLabel(2) == "2 agents working")
        check("one agent working label", CoworkerProgress.agentsWorkingLabel(1) == "1 agent working")
        check("none working label", CoworkerProgress.agentsWorkingLabel(0) == "No agent working")
        check("finished only when nothing is pending",
            CoworkerProgress.isFinished(0, 0, 0))
        check("queued is not finished", !CoworkerProgress.isFinished(1, 0, 0))
        check("running is not finished", !CoworkerProgress.isFinished(0, 1, 0))
        check("paused is not finished", !CoworkerProgress.isFinished(0, 0, 1))
        check("nothing-to-pause label", CoworkerProgress.pauseLabel(0, 0) == "Nothing to pause")
        check("pause label when working", CoworkerProgress.pauseLabel(0, 2) == "Pause")
        check("nothing-to-resume label", CoworkerProgress.resumeLabel(0) == "Nothing to resume")
        check("resume label when paused", CoworkerProgress.resumeLabel(1) == "Resume")
        check("stop label", CoworkerProgress.stopLabel() == "Stop")
        check("needs approval wording",
            CoworkerProgress.plainReason("executor_needs_confirmation") == "needs your approval")
        check("blocked wording",
            CoworkerProgress.plainReason("executor_blocked") == "blocked by permission")
        check("disabled lane wording",
            CoworkerProgress.plainReason("specialist_disabled") == "agent turned off")
        check("revoked lane wording",
            CoworkerProgress.plainReason("specialist_revoked") == "agent revoked")
        check("unmapped tool wording",
            CoworkerProgress.plainReason("tool_unmapped") == "not available on this device")
        check("stopped wording", CoworkerProgress.plainReason("cancelled") == "stopped")
        check("unknown reason never claims success",
            CoworkerProgress.plainReason("something_new") == "did not finish")
        check("empty reason never claims success",
            CoworkerProgress.plainReason("") == "did not finish")

        // --- source contracts: shell top bar --------------------------------
        val main = read("app/src/main/java/dev/jumi/voice/MainActivity.kt") ?: ""
        val pocket = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt") ?: ""
        val shared = read("app/src/main/java/dev/jumi/voice/SharedProjectsActivity.kt") ?: ""
        val barView = read("app/src/main/java/dev/jumi/voice/shell/JumiModeBarView.kt") ?: ""
        val modeKt = read("app/src/main/java/dev/jumi/voice/shell/JumiMode.kt") ?: ""
        val progressKt = read("app/src/main/java/dev/jumi/voice/shell/CoworkerProgress.kt") ?: ""
        val pocketLayout = read("app/src/main/res/layout/activity_pocket_runtime.xml") ?: ""
        val colors = read("app/src/main/res/values/colors.xml") ?: ""
        val strings = read("app/src/main/res/values/strings.xml") ?: ""
        val bridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt") ?: ""
        val chaquopy = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt") ?: ""
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt") ?: ""
        val pyBridge = read("app/src/main/python/jumi_runtime/android_bridge.py") ?: ""
        val coworkerPy = read("app/src/main/python/jumi_runtime/coworker_auto.py") ?: ""
        val rosterPy = read("app/src/main/python/jumi_runtime/agent_roster.py") ?: ""

        check("MainActivity builds a black shell top bar",
            main.contains("val header = FrameLayout(this).apply {") &&
                main.contains("R.color.jumi_background"))
        check("left is the existing round menu button",
            main.contains("text = \"\u22ee\"") &&
                main.contains("contentDescription = getString(R.string.chat_menu_desc)") &&
                main.contains("setOnClickListener { showDetails() }"))
        check("centre is the shared segmented pill",
            main.contains("modeBar = JumiModeBarView(this, currentMode)"))
        check("right keeps the existing trust pill only",
            main.contains("setOnClickListener { showPrivacyPulse() }") &&
                main.contains("R.string.privacy_pulse_detail_header"))
        check("no fake right-hand icon button is invented",
            !main.contains("headerActionsButton") && !main.contains("fakeRightButton"))
        check("pill is remembered per device",
            main.contains("JumiModeBarView.savedMode(this)") &&
                main.contains("JumiModeBarView.remember(this, mode)"))
        check("Codes segment opens the seated Pocket screen",
            main.contains("private fun openCodesMode()") &&
                main.contains("PocketRuntimeActivity::class.java") &&
                main.contains("Intent.FLAG_ACTIVITY_REORDER_TO_FRONT"))
        check("mode switch is a no-op on the same segment",
            main.contains("JumiShell.changesMode(currentMode, mode)"))
        check("remembered Codes reopens on start",
            main.contains("JumiShell.launchCodesOnStart(currentMode)"))
        check("Coworker screen syncs pill on resume",
            main.contains("override fun onResume()") &&
                main.contains("modeBar?.show(JumiMode.COWORKER)"))

        check("Codes screen installs the same pill",
            pocket.contains("JumiModeBarView.installSlot(") &&
                pocket.contains("JumiMode.CODES"))
        check("Codes screen has a fixed top bar slot",
            pocketLayout.contains("android:id=\"@+id/jumi_mode_bar_slot\"") &&
                pocketLayout.contains("<ScrollView"))
        check("Codes -> Coworker keeps both surfaces",
            pocket.contains("private fun openCoworkerFromShell()") &&
                pocket.contains("Intent(this, MainActivity::class.java)") &&
                pocket.contains("Intent.FLAG_ACTIVITY_REORDER_TO_FRONT") &&
                pocket.contains("JumiModeBarView.remember(this, JumiMode.COWORKER)"))
        check("no duplicate launch of Codes screen",
            main.contains("addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT)"))

        check("bar has grey track and darker selected pill",
            barView.contains("R.color.jumi_mode_track") &&
                barView.contains("R.color.jumi_mode_selected") &&
                colors.contains("<color name=\"jumi_mode_track\">#FF33333A</color>") &&
                colors.contains("<color name=\"jumi_mode_selected\">#FF101014</color>"))
        check("bar honours reduced motion",
            barView.contains("JumiShell.transitionMs(reducedMotion(activity))") &&
                barView.contains("ANIMATOR_DURATION_SCALE"))
        check("bar segments are 48dp touch targets",
            barView.contains("minimumWidth = dp(JumiShell.TOUCH_TARGET_DP)") &&
                barView.contains("minHeight = dp(JumiShell.TOUCH_TARGET_DP)"))
        check("bar segments carry descriptions",
            barView.contains("view.contentDescription = JumiShell.segmentDescription(mode, on)"))
        check("bar selection is animated",
            barView.contains("setDuration(transitionMs)") &&
                barView.contains("DecelerateInterpolator"))
        check("mode model is pattern-only labelled",
            modeKt.contains("Pattern-only Jumi code") &&
                modeKt.contains("No upstream code is"))
        check("progress wording is pattern-only labelled",
            progressKt.contains("Coworker auto multi-agent"))

        // --- source contracts: Coworker auto multi-agent --------------------
        check("sendChat routes through the Coworker planner",
            main.contains("agentRosterTransport()?.coworkerTaskSubmit(text)") &&
                main.contains("CoworkerProgress.usesTeam(plan.strategy)"))
        check("single-agent fallback keeps the one bridge handle seam",
            main.contains(".handle(text, false)"))
        check("progress card uses real counts + steps",
            main.contains("startCoworkerTeamProgress(plan)") &&
                main.contains("transport.coworkerTaskProgress(planId)") &&
                main.contains("transport.coworkerTaskSummary(planId)") &&
                main.contains("progress.workspaceText"))
        check("progress card has real pause / resume / stop controls",
            main.contains("controlCoworkerTasks(\"pause\")") &&
                main.contains("controlCoworkerTasks(\"resume\")") &&
                main.contains("controlCoworkerTasks(\"cancel\")") &&
                main.contains("transport.coworkerTaskPause(taskId)") &&
                main.contains("transport.coworkerTaskResume(taskId)") &&
                main.contains("transport.coworkerTaskCancel(taskId)"))
        check("progress strings are plain words",
            strings.contains("<string name=\"coworker_progress_starting\">Starting…</string>") &&
                strings.contains("<string name=\"coworker_progress_unavailable\">Progress is unavailable right now.</string>"))
        val progressCard = main.substringAfter("private fun startCoworkerTeamProgress")
            .substringBefore("private fun setCoworkerControls")
        check("Coworker progress card has no manual agent setup",
            progressCard.contains("Button(") &&
                !progressCard.contains("EditText") &&
                !progressCard.contains("agentRosterAdd") &&
                !progressCard.contains("coworkerTaskSubmit"))

        check("bridge declares Coworker acts fail-closed",
            bridge.contains("fun coworkerTaskSubmit(text: String): AgentRosterReply =") &&
                bridge.contains("fun coworkerTaskProgress(planId: String): AgentRosterReply =") &&
                bridge.contains("fun coworkerTaskSummary(planId: String): AgentRosterReply =") &&
                bridge.contains("fun coworkerTaskPause(taskId: String): AgentRosterReply =") &&
                bridge.contains("fun coworkerTaskResume(taskId: String): AgentRosterReply =") &&
                bridge.contains("fun coworkerTaskCancel(taskId: String): AgentRosterReply =") &&
                bridge.contains("val strategy: String = \"\"") &&
                bridge.contains("val summaryText: String = \"\"") &&
                bridge.contains("val agentCount: Int = 0") &&
                bridge.contains("val verifiedDone: Int = 0"))
        check("both hosts implement the Coworker acts",
            chaquopy.contains("override fun coworkerTaskSubmit(") &&
                chaquopy.contains("agentRosterCall(\"coworker_task_submit\", text)") &&
                chaquopy.contains("strategy = map[\"strategy\"]?.toString().orEmpty()") &&
                runtime.contains("override fun coworkerTaskSubmit(") &&
                runtime.contains("agentRosterCall(\"coworker_task_progress\", planId)") &&
                runtime.contains("summaryText = map[\"summary_text\"]?.toString().orEmpty()"))
        check("python bridge exposes flat Coworker acts",
            pyBridge.contains("def coworker_task_submit(text: Any) -> dict[str, Any]:") &&
                pyBridge.contains("def coworker_task_progress(plan_id: Any) -> dict[str, Any]:") &&
                pyBridge.contains("def coworker_task_summary(plan_id: Any) -> dict[str, Any]:") &&
                pyBridge.contains("def coworker_task_pause(task_id: Any) -> dict[str, Any]:") &&
                pyBridge.contains("def coworker_task_resume(task_id: Any) -> dict[str, Any]:") &&
                pyBridge.contains("def coworker_task_cancel(task_id: Any) -> dict[str, Any]:") &&
                pyBridge.contains("_COWORKER_AUTO = None"))
        // 30 Dec 2026: bounded by the seated hidden-display cap (4, one
        // display session per parallel lane agent), not the old team max 2.
        check("planner is bounded by the hidden-display cap",
            coworkerPy.contains("MAX_PARALLEL_AGENTS = 4") &&
                coworkerPy.contains("from .hidden_sessions import") &&
                coworkerPy.contains("MAX_PARTS = 8") &&
                coworkerPy.contains("STRATEGY_PARALLEL = \"parallel\"") &&
                coworkerPy.contains("STRATEGY_SEQUENTIAL = \"sequential\"") &&
                coworkerPy.contains("STRATEGY_SINGLE = \"single\""))
        check("every sub-task still runs the roster gate",
            coworkerPy.contains("AUTO_SCOPE_RESOURCES = (\"file\",)") &&
                coworkerPy.contains("AUTO_SCOPE_CAPABILITIES = (\"read\",)") &&
                coworkerPy.contains("confirmed_by_owner=True") &&
                rosterPy.contains("def set_concurrency_limit(self, limit: Any) -> dict[str, Any]:"))
        check("owner-disabled lane is never overridden",
            coworkerPy.contains("Owner disabled or revoked this lane: never override it."))

        // --- Zozo removal: zero mascot on every user-visible surface --------
        val mascotImage = File("app/src/main/res/drawable-nodpi/jumi_logo.png")
        check("mascot image asset is removed", !mascotImage.exists())
        check("no code loads jumi_logo",
            !main.contains("jumi_logo") && !shared.contains("jumi_logo") && !pocket.contains("jumi_logo"))
        check("SharedProjects uses the existing J brand mark",
            shared.contains("setImageResource(R.drawable.ic_launcher_foreground)"))
        check("wordmark row is plain text only",
            main.contains("val wordmark = TextView(this).apply {") &&
                main.contains("text = getString(R.string.app_name)") &&
                !main.contains("R.drawable.jumi_logo"))
        check("zozo color token is gone",
            !colors.contains("zozo") && !colors.contains("jumi_zozo_cyan"))
        val resHits = filesUnder("app/src/main/res", ".xml")
            .filter { it.readText().lowercase(Locale.US).contains("zozo") }
            .map { it.name }
        check("no resource file mentions the mascot: $resHits", resHits.isEmpty())
        val kotlinHits = filesUnder("app/src/main/java", ".kt")
            .filter { it.readText().lowercase(Locale.US).contains("zozo") }
            .map { it.name }
        check("no Kotlin UI file mentions the mascot: $kotlinHits", kotlinHits.isEmpty())
        val stringHits = Regex("(?i)zozo").findAll(strings).count()
        check("no user-visible string mentions the mascot", stringHits == 0)
        check("no bundled mascot asset remains under res",
            filesUnder("app/src/main/res", ".png").none { it.name.contains("logo", ignoreCase = true) })

        println("ShellModeBarSeatTest: $passed passed, $failed failed")
        if (failed > 0) {
            System.exit(1)
        }
    }
}
