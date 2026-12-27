# Pocket Runtime: on-phone Git clone (no laptop needed)

Scope of this change: the first Pocket Runtime item — real Git clone with
history inside the app's confined workspace, replacing the archive-snapshot-only
import as the default. Everything runs in-process through Chaquopy (pure Python
+ pure-JVM Kotlin helper); there is no native `git` binary and no shell.

## What was implemented

1. **Real Git clone (JGit-style, pure Python)** — `pocket_runtime/gitengine.py`
   - Smart-HTTP protocol v0 (`/info/refs?service=git-upload-pack`, pkt-lines,
     `upload-pack` request with `side-band-64k`, `ofs-delta`, `deepen N`).
   - Packfile parsing with OFS_DELTA and REF_DELTA resolution, trailing SHA-1
     verification, object/size caps, thin-pack and corrupt-object rejection.
   - Writes a real `.git` directory (loose objects, refs, HEAD, sanitized
     `config`, `shallow`, v2 index) and a checked-out worktree.
   - History (`git_log`), branches (`git_branches`), status (`git_status`),
     diff (`git_diff`) are read from the real object store.
   - Public clone works directly; private clone requires a credential handle
     resolved only through the shipped Keystore-backed custody
     (`resolve_custody_credential`). The token is an opaque `GitCredential`
     (redacted repr/str), sent only as an `Authorization` header, and never
     written to `.git/config`, job state, or the egress ledger.
   - Shallow (`depth`) and full clones; branch selection; cancel + cleanup;
     staging directory is atomic-renamed into the workspace and removed on
     failure/cancel; any partial or bad clone fails closed.
   - Archive snapshot transport is kept only as a labelled fallback
     (`source_mode = "archive_snapshot_fallback"`) when the Git transport
     cannot proceed (e.g. not a smart-HTTP repo). Bad packs/cancel/auth never
     fall back.

2. **No-model fast path** — `pocket_runtime/fastpath.py`
   - `status`, `log`, `files`, `read`, `search`, `diff`, `clone state`,
     `branches`, `index`, `egress` are parsed and executed by ordinary code
     with `model_calls = 0`. Unknown requests escalate (if a model hook is
     provided) or return `handled = false`.

3. **Project index/catalog** — `pocket_runtime/index.py`
   - Counts files, languages (by extension), entry points (`index.html`,
     `main.py`, `main.go`, `package.json` main/start, Android manifest, ...),
     and per-file symbols. Persisted per workspace outside the worktree;
     rebuilt after a clone and after an approved edit.

4. **Fixed strict tool-call schema** — `pocket_runtime/tool_schema.py`
   - Every tool call is `{tool, arguments}`; unknown tools, unknown arguments,
     missing fields, wrong types (a bool is not an integer), out-of-range,
     pattern/enum mismatches and extra call fields are rejected before any
     handler runs. Correctness counters (attempts/accepted/rejected/executed)
     feed the measurement harness.

5. **Internet OFF by default + egress ledger** — `pocket_runtime/egress.py`
   - No clone job or wrapped transport opens a socket without an explicit,
     user-confirmed, scoped grant. Every attempt (allowed or denied) is
     appended to a JSONL ledger: destination, port, purpose, workspace, bytes
     out/in, timestamp, allowed/reason. Credentials never enter the ledger.
   - Cloned workspace runs keep the existing `JUMI_POCKET_NETWORK=DENIED`
     sandbox contract; `grant_network_access` is the explicit opt-in path.

6. **Pause / resume / stop / take-control + app-kill resume** —
   `pocket_runtime/jobs.py`, clone job in `service.py`
   - Clone is a checkpointed job (`request_refs → fetch_pack →
     checkout_worktree → publish_workspace`) persisted atomically under the
     app-private root. Completed steps are never re-run (resume after a
     simulated kill makes no second network request and creates exactly one
     workspace). Control state is re-read from disk before each step.

7. **Thermal + charge aware pacing** — `pocket_runtime/pacing.py`,
   `pocketruntime/DeviceThermalProbe.kt`
   - Uses Android thermal status constants and battery/charging state:
     emergency/shutdown → stop, critical → pause, severe → throttle (2s),
     moderate → throttle (0.5s) unless charging, low battery (≤10%, not
     charging) → pause, ≤20% → throttle (1s). Decision text is shown in the
     UI and recorded on the job; no silent grinding.

8. **Measurement harness + results** — `pocket_runtime/measure.py`,
   `tools/pocket-bench/run_bench.py`, `docs/pocket_bench_results.json`
   - Harness for first-response time, tool-call correctness rate and
     charge/energy per completed task. Energy is `estimate_only_unmeasured`
     unless a device battery meter supplies readings.

## Measured on the development host (not a phone)

From `docs/pocket_bench_results.json`
(Linux x86_64, Python 3.13.17, 11-file fixture clone, 25 iterations):

- First-response median (no-model fast path through the strict executor):
  `read_file 0.06 ms`, `index_search 0.06 ms`, `git_log 0.26 ms`,
  `git_status 0.27 ms`, `git_diff 0.34 ms`, `list_files 0.53 ms`,
  `search_files 0.62 ms`, text `status` command 0.27 ms; overall median
  0.27 ms. Model calls: 0.
- Tool-call correctness: 19 / 19 deterministic accept/reject cases (rate 1.0).
- Energy per task: estimate only (CPU time 0.0022 s per bundle × 2.5 W
  nominal = 0.0015 mWh per bundle). Not a battery measurement.

These are single-host numbers. No cross-device comparison is claimed, and no
phone-level speed or battery claim is made from them.

## Not claimed in this change

- On-phone code generation and a background test runner (covered by
  `docs/POCKET_GENERATION_TESTS.md`).
- The isolated runner for untrusted cloned repo code: covered by
  `docs/ISOLATED_RUNNER.md` (Android routes through an `isolatedProcess`
  service and blocks toolchains it cannot genuinely host with the exact reason).
- Device-verified thermal readings: the Kotlin mapping is unit-tested
  off-device; on-device behaviour requires a real phone.
