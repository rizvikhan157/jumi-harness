---
name: ci-cd-and-automation
description: Automate quality gates and CI/CD pipelines. Use when setting up or modifying build and test automation, adding checks, or fixing a failing pipeline such as the Jumi Android build
license: MIT
metadata:
  version: 1.0.0
  source_url: https://github.com/addyosmani/agent-skills/blob/abeb209c43eb9fff62ab078d48c16d8d11d6257c/skills/ci-cd-and-automation/SKILL.md
  source_commit: abeb209c43eb9fff62ab078d48c16d8d11d6257c
  copyright: Copyright (c) 2025 Addy Osmani
  adaptation: adapted
---

# CI/CD and Automation

## Overview

Quality gates exist so no change reaches the branch without passing its tests
and building its artifacts. On Jumi the gate runs on GitHub Actions so the
phone never has to carry the load: the phone does not compile APKs, does not
run the full test matrix, and does not hold CI secrets.

**Shift left:** catch problems in the cheapest job first. A Kotlin compile
failure costs seconds in the seat job; the same failure after an APK build
costs minutes. Static checks before tests, tests before builds, builds before
release.

**Faster is safer:** small, frequent changes are easier to verify and to
revert than one large drop.

## Jumi's real pipeline

One workflow file drives everything: `.github/workflows/android-build.yml`.
It triggers on push to the main and feature branches that touch
`platform/android-voice/**`, `tools/cloudflare-relay/**`, `experiments/**`,
or the workflow itself, on pull requests with the same path filters, and on
manual dispatch. Jobs:

1. **test - Kotlin unit tests and seats.** Downloads the pinned Kotlin
   compiler 1.9.24 (SHA-256 verified before unpacking), then compiles and
   runs the pure-JVM seats (normaliser, wake-word contract, microphone
   handoff, agent team, pocket runtime seats, mode bar, display maths,
   hidden-screen parallel, and others) with `kotlinc` + `java -jar`.
2. **python-test - Python runtime tests.** Python 3.11 with pinned
   `pytest==8.3.4` and `cryptography==44.0.3`; Node 24 for the isolated
   runner's allowlisted Node tests; `JUMI_REQUIRE_CHROME=1` so a missing
   headless Chrome fails the job instead of silently skipping live proof.
   Test files are auto-discovered from `app/src/test/python/test_*.py`
   (excluding the duplicate `tests/test_runtime_s2.py`).
3. **relay-test - Cloudflare relay worker tests.** Node 24 runs
   `node --test worker.test.mjs` in `tools/cloudflare-relay`.
4. **tinyasr-native - TinyASR native engine (arm64-v8a + host decode).**
   Rust 1.89.0 from the pinned rustup-init archive (SHA-256 verified), target
   `aarch64-linux-android`, pinned cargo-ndk 4.1.2, NDK 27.0.12077973. Runs
   `cargo test --release --locked` and the host library, cross-builds
   `libjumi_tinyasr.so` for arm64-v8a, downloads the bn/en/hi packs and the
   Silero VAD to `RUNNER_TEMP` only (size + SHA-256 checked, never
   committed), runs the keyword decode smoke on the committed TTS WAV
   fixtures, and uploads the arm64 `.so` artifact.
5. **build - debug APK.** JDK 17, Gradle 8.7, Android SDK packages
   `platforms;android-34`, `build-tools;34.0.0`, `cmake;3.22.1`,
   `ndk;27.0.12077973`; downloads the TinyASR arm64 artifact into
   `app/src/main/jniLibs/`; `scripts/fetch_deps.sh` downloads and verifies
   the model inputs; `./gradlew :app:assembleDebug`; verifies
   `lib/arm64-v8a/libjumi_tinyasr.so` is inside the APK and prints its size +
   SHA-256; the APK is uploaded as an artifact.
6. **lite - lite debug APK (arm64, no English ASR).** Same toolchain, drops
   the large English ASR model, builds with `-PjumiLite=true`, verifies the
   TinyASR `.so` is inside the APK, prints the SHA-256 and uploads the
   artifact.

