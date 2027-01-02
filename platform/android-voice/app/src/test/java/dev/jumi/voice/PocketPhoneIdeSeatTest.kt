package dev.jumi.voice

import dev.jumi.voice.pocketruntime.PocketIde
import java.io.File

/**
 * Off-device seat for the phone IDE (gap #5).
 *
 * Pure-JVM checks of the open-view cap labels, dirty indicator, line numbers,
 * jump maths, save gate, stale conflict wording, diagnostics wording and the
 * back stack, plus source contracts pinning the Python service/bridge and the
 * Activity/layout wiring. No device behaviour is claimed.
 */
object PocketPhoneIdeSeatTest {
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

    private fun open(
        content: String = "one\ntwo\nthree\n",
        sha: String = "a".repeat(64),
        readOnly: Boolean = false,
        capReason: String = "",
        truncated: Boolean = false,
        binary: Boolean = false,
        editable: Boolean = !readOnly,
        exists: Boolean = true,
    ) = PocketIde.OpenFile(
        relativePath = "app/calc.py",
        content = content,
        sha256 = sha,
        size = content.length,
        lineCount = PocketIde.totalLines(content),
        readOnly = readOnly,
        capReason = capReason,
        truncated = truncated,
        binary = binary,
        exists = exists,
        editable = editable,
    )

