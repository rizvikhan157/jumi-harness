# Pocket Runtime: hunk swipe review (gap #2) + one-tap undo (gap #3)

**Date:** 2026-12-30
**Branch:** `feat/jumi-beast-architecture` (base `9739572370b2b3875a2be64fdb25bca599d4dc42`)
**Modules:** `jumi_runtime/pocket_runtime/hunks.py` (new),
`jumi_runtime/pocket_runtime/undo.py` (new), wired into the existing
`service.py` patch/apply/reindex paths and `PocketRuntimeActivity`.
**Status:** implemented, pattern-only, covered by
`test_pocket_hunk_review_undo.py` and `PocketHunkUndoSeatTest.kt`. No
device/Pixel proof and no "Cursor parity" is claimed.

## Open-source audit (live on GitHub, 2026-12-30)

Both gaps were audited against maintained MIT/Apache-2.0 candidates before
any code was written. Licenses were read at the exact pinned commit below;
the real source files were read before judging phone-fit. **No code was
vendored, copied or linked; no dependency changed** (SBOM and
THIRD_PARTY_NOTICES untouched). Every new module is labelled **pattern-only**
in code.

| Source | Canonical repo | Pinned commit | License at pinned SHA | Verdict | Phone-fit / separable component? |
| --- | --- | --- | --- | --- | --- |
| java-diff-utils | https://github.com/java-diff-utils/java-diff-utils | `e43aae6da9740942659da9baa4813228b93ef228` | Apache-2.0 (`LICENSE` blob `261eeb9e…`) | rejected for gap #2 | No — JVM library (`com.github.difflib.patch.Patch.applyTo/restore` on `List<T>`). The engine that must validate and write files is CPython (Chaquopy); using it would mean implementing the apply in Kotlin and splitting the write path into a second, parallel apply. Rejected with reason. |
| python-unidiff | https://github.com/matiasb/python-unidiff | `926d4ce81da020b19e985796fce389cb278f16a1` | MIT (`LICENSE` blob `5502b3da…`) | rejected for gap #2 | Parsing only: `unidiff/patch.py` (716 lines) has `PatchSet`/`PatchedFile`/`Hunk` and **no apply/reverse** (`grep apply` empty). Integrating it would add a Chaquopy pip dependency + CI pin + SBOM/notice change for the parsing half only, while difflib already emits the diff in a fixed format. Not the smallest fit. |
| python-patch | https://github.com/techtonik/python-patch | `249e2af7f372d4b6e6621902e6d3c2a2dfbe5e5d` | **no LICENSE file** (`license: null` on the repo API; root listing has no license) | rejected | No-license project — rejected with reason regardless of fit. |
| AndroidX `ItemTouchHelper` | https://github.com/androidx/androidx (`recyclerview/recyclerview/.../widget/ItemTouchHelper.java`) | `d82fedba27bed3808b14d30a6ac59ae37b6949bb` (file blob `bf40e57c…`) | Apache-2.0 (`LICENSE.txt` blob `e454a525…`) | rejected for gap #2 swipe | No — 109 KB class bound to `RecyclerView.OnItemTouchListener`, `androidx.recyclerview.R`, `androidx.core.view.ViewCompat` and `android.animation.*`. The change list is a plain `LinearLayout` inside a `ScrollView`; integrating it would add the `androidx.recyclerview` dependency, rewrite the list as a `RecyclerView`, and cannot be compiled by the off-device kotlinc seat tests. Not separable. |

**Decision:** pattern-only Jumi implementations in stdlib Python and plain
Android views, labelled pattern-only here and in the code headers. The swipe
pattern used is the platform `MotionEvent` drag (raw X/Y delta, horizontal
dominance, `ViewConfiguration.scaledTouchSlop * 4` threshold) — original
code, not copied from `ItemTouchHelper`.

## Gap #2 — hunk swipe review

- `hunks.py` (stdlib only): `build_unified_diff` formats a single-file
  unified diff with git-style `\ No newline at end of file` markers (fixing
  `difflib.unified_diff`'s ambiguous `-old+new` output when a changed final
  line lacks a newline); `parse_hunks` turns it into exact, ordered,
  non-overlapping `Hunk` records (rejects malformed headers, count
  mismatches, truncation, out-of-order and **overlapping hunks**);
  `apply_hunks` rebuilds a file from exact base lines, applying only the
  accepted hunk indexes, and fails closed on context drift.
- Each patch file stores its hunk cards (`index`, `header`, `old/new`
  ranges, `+added/-removed`, `hunk_sha256`, scrubbed display `text`) and a
  `hunk_digest`. Cards are parsed from the unscrubbed diff at proposal time;
  the display text is scrubbed/bounded for the phone screen.
- Selections live in the existing patch checkpoint record
  (`_state/patches/<patch_id>.json`, key `hunk_selection`) so they survive
  an app kill; a fresh `PocketRuntimeService` reads the same state back.