Both APK jobs need the `test`, `python-test` and `tinyasr-native` jobs, so a
broken seat, Python test or missing native `.so` blocks every APK.

## Pinned actions

Use only the action versions already proven in this workflow:

| Action | Pin |
|--------|-----|
| `actions/checkout` | `@v4` |
| `actions/setup-java` | `@v4` (temurin, JDK 17) |
| `actions/setup-python` | `@v5` (3.11) |
| `actions/setup-node` | `@v4` (24) |
| `gradle/actions/setup-gradle` | `@v4` (Gradle 8.7) |
| `android-actions/setup-android` | `@v3` |
| `actions/upload-artifact` | `@v4` |
| `actions/download-artifact` | `@v4` |

Never add `@latest`, `@main`, an unpinned action, or a newer major that is
not yet proven in this repository. A new action needs its own review first.
Every tool downloaded in a step (Kotlin compiler, pinned pip, Gradle
dependencies) keeps its exact version or SHA-256 check.

## Quality gate rules

- No gate can be skipped. If a test fails, fix the code; do not disable the
  test. If a seat fails to compile, fix it; do not drop the seat from the
  workflow.
- Upload logs on every outcome (`if: always()`), so a failure can be read
  from the run artifacts instead of guessed.
- Secrets belong in CI secrets, never in the workflow text or in code.
- Keep the path filters tight so docs-only changes do not spend build
  minutes, but never filter out a path a job actually tests.
- When a pipeline exceeds roughly ten minutes, cache dependencies, split
  independent jobs in parallel, and only run what changed - before touching
  the test coverage.

## Feeding CI failures back into the fix loop

When CI fails:

1. Read the failing job and step from the run log (text only; never the
   whole raw log in the conversation).
2. Reproduce the failure with the same pinned toolchain the workflow uses:
   `kotlinc` 1.9.24 and JDK 17 for Kotlin seats; `pytest==8.3.4` on Python
   3.11 for runtime tests; Node 24 for the relay and Node tests.
3. Fix the root cause, rerun the same command, and only then push.
4. Re-check the CI run at the exact new commit; do not report success on a
   stale or red run.

The diagnosing-bugs skill owns the diagnosis discipline for the failure
itself; this section owns the pipeline side.

## GitHub push rules

- Work on a feature branch. Never push, merge, or force-push the base branch
  unless the owner explicitly asks for that exact action.
- Commit only the reviewed change set; no secrets, no stray files, no
  unrelated rewrites.
- Push only after the local checks that can run on this machine pass; the
  rest is verified by the CI run on the pushed commit.

## Android build-error fixing

- Read the exact failing step: seat compile, API level usage, resource,
  manifest, or dependency fetch.
- Check the seat has the pinned imports and no Android-only API where a
  pure-JVM seat runs.
- Keep the NDK/CMake/SDK versions exactly as pinned in the workflow; do not
  "fix" a build by bumping the toolchain without a separate decision.
- After the fix, confirm both the debug and lite jobs produce APKs in CI.

## Common rationalizations

| Rationalization | Reality |
|-----------------|---------|
| "CI is too slow" | Optimise the pipeline; do not skip it. |
| "This change is trivial, skip CI" | Trivial changes break builds. |
| "The test is flaky, just re-run" | Flaky tests mask real bugs; fix the flake. |
| "Manual testing is enough" | Manual checks are not repeatable or enforced. |

## Red flags

- A new workflow step with an unpinned action or unpinned download.
- Logs not uploaded on failure, so failures cannot be diagnosed.
- APK jobs without the test jobs as dependencies.
- Production secrets on a CI runner that only needs test credentials.
- A red run reported as done.

---

Adapted for Jumi from `addyosmani/agent-skills` `ci-cd-and-automation`
(MIT, Copyright (c) 2025 Addy Osmani), commit
`abeb209c43eb9fff62ab078d48c16d8d11d6257c`. Examples are rewritten from
Jumi's real workflow (Kotlin seats, Python runtime tests, relay tests, and
the debug plus lite APK jobs); no generic Node package or cloud-host steps
are carried over.
