---
name: verification-before-completion
description: Use before claiming any work is complete, fixed, or passing - requires fresh verification evidence (test, build, or live preview output) before any success claim; evidence before assertions always
license: MIT
metadata:
  version: 1.0.0
  source_url: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/verification-before-completion/SKILL.md
  source_commit: 522986dabe61efd8bee711a6ffe30df679cf6195
  copyright: Copyright (c) 2025 Jesse Vincent
  adaptation: adapted
---

# Verification Before Completion

## Overview

**Core principle:** Evidence before claims, always.

**Violating the letter of this rule is violating the spirit of this rule.**

This skill is seated in Jumi's existing proof and verification flow, not in a
second verifier: the proof-soho-fix task state machine (`ProofService`) and
`ProofService.claim_done` enforce it in code, and the rule below is what the
agent reads when a completion claim is about to be made.

## The Iron Law

```
NO COMPLETION CLAIMS WITHOUT FRESH VERIFICATION EVIDENCE
```

If you have not run the verification in this task, you cannot claim it passes.
Fresh means produced after the last change, bound to this task and this tree.

## The Gate Function

```
BEFORE claiming any status or expressing satisfaction:

1. IDENTIFY: Which evidence proves this claim?
   - code change  -> the exact test / build command
   - web change   -> the live preview proof artifacts (BEFORE and AFTER)
2. RUN: Execute the FULL check fresh in this task. On the phone that means
   Jumi's isolated runner or the preview driver, never the main process.
3. READ: Full output, exit code, failure count. Never a summary you assume.
4. VERIFY: Does the evidence confirm the claim?
   - NO: state the actual status with the evidence
   - YES: state the claim WITH the evidence
5. ONLY THEN: Make the claim.
```

Skipping a step is not verifying.

## What Jumi accepts as evidence

| Claim | Requires | Not sufficient |
|-------|----------|----------------|
| Tests pass | isolated runner test output: 0 failures | an earlier run, "should pass" |
| Kotlin seats pass | the pinned `kotlinc` 1.9.24 run output: exit 0 | reading the code |
| Build succeeds | build command exit 0 plus the produced artifact hash | a linter passing |
| Bug fixed | the same failing loop rerun red -> green | the code being changed |
| Web fix works | live preview AFTER proof on the same steps as BEFORE | a unit test alone, a stale screenshot |
| Agent finished | the verified tool outcome / proof manifest intact | an agent saying "success" |

## Red flags - stop

- "should", "probably", "seems to"
- satisfaction words ("Great", "Perfect", "Done") before evidence exists
- about to commit, push, or ship without fresh evidence
- trusting an agent's success report instead of the diff and the run
- partial verification ("only the fast tests")
- the preview driver, isolated runner, or permission gate is unavailable and
  you are tempted to wave the claim through. Fail closed and say it could not
  be verified.

## Rationalization prevention

| Excuse | Reality |
|--------|---------|
| "Should work now" | Run the verification. |
| "I am confident" | Confidence is not evidence. |
| "Just this once" | No exceptions. |
| "The linter passed" | A linter is not a compiler or a preview. |
| "The agent said success" | Verify independently. |
| "Partial check is enough" | A partial check proves nothing. |
| "It passed earlier" | Only fresh evidence counts. |

## Key patterns

**Unit and seat tests:** run the suite through Jumi's isolated runner, read
0 failures, then say "tests pass" with the run attached.

**Regression tests (red-green):** write the test, watch it pass, revert the
fix, watch it fail red, restore the fix, watch it pass again.

**Live preview (proof-soho-fix):** BEFORE reproduction artifact, fixed patch,
AFTER proof on the same steps; `ProofService.claim_done` refuses the claim
until the proof artifacts are intact and fresh.

**Requirements:** re-read the request, make a line-by-line checklist, verify
each item, report gaps instead of completion.

## When to apply

Always before any success or completion claim, any satisfaction expression,
any positive statement about work state, before committing, pushing, or
shipping, and before handing work back to the user.

---

Adapted for Jumi from `obra/superpowers` `verification-before-completion`
(MIT, Copyright (c) 2025 Jesse Vincent), commit
`522986dabe61efd8bee711a6ffe30df679cf6195`. The Iron Law, gate function, red
flags, and rationalization table are retained; examples and enforcement are
rewritten for Jumi's proof, isolated runner, and preview flows.
