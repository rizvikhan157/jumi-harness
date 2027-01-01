# Jumi Harness — final architecture handover (31 Dec 2026)

Branch: `feat/jumi-beast-architecture` only (main untouched). Product name:
**Jumi Harness**. This document lets a new engineer take over without asking
questions: architecture map, seat order, build/test commands, proof, file map,
honest limits, and the owner's next phone-testing checklist.

## 1. Architecture sequence audit (Phase 1)

Order was reconstructed from `git log` of this branch and the code. The
sequence is **correct**: lower gates and custody exist and are tested before
anything that consumes them; upper layers never bypass a lower gate.

| # | Layer (seated order) | Code | Gate / fail-closed | Verdict |
| --- | --- | --- | --- | --- |
| 1 | Runtime core: memory, vault, model seam, orchestrator, allowlist + approval ledger + verifier | `orchestrator.py`, `security.py`, `agent.py`, `model.py`, `memory.py`, `knowledge_vault.py` | unknown tool denied; risky needs confirm; unverified = UNKNOWN | working-in-code |
| 2 | Permission gateway + postcondition verifier + audit chain | `permission_gateway.py`, `execution.py`, `audit_chain.py` | default-deny; postcondition verify before success | working-in-code |
| 3 | Confined file/photo tools, validated https opener, owner search provider, SEO/rules | `tools.py`, `tool_registry.py`, `search_web.py`, `seo_audit.py`, `personal_rules.py` | confined dirs; https/private IP/DNS/redirect validate | working-in-code |
| 4 | Smartphone control: accessibility, SafetyGate, distraction, hidden display | `phone_control/*`, `phonecontrol/*` | permission gate + SafetyGate (password/payment/destructive), audit | working-in-code |
| 5 | Pocket Runtime Codes: repo clone/index, project rules, codeloop, hunk diff, one-tap undo, isolated runner, preview, CI hookup, rename/refactor | `pocket_runtime/*`, `PocketRuntimeActivity.kt`, `PocketIsolatedRunnerService` | typed tools, diff approval, isolated process, honest unavailable | working-in-code; live GitHub API mock-only |
| 6 | Skills system + bundled skills (lazy load, off toggle, rollback, catalog install) | `skills.py`, `bundled_skills` | off toggle, rollback, explicit install only | working-in-code; Web Design Reviewer seated 1 Jan 2027 (adapted, phone-only static checks, no live render) |
| 7 | Multi-agent roster, hidden-screen parallel, Coworker auto | `agent_roster.py`, `agent_team.py`, `hidden_sessions.py`, `coworker_auto.py` | hidden display host fail-closed; main display id 0 rejected (**big bug fixed this pass**); main display never labelled hidden | working-in-code |
| 8 | Coworker\|Codes mode shell + premium black UI + audit wiring | `shell/*`, `MainActivity.kt`, `ui/JumiUiContract.kt`, `JumiFlexActivity.kt`, `JumiVoiceEntryActivity.kt`, `docs/JUMI_UI_AUDIT.md` | honest statuses, 44/48dp targets, control wiring map | working-in-code |
| 9 | Voice entry tile/assistant/PiP + TinyASR native engine + auto pack lifecycle | `JumiTileService.kt`, `JumiVoiceEntry*.kt`, `rust/jumi-tinyasr`, `tinyasr_packs.py`, `voice_pack_manager.py` | verified pack + native lib required; fail-closed missing/corrupt/offline | working-in-code (device unverified) |
| 10 | Jumi Flex (BYOK): pill + 2-row sheet + setup + Keystore custody + Off/Ask/Auto routing | `FlexUiModel.kt`, `JumiFlexActivity.kt`, `FlexTokenStore.kt`, `flex_providers.py`, `capability_routing.py` | HTTPS endpoint policy, redirect revalidate, key custody, consent + caps, verify gate | working-in-code; live provider call mock-only |
| 11 | Jumi Reach: default-ON Coworker tools, phone-native channels, routing, merged search | `reach.py`, `policy.py`, `tool_registry.py`, `JumiReach.kt`, `AndroidReachSessionHost.kt`, `MainActivity.kt` | permission check, HTTPS/private-IP/DNS/redirect, timeout/size, rate limit, key-free egress, CAPTCHA pause; own-session host returns content only | working-in-code; live fetch mock-only; phone-session host wired (mock-host tested, device session unverified) |

### Phase-1 findings and fixes (big bugs)

1. **Big bug fixed — hidden display 0 accepted as "hidden".**
   `HiddenDisplayHost.acquire()` accepted a provider answer with
   `display_id <= 0`, which is the MAIN display; a buggy or hostile provider
   could relabel main-display work as hidden. Fixed: reject `display_id <= 0`
   with `hidden_display_conflict` (fail closed), and the Coworker summary
   suffix only prints for `display_id > 0`. Regression test in
   `test_final_handover.py`.
2. **Big bug fixed — Reach toggle could drift from runtime state.**
   The persisted Kotlin toggle and the Python Reach settings could disagree
   (e.g. OFF chosen while the Python runtime was unavailable, then runtime
   comes back default-ON). Fixed: `JumiReach.setEnabled` reconciles the stored
   value to what the runtime actually accepted, and `JumiReach.syncRuntime`
   pushes the persisted toggle on every `MainActivity.onResume`.
