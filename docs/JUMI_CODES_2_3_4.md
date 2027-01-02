# Jumi Codes: multi-file editing, build intelligence, autonomous loop

Scope: Code-side only, behind the existing permission gate / SafetyGate. No
Cursor-level, device, or benchmark claim is made here.

## #2 Multi-file editing (audit of the seated half + gaps closed)

Seated before this change (kept, not rewritten) and proven by
`test_codes_multifile_acceptance.py`:

- one atomic, approval-bound change set through `propose_file_operations`
  (`edit` + `create` + `rename`, per-file `diff` + per-chunk `hunks` cards);
- exact approval binding in `approve_patch` (workspace, branch/HEAD, per-file
  `old_sha256`/`new_sha256`, `diff_sha256`) - any drift marks the preview stale
  and writes nothing;
- all-or-nothing `apply_edits` (pre-image snapshot, sibling temp staging,
  rollback of every touched file, including a failure injected on the last
  file);
- rename consistency: `#1` index path set, definitions and search follow the
  new path, old path gone;
- explicit `undo_apply` from stored pre-images behind the same confirmation
  gate; a second undo fails closed (`undo_already_undone`).

Gaps closed in this change:

- rollback/undo now also removes directories the change created when they are
  empty again (no orphan folders next to the removed orphan files);
- a stale refusal names the conflicting file: the patch records
  `stale_files` + `stale_reason`, and the error reads
  `edit_conflict_file_changed_since_preview:<path>`;
- acceptance tests added for: rename searchable/definitions before and after
  undo, undo confirmation gate, double undo, rename onto an existing
  destination, duplicate operation paths, stale conflict naming, empty-dir
  cleanup, and a generated multi-file `pocket_gen_propose_edits` patch that
  applies atomically and undoes (creation stays explicit through
  `propose_file_operations` `create`, as decided in 37ae3da).

## #3 Build intelligence (`pocket_runtime/build_intel.py`)

Detection is derived from the repository itself, never assumed:

- Gradle roots found by `settings.gradle(.kts)` (fallback: a depth-2
  `build.gradle(.kts)` outside any found root), bounded to 4 roots;
- per root: wrapper (`gradlew` script presence, wrapper jar, distribution
  version from `gradle-wrapper.properties`), `include(...)` modules, and per
  module `build.gradle(.kts)` content - `com.android.application` /
  `com.android.library`, namespace, build types (`debug` + `release` are
  implicit for AGP, customised ones are parsed), `productFlavors`,
  `flavorDimensions`, and `findProperty(...)` / `hasProperty(...)` variant
  properties (e.g. `jumiLite`);
- module directories or build files that are missing are reported as
  `broken` and the root as `structurally_broken`; no tasks are planned for
  them;
- no Gradle project and no recognised test ecosystem -> `no_build_system` /
  `no_build_system_found` (never a fake build);
- test ecosystems: Python pytest/unittest suites, Node `node --test` suites
  (package test script or test files), Rust crates (`cargo test --release
  --locked`);
- CI mirror: `.github/workflows/*.yml` is parsed for allowlisted commands
  (`./gradlew`, `kotlinc` + `java -jar` pairs, `cargo test`, `node --test`,
  `python -m pytest`), honouring workflow/job/step `working-directory`.
  Shell-expanded commands (e.g. `${TEST_FILES[@]}`) are not mirrored verbatim;
  the detected native task is annotated with the CI job name instead.

Task plan: argv lists only (no shell strings), per-task `requires`
(`java`, `gradle`/wrapper, `android_sdk`, `kotlinc`, `cargo`, `node`),
`source` (`detected` / `ci_workflow`), `ci_job`, `step_name`,
`mirrors_ci_command`, explicit timeout caps (`BUILD_TIMEOUT_SECONDS`,
`TEST_TIMEOUT_SECONDS`, hard clamp `MAX_TIMEOUT_SECONDS`). For this repository
the plan mirrors CI: `gradle_app_assemble_debug` (Assemble debug APK),
`gradle_app_assemble_debug_jumilite` (`-PjumiLite=true`, Assemble lite APK),
`python_tests`, `node_tests_tools_cloudflare_relay`, `rust_tests_jumi_tinyasr`,
the per-step `kotlin_*` ci tasks, plus detected variant tasks (release/test
units).

Execution (`run_task`): bounded host subprocess (`start_new_session`, process
group killed on timeout, `stdin=DEVNULL`), bounded log tail with explicit
`log_bytes` / `log_truncated`, structured record (task, command, cwd, exit
code, duration, timeout flag, failure class, diagnostics, failed gradle task,
steps). Toolchain check runs first: missing tools produce `not_run` /
`toolchain_missing` with the exact names (`java,gradle,android_sdk`, `kotlinc`,
`cargo`, ...) and never `passed`. Failure classes: `build_failure`,
`test_failure`, `timeout`, `toolchain_missing`, `no_build_system` (status),
`invalid_cwd` / `invalid_task`.

Diagnostics (`analyze_diagnostics`): compiler locations (Kotlin/Java/TS/Python)
and test failure rows (`FAILED path::test`) are localised to the workspace
path and matched against `#1` index paths (`in_workspace`, `in_index`).

Service + tools: `detect_build`, `run_build_task` (explicit
`user_confirmed=True` required), `retry_failed_build` (reruns only the failed
or timed-out tasks of a stored run; records under `_state/builds/<run_id>.json`),
exposed as `pocket_detect_build`, `pocket_run_build`, `pocket_retry_build`.

Execution boundary: build commands are not routed through
`IsolatedWorkspaceRunner` (its allowlist refuses Gradle by design); they run
as bounded host subprocesses and require explicit per-call confirmation.

## #4 Autonomous coding loop

The seated plan -> edit -> test -> fix -> verify loop is unchanged in shape
(`plan_task`, `approve_plan`, `generate_patch`, `approve_patch`, `run_tests`,
`generate_fix`, `report_task`, `resume_task`) with the existing caps
(`MAX_TASK_ROUNDS = 3`, `MAX_FIX_ROUNDS = 2`, `MAX_TASK_MODEL_CALLS = 12`).
It now composes the #2 gap fixes: stale conflict naming flows through
`stale_preview:<reason>` into the task's final outcome, and the serialized
resume state (`round`, `plan`, `rounds[]` with patch ids/test status, last
test summary + diagnostics) is proven readable by a fresh service instance.

Acceptance (`test_codes_loop_acceptance.py`): happy path (approved plan ->
preview -> approved apply -> real failing test -> approved fix -> real passing
test -> `tests_passed`/`done`), rounds exhausted (`round_budget_exhausted`,
no success claim, cap not raised), repeated identical error (`repeated_error`
after one fix round, third proposal never consumed), stale approval mid-loop
(zero extra writes, patch stale with the conflicting file), toolchain missing
(Android fixture: `toolchain_missing` build result + blocked test plan ->
`tests_blocked`, never success), and loop state serializable/resumable.

## Honest limits

- Tasks 5-8 are untouched.
- A physical phone test and any benchmark claim remain separate, unproven
  steps.
- This sandbox has no `java`/`gradle`/`kotlinc`/`cargo`/Android SDK, so the
  Gradle, kotlinc, and cargo tasks are reported `not_run` /
  `toolchain_missing` here; they are proven green by CI at the pushed HEAD.
  The real host run proven in acceptance is the Node relay test suite; the
  Python suite is run separately (see CI logs).
