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
   `pocket_gen_answer`. There is deliberately **no apply tool** in the
   generation schema. Unknown tools, unknown args, missing fields, wrong types,
   oversize payloads, non-JSON replies and execute-time rejections (path escape,
   read budget) are rejected fail-closed and counted
   (`attempts/accepted/rejected/executed_ok/executed_failed`, rejection reasons).
4. **Diff preview ALWAYS before apply** — a proposal becomes a persisted patch
   record with `old_sha256`, `new_sha256` and a secret-scrubbed unified diff.
   Nothing is written to the workspace at this stage.
5. **Permission gate approval** — `approve_patch` requires
   `user_confirmed = true`, a known previewed patch for that workspace, and a
   still-matching `old_sha256` (stale previews are invalidated, never applied).
   Applying reuses the existing confined atomic edit path and reindexes the
   project.
6. **Postcondition verification** — after apply the service re-reads the file,
   checks the digest and content match the approved patch, and checks the
   persisted index was rebuilt with the new file entry. Failure is reported as
   `postcondition_verification_failed`, never as success.
7. **Background test job** — persisted through the existing checkpointed job
   store (`kind = "test"`, steps `discover → run → finalize`). Pause / resume /
   stop / take-control work through the job store; thermal/battery pacing is the
   same `ThermalPacer` gate used by clone jobs; an abrupt app kill resumes from
   the checkpoint and reuses a receipt written before the kill so tests are not
   executed twice. Each job writes only to its own `_state/testruns/<job_id>/`
   directory and carries its `agent_id`, which keeps per-agent runs isolated.
8. **Fix loop** — a failed/timed-out test run feeds its real (secret-redacted)
   output back into **one** bounded fix generation round. A second fix is
   refused with `fix_round_limit_reached`. After the fix is approved and applied
   the test job is re-run only after a fresh explicit run approval.
9. **Honest report** — `report_task` lists passed / failed / blocked stages, the
   last test status, fix rounds used, generation calls/latency and test job
   duration. A blocked stage is never counted as a pass.

## Permission gate invariants

- No arbitrary shell: test commands are discovered from allowlisted toolchains
  and executed as argument arrays through `IsolatedWorkspaceRunner`, never via
  a shell.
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
| Python (tests present) | ready: `python_unittest` (`-m unittest discover`) or `python_pytest` when pytest is installed and configured | runs under the isolated runner contract with wall/CPU/memory limits and log cap |
| Node (`package.json` with allowlisted `node --test ...` or `node <file>.js`, or node test files) | ready: `node_test` | runs `node` directly (no shell); scripts containing shell metacharacters are BLOCKED |
| Static web | BLOCKED `no_supported_tests:static_web` | never executed |
| Python/Node without recognised test files | BLOCKED `no_supported_tests:<lang>` | never executed |
| Android Gradle, Docker, Windows, GPU/ML, unknown | BLOCKED `unsupported_toolchain:<category>` | never executed |
| Any project with tests, on Android (current build) | quarantine gate closed | BLOCKED `blocked_android_no_kernel_isolated_runner` — the kernel-isolated runner for untrusted repo code is the next item and is **not** claimed or bypassed here |

Timeout (`timeout_seconds`, 1–120, default 60) yields `timed_out` with the kill
receipt; non-zero exit yields `failed`; a supported run that exits 0 yields
`passed`. Unsupported toolchain/project or a closed runner gate is always
`blocked` with its exact reason, never a fake pass.

## Measurement extensions (`measure.py`)

- `generation_tool_call_correctness` / `run_generation_tool_correctness()`:
  fixed 12-case accept/reject set for the generation schema.
- `measure_generation_latency`: wall-clock of the real generation loop
  (plan + index read + patch proposal) on the named host only.
- `measure_test_job_duration`: one real background test job with status,
  toolchain, job duration and `network_allowed=false`.
- `measure_task_loop`: generation latency, tool-call correctness counters,
  test-job duration and charge/energy **per completed task**. Energy is labelled
  `estimate_only_unmeasured` unless a device battery meter supplied measured
  values (`measured_host_meter`). `run_measurement` now includes
  `generation_tool_call_correctness` and `task_loop`.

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
