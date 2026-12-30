# Pocket Runtime: generation + test + fix loop on the phone

This builds on the on-phone Git clone seat (`docs/POCKET_ON_PHONE_GIT.md`) and
reuses the existing modules instead of adding a second agent/job/test system:
`tool_schema.py`, `index.py`, `fastpath.py`, `jobs.py`, `pacing.py`, `egress.py`,
`measure.py`, the seated `JumiModel` proposal seam (`model.py`,
`on_device_llm.py`), `JumiAgentQueue` per-agent display/session wiring, and the
existing Pocket bridge/UI.

Flow for a compatible cloned project:

1. **Instruction** (Bangla / Banglish / English text, up to 2000 chars).
2. **Index-first reading** — relevant files are selected from the persisted
   project index (paths + symbols + entry points) and read through the confined
   workspace reader before any model call.
3. **Strict generation tool schema** — the model may only emit
   `pocket_gen_plan`, `pocket_gen_read_file`, `pocket_gen_propose_edit`,
   `pocket_gen_propose_edits`, `pocket_gen_find_references`,
   `pocket_gen_answer`. There is deliberately **no apply tool** in the
   generation schema. Unknown tools, unknown args, missing fields, wrong types,
   oversize payloads, non-JSON replies and execute-time rejections (path escape,
   read budget, malformed edit batch) are rejected fail-closed and counted
   (`attempts/accepted/rejected/executed_ok/executed_failed`, rejection reasons).
   The accept/reject set is 16 cases (`run_generation_tool_correctness`).
4. **Diff preview ALWAYS before apply** — a proposal (one file via
   `pocket_gen_propose_edit`, or a bounded batch via `pocket_gen_propose_edits`)
   becomes ONE persisted patch record carrying a per-file list (`files[]` with
   `relative_path`, `old_sha256`, `new_sha256`, scrubbed unified diff) plus
   `diff_sha256`, `base_branch`, `base_head`. Nothing is written to the
   workspace at this stage.
5. **Permission gate approval bound to files + diff + branch + HEAD** —
   `approve_patch` requires `user_confirmed = true`, a known previewed patch for
   that workspace, every reviewed file still matching its `old_sha256` /
   `new_sha256`, the `diff_sha256` unchanged, and the previewed branch/HEAD
   unchanged. Any drift marks the patch `stale` and raises
   (`edit_conflict_file_changed_since_preview`,
   `edit_conflict_branch_or_head_changed_since_preview`,
   `edit_conflict_diff_changed_since_preview`); nothing is written.
   `reject_patch` marks it `rejected` through the same gate. Applying goes
   through `apply_edits`: validate every file (confined path, no symlinks, sha,
   size) → stage every temp file → swap all → roll every already-replaced file
   back from captured bytes on any failure (`atomic_apply_failed_rolled_back`),
   then reclassify/rescan and reindex once.
6. **Postcondition verification** — after apply the service re-reads every
   file, checks the digest and content match the approved patch, and checks the
   persisted index was rebuilt with the new file entry (per-file rows plus
   aggregated booleans). Failure is reported as
   `postcondition_verification_failed`, never as success.
7. **Background test job** — persisted through the existing checkpointed job
   store (`kind = "test"`, steps `discover → run → finalize`). Pause / resume /
   stop / take-control work through the job store; thermal/battery pacing is the
   same `ThermalPacer` gate used by clone jobs; an abrupt app kill resumes from
   the checkpoint and reuses a receipt written before the kill so tests are not
   executed twice. Each job writes only to its own `_state/testruns/<job_id>/`
   directory and carries its `agent_id`, which keeps per-agent runs isolated.
8. **Fix loop** — a failed/timed-out test run feeds its real (secret-redacted)
   output back into a bounded fix generation round. Since gap #5 the budget is
   **3 rounds total** (initial + 2 fix rounds, `MAX_FIX_ROUNDS = 2`) with a
   hard 12 model-call cap and early stops (repeated identical error, stale
   preview, tests blocked); every round needs its own hunk approval and a
   fresh explicit run approval, and further fixes are refused with
   `task_already_final` / `fix_round_limit_reached` /
   `task_model_call_budget_exhausted`. A plan preview (goal, files, steps,
   test) precedes the first generation and can be cancelled with zero
   generation/writes/tests. See `docs/COMPLETION_NOTIFY_AND_ROUND_LOOP.md`.
9. **Honest report** — `report_task` lists passed / failed / blocked stages, the
   last test status, fix rounds used, generation calls/latency and test job
   duration. A blocked stage is never counted as a pass.

## Permission gate invariants

