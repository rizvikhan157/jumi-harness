# Jumi Codes: #3 Build Intelligence proof + #8 Mobile Performance

Branch: `feat/jumi-beast-architecture` only. `main` (`68d56d20962467dc0152f1cf195517dfecd04fec`)
was not touched. `#1`, `#2`, `#4`, `#5`, `#6`, `#7` were not redone or refactored;
`#8` extends their seams (thermal pacing, `#7` recovery journal, `#3` timeouts,
`#1` index caps, `#5` IDE cap).

No benchmark, speed, device or parity claim is made anywhere in this change.

Commits on `feat/jumi-beast-architecture`:

| # | Commit | What |
| --- | --- | --- |
| 1 | `23032b1b69785f95bb61d654352f2ec36fbf3e5c` | `test(codes): add manual workflow_dispatch proof job for #3 build intelligence` (proof job + proof script) |
| 2 | (this change) | `feat(codes): #8 mobile performance budget + #3 host proof records and report` |

Parent of commit 1: `415067a701b43f00f0b25ed2809ec42fee562bd0` (its parent
`7ec47fc329de530f18858d59b681e5cbc03f858c`; CI run `53294068831` was green 6/6).

---

## Job A — #3 Build Intelligence: the missing proof is closed (host proof)

The gap was: no real Gradle task had ever been executed through
`build_intel.run_task` on a full toolchain. That gap is now closed with four
real runs on a host with JDK 17 + Gradle 8.7 + Android SDK 34 matching the
wrapper/AGP pairing:

- JDK: Temurin `17.0.21.1+2`
- Gradle: `8.7` (the wrapper properties version)
- Android SDK: `platforms;android-34`, `build-tools;34.0.0`, `cmake;3.22.1`,
  `ndk;27.0.12077973` (same package set as the CI APK jobs)
- Build inputs: `scripts/fetch_deps.sh` run inside the disposable copy — every
  asset verified against `ASSET_SHA256SUMS.txt` (sherpa-onnx AAR, Bangla ASR
  models, KWS model, keywords)

### How the proof was run

- Script: `platform/android-voice/scripts/build_intel_proof.py` (manual,
  workflow-dispatch-only; not in push CI and not in the Python test suite).
- Disposable copy: `git archive 23032b1 | tar -x -C <tmp>/repo` (no `.git`),
  dependencies fetched only in that copy. The proof never built in the
  checkout; the checkout tree stayed clean.
- Jumi's own path: `PocketRuntimeService.submit_local_snapshot(repo)` →
  `PocketRuntimeService.run_build_task(workspace_id, task, user_confirmed=True)`
  → `build_intel.run_task(...)` → structured record saved under
  `_state/builds/<run_id>.json`.
- Proof commit: `23032b1b69785f95bb61d654352f2ec36fbf3e5c`. `build_intel.py` is
  unchanged between the base `415067a7` and the final HEAD (commit 2 touches
  only `perf_budget` / service guards / index caps / Kotlin memory signals /
  docs / tests).
- Exported evidence (full stored records, including the bounded log tail):
  `docs/proof/build-intel/01_debug_apk.record.json`,
  `02_lite_apk.record.json`, `03_broken_compile.record.json`,
  `04_toolchain_missing.record.json`; compact summaries `01..04_*.json`,
  `summary.json`, and `proof-run.log`.

### Proof records

| Record | run_id | task | exit | duration | status | failure class | diagnostics |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `01_debug_apk` | `01517eabbfe7` | `gradle_app_assemble_debug` (`gradle :app:assembleDebug --no-daemon --stacktrace`) | `0` | 284.628 s | `passed` | — | 25 compiler warnings mapped to `file:line`, all `in_workspace` + `in_index` |
| `02_lite_apk` | `38e220d6f155` | `gradle_app_assemble_debug_jumilite` (`gradle :app:assembleDebug -PjumiLite=true --no-daemon --stacktrace`) | `0` | 20.531 s | `passed` | — | 0 |
| `03_broken_compile` | `069f19f5735a` | `gradle_app_assemble_debug` (disposable snapshot, deliberate error) | `1` | 23.781 s | `failed` | `build_failure` | 1 |
| `04_toolchain_missing` | `aadb7abd1425` | `gradle_app_assemble_debug` (empty toolchain env) | `null` | 0.0 s | `not_run` | `toolchain_missing` | 0 |

Details:

