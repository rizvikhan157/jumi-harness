# Coworker voice entry without opening the app + TinyASR offline packs (2026-12-30)

Base HEAD `d9ce1ee39c58aa2c0c59dfd88fe931ac4f97a862` on
`feat/jumi-beast-architecture`; `main`
`68d56d20962467dc0152f1cf195517dfecd04fec` untouched.

Flow seated (code-side + CI proof only, no device/Pixel claim):

```
Quick Settings tile / assistant entry / light PiP activity
  -> permission + foreground policy (fail closed)
  -> mic (MicGate, short-lived in-memory buffer, zeroed after transcript)
  -> offline ASR seam (pack must be verified; missing/corrupt fails closed)
  -> transcript (untrusted input, validated)
  -> existing Jumi plan pipeline (JumiCoreBridge.handle -> Orchestrator)
  -> existing permission gate + SafetyGate (inside PhoneControlGate)
  -> Ask & Act confirm (fresh tap only; voice never confirms)
  -> execute -> postcondition verify
  -> honest done / not-done status
```

## What was seated

| Piece | Where | Source / verdict |
| --- | --- | --- |
| Quick Settings tile entry | `app/src/main/java/dev/jumi/voice/JumiTileService.kt`, `JumiVoiceEntry.kt`, manifest tile service | adapted pattern from `irrfanworldwide-rgb/SkydivePhone` (`SkyDiveTileService.kt`, MIT, commit `b1d008cfe2b9fb5a8c3c19f3a0c177bcf86f44ad`); Jumi code |
| Light PiP entry activity | `JumiVoiceEntryActivity.kt`, manifest (`supportsPictureInPicture`, `resizeableActivity`, not exported) | Jumi-original using the standard Android PiP API; Freedive's PiP pipeline (`LarryWg/freedive`, MIT, commit `231a5fb9`) was inspected and rejected as pattern-only (needs its accessibility/overlay/secondary-display pipeline) |
| Entry policy | `voiceentry/JumiVoiceEntryPolicy.kt` (pure JVM), `phone_control/voice_flow.py` | Jumi-original; mirrors each other, pinned by `VoiceEntrySeatTest.kt` + Python tests |
| SafetyGate | `phone_control/safety_gate.py`, called in `PhoneControlGate.execute_plan` after its permission check | adapted rules from `salahtarek404/skydive-andriod` (`SafetyGate.kt`, `PrivateFields.kt`, Apache-2.0, commit `d06ed333bdffa7e2d1fc96f571149f9e0783037e`) + `SkydivePhone` `SafetyGate.kt`; never a parallel bypass |
| TinyASR pack lifecycle | `jumi_runtime/tinyasr_packs.py`, `android_bridge` pack functions, `JumiHub.voice_packs` | model source `dkaraush/tinyasr` commit `c2e03f26442ab2e4b9e14c3919a85eede2f86d84` (Apache-2.0 incl. models); Jumi-original code |
| TinyASR native engine (arm64-v8a) | `rust/jumi-tinyasr` (pinned crate + own JNI/C ABI wrapper), `tinyasr/TinyAsrNative.kt`, `tinyasr/TinyAsrEngine.kt`, `tinyasr/TinyAsrState.kt`, wired into `JumiVoiceInteractionSession` + `JumiVoiceEntryActivity` | upstream `dkaraush/tinyasr` commit `c2e03f26442ab2e4b9e14c3919a85eede2f86d84`, Apache-2.0; Rust deps in Appendix 8 / SBOM `cargo` |
| Transcript routing + Ask & Act confirm | `phone_control/voice_flow.py` (`VoiceTurnFlow`), bridge `voice_entry_intent` | Jumi-original over existing Orchestrator |
| Kotlin seat + CI step | `app/src/test/java/dev/jumi/voice/VoiceEntrySeatTest.kt`, workflow step "Coworker voice entry seat" | pure-JVM policy checks + source contracts |

## TinyASR packs (locked scope: bn, en, hi)

| Pack | Upstream file | Bytes | SHA-256 |
| --- | --- | --- | --- |
| `bn` Bengali | `models/bn.tzf.gz` | 35,834,382 | `acf676cdf33b97072f83224a5af7af105f1a4d86d7e448b6a4afc5d387cba791` |
| `en` English (`en-ru-uk`) | `models/en-ru-uk.tzf.gz` | 33,400,935 | `5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53` |
| `hi` Hindi (`hi-mr-ur`) | `models/hi-mr-ur.tzf.gz` | 31,845,599 | `5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840` |
| VAD (shared, required by the recognizer) | `models/silero_vad.onnx.gz` | 1,936,861 | `4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13` |

