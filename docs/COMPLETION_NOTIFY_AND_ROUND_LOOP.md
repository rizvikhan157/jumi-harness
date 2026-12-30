# Pocket Codes: completion notification (gap #4) + 3-round loop with plan preview (gap #5)

**Date:** 2026-12-30
**Branch:** `feat/jumi-beast-architecture` (base `f8ec243050864b112da340c39956dc34ef0ba3b4`)
**Modules:** `jumi_runtime/pocket_runtime/notify.py` (new),
`jumi_runtime/pocket_runtime/codeloop.py` (budget + loop helpers),
`jumi_runtime/pocket_runtime/service.py` (plan preview, per-round
checkpoint, resume, completion notices), `android_bridge.py` (new pocket
calls), `PocketCompletion.kt` (new, pure JVM rules), `JumiCoreBridge.kt` /
`ChaquopyVoiceTransport.kt` / `JumiRuntime.kt` (transport + reply fields),
`PocketRuntimeActivity.kt` + layout + manifest (`singleTop`).
**Status:** implemented, pattern-only, covered by
`test_pocket_completion_notify_rounds.py` (25 tests) and
`PocketCompletionSeatTest.kt` (175 checks). **No code was vendored, copied
or linked; no dependency changed** (SBOM and `THIRD_PARTY_NOTICES.md`
untouched — `androidx.core:core-ktx:1.13.1` was already a direct dependency
and already listed there). No device/Pixel proof and no "Cursor parity" is
claimed.

## Open-source audit (live on GitHub, 2026-12-30)

Both gaps were audited against maintained MIT/Apache-2.0 candidates live on
GitHub before any code was written; licenses were read at the exact pinned
commit and the real source files were read before judging phone-fit. Full
table and decisions: `docs/OPEN_SOURCE_REUSE_AUDIT.md` (2026-12-30 addendum).

| Gap | Candidate | Pinned commit | License at pin | Verdict |
| --- | --- | --- | --- | --- |
| #4 | AndroidX `NotificationCompat` / `NotificationManagerCompat` | `androidx/androidx@7f825b6d1507b7ca25d37e66e0c761ec6f994450` | Apache-2.0 (`LICENSE.txt` blob `e454a525…`) | **used as the already-bundled library** through `androidx.core:core-ktx:1.13.1` (same seam existing `JumiMicForegroundService` already uses). Jumi's own record/wording/dedupe rules live in `notify.py` + `PocketCompletion.kt` (pattern-only). |
| #4 | Notifee (`invertase/notifee`) | `2a5c19ab6beda3d03b32912e2bbdd0d73f9de8a6` | Apache-2.0 (`LICENSE` blob `9d802a7f…`) | rejected: adds an AAR + JS-facing surface for a thin wrapper over the same platform APIs the app already has. |
| #5 | Aider `base_coder.py` reflection loop (`max_reflections = 3`) | `Aider-AI/aider@5dc9490bb35f9729ef2c95d00a19ccd30c26339c` | Apache-2.0 (`LICENSE.txt` blob `d6456956…`) | pattern-only: Python but tied to litellm/rich/repo-map; bounded `3` reflections + "stop at cap" wording reimplemented in Jumi code. |
| #5 | opencode session runner retry | `anomalyco/opencode@1bee8efe165ca1fadb7586b773beca9211ac65a4` | MIT (`LICENSE` blob `6439474b…`) | pattern-only: TypeScript on the Effect runtime; retries transient model errors, not test-fix rounds. |
| #5 | Cline `retryOperation` / empty-response middleware | `cline/cline@9989d14323e87ca176c90916100e9437751b9129` | Apache-2.0 (`LICENSE` blob `05ae14a3…`) | pattern-only: VS Code extension host + AI SDK middleware, not separable. |
| #5 | Goose `agents/retry.rs` / state machine | `aaif-goose/goose@250d77def390b48065d22aa8841e1404361b69d8` | Apache-2.0 (`LICENSE` blob `c83043d4…`) | pattern-only: Rust + tokio subprocess success checks. |
| #5 | LangGraph `InMemorySaver` checkpointer | `langchain-ai/langgraph@8f0eb9294b76c888c3b7398aedda3daa03ac055e` | MIT (`LICENSE` blob `fc0602fe…`) | pattern-only: checkpoint tuple keyed by thread/namespace/checkpoint id with parent links + `list()`; imports `langchain_core.runnables`, so not separable into Jumi's stdlib runtime. |
| #5 | openai/codex | `openai/codex@cfbdbdcc4a6308425c91e70d30fca332f1bdd530` | Apache-2.0 (`LICENSE` blob `4606e72e…`) | pattern-only: Rust workspace, desktop/CLI host assumptions. |

