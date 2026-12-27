# Isolated runner for untrusted cloned-project code

Untrusted code from a cloned repository (test runners first) executes ONLY
inside a genuine isolated runner boundary — never in Jumi's main process and
never with access to Jumi's private workspace, memories, credentials or token
custody. Nothing in this slice presents a same-process subprocess as isolation.

The runner reuses the existing Pocket Runtime modules (`tool_schema.py`,
`jobs.py`, `secretfree.py`, `egress.py`, `pacing.py`, `codeloop.py`,
`service.py`, `measure.py`, the Hub + `android_bridge` and the Kotlin
PocketRuntime wiring); it does not add a second job/agent system.

## Isolation levels (labelled separately, by what is proven)

| Platform | Isolation level constant | What is actually enforced |
| --- | --- | --- |
| Host / CI | `host_ci_separate_process_disposable_copy_rlimit_env_scrub_interpreter_audit` | Separate OS process on a disposable COPY of the project; RLIMIT_CPU/RLIMIT_AS (Python) and RLIMIT_FSIZE; wall-clock timeout; sanitized environment with no parent secrets; CPython audit-hook confinement (reads only the copy + interpreter/system libs, writes only the copy, no sockets/DNS, no subprocess/fork, no ctypes escape); Node permission model + preload network guard + `--test-isolation=none` for Node; a network namespace (`unshare -Urn`) when the host supports it. **Not a kernel namespace/VM sandbox**: the host process runs under the same UID as Jumi, so filesystem/network denials are enforced by the interpreter/runtime and the network namespace — not by a second UID. |
| Android | `android_isolated_process_service_no_permissions_no_app_private_access` | `PocketIsolatedRunnerService` is declared `android:isolatedProcess="true"` + `android:exported="false"`. Android runs it under a unique isolated UID with no permissions of its own (no `INTERNET`), no access to Jumi's app-private storage, and communication only through `Service`/Binder (`Messenger` + `ParcelFileDescriptor`). The snapshot ZIP and result cross only as file descriptors. If the isolated process exposes no writable disposable directory, or the Python runtime cannot start in it, the run is BLOCKED (`android_isolated_runner_no_writable_storage`, `android_isolated_toolchain_unavailable:...`) rather than faked. The process self-terminates after each run so the confinement/jail never leaks to a later request. |

The old blanket `blocked_android_no_kernel_isolated_runner` gate is removed;
when no Android boundary is installed the request fails closed with
`android_isolated_runner_unavailable` (never a fake pass).

## Runner contract (strict schema, reuses `tool_schema`)

A request is a single object validated with the same strict `ArgSpec` rules as
model tool calls (`validate_strict_arguments` in `tool_schema.py`):

- `snapshot_ref` — project snapshot reference (hex workspace id, pattern
  `^[0-9a-f]{8,32}$`)
- `toolchain` — allowlist: `python_unittest`, `python_pytest`, `python_script`,
  `node_test`
- `argv` — allowlisted argv array, never a shell string: no shell
  metacharacters or whitespace in any token, allowlisted program
  (`python`/`python3*`/`node`), no absolute path arguments, no `..` traversal,
  toolchain shapes (`-m unittest discover`, `-m pytest`, `python <file>.py`,
  `node --test ...`, `node <file>.js`)
- `timeout_seconds` (1–120), `max_cpu_seconds` (1–120), `max_memory_mb`
  (32–1024), `max_log_bytes` (1024–131072)
- `network_policy` — only `"denied"` (network is OFF by default; any denied
  attempt inside the runner is counted and recorded in the egress ledger)

The runner returns only scrubbed results: `status`, `exit_code`,
`duration_seconds`, `setup_seconds`, capped secret-free `stdout_log` /
`stderr_log`, `proposed_diffs`, `denied_attempts`, `cleanup`, the platform
`isolation_level` and `network_isolation`. No environment, no credentials, no
raw secrets. `secretfree.scrub_text`/`scrub_obj` re-scrub every output path.

## Disposable workspace, diff proposals and cleanup

- Each run copies the cloned snapshot into a disposable directory owned by the
  runner (`.git`, `__pycache__`, `.tmp` excluded; symlinks preserved as
  symlinks and blocked by realpath confinement). The real cloned workspace is
  never written during execution.
- Everything the untrusted code writes stays in the copy. After the run the
  runner diffs the copy against the original snapshot and returns
  `proposed_diffs` (`relative_path`, `change`, old/new sha256, capped diff,
  replacement text for modified files, `apply_supported`).
