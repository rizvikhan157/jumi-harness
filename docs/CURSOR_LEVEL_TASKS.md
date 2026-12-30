# Cursor-level pocket code jobs (30 Dec 2026)

Target: Cursor-level phone coding agent. This is a target only - no benchmark,
phone proof, device-verified, fastest or Cursor-parity claim is made. No live
model weights or real API key were used; all provider/CI/runner calls in tests
are injected mocks, and the live slots fail closed when absent.

Base HEAD `0f06100da458b32aed040d788b58e2b297d26261` on
`feat/jumi-beast-architecture`; `main`
`68d56d20962467dc0152f1cf195517dfecd04fec` untouched. Four new Jumi-original
modules under `platform/android-voice/app/src/main/python/jumi_runtime/`
(no new dependency; THIRD_PARTY_NOTICES and SBOM unchanged).

## Task 1 - capability-aware model routing

`pocket_runtime/capability_routing.py`

- `estimate_demand(DemandSignals)` estimates scope/file count, context size,
  ambiguity, tested capability and token/time budget; easy/normal stays local
  (never over-escalates), clearly over-sized/hard-core is flagged with reason
  codes `scope_too_large` / `capability_limit` / `low_confidence` /
  `budget_exceeded`.
- Settings (`RoutingSettingsStore`, atomic JSON, default `ask_before_api`):
  `local_only` / `ask_before_api` (default) / `auto_with_key` with own-key
  cost, token and time caps (`api_cost_cap_usd`, `api_token_cap`,
  `api_time_cap_s`). Only a custody `key_handle` reference is stored - never
  a raw key.
- `decide_route` + `route_and_attempt`: normal -> local; hard-but-not-obvious
  -> bounded local best effort, `self_check` (tool schema valid, diff scope
  within demand, confidence, tests/postconditions), then the honest API
  prompt `"amar limit e demand puron hocche na, API use korle better result
  somvab."` when the demand is not met; obvious-big jobs recommend the API up
  front while still allowing a bounded local plan view; no-key / cap hit /
  local slot missing fail closed (`api_key_missing`, `budget_exceeded`,
  `capability_limit`). Silent cloud calls do not exist.
- `prepare_api_payload` builds the redacted preview: `.env*` files are
  blocked, tokens/password fields are `[REDACTED]`; the transient key only
  lives in the request Authorization header, never returned/stored/logged.
- `LocalJumi2Slot` (local provider seam, honest `jumi2_slot_not_loaded`) and
  `OpenAiCompatibleAdapter` (model-independent OpenAI-compatible chat
  adapter, injectable transport, no transport = fail closed) are the provider
  interfaces.
- An API (or local) candidate is never applied directly: `apply_allowed` is
  true only when `self_check` passed AND the existing verify gate (plan
  preview -> permission -> diff/hunk approve -> isolated test ->
  postcondition) returns true; a failing test or weak patch stops before
  apply (`stopped_before_apply`).

## Task 2 - dynamic preview + dependency

`pocket_runtime/dynamic_preview.py`

- Static preview stays as seated; `DynamicPreviewService` adds sandboxed JS
  web preview: lockfile-only install plan (`package-lock.json`/`yarn.lock`/
  `pnpm-lock.yaml`, always `--ignore-scripts`, no lockfile = fail closed
  `lockfile_required`), executed in a disposable copy of only the manifest +
  lockfile inside an app-private temp root.
- Default-deny egress: the allowlisted host (`registry.npmjs.org`) needs an
  explicit `egress.EgressPolicy.grant` (+ ledger `record_transfer`); without
  user confirmation the result is `egress_denied` and nothing is fetched.
- Child environment is a small allowlist (`PATH`, `HOME`, cache, registry);
  parent secret env vars are never passed (`secret_env_passed: false`), and
  `.env*` is never copied into the disposable copy.
- Storage/time caps (`storage_cap_exceeded`, `time_cap_exceeded`,
  `install_timeout`) and temp cleanup on every path (success until `stop()`,
  all failures immediately via `finally`); missing runner/preview driver fail
  closed honestly, never a fake running preview. Phone Gradle/Android builds
  are explicitly not claimed here.

## Task 3 - user-repo CI hookup

`pocket_runtime/ci_hookup.py`

- `GitHubActionsClient` (pinned repo, `api.github.com`, transient token from a
  custody `token_provider`, redirects refused): `trigger`, `status`, `logs`
  (bounded + scrubbed), `cancel`, `artifacts` (summary/links only,
  `auto_install: false`). Honest `workflow_missing`, `permission_denied`,
  `token_missing`, `run_missing`; `success` only when the API says
  `completed` + `success` - never fake green.
- `CiWatchService` persists watch state (no token, no log bodies) with
  bounded exponential backoff poll (base 30 s, cap 10 min), `resume()` for
  app-restart background resume and a completion notification record
  (`auto_install: false`).

## Task 4 - editor depth: rename/refactor

`pocket_runtime/refactor.py`

- `RefactorService.plan_rename` reuses the seated workspace index
  (`build_index` + `find_references`) and diff/hunk engine
  (`build_unified_diff`/`parse_hunks`/`public_hunks`) to produce a whole-repo
  rename preview with per-file/per-hunk cards and an affected-test list.
- Nothing is written while planning; applying needs explicit per-file/hunk
  approval + `user_confirmed`; stale base hash fails closed with zero writes.
- Ambiguous definitions, dynamic/reflective/quoted references and non-code
  config mentions stop with `needs_confirmation` (`ambiguous_reference` /
  `dynamic_reference`) instead of blind replace.
- Snapshots go through the seated `UndoStore` before any write; `undo_rename`
  restores the exact preimage (one-tap undo reuse).

## Open-source audit (this task)

| Component | Verdict |
| --- | --- |
| Seated Jumi-original pocket modules (`index.py`, `hunks.py`, `undo.py`, `egress.py`, `sandbox.py`, `secretfree.py`, `notify.py`) | reused as-is by import; no fork or copy |
| New external components fetched/adapted | none |
| Rejected / blocked | none; live model weights + API key are not present in this environment, so live providers stay fail-closed and tests use mocks |
| Web Design Reviewer (bundled skill) | remains deferred as-is; phone-fit visual proof absent, no fake check |

## Tests

`app/src/test/python/test_cursor_level_tasks.py` (24 tests) covers the four
required fixture families; the full Python suite, Kotlin seats, relay tests,
TinyASR native job and both APKs run in CI at the exact pushed HEAD.