3. **Regression prevented — tall-bubble auto-scroll.** Near-bottom stickiness
   now tracks a pre-append `chatNearBottom` flag updated by the scroll
   listener, so a tall new bubble at the bottom still scrolls while reading
   older messages is never yanked.
4. **No** permission-gate bypass, secret/token leak, fake READY, dead button,
   Reach-in-Codes leak, silent API call or hidden-main-display path was found
   in the audit; existing proofs are preserved and re-asserted in
   `test_final_handover.py`.

## 2. How to build and test

From `platform/android-voice/`:

```bash
# Python runtime tests (mirrors CI: every top-level test_*.py + tests/ m5 files)
python -m pytest -q app/src/test/python

# Kotlin JVM seats (examples; CI runs all of them: see workflow "Kotlin unit tests")
kotlinc app/src/main/java/dev/jumi/voice/ui/JumiUiContract.kt \
        app/src/test/java/dev/jumi/voice/UiSeatTest.kt -include-runtime -d /tmp/ui_seat.jar
java -jar /tmp/ui_seat.jar

# Dependencies (pinned sherpa AAR + bn ASR assets; fetch + SHA verify)
./scripts/fetch_deps.sh

# APKs (both jobs run on CI; TinyASR native needs Android NDK 27 + Rust arm64)
./gradlew :app:assembleDebug --no-daemon
./gradlew :app:assembleDebug -PjumiLite=true --no-daemon
```

Relay tests: see CI job "Cloudflare relay worker tests". TinyASR native:
CI job "TinyASR native engine (arm64-v8a + host decode)". Full CI definition:
`.github/workflows/android-build.yml`.

## 3. Current proof

- HEAD at handover commit: see git log (`feat/jumi-beast-architecture`); parent
  of this pass is `ae41e33505398dd36cd914d24f603612b52936a4`.
- Prior verified baseline: `ae41e33505398dd36cd914d24f603612b52936a4`,
  parent `e0979589f2dc0cf31249247c0a989219e57d87d6`, CI run `52913407052`
  success 6/6.
- main must stay `68d56d20962467dc0152f1cf195517dfecd04fec` (verified live
  before and after this pass).
- Local backup/rollback refs (never pushed): `backup/feat-jumi-beast-ae41e33`
  and earlier `backup/feat-jumi-beast-e4c3fef`, `backup/feat-jumi-beast-2526652`,
  `backup/feat-jumi-beast-35cbe2a`. Roll back with
  `git checkout -B feat/jumi-beast-architecture <backup-ref>` then
  force-with-lease push only if intended.
- CI result at this pass's exact HEAD: recorded in the final report / run
  list; all 6 jobs must be green at exact HEAD (Python runtime, Kotlin unit,
  relay, TinyASR native, debug APK, lite APK).

## 4. File map (where each system lives)

- **Gates & core**: `app/src/main/python/jumi_runtime/` → `security.py`
  (allowlist/approval/verifier), `permission_gateway.py`, `execution.py`,
  `audit_chain.py`, `tools.py`, `tool_registry.py`, `orchestrator.py`,
  `policy.py`, `memory.py`, `knowledge_vault.py`.
- **Flex**: `flex_providers.py`, `pocket_runtime/capability_routing.py`,
  Kotlin `flex/FlexUiModel.kt`, `FlexTokenStore.kt`, `JumiFlexActivity.kt`,
  `MainActivity.kt` (pill/sheet).
- **Reach**: `reach.py`, `JumiReach.kt`, `ChaquopyVoiceTransport.kt`,
  `policy.py`/`tool_registry.py` reach rows; docs `JUMI_REACH.md`.
- **Voice**: `JumiTileService.kt`, `JumiVoiceEntry*.kt`, `voiceentry/
  JumiVoiceEntryPolicy.kt`, `JumiVoiceInteractionSession.kt`,
  `JumiMicForegroundService.kt`, `tinyasr_packs.py`, `voice_pack_manager.py`,
  `rust/jumi-tinyasr`.
- **Hidden screen / multi-agent**: `hidden_sessions.py`, `agent_roster.py`,
  `agent_team.py`, `coworker_auto.py`, `phonecontrol/JumiHiddenDisplayProvider.kt`.
- **Pocket / Codes**: `pocket_runtime/*` (`codeloop.py`, `refactor.py`,
  `ci_hookup.py`, `dynamic_preview.py`, `egress.py`, `secretfree.py`,
  `tool_schema.py`, `service.py`), `pocketruntime/*.kt`.
- **Skills**: `skills.py`, `bundled_skills/`.
- **Phone control**: `phone_control/*` (`gate.py`, `safety_gate.py`,
  `voice_entry.py`, `voice_flow.py`, tests), `phonecontrol/*.kt`.
- **Network/relay**: `network*.py`, `relay_transport.py`, `pairing*.py`,
  `peer_e2e.py`, `SharedProjectsActivity.kt`, `RelayTokenStore.kt`.
