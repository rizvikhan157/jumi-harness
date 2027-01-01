# Jumi UI/UX architecture audit + premium black shell (31 Dec 2026)

Read-only audit of the live `feat/jumi-beast-architecture` tree first, then a
pure-black premium shell built ONLY from audited, already-seated backend
features. Product name stays **Jumi Harness**; v0-by-Vercel is feel/pattern
only (spacing, calm hierarchy, soft radii, smooth states) — no third-party
branding, assets or copy. No mascot character anywhere in the UI (Zozo or a
replacement).

## Audit verdict counts

Status vocabulary: `working-in-code`, `mock-only`, `deferred`, `missing`,
`broken`, `dead-button`, `fake-status`.

Audit verdicts: working-in-code=33, mock-only=3, deferred=0, missing=1, broken=0, dead-button=0, fake-status=0.

No broken controls, no dead buttons and no fake-status surfaces were found:
every visible control either calls a real handler or states honest
unavailable (the camera attach row, unavailable runtime/model statuses,
unconfigured search-web, missing on-device model).

## Feature inventory

| Area | Status | Evidence in code | Notes |
| --- | --- | --- | --- |
| Coworker \| Codes mode toggle (shared core, separate tool sets, persisted) | working-in-code | `shell/JumiMode.kt`, `shell/JumiModeBarView.kt`, `JumiShell`, `MainActivity.onModeSelectedFromBar`; seat `ShellModeBarSeatTest` + slice66 tests | 48dp segments, saved mode, state preserved across switch |
| Chat composer (+ menu, text input, mic, call/voice, send) | working-in-code | `MainActivity` composer row; `test_product_recovery`, `test_flex_providers` | + menu is Coworker-aware; camera row honest-unavailable |
| Model pill + "Choose a model" sheet (exactly 2 rows, checkmark + Done persist) | working-in-code | `FlexUiModel.kt`, `MainActivity.showModelPickerSheet`, `FlexPrefs`; `FlexSeatTest`, `test_flex_providers` | Jumi^2 Default then Jumi Flex; presets never in the picker |
| Jumi Flex setup (6 presets, free model field, endpoint safety) | working-in-code | `JumiFlexActivity.kt`, `flex_providers.py`; `test_flex_providers` | Generic custom base URL; honest endpoint_invalid/model_not_found |
| Flex API key custody (Keystore AES-GCM, blank keeps, remove deletes) | working-in-code | `FlexTokenStore.kt`; `test_flex_providers` secret scan | Key never in prefs/log/preview/ledger/repo |
| Flex test connection (tap-only, honest status) + Save & use | working-in-code | `JumiFlexActivity.onTestConnectionTapped` / `onSaveAndUseTapped`; `test_flex_providers` | Save & use only after connected for same signature |
| Flex Off/Ask/Auto + caps + payload preview/redaction | working-in-code | `flex_providers.py` (`flex_route_and_attempt`), tests | Ask preview lists blocked/redacted files; Auto cap → budget_exceeded |
| Flex live LLM API call (real network boundary) | mock-only | `FlexService.complete`, `FlexHttpTransport`; mock transports only in CI | Live provider call not run in CI |
| Reach default-ON in Coworker (3 read-only tools, toggle off removes tools) | working-in-code | `reach.py`, `tool_registry.py`, `policy.py`; `test_jumi_reach` | Off → 0 calls, tools removed; Codes tool set unchanged |
| Reach channels: web/GitHub/YouTube/Bilibili/V2EX (search/read/transcript) | working-in-code | `reach.py` channel classes; `test_jumi_reach` | Mock fetch proofs; honest unavailable transcripts |
| Reach login channels (own-session fallback + login guide + CAPTCHA pause) | working-in-code | `reach.py` `_LoginChannelBase`, `PhoneSessionReader`; tests | NullSessionReader → honest login_required + guide |
| Reach experimental channels (Facebook/Instagram) | working-in-code | `reach.py` classes; tests | Honest unavailable `layout_or_login_blocked` when blocked |
| Reach live network fetch (real scraping boundary) | mock-only | `_default_fetch` via validated https opener; mock transports in CI | No live scrape run in CI |
| Reach phone-session host wiring (Kotlin CookieManager own-session host → HostSessionReader) | working-in-code | `AndroidReachSessionHost.kt` wired via `Configure_reach_session_host`; `HostSessionReader`; `test_hardening_pass.py` | Cookies stay in Kotlin CookieManager; host returns page content only; login/CAPTCHA fail closed; mock-host tested, device login session unverified |
| Voice entry tile / assistant session / light PiP + entry policy | working-in-code | `JumiTileService.kt`, `JumiVoiceEntry.kt`, `JumiVoiceEntryActivity.kt`, `voiceentry/JumiVoiceEntryPolicy.kt`; `VoiceEntrySeatTest` + tests | No MainActivity first screen; denial stops honestly |
| TinyASR pack registry / download-on-demand / size+sha verify / lazy one pack | working-in-code | `tinyasr_packs.py`, `voice_pack_manager.py`; `test_voice_entry_and_tinyasr`, `test_voice_pack_auto` | Packs not bundled; fail-closed missing/corrupt |
| TinyASR native engine (arm64 build + host decode) | working-in-code | `rust/jumi-tinyasr`, CI native job + APK verify | Device latency not claimed |
| Hidden screens + multi-agent lanes / parallel specialists | working-in-code | `hidden_sessions.py`, `coworker_auto.py`, `agent_team.py`, `hidden_screen_parallel` tests | Never relabels main display as hidden |
| Fast local tools without model/API + kill switch | working-in-code | `fast_actions.py`, `Android bridge`; `test_fast_actions` | Allowlist + lock gate |
| Plan → diff preview → permission gate → test → postcondition verify | working-in-code | `orchestrator.py`, `pocket_runtime/codeloop.py`, `security.py`; domain tests | API/Reach answers are proposals only |
| secretfree redaction + key-free egress ledger | working-in-code | `pocket_runtime/secretfree.py`, `pocket_runtime/egress.py`; `reach`/`flex` tests | Ledger records metadata only |
| Pocket Runtime Codes (clone, index, project rules, plan loop, hunk diff, undo) | working-in-code | `pocket_runtime/*`, `PocketRuntimeActivity.kt`; pocket tests | Codes-only feature set |
| Pocket isolated runner (isolatedProcess, Binder handoff) | working-in-code | `PocketIsolatedRunnerService`, `pocket_isolated_runner` tests | Honest unavailable off-device |
| Pocket CI hookup (GitHub Actions client) | mock-only | `pocket_runtime/ci_hookup.py`; mock client tests | Live GitHub API with token not run in CI |
| Pocket preview + dependency plan (fail-closed limits, cleanup) | working-in-code | `pocket_runtime/dynamic_preview.py`; tests | Honest unavailable missing runner/preview |
| Pocket rename/refactor (multi-file preview, per-file approve, undo) | working-in-code | `pocket_runtime/refactor.py`; tests | Stale base/ambiguous refs stop and ask |
| Bundled skills (lazy load, off toggle, rollback, catalog install) | working-in-code | `skills.py`, `bundled_skills`, harness skill tests | Off toggle + rollback wired |
| Web Design Reviewer skill (seated 1 Jan 2027) | working-in-code | `bundled_skills/web_design_reviewer.md`, `web_design_review.py`, gated `web_design_review_html`; `test_web_design_reviewer` | Bundled skill (lazy load, off toggle, rollback, catalog-confirm unchanged); scores/fixes only from user-provided HTML in-app via static checks; live browser render / screenshot pixels honest unavailable, never scored; MIT + GitHub, Inc. attribution kept; mock-fixture tests only |
| Jumi Network / pairing / relay / groups / shared projects | working-in-code | `network*.py`, `relay_transport.py`, `SharedProjectsActivity.kt`, `RelayTokenStore.kt`; tests | Keystore relay token custody |
| Phone control (accessibility, SafetyGate, distraction, hidden display) | working-in-code | `phone_control/*`, `phonecontrol/*`; safety/gate tests | Permission gate + SafetyGate, fail-closed |
| Settings/details destinations (notices, projects, pocket, Live View, phone control, memory, permissions) | working-in-code | `MainActivity` details panel; recovery/UI tests | Every row opens a real screen or real state |
| First-entry permissions guide straight to exact settings | working-in-code | `maybeShowFirstLaunchSetup`, permission panel; product recovery tests | Asks mic only on tap; deep-links settings |
| Privacy Pulse + honest runtime/model unavailable states | working-in-code | `privacyPulse` (`refresh` live state), `JumiUiContract.honestLabel`; tests | Never shows Ready while runtime/model missing |
| Jumi² on-device model runner slot (Jumi-1 legacy slot kept) | working-in-code | `model_slot.py`, `on_device_llm.py`, `ChaquopyVoiceTransport.kt` + `JumiLlamaNative`; `test_jumi2_model_slot` | Owner-supplied weights in app-private `filesDir/models` + sidecar manifest; loads only when file exists and passes size/SHA-256/GGUF/licence-file + recorded licence acceptance, else fail-closed `model_not_installed`; mock-runner tests only |
| Trained Jumi² / Jumi-1 model weights | missing | No weights bundled, downloaded, fabricated or trained | Slot honestly reports `model_not_installed` until the owner supplies verified weights |
| describe-photo vision tool (seated 1 Jan 2027) | working-in-code | `vision.py`, `local_photo_describe` (host-wired, CONFIRM/EXTERNAL), specialist `describe-photo` mapping; `test_describe_photo_vision` | Confined photos only, explicit confirm before any send, metadata-only logs (never photo bytes); honest unavailable when no vision provider is configured (none invented); mock-provider tests only |
| Zozo / replacement mascot character in app UI | working-in-code | `JumiUiContract.isForbiddenMascot`; UI audit tests | Zozo removed earlier; roster mascot input removed from UI this task (backend metadata id only, never shown) |

