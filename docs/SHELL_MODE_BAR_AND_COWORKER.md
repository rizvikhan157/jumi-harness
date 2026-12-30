# Coworker | Codes shell mode bar + Coworker auto multi-agent + zero-mascot UI

**Date:** 2026-12-30
**Branch:** `feat/jumi-beast-architecture` (base `23c1a4e6a9adfb60659fe81ed03239c1dcf6c959`)
**New modules:** `jumi_runtime/coworker_auto.py` (planner + coordinator),
`dev.jumi.voice.shell/JumiMode.kt` (pure mode model),
`dev.jumi.voice.shell/CoworkerProgress.kt` (pure plain-word rules),
`dev.jumi.voice.shell/JumiModeBarView.kt` (framework-view segmented pill).
**Wired:** `MainActivity.kt` (black shell top bar, Coworker surface,
progress card), `PocketRuntimeActivity.kt` + `activity_pocket_runtime.xml`
(same pill above the seated Codes surface), `SharedProjectsActivity.kt`
(J brand mark), `JumiCoreBridge.kt` / `ChaquopyVoiceTransport.kt` /
`JumiRuntime.kt` (six Coworker acts + four reply fields),
`android_bridge.py` (six flat bridge calls), `agent_roster.py`
(`set_concurrency_limit`), `colors.xml`, `strings.xml`.
**Removed:** `res/drawable-nodpi/jumi_logo.png`, the `jumi_zozo_cyan`
token, the mascot ImageView in the MainActivity details panel, the
mascot ImageView in `SharedProjectsActivity`.
**Status:** implemented, pattern-only where noted, covered by
`test_coworker_auto_multiagent.py` (16 tests) and
`ShellModeBarSeatTest.kt` (104 checks). **No code was vendored, copied or
linked; no dependency changed** (SBOM and `THIRD_PARTY_NOTICES.md`
untouched). No device/Pixel proof and no "Cursor parity" is claimed.

## Owner-locked plan (unchanged)

1. Two modes side by side in one app: a top segmented pill with
   **Coworker** on the left and **Codes** on the right. One shared core
   underneath, a separate permission/execution boundary per mode.
2. No mascot character anywhere in the app UI; no replacement mascot.
3. Coworker auto multi-agent is the default: the system decides how many
   agents a task needs from the work type. No manual agent-builder.
4. Pure black, premium, smooth buttons (v0-style look references only).
5. Every visible control drives a real existing bridge/service path.

## STEP 1 — Open-source audit (live on GitHub, 2026-12-30)

Licenses were read at the pinned commit and the real source files were
read before judging phone-fit; full table with blob SHAs:
`docs/OPEN_SOURCE_REUSE_AUDIT.md` (2026-12-30 addendum).

| Candidate | Pinned commit | License at pin | Verdict |
| --- | --- | --- | --- |
| `material-components/material-components-android` — `MaterialButtonToggleGroup` (v1.12.0, already a direct dependency) | `88acfcdb63281714d64e863d2e7da3b53b8da9ce` | Apache-2.0 (`LICENSE` blob `d6456956…`) | **rejected for the pill** — 862-line Java class drawing connected M3 outlined buttons (first/last shape, stroke, inset, ripple). It is not a grey track with a darker floating pill and carries its own drawing/transition machinery, so reaching the owner-locked look means replacing most of it; seat tests compile pure JVM without the Material AAR. Pattern noted only. |
| `androidx/androidx` — Compose Material3 `SingleChoiceSegmentedButtonRow` / `SegmentedButton` | `c1c49a8a7d4d93d7472353c65db6fabd8e00335d` | Apache-2.0 (`LICENSE.txt` blob `e454a525…`) | **rejected** — Compose-only (`SegmentedButton.kt`, 38.6 KB composables); a classic-View app would drag in the Compose runtime + interop for a two-segment pill. Pattern noted only. |
| `alanvan0502/segmented-control-group` | `21128094e600aae4eee8fa8c895b22e50e8b10f9` (2020) | MIT (`LICENSE` blob `03980167…`) | **rejected** — unmaintained 2020 library (`SegmentedControlGroup.kt` 327 lines + `SegmentedControlButton.kt`, custom `scg_*` XML attrs); would add a new JitPack dependency and cannot be compiled in the off-device seat. |
| `Bryanx/themed-toggle-button-group` | `f1be24009312cab8cce3d8c7824a497b2b562c93` (2022) | MIT (`LICENSE` blob `0f6324e0…`) | **rejected** — Flexbox-layout based (`ThemedButton.kt` 14.7 KB + `AnimationUtils.kt`/`ColorUtils.kt`/`CubicBezierInterpolator.kt`), needs a new dependency plus `com.google.android.flexbox:flexbox:3.0.0`; designed for wrapping toggle buttons, not a two-segment mode switch. |

