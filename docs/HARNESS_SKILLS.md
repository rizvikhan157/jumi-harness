# Jumi Harness Skills (2026-12-30)

Base HEAD `732d2b71e78750f7330e282780d8f078e698d591` on
`feat/jumi-beast-architecture`; `main`
`68d56d20962467dc0152f1cf195517dfecd04fec` untouched.

Four fixed harness skills are bundled as plain-text SKILL.md bundles and the
bundled skill lifecycle is seated over Jumi's existing skills/plugins layer.
No package, wheel, AAR or native dependency was added (stdlib only); the SBOM
is unchanged. All new code is original Jumi code except the four adapted
skill texts recorded in `THIRD_PARTY_NOTICES.md` Appendix 6 and in
`docs/DEPENDENCY_LICENSE_INVENTORY.md`.

## Seated skills (fixed set, no substitutions)

| Jumi name | Bundle file | Upstream (fetched 2026-12-30) | Commit | License / holder | Verdict |
| --- | --- | --- | --- | --- | --- |
| `verification-before-completion` | `jumi_runtime/bundled_skills/verification_before_done.md` | obra/superpowers `skills/verification-before-completion/SKILL.md` | `522986dabe61efd8bee711a6ffe30df679cf6195` | MIT, Copyright (c) 2025 Jesse Vincent | adapted |
| `diagnosing-bugs` | `jumi_runtime/bundled_skills/diagnosing_bugs.md` | mattpocock/skills `skills/engineering/diagnosing-bugs/SKILL.md` | `558baad362af1352fb24c7998d758ba15ed8d581` | MIT, Copyright (c) 2026 Matt Pocock | adapted |
| `skill-creator` | `jumi_runtime/bundled_skills/skill_creator.md` | anthropics/skills `skills/skill-creator/SKILL.md` | `719bc4d770751e89b8937629f83a2f87bcdef070` | Apache-2.0, Copyright 2026 Anthropic, PBC | adapted |
| `ci-cd-and-automation` | `jumi_runtime/bundled_skills/ci_cd_and_automation.md` | addyosmani/agent-skills `skills/ci-cd-and-automation/SKILL.md` | `abeb209c43eb9fff62ab078d48c16d8d11d6257c` | MIT, Copyright (c) 2025 Addy Osmani | adapted |

Deferred, not bundled: `web-design-reviewer`
(github/awesome-copilot `skills/web-design-reviewer/SKILL.md`, commit
`ea868734db309b254d2aad21a2e6bc04b71f2304`, MIT, Copyright GitHub, Inc.).
Its reference implementation is an unpinned network download of a browser
automation package, which is not phone-proven. No text, no adapter and no
download were seated; it is recorded here and in the notices only.

### How each seated skill was adapted

- **Verify Before Done** - the rule (Iron Law, gate function, red flags,
  rationalization table) is kept. It is seated smallest: `ProofService`
  (`pocket_runtime/proof.py`) gains `claim_done(task_id, evidence=None)`
  over the existing proof flow. A completion claim is refused unless the
  task already holds fresh evidence: state `proven`/`pushed`, an intact
  artifact manifest, no workspace drift, and - when evidence rows are
  supplied - each row is a real check kind with exit code 0, an output
  digest and a timestamp at or after the task was created. No parallel
  verifier was added.
- **Bug Diagnosis Loop** - the six-phase discipline is kept as text. The
  bash HITL script is replaced by the phone confirm button through the
  permission gate; the headless browser loop is Jumi's existing preview
  driver; test/fuzz/replay loops run only through the existing isolated
  runner. No shell script is seated or run on the phone; a missing tool or
  driver fails closed. GitHub push and Android build-error fixing are
  covered inside this loop and the CI/CD flow.