Existing repo state audited first: the seated smolagents adapter, the strict
generation tool schema and the persisted job/task/patch stores were kept and
extended — nothing working was replaced.

## Gap #4 — completion notification

- **Resting points, not progress.** One notice is persisted only when the
  background work comes to rest:
  - `done` — tests passed (`final` recorded once, outcome `passed`);
  - `failed` — round budget exhausted, model-call budget exhausted, repeated
    identical error, tests blocked (no runnable command / runner refused),
    generation unavailable/failed, or a stale preview died on apply;
  - `needs_approval` — a diff is previewed and waiting for hunk approval, or a
    test run is blocked only because run approval is missing.
  A failing test with rounds left never creates a notice. A user rejection
  records `final` (`stopped`) without a notice (the user acted in the app).
- **Plain words only.** `notify.py:completion_wording` maps an outcome and a
  fixed reason code to `"Jumi Codes"` + one bounded single-line body
  (`Coding task done — tests passed.`, `Coding task failed — tests still
  failing after 3 rounds.`, `Coding task needs your approval — a change set
  is ready to review.`). Unknown reason codes fall back to a generic phrase,
  so exception text, paths, diffs or secrets can never reach the text.
  `PocketCompletion.isPlainText` / `bodyLooksLikeCode` re-check on the
  posting side and refuse anything else.
- **Dedupe + exactly-once delivery state.** Notification records live at
  `_state/notifications/<notification_id>.json` next to the task/patch/undo
  checkpoint. The id is `sha256("pocket-task:<task_id>:<event_key>")[:16]`
  (`preview:<patch_id>`, `run_approval:<patch>`, `passed:<patch>`,
  `final:failed:<reason>`); replaying the same event returns the existing
  record (`created=False`). A newer resting point **supersedes** older
  pending notices of the same task (`delivered_via="superseded"`), and
  `pending_notifications()` re-checks that a preview notice's patch is still
  `previewed` — an answered preview can never fire after a resume.
  `mark_notification_delivered(id, via=posted|foreground_result|
  permission_denied|disabled)` is idempotent (`already_delivered`); a
  delivered record is never pending again. The Android post uses a stable
  tag + stable int id, so even a crash between `notify()` and the mark
  replaces the same notification instead of showing two.
- **Android posting** (`PocketRuntimeActivity`): one channel
  `pocket_codes_completion` ("Coding task results", IMPORTANCE_DEFAULT)
  created from the already-bundled `NotificationManagerCompat` /
  `NotificationCompat`; tap intent is
  `PendingIntent.getActivity(..., FLAG_UPDATE_CURRENT or FLAG_IMMUTABLE)`
  carrying `pocket_open_task_id` / `pocket_open_workspace_id` /
  `pocket_open_notice_id`; the Activity is `launchMode="singleTop"` and
  handles `onNewIntent`. Tapping recovers the workspace card
  (`pocket_workspace_card`, no network) + `pocket_resume_task` +
  `pocket_task_status` and opens the exact task result — or the preview
  waiting for approval (hunk cards reloaded). No regeneration, re-apply or
  re-test happens on tap.
- **Foreground result is never double-notified.** `deliveryDecision`
  suppresses when the Activity is resumed **and** the result on screen is
  for that task id (`activityResumed && activeTaskId == notice.taskId`), and
  marks the notice `foreground_result`.
- **Android 13+ POST_NOTIFICATIONS.** `permissionState(api, granted,
  askedBefore, shouldShowRationale)` maps to `not_required / granted /
  denied / permanently_denied`. When permission is missing nothing is
  posted: the notice is marked `permission_denied` and an honest in-app
  line names the result and that the permission is off. The permission
  button requests the system permission
  (`requestPermissions(arrayOf(POST_NOTIFICATIONS), REQUEST_POST_NOTIFICATIONS)`
  + `onRequestPermissionsResult`); when permanently denied (asked before,
  no rationale) or when the system blocks notifications for the app, the
  same button becomes "Open notification settings"
  (`ACTION_APP_NOTIFICATION_SETTINGS` + package, falling back to app
  details) — no dead button.
