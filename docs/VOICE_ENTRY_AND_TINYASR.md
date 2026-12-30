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
| TinyASR pack lifecycle | `jumi_runtime/tinyasr_packs.py`, `android_bridge` pack functions, `JumiHub.voice_packs` | model source `dkaraush/tinyasr` commit `c2e03f26442ab2e4b9e14c3919a85eede2f86d84` (Apache-2.0 incl. models); Jumi-original code. Native Rust engine NOT seated (pattern-only) |
| Transcript routing + Ask & Act confirm | `phone_control/voice_flow.py` (`VoiceTurnFlow`), bridge `voice_entry_intent` | Jumi-original over existing Orchestrator |
| Kotlin seat + CI step | `app/src/test/java/dev/jumi/voice/VoiceEntrySeatTest.kt`, workflow step "Coworker voice entry seat" | pure-JVM policy checks + source contracts |

## TinyASR packs (locked scope: bn, en, hi)

| Pack | Upstream file | Bytes | SHA-256 |
| --- | --- | --- | --- |
| `bn` Bengali | `models/bn.tzf.gz` | 35,834,382 | `acf676cdf33b97072f83224a5af7af105f1a4d86d7e448b6a4afc5d387cba791` |
| `en` English (`en-ru-uk`) | `models/en-ru-uk.tzf.gz` | 33,400,935 | `5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53` |
| `hi` Hindi (`hi-mr-ur`) | `models/hi-mr-ur.tzf.gz` | 31,845,599 | `5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840` |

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

## Honest limits

- **TinyASR native engine is NOT seated.** It is a Rust library; this repo's
  CI has no Rust/cargo Android build path, so no native library was compiled
  and no inference is claimed. `tinyasr_packs.engine_status()` reports
  `seated: false`; the phone keeps the existing `JumiAsr` (sherpa-onnx, bn
  assets) engine. The pack registry/download/verification/loader is seated.
- **Transcript fixtures are hand-written, not ASR recordings**
  (`app/src/test/python/fixtures/voice_transcripts.json`: bn, en, hi and a
  bn/en mixed fixture reported separately). They prove routing and the
  fail-closed rules only; no WER, accuracy or Banglish/Hinglish recognition
  claim is made.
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