## Gaps found (honest list)

1. Reach login-channel host reader is not wired from the Kotlin hidden-screen
   session into Python `PhoneSessionReader`; those channels honestly return
   `login_required` + login guide on device today (never fake data).
2. Flex live provider calls and Reach live network fetch are only exercised
   with mock transports in CI (real paths exist: validated HTTPS opener /
   stdlib transport).
3. Pocket CI hookup live GitHub API and live headless-Chrome preview proof
   depend on runner/token availability; missing runner is honest-unavailable.
4. Trained Jumi² / Jumi-1 weights are absent and never bundled or downloaded
   (the Jumi² slot stays honestly `model_not_installed` until the owner
   supplies verified weights); describe-photo is present only with an
   owner-configured vision provider - none is configured or invented, so it
   stays honestly unavailable by default.
5. Web Design Reviewer is seated in code: it reviews only user-provided HTML
   through static checks; live browser render and screenshot pixel analysis
   are honestly unavailable on device and are never scored.
6. Flex cost cap uses locally counted tokens/time unless provider usage is
   returned; no invented cost is shown.

## UI-to-backend wiring map

Every visible control on the chat/Coworker home, the Flex setup screen, the
voice entry surface and the Codes surface. `wired` = handler exists in code;
`honest-unavailable` = control states a clear unavailable reason instead of
pretending.

