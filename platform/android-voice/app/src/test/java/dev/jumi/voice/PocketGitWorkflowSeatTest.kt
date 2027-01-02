package dev.jumi.voice

import dev.jumi.voice.pocketruntime.PocketGitWorkflow
import dev.jumi.voice.pocketruntime.PocketGitWorkflow.ConflictState
import java.io.File

/**
 * Off-device seat for the full Git workflow (gap #6): branch validation,
 * dirty-switch refusal wording, conflict banner, commit/stage/push gates and
 * the abort/mark-resolved confirmations, plus source contracts pinning the
 * engine, service gates, bridge wires, Activity controls and layout ids.
 * No device behaviour is claimed.
 */
object PocketGitWorkflowSeatTest {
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

    private val clean = ConflictState(emptyList(), "", false)
    private val merging = ConflictState(listOf("README.md"), "merge", true)
    private val resolvedMerging = ConflictState(emptyList(), "merge", true)

    @JvmStatic
    fun main(args: Array<String>) {
        // --- branch name validation mirrors the engine -------------------------
        check("valid branch", PocketGitWorkflow.branchNameError("feature/login-v2") == null)
        check("valid nested branch", PocketGitWorkflow.branchNameError("a/b/c") == null)
        check("empty refused", PocketGitWorkflow.branchNameError("  ") != null)
        check("leading dash refused", PocketGitWorkflow.branchNameError("-x") != null)
        check("dotdot refused", PocketGitWorkflow.branchNameError("a..b") != null)
        check("double slash refused", PocketGitWorkflow.branchNameError("a//b") != null)
        check("trailing dot refused", PocketGitWorkflow.branchNameError("topic.") != null)
        check("dot lock refused", PocketGitWorkflow.branchNameError("topic.lock") != null)
        check("space refused", PocketGitWorkflow.branchNameError("a b") != null)
        check("colon refused", PocketGitWorkflow.branchNameError("a:b") != null)
        check("too long refused", PocketGitWorkflow.branchNameError("x".repeat(101)) != null)

        // --- dirty switch refusal: exact git wording ----------------------------
        val refusal = PocketGitWorkflow.dirtySwitchRefusal(listOf("README.md", "src/a.py"))
        check("dirty refusal opens with git sentence",
            refusal.startsWith("Your local changes to the following files would be overwritten by checkout:"))
        check("dirty refusal lists tab-prefixed paths",
            refusal.contains("\n\tREADME.md") && refusal.contains("\n\tsrc/a.py"))
        check("dirty refusal has stash hint",
            refusal.contains("Please commit your changes or stash them before you switch branches."))
        check("dirty refusal ends with Aborting", refusal.endsWith("Aborting"))

        // --- conflict banner -----------------------------------------------------
        check("clean state has no banner", PocketGitWorkflow.conflictBanner(clean).isEmpty())
        check("conflict banner lists files and operation",
            PocketGitWorkflow.conflictBanner(merging).contains("README.md") &&
                PocketGitWorkflow.conflictBanner(merging).contains("merge") &&
                PocketGitWorkflow.conflictBanner(merging).contains("block"))
        check("resolved-but-merging banner blocks fabricated merge commit",
            PocketGitWorkflow.conflictBanner(resolvedMerging).contains("All conflicts resolved") &&
                PocketGitWorkflow.conflictBanner(resolvedMerging).contains("still in progress"))
        check("hasConflicts", PocketGitWorkflow.hasConflicts(merging) && !PocketGitWorkflow.hasConflicts(clean))

        // --- commit / stage / push gates ----------------------------------------
        check("commit allowed with preview, tick, message",
            PocketGitWorkflow.commitGateReason(true, true, "msg", "", clean) == null)
        check("commit blocked while conflicted",
            PocketGitWorkflow.commitGateReason(true, true, "msg", "", merging) != null)
        check("commit blocked while merge in progress",
            PocketGitWorkflow.commitGateReason(true, true, "msg", "", resolvedMerging) != null)
        check("commit blocked by diff --check output",
            PocketGitWorkflow.commitGateReason(true, true, "msg", "a.txt:1: trailing whitespace.", clean)
                ?.contains("diff --check") == true)
        check("commit blocked without preview",
            PocketGitWorkflow.commitGateReason(false, true, "msg", "", clean) != null)
        check("commit blocked without message",
            PocketGitWorkflow.commitGateReason(true, true, "  ", "", clean) != null)
        check("commit blocked without tick",
            PocketGitWorkflow.commitGateReason(true, false, "msg", "", clean) != null)
        check("stage blocked on empty selection (no add-all)",
            PocketGitWorkflow.stageGateReason(emptyList())?.contains("no add-all") == true)
        check("stage allowed for explicit paths", PocketGitWorkflow.stageGateReason(listOf("README.md")) == null)
        check("push allowed only on ready fast-forward with tick",
            PocketGitWorkflow.pushGateReason(clean, "ready", 1, "main", true, "pid") == null)
        check("push blocked while conflicted",
            PocketGitWorkflow.pushGateReason(merging, "ready", 1, "main", true, "pid") != null)
        check("push blocked while merge in progress",
            PocketGitWorkflow.pushGateReason(resolvedMerging, "ready", 1, "main", true, "pid") != null)
        check("push blocked without preview",
            PocketGitWorkflow.pushGateReason(clean, "ready", 1, "main", true, "") != null)
        check("push blocked when not ready",
            PocketGitWorkflow.pushGateReason(clean, "blocked", 1, "main", true, "pid") != null)
        check("push blocked with nothing ahead",
            PocketGitWorkflow.pushGateReason(clean, "ready", 0, "main", true, "pid") != null)
        check("push blocked without network tick",
            PocketGitWorkflow.pushGateReason(clean, "ready", 1, "main", false, "pid") != null)

        // --- confirmation text ---------------------------------------------------
        check("mark resolved confirm names path",
            PocketGitWorkflow.markResolvedConfirmText("README.md").contains("README.md"))
        check("abort confirm names operation and files",
            PocketGitWorkflow.abortConfirmText(merging).contains("merge") &&
                PocketGitWorkflow.abortConfirmText(merging).contains("README.md") &&
                PocketGitWorkflow.abortConfirmText(merging).contains("Untracked files are untouched"))
        check("branch switch confirm names branch",
            PocketGitWorkflow.branchSwitchConfirmText("feature/x").contains("feature/x"))
        check("branch create confirm says HEAD unchanged",
            PocketGitWorkflow.branchCreateConfirmText("topic").contains("current branch is unchanged"))

        // --- status summary ------------------------------------------------------
        val summary = PocketGitWorkflow.statusSummary(
            branch = "main",
            staged = listOf("README.md"),
            state = merging,
            modified = listOf("src/a.py"),
            deleted = emptyList(),
            untracked = listOf("new.txt"),
            ahead = 2,
            behind = 1,
        )
        check("summary names branch/ahead/behind", summary.contains("Branch: main | Ahead: 2 | Behind: 1"))
        check("summary counts staged/conflicted",
            summary.contains("Staged: 1") && summary.contains("Conflicted: 1") && summary.contains("In progress: merge"))
        check("summary carries conflict banner", summary.contains("conflicted files block commit and push"))
        check("detached branch label", PocketGitWorkflow.statusSummary("", emptyList(), clean, emptyList(), emptyList(), emptyList(), 0, 0)
            .contains("(detached)"))

        // --- pure model: no Android/JSON imports --------------------------------
        val model = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketGitWorkflow.kt")
        check("PocketGitWorkflow is pure JVM",
            model.isNotEmpty() && !model.contains("import android") && !model.contains("import org.json"))

        // --- engine source contracts ---------------------------------------------
        val engine = read("app/src/main/python/jumi_runtime/pocket_runtime/gitengine.py")
        for (fn in listOf(
            "def unmerged_paths(", "def in_progress_state(", "def mark_resolved(", "def abort_in_progress(",
            "def create_branch(", "def switch_branch(", "def whitespace_check(", "def read_index_entries(",
            "def validate_branch_name(", "def checkout_block_reason(",
        )) {
            check("engine has $fn", engine.contains(fn))
        }
        check("engine refuses known bad branch names", engine.contains("invalid_branch_name"))
        check("engine refuses existing branch", engine.contains("branch_exists"))
        check("engine refuses dirty switch", engine.contains("checkout_dirty_worktree"))
        check("engine blocks unmerged conflict commit", engine.contains("unmerged_conflicts"))
        check("engine has no force lever", !engine.contains("--force"))

        // --- service source contracts --------------------------------------------
        val service = read("app/src/main/python/jumi_runtime/pocket_runtime/service.py")
        for (fn in listOf(
            "def git_stage(", "def git_branch_create(", "def git_branch_switch(",
            "def git_mark_resolved(", "def git_abort(", "def _staged_selection(",
            "def _blocked_push_state(",
        )) {
            check("service has $fn", service.contains(fn))
        }
        check("service requires explicit branch confirmation",
            service.contains("explicit_branch_confirmation_required"))
        check("service requires explicit mark-resolved confirmation",
            service.contains("explicit_mark_resolved_required"))
        check("service requires explicit abort confirmation",
            service.contains("explicit_abort_confirmation_required"))
        check("service blocks commit preview on diff --check", service.contains("\"diff_check_failed\""))
        check("service push signature has no force parameter", !service.contains("force: bool"))
        check("service push blocks conflicted state", service.contains("\"unmerged_conflicts\""))
        check("service git_state exposes staged/conflicted/in_progress",
            service.contains("\"staged\": staged,") && service.contains("\"conflicted\": conflicted,") &&
                service.contains("\"in_progress\": in_progress,"))

        // --- bridge + runtime wiring --------------------------------------------
        val bridgePy = read("app/src/main/python/jumi_runtime/android_bridge.py")
        val coreBridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt")
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt")
        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt")
        val layout = read("app/src/main/res/layout/activity_pocket_runtime.xml")
        for (name in listOf(
            "pocketGitStage", "pocketGitBranchCreate", "pocketGitBranchSwitch",
            "pocketGitMarkResolved", "pocketGitAbort",
        )) {
            val snake = name.replace("pocketGit", "pocket_git_")
                .replace(Regex("([a-z])([A-Z])"), "$1_$2").lowercase()
            check("bridge has $snake", bridgePy.contains("def $snake("))
            check("PocketTransport declares $name", coreBridge.contains("fun $name("))
            check("JumiRuntime overrides $name", runtime.contains("override fun $name("))
            check("runtime wires $snake", runtime.contains("wireMap(\"$snake\""))
        }
        check("phone commit preview requires explicit selection",
            bridgePy.contains("allow_blank_as_none=False"))

        // --- Activity + layout wiring --------------------------------------------
        check("activity stages via pocketGitStage", activity.contains("transport.pocketGitStage("))
        check("activity creates branches via transport", activity.contains("transport.pocketGitBranchCreate("))
        check("activity switches branches via transport", activity.contains("transport.pocketGitBranchSwitch("))
        check("activity marks resolved via transport", activity.contains("transport.pocketGitMarkResolved("))
        check("activity aborts via transport", activity.contains("transport.pocketGitAbort("))
        check("activity uses stage gate", activity.contains("PocketGitWorkflow.stageGateReason("))
        check("activity validates branch names", activity.contains("PocketGitWorkflow.branchNameError("))
        check("activity confirms branch switch", activity.contains("PocketGitWorkflow.branchSwitchConfirmText(") &&
            activity.contains("setPositiveButton(\"Switch\")"))
        check("activity confirms branch create", activity.contains("PocketGitWorkflow.branchCreateConfirmText(") &&
            activity.contains("setPositiveButton(\"Create\")"))
        check("activity confirms mark resolved", activity.contains("PocketGitWorkflow.markResolvedConfirmText("))
        check("activity confirms abort", activity.contains("PocketGitWorkflow.abortConfirmText(") &&
            activity.contains("setPositiveButton(\"Abort\")"))
        check("activity renders conflict rows", activity.contains("renderGitConflictRows("))
        check("activity parses staged/conflicted state", activity.contains("state.optJSONArray(\"conflicted\")") &&
            activity.contains("state.optJSONArray(\"staged\")"))
        check("activity renders workflow summary", activity.contains("PocketGitWorkflow.statusSummary("))
        check("activity shows pushed diff-check output", activity.contains("reply.stderrLog"))
        check("layout has stage button", layout.contains("@+id/pocket_git_stage_button"))
        check("layout has branch input", layout.contains("@+id/pocket_git_branch_input"))
        check("layout has branch create button", layout.contains("@+id/pocket_git_branch_create_button"))
        check("layout has branch switch button", layout.contains("@+id/pocket_git_branch_switch_button"))
        check("layout has conflict text", layout.contains("@+id/pocket_git_conflict_text"))
        check("layout has conflict container", layout.contains("@+id/pocket_git_conflict_container"))
        check("layout has abort button", layout.contains("@+id/pocket_git_abort_button"))

        println("PocketGitWorkflowSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketGitWorkflowSeatTest failed=$failed")
        }
    }
}
