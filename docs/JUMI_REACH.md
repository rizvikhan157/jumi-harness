# Jumi Reach — Agent-Reach power inside Coworker (phone-native)

Date: 30 Dec 2026. Behavior adapted from **Agent-Reach**
(https://github.com/Panniantong/agent-reach, MIT License, Copyright (c) 2025
Agent Eyes), pinned at commit
`6b0b283ef90c6078ba1e49d84bfd8b1b24b05722`. The desktop CLI is **not** seated
as-is: no uv install, no Chrome cookie-state copying off-device, no external
CLI shell-outs, no yt-dlp binary, no new dependency. Every channel is
reimplemented in Jumi's own Python tools (`jumi_runtime/reach.py`) with the
same structured output. MIT attribution is recorded in
`THIRD_PARTY_NOTICES.md` Appendix 9. The SBOM is unchanged (no package
dependency was added).

## Default in Coworker

- Reach is **DEFAULT ON** inside Coworker: no install step, no manual enable,
  no marketplace add. The Coworker agent gets three read-only tools
  (`reach_search`, `reach_read`, `reach_transcript`) whenever Reach is on and
  uses them automatically when a task needs internet information — Reach first
  for reading/searching, phone control second for acting.
- A single **settings toggle** (`Reach: On` by default, in the Jumi settings
  panel; `JumiPrefs.reachEnabled` default `true`, bridged to
  `reach_set_enabled`) lets the user turn Reach off. Off removes the three
  tools and every channel call returns `blocked` / `reach_disabled_by_user`
  with zero network. Nothing else needs setup; the existing first-entry
  permission guidance covers it, and a login-using channel points the user
  straight at that app's login page with a login guide.
- Tool contract (Coworker only; Codes unchanged):
  - `reach_search(query, channels)` → merged structured JSON; each item:
    `channel`, `url`, `title`, `author`, `published_at`, clean `text`
    excerpt, `source_link`.
  - `reach_read(channel + url/id)` → full clean text of one
    post/article/video/page/job (channel auto-detected from the URL when
    omitted).
  - `reach_transcript(url)` → subtitle/transcript text for YouTube, Bilibili
    and Xiaoyuzhou items.

## Channels (all Agent-Reach channels accounted for)

| Channel id | Label | State | Actions | Login? | Mock proof |
| --- | --- | --- | --- | --- | --- |
| `web` | Web | default | search, read | no | working-in-mock (search + read) |
| `github` | GitHub | default | search, read | no | working-in-mock (repo search/read; Codes repo tools unchanged) |
| `youtube` | YouTube | default | search, read, transcript | no | working-in-mock (search/info/subtitle endpoint; unavailable when no captions) |
| `bilibili` | Bilibili | default | search, read, transcript | no | working-in-mock (search/info/subtitle list; unavailable when no subtitle) |
| `v2ex` | V2EX | default | search, read | no | working-in-mock (search/topic+replies) |
| `twitter` | X (Twitter) | login | search, read | own session | login-required-fallback (public wall → own session → login_required / session success) |
| `reddit` | Reddit | login | search, read | own session | login-required-fallback (public JSON → own session → login_required) |
| `linkedin` | LinkedIn | login | search, read | own session | login-required-fallback |
| `xiaohongshu` | XiaoHongShu | login | search, read | own session | login-required-fallback |
| `xueqiu` | Xueqiu | login | search, read | own session | login-required-fallback (public quote first) |
| `boss_zhipin` | Boss Zhipin | login | search, read | own session | login-required-fallback |
| `xiaoyuzhou` | Xiaoyuzhou | login | read, transcript | own session | login-required-fallback for read; transcript honestly-unavailable when the page has no transcript |
| `facebook` | Facebook | experimental | search, read | own session | honestly-unavailable (`layout_or_login_blocked`) when public/login blocks; best-effort own session only |
| `instagram` | Instagram | experimental | search, read | own session | honestly-unavailable (`layout_or_login_blocked`) when blocked; best-effort own session only |

## Login-using channels (own session only)

