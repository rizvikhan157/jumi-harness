---
name: web-design-reviewer
description: Review a web page design from HTML the user provides in-app - run the static design checks (document lang, responsive viewport meta, image alt text, form labels, link text, heading order, font-family count), report each finding with a concrete fix, and re-check after every fix. Use when the user asks to review a website design, check the UI, fix the layout, or find design problems. Live browser rendering and screenshot pixel analysis are unavailable on device and are reported honestly, never scored.
license: MIT
allowed-tools: web_design_review_html
metadata:
  version: 1.0.0
  source_url: https://github.com/github/awesome-copilot/blob/ea868734db309b254d2aad21a2e6bc04b71f2304/skills/web-design-reviewer/SKILL.md
  source_commit: ea868734db309b254d2aad21a2e6bc04b71f2304
  copyright: Copyright GitHub, Inc.
  adaptation: adapted
---

# Web Design Reviewer

Adapted from github/awesome-copilot `skills/web-design-reviewer` (MIT,
Copyright GitHub, Inc., commit `ea868734db309b254d2aad21a2e6bc04b71f2304`)
for Jumi's phone-only runtime.

## What changed from the upstream skill

- The upstream workflow inspects a **running website** through Playwright MCP,
  a browser-automation server fetched over the network at run time (an
  unpinned network download). That is not phone-proven and is **not seated**:
  Jumi has no live browser, no render and no download here. Never claim one.
- Review input is only what the **user provides in-app**: HTML text the user
  pastes, or files the user placed in Jumi's own confined notes folder (read
  with the confined note tools). No website is fetched, opened or crawled.
- Findings and fixes come only from the gated `web_design_review_html` tool
  (static HTML checks) plus what the user supplied. Nothing is inferred from
  a page Jumi cannot see.

## Honest limits (say these, do not paper over them)

- **Live browser render: unavailable.** Layout overlap, responsive
  breakpoints and visual consistency cannot be observed on device.
- **Screenshot pixel analysis: unavailable** (no vision provider configured /
  no render). A screenshot's pixels are never scored or described.
- No visual score out of 100 is invented. The only score-like fact is the
  tool's count of static checks that ran, passed and failed.
- If the user asks for something the static checks did not run, answer
  honestly: "not checked on this device" - do not guess a finding.

## Workflow

1. **Collect input.** If the user gave no HTML, ask for the page HTML (or the
   file name in the confined notes folder). Do not fetch a URL yourself; the
   link-opener tool only opens validated links in the device browser and
   returns no page content.
2. **Run the static review once** with `web_design_review_html` on the exact
   HTML the user provided. Do not edit the HTML before the first run.
3. **Report findings by priority**, highest impact first:
   - **P1 - blocking:** missing responsive viewport meta, images with no alt,
     form inputs with no label, links with no readable text.
   - **P2 - clarity:** heading order (starts at h1, no skipped levels),
     document `lang`.
   - **P3 - consistency:** more than two font families.
   For every finding give: check id, what the tool saw, and the concrete fix
   line from the report.
4. **Fix one issue at a time** in the user's HTML (or state the exact change
   when the user asked for advice only), then re-run the tool on the updated
   HTML and report the before/after check count.
5. **Stop after three attempts** on the same issue and ask the user.
6. **Close with the honest limits line** from the report: live browser
   render, screenshot pixel analysis and responsive viewport screenshots were
   not checked and not scored.

## Inspection checklist (what the static checks cover)

| Area | Check id | Severity |
| --- | --- | --- |
| Responsive | `viewport_meta` (width=device-width) | High |
| Accessibility | `img_alt` (every image has alt) | High |
| Accessibility | `form_labels` (label or aria-label) | High |
| Accessibility | `link_text` (readable link name) | High |
| Structure | `heading_order` (starts h1, no skips) | Medium |
| Language | `doc_lang` (html lang) | Medium |
| Consistency | `font_families` (max two) | Low |

Layout, responsive screenshots and visual consistency beyond the table are
**not checked** (no render). Say so; never present them as passed.

## Output format

```
Web design review (static checks only - live render unavailable)
HTML: <chars> chars - <checked> checks: <passed> passed, <failed> failed

P1 <check id>: <what the tool saw>
Fix: <concrete change>

P2 ...

Not checked (unavailable, not scored): live browser render, screenshot
pixel analysis, responsive viewport screenshots.
```

## Boundaries

- Never asks for, stores or sends API keys, cookies or page credentials.
- Never fetches the reviewed site's HTML; only the user-provided text is
  reviewed.
- A disabled skill's tools are refused by the manifest gate; an unconfigured
  host registers no `web_design_review_html` tool at all.
