# Mobile performance (#8): the later phone run

`#8` is proven **code-side only**: the pacing seam and the simulated-pressure
tests are green off-device. Nothing below has been measured on a real phone
yet, and no duration, battery-drop, ms or % number should be quoted until this
run is actually performed and its results are written down.

This file is the exact script for that later run.

## What is being checked

On a low-cost Android phone, Codes heavy work (index, build, test, multi-round
loops) must:

1. pace instead of grinding when the device is hot, low on battery, or short of
   memory;
2. show the exact reason it paused (never silently stop, never silently keep
   going);
3. checkpoint the paused background work in the recovery journal and resume
   only when pressure clears or after an explicit confirmation;
4. shrink indexing/search batch sizes under pressure with honest truncation
   flags;
5. leave light local actions (file list/read/search, IDE save gate) unaffected;
6. keep the UI responsive while heavy work runs.

## Device and build

Record every field before starting:

| Field | Value to capture |
| --- | --- |
| Phone model / codename | |
| Android version + API level | |
| Build fingerprint (`adb shell getprop ro.build.fingerprint`) | |
| RAM total / `lowMemory` threshold (`adb shell cat /proc/meminfo`) | |
| Battery level + charging state at start | |
| Initial thermal status (`adb shell dumpsys thermalservice`) | |
| App build: git SHA, APK variant (debug / lite) + SHA-256 | |
| Ambient conditions (room temperature, phone in hand vs on desk) | |

## Workload script

Use two repositories, so indexing and build/test both get exercised:

- **Small repo**: ~50 files, one runnable test suite (e.g. this repo's
  `tools/cloudflare-relay` or a small Python fixture).
- **Medium repo**: ~1,000-2,000 files with a real Gradle or pytest suite
  (a copy of `platform/android-voice` without build outputs is a good medium
  workload).

For each repo run, in this order, waiting for each step to finish:

1. **Import + index** the repository (first index build).
2. **Search** the index with a broad query (`limit` at default) and run a
   file-text search; note whether truncation flags are reported.
3. **Run tests** (test job), start a second heavy job **while the first is
   running** and capture the second job's `deferred` (`heavy_busy`) outcome.
4. **Build task** for the medium repo (`detect_build` -> `run_build_task` with
   confirmation) if the toolchain is present on the phone; otherwise use the
   test job as the heavy task.
5. **Multi-round loop**: run 3 plan -> edit -> test rounds to exercise the
   repeated heavy cycle.

Repeat the whole pass under each simulated condition, one condition per pass
(return to a cool, charged, idle phone between passes):

| Pass | Condition | How to produce it |
| --- | --- | --- |
| A | Normal | Phone cool, battery > 50% or charging, idle memory |
| B | Thermal pressure | Sustained load (game/benchmark loop or repeated heavy passes) until `dumpsys thermalservice` reports THERMAL_STATUS_MODERATE or worse |
| C | Low battery | Battery at or below 20% while unplugged (stops at 10% pause threshold) |
| D | Memory pressure | Open several large apps, or use a device with <= 3 GB RAM and a large repo, until `MemoryInfo.lowMemory` or available/total <= 20% |

## What to capture for each pass

- **Perf status readout** (`perf_status` / the Codes status line): profile,
  pressure (or `unknown`), active caps, pause reason.
- **Structured perf records** under the app's `_state/perf/` directory (or the
  in-app export): one record per heavy task with profile, signals
  before/after (or `unknown`), duration, outcome, and pause/resume events.
- **Pause/resume events**: exact reason string, the recovery journal task id,
  and the outcome of the resume attempt (with and without confirmation).
- **Signals**: `dumpsys thermalservice` thermal status, battery level and
  charging state, `dumpsys meminfo` available/total at start and end of each
  heavy task.
- **UI responsiveness**: whether scrolling/tapping in Codes stayed smooth while
  the heavy task ran; if it stuttered, note which screen and when.
- **Durations**: wall-clock duration of index, search, test, build and each
  loop round (raw numbers only; no pass/fail threshold is claimed here).
- **Battery drop**: battery percent before and after each pass.
- **Logs and screenshots**:
  - `adb logcat -d > pass-X-logcat.txt`
  - screenshots of the Codes status readout at: task start, paused state
    (reason visible), resumed state, and completion
  - exported perf records JSON for the pass

## Pass criteria (to judge after the run, not before)

- No pass kills or freezes the UI; every heavy task either completes, is
  clearly deferred (`heavy_busy`), or pauses with a visible exact reason.
- Passes B, C, D show the expected profile transition (throttled/paused), a
  journal checkpoint for each pause, and a resume only after pressure cleared
  or an explicit user confirmation.
- Pass D shows reduced index/search caps with `truncated_by_budget` set when
  the cap was reached.
- Records never show a missing signal as `0`; it must read `unknown`.

## Results (fill in after the phone run)

| Pass | Profile seen | Pause reason | Journal task id | Resume outcome | Battery drop | UI stutter? | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A | | | | | | | |
| B | | | | | | | |
| C | | | | | | | |
| D | | | | | | | |

Attach: `pass-A..D` perf record JSON, logcat files, screenshots, and the
device/build table above.