- No arbitrary shell: test commands are discovered from allowlisted toolchains
  and executed as argument arrays through `IsolatedWorkspaceRunner` and the
  strict runner contract in `docs/ISOLATED_RUNNER.md`, never via a shell.
- Each run executes on a disposable COPY owned by the runner; the real cloned
  workspace is never written. Runner writes return only as diff proposals and
  apply in Jumi only through the existing `approve_patch(user_confirmed=True)`
  approval gate. Cleanup removes the disposable copy and runner scratch on
  finish/cancel/timeout/kill.
- Host/CI runner isolation level:
  `host_ci_separate_process_disposable_copy_rlimit_env_scrub_interpreter_audit`
  (separate process, rlimits, sanitized env, interpreter audit confinement,
  network namespace when available; NOT a kernel namespace/VM sandbox).
- Android runner isolation level:
  `android_isolated_process_service_no_permissions_no_app_private_access`
  (an `android:isolatedProcess="true"` service under a unique isolated UID with
  no permissions/INTERNET and no app-private storage; data crosses only via
  Binder + `ParcelFileDescriptor`). Toolchains it cannot genuinely host stay
  BLOCKED with the exact reason.
- Applying an edit resets the project's run approval (existing security
  invariant). Running tests after any edit therefore requires a new explicit
  approval; the edit approval alone never starts code execution.
- Network stays OFF by default for generation and tests (`allow_network=False`,
  `JUMI_POCKET_NETWORK=DENIED`, sanitized env with no credentials). Any network
  use still needs the existing explicit, user-confirmed egress grant recorded
  in the egress ledger.
- No personal memory, credentials or Wallet access from inside a cloned project.
- Captured logs and persisted state are scrubbed of token-like secrets
  (`ghp_`, `github_pat_`, `sk-`, `AKIA`, `xox*`, bearer headers, private keys,
  `password/secret/token/api_key=...`). Logs are bounded and stored under the
  app-private root, never outside the confined workspace area.

## Test-runner truth per project type

| Project type (classifier) | Discovery result | Execution |
| --- | --- | --- |
| Python (tests present) | ready: `python_unittest` (`-m unittest discover`) or `python_pytest` when pytest is installed and configured | runs under the isolated runner contract on a disposable copy with wall/CPU/memory limits and log cap; writes return as diff proposals only |
| Node (`package.json` with allowlisted `node --test ...` or `node <file>.js`, or node test files) | ready: `node_test` | runs `node` directly (no shell) under the Node permission model + `--test-isolation=none` + network guard when supported, else BLOCKED `runner_confinement_unavailable:node_*`; scripts containing shell metacharacters are BLOCKED |
| Static web | BLOCKED `no_supported_tests:static_web` | never executed |
| Python/Node without recognised test files | BLOCKED `no_supported_tests:<lang>` | never executed |
| Android Gradle, Docker, Windows, GPU/ML, unknown | BLOCKED `unsupported_toolchain:<category>` | never executed |
| Any project with tests, on Android | routed through the `android:isolatedProcess` service (`android_isolated_process_service_no_permissions_no_app_private_access`) | Android runs only toolchains the isolated process genuinely hosts; Python depends on that isolated Python runtime, Node is not bundled -> BLOCKED `android_isolated_toolchain_unavailable:node_test`; no boundary installed -> BLOCKED `android_isolated_runner_unavailable`; no writable isolated storage -> BLOCKED `android_isolated_runner_no_writable_storage`. Never executed in Jumi's main process and never a fake pass. |

Timeout (`timeout_seconds`, 1–120, default 60) yields `timed_out` with the kill
receipt; non-zero exit yields `failed`; a supported run that exits 0 yields
`passed`. Unsupported toolchain/project or a closed runner gate is always
`blocked` with its exact reason, never a fake pass.

## Repository project rules (gap #1)

Before the model sees repository files, the generation prompt carries a bounded
block of untrusted project rules auto-detected on clone/import (`AGENTS.md`,
`CLAUDE.md`, `.cursorrules`, `.github/muse-instructions.md`, `.cursor/rules/*`,
`.jumi/rules/*`). Detection, safe read limits, persistence, the per-repo toggle
and the conflict logging are documented in `docs/PROJECT_RULES_AUTO_LOAD.md`;
bridge: `pocket_rules_state`, `pocket_rules_toggle`.

## Measurement extensions (`measure.py`)

- `generation_tool_call_correctness` / `run_generation_tool_correctness()`:
  fixed 16-case accept/reject set for the generation schema.
- `measure_generation_latency`: wall-clock of the real generation loop
  (plan + index read + patch proposal) on the named host only.
- `measure_test_job_duration`: one real background test job with status,
  toolchain, job duration and `network_allowed=false`.