| Control | File | Handler | Status |
| --- | --- | --- | --- |
| headerMenuButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showDetails() | wired |
| modeBar | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onModeSelectedFromBar | wired |
| privacyPulse | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showPrivacyPulse() | wired |
| plusButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showAttachMenu | wired |
| modelPillButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showModelPickerSheet | wired |
| micButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | startSpeechInput | wired |
| callButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onTestVoice | wired |
| sendButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | sendChat() | wired |
| attachPhotoRow | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | photoPicker.launch( | wired |
| attachCameraRow | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | attach_camera_unavailable_detail | honest-unavailable |
| attachFilesRow | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | importFilePicker.launch( | wired |
| attachGithubImportRow | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenPocketRuntime() | wired |
| attachShareProjectRow | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenSharedProjects() | wired |
| reachAttachToggle | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | toggleReachFromComposer | wired |
| reachToggleButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | JumiReach.setEnabled | wired |
| flexSetupButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | JumiFlexActivity | wired |
| secureInputSubmit | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | submitSecureInputFromSheet() | wired |
| confirmButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | runChatContinuation(true, token) | wired |
| declineButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | runChatContinuation(false, token) | wired |
| homeToggleButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | toggleHome() | wired |
| detailsSearchButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showDetailsSearch(searchInput.text.toString()) | wired |
| detailsMediaButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showDetailsSegment("media") | wired |
| detailsFilesButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showDetailsSegment("files") | wired |
| detailsLinksButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showDetailsSegment("links") | wired |
| detailsGoalsButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | showHomeSection() | wired |
| detailsThemeButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | detailsThemeStatusText.visibility = View.VISIBLE | wired |
| noticesButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenNotices() | wired |
| sharedProjectsButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenSharedProjects() | wired |
| pocketButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenPocketRuntime() | wired |
| copilotButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenCopilotLive() | wired |
| phoneControlButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onOpenPhoneControl() | wired |
| memoryInspectButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onMemoryInspect() | wired |
| memoryDeleteFirstButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onMemoryDeleteFirst() | wired |
| allowOnceButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onAllowTemplate("once", null) | wired |
| revokeButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | onRevokeTemplate() | wired |
| agentAddButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | addAgentFromInputs() | wired |
| agentUpdateButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | updateAgentFromInputs() | wired |
| coworkerPauseButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | controlCoworkerTasks("pause") | wired |
| coworkerStopButton | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | controlCoworkerTasks("cancel") | wired |
| modeSegmentCoworker | platform/android-voice/app/src/main/java/dev/jumi/voice/shell/JumiModeBarView.kt | choose(mode) | wired |
| modeSegmentCodes | platform/android-voice/app/src/main/java/dev/jumi/voice/shell/JumiModeBarView.kt | choose(mode) | wired |
| flexProviderPicker | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | FLEX_PRESET_LABELS | wired |
| flexModelField | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | flex_model_hint | wired |
| flexTestButton | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | flexTest( | wired |
| flexSaveAndUseButton | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | flexSaveAndUse( | wired |
| flexRemoveKeyButton | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | FlexTokenStore.clear | wired |
| flexModePicker | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | flexSetMode | wired |
| voiceEntryApproveButton | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt | approvePending() | wired |
| voiceEntryDeclineButton | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt | declinePending() | wired |
| voiceEntryGrantMic | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiVoiceEntryActivity.kt | voice_entry_no_mic | honest-unavailable |
| voiceTile | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiTileService.kt | JumiVoiceEntry.requestFromTile | wired |
| codesRejectAll | platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt | rejectAll | wired |
| codesAcceptAll | platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt | acceptAll | wired |
| codesUndo | platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt | undoBtn | wired |
| codesRejectChange | platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt | rejectBtn | wired |
| codesAcceptChange | platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt | acceptBtn | wired |
| runtimeUnavailableStatus | platform/android-voice/app/src/main/java/dev/jumi/voice/ui/JumiUiContract.kt | honestLabel | honest-unavailable |
| keyVisibilityButton | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | toggleKeyVisibility | wired |
| removeKeyConfirm | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | flex_remove_key_title | wired |
| modelErrorView | platform/android-voice/app/src/main/java/dev/jumi/voice/JumiFlexActivity.kt | setFieldError | wired |
| memberUndoButton | platform/android-voice/app/src/main/java/dev/jumi/voice/pocketruntime/PocketRuntimeActivity.kt | confirmUndo | wired |
| composerDraft | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | prefs.chatDraft | wired |
| chatSendDebounce | platform/android-voice/app/src/main/java/dev/jumi/voice/MainActivity.kt | chatTurnInFlight | wired |

## What was rebuilt this task

- Pure-black premium shell polish kept conservative on the existing wired
  surfaces: chat-first home with a calm 64dp header, larger 44dp+ trust pill
  and model pill (48dp primary buttons unchanged), generous spacing and soft
  rounded sheets/cards, no developer dump on the chat surface.
- Contextual Reach toggle: Coworker-only `Reach: On/Off` row inside the "+"
  attach menu (Codes never shows it), plus the existing settings toggle
  (`Reach: On/Off`, default ON). No setup step anywhere.
- Model pill beside "+" opens the exact 2-row sheet (`Jumi^2` Default, then
  `Jumi Flex`); Jumi Flex setup restyled with 52dp fields, 48dp primary
  buttons and a rounded status card.
- Removed the roster mascot input from the app UI: no Zozo, no replacement
  mascot character; backend keeps a plain metadata variant id (`sparklet-dot`)
  that is never shown as a character.
- `JumiUiContract`: pure-Kotlin contract for touch targets (44dp minimum,
  48dp primary), mode feature/tool sets (Reach Coworker-only), honest
  status labels (READY only when runtime AND model are available) and the
  chat-home wiring table; verified by `UiSeatTest` in CI.
- Honest statuses unchanged and enforced: loading / ready / unavailable /
  error come from real runtime state; unwired surfaces (Reach phone-session
  host, Jumi-1 runner, describe-photo, Web Design Reviewer) stay
  honest-unavailable/deferred.

## Small-bug inventory (Phase 1) and fixes

Grouped issues found before coding and their status after Phase 2:

- **Copy output**: message long-press menu has Copy (exact message text, clipboard + "copied" toast); chat message text is selectable; the action row intentionally shows only real handlers (no Share/Edit/Retry buttons were invented). Tool results, Reach results and diff/hunk panels are plain selectable text with the same long-press copy; hunk review rows show explicit Accept/Reject/Undo states. Fixed/pinned by tests.
- **Composer & keyboard**: added `adjustResize` for MainActivity so the input is never hidden; "+" now dismisses the keyboard before opening the menu; double-send/double-tap debounced (one turn in flight, 400ms floor, cleared on completion/cancel/failure); draft text persists in `JumiPrefs.chatDraft`, restored on reopen and cleared only on send; composer primary controls stay 48dp and the pill/privacy pulse 44dp.
- **Chat list & scroll**: auto-scroll now sticks to bottom only when already near the bottom (160dp slack), so reading older messages is never yanked; older messages remain selectable; empty chat keeps the single welcome bubble; no timestamps/action truncation changes needed (existing rows wrap).
- **Sheets & menus**: model sheet remains exactly 2 rows in order with one checkmark, Done persists and updates the pill, reopen shows current selection, default dialog closes on scrim/back; row touch height 56dp.
- **Toggles & settings**: mode toggle persists (existing); Reach toggle default ON in settings and the Coworker-only "+" row both persist immediately and remove tools with 0 calls when off; Codes never shows Reach.
- **Jumi Flex fields**: added masked-key Show/Hide toggle (48dp, contentDescription, masked by default); Remove key now asks a confirmation dialog before deleting from Keystore custody (toast feedback); inline validation errors under the Model and Base URL fields (client hints, Python remains authoritative); Test connection disables during the request and always re-enables; blank key still keeps the saved key and key never appears in status/toast/prefs/ledger.
- **Codes diff/undo**: Undo history row gets a contentDescription; undo result/blocked feedback includes a toast plus the existing honest state line; conflict/no-model states remain honestly disabled.
- **States**: honest READY gating (`JumiUiContract.honestLabel`) unchanged; runtime unavailable statuses remain explicit; no developer dump on the chat surface.
- **Accessibility & touch**: 44dp minimum / 48dp primary targets verified; new controls carry contentDescription; contrast uses existing tokens on pure black; no horizontal scroll introduced.
- **Known honest gap**: there is no floating scroll-down indicator chip in this codebase; auto-scroll behaviour was fixed instead of adding an unverified overlay. Share/Edit/Retry actions have no backend handler and are therefore not shown (no dead buttons).

## Logo + handover

The final pass replaced the launcher mark with the hand-built vector logo
(`docs/JUMI_LOGO.md`, master SVG + PNG exports, wired as Android launcher /
adaptive icon + splash icon only; the chat surface keeps its plain text
wordmark and no mascot anywhere). The architecture sequence audit, build/test
commands, proof, file map, honest limits and the owner's Pixel checklist live
in `docs/JUMI_FINAL_HANDOVER.md`. Big bugs fixed this pass: hidden display id 0
(main display) is rejected fail-closed; Reach toggle is reconciled and synced
with the runtime on resume; tall-bubble near-bottom auto-scroll now tracks a
pre-append `chatNearBottom` flag. Inventory counts are unchanged (no new
backend feature was invented).

## Device-reported layout bugs fixed (31 Dec 2026)

Found from a real phone screenshot of the chat home:

- **Header overlap**: the old `FrameLayout` header let the wide "● MODEL NOT
  INSTALLED" trust pill cover the Coworker|Codes toggle. Fixed: header is now a
  horizontal bar (menu 48dp + flexible centred mode slot weight 1 + compact
  status chip maxWidth 86dp) so nothing overlaps on small screens.
- **Loud uppercase status**: trust chip was huge amber all-caps text. Fixed:
  12sp sentence-case compact labels (`● Local` / `● Setup` / `● Offline` /
  `● Starting`, max 1 line, ellipsized); full honest text stays in
  contentDescription + Privacy Pulse details; `TouchFeel` now forces
  `isAllCaps = false` on every Button (no more "JUMI^2" caps).
- **Composer input squeezed to a few characters**: 6 controls in one row left
  ~66dp for text and the hint wrapped to 4 lines. Fixed: two-line composer
  shell — compact model chip row (`Jumi^2` / `Jumi Flex`, 44dp touch) above the
  input row (`+`, input weight 1, mic, call, send; 48/48/44/44/48dp) giving the
  input roughly 140dp+ on a 360dp screen while keeping every control and the
  original add order contract.
- **Emoji icons looked cheap**: 🎤/☎ in the composer replaced with committed
  vector drawables (`ic_mic`, `ic_call`, `ic_arrow_up`) tinted via theme tokens
  with contentDescription; no emoji icons remain on the chat surface.
- **White status-bar strip**: theme now sets black `statusBarColor` /
  `navigationBarColor` and `windowLightStatusBar=false` for the pure-black
  shell.

Inventory counts are unchanged; the small-bug fixes, wiring map and honest
limits above still apply (near-bottom auto-scroll pre-append flag unchanged).

## Hardening & finishing pass (31 Dec 2026)

- **Reach own-session host wired**: `AndroidReachSessionHost.kt` (Kotlin
  CookieManager + HTTPS GET, HTTPS-only, private/loopback/metadata blocked,
  max 3 revalidated redirects, 12s timeout) + `HostSessionReader` (Python)
  configured via `configure_reach_session_host`; cookies/tokens never cross
  into Python/results/logs/ledger; CAPTCHA pauses with
  `captcha_pause_handoff_to_user`; login walls keep `login_required` + guide.
- **Fast-action dispatcher**: already wired (`AndroidFastActionDispatcher` in
  `ChaquopyVoiceTransport.install`, allowlisted alarm/timer/calendar/settings/
  notes/https links behind the Python permission gate) — verified, pinned in
  `test_hardening_pass.py`.
- **UI cleanup**: floating circular `⋮` chip beside message timestamps removed
  (clean long-press menu keeps selectable text + Copy toast); duplicate
  "Model not installed" removed from the header subtitle (now `Tap Setup to
  add a model` while the chip shows `● Setup`).
- **Flex live hardening**: 429 → `rate_limited` with honest retry hint
  (Retry-After parsed when present); timeout → `timeout`; malformed JSON →
  `bad_response`; provider usage recorded when returned, otherwise a labeled
  local estimate (`usage.estimated = true`) — never invented exact billing.
- **Unchanged honest limits**: mock-only Flex live API / Reach live fetch /
  Pocket live GitHub API; missing on-device Jumi-1 runner/weights and
  describe-photo; deferred Web Design Reviewer. Pure-black shell tokens kept.

## Limits

Code/CI only: no phone/device test, no live API run, no live scrape, no
benchmark or visual-parity claim.

## Update — 1 Jan 2027: three audit items seated (counts above updated)

Base `09d36e3c0a26b9e2203ef649ff83e6491de0271f` on
`feat/jumi-beast-architecture`; main unchanged. No new UI surface was added;
the three previously missing/deferred items are seated behind the existing
gates. Verified by `test_jumi2_model_slot.py`,
`test_describe_photo_vision.py`, `test_web_design_reviewer.py` plus the full
existing suite (host/CI Python only).

- **Jumi² on-device model runner slot** (`model_slot.py`): owner-supplied
  weights in app-private `filesDir/models` beside `jumi2-slot.json`; loads
  only when the file exists and passes size, GGUF header, SHA-256, licence
  text and the owner's recorded licence acceptance, else fail-closed
  `model_not_installed`. No weights are bundled, downloaded, fabricated or
  trained; mock-runner tests only. Kotlin `ChaquopyVoiceTransport` hands the
  validated path to the existing `JumiLlamaNative` bridge.
- **describe-photo vision tool** (`vision.py`, `local_photo_describe`):
  registered only with a confined photo reader AND an owner-configured
  vision provider (validated public https endpoint + host-injected
  transport); CONFIRM/EXTERNAL, so the photo is sent only after the user's
  explicit confirmation; logs are metadata only (never photo bytes); honest
  unavailable with no provider. Mock-provider tests only.
- **Web Design Reviewer** (`bundled_skills/web_design_reviewer.md`,
  `web_design_review.py`): seated into the bundled-skills lifecycle (lazy
  load, off toggle, rollback, catalog-confirm unchanged) with its MIT
  licence and Copyright GitHub, Inc. attribution preserved; the Playwright
  MCP network download is not seated. Only user-provided HTML is reviewed
  via static checks; live browser render and screenshot pixel analysis are
  honest unavailable and never scored. Mock-fixture tests only.
- **Unchanged honest limits**: mock-only Flex live API / Reach live fetch /
  Pocket live GitHub API; trained Jumi² / Jumi-1 weights are absent;
  no phone/device, live provider or visual-parity claim is made.