## TinyASR native engine (seated 30 Dec 2026)

- **Route:** upstream crate `dkaraush/tinyasr` (commit `c2e03f26…`, Apache-2.0,
  zero dependencies) as a pinned Cargo git dependency inside Jumi's own
  wrapper crate `platform/android-voice/rust/jumi-tinyasr` (cdylib `jumi_tinyasr`,
  `jni = "=0.21.1"`), with a minimal JNI + plain C ABI (init / decode / langs /
  release / last-error). No upstream Android/JNI binding exists; this is the
  smallest fitting wrapper over the public Rust API.
- **Build (CI job `tinyasr-native`):** Rust 1.89.0 from the pinned rustup-init
  1.29.4 archive (SHA-256 verified), target `aarch64-linux-android`,
  cargo-ndk 4.1.2, Android NDK 27.0.12077973. Builds and tests the host library
  (`cargo test --release --locked`, `cargo build --release --locked`) and the
  arm64-v8a library (`cargo ndk -t arm64-v8a ... build --release --locked`).
  The arm64 `.so` is uploaded and copied into `app/src/main/jniLibs/arm64-v8a/`
  by the debug and lite APK jobs; both jobs fail loudly if the `.so` artifact
  is missing and verify `lib/arm64-v8a/libjumi_tinyasr.so` inside the APK
  (entry, size, SHA-256 logged). **Arm64-v8a only** - no other ABI is built.
- **Kotlin path:** `TinyAsrNative` loads `libjumi_tinyasr.so` guarded;
  `TinyAsrEngine` (process-shared singleton, `@Synchronized`) reads
  `filesDir/tinyasr_packs/<pack>.tzf.gz` + `silero_vad.onnx.gz` (already
  size + SHA-256 verified by `tinyasr_packs.py`), gunzips them into
  `code_cache/tinyasr_unpacked/`, initialises the engine for one language and
  decodes 16 kHz mono f32 samples. The microphone path already delivers
  16 kHz mono PCM16 -> f32, so no resampling is needed. Decode is serialized
  per engine and in Rust (`Mutex<Models>`); one pack is loaded at a time.
- **Wiring:** both `JumiVoiceInteractionSession.transcribe` (assistant) and
  `JumiVoiceEntryActivity.transcribe` (tile / PiP entry) try TinyASR first.
  Provider label is `tinyasr` only when TinyASR actually decoded; otherwise
  the existing offline `JumiAsr` may run only as `jumi_asr_fallback` in
  logs/tests. No network/cloud ASR fallback.
- **Engine status:** `tinyasr_packs.engine_status(pack_ready=…,
  native_library_present=…)` reports `seated: true`, `ready: true, reason:
  "ok"` only when the wrapper is built, the `.so` is present and a verified
  pack (+ VAD) is installed; otherwise `tinyasr_native_library_missing` or
  `tinyasr_pack_missing`. Bridge: `tinyasr_pack_status(native_library_present)`.
- **Host decode smoke (CI):** the three packs + VAD are downloaded to
  `RUNNER_TEMP` only, size + SHA-256 checked, gunzipped in a temp dir, and the
  host `libjumi_tinyasr.so` decodes the committed TTS WAV fixtures for
  bn / en / hi (`scripts/decode_fixture.py`, keyword assert only). Local run
  on 2026-12-30 produced: en `The meeting is at 5 tomorrow.`, bn `আগামীকাল
  সকালে মিটিং আছে।`, hi `कल सुबह meeting है.` - a smoke decode, not a WER claim.

- Not bundled in the APK; download-on-demand only after explicit permission
  and confirmation (`download` refuses with `download_permission_required`
  before any fetch otherwise).
- Exact size and SHA-256 verified before a pack is accepted; a mismatch or
  truncated payload removes the `.part` file and keeps nothing.
- Loading a corrupt installed pack removes it and fails closed
  (`pack_hash_mismatch` / `pack_size_mismatch`); a missing pack fails closed
  with `pack_missing` plus the next step.
- One pack active at a time (`load` replaces the previous active pack).
- Only bn / en / hi selection is allowed; the other languages inside a
  multi-language pack file (ru, uk, mr, ur, ...) return
  `language_pack_not_allowed`.
- No network ASR fallback, no cloud speech service.

## Auto-managed voice pack (30 Dec 2026)