- **Skill Creator** - every foreign machine path and wording was rewritten
  to Jumi's skills root. `init_skill`, `validate_skill_text`,
  `validate_skill_dir` and `package_skill` in `jumi_runtime/skill_bundles.py`
  keep the upstream init/validate/package behaviour (frontmatter rules,
  kebab-case name, description limits, symlink rejection, size caps,
  `.skill` zip with build artifacts excluded) and run only through Jumi's
  own Python runtime - no subprocess, no network, no eval. Save-skill-from-
  work is seated as `offer_save_from_work` / `confirm_save_from_work`: the
  offer asks `eta skill hishebe save korbo?` only after verified completion
  and writes nothing without the user's explicit confirmation.
- **CI/CD Pipeline Pro** - the guide and examples are rewritten from this
  repo's real `.github/workflows/android-build.yml` (Python runtime tests,
  Kotlin seats, relay tests, debug and lite APK). Every action named is a
  pin already proven in the workflow (`checkout@v4`, `setup-java@v4`,
  `setup-python@v5`, `setup-node@v4`, `gradle/actions/setup-gradle@v4`,
  `android-actions/setup-android@v3`, `upload-artifact@v4`); no generic
  package-manager or cloud-host steps are copied in.

## Bundled skills system (`jumi_runtime/skill_bundles.py`)

`SkillBundleLibrary` extends the existing `SkillRegistry` /
`SkillManifestGate` / allowlist / permission gateway; it is not a second
skills system. A bundle that declares `allowed-tools` registers one `Skill`
in the shared registry with the exact permission union from
`skill_manifest.required_permission_for`, so the manifest gate still judges
every call and a bundle can never introduce a tool outside the allowlist.
Bundles without `allowed-tools` claim nothing and only provide text.

- **Progressive/lazy load.** `index()` and `prompt_block()` carry only the
  frontmatter name + description of enabled skills. `load(name)` and
  `context(query)` return the body only for an enabled skill whose
  description matches the task (or when asked for by name). The Orchestrator
  appends only `prompt_block()` to its model prompt, so the full body is
  never in the initial context.
- **Off toggle.** `set_enabled(name, False)` persists the choice in the
  store JSON (atomic tmp + replace). A disabled skill is absent from the
  index/prompt, never matched, `load` fails closed with `skill_disabled`,
  and a tool-declaring bundle is disabled in the shared registry so the
  manifest gate denies it.
- **Version + rollback.** Every skill has a version. `update()` validates
  the new text first (quick_validate-equivalent rules, allowlisted license,
  allowlisted tools, size caps). Only a valid update replaces the installed
  text; the previous working version is kept and `rollback(name)` restores
  it. An invalid update, a failed registry registration or a failed store
  write restores the previous entry with zero partial writes (the store is
  written tmp + replace, and the tmp file never becomes the store).
- **Catalog install.** Non-bundled skills come only from the separate
  catalog list (`bundled_skills/catalog.json`; injectable for tests) and are
  never auto-installed. `preview_catalog_install(id)` shows license,
  pin/commit, size, files it reads, commands it runs and network use (a
  declarative skill never runs commands, so any non-empty `commands` list is
  refused). `install_catalog(id, confirmed=True)` installs only with the
  explicit confirmation; cancel installs nothing; an already-installed
  entry is reused, not reinstalled.
- **Malformed input fails closed.** An invalid bundled file or store record
  is skipped (`load_skipped`) without breaking the working skill set; a
  corrupt store reports `load_error` and refuses updates/installs while the
  bundled defaults keep working.

## Boundaries and what is not claimed

- No phone-tested badge measurement (model pass count, time, token) and no
  with-skill vs without-skill benchmark is claimed here - those are later
  stages.
- No device, Pixel or phone proof is claimed. Tests are host/CI Python
  tests (plus the existing live-Chrome proof tests where already present).
- Skill texts are instructions only: they are never executed, imported or
  shelled out; any skill script runs only through Jumi's existing isolated
  runner, and fails closed when that runner is unavailable.
- `web-design-reviewer` remains deferred.