- **Per-device toggle reflects real state.** The stored preference is
  combined with `NotificationManagerCompat.areNotificationsEnabled()` +
  the runtime permission; the toggle starts `enabled="false"` in the layout
  and is only enabled inside `refreshNotificationState()` after a real
  system read, checked to the real state and labelled honestly when the
  system blocks notifications.

## Gap #5 — plan preview + budgeted 3-round loop

- **Plan preview first** (`service.plan_task`): read-only — no model call,
  no workspace write, no test job, no notice. Returns goal (one line),
  files likely touched (index-scored, confined reads), five numbered steps,
  and the test that will run (`discover_test_plan`: toolchain + command, or
  the honest blocked reason). Persisted at `_state/plans/<plan_id>.json`
  with `state=pending`. The Activity's "Preview plan" button shows the
  numbered plan with **Approve plan / Cancel plan**.
  - `cancel_plan`: marks `cancelled`; zero generation, zero writes, zero
    tests (idempotent). Approving a cancelled plan raises `plan_cancelled`.
  - `approve_plan(user_confirmed=True)` (`explicit_plan_approval_required` in
    code): marks `approved` **before** generating (a double tap cannot
    generate twice — `plan_already_approved`), then runs the existing
    generation path with `plan_id`. Approve starts generation only: the
    patch is a preview, nothing is applied and no run approval is granted.
- **Loop budget in code** (`codeloop.py`, pattern-only):
  `MAX_TASK_ROUNDS = 3` (round 1 initial + rounds 2–3 fix),
  `MAX_FIX_ROUNDS = 2`, `MAX_TASK_MODEL_CALLS = 12` (hard per-task budget).
  Each round: propose → **own** hunk (or file) approval bound to its own
  digest/branch/HEAD → apply with undo snapshot (existing `apply_edits`
  path) → isolated-runner test → real failure fed to the next proposal.
  Project rules are injected on every round (existing
  `_project_rules_for_generation` per proposal call). No round auto-applies.
- **Stop rules** (`failure_stop_decision` + `generate_fix` gates):
  `repeated_error` (same status/exit/one-line fingerprint as an earlier
  round → stop early), `model_call_budget_exhausted` (spent ≥ 12),
  `round_budget_exhausted` (3 rounds used), `tests_blocked` (no runnable
  test command / runner refused), `stale_preview` (drift on apply),
  `generation_unavailable` / `fix_generation_unavailable` / `fix_failed` /
  `no_patch_proposed`. A final task refuses further fix rounds
  (`task_already_final`); a pending fix patch refuses another fix
  (`fix_patch_already_pending`); fixing from a failure whose round was not
  the latest tested one refuses (`no_failing_test_to_fix`). No infinite
  loop, no fake success.
- **Per-round checkpoint.** `task.rounds[]` stores round number, kind,
  patch id, status (`proposed → applied → tested_failed|tested_passed`,
  plus `rejected` / `stale`), plan line, model calls, error one-line summary
  + fingerprint, test status, final reason. `task.final` is the terminal
  state, recorded once (first final wins). Metrics keep
  `generation_model_calls` and `test_attempts`.
- **Resume after app kill** (`resume_task` → `_resume_state`): a fresh
  service instance over the same state dir derives the next action from
  the checkpoint: `interrupted → generate` (nothing saved),
  `awaiting_approval → await_hunk_approval` (reloads hunk review for that
  patch), `awaiting_tests → run_tests` (fresh run approval required — the
  recovered assessment never inherits approval), `ready_for_fix → fix`
  (next round), `stale/rejected/unverified → none`, `final → none`. A
  completed apply or test is never replayed. The Activity's "Resume last
  task" button and the notification tap both call the same path.
- **Simple-first test result.** Every test reply carries
  `summary = {label, one_line, details_bounded (≤2000 chars), truncated}`
  (`Passed — All project tests passed.` / `Failed — Tests failed:
  AssertionError: 5 != 8`). The Activity shows the one-line summary in
  `pocket_test_summary_text`; "Show test details" expands the bounded
  details (collapsed by default, bounded by Python before it reaches the
  screen).