No manual download page/button: first launch, first tile tap or assistant
entry calls `android_bridge.voice_pack_auto_ensure` ->
`jumi_runtime/voice_pack_manager.py` (`VoicePackAutoManager`), which reuses
the seated `TinyAsrPackStore` (pinned commit URLs only, size + SHA-256 verify,
atomic install) and the seated `engine_status`.

- **Ready check first**: native `.so` + verified target pack + verified
  Silero VAD -> no download, no network call, only stale temp/old-pack
  cleanup. Missing `.so` -> `unavailable` / `tinyasr_native_library_missing`
  with no fetch.
- **Language**: selected language -> device locale -> last selected language
  when bn/en/hi, otherwise `bn` (exactly one pack; one active pack at a time,
  a switch replaces the old pack and deletes it).
- **Consent once**: network consent is persisted when the first-entry setup
  passes `first_entry_consent` (after microphone permission); per download no
  prompt. Without consent -> `needs_consent`, nothing fetched/written.
- **Single job + persistence**: process-wide lock per state file and the
  verified-installed re-check join concurrent tile taps (the fetch runs once).
  Job state persists atomically in `voice_pack_job.json`; a killed download
  resumes on the next trigger, offline/failed retries use bounded backoff
  (30 s doubling, capped 30 min), stale `.part` files are removed.
- **Storage rule**: peak estimate = compressed pack + extracted pack
  (measured: bn 40,115,488; en-ru-uk 38,257,705; hi-mr-ur 42,916,681 bytes) +
  compressed/extracted VAD (2,204,103 extracted) when missing + the old pack
  until replaced + 4 MiB margin (bn first install = 84,285,138 bytes). Free
  space below the estimate -> no download, temp cleared, one honest status
  line `voice pack er jayga nai` (`blocked_storage` / `low_storage`).
- **Failure rules**: corrupt/truncated/hash mismatch -> temp removed, corrupt
  installed file removed, the previous verified pack stays usable when one
  exists; otherwise fail closed. `ready` is true only when the `.so`, verified
  pack and VAD are all present.
- **UX**: tile/PiP/assistant show `voice ready hocche...` while waiting; the
  microphone capture starts only in the `ready` branch - no fake listening, no
  fake transcript. Offline shows an honest status and retries with the
  backoff wait (bounded attempts per entry); storage block shows `voice pack
  er jayga nai`.
- **Kotlin**: `JumiVoicePack` (device locale, ensure + bounded retry) ->
  `ChaquopyVoiceTransport.voicePackEnsure` -> bridge; `JumiVoiceEntryActivity`
  and `JumiVoiceInteractionSession` call `prepareVoicePackAndCapture`;
  `TinyAsrEngine` drops stale unpacked packs of other languages.

## Honest limits

- **Native `.so` is arm64-v8a only.** The host decode smoke runs on CI
  x86_64 Ubuntu; the Android `.so` is built for aarch64 and verified inside
  both APKs, but it was not executed on a physical phone in this task.
- **Transcript fixtures are hand-written, not ASR recordings**
  (`app/src/test/python/fixtures/voice_transcripts.json`: bn, en, hi and a
  bn/en mixed fixture reported separately). The real decode smoke uses the
  TTS-generated WAV fixtures under `rust/jumi-tinyasr/tests/fixtures/`
  (labelled TTS, not human recordings); both prove routing/decoding only - no
  WER, accuracy or Banglish/Hinglish recognition claim is made.
- **Tile, assistant and PiP flows are code-side + CI tested, not phone
  tested.** No real phone run, no screenshot, no Pixel proof.
- SafetyGate is wired into `PhoneControlGate.execute_plan` only when a caller
  supplies a `SafetyContext`; the voice path's plan/bridge path keeps the
  existing gate, confirm and verification behaviour (voice cannot bypass it -
  proven by the Orchestrator integration test where a refused tool stays
  `not_done` and a confirmation-needing tool only executes after a fresh
  confirm).

## Tests

- `platform/android-voice/app/src/test/python/test_voice_entry_and_tinyasr.py`
  (29 tests): pack registry/pins, permission gating, corrupt/truncated
  rejection with nothing kept, one-pack-at-a-time, missing/corrupt fail
  closed, language lock, entry intent matrix, manifest/tile/PiP source
  contracts, SafetyGate password/payment/destructive/send/stale-screen
  rules, gate integration (block without confirm, confirm path executes,
  unapproved still denied), transcript fixtures through the plan layer,
  empty/garbled transcript fail closed, unverified success not claimed done,
  real Orchestrator Ask & Act integration, bridge functions.
- `VoiceEntrySeatTest.kt` runs in CI (Kotlin unit tests job).