- Selecting is never applying. `approve_hunks(workspace_id, patch_id,
  approval_digest, user_confirmed=True)` is the separate final step:
  - requires explicit confirmation in code (`explicit_hunk_approval_required`);
  - rejects stale before any write when the diff digest, branch/HEAD, any
    file's base hash, the stored replacement or the recomputed hunk digest
    disagree (marks the patch `stale`);
  - `approval_digest` binds the exact accepted-hunk set + `diff_sha256` +
    every file's base/new hash + branch/HEAD + patch/workspace; a mismatched
    digest marks the patch `stale` (`approval_digest_mismatch`), zero writes;
  - accept-none (`no_hunks_accepted`) writes nothing and leaves the patch
    previewed;
  - all files are validated first, then the accepted-hunk result of each
    touched file goes through the existing `apply_edits` atomic path (staged
    temp files, all-or-none swap with rollback, one reindex, scans refreshed);
  - per-file postcondition: digest/content/index match; skipped files must
    be unchanged; failure marks `applied_unverified`.
- UI (`PocketRuntimeActivity`): one card per hunk with file name, hunk
  header, `+/-` counts, state label, collapsed by default; tap the title
  expands the diff text. Swipe right = accept, swipe left = reject, **and**
  visible `Accept hunk` / `Reject hunk` buttons on every card, plus per-file
  `Accept all` / `Reject all`. Counts are shown (`N accepted · N rejected ·
  N pending`). The Apply button label names the accepted-hunk count and is
  disabled until a real proposal with ≥1 accepted hunk exists. Ticking the
  approval box captures the current digest; any selection change unticks it.
  A patch record with no hunk cards falls back to the existing file-level
  `approve_patch` path (still explicit approval, still undo-snapshotted).

## Gap #3 — one-tap undo

- `undo.py` persists per-workspace history at `_state/undo/<workspace>.json`
  (bounded: 40 entries, 512 KiB per preimage, 4 MiB per snapshot), newest
  first, preimage content included in the checkpoint only (never in the UI
  payload).
- `apply_edits` (used by the hunk path, the file-level `approve_patch` path
  and `apply_edit`) snapshots every touched file's preimage + post hash +
  branch/HEAD **before** any write; a snapshot failure aborts with no write.
  The entry is `pending` until the swap succeeds, then `applied` (an aborted
  apply marks it `aborted` and hides it).
- `undo_history(workspace_id)` returns task label, timestamps, files with
  action (`restore`/`remove`), base branch/HEAD and status
  (`pending`/`applied`/`undone`), latest first.
- `undo_apply(workspace_id, undo_id, user_confirmed=True)`:
  - `explicit_undo_confirmation_required` is enforced in code every time;
  - blocks when status is `undone` (`undo_already_undone`), not `applied`,
    or when branch/HEAD changed since apply;
  - blocks, naming the file, with zero writes when any current file hash
    differs from its post-apply hash (`undo_blocked_file_changed:<path>`), a
    deleted file reappeared (`undo_blocked_file_recreated:<path>`), or a path
    is now a symlink/escape (`undo_blocked_symlink_path_rejected:<path>`,
    `undo_blocked_workspace_path_escape:<path>`); the same confinement runs
    on the snapshot side through `_file_path` (`symlink_path_rejected`);
  - walks the recorded files in reverse order: restores preimages
    (`os.replace` of a fsync'd sibling temp file), removes files that did not
    exist before (only after the hash check), rolls back on a mid-restore
    failure;
  - verifies every file hash is back to the pre-apply value, rescans and
    reindexes once, marks the entry `undone` (and the patch/task `undone`).
    No redo capability is claimed.
- UI: undo history list in `PocketRuntimeActivity` (latest first, label +
  status; Undo button enabled only for `applied`). Tapping Undo always opens
  an `AlertDialog` whose message names every file to restore or remove;
  Cancel does nothing, only the positive button calls `pocketUndoApply`.
  Refresh is available after inspect, after any apply, after undo, and via
  the refresh button.

## Tests

- `app/src/test/python/test_pocket_hunk_review_undo.py` (16 tests) over real
  temp repos: accept-subset applies only accepted hunks; reject-subset
  skipped; accept-none writes nothing; base/hunk-digest/branch/HEAD drift and
  approval tamper are stale with no write; selections survive an app kill;
  apply then undo restores byte-exact contents; deleted files restored and
  created files removed in reverse order; drifted file and moved HEAD block
  undo with zero writes; double undo blocked; symlink escape blocked in
  snapshot and restore; legacy patch hunk derivation.
- `PocketHunkUndoSeatTest.kt` (107 checks, pure JVM): card/swipe/gate/undo
  wording plus source contracts across bridge, both hosts, Python bridge,
  service, Activity and layout. Added to CI (`Pocket hunk review + undo
  seat`).

## Remaining limits

- Hunk review applies to the existing patch model (whole-file replacement
  proposals). File creation/deletion is not proposed by the generator; the
  undo engine handles those branches and they are covered through the store
  API, not through a generator path.
- Undo restores the *whole* pre-apply content of touched files; it is not a
  per-hunk inverse of a later partial change, and there is no redo.
- No device/Pixel run: the Activity wiring is covered by compile against
  `android.jar` and source contracts, not on-device interaction.