- **Undo snapshot per round.** Each round's apply goes through the existing
  `apply_edits` snapshot path, so undo history has one entry per applied
  round (newest first) and undoing newest then older restores each round's
  pre-apply content.

## Revise pass (after #4 + #5)

Read-only audit across Pocket service/loop/bridge/runner/Activity/CI, then
minimal fixes on the real paths:

1. **One-line failure picked `FAIL: test_x` instead of the real exception.**
   `one_line_failure` now prefers specific exception lines
   (`AssertionError`, `*Error`, `*Exception`, `fatal:`) before generic
   `FAIL/ERROR` markers; covered by the new loop tests
   (`AssertionError: 5 != 8`).
2. **Answered preview notices could fire later.** Notices queued for an
   earlier resting point stayed `pending` after the user applied/tested, so
   a resume could post a stale "needs your approval". Fixed by
   `_settle_task_notices` (superseded on apply / new notice / reject) plus a
   `pending_notifications()` freshness check that supersedes a preview
   notice whose patch is no longer `previewed`. Tests:
   `test_intermediate_states_post_no_final_notification`,
   `test_stale_preview_notice_is_never_returned`.
3. **Duplicate completion events could re-settle the real notice.** Settling
   is now scoped (`keep_id`) in `_record_task_test`; duplicate blocked-approval
   or passed events keep their current notice. Test:
   `test_run_approval_blocked_queues_needs_approval_notice`,
   `test_app_kill_mid_loop_resumes_correct_round_without_replay`.
4. **Stale-preview final lost its detail.** `_fail_task_preview` now records
   `final.reason = stale_preview:<code>` while the notice reason stays the
   plain `stale_preview`. Test:
   `test_stale_drift_blocks_apply_and_stops_honestly`.
5. **Activity showed "Round Round 2 of 3".** Fixed the round line to use
   `PocketCompletion.roundLabel(...)` once.
6. **Recovered workspaces couldn't report/resume after an app kill.**
   `report_task`, `run_tests`, `generate_patch`, `generate_fix`, plan calls
   and `resume_task` now resolve through `_require_for_job` (recovering the
   on-disk assessment) so a fresh service can report, resume and later
   approve/run; run approval is still never inherited.
7. **Unknown-state plan residue.** Plans live in their own store (no task is
   created at preview), so `latest_for_workspace`/`run_tests` can never
   attach to a cancelled plan.
8. **Test attempt counting.** `metrics.test_attempts` is recorded and
   exposed in report/resume state.

Left for the owner (not changed here): applying a newer previewed round
after the task already reached `final` `done` is currently allowed by the
apply path (the final state is not rewritten); deciding whether a post-final
apply should be refused outright is a product call.

## Tests

- `app/src/test/python/test_pocket_completion_notify_rounds.py` (25 tests):
  plan cancel writes nothing / zero model calls; plan approve generates
  only and cannot double-generate; fail-then-fix passes within 3 rounds
  with per-round hunk approval; round budget exhausted; identical-error
  early stop; model-call budget stop; stale drift and previous-round digest
  rejected with zero writes; app-kill resume at each step without replay;
  interrupted generation; rules on every round; undo snapshot per round;
  simple-first summary; final notice once + delivered never re-notified;
  intermediate states post nothing; duplicate events dedupe; stale preview
  notice guard; generation error/blocked tests failed notice; no
  secret/diff/code in notice text or store; delivery via variants; run
  approval blocked notice.
- `PocketCompletionSeatTest.kt` (175 checks, pure JVM): wording, stable
  ids, decision table, Android 13 permission mapping, labels, notice
  parsing + source contracts for transport/both hosts/bridge/parser/Python
  bridge/service/codeloop/notify/Activity/layout/manifest. Added to CI
  (`Pocket completion notify + plan/round loop seat`).

## Remaining limits

- No device/Pixel run: notification posting, permission dialog, settings
  intent and tap-to-result are compile-checked against `android.jar` plus
  source contracts, not exercised on a phone.
- The voice/text `run_text_task` entry still calls `generate_patch` directly
  (no phone plan panel); the plan preview is enforced by the Codes UI.
- The model-internal loop is still bounded to 6 calls per round; the
  per-task budget (12) is the harder cap.