- They read through the phone's **OWN logged-in session** only: a
  `PhoneSessionReader` (the app's hidden-screen / in-app browser session),
  exactly like the user reading their own feed. Passwords and cookies never
  leave the device and never enter chat, logs, results or the egress ledger.
- Fallback order: public path first → own session → if not logged in,
  `login_required` with a `login_guide` (that app's login URL + "open the app's
  login page, log in once yourself, then confirm to continue"). No credentials
  are requested.
- CAPTCHA / 2FA / human check: the call **pauses** with `status: blocked`,
  `reason: captcha_pause_handoff_to_user`, `handoff: human_check`,
  `needs_user: true`, and resumes only after the user confirms. No bypass, no
  solver, and no fabricated data while paused.
- Experimental channels (Facebook, Instagram) return an honest `unavailable`
  (`layout_or_login_blocked`) when layout/login blocks — never faked data.

## Automatic routing

- A pasted URL is routed by host to its channel: YouTube / Xiaoyuzhou links →
  `transcript`; every other platform link → `read`; unknown hosts → `web`.
- Words route automatically: platform names/aliases (`youtube`, `bilibili`,
  `v2ex`, `github`, `x`/`twitter`, `reddit`, `linkedin`, `xiaohongshu`,
  `xueqiu`, `boss zhipin`, `xiaoyuzhou`, `facebook`, `instagram`, `web`), or
  "all channels" for every channel. With no channel word, `web` is the default.
  Channel and search words are stripped from the query ("search github for
  jumi harness" → channels `[github]`, query `jumi harness`).
- `reach_search` with explicit `channels` merges those channels; each result
  item is tagged with its `channel`; duplicates are collapsed (first occurrence
  wins, normalized URL); `sources` and `channel_backends` report each channel's
  status/backend and `failed_channels` lists every failed channel with its
  status/reason (partial results are marked `partial: true`). Nothing is
  fabricated or silently omitted.

## Network gates + limits

- Permission check: the existing gate/permission hook is consulted before any
  fetch (`permission_denied` fails closed).
- Egress ledger: every public fetch and session read is recorded key-free
  (`purpose: reach:<channel>:<action>`, host, port 443, bytes, allowed/reason,
  `detail: channel=…;action=…`); URLs, queries, cookies, passwords and tokens
  never enter the ledger. Sensitive query params (`token`, `key`, `secret`,
  `password`, `cookie`, `session`, `sig`, …) are redacted from result URLs.
- HTTPS only (seated `tools.validate_https_url`: no userinfo, port 443,
  private/loopback/link-local/cloud-metadata-refused, DNS checked for real
  fetches, every redirect hop re-validated).
- Timeout + size caps (`DEFAULT_TIMEOUT_S = 12`, `MAX_RESPONSE_BYTES = 512
  KiB`; an oversized reply returns `blocked` / `response_too_large`).
- Per-channel rate limit (`DEFAULT_RATE_PER_MINUTE = 16`; exceeding returns
  `blocked` / `rate_limited` before any fetch).
- Honest statuses only: `success` / `network_failed` / `timeout` / `blocked` /
  `login_required` / `unavailable`.
- YouTube/Xiaoyuzhou/Bilibili transcripts use the lightweight subtitle
  endpoint approach adapted to phone; genuinely missing subtitles return
  `unavailable` (`subtitles_unavailable` / `transcript_unavailable`) — no
  invented transcript, no whisper/CLI call.
- Tool results are verified by the registry's existing verifier using the
  Reach cache + audit tail (args digest) — never a re-fetch and never the tool
  blessing itself; forged payloads fail `verification_mismatch`.

## Wiring

- Python: `jumi_runtime/reach.py` (channels, routing, `ReachService`,
  `get_default_reach`), policy rows in `policy.py` (`reach_search`,
  `reach_read`, `reach_transcript`: ALLOW/ROUTINE read-only), registry tools +
  verifier in `tool_registry.py`, `Orchestrator(..., reach_service=)`,
  `specialist_executor.default_orchestrator(..., reach_service=)`,
  `android_bridge.reach_*` / `coworker_reach`, `JumiHub.reach`.
- Kotlin: `JumiReach.kt` (default ON + toggle bridge), `JumiPrefs.reachEnabled`
  (default `true`), `MainActivity` `Reach: On/Off` settings toggle,
  `ChaquopyVoiceTransport.reachStatus` / `reachSetEnabled` / `coworkerReach`.

## Limits

- Mock transports only in CI: no live scrape run, no phone/device test, no
  agent-reach parity claim. Login channels require the phone's own logged-in
  session at runtime; CI proves the fallback and session paths with fakes
  only.