- Run 1/2: `cwd = platform/android-voice`, one step each, `timed_out = false`,
  bounded log tail (`log_bytes = 24094`, `log_truncated = false` for run 1).
  Run 1 diagnostics show the file:line + `#1` index cross-check working even
  on a passing build (e.g. `AndroidReachSessionHost.kt:24` unused parameter,
  `in_index = true`).
- Run 3: the deliberate compile error was injected into the **disposable
  snapshot** (never committed):
  `platform/android-voice/app/src/main/java/dev/jumi/voice/BanglishNormalizer.kt`
  line **275**: `fun jumiBuildIntelProofProbe(): Int = "deliberate-proof-error"`.
  The record shows `failed_gradle_task = :app:compileDebugKotlin` and the
  diagnostic:
  `BanglishNormalizer.kt:275:39 Type mismatch: inferred type is String but Int was expected`,
  with `in_workspace = true`, `in_index = true` (index rebuilt after the
  mutation). The snapshot lived under the disposable state directory and was
  discarded with it.
- Run 4: with an empty toolchain environment the same task returns
  `status = not_run`, `failure_class = toolchain_missing`,
  `missing_tools = ["java", "gradle", "android_sdk"]`, `exit_code = null` —
  never `passed` (the existing unit tests for this keep passing).
- Disposable copy cleanup: the proof run used `<tmp>/proof/{copy,state}`; the
  checkout's `git status` never listed any proof artefact.

### Route B (manual workflow job)

`android-build.yml` gained a `build-intel-proof` job that runs the same proof
through `run_task` on a disposable copy (`git archive HEAD` into
`$RUNNER_TEMP`) and uploads the records. It is gated on
`github.event_name == 'workflow_dispatch' && inputs.run_build_intel_proof == true`
so it never runs on push or pull_request. This sandbox's GitHub token cannot
create `workflow_dispatch` events (`HTTP 403: Resource not accessible by
integration`), so the job could not be triggered from here; the records above
come from Route A. The job stays in place for the repository owner to re-run
manually.

### #3 narrow fixes

None were required: `build_intel.run_task` produced correct records for all
four runs on the first attempt. No allowlist, timeout or confirmation rule was
loosened.

### Honest boundary (#3)

- **Proven (host proof, code-side):** the four records above exist for real
  Gradle tasks executed through `build_intel.run_task`.
- Not claimed: anything about phone performance here, and nothing about
  running Gradle on a phone.

---

## Job B — #8 Mobile Performance (code-side, simulated pressure)

All code-side; no real-phone measurement has been made yet. The exact later
phone run is `docs/MOBILE_PERF_PHONE_TEST.md`.

### One seam, extending seated pieces

| Piece | Change |
| --- | --- |
| `pocket_runtime/perf_budget.py` (new) | `PressureSignals` (per-signal `unknown`, never `0`), `PressureProvider` / `CallablePressureProvider`, `PerfBudget.evaluate() -> BudgetPlan` (profile, exact pause reason, delay, caps, reasons, signals), named constants, `PerfRecordStore` (bounded, `_state/perf/<id>.json`), `new_perf_record` |
| `pocket_runtime/pacing.py` | `DeviceState` gains `memory_low` / `memory_avail_ratio` (optional, default unknown); `parse_device_state_payload()` accepts memory args (`memory_low`, `memory_avail_ratio` or `memory_avail_bytes`/`memory_total_bytes`); `ThermalPacer.decide()` is unchanged |
| `pocket_runtime/service.py` | `perf_status()`, `perf_plan()`, `current_pressure_signals()`, `_perf_begin/_perf_end/_perf_record`, `_journal_perf_pause`, `_consume_confirmed_perf_resume`; guards in `run_build_task`, `retry_failed_build`, `run_tests`, `reindex_workspace` (new explicit heavy index entry); budget caps in `_reindex_workspace`, `search_index`, `search_code`; `recovery_resume()` handles `perf_paused` checkpoints; `set_device_state(..., memory_low=, memory_avail_ratio=)`; tools `pocket_perf_status`, `pocket_reindex` |
| `pocket_runtime/index.py` | `build_index(..., limits=)` / `build_and_save(..., limits=)`: caps files, symbols per file, references; result carries `budget_profile`, `budget_caps_reduced`, `budget_truncated`, `budget_caps`; `search_index(..., max_limit=, budget_profile=, caps_reduced=)` reports `effective_limit`, `budget_capped`, `truncated_by_budget` |
| `pocket_runtime/tool_schema.py` | `pocket_perf_status` (no args) and `pocket_reindex` (`workspace_id`) |
| `jumi_runtime/android_bridge.py` | `pocket_device_state(..., memory_low=None, memory_avail_ratio=None)` forwards memory to `set_device_state` |
| Kotlin host provider | `DeviceThermalProbe.PacingInput` + `stateJson` carry `memory_low` / `memory_avail_ratio` (`null` when unknown, never 0); `PocketRuntimeActivity.readDevicePacingInput()` reads `ActivityManager.MemoryInfo` (`lowMemory`, `availMem/totalMem`) and returns null per-signal when unavailable (try/catch, never crashes); `PocketTransport.pocketDeviceState` / `JumiRuntime` / `ChaquopyVoiceTransport` forward the memory args (default `null` keeps existing call sites) |