**Decision: pattern-only Jumi implementation.** The pill is original
framework-view code (`JumiModeBarView.kt`, pure rules in `JumiMode.kt`):
48dp touch targets, screen-reader segment descriptions, a 180ms
selection scale transition skipped when the system animator scale is 0,
and the last choice remembered per device. v0 by Vercel was used as a
look-and-feel reference only — no code, assets or brand were copied.

## STEP 2 — Control-to-path map

Every visible control on the shell drives a real path:

| Control | Where | Real path |
| --- | --- | --- |
| Round `⋮` menu button (left) | `MainActivity` top bar | existing `showDetails()` details surface |
| `Coworker` segment | both top bars | remembers `coworker`; returns to the existing Coworker screen (`FLAG_ACTIVITY_REORDER_TO_FRONT`) |
| `Codes` segment | `MainActivity` top bar | remembers `codes`; opens the existing `PocketRuntimeActivity` instance (`FLAG_ACTIVITY_REORDER_TO_FRONT`) |
| Trust pill `● Local` etc. (right) | `MainActivity` top bar | existing `showPrivacyPulse()` (real gateway/model state) |
| Wordmark + runtime state row | `MainActivity` | existing `renderHome()` state text (never "Ready" without a loaded model) |
| Composer `+` / mic / call / send | `MainActivity` | existing attach menu, speech input, voice session, `sendChat()` |
| Coworker plan card `Pause` / `Resume` / `Stop` | `MainActivity` progress card | `coworker_task_pause` / `coworker_task_resume` / `coworker_task_cancel` → `AgentTeamService.pause_task` / `resume_task` / `cancel_task` |
| Coworker progress text | `MainActivity` progress card | `coworker_task_progress` → `AgentTeamService.workspace_projection` (real counts + per-agent state labels) |
| Coworker result text | `MainActivity` progress card | `coworker_task_summary` → verified merge + honest failure tokens |
| Codes seated controls | `PocketRuntimeActivity` | unchanged (rules state, plan preview, hunk review, undo history, notification toggle, test results) |
| Codes top-bar pill | `PocketRuntimeActivity` slot | same `JumiModeBarView`; `Coworker` segment remembers `coworker` and reorders `MainActivity` to front |

**Switching semantics.** Both activities live in the same task and are
brought forward with `FLAG_ACTIVITY_REORDER_TO_FRONT`, so switching never
recreates, cancels or duplicates either mode's surface. MainActivity's
`onResume` re-syncs the pill to Coworker (pressing Back from Codes lands
in Coworker and remembers `coworker`). First launch has no saved value
and lands on **Coworker**; the last choice is stored in the `jumi_shell`
SharedPreferences (`mode`). If the last choice was `codes`, MainActivity
reopens Codes once on launch.

## STEP 3 — Black premium polish

- Pure black `#000000` chrome; new tokens `jumi_mode_track #FF33333A`
  (grey track) and `jumi_mode_selected #FF101014` (darker selected pill).
- Pill: 48dp tall segments, 24dp track radius, 20dp selected radius
  with a 4dp inset so the visual pill floats inside the track; selected
  text white + semibold, unselected secondary grey; 180ms
  `DecelerateInterpolator` scale transition; reduced motion (`Settings.Global.ANIMATOR_DURATION_SCALE == 0`)
  turns the transition off and settles at rest.
- Mode switches use the platform fade (respects system animator scale).
- Touch targets stay at least 48dp (`TouchFeel` pass still runs over
  `screenRoot`).