    @JvmStatic
    fun main(args: Array<String>) {
        // --- caps: binary/oversize open read-only with an explicit flag ------
        check("editable label", PocketIde.capLabel(false, "") == "Editable")
        check("binary cap label names binary",
            PocketIde.capLabel(true, "binary").contains("binary", ignoreCase = true) &&
                PocketIde.capLabel(true, "binary").contains("Read-only"))
        check("oversize cap label names the 512 KB cap",
            PocketIde.capLabel(true, "oversize").contains("512 KB"))
        check("missing cap label", PocketIde.capLabel(true, "missing").contains("not found"))
        val oversize = open(readOnly = true, capReason = "oversize", truncated = true)
        val overflow = open(readOnly = true, capReason = "oversize", truncated = true)
        check("oversize open is not editable", !oversize.editable && !overflow.editable)
        check("open status line marks read-only", PocketIde.openStatusLine(oversize).contains("read-only"))
        check("open status line marks editable", PocketIde.openStatusLine(open()).contains("editable"))
        check("open status carries sha prefix", PocketIde.openStatusLine(open()).contains("sha aaaaaaaaaaaa"))

        // --- dirty indicator / save gate --------------------------------------
        check("dirty when draft differs", PocketIde.isDirty("one\n", "one\ntwo\n"))
        check("clean when draft matches", !PocketIde.isDirty("one\n", "one\n"))
        check("dirty indicator shows unsaved", PocketIde.dirtyIndicator("a", "b").contains("UNSAVED"))
        check("dirty indicator empty when saved", PocketIde.dirtyIndicator("a", "a").isEmpty())
        check("dirty label read-only", PocketIde.dirtyLabel("a", "b", readOnly = true) == "READ-ONLY")
        check("dirty label unsaved", PocketIde.dirtyLabel("a", "b", readOnly = false) == "UNSAVED CHANGES")
        val editable = open()
        check("save gate allows a dirty editable draft with the right base",
            PocketIde.saveGateReason(editable, "one\ntwo\nthree\nfour\n", editable.sha256) == null)
        check("save gate blocks stale base",
            PocketIde.saveGateReason(editable, "changed\n", "b".repeat(64)) != null)
        check("save gate blocks blank base",
            PocketIde.saveGateReason(editable, "changed\n", "") != null)
        check("save gate blocks unchanged draft",
            PocketIde.saveGateReason(editable, editable.content, editable.sha256) != null)
        check("save gate blocks read-only open",
            PocketIde.saveGateReason(oversize, "small", oversize.sha256) != null)
        check("save gate blocks missing file",
            PocketIde.saveGateReason(open(exists = false, readOnly = true, capReason = "missing"), "x", "a".repeat(64)) != null)
        check("save gate blocks null open", PocketIde.saveGateReason(null, "x", "a".repeat(64)) != null)
        check("stale conflict refuses overwrite with zero writes",
            PocketIde.staleConflictText("app/calc.py").contains("Overwrite refused (zero writes)") &&
                PocketIde.staleConflictText("app/calc.py").contains("Reload"))
        check("conflict warning names disk sha",
            PocketIde.conflictWarning("app/calc.py", "c".repeat(64)).contains("cccccccccccc"))
        check("conflict warning offers only reload/discard",
            PocketIde.conflictWarning("app/calc.py", "c".repeat(64)).contains("reload or discard"))

        // --- line numbers + jump maths ----------------------------------------
        check("line numbers for 3 lines", PocketIde.lineNumbers("one\ntwo\nthree\n") == "1\n2\n3")
        check("trailing newline does not add a phantom line", PocketIde.totalLines("a\nb\n") == 2)
        check("empty text is one line", PocketIde.totalLines("") == 1 && PocketIde.lineNumbers("") == "1")
        val text = "alpha\nbeta\ngamma\ndelta\n"
        check("lineOfOffset maps to first line", PocketIde.lineOfOffset(text, 0) == 1 && PocketIde.lineOfOffset(text, 4) == 1)
        check("lineOfOffset maps to third line", PocketIde.lineOfOffset(text, text.indexOf("gamma") + 2) == 3)
        check("offsetOfLine finds line start", PocketIde.offsetOfLine(text, 3) == text.indexOf("gamma"))
        check("offsetOfLine clamps high", PocketIde.offsetOfLine(text, 999) == text.indexOf("delta"))
        check("offsetOfLine clamps low", PocketIde.offsetOfLine(text, 0) == 0)
        check("clampLine", PocketIde.clampLine(0, 4) == 1 && PocketIde.clampLine(9, 4) == 4 && PocketIde.clampLine(2, 4) == 2)
        val sel = PocketIde.lineSelection(text, 2)
        check("line selection covers the whole line text", text.substring(sel.first, sel.second) == "beta")
        val target = PocketIde.JumpTarget("app/calc.py", 17)
        check("jump target label", target.label == "app/calc.py:17")
        check("jump status names the target", PocketIde.jumpStatus(target) == "Jumped to app/calc.py:17")

        // --- diagnostics wording ----------------------------------------------
        check("no run says No diagnostics recorded", PocketIde.diagnosticsEmpty(false) == "No diagnostics recorded")
        check("empty run is honest", PocketIde.diagnosticsEmpty(true) == "Last recorded run had no diagnostics")
        check("header counts diagnostics", PocketIde.diagnosticsHeader(2, true).contains("2 diagnostics"))
        check("header singular", PocketIde.diagnosticsHeader(1, true).contains("1 diagnostic recorded"))
        check("header empty run", PocketIde.diagnosticsHeader(0, true) == "Last recorded run had no diagnostics")
        check("header no run", PocketIde.diagnosticsHeader(0, false) == "No diagnostics recorded")
        val row = PocketIde.DiagnosticRow("error", "AssertionError: expected 34", "app/calc.py", 17)
        check("diagnostic row is file:line + message",
            PocketIde.diagnosticRowText(row) == "ERROR app/calc.py:17  AssertionError: expected 34")

        // --- back stack ---------------------------------------------------------
        val stack = PocketIde.BackStack(limit = 3)
        check("empty stack cannot pop", !stack.canPop() && stack.pop() == null)
        stack.push(PocketIde.JumpTarget("a.py", 1))
        stack.push(PocketIde.JumpTarget("b.py", 2))
        stack.push(PocketIde.JumpTarget("c.py", 3))
        stack.push(PocketIde.JumpTarget("d.py", 4))
        check("stack is bounded", stack.size() == 3)
        check("pop returns the newest", stack.pop()?.relativePath == "d.py")
        check("bounded stack dropped the oldest", stack.pop()?.relativePath == "c.py" && stack.pop()?.relativePath == "b.py")
        check("stack drained", !stack.canPop())
        stack.push(PocketIde.JumpTarget("x.py", 9))
        stack.clear()
        check("clear empties stack", stack.size() == 0)

        // --- pure model: no Android/JSON imports --------------------------------
        val model = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketIde.kt")
        check("PocketIde is pure JVM", model.isNotEmpty() && !model.contains("import android") && !model.contains("import org.json"))

        // --- Python source contracts -------------------------------------------
        val bridgePy = read("app/src/main/python/jumi_runtime/android_bridge.py")
        val idePy = read("app/src/main/python/jumi_runtime/pocket_runtime/ide.py")
        val servicePy = read("app/src/main/python/jumi_runtime/pocket_runtime/service.py")
        check("ide.py exists", idePy.isNotEmpty())
        check("ide.py caps editable bytes at 512 KB", idePy.contains("EDITOR_MAX_BYTES = 512 * 1024"))
        check("ide.py has honest no-diagnostics text", idePy.contains("NO_DIAGNOSTICS_TEXT = \"No diagnostics recorded\""))
        check("ide.py has no writes (no write_text/open wb)", !idePy.contains("write_text") && !idePy.contains("\"wb\""))
        check("ide.py exposes save_gate", idePy.contains("def save_gate("))
        check("service has ide_open", servicePy.contains("def ide_open("))
        check("service has ide_save_preview", servicePy.contains("def ide_save_preview("))
        check("service routes editor save through #2 propose_file_operations",
            servicePy.contains("def ide_save_preview(") &&
                servicePy.substringAfter("def ide_save_preview(").substringBefore("def ide_diagnostics(")
                    .contains("self.propose_file_operations("))
        check("service has ide_diagnostics", servicePy.contains("def ide_diagnostics("))
        check("stale save reason present", servicePy.contains("editor_stale_disk_changed"))
        check("stale save reports zero_writes", servicePy.contains("\"zero_writes\": True"))
        check("read-only refusal present", idePy.contains("editor_read_only_file"))
        check("bridge has pocket_ide_open", bridgePy.contains("def pocket_ide_open("))
        check("bridge has pocket_ide_save_preview", bridgePy.contains("def pocket_ide_save_preview("))
        check("bridge has pocket_ide_diagnostics", bridgePy.contains("def pocket_ide_diagnostics("))

        // --- Kotlin bridge + runtime wiring --------------------------------------
        val coreBridge = read("app/src/main/java/dev/jumi/voice/JumiCoreBridge.kt")
        val runtime = read("app/src/main/java/dev/jumi/voice/JumiRuntime.kt")
        val activity = read("app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt")
        val layout = read("app/src/main/res/layout/activity_pocket_runtime.xml")
        for (name in listOf("pocketIdeOpen(", "pocketIdeSavePreview(", "pocketIdeDiagnostics(")) {
            check("PocketTransport declares $name", coreBridge.contains("fun $name"))
            check("JumiRuntime overrides $name", runtime.contains("override fun $name"))
        }
        check("runtime wires pocket_ide_open", runtime.contains("wireMap(\"pocket_ide_open\""))
        check("runtime wires pocket_ide_save_preview", runtime.contains("wireMap(\"pocket_ide_save_preview\""))
        check("runtime wires pocket_ide_diagnostics", runtime.contains("wireMap(\"pocket_ide_diagnostics\""))
        check("activity opens via pocketIdeOpen", activity.contains("transport.pocketIdeOpen("))
        check("activity saves via pocketIdeSavePreview", activity.contains("transport.pocketIdeSavePreview("))
        check("activity lists diagnostics via pocketIdeDiagnostics", activity.contains("transport.pocketIdeDiagnostics("))
        check("activity uses the save gate", activity.contains("PocketIde.saveGateReason("))
        check("activity shows stale conflict wording", activity.contains("PocketIde.conflictWarning(") &&
            activity.contains("PocketIde.staleConflictText("))
        check("activity clamps jump lines", activity.contains("PocketIde.clampLine("))
        check("activity selects the target line", activity.contains("PocketIde.lineSelection("))
        check("activity keeps a back stack", activity.contains("PocketIde.BackStack(") && activity.contains("ideBackStack.pop()"))
        check("activity renders line numbers", activity.contains("PocketIde.lineNumbers("))
        check("activity shows dirty indicator", activity.contains("PocketIde.dirtyLabel("))
        check("activity maps diagnostic tap to file:line", activity.contains("openIdeFile?.invoke(wid, row.path, row.line)"))
        check("activity has no direct file writes (parse only)", !activity.contains("FileOutputStream") && !activity.contains("FileWriter("))
        check("activity routes save preview to #2 hunk gate", activity.contains("pendingPatchId = reply.patchId") &&
            activity.contains("refreshHunkState(wid, reply.patchId)"))
        check("activity lightens read-only editor", activity.contains("fileEditor.isEnabled = open.editable"))

        check("layout has ide status", layout.contains("@+id/pocket_ide_status_text"))
        check("layout has ide line numbers", layout.contains("@+id/pocket_ide_line_numbers"))
        check("layout has ide line input", layout.contains("@+id/pocket_ide_line_input"))
        check("layout has ide jump button", layout.contains("@+id/pocket_ide_jump_button"))
        check("layout has ide back button", layout.contains("@+id/pocket_ide_back_button"))
        check("layout has ide diagnostics button", layout.contains("@+id/pocket_ide_diagnostics_button"))
        check("layout has ide diagnostics container", layout.contains("@+id/pocket_ide_diagnostics_container"))

        println("PocketPhoneIdeSeatTest passed=$passed failed=$failed")
        if (failed > 0) {
            throw AssertionError("PocketPhoneIdeSeatTest failed=$failed")
        }
    }
}