- Test-job diffs for modified files become **previewed** patch records in the
  existing `PatchStore`; they are applied in Jumi ONLY through the existing
  `approve_patch(user_confirmed=True)` approval gate (stale-hash checks still
  apply). Added/deleted files that the existing gate cannot represent stay as
  report-only diff proposals with the reason.
- The disposable workspace and runner scratch (raw logs, config, denials) are
  deleted on finish, cancel, timeout and kill. The receipt records the real
  cleanup outcome.

## Android wiring through the existing bridge / Kotlin activity

- `PocketIsolatedRunnerContract.kt` — pure-JVM strict contract mirror
  (allowlisted argv, no shell/paths/traversal, ranges, network denied) plus
  isolation constants and capability report. Pinned off-device by the Kotlin
  `PocketIsolatedRunnerSeatTest` CI step.
- `PocketIsolatedRunnerService.kt` — the `isolatedProcess` service: validates
  the request again, extracts the snapshot ZIP into its own disposable dir,
  runs allowlisted Python through `android_isolated_entry.run_confined` (via
  Chaquopy if the isolated process can start it), blocks Node and anything it
  cannot genuinely host with the exact reason, deletes the dir, writes the
  scrubbed result to the result fd, and self-terminates.
- `PocketIsolatedRunnerClient.kt` — main-process client bind + parcel-fd
  transfer + timeout (`MSG_KILL` on timeout) + kill switch.
- `ChaquopyVoiceTransport.kt` installs the client at startup with
  `install_android_isolated_runner`; `android_bridge.py` exposes
  `install_android_isolated_runner`, `pocket_runner_isolation`,
  `pocket_runner_support`.
- `PocketRuntimeActivity` + `PocketRuntimeUiController` show visible
  running / paused / stopped runner state with the real isolation level, the
  kill switch (`pocket_stop_button` / `pocketStop`), stop-tests
  (`pocket_test_control`), reused thermal/battery pacing
  (`pocket_device_state` + `ThermalPacer`), and the run-tests gate
  (`pocket_approve_run` before `pocket_run_tests`).
- A running job is not paused mid-process: pause/stop checkpoint the persisted
  job state (`jobs.py`). Resume is a safe restart on a fresh disposable copy;
  the receipt/fingerprint checkpoint prevents duplicate test side effects in
  Jumi, and the real cloned workspace is never written regardless.

## Honest support matrix (discovered per project)

| Project type | Host / CI | Android isolated runner |
| --- | --- | --- |
| Python with unittest/pytest tests | runs in the isolated runner | runs only if the isolated process genuinely reports a Python runtime; otherwise BLOCKED `android_isolated_toolchain_unavailable:python_unittest` / `:python_pytest` |
| Node allowlisted `node --test` / `node <file>.js` | runs with Node permission model + `--test-isolation=none` + network guard when supported, else BLOCKED `runner_confinement_unavailable:node_*` | BLOCKED `android_isolated_toolchain_unavailable:node_test` (no Node runtime bundled) |
| Static web | BLOCKED `no_supported_tests:static_web` | BLOCKED `no_supported_tests:static_web` |
| Test-less Python/Node | BLOCKED `no_supported_tests:<lang>` | BLOCKED `no_supported_tests:<lang>` |
| Gradle / Docker / Windows / GPU / native binary / unknown / WASM | BLOCKED `unsupported_toolchain:<category>` | BLOCKED `unsupported_toolchain:<category>` |
| package.json test script with shell metacharacters | BLOCKED `unsupported_test_script:shell_metacharacters` | BLOCKED `unsupported_test_script:shell_metacharacters` |

Unsupported toolchains and unhosted Android toolchains are never executed and
never reported as a pass.

## Measurement (`measure.py`)

`measure_runner_boundary` adds, on the host that runs it:

- runner spawn overhead (copy + config + spawn) and run duration (median/min/
  max/p95 ms over iterations),
- contract schema correctness (`run_runner_contract_correctness`, fixed
  16-case accept/reject set),
- isolation correctness (fixed adversarial payload: absolute reads,
  `/proc/self/environ`, real-workspace read, absolute/traversal writes,
  symlink escape, network connect, subprocess spawn, ctypes escape, hang/timeout
  containment, main workspace unchanged, scratch cleanup, secret-free logs),
- per-task energy from child CPU time, labelled `estimate_only_unmeasured`
  unless a device battery meter supplied a measured delta.

`measure_test_job_duration` now also reports `isolation_level`,
`network_isolation`, `setup_seconds`, cleanup, proposed-diff count and denied
attempts. No superlative speed claim is made without measured data for that
phone/task; `find_banned_claims` guards the report.