### Profiles (worst rule wins)

| Profile | When | Caps | Heavy work |
| --- | --- | --- | --- |
| `normal` | thermal 0/1 (or moderate while charging), battery healthy, memory known and fine | standard | serialized, no delay |
| `conservative` | any signal unknown (`thermal`/`battery`/`memory`), or a broken provider | standard | serialized + paced delay; never "full speed" |
| `throttled` | thermal severe, moderate unplugged, battery saver (≤ 20% unplugged), memory constrained (avail ≤ 20%) | reduced (table below) | serialized, delay from the seated pacer |
| `paused` | thermal critical/emergency, battery low (≤ 10% unplugged), `lowMemory`, memory critical (avail ≤ 8%) | reduced | background heavy work is deferred with the exact reason + a `recovery.py` checkpoint |

### Caps table (STANDARD is exactly the seated defaults)

| Cap | `normal` / `conservative` | `throttled` / `paused` |
| --- | --- | --- |
| `index_max_files` | 5000 (`index.MAX_FILES`) | 1200 |
| `index_max_symbols_per_file` | 200 (`index.MAX_SYMBOLS_PER_FILE`) | 80 |
| `index_max_references` | 4000 (`index.MAX_REFERENCES`) | 800 |
| `search_index_limit` | 200 | 60 |
| `search_code_page` | 100 | 25 |
| `ide_save_bytes` (light local tool) | 512 KiB (`ide.EDITOR_MAX_BYTES`) | unchanged 512 KiB |

Truncation is always flagged: index results carry `budget_profile`,
`budget_caps_reduced`, `budget_truncated`, `budget_caps`; search results carry
`effective_limit`, `budget_capped`, `truncated_by_budget`, `budget_profile`.
Light local tools (`list_files`, `read_file`, `search_files`, the `#Q2`
no-model fast path `files <workspace_id>`, the `#5` IDE save gate) do not
consult the pause state and keep their caps.

### Pause / resume rules

- Heavy entry points (`run_build_task`, `retry_failed_build`, `run_tests`,
  explicit `reindex_workspace`) evaluate the budget first:
  - `paused` → background work is deferred with the exact reason; a
    `perf_paused` journal task is written (`recovery.write_task`, phase
    `pre_test`, detail: kind/task/reason/profile/signals/caps/
    `resume_confirmed=false`). Build records get `status = paused`,
    `paused_reason`, `recovery_task_id`; test runs create a real paused job
    (`job_state = paused`, `pause_reason` = the exact reason, nothing executed).
  - heavy slot busy → `status = deferred`, `reason = heavy_busy` (non-blocking
    acquire, so the caller returns immediately instead of blocking the UI
    path).
  - `resumed_by_user` is only set when a `recovery_resume(task_id,
    user_confirmed=True)` on a `perf_paused` journal task returned
    `status = confirmed_resume`; that confirmation is consumed by exactly one
    rerun. Without confirmation `recovery_resume` still raises
    `PermissionError`, and pressure that clears on its own lets the next
    attempt proceed with `resumed_by_user = false`.
- A task already running is never killed: the guard sits at entry only and
  the seated `_pacing_gate` between job steps is unchanged.
- Heavy work stays off the UI thread (existing executor / job runner); Python
  index caps and search page caps bound every result; the new heavy lock is
  never taken blocking on the explicit heavy paths.

### Structured perf records

One record per heavy task under `_state/perf/<record_id>.json`
(`PerfRecordStore`, bounded to 200 records, oldest pruned):

