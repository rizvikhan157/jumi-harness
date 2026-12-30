---
name: diagnosing-bugs
description: Diagnosis loop for hard bugs and performance regressions. Use when the user reports something broken, throwing, failing, or slow, or says diagnose or debug this
license: MIT
metadata:
  version: 1.0.0
  source_url: https://github.com/mattpocock/skills/blob/558baad362af1352fb24c7998d758ba15ed8d581/skills/engineering/diagnosing-bugs/SKILL.md
  source_commit: 558baad362af1352fb24c7998d758ba15ed8d581
  copyright: Copyright (c) 2026 Matt Pocock
  adaptation: adapted
---

# Diagnosing Bugs

A discipline for hard bugs. Skip phases only when explicitly justified.

When exploring a codebase, read its glossary or architecture note (if present)
to get a clear mental model of the relevant modules, and check any decision
records in the area you are touching.

## Redact

Commands, outputs, and captured artifacts must be shown with **every secret
redacted** as `<REDACTED>`. On Jumi, isolated runner output and proof
artifacts already pass through secret scrubbing; keep credentials in the
environment or the host credential store, never in what you show. Quote only
the lines that carry the signal. If the redacted output is not enough to
diagnose the bug, say so and ask the user.

## Phase 1: Build a feedback loop

**This is the skill.** If you have a tight pass/fail signal that goes red on
this bug, you will find the cause; bisection, hypothesis testing, and
instrumentation all consume that signal. If you do not have one, staring at
code will not save you. Be aggressive, be creative, refuse to give up.

### Ways to build one in Jumi, in order

1. **Failing test at the right seam** - a unit, integration, or seat test that
   goes red on this bug. Run it through Jumi's isolated runner
   (`python_unittest`, `python_pytest`, `python_script`, `node_test`) on the
   disposable copy. Never run untrusted project code in Jumi's main process.
2. **Jumi live preview loop** - for web workspace bugs use the seated
   proof-soho-fix driver (`ProofService.start` with `click`,
   `click_selector`, `expect_text` steps) against the workspace preview. Do
   not install or download a browser automation package; if the preview or
   driver is unavailable, fail closed and say the loop could not be built.
3. **Replay a captured trace** - save a real payload or event log and replay
   it through the code path in the isolated runner.
4. **Throwaway harness** - a minimal subset of the system exercising the bug
   path, run in the isolated runner.
5. **Property or fuzz loop** - for "sometimes wrong output", run many inputs
   in the isolated runner and look for the failure mode.
6. **Differential loop** - run the same input through old vs new version and
   diff outputs.
7. **Phone human-in-the-loop** - last resort, when only a person tapping can
   produce the signal. Ask the user to confirm through Jumi's permission gate
   confirm button and record their answer as the observation. Jumi does not
   seat or run arbitrary shell scripts on the phone: there is no bash HITL
   script here. If the needed tool is unavailable, fail closed.

Validated https checks (`browser_open_url`, `seo_audit_url`) only run through
the permission gate, one confirmed public link at a time; never treat them as
an open network pipe. A host or CI harness may use its own tooling, but the
phone never runs arbitrary commands.

### Tighten the loop

Treat the loop as a product: make it faster (cache setup, narrow the test
scope), sharper (assert the user's exact symptom, not "did not crash"), and
more deterministic (pin time, seed randomness, isolate the filesystem, freeze
the network).

### Non-deterministic bugs

The goal is a higher reproduction rate, not a clean repro. Loop the trigger
many times, add stress, narrow timing windows. Keep raising the rate until it
is debuggable.

### When you genuinely cannot build a loop

Stop and say so explicitly. List what you tried and ask for (a) access to the
environment that reproduces it, (b) a redacted captured artifact (log dump,
request capture, screen recording with timestamps), or (c) permission to add
temporary instrumentation. Do not hypothesise without a loop.

### Completion criterion: a tight loop that goes red

Phase 1 is done when the loop is red-capable (drives the bug code path and
asserts the user's exact symptom), deterministic, fast, and agent-runnable
(a human only through the phone confirm button when truly needed). If you
catch yourself reading code to build a theory before this loop exists, stop:
jumping to a hypothesis is the exact failure this skill prevents.

## Phase 2: Reproduce and minimise

Run the loop and watch it go red. Confirm the failure is the one the user
described, capture the exact symptom, and record it. Then shrink the repro to
the smallest scenario that still goes red, cutting one thing at a time and
re-running after each cut. Done when every remaining element is load-bearing.

## Phase 3: Hypothesise

Generate 3-5 ranked hypotheses before testing any of them. Each must be
falsifiable: "If X is the cause, then changing Y makes the bug disappear".
Show the ranked list to the user before testing when they are reachable; do
not block on it.

## Phase 4: Instrument

Each probe maps to one prediction. Change one variable at a time. Prefer a
debugger or a targeted log at the boundary that separates hypotheses over
"log everything". Tag every temporary debug log with a unique prefix so
cleanup is one search. For performance regressions, establish a baseline
measurement first, then bisect; measure before fixing.

## Phase 5: Fix and regression test

Write the regression test before the fix only when a correct seam exists - one
that exercises the real bug pattern as it occurs at the call site. If no
correct seam exists, that is itself the finding; note it. Otherwise: turn the
minimised repro into a failing test, watch it fail, apply the fix, watch it
pass, then rerun the original Phase 1 loop.

Android build errors follow the same discipline: read the failing CI job log
for the exact failing step, reproduce with the pinned toolchain the workflow
uses (Kotlin compiler 1.9.24, JDK 17, the pinned SDK packages), fix the root
cause, and rerun the same command. GitHub push is the last step of the fix
loop: push only the working branch after the loop is green, never the base
branch, and verify the CI run at that exact commit.

## Phase 6: Cleanup

Before declaring done: the original repro no longer reproduces; the
regression test passes (or the missing seam is documented); every tagged debug
line is removed; throwaway prototypes are deleted; and the hypothesis that
turned out correct is stated in the commit message. Then run verification
before completion - no completion claim without fresh evidence.

---

Adapted for Jumi from `mattpocock/skills` `diagnosing-bugs` (MIT, Copyright
(c) 2026 Matt Pocock), commit
`558baad362af1352fb24c7998d758ba15ed8d581`. The six-phase methodology is
retained as text; the bash HITL script and headless browser loop are adapted
to Jumi's permission-gated phone confirm, existing preview driver, and
isolated runner. No shell script is seated or run on the phone.
