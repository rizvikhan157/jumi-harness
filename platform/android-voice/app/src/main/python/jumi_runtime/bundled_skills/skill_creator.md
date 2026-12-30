---
name: skill-creator
description: Create new skills, modify and improve existing skills, and save a verified workflow as a skill. Use when the user wants to create or edit a skill, or after a task completes verifiably and the workflow is worth keeping
license: Apache-2.0
metadata:
  version: 1.0.0
  source_url: https://github.com/anthropics/skills/blob/719bc4d770751e89b8937629f83a2f87bcdef070/skills/skill-creator/SKILL.md
  source_commit: 719bc4d770751e89b8937629f83a2f87bcdef070
  copyright: Copyright 2026 Anthropic, PBC
  adaptation: adapted
---

# Skill Creator

Create new Jumi skills and improve existing ones. A Jumi skill is a plain-text
SKILL.md folder: frontmatter plus instructions. It never carries runnable code
into Jumi's main process, never reaches the network by itself, and never
widens the tool allowlist.

## Where skills live on Jumi

- The skills root is the host-configured skills folder shown in Jumi's skill
  library. Create every skill at `<skills root>/<skill-name>/SKILL.md`.
  Never use any other machine's paths or a personal skills folder.
- Bundled skills ship inside the app and are read-only. A user-created or
  catalog skill lives in the skills root and is installed through Jumi's own
  skill library with explicit confirmation.
- A skill's optional `scripts/` only ever run through Jumi's existing
  isolated runner on a disposable copy. If a script cannot run there, fail
  closed and tell the user - do not invent a runner.

## SKILL.md anatomy

```
<skill-name>/
  SKILL.md        required: frontmatter (name, description) + markdown body
  references/     optional: docs loaded only when the skill needs them
  assets/         optional: templates or files used in output
```

Frontmatter keys allowed by Jumi's validator (the quick_validate rules):

- `name` - required, kebab-case (lowercase letters, digits, hyphens), at most
  64 characters, no leading or trailing hyphen, no double hyphen.
- `description` - required, at most 1024 characters, no angle brackets. This
  is the only thing the agent sees before the skill is loaded, so say both
  what the skill does and when it should trigger.
- `license` - optional; when present it must be an allowed license (MIT,
  Apache-2.0, BSD-2-Clause, BSD-3-Clause, ISC, Unlicense, CC0-1.0).
- `compatibility` - optional, at most 500 characters.
- `allowed-tools` - optional comma-separated list of Jumi tools the skill may
  claim. Every entry must already be in Jumi's tool allowlist; a skill can
  never introduce a tool.
- `metadata` - optional nested keys: `version`, `source_url`, `source_commit`,
  `copyright`, `adaptation` (`adapted`, `pattern-only`, or `original`).

Any other top-level key is rejected. Code-shaped keys (code, command, shell,
script, entrypoint, exec, eval) are rejected outright.

## Progressive disclosure

1. **Metadata** - name plus description only. This is always in the agent's
   context so it can decide whether a skill is relevant.
2. **Body** - the markdown after the frontmatter. Loaded only when the task
   matches the skill or the agent asks for it by name.
3. **Resources** - reference files read only when the body points to them.

Keep the body focused (about 500 lines or fewer); move long checklists into
`references/` and point to them from the body.

## Creating a skill

1. **Capture intent.** What should the skill make Jumi do? When should it
   trigger (which user phrases or situations)? What output format is expected?
   If the current conversation already contains the workflow - the steps
   taken, corrections the user made, the input and output shapes - extract
   them from it and confirm the gaps with the user.
2. **Interview lightly.** Ask about edge cases, formats, and success criteria
   only where the answer changes the skill. Do not write test prompts before
   the basics are settled.
3. **Write the draft.** Use the imperative form, explain the why behind
   constraints instead of stacking capitals, and include concrete examples.
   Keep the description a little pushy so the skill is not under-triggered.
4. **Initialise with Jumi's own tools.** Call `init_skill` from
   `jumi_runtime.skill_bundles` with the skills root, name, and description
   to create `<skills root>/<skill-name>/SKILL.md`. Then edit the body.
5. **Validate.** Call `validate_skill_text` (the quick_validate equivalent)
   on the finished text. It checks the frontmatter rules above, rejects
   symlinks and oversized files, and refuses licenses outside the allowlist.
   Invalid text never replaces a working skill.
6. **Package when needed.** Call `package_skill(skill_dir, output_dir)` to
   produce a `.skill` zip. Packaging validates first, rejects symlinks, and
   leaves out `evals/`, `__pycache__`, `node_modules`, `*.pyc`, and
   `.DS_Store`.

## Testing a skill

Come up with two or three realistic prompts a user would actually say. Run
them through Jumi's own preview or isolated runner where the skill produces
something checkable. Show the outputs to the user inline and ask what to
change. There is no external evaluation CLI or browser viewer here: review
with the user in the conversation.

Improve by: generalising from the feedback instead of overfitting the
examples; keeping the prompt lean (remove parts that make the run waste
steps); explaining the reason behind each instruction; and moving repeated
helper work into `references/` or a runner-bound script when every run needs
it. Repeat until the user is satisfied.

## Save a skill from work

After a task completes and is verifiably done (fresh evidence: test, build,
or live preview proof), Jumi may ask:

> "eta skill hishebe save korbo?"

Ask only after verified completion, never after a failed or unverified task.
Create the skill only on the user's explicit confirmation. With no
confirmation nothing is written. Use Jumi's own offer and confirm helpers so
the confirmation is enforced in code, then validate the saved skill and tell
the user its name and location.

## Updating an existing skill

- Preserve the original name and folder.
- Validate the new text before replacing anything; a valid update keeps the
  previous version so it can be rolled back, an invalid update leaves the
  working version untouched.
- If the installed copy is read-only, copy it to a writable location first,
  edit, validate, then package and hand the user the `.skill` file.

## Safety rules

- No network access, no `eval`, no arbitrary subprocess from a skill.
- A disabled skill is never loaded, matched, or run.
- A catalog skill is installed only by the user from the catalog list, after
  the safety preview is shown and the user confirms.
- Never present copied text as original work; record source, commit, license,
  and whether the skill is adapted or pattern-only.

---

Adapted for Jumi from `anthropics/skills` `skill-creator` (Apache-2.0,
Copyright 2026 Anthropic, PBC), commit
`719bc4d770751e89b8937629f83a2f87bcdef070`. Paths and wording are rewritten
for Jumi's skills root and runner; init, validation, and packaging behaviour
are kept and run only through Jumi's own Python runtime.
