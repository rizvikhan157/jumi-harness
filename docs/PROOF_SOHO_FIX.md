# proof-soho-fix — show the fix on the live screen (Codes web apps)

Owner formula (30 Dec 2026): the agent will not just say "the bug is fixed" —
it shows it working on the screen itself. This is the one remaining item for
Codes web apps, built over the already-seated Pocket pieces (plan preview,
hunk review/approval, undo, push preview, permission gates). No parallel
system was created.

## Flow (enforced in code)

| Step | What runs | Gate |
| --- | --- | --- |
| 1. Reproduce | The workspace's web app is served on `127.0.0.1` and driven by a real browser (headless Chrome on desktop/CI, Android `WebView` on device): the failing steps are executed; BEFORE proof = PNG screenshot + console/exception excerpt + page text, bound to the task id and the base HEAD + steps digest | Bug must actually fail; a bug that does not reproduce stops with `bug_not_reproduced` and **no fix claim** |
| 2. Fix | The seated flow only: plan preview -> approve plan -> generate patch -> hunk selection/approval -> apply (undo snapshot). The proof module never writes a file itself | `user_confirmed=True` on plan approval and hunk apply, exactly as seated |
| 3. Prove | The same steps run again in the live preview of the patched workspace; AFTER proof = screenshot + console + page text on the same steps | A passing unit test alone is not proof; a static preview screenshot alone is not proof (`build_preview` disables JS). Only all steps passing AND before having failed gives `proven` |
| 4. Ship | `git_commit_preview` -> `git_commit` -> `git_push_preview` -> `git_push`, with the before/after proof + diff attached | `user_confirmed=True` in code: without it nothing is committed or pushed (`explicit_push_approval_required`), and one-tap `undo` restores the preimage through the seated hash-verified undo path |
| 5. Fail closed | No preview, no driver, dead driver, non-web project, no Chrome/WebView -> `proof_unavailable` | Never a fabricated screenshot, console line or "works" state |

## Modules

- `platform/android-voice/app/src/main/python/jumi_runtime/pocket_runtime/proof.py`
  — `ProofService` state machine (`reproducing -> reproduced -> fixed -> proven
  -> pushed`, or `not_reproduced` / `proof_unavailable` / `unproven` /
  `refused` / `undone`), artifact store + manifest, secret scan, drift/tamper
  checks, `NodeChromeWebDriver` subprocess adapter.
- `platform/android-voice/app/src/main/python/jumi_runtime/pocket_runtime/proof_web_driver.mjs`
  — desktop/CI live-preview driver (Node stdlib only + Chrome DevTools
  Protocol over the built-in WebSocket): confined `127.0.0.1` static server,
  Chrome started with `--host-resolver-rules="MAP * ~NOTFOUND, EXCLUDE
  127.0.0.1"`, real `click` / `click_selector` / `expect_text` steps,
  `Page.captureScreenshot` PNG, `Runtime.exceptionThrown` /
  `Runtime.consoleAPICalled` / `Log.entryAdded` capture.
- `platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketProofWebDriver.kt`
  — on-device driver with the same JSON protocol: `WebView` on its own
  `HandlerThread`, JavaScript enabled because real interaction needs the
  page's handlers, confined `ServerSocket` on `127.0.0.1`, every non-loopback
  request blocked in `shouldInterceptRequest`, `capturePicture()` -> PNG ->
  base64. Wired at startup in `ChaquopyVoiceTransport.configure()` via
  `configure_proof_driver`.
- Bridge acts (host-invoked, flat scalars, never raise):
  `pocket_proof_start`, `pocket_proof_fix`, `pocket_proof_verify`,
  `pocket_proof_ship`, `pocket_proof_undo`, `pocket_proof_status`,
  `pocket_proof_artifact`, `configure_proof_driver` (in `android_bridge.py`).

## Driver protocol (JSON request -> JSON reply)