- **UI shell**: `shell/JumiMode.kt`, `shell/JumiModeBarView.kt`,
  `shell/CoworkerProgress.kt`, `MainActivity.kt`, `ui/JumiUiContract.kt`,
  `JumiFlexActivity.kt`, `JumiVoiceEntryActivity.kt`, `strings.xml`,
  `colors.xml`, `themes.xml`; docs `JUMI_UI_AUDIT.md`.
- **Logo**: `docs/logo/*`, `docs/JUMI_LOGO.md`,
  `res/drawable/ic_launcher_foreground.xml`, `res/drawable/ic_launcher.xml`.
- **Notices/SBOM/audit**: `THIRD_PARTY_NOTICES.md` (+ bundled asset copy),
  `docs/SBOM.json`, `docs/DEPENDENCY_LICENSE_INVENTORY.md`,
  `docs/OPEN_SOURCE_REUSE_AUDIT.md`.
- **Handover**: this file; `docs/JUMI_UI_AUDIT.md` (inventory, wiring map,
  small-bug fixes).

## 5. Known limits / honest gaps (unchanged in words)

- **mock-only**: Flex live provider API call; Reach live network fetch;
  Pocket live GitHub Actions API (mock client only).
- **working-in-code (device session unverified)**: Reach own-session host
  (`AndroidReachSessionHost` + `HostSessionReader` via
  `configure_reach_session_host`); mock-host proofs in CI, honest
  `login_required` + login guide whenever the app has no logged-in session.
- **missing**: trained Jumi² / Jumi-1 model weights (never bundled,
  downloaded, fabricated or trained). The Jumi² runner slot is wired and
  fails closed with `model_not_installed` until the owner supplies verified
  weights (manifest + size + SHA-256 + GGUF + licence acceptance).
- **update (1 Jan 2027)**: describe-photo vision tool seated
  (`vision.py`, `local_photo_describe`; confined photo, explicit confirm
  before any send, metadata-only logs, honest unavailable without an
  owner-configured provider; mock-provider tests only). Web Design Reviewer
  seated as a bundled skill (`web_design_reviewer.md`,
  `web_design_review.py`; MIT + GitHub, Inc. attribution kept; user-provided
  HTML static checks only, live render/screenshots honestly unavailable and
  never scored; mock-fixture tests only). No phone/live/visual proof is
  claimed for either.
- **honest gaps**: no floating scroll-down indicator chip (near-bottom
  auto-scroll fixed instead); Reach login channels need the phone's own
  logged-in session at runtime; Flex cost cap is locally counted unless the
  provider returns usage.
- Code/CI only: no phone/device test, no live API run, no live scrape, no
  benchmark, no visual-parity claim. "Handover complete" means code, tests,
  logo and docs are seated and CI-green — never claim it works on a phone.

## Hardening & finishing pass (31 Dec 2026)

- Reach own-session host wired (Kotlin `AndroidReachSessionHost` CookieManager
  request + Python `HostSessionReader`; cookies never leave Kotlin; CAPTCHA
  handoff unchanged; mock-host tested).
- Fast-action dispatcher verified wired (`configure_fast_action_dispatcher` +
  `AndroidFastActionDispatcher` allowlist behind permission gate).
- UI: removed floating circular message `⋮` chip (long-press menu keeps copy
  toast + selectable text); removed duplicate "Model not installed" subtitle
  (chip says `● Setup`, subtitle says `Tap Setup to add a model`).
- Flex: 429 `rate_limited` + retry hint, timeout, malformed JSON →
  `bad_response`; provider usage recorded when present else labeled estimated.
- Honest limits unchanged: Flex live API / Reach live fetch / Pocket live
  GitHub API mock-only; on-device Jumi-1 runner/weights and describe-photo
  missing; Web Design Reviewer deferred. Device session and live endpoints
  remain unverified (code/CI only).

## 6. Owner next-stage checklist (real Pixel testing — separate stage)

1. Install the debug APK (`:app:assembleDebug`) on the Pixel; confirm the new
   black launcher icon.
2. Open Jumi: check Coworker default, top `Coworker | Codes` pill, composer
   pill `Jumi^2`, `+` menu includes `Reach: On`, model sheet exactly 2 rows.
3. Permissions walk-through: microphone (tap Enable microphone), assistant
   role, notifications, accessibility (optional), battery optimisation.
4. Voice: tap `+`/"Call"/mic; check offline model packs auto-download after
   consent; tile `Jumi voice`; lock screen low-risk allowlist.
5. Flex: `Jumi Flex` → setup → provider preset + typed model name → masked
   key → Test connection (honest status) → Save & use → Off/Ask/Auto caps.
6. One Coworker task: local answer, one confirm-gated action, one Reach search
   (mock-free real network where allowed) and copy a message.
7. One Codes repo flow: paste repo link → inspect → approval → plan preview →
   hunk diff accept/reject → tests → undo; completion notification opens the
   result.
8. Hidden-screen parallel: run a multi-part Coworker task; confirm main screen
   is never labelled hidden; pause/stop work.
9. Capture screenshots/logcat for any issue and send back (no live credentials
   in screenshots).