`record_id`, `workspace_id`, `kind`, `task`, `created_ts`, `profile`, `caps`,
`caps_reduced`, `reasons`, `signals_before`, `signals_after` (per-signal
`unknown` when missing — never 0), `duration_seconds`, `outcome`
(`passed`/`failed`/`completed`/`paused`/`deferred`), `pause_reason`,
`pause_resume_events` (`pause`/`resume` with the recovery task id),
`resumed_by_user`, `detail`.

### Status readout

`perf_status()` (tool `pocket_perf_status`) returns: `profile`, `pressure`
(`known` / `unknown`), `pause_reason`, `delay_seconds`, `active_caps`,
`caps_reduced`, `truncated_by_budget`, `reasons`, `signals` (each signal or
`unknown`), `paused_tasks` (task id / kind / task / reason /
`resume_confirmed`), `active_heavy`, `last_record`, `record_count` and an
honesty line (`"No diagnostics recorded"` when no record exists yet, otherwise
"Only recorded signals are reported; unknown means the signal was unavailable.").

### Tests

New file `platform/android-voice/app/src/test/python/test_codes_mobile_perf_acceptance.py`
— **21 tests** (simulated pressure, fake providers, off-device):

- `test_normal_profile_keeps_full_caps`
- `test_pressure_maps_to_profile` (8 parametrized cases: critical/emergency
  thermal, low battery, severe thermal, battery saver, constrained memory,
  `lowMemory`, critical memory)
- `test_unknown_signals_are_conservative_never_zero_and_never_crash`
- `test_provider_accepts_android_memory_bytes`
- `test_hot_phone_pauses_heavy_work_with_exact_reason_and_journal`
- `test_low_battery_pause_then_confirmed_resume_runs_once`
- `test_pause_resumes_when_pressure_clears`
- `test_memory_pressure_shrinks_index_and_search_caps_and_flags_truncation`
- `test_unknown_signals_conservative_profile_and_honest_status`
- `test_broken_device_state_provider_falls_back_to_conservative`
- `test_heavy_jobs_are_serialized_and_second_one_is_deferred`
- `test_light_local_tools_unaffected_while_paused`
- `test_perf_record_store_is_bounded`
- `test_tool_surface_exposes_perf_status_and_reindex`

Kotlin: `PocketDeviceSeatTest.kt` gained 4 checks (memory in `stateJson`,
unknown memory stays `null`, activity reads `ActivityManager.MemoryInfo`,
transport forwards memory) — the seat test passes **86/86** locally
(kotlinc-jvm 1.9.24, JDK 17). The Android Kotlin compile with all five edited
Kotlin files was checked locally on the disposable copy (Gradle 8.7 +
Android SDK 34): `:app:compileDebugKotlin` BUILD SUCCESSFUL.

Regression coverage kept green in the same run: `#5` IDE save gate
(`test_pocket_phone_ide.py`), `#6` git flow (`test_pocket_onphone_git.py`),
`#7` recovery (`test_pocket_recovery.py`), `#2` patch gate
(`test_codes_multifile_acceptance.py`), `#4` loop caps
(`test_codes_loop_acceptance.py`), `#3` build intelligence
(`test_codes_build_intelligence_acceptance.py`).

### Test totals

- Full Python suite (same discovered file list as CI's "Python runtime tests"
  step): **2218 passed**, 2 warnings, 51.7 s (was 2197 before this change;
  +21 new tests).
- One environment-only note: `test_beast.py::test_bridge_storage_failure_falls_back_honestly`
  expects `/nonexistent-dir-xyz/mem.db` to be unwritable; this sandbox runs
  with a writable `/`, so the test's first run creates that path and a second
  run in the same sandbox would find it. It passes on a clean root (as in CI,
  where `/` is not writable); no code was changed for it.

### Honest boundary (#8)

- **Proven code-side:** the pacing seam, caps, pause/journal/resume rules,
  perf records and status readout are implemented and the simulated-pressure
  tests above are green (+ full Python suite + Kotlin seat test).
- **Still pending:** real-phone measurement (device/Android version, small +
  medium repo workload, duration, battery drop, thermal state, memory, UI
  responsiveness, logs/screenshots). See `docs/MOBILE_PERF_PHONE_TEST.md`.
  No phone-performance claim, no ms/% improvement number, no benchmark.