- `measure_task_loop`: generation latency, tool-call correctness counters,
  test-job duration and charge/energy **per completed task**. Energy is labelled
  `estimate_only_unmeasured` unless a device battery meter supplied measured
  values (`measured_host_meter`). `run_measurement` now includes
  `generation_tool_call_correctness`, `task_loop` and `runner_boundary`.
- `measure_runner_boundary` (see `docs/ISOLATED_RUNNER.md`): runner spawn
  overhead, run duration, contract schema correctness, adversarial isolation
  correctness (all attacks denied, hang contained, main workspace unchanged,
  scratch removed, logs secret-free) and per-task energy labelled
  `estimate_only_unmeasured` unless metered.

No cross-device comparison claim is made from any of these numbers.

## Phone surface

`PocketRuntimeActivity` adds: instruction input, Generate diff preview,
Approve & apply patch (explicit tap, shows the diff first), Run tests (requires
the run-approval checkbox; calls the existing approval gate first), Fix from
failure, Task status, Stop tests. The bridge functions are
`pocket_generate_patch`, `pocket_approve_patch`, `pocket_run_tests`,
`pocket_task_fix`, `pocket_task_status`, `pocket_test_control` (plus
`pocket_generation_status`), wired through `JumiCoreBridge.PocketTransport`,
Chaquopy and the reflective runtime transport. Generation uses the seated
`_MODEL` slot; with no loaded model the loop fails closed with
`generation_unavailable` (or `generation_slot_not_loaded`) — a patch is never
fabricated.

Simple file/clone/diff/status/index commands stay on the no-model fast path
(`model_calls = 0`); those commands are unchanged and instruction text that is
not a fast-path command escalates instead of being mistaken for one.

The editor surface now also has a file tree (tap a file to open it), a
multi-file change list with per-file diff buttons, an explicit
"I reviewed this exact file set, diff, branch and HEAD" checkbox required
before Approve, a Reject patch button, a Find usages lookup, and a confined
Live preview pane (see below). The bridge functions are extended with
`pocket_reject_patch`, `pocket_find_references`, `pocket_preview` and
`pocket_task_text`, and generation replies carry `patch_files_json` (per-file
change list) plus `branch`/`head`.

## Cross-file references from the index

`index.py` (index version 2) now stores a bounded cross-file reference graph:
`references[] = {name, path, line, defined_in}` for identifiers that match a
symbol defined in another file (own-file definitions, stopwords, binary files
and oversize files are skipped; 20 refs/file, 4000 total; cached per file by
mtime). `find_references(index, symbol)` returns definitions, references,
files and counts. `select_relevant_files` scores files that reference a symbol
named in the instruction, and the generation tool `pocket_gen_find_references`
pulls referencing files into the bounded read context. Indexes written by
older versions are treated as a cache miss and rebuilt.

## Honest live preview

`build_preview(workspace_id)` returns `status = ready` only for static web
projects (`RepoCategory.STATIC_WEB`): the HTML entry file (`index.html` or the
first `.html`) with same-workspace stylesheets inlined. The payload reports
`inlined_styles`, `blocked_assets` and `scripts_blocked`. Every other project
type is `status = blocked` with `preview_not_supported_for_<category>` and an
empty `html` — never a fabricated preview. On the phone the preview WebView is
hardened: JavaScript disabled, DOM storage off, file/content access off,
`blockNetworkLoads`/`blockNetworkImage` on and `shouldInterceptRequest`
returning an empty response for every subresource, so the preview cannot reach
the network.

## Voice / text task entry

`run_text_task(text, workspace_id="")` (bridge `pocket_task_text`, hub intent
`pocket_task_text` for text starting with `pocket task:` / `pocket:` / `পকেট:`)
runs the no-model fast path first; anything else escalates into
`generate_patch` for that workspace (explicit id, a workspace id named in the
text, or the only known workspace). No workspace -> `workspace_required`; no
model -> `generation_unavailable`. It only ever proposes a diff; applying still
needs the explicit approval gate. The microphone fail-closed entry
(`phone_control.voice_entry`) and permission gate are unchanged; voice actually
reaching this path on a physical phone remains owner-device proof.

## Remaining owner gates (not claimed here)

- Own-model weights/training and default integration (generation fails closed
  with `generation_unavailable` / `generation_slot_not_loaded` until a model or
  the user's own adapter is plugged in).
- Any live external-model benchmark or speed/parity claim on a phone.
- Pixel/device proof of APK behaviour (this sandbox has no JDK/kotlinc/Android
  SDK; CI builds both APKs and runs the Kotlin seat tests).
- Live GitHub private-repo push proof (tests use local temp bare remotes only).