```
{"cmd":"begin","workspace":"<abs dir>","entry":"index.html"}  -> {"ok":true,"url":...}
{"cmd":"step","action":"click","text":"Add one"}              -> {"ok":true|false,"reason":...}
{"cmd":"step","action":"click_selector","selector":"#inc"}    -> {"ok":true|false,"reason":...}
{"cmd":"step","action":"expect_text","text":"clicked 1"}      -> {"ok":true|false,"reason":...}
{"cmd":"snapshot"} -> {"ok":true,"dom_text":...,"console":[...],"screenshot_b64":"..."}
{"cmd":"end"}      -> {"ok":true}
```

Steps are limited (8 steps, 120 chars each); unknown actions, bad selectors
and empty targets are refused before any browser starts.

## Artifact rules

- Confined per task: `<app-private root>/pocket_proof/<workspace>/<task>/`.
- Bounded: each file <= 256 KiB, per task <= 1 MiB, at most 8 files; the
  page-text capture is capped at 4000 characters. Oversize screenshots are
  skipped with an honest `screenshot_note`, never truncated PNG bytes.
- Secret-free: every text artifact is scanned with the seated Pocket
  `gitguard.content_finding` patterns before anything is written; a hit
  refuses all artifacts for that phase (`proof_artifact_secret_refused`) and
  no file is created.
- Hash-bound: `manifest.json` records sha256 for every artifact plus task id,
  workspace id, base HEAD, branch and steps digest. `prove` and `ship`
  re-verify every hash; any mismatch is `proof_artifact_tampered` with zero
  writes.
- Drift: `base_head` (validated 40-hex SHA) must match the workspace HEAD and
  branch at start, fix, prove and ship; a moved HEAD/branch is
  `proof_head_drift` with zero writes.

## Tests

`platform/android-voice/app/src/test/python/test_pocket_proof_soho_fix.py`:

- Live (real Chrome): a synthetic web bug (`getElementById('statuz')`
  TypeError) is reproduced with BEFORE screenshot + console excerpt + page
  text, fixed through the seated plan/hunk/undo flow, and shown working
  (AFTER screenshot differs, page text shows the result, console clean);
  an unapproved push is refused with zero commits and undo restores the
  byte-exact preimage.
- A bug that does not reproduce stops with `bug_not_reproduced`.
- Missing preview / missing or dead driver -> `proof_unavailable` with zero
  writes; bad steps and bad `base_head` refused before any run.
- HEAD drift before fix, drift after proof and artifact/manifest tamper all
  produce zero writes.
- Secrets in page text refuse artifacts; artifacts stay within size limits
  and inside the task folder.
- Bridge surface stays flat and never raises; source contracts pin the
  Android driver and the transport wiring.

The CI Python job sets `JUMI_REQUIRE_CHROME=1` so a runner without Chrome
fails the job instead of skipping the live proof.

## Honest limits

- Web-app first: only static HTML/CSS/JS workspaces that `build_preview`
  already classifies as previewable. Native Android app proof flows are a
  later owner stage and out of scope here.
- Android `WebView` `capturePicture()` is deprecated; it stays because the
  off-screen WebView is not attached to a window, so `PixelCopy` does not
  apply. The driver compiles against the SDK; no device/Pixel claim is made.
- The 10-real-bugs demo video is not claimed here.
- No device-verified, Cursor-parity or Grok-parity claim is made anywhere.

## Verify Before Done wiring (2026-12-30)

The bundled `verification-before-completion` skill (adapted from
obra/superpowers, MIT) is enforced in this same proof flow, not in a second
verifier: `ProofService.claim_done(task_id, evidence=None)` allows a
completion claim only when the task state is `proven` or `pushed`, the
artifact manifest is intact, the workspace has not drifted, and any supplied
evidence rows are fresh check kinds (`test`, `build`, `preview_proof`,
`lint`, `typecheck`) with exit code 0, a 64-hex output digest and a
timestamp at or after the task was created. Anything else returns
`completion_without_fresh_evidence` (or the tamper/drift reason) with
`claim_allowed: false` and changes nothing. See `docs/HARNESS_SKILLS.md`.
