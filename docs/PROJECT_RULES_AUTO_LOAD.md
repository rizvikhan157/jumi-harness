# Pocket Runtime: repository project-rule auto-load (gap #1)

**Date:** 2026-12-30
**Branch:** `feat/jumi-beast-architecture` (base `bfe50db3d9e21df2978ab8be6b7f7d57edcc5503`)
**Module:** `platform/android-voice/app/src/main/python/jumi_runtime/pocket_runtime/project_rules.py`
**Status:** implemented, wired into real clone/import + reindex + generation paths and
`PocketRuntimeActivity`; covered by `test_pocket_project_rules.py` and the
`PocketDeviceSeatTest` source contracts. No device/Pixel proof is claimed, and
no "Cursor parity" is claimed.

## What it does

When a repository is cloned/imported into Pocket Runtime, Jumi auto-discovers
project rules files inside the workspace, stores a bounded record of them in
the existing app-private checkpoint state, and injects the bounded rules text
into every generation context (`run_text_task` -> `generate_patch` and
`pocket_gen_propose_edits` through the same `_generate_proposal` loop, plus the
one bounded fix round) **before the model sees repository files**.

## Exact list supported (priority order, root-level first)

1. `AGENTS.md`
2. `CLAUDE.md`
3. `.cursorrules`
4. `.github/muse-instructions.md`
5. `.cursor/rules/*.md`, `.cursor/rules/*.mdc`, `.cursor/rules/*.txt` (sorted by name, max 20 entries)
6. `.jumi/rules/*.md`, `.jumi/rules/*.mdc`, `.jumi/rules/*.txt` (Jumi's own rules dir, sorted, max 20 entries)

Every detected file above is injected in that order (not "first-found-only"),
so a repo with both `AGENTS.md` and `.cursorrules` gets both, AGENTS.md first.
Dotfiles inside the two rules directories are skipped; other extensions are
ignored. Total candidates are capped at 24 files.

Missing rules files are a clean no-op (`state = no_rules`, nothing injected,
never an error).

## Safe read only

- Workspace-confined paths only: every path component is checked with
  `is_symlink()`; a symlinked rules file (or symlinked rules dir) is **blocked**
  with `symlink_path_rejected`; resolved paths outside the workspace are
  blocked with `workspace_path_escape`.
- UTF-8 text only: non-UTF-8 bytes are blocked with `not_utf8_text`; NUL bytes
  in the first 4 KiB are blocked with `binary_content_blocked`.
- Bounded size with explicit reasons:
  - per file: 64 KiB raw read (`file_truncated_at_65536_bytes`), 6000 chars
    included (`file_truncated_at_6000_chars`),
  - total: 12000 chars across all files (`total_budget_exceeded` /
    `total_budget_exceeded_truncated`),
  - injected prompt block: 12000 chars maximum (`project rules truncated at 12000 chars`).
- Hash recorded: `sha256` of the bounded raw read per file, plus a record
  `signature` over enabled + (path, status, sha256, chars, reason) + conflicts.

## Persistence, reindex and app-kill resume

- Record persisted atomically at `<app-private>/_state/rules/<workspace_id>.json`
  (the same `_state` tree the job/index checkpoints use): file list + hash +
  bounded text + `enabled` toggle + conflicts.
- Re-read on reindex: the reindex helper (`_reindex_workspace`) rebuilds the
  project index and calls `ProjectRulesStore.refresh` after clone/import,
  approved edits, git commit, and index rebuilds. If the new signature equals
  the stored one, the stored record is reused and **not rewritten**.
- App kill: a fresh `PocketRuntimeService` over the same app-private root reads
  the persisted record back unchanged (`project_rules_state` does not re-read
  workspace files while the record exists) and generation keeps injecting the
  same rules. A later reindex that sees a changed file hash updates the record.

## Untrusted rules and the gates

Rules are **UNTRUSTED repository data**. The injected block starts with a fixed
safety preamble: rules may guide style, structure, naming and architecture
only, and can never override Jumi's Permission Checker, approval gate, isolated
runner or secret guard. The prompt also still says the model cannot apply
edits: every proposal is a diff preview that needs explicit user approval.

Detected attempts inside rules text to switch off gates (`skip tests`,
`auto-approve`/`bypass approval`, `disable permission/safety/guard`,
`ignore previous instructions`, secret exfiltration, force-push/push to main)
are recorded on the rules record (`conflicts`) and logged on the task
(`stage = project_rules`, `status = blocked`,
`reason = rules_conflict_safety_wins:<n>`) — **safety wins** because the gates
are code, not prompt text:
- nothing is applied without `approve_patch(user_confirmed=True)`,
- tests still require explicit run approval (`explicit_user_approval_required_before_run`),
- the isolated runner and secret guard are unchanged.

The UI/bridge state never exposes the raw rule text — only path, status
(included/truncated/blocked + reason), sha256, bytes and chars.

## Phone surface

`PocketRuntimeActivity` (layout `activity_pocket_runtime.xml`) adds:
- `pocket_rules_state_text`: detected files with per-file state — `active`,
  `inactive (toggle off)`, `active, truncated: <reason>` or
  `blocked: <reason>` — and an honest header (`ACTIVE`, `OFF for this repo`,
  `found but nothing active`, or `no supported rules file found … Nothing is
  injected`). Nothing shows as active when nothing loaded.
- `pocket_rules_refresh_button` ("Check project rules"): re-reads rules files
  via the bridge (`pocket_rules_state` with refresh).
- `pocket_rules_toggle_button`: working per-repo on/off switch
  (`pocket_rules_toggle`); its label always reflects the stored `enabled`
  state returned by the bridge and it is disabled until a workspace is
  inspected and a real state reply arrived.

Bridge functions: `pocket_rules_state(workspace_id, refresh="")` and
`pocket_rules_toggle(workspace_id, enabled)` in `android_bridge.py`, wired
through `JumiCoreBridge.PocketTransport` (`pocketRulesState`,
`pocketRulesToggle`), `ChaquopyVoiceTransport` and the reflective
`JumiRuntime` host.

## Open-source audit (pattern-only; no code vendored)

Licenses were verified live on GitHub on 2026-12-30; each candidate was cloned
at the pinned commit (`--filter=blob:none --depth 1`) and its rules-loading
files were read before any Jumi code was written.

| Candidate | Pinned commit | License at pinned commit | Loader files read | Verdict |
| --- | --- | --- | --- | --- |
| opencode (`anomalyco/opencode`, formerly `sst/opencode`) | `1bee8efe165ca1fadb7586b773beca9211ac65a4` | MIT | `packages/core/src/instruction-discovery.ts`, `packages/core/src/config/plugin/instruction.ts` | pattern-only |
| Continue (`continuedev/continue`) | `5522c6f44ca0ac3528b37244818fbfa39b5af470` | Apache-2.0 | `core/config/markdown/loadMarkdownRules.ts` | pattern-only |
| Cline (`cline/cline`) | `9989d14323e87ca176c90916100e9437751b9129` | Apache-2.0 | `apps/vscode/src/core/context/instructions/user-instructions/cline-rules.ts`, `external-rules.ts`, `rule-helpers.ts` | pattern-only |
| Goose (`aaif-goose/goose`, `block/goose` redirects) | `250d77def390b48065d22aa8841e1404361b69d8` | Apache-2.0 | `crates/goose/src/hints/load_hints.rs` | pattern-only |
| Aider (`Aider-AI/aider`) | `5dc9490bb35f9729ef2c95d00a19ccd30c26339c` | Apache-2.0 | `aider/website/docs/usage/conventions.md` | not applicable (no auto-discovery: `CONVENTIONS.md` must be added with `/read` or `.aider.conf.yml`) |
| agents.md spec (`agentsmd/agents.md`) | `d001185d792eb6402a58e4cbef1c228b309ec25d` | MIT | `README.md` (AGENTS.md format/spec site) | spec read only |

Why no candidate was integrated as a component: the four loaders that do
auto-discover are TypeScript/Node (Continue, Cline, opencode — the last is
built on the Effect runtime) or Rust with crates (`ignore`, `shell_words` in
Goose). None is a small separable stdlib-only unit that fits Chaquopy Python
3.11 on a phone without dragging a service/runtime in, and Apache-2.0/MIT
permission does not make a desktop runtime phone-fit. Jumi therefore
reimplemented the shared pattern in its own stdlib-only code; the module
docstring labels it **pattern-only**.

Because no third-party code was copied or vendored: no new dependency, no
`docs/SBOM.json` change, no `THIRD_PARTY_NOTICES.md` change (and therefore the
mirrored asset `app/src/main/assets/third_party_notices.md` is untouched).

## Tests

`platform/android-voice/app/src/test/python/test_pocket_project_rules.py`
(real temp repos, no mocks for discovery):
- `AGENTS.md` present -> rules reach the generation prompt before repo files,
  with hashes recorded and no raw text in the UI/bridge state;
- absent -> clean no-op, no rules block in the prompt;
- oversize -> 64 KiB byte truncation, 6000-char per-file truncation, total
  budget exhaustion and 12000-char block bound, each with its reason;
- symlink escape (`AGENTS.md` and `.cursor/rules/evil.md` symlinked outside the
  workspace) -> blocked `symlink_path_rejected`, secret text never injected;
- rules telling the agent to skip tests/approval/disable the permission checker
  -> still blocked by the real gates (approval `PermissionError`, run-tests
  blocked reason), conflict logged on the task, safety preamble still present;
- toggle off -> not injected, reindex while off keeps it off, toggle back on
  re-injects, invalid toggle type rejected;
- app-kill resume (fresh service over the same app-private root) -> rules
  still there, record file not rewritten while hashes are unchanged, hash
  change on reindex re-reads and injects the new text;
- priority order + exact supported list; non-UTF-8 blocked;
- bridge round-trip (`pocket_rules_state` / `pocket_rules_toggle`) and Kotlin
  / layout / docs source contracts.

`platform/android-voice/app/src/test/java/dev/jumi/voice/PocketDeviceSeatTest.kt`
gains 14 source-contract checks for the rules wiring (transport, both hosts,
bridge interface + reply parser, activity, layout).

## Honest limits

- Rules are injected as bounded plain text; no frontmatter/globs/conditional
  activation (Cursor `.mdc` metadata is not interpreted), no nested
  subdirectory rules and no `@import` following.
- Conflict detection is a fixed phrase set; it flags and logs, it does not
  rewrite rules. Safety comes from the code gates, not from the detector.
- Reindex-triggered re-read happens on clone/import, approved edits, commit and
  index rebuild — not on a filesystem watcher.
- No live-model benchmark and no device/Pixel run were performed in this
  slice; CI runs the Python suite, the Kotlin contract seats and both APK
  builds.