- All destructive/final actions (delete, push, payment, approve) still
  require their existing permission gates in code; project rules or
  prompts never override them.

## STEP 4 — Zozo removed from the app UI

Removed (grep-verified):
- `res/drawable-nodpi/jumi_logo.png` (the mascot crop) — deleted.
- `MainActivity`: header logo ImageView and the details-panel logo
  ImageView → plain `Jumi` wordmark row + existing `ic_launcher_foreground`
  (J brand mark).
- `SharedProjectsActivity`: logo ImageView → `ic_launcher_foreground`.
- `colors.xml`: `jumi_zozo_cyan` token and its doc-comment mention.
- Comments in `ic_shield_jumi.xml`, `ic_launcher_foreground.xml`,
  `MainActivity.kt` that named the mascot.

Internal-only identifiers that remain (not user-visible, kept to avoid
behavioural breakage):
- `jumi_runtime/agent_roster.py`: `_FORBIDDEN_MASCOT_WORDS = ("zozo", "grok")`
  (the roster's own allowlist guard that rejects those variants/names)
  and doc-comment mentions in that file.

## STEP 5 — Coworker auto multi-agent (default)

Planner (`coworker_auto.plan_task`, deterministic, over the seated
roster catalog `agent_roster._TASK_KEYWORDS` / `TASK_ROLE`):

| Task text | Strategy | Agents |
| --- | --- | --- |
| one clause / unknown clause / > 8 clauses | `single` | 1 (main Jumi handles it through the existing `handle()` chat path — nothing is provisioned) |
| two clauses of the same work type | `sequential` | 1 lane, FIFO |
| clauses joined by `then` / `after that` / `after` / `tarpor` / `তারপর` or sharing a role | `sequential` | one lane per role, one at a time |
| independent clauses mapping to distinct roles | `parallel` | one lane per role, up to `MAX_PARALLEL_AGENTS = 2` (existing bounded team default; hard ceiling 4) |

Coordinator (`CoworkerAutoCoordinator`):
- Provisions one lane agent per needed work type through the existing
  roster: `add_agent` + `set_enabled(..., confirmed_by_owner=True)` +
  narrow `grant_scope(resources=("file",), capabilities=("read",))`.
  A lane the owner disabled or revoked is never re-created, re-enabled or
  re-granted — the plan falls back to the single-agent chat path.
- Creates one typed plan on its own `AgentTeamService` instances
  (bounded parallel max 2 for `parallel`, max 1 for `sequential`), bound
  to the LIVE roster — the seated `_AGENT_TEAM` default stays
  sequential-first and untouched.
- For a `parallel` plan it raises the roster's in-flight limit to 2 via
  `AgentRosterService.set_concurrency_limit(2)` and restores it to 1 once
  no parallel plan has queued/running/paused work left.
- Every sub-task still runs the ONE roster gate (`scope` →
  default-deny `PermissionGateway` → allowlisted tool → postcondition
  verifier) with `confirmed=False`; confirm-only tools fail closed with
  `executor_needs_confirmation`.
- `merge_results` merges only executed + verified results;
  `summary_text` is the consolidated plain-word answer with honest
  failures (e.g. `Finished with issues: 1 of 2 steps verified, 1 failed.`
  + `- Memory Agent - remember: needs your approval`).
- Bridge acts (flat scalars, never raise): `coworker_task_submit`,
  `coworker_task_progress`, `coworker_task_summary`,
  `coworker_task_pause`, `coworker_task_resume`, `coworker_task_cancel`.
- Coworker surface card shows: strategy headline, real `workspace_text`
  (working line + one line per agent with its actual state label), and
  `Pause` / `Resume` / `Stop` buttons that disable themselves when there
  is nothing to act on.

Known honest limits: decomposition is clause/connector based (no model
call); parts that cannot be mapped to a seated roster task fall back to
the single-agent chat path; browser `search-web` stays
`tool_unmapped` unless a provider is configured; max 8 parts.

## Tests

- `app/src/test/python/test_coworker_auto_multiagent.py` (16 tests):
  planner (single / parallel / sequential / same-type / unmapped /
  too-many / text-loss), real-gate coordinator (barrier-proven parallel
  fan-out, dependent parts never overlap, confirm-only tool blocked,
  owner-disabled lane respected, progress + summary wording, pause/cancel,
  concurrency restored to 1), flat bridge contract, separate default team.
- `app/src/test/java/dev/jumi/voice/ShellModeBarSeatTest.kt` (104 checks,
  run by the `test` job): mode model (Coworker default, remember,
  switching preserves both task surfaces without loss/duplication/cancel),
  progress wording, and source contracts for the pill, both screens, the
  layouts, both bridge hosts, the Python bridge, the auto planner and
  zero-mascot UI.
- Updated seat tests: `test_product_recovery.py`, `test_beast_slice66.py`,
  `test_beast_slice67.py`, `test_beast_slice107.py` now assert the
  absent mascot asset/token and the new top bar.

## 30 Dec 2026 — 3-4 parallel agents, each on its own hidden display session

Owner order: inside Coworker, 3-4 independent agents work at the same time on
hidden screens, each with its own display session, queue and state, with no
cross-agent leakage and no silent fallback to the main display.

- `coworker_auto.MAX_PARALLEL_AGENTS` is now 4 (was 2) and matches the seated
  Kotlin bounds (`JumiPhoneCommandLimits.MAX_AGENTS_PER_COMMAND = 4`,
  `MAX_HIDDEN_DISPLAYS = 4`) and the team ceiling
  (`agent_team._MAX_CONCURRENT_CEILING = 4`). A task with more than four
  independent lanes runs `sequential` with reason `parallel_cap_exceeded`
  instead of dropping a part.
- New `jumi_runtime/hidden_sessions.py` (Jumi-original, stdlib): one
  `HiddenDisplaySession` per lane agent (its own display id from the bounded
  pool 1..4, its own FIFO turnstile, its own metadata-only tape) inside a
  `HiddenDisplayHost` that fails closed on no provider
  (`hidden_display_unavailable`), exhausted pool
  (`hidden_display_limit_reached`) or a display already owned by another
  agent (`hidden_display_conflict`). Sessions are released once the plan has
  nothing queued/running/paused left; the tape is readable until the summary
  releases it.
- `CoworkerAutoCoordinator.submit` acquires a display session for every
  lane BEFORE any task is created; a refusal fails the plan closed with zero
  tasks and zero executor calls. Each sub-task carries its
  `hidden_session` (session id, tag, display id) through `AgentTeamService`
  -> `AgentRosterService.request_execution` descriptor, so the host executor
  runs only on that agent's display.
- `AgentTeamService` runs an agent's own sub-tasks one at a time (its own
  FIFO turn) while distinct agents stay concurrent up to the cap; a
  `session_guard` re-checks the agent's live session before every execution
  and fails only that task (`hidden_display_unavailable`) if its display
  vanished. The roster limit is raised to the plan's lane count and restored
  to 1 when no parallel plan is in flight.
- Kotlin: `phonecontrol/JumiHiddenDisplayProvider.kt` gives Python each
  lane's display through the seated `JumiPhoneSessions` gate
  (`session_start` -> `agent_display_create`, `agent_display_release` on
  close), wired in `ChaquopyVoiceTransport.configure()` via
  `configure_hidden_display_host`. Without it Python fails parallel plans
  closed. `CoworkerProgress` maps the new reason tokens to plain words.
- Bridge acts: `configure_hidden_display_host`, `coworker_hidden_status`,
  `coworker_session_tape` (flat scalars). Progress lines append
  `- hidden display <id>` per lane.
- Tests: `test_coworker_hidden_parallel.py` (3 and 4 agents barrier-proven
  concurrent on distinct display ids, per-agent tapes with no leakage,
  dependent parts sequential and display-free, no-provider/refusal/conflict
  fail closed with zero tasks, lost session fails only its own agent, a
  permission block stops only the gated agent, five independent roles run
  sequentially without dropping a part, same-agent tasks never overlap,
  bridge + Kotlin source contracts). `test_coworker_auto_multiagent.py` pins
  updated to the 4-lane cap; `ShellModeBarSeatTest` updated the same way.
