"""Jumi Reach - phone-native Agent-Reach channels inside Coworker (30 Dec 2026).

Adapted behavior from Agent-Reach (https://github.com/Panniantong/agent-reach,
MIT License, copyright (c) 2025 Agent Eyes), pinned at commit
`6b0b283ef90c6078ba1e49d84bfd8b1b24b05722`. Nothing from the desktop CLI is
run as-is: there is no uv install, no Chrome cookie-state copying, no external
CLI shell-out and no yt-dlp binary. Every channel is reimplemented in Jumi's
own Python tools with the same structured output (see
THIRD_PARTY_NOTICES.md / docs/JUMI_REACH.md).

Reach is DEFAULT-ON inside Coworker (``DEFAULT_ENABLED = True``); a settings
toggle can turn it off. The Coworker agent gets three read-only tools --
``reach_search``, ``reach_read``, ``reach_transcript`` - and routes to the
right channel(s) itself from the user's words or a pasted URL.

Network gates reused: permission check (the registry/gateway still decides),
an egress ledger recorded key-free, HTTPS only, private / loopback /
link-local / cloud-metadata addresses refused, redirect hops re-validated,
timeout + size caps and per-channel rate limits. Injected ``fetch`` doubles
are used by tests (no live scraping in CI).

Honest statuses only: success / network_failed / timeout / blocked /
login_required / unavailable. Partial results list the channels that failed.
Login-using channels read only the phone's OWN logged-in session through a
[PhoneSessionReader] (the app's hidden-screen / in-app browser session); no
password or cookie ever leaves the device, enters chat/logs/ledger, or is
stored here. Not logged in -> open that app's login page and let the user log
in once, then continue after confirmation. CAPTCHA / 2FA / human checks pause
and hand control to the user - never bypassed, never solved, never faked.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import html as _html
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .pocket_runtime.egress import EgressLedger
from .pocket_runtime.secretfree import scrub_text
from .tools import PermissionDenied, validate_https_url

REACH_UPSTREAM_URL = "https://github.com/Panniantong/agent-reach"
REACH_UPSTREAM_COMMIT = "6b0b283ef90c6078ba1e49d84bfd8b1b24b05722"
REACH_UPSTREAM_LICENSE = "MIT"
REACH_CLIENT_VERSION = "jumi-reach-1"

#: Reach is ON by default inside Coworker; the user toggle can turn it off.
DEFAULT_ENABLED = True

STATUS_SUCCESS = "success"
STATUS_NETWORK_FAILED = "network_failed"
STATUS_TIMEOUT = "timeout"
STATUS_BLOCKED = "blocked"
STATUS_LOGIN_REQUIRED = "login_required"
STATUS_UNAVAILABLE = "unavailable"
STATUSES = (
    STATUS_SUCCESS,
    STATUS_NETWORK_FAILED,
    STATUS_TIMEOUT,
    STATUS_BLOCKED,
    STATUS_LOGIN_REQUIRED,
    STATUS_UNAVAILABLE,
)

MAX_RESPONSE_BYTES = 512 * 1024
DEFAULT_TIMEOUT_S = 12.0
DEFAULT_RATE_PER_MINUTE = 16
MAX_QUERY_CHARS = 200
MAX_ITEMS = 10
MAX_TEXT_CHARS = 6000
MAX_EXCERPT_CHARS = 280
MAX_TARGET_CHARS = 500
DEFAULT_CHANNELS = ("web",)


@dataclass(frozen=True)
class ChannelSpec:
    id: str
    label: str
    level: str  # "default" | "login" | "experimental"
    actions: tuple[str, ...]
    login_required: bool
    homepage: str
    login_url: str
    aliases: tuple[str, ...]


#: Every Agent-Reach channel is accounted for here (none silently dropped).
CHANNELS: dict[str, ChannelSpec] = {
    "web": ChannelSpec(
        "web", "Web", "default", ("search", "read"), False,
        "https://duckduckgo.com", "https://duckduckgo.com",
        ("web", "google", "search web", "internet", "online", "ওয়েব", "ইন্টারনেট"),
    ),
    "github": ChannelSpec(
        "github", "GitHub", "default", ("search", "read"), False,
        "https://github.com", "https://github.com/login",
        ("github", "gh", "গিটহাব", "repository", "repo"),
    ),
    "youtube": ChannelSpec(
        "youtube", "YouTube", "default", ("search", "read", "transcript"), False,
        "https://www.youtube.com", "https://accounts.google.com/ServiceLogin?service=youtube",
        ("youtube", "yt", "ইউটিউব", "video", "ভিডিও"),
    ),
    "bilibili": ChannelSpec(
        "bilibili", "Bilibili", "default", ("search", "read", "transcript"), False,
        "https://www.bilibili.com", "https://passport.bilibili.com/login",
        ("bilibili", "b站", "哔哩哔哩", "bili", "বিলিবিলি"),
    ),
    "v2ex": ChannelSpec(
        "v2ex", "V2EX", "default", ("search", "read"), False,
        "https://www.v2ex.com", "https://www.v2ex.com/signin",
        ("v2ex", "v2", "وی۲ایکس"),
    ),
    "twitter": ChannelSpec(
        "twitter", "X (Twitter)", "login", ("search", "read"), True,
        "https://x.com", "https://x.com/i/flow/login",
        ("twitter", "x.com", "tweet", "টুইটার", "x app"),
    ),
    "reddit": ChannelSpec(
        "reddit", "Reddit", "login", ("search", "read"), True,
        "https://www.reddit.com", "https://www.reddit.com/login/",
        ("reddit", "রেডিট", "subreddit"),
    ),
    "linkedin": ChannelSpec(
        "linkedin", "LinkedIn", "login", ("search", "read"), True,
        "https://www.linkedin.com", "https://www.linkedin.com/login",
        ("linkedin", "লিঙ্কডইন", "jobs", "চাকরি"),
    ),
    "xiaohongshu": ChannelSpec(
        "xiaohongshu", "XiaoHongShu", "login", ("search", "read"), True,
        "https://www.xiaohongshu.com", "https://www.xiaohongshu.com/login",
        ("xiaohongshu", "xhs", "小红书", "rednote"),
    ),
    "xueqiu": ChannelSpec(
        "xueqiu", "Xueqiu", "login", ("search", "read"), True,
        "https://xueqiu.com", "https://xueqiu.com/",
        ("xueqiu", "雪球", "stock", "শেয়ার", "quote", "ticker"),
    ),
    "boss_zhipin": ChannelSpec(
        "boss_zhipin", "Boss Zhipin", "login", ("search", "read"), True,
        "https://www.zhipin.com", "https://www.zhipin.com/web/user/?ka=header-login",
        ("boss", "boss zhipin", "boss直聘", "zhipin", "employer"),
    ),
    "xiaoyuzhou": ChannelSpec(
        "xiaoyuzhou", "Xiaoyuzhou", "login", ("read", "transcript"), True,
        "https://www.xiaoyuzhoufm.com", "https://www.xiaoyuzhoufm.com/",
        ("xiaoyuzhou", "小宇宙", "podcast", "পডকাস্ট"),
    ),
    "facebook": ChannelSpec(
        "facebook", "Facebook", "experimental", ("search", "read"), True,
        "https://www.facebook.com", "https://www.facebook.com/login",
        ("facebook", "fb", "ফেসবুক"),
    ),
    "instagram": ChannelSpec(
        "instagram", "Instagram", "experimental", ("search", "read"), True,
        "https://www.instagram.com", "https://www.instagram.com/accounts/login/",
        ("instagram", "ig", "ইনস্টাগ্রাম"),
    ),
}

CHANNEL_ORDER = tuple(CHANNELS.keys())

#: Host suffix -> channel for a pasted URL.
_HOST_TO_CHANNEL: tuple[tuple[str, str], ...] = (
    ("youtube.com", "youtube"), ("youtu.be", "youtube"),
    ("bilibili.com", "bilibili"), ("b23.tv", "bilibili"),
    ("v2ex.com", "v2ex"),
    ("github.com", "github"),
    ("x.com", "twitter"), ("twitter.com", "twitter"),
    ("reddit.com", "reddit"), ("redd.it", "reddit"),
    ("linkedin.com", "linkedin"),
    ("xiaohongshu.com", "xiaohongshu"), ("xhslink.com", "xiaohongshu"),
    ("xueqiu.com", "xueqiu"),
    ("zhipin.com", "boss_zhipin"),
    ("xiaoyuzhoufm.com", "xiaoyuzhou"),
    ("facebook.com", "facebook"), ("fb.com", "facebook"),
    ("instagram.com", "instagram"),
)

_LOGIN_MARKERS = (
    "log in to x", "sign in to x", "login required", "/i/flow/login",
    "please log in", "please sign in", "you must be logged in",
    "session expired", "create account", "enter your password",
)
_CAPTCHA_MARKERS = (
    "captcha", "verify you are human", "are you a robot", "human verification",
    "two-factor", "2fa", "verification code", "security check",
    "unusual traffic", "anomaly", "slider challenge", "人机验证", "验证码",
)
_HUMAN_CHECK_REASON = "captcha_pause_handoff_to_user"
_LOGIN_GUIDE_INSTRUCTION = (
    "Open the app's login page, log in once yourself, then confirm to continue. "
    "Jumi never asks for your password or cookie."
)


# ---------------------------------------------------------------------------
# URL safety (query strings allowed; private/loopback/metadata refused)
# ---------------------------------------------------------------------------


def validate_reach_url(url: Any) -> str:
    """Validate an https public URL for a Reach request; raises PermissionDenied.

    Uses the seated `tools.validate_https_url` policy (https only, no
    userinfo, port 443, private/loopback/link-local/metadata refused, DNS
    resolution checked for real fetches, redirect hops re-validated). Query
    strings are allowed here because search URLs need them.
    """
    if not isinstance(url, str):
        raise PermissionDenied("url is not an allowed https link")
    text = url.strip()
    if not text or len(text) > 2048:
        raise PermissionDenied("url is not an allowed https link")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise PermissionDenied("url is not an allowed https link")
    return validate_https_url(text)


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _validate_syntax_only(url: str) -> str:
    """Cheap URL policy check used before any (possibly mocked) fetch."""
    text = str(url or "").strip()
    if not text or len(text) > 2048:
        raise PermissionDenied("url is not an allowed https link")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        raise PermissionDenied("url is not an allowed https link")
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise PermissionDenied("url is not an allowed https link") from None
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise PermissionDenied("url is not an allowed https link")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise PermissionDenied("url is not an allowed https link")
    if port is not None and port != 443:
        raise PermissionDenied("url is not an allowed https link")
    host = parts.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(
        (".local", ".internal", ".home", ".lan", ".localhost")
    ):
        raise PermissionDenied("url is not an allowed https link")
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
    ):
        raise PermissionDenied("url is not an allowed https link")
    return text


# ---------------------------------------------------------------------------
# Fetch layer: validated https, capped, ledgered (key-free), rate limited
# ---------------------------------------------------------------------------


class ReachBlocked(Exception):
    def __init__(self, reason: str, status: str = STATUS_BLOCKED) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class ReachTimeout(Exception):
    pass


class ReachNetworkFailed(Exception):
    pass


def _iso(epoch: Any) -> str:
    try:
        value = float(epoch)
        if value > 10_000_000_000:
            value /= 1000.0
        return _dt.datetime.fromtimestamp(value, tz=_dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except Exception:  # noqa: BLE001
        return ""


def _default_fetch(
    url: str, headers: dict[str, str] | None, timeout_s: float, max_bytes: int
) -> dict[str, Any]:
    """Real network fetch over the seated validated https opener."""
    from .tools import open_validated_https

    response = open_validated_https(url, headers=headers or {}, timeout=timeout_s)
    try:
        raw = response.read(max_bytes + 1)
        status = int(getattr(response, "status", 200) or 200)
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
    if len(raw) > max_bytes:
        raise ReachBlocked("response_too_large")
    return {"status": status, "text": raw.decode("utf-8", errors="replace")}


class RateLimiter:
    """Per-channel sliding-window limit; exceeding fails closed (no fetch)."""

    def __init__(
        self, *, per_minute: int = DEFAULT_RATE_PER_MINUTE,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._per_minute = max(1, int(per_minute))
        self._clock = clock or time.time
        self._hits: dict[str, list[float]] = {}

    def allow(self, channel: str) -> bool:
        now = float(self._clock())
        window = [t for t in self._hits.get(channel, []) if now - t < 60.0]
        if len(window) >= self._per_minute:
            self._hits[channel] = window
            return False
        window.append(now)
        self._hits[channel] = window
        return True

    def reset(self, channel: str | None = None) -> None:
        if channel is None:
            self._hits.clear()
        else:
            self._hits.pop(channel, None)


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "iframe", "template", "head"}
    _BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6",
              "tr", "section", "article", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self.title_parts: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if name in self._SKIP:
            self._skip_depth += 1
        elif name == "title":
            self._in_title = True
        elif name in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif name == "title":
            self._in_title = False
        elif name in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth == 0 and data:
            self.parts.append(data)


def strip_html(raw: Any, *, max_chars: int = MAX_TEXT_CHARS) -> tuple[str, str]:
    """(clean text, title) from HTML; never executes anything."""
    text = str(raw or "")
    if len(text) > 2_000_000:
        text = text[:2_000_000]
    parser = _TextExtractor()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML never crashes a read
        pass
    body = "".join(parser.parts)
    lines = [" ".join(line.split()) for line in body.splitlines()]
    clean = "\n".join(line for line in lines if line)
    clean = _html.unescape(clean)[:max_chars]
    title = " ".join("".join(parser.title_parts).split())
    return clean, _html.unescape(title)[:300]


def _clean_inline(raw: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", str(raw or ""))
    return " ".join(_html.unescape(text).split())


def _excerpt(text: str, limit: int = MAX_EXCERPT_CHARS) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _parse_json(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) and raw.strip() else None
    except ValueError:
        return None


def _first_json_object(raw: str, marker: str) -> Any:
    """Extract the JSON object that follows `marker = ` (YouTube page state)."""
    idx = raw.find(marker)
    if idx < 0:
        return None
    start = raw.find("{", idx)
    if start < 0:
        return None
    depth = 0
    in_str = False
    escape = False
    for i in range(start, min(len(raw), start + 2_000_000)):
        ch = raw[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(raw[start: i + 1])
                except ValueError:
                    return None
    return None


_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "auth", "authorization", "key", "api_key",
    "apikey", "secret", "password", "passwd", "cookie", "cookies", "session",
    "sessionid", "sid", "sig", "signature", "code", "state",
})


def _scrub_url(url: Any) -> str:
    """Strip sensitive query params from any URL placed in a result/log."""
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text)
        if not parts.query:
            return text
        kept = []
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in _SENSITIVE_QUERY_KEYS:
                kept.append((key, "[REDACTED]"))
            else:
                kept.append((key, value))
        query = urllib.parse.urlencode(kept)
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, query, parts.fragment)
        )
    except Exception:  # noqa: BLE001
        return text


def _item(
    channel: str, *, url: str, title: str, author: str = "",
    published_at: str = "", text: str = "", source_link: str = "",
) -> dict[str, Any]:
    clean_url = _scrub_url(url or "")
    return {
        "channel": channel,
        "url": clean_url,
        "title": str(title or ""),
        "author": str(author or ""),
        "published_at": str(published_at or ""),
        "text": _excerpt(text),
        "source_link": _scrub_url(source_link or url or ""),
    }


def _result(
    status: str, *, channel: str = "", action: str = "", reason: str = "",
    items: list[dict[str, Any]] | None = None, text: str = "", title: str = "",
    url: str = "", author: str = "", published_at: str = "",
    backend: str = "", extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean_url = _scrub_url(url)
    out: dict[str, Any] = {
        "schema": "jumi.reach.v1",
        "ok": status == STATUS_SUCCESS,
        "status": status,
        "reason": reason,
        "channel": channel,
        "action": action,
        "backend": backend,
        "url": clean_url,
        "title": title,
        "author": author,
        "published_at": published_at,
        "text": text,
        "source_link": clean_url,
    }
    if items is not None:
        out["items"] = items
    if extra:
        out.update(extra)
    return out


def login_guide(channel: str) -> dict[str, Any]:
    spec = CHANNELS.get(channel)
    return {
        "channel": channel,
        "label": spec.label if spec else channel,
        "login_url": spec.login_url if spec else "",
        "instruction": _LOGIN_GUIDE_INSTRUCTION,
        "needs_user": True,
        "resume_after_confirmation": True,
        "passwords_or_cookies_requested": False,
    }


def human_check_result(channel: str, *, action: str = "", reason: str = "") -> dict[str, Any]:
    """CAPTCHA / 2FA / human check: pause, hand control to the user, no bypass."""
    return _result(
        STATUS_BLOCKED, channel=channel, action=action,
        reason=reason or _HUMAN_CHECK_REASON,
        extra={
            "needs_user": True,
            "resume_after_confirmation": True,
            "handoff": "human_check",
            "login_guide": login_guide(channel),
        },
    )


def _detect_login_or_captcha(html_text: str) -> str:
    low = (html_text or "").lower()[:200_000]
    if any(marker in low for marker in _CAPTCHA_MARKERS):
        return "captcha"
    if any(marker in low for marker in _LOGIN_MARKERS):
        return "login"
    return ""


# ---------------------------------------------------------------------------
# Phone session reader interface (own logged-in app session only)
# ---------------------------------------------------------------------------


class PhoneSessionReader:
    """Reads the phone's OWN logged-in session in that app (hidden screen /
    in-app browser), exactly like the user reading their own feed.

    Implementations never receive, store or return passwords or cookies.
    ``open`` returns a dict with ``status`` in success / login_required /
    human_check / blocked / unavailable and optional page fields.
    """

    def open(self, channel: str, action: str, target: str) -> dict[str, Any]:  # pragma: no cover
        return {"status": STATUS_UNAVAILABLE, "reason": "session_host_unavailable"}


class NullSessionReader(PhoneSessionReader):
    """No host session attached: honest login_required with a login guide."""

    def open(self, channel: str, action: str, target: str) -> dict[str, Any]:
        return {"status": STATUS_LOGIN_REQUIRED, "reason": "not_logged_in",
                "needs_user": True}


class HostSessionReader(PhoneSessionReader):
    """On-device own-session host bridge (Kotlin WebView/CookieManager).

    The host performs the HTTPS request with the app's OWN logged-in cookies
    inside Kotlin, so cookies, tokens and passwords never cross into Python,
    chat, results, logs or the egress ledger. Only page content + status leave
    the host, and any credential-shaped field is dropped before it can reach
    a result. CAPTCHA/human checks always pause with the handoff token; they
    are never solved or bypassed.
    """

    _ALLOWED_FIELDS = frozenset({
        "status", "reason", "html", "text", "title", "page_title", "url",
        "final_url", "needs_user", "handoff",
    })
    _SECRET_FIELD_RE = re.compile(
        r"(?i)(cookie|authorization|bearer|token|password|passwd|secret|api[_-]?key|set-cookie)"
    )

    def __init__(self, host: Any = None) -> None:
        self._host = host

    def open(self, channel: str, action: str, target: str) -> dict[str, Any]:
        host = self._host
        if host is None:
            return {"status": STATUS_LOGIN_REQUIRED, "reason": "not_logged_in",
                    "needs_user": True}
        try:
            raw = host.open(channel, action, target) if hasattr(host, "open") else host(
                channel, action, target)
        except Exception:  # noqa: BLE001 - host fault fails closed
            return {"status": STATUS_UNAVAILABLE, "reason": "session_host_error"}
        if not isinstance(raw, Mapping):
            return {"status": STATUS_UNAVAILABLE, "reason": "session_host_bad_reply"}
        clean: dict[str, Any] = {}
        for key, value in raw.items():
            ks = str(key)
            if ks not in self._ALLOWED_FIELDS or self._SECRET_FIELD_RE.search(ks):
                continue
            clean[ks] = value
        status = str(clean.get("status") or "").strip().lower()
        page = str(clean.get("html") or clean.get("text") or "").lower()
        url = str(clean.get("final_url") or clean.get("url") or "").lower()
        captcha = any(tok in page for tok in ("captcha", "recaptcha", "hcaptcha", "verify you are human"))
        login = ("type=\"password\"" in page or "name=\"password\"" in page
                 or "/login" in url or "/signin" in url or "/account/login" in url)
        if status == "human_check" or (status == STATUS_SUCCESS and captcha):
            return {"status": "human_check",
                    "reason": "captcha_pause_handoff_to_user", "handoff": "human_check"}
        if status == STATUS_LOGIN_REQUIRED or (status == STATUS_SUCCESS and login):
            return {"status": STATUS_LOGIN_REQUIRED, "reason": "not_logged_in",
                    "needs_user": True}
        if status != STATUS_SUCCESS:
            reason = str(clean.get("reason") or "session_host_unavailable")[:64]
            return {"status": STATUS_UNAVAILABLE, "reason": reason}
        out: dict[str, Any] = {"status": STATUS_SUCCESS, "reason": "ok"}
        if "html" in clean and clean["html"] is not None:
            out["html"] = str(clean["html"])[:120000]
        if "text" in clean and clean["text"] is not None:
            out["text"] = str(clean["text"])[:120000]
        if url:
            out["url"] = str(clean.get("final_url") or clean.get("url"))[:500]
        return out


_HOST_SESSION_HOST: Any = None


def configure_host_session_reader(host: Any = None) -> dict[str, Any]:
    """Install the on-device own-session host (or None to restore Null reader)."""
    global _HOST_SESSION_HOST
    if host is not None and not callable(getattr(host, "open", None)) and not callable(host):
        return {"ok": False, "reason": "session_host_not_callable"}
    _HOST_SESSION_HOST = host
    return {"ok": True, "configured": host is not None}


def get_default_session_reader() -> PhoneSessionReader:
    if _HOST_SESSION_HOST is not None:
        return HostSessionReader(_HOST_SESSION_HOST)
    return NullSessionReader()


# ---------------------------------------------------------------------------
# Channel implementations (phone-native parsers)
# ---------------------------------------------------------------------------


class _ChannelBase:
    channel_id = ""

    def __init__(self, service: "ReachService") -> None:
        self._service = service

    def search(self, query: str) -> dict[str, Any]:  # pragma: no cover - overridden
        return _result(STATUS_UNAVAILABLE, channel=self.channel_id, action="search",
                       reason="action_not_supported")

    def read(self, target: str) -> dict[str, Any]:  # pragma: no cover - overridden
        return _result(STATUS_UNAVAILABLE, channel=self.channel_id, action="read",
                       reason="action_not_supported")

    def transcript(self, target: str) -> dict[str, Any]:
        return _result(STATUS_UNAVAILABLE, channel=self.channel_id, action="transcript",
                       reason="action_not_supported")

    # -- helpers -------------------------------------------------------------

    def _get(self, url: str, action: str, *, headers: dict[str, str] | None = None
             ) -> dict[str, Any]:
        return self._service._fetch_get(url, channel=self.channel_id, action=action,
                                        headers=headers)

    def _search_fail(self, fetch: Mapping[str, Any]) -> dict[str, Any]:
        return _result(str(fetch.get("status") or STATUS_NETWORK_FAILED),
                       channel=self.channel_id, action="search",
                       reason=str(fetch.get("reason") or "fetch_failed"))

    def _read_fail(self, fetch: Mapping[str, Any], action: str = "read") -> dict[str, Any]:
        return _result(str(fetch.get("status") or STATUS_NETWORK_FAILED),
                       channel=self.channel_id, action=action,
                       reason=str(fetch.get("reason") or "fetch_failed"))


class WebChannel(_ChannelBase):
    channel_id = "web"

    def search(self, query: str) -> dict[str, Any]:
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query)
        fetched = self._get(url, "search")
        if not fetched.get("ok"):
            return self._search_fail(fetched)
        raw = fetched.get("text") or ""
        if _detect_login_or_captcha(raw) == "captcha":
            return human_check_result("web", action="search")
        items: list[dict[str, Any]] = []
        anchor = re.compile(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            re.IGNORECASE | re.DOTALL,
        )
        snippet = re.compile(
            r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>',
            re.IGNORECASE | re.DOTALL,
        )
        snippets = [_clean_inline(m) for m in snippet.findall(raw)]
        for index, match in enumerate(anchor.finditer(raw)):
            href = _html.unescape(match.group(1))
            link = _unwrap_ddg(href)
            if not link or not link.startswith("https://"):
                continue
            title = _clean_inline(match.group(2))
            excerpt = snippets[index] if index < len(snippets) else ""
            items.append(_item("web", url=link, title=title, text=excerpt,
                               source_link=link))
            if len(items) >= MAX_ITEMS:
                break
        return _result(STATUS_SUCCESS, channel="web", action="search", items=items,
                       backend="public")

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if not fetched.get("ok"):
            return self._read_fail(fetched)
        raw = fetched.get("text") or ""
        check = _detect_login_or_captcha(raw)
        if check == "captcha":
            return human_check_result("web", action="read")
        body, title = strip_html(raw)
        if not body.strip():
            return _result(STATUS_UNAVAILABLE, channel="web", action="read",
                           reason="empty_page", url=url)
        return _result(STATUS_SUCCESS, channel="web", action="read", url=url,
                       title=title, text=body, backend="public")


def _unwrap_ddg(href: str) -> str:
    try:
        parts = urllib.parse.urlsplit(href)
        if parts.netloc.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
            query = urllib.parse.parse_qs(parts.query)
            target = (query.get("uddg") or [""])[0]
            return target
        return href
    except Exception:  # noqa: BLE001
        return ""


def _normalize_url(target: Any) -> str:
    text = str(target or "").strip()
    if text.startswith("//"):
        text = "https:" + text
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        text = "https://" + text
    return text


class GitHubChannel(_ChannelBase):
    channel_id = "github"

    _REPO_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/issues/(\d+))?")

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://api.github.com/search/repositories?q="
               + urllib.parse.quote_plus(query) + "&per_page=%d" % MAX_ITEMS)
        fetched = self._get(url, "search",
                            headers={"Accept": "application/vnd.github+json"})
        if not fetched.get("ok"):
            return self._search_fail(fetched)
        data = _parse_json(fetched.get("text"))
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return _result(STATUS_UNAVAILABLE, channel="github", action="search",
                           reason="bad_response")
        items = []
        for row in rows[:MAX_ITEMS]:
            if not isinstance(row, dict):
                continue
            full = str(row.get("full_name") or "")
            owner = row.get("owner") if isinstance(row.get("owner"), dict) else {}
            html_url = str(row.get("html_url") or ("https://github.com/" + full))
            items.append(_item(
                "github", url=html_url, title=full,
                author=str(owner.get("login") or ""),
                published_at=str(row.get("updated_at") or ""),
                text=str(row.get("description") or ""), source_link=html_url,
            ))
        return _result(STATUS_SUCCESS, channel="github", action="search", items=items,
                       backend="public")

    def read(self, target: str) -> dict[str, Any]:
        text = str(target or "").strip()
        repo_match = re.search(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text)
        url_match = self._REPO_RE.search(text)
        owner = repo = issue = ""
        if url_match:
            owner, repo, issue = url_match.group(1), url_match.group(2), url_match.group(3) or ""
        elif repo_match and not text.startswith("http"):
            owner, repo = repo_match.group(1), repo_match.group(2)
        if not owner or not repo:
            return _result(STATUS_UNAVAILABLE, channel="github", action="read",
                           reason="repo_target_required")
        if issue:
            api = "https://api.github.com/repos/%s/%s/issues/%s" % (owner, repo, issue)
        else:
            api = "https://api.github.com/repos/%s/%s" % (owner, repo)
        fetched = self._get(api, "read", headers={"Accept": "application/vnd.github+json"})
        if not fetched.get("ok"):
            return self._read_fail(fetched)
        data = _parse_json(fetched.get("text"))
        if not isinstance(data, dict):
            return _result(STATUS_UNAVAILABLE, channel="github", action="read",
                           reason="bad_response")
        html_url = str(data.get("html_url") or ("https://github.com/%s/%s" % (owner, repo)))
        if issue:
            user = data.get("user") if isinstance(data.get("user"), dict) else {}
            body = strip_html(str(data.get("body") or ""))[0]
            return _result(STATUS_SUCCESS, channel="github", action="read", url=html_url,
                           title=str(data.get("title") or ""),
                           author=str(user.get("login") or ""),
                           published_at=str(data.get("created_at") or ""),
                           text=body, backend="public")
        desc = str(data.get("description") or "")
        lines = [desc, "language: %s" % data.get("language", ""),
                 "stars: %s" % data.get("stargazers_count", ""),
                 "default branch: %s" % data.get("default_branch", "")]
        body = "\n".join(line for line in lines if line.strip())[:MAX_TEXT_CHARS]
        full_owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
        return _result(STATUS_SUCCESS, channel="github", action="read", url=html_url,
                       title=str(data.get("full_name") or (owner + "/" + repo)),
                       author=str(full_owner.get("login") or owner),
                       published_at=str(data.get("updated_at") or ""),
                       text=body, backend="public")


class YouTubeChannel(_ChannelBase):
    channel_id = "youtube"

    @staticmethod
    def video_id(target: str) -> str:
        text = str(target or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
            return text
        try:
            parts = urllib.parse.urlsplit(_normalize_url(text))
        except ValueError:
            return ""
        if parts.hostname and parts.hostname.endswith("youtu.be"):
            vid = parts.path.strip("/").split("/")[0]
            return vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else ""
        query = urllib.parse.parse_qs(parts.query)
        vid = (query.get("v") or [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return vid
        match = re.search(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})", parts.path)
        return match.group(1) if match else ""

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.youtube.com/results?search_query="
               + urllib.parse.quote_plus(query) + "&hl=en")
        fetched = self._get(url, "search")
        if not fetched.get("ok"):
            return self._search_fail(fetched)
        raw = fetched.get("text") or ""
        if _detect_login_or_captcha(raw) == "captcha":
            return human_check_result("youtube", action="search")
        data = _first_json_object(raw, "ytInitialData =") or _first_json_object(
            raw, "var ytInitialData =")
        items: list[dict[str, Any]] = []
        for renderer in _walk_dicts(data, "videoRenderer"):
            vid = str(renderer.get("videoId") or "")
            if not vid:
                continue
            title = _runs_text(renderer.get("title"))
            owner = _runs_text(renderer.get("ownerText")) or _runs_text(
                renderer.get("longBylineText"))
            published = str((renderer.get("publishedTimeText") or {}).get("simpleText") or "")
            snippet = _runs_text(renderer.get("descriptionSnippet")) or _runs_text(
                renderer.get("detailedMetadataSnippets"))
            link = "https://www.youtube.com/watch?v=" + vid
            items.append(_item("youtube", url=link, title=title, author=owner,
                               published_at=published, text=snippet, source_link=link))
            if len(items) >= MAX_ITEMS:
                break
        return _result(STATUS_SUCCESS, channel="youtube", action="search", items=items,
                       backend="public")

    def read(self, target: str) -> dict[str, Any]:
        vid = self.video_id(target)
        if not vid:
            return _result(STATUS_UNAVAILABLE, channel="youtube", action="read",
                           reason="video_id_required")
        link = "https://www.youtube.com/watch?v=" + vid + "&hl=en"
        fetched = self._get(link, "read")
        if not fetched.get("ok"):
            return self._read_fail(fetched)
        raw = fetched.get("text") or ""
        details = self._player_details(raw)
        title = str(details.get("title") or "")
        if not title:
            _, html_title = strip_html(raw)
            title = html_title
        if not title and not details:
            return _result(STATUS_UNAVAILABLE, channel="youtube", action="read",
                           reason="video_unavailable", url=link)
        return _result(
            STATUS_SUCCESS, channel="youtube", action="read", url=link, title=title,
            author=str(details.get("author") or ""),
            published_at=str(details.get("published") or ""),
            text=str(details.get("description") or "")[:MAX_TEXT_CHARS],
            backend="public",
        )

    def _player_details(self, raw: str) -> dict[str, Any]:
        player = _first_json_object(raw, "ytInitialPlayerResponse =") or _first_json_object(
            raw, '"playerResponse":')
        if not isinstance(player, dict):
            return {}
        details = player.get("videoDetails") if isinstance(
            player.get("videoDetails"), dict) else {}
        micro = player.get("microformat") if isinstance(
            player.get("microformat"), dict) else {}
        renderer = micro.get("playerMicroformatRenderer") if isinstance(
            micro.get("playerMicroformatRenderer"), dict) else {}
        return {
            "title": str(details.get("title") or renderer.get("title", {}).get("simpleText") or ""),
            "author": str(details.get("author") or ""),
            "description": str(details.get("shortDescription") or ""),
            "published": str(renderer.get("publishDate") or ""),
        }

    def transcript(self, target: str) -> dict[str, Any]:
        vid = self.video_id(target)
        if not vid:
            return _result(STATUS_UNAVAILABLE, channel="youtube", action="transcript",
                           reason="video_id_required")
        link = "https://www.youtube.com/watch?v=" + vid + "&hl=en"
        fetched = self._get(link, "transcript")
        if not fetched.get("ok"):
            return self._read_fail(fetched, action="transcript")
        raw = fetched.get("text") or ""
        tracks = self._caption_tracks(raw)
        if not tracks:
            return _result(STATUS_UNAVAILABLE, channel="youtube", action="transcript",
                           reason="subtitles_unavailable", url=link)
        chosen = self._pick_track(tracks)
        base = str(chosen.get("baseUrl") or chosen.get("url") or "")
        if not base.startswith("https://"):
            return _result(STATUS_UNAVAILABLE, channel="youtube", action="transcript",
                           reason="subtitles_unavailable", url=link)
        if "fmt=" not in base:
            base += ("&" if "?" in base else "?") + "fmt=json3"
        sub = self._get(base, "transcript")
        if not sub.get("ok"):
            return self._read_fail(sub, action="transcript")
        text = _parse_captions(sub.get("text") or "")
        if not text.strip():
            return _result(STATUS_UNAVAILABLE, channel="youtube", action="transcript",
                           reason="subtitles_unavailable", url=link)
        return _result(STATUS_SUCCESS, channel="youtube", action="transcript", url=link,
                       title=str(self._player_details(raw).get("title") or ""),
                       text=text[:MAX_TEXT_CHARS],
                       extra={"language": str(chosen.get("languageCode") or "")},
                       backend="public")

    def _caption_tracks(self, raw: str) -> list[dict[str, Any]]:
        player = _first_json_object(raw, "ytInitialPlayerResponse =") or _first_json_object(
            raw, '"playerResponse":')
        if not isinstance(player, dict):
            player = _first_json_object(raw, '"captions":')
        if not isinstance(player, dict):
            # Fallback: find captionTracks array anywhere in the page JSON blob.
            idx = raw.find('"captionTracks":')
            if idx < 0:
                return []
            start = raw.find("[", idx)
            if start < 0:
                return []
            depth = 0
            for i in range(start, min(len(raw), start + 500_000)):
                if raw[i] == "[":
                    depth += 1
                elif raw[i] == "]":
                    depth -= 1
                    if depth == 0:
                        try:
                            parsed = json.loads(raw[start: i + 1])
                        except ValueError:
                            return []
                        return [t for t in parsed if isinstance(t, dict)]
            return []
        captions = player.get("captions")
        if not isinstance(captions, dict):
            return []
        renderer = captions.get("playerCaptionsTracklistRenderer")
        if not isinstance(renderer, dict):
            return []
        tracks = renderer.get("captionTracks")
        if not isinstance(tracks, list):
            return []
        return [t for t in tracks if isinstance(t, dict)]

    @staticmethod
    def _pick_track(tracks: list[dict[str, Any]]) -> dict[str, Any]:
        preferred = ("en", "bn", "hi")
        for lang in preferred:
            for track in tracks:
                if str(track.get("languageCode") or "").lower().startswith(lang):
                    if "asr" not in str(track.get("kind") or "").lower():
                        return track
        for track in tracks:
            if "asr" not in str(track.get("kind") or "").lower():
                return track
        return tracks[0]


def _walk_dicts(node: Any, key: str) -> Iterable[dict[str, Any]]:
    stack = [node]
    seen = 0
    while stack and seen < 20_000:
        current = stack.pop()
        seen += 1
        if isinstance(current, dict):
            for name, value in current.items():
                if name == key and isinstance(value, dict):
                    yield value
                else:
                    stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)


def _runs_text(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    if isinstance(node.get("simpleText"), str):
        return str(node["simpleText"])
    runs = node.get("runs")
    if isinstance(runs, list):
        return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict))
    if isinstance(node.get("content"), str):
        return str(node["content"])
    return ""


def _parse_captions(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    data = _parse_json(text)
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        out: list[str] = []
        for event in data["events"]:
            if not isinstance(event, dict):
                continue
            segs = event.get("segs")
            if isinstance(segs, list):
                chunk = "".join(str(s.get("utf8") or "") for s in segs if isinstance(s, dict))
                chunk = chunk.replace("\n", " ").strip()
                if chunk:
                    out.append(chunk)
        return " ".join(out)
    # Timedtext XML fallback: <text ...>...</text>
    parts = re.findall(r"<text[^>]*>(.*?)</text>", text, flags=re.DOTALL | re.IGNORECASE)
    cleaned = [re.sub(r"\s+", " ", _html.unescape(_clean_inline(p))).strip() for p in parts]
    return " ".join(c for c in cleaned if c)


class BilibiliChannel(_ChannelBase):
    channel_id = "bilibili"

    @staticmethod
    def bvid(target: str) -> str:
        text = str(target or "").strip()
        if re.fullmatch(r"BV[0-9A-Za-z]{8,12}", text):
            return text
        match = re.search(r"(BV[0-9A-Za-z]{8,12})", text)
        if match:
            return match.group(1)
        # opus/episode/aid URLs: fall back to the raw target for API lookup.
        return ""

    @staticmethod
    def _vid_from_any(target: str) -> str:
        text = str(target or "").strip()
        bv = BilibiliChannel.bvid(text)
        if bv:
            return bv
        match = re.search(r"bilibili\.com/video/av(\d+)", text)
        if match:
            return "av" + match.group(1)
        return ""

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://api.bilibili.com/x/web-interface/search/type?search_type=video"
               "&keyword=" + urllib.parse.quote_plus(query) + "&page=1")
        fetched = self._get(url, "search")
        if not fetched.get("ok"):
            return self._search_fail(fetched)
        data = _parse_json(fetched.get("text"))
        if isinstance(data, dict) and data.get("code") not in (0, None):
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="search",
                           reason="bilibili_code_%s" % data.get("code"))
        rows = ((data or {}).get("data") or {}).get("result") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="search",
                           reason="bad_response")
        items = []
        for row in rows[:MAX_ITEMS]:
            if not isinstance(row, dict):
                continue
            bvid = str(row.get("bvid") or "")
            link = str(row.get("arcurl") or ("https://www.bilibili.com/video/" + bvid))
            items.append(_item(
                "bilibili", url=link, title=_clean_inline(row.get("title")),
                author=str(row.get("author") or ""),
                published_at=_iso(row.get("pubdate")),
                text=_clean_inline(row.get("description")), source_link=link,
            ))
        return _result(STATUS_SUCCESS, channel="bilibili", action="search", items=items,
                       backend="public")

    def read(self, target: str) -> dict[str, Any]:
        vid = self._vid_from_any(target)
        if not vid:
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="read",
                           reason="video_id_required")
        if vid.startswith("av"):
            api = "https://api.bilibili.com/x/web-interface/view?aid=" + vid[2:]
        else:
            api = "https://api.bilibili.com/x/web-interface/view?bvid=" + vid
        fetched = self._get(api, "read")
        if not fetched.get("ok"):
            return self._read_fail(fetched)
        data = _parse_json(fetched.get("text"))
        code = data.get("code") if isinstance(data, dict) else None
        if code not in (0, None):
            status = STATUS_UNAVAILABLE if code in (-404, 62002) else STATUS_BLOCKED
            return _result(status, channel="bilibili", action="read",
                           reason="bilibili_code_%s" % code)
        info = data.get("data") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="read",
                           reason="bad_response")
        owner = info.get("owner") if isinstance(info.get("owner"), dict) else {}
        link = "https://www.bilibili.com/video/" + str(info.get("bvid") or vid)
        return _result(
            STATUS_SUCCESS, channel="bilibili", action="read", url=link,
            title=_clean_inline(info.get("title")), author=str(owner.get("name") or ""),
            published_at=_iso(info.get("pubdate")),
            text=_clean_inline(info.get("desc"))[:MAX_TEXT_CHARS],
            backend="public",
        )

    def transcript(self, target: str) -> dict[str, Any]:
        vid = self._vid_from_any(target)
        if not vid:
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="transcript",
                           reason="video_id_required")
        api = ("https://api.bilibili.com/x/web-interface/view?bvid=" + vid
               if not vid.startswith("av")
               else "https://api.bilibili.com/x/web-interface/view?aid=" + vid[2:])
        fetched = self._get(api, "transcript")
        if not fetched.get("ok"):
            return self._read_fail(fetched, action="transcript")
        data = _parse_json(fetched.get("text"))
        info = data.get("data") if isinstance(data, dict) else None
        subs = None
        if isinstance(info, dict):
            sub = info.get("subtitle")
            if isinstance(sub, dict):
                subs = sub.get("list")
        if not isinstance(subs, list) or not subs:
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="transcript",
                           reason="subtitles_unavailable")
        chosen = None
        for row in subs:
            if not isinstance(row, dict):
                continue
            if str(row.get("lan") or "").lower() in ("ai-zh", "zh-cn", "zh-hans", "en"):
                chosen = row
                break
        if chosen is None:
            chosen = next((r for r in subs if isinstance(r, dict)), None)
        sub_url = str((chosen or {}).get("subtitle_url") or "")
        if sub_url.startswith("//"):
            sub_url = "https:" + sub_url
        if not sub_url.startswith("https://"):
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="transcript",
                           reason="subtitles_unavailable")
        sub = self._get(sub_url, "transcript")
        if not sub.get("ok"):
            return self._read_fail(sub, action="transcript")
        body = _parse_json(sub.get("text"))
        rows = body.get("body") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="transcript",
                           reason="subtitles_unavailable")
        text = " ".join(
            str(row.get("content") or "").strip()
            for row in rows if isinstance(row, dict) and row.get("content")
        )
        if not text.strip():
            return _result(STATUS_UNAVAILABLE, channel="bilibili", action="transcript",
                           reason="subtitles_unavailable")
        link = "https://www.bilibili.com/video/" + str((info or {}).get("bvid") or vid)
        return _result(STATUS_SUCCESS, channel="bilibili", action="transcript", url=link,
                       title=_clean_inline((info or {}).get("title")),
                       text=text[:MAX_TEXT_CHARS],
                       extra={"language": str((chosen or {}).get("lan") or "")},
                       backend="public")


class V2EXChannel(_ChannelBase):
    channel_id = "v2ex"

    @staticmethod
    def topic_id(target: str) -> str:
        text = str(target or "").strip()
        match = re.search(r"v2ex\.com/t/(\d+)", text)
        if match:
            return match.group(1)
        if re.fullmatch(r"\d+", text):
            return text
        return ""

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.sov2ex.com/api/search?q="
               + urllib.parse.quote_plus(query) + "&size=%d" % MAX_ITEMS)
        fetched = self._get(url, "search")
        if not fetched.get("ok"):
            return self._search_fail(fetched)
        data = _parse_json(fetched.get("text"))
        hits = data.get("hits") if isinstance(data, dict) else None
        if not isinstance(hits, list):
            return _result(STATUS_UNAVAILABLE, channel="v2ex", action="search",
                           reason="bad_response")
        items = []
        for hit in hits[:MAX_ITEMS]:
            src = hit.get("_source") if isinstance(hit, dict) else None
            if not isinstance(src, dict):
                continue
            tid = src.get("id")
            title = _clean_inline(src.get("title"))
            link = "https://www.v2ex.com/t/%s" % tid
            items.append(_item(
                "v2ex", url=link, title=title, author=str(src.get("author") or ""),
                published_at=str(src.get("created") or src.get("created_at") or ""),
                text=_clean_inline(src.get("content")), source_link=link,
            ))
        return _result(STATUS_SUCCESS, channel="v2ex", action="search", items=items,
                       backend="public")

    def read(self, target: str) -> dict[str, Any]:
        tid = self.topic_id(target)
        if not tid:
            return _result(STATUS_UNAVAILABLE, channel="v2ex", action="read",
                           reason="topic_id_required")
        topic = self._get("https://www.v2ex.com/api/topics/show.json?id=" + tid, "read")
        if not topic.get("ok"):
            return self._read_fail(topic)
        rows = _parse_json(topic.get("text"))
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return _result(STATUS_UNAVAILABLE, channel="v2ex", action="read",
                           reason="topic_not_found")
        info = rows[0]
        member = info.get("member") if isinstance(info.get("member"), dict) else {}
        link = "https://www.v2ex.com/t/" + tid
        body = strip_html(str(info.get("content") or ""))[0]
        replies = self._get(
            "https://www.v2ex.com/api/replies/show.json?topic_id=" + tid, "read")
        if replies.get("ok"):
            rows_r = _parse_json(replies.get("text"))
            if isinstance(rows_r, list):
                texts = []
                for reply in rows_r[:40]:
                    if not isinstance(reply, dict):
                        continue
                    clean = _clean_inline(reply.get("content"))
                    if clean:
                        texts.append(clean)
                if texts:
                    body = (body + "\n\nReplies:\n" + "\n".join(texts))[:MAX_TEXT_CHARS]
        return _result(
            STATUS_SUCCESS, channel="v2ex", action="read", url=link,
            title=_clean_inline(info.get("title")),
            author=str(member.get("username") or ""),
            published_at=_iso(info.get("created")),
            text=body, backend="public",
        )


class _LoginChannelBase(_ChannelBase):
    """Login-using channels: public path first, then the phone's own session."""

    public_available = True
    experimental = False

    def _login_fallback(self, action: str, target: str, public_status: str,
                        public_reason: str) -> dict[str, Any]:
        session = self._service._session_open(self.channel_id, action, target)
        status = str(session.get("status") or STATUS_UNAVAILABLE)
        if status == STATUS_SUCCESS:
            out = dict(session)
            out.setdefault("schema", "jumi.reach.v1")
            out["ok"] = True
            out["channel"] = self.channel_id
            out["action"] = action
            out["backend"] = "phone_session"
            out.setdefault("reason", "ok")
            out.setdefault("items", []) if action == "search" else None
            return out
        if status == "human_check" or session.get("handoff") == "human_check":
            return human_check_result(
                self.channel_id, action=action,
                reason=str(session.get("reason") or _HUMAN_CHECK_REASON))
        if self.experimental:
            return _result(
                STATUS_UNAVAILABLE, channel=self.channel_id, action=action,
                reason="layout_or_login_blocked",
            )
        if status == STATUS_LOGIN_REQUIRED or public_status in (
            STATUS_LOGIN_REQUIRED, STATUS_BLOCKED, STATUS_UNAVAILABLE,
        ):
            return _result(
                STATUS_LOGIN_REQUIRED, channel=self.channel_id, action=action,
                reason="login_required",
                extra={"needs_user": True, "login_guide": login_guide(self.channel_id),
                       "public_attempt": {"status": public_status,
                                          "reason": public_reason}},
            )
        return _result(public_status or STATUS_UNAVAILABLE, channel=self.channel_id,
                       action=action, reason=public_reason or "public_unavailable")

    def _run_public(self, action: str, target: str) -> dict[str, Any] | None:
        return None


class TwitterChannel(_LoginChannelBase):
    channel_id = "twitter"

    def search(self, query: str) -> dict[str, Any]:
        url = "https://x.com/search?q=" + urllib.parse.quote_plus(query) + "&f=live"
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            if not _detect_login_or_captcha(raw):
                items = self._parse_items(raw)
                if items:
                    return _result(STATUS_SUCCESS, channel="twitter", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
            else:
                mark = _detect_login_or_captcha(raw)
                public_status = (STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED)
                public_reason = "captcha" if mark == "captcha" else "login_wall"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def _parse_items(self, raw: str) -> list[dict[str, Any]]:
        data = _parse_json(raw)
        items: list[dict[str, Any]] = []
        rows = data.get("results") if isinstance(data, dict) else None
        if isinstance(rows, list):
            for row in rows[:MAX_ITEMS]:
                if not isinstance(row, dict):
                    continue
                link = str(row.get("url") or "")
                items.append(_item(
                    "twitter", url=link, title=_clean_inline(row.get("title")),
                    author=str(row.get("author") or ""),
                    published_at=str(row.get("published_at") or ""),
                    text=_clean_inline(row.get("text")), source_link=link,
                ))
        return items

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            if not _detect_login_or_captcha(raw):
                data = _parse_json(raw)
                if isinstance(data, dict) and (data.get("title") or data.get("text")):
                    body = _clean_inline(data.get("text") or data.get("title"))
                    return _result(STATUS_SUCCESS, channel="twitter", action="read",
                                   url=url, title=_clean_inline(data.get("title")),
                                   author=str(data.get("author") or ""), text=body,
                                   backend="public")
                body, title = strip_html(raw)
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="twitter", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
            else:
                mark = _detect_login_or_captcha(raw)
                public_status = (STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED)
                public_reason = "captcha" if mark == "captcha" else "login_wall"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class RedditChannel(_LoginChannelBase):
    channel_id = "reddit"

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.reddit.com/search.json?q="
               + urllib.parse.quote_plus(query) + "&limit=%d" % MAX_ITEMS)
        fetched = self._get(url, "search", headers={"Accept": "application/json"})
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            data = _parse_json(raw)
            children = ((data or {}).get("data") or {}).get("children") if isinstance(data, dict) else None
            if isinstance(children, list):
                items = []
                for child in children[:MAX_ITEMS]:
                    row = child.get("data") if isinstance(child, dict) else None
                    if not isinstance(row, dict):
                        continue
                    permalink = str(row.get("permalink") or "")
                    link = "https://www.reddit.com" + permalink
                    items.append(_item(
                        "reddit", url=link, title=str(row.get("title") or ""),
                        author=str(row.get("author") or ""),
                        published_at=_iso(row.get("created_utc")),
                        text=str(row.get("selftext") or ""), source_link=link,
                    ))
                return _result(STATUS_SUCCESS, channel="reddit", action="search",
                               items=items, backend="public")
            public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        if "reddit.com" not in url:
            return self._login_fallback("read", target, STATUS_UNAVAILABLE, "bad_target")
        json_url = url.split("?", 1)[0].rstrip("/") + "/.json?limit=20"
        fetched = self._get(json_url, "read", headers={"Accept": "application/json"})
        if fetched.get("ok"):
            data = _parse_json(fetched.get("text") or "")
            if isinstance(data, list) and data and isinstance(data[0], dict):
                post_children = (data[0].get("data") or {}).get("children") or []
                if isinstance(post_children, list) and post_children:
                    post = (post_children[0] or {}).get("data") or {}
                    if isinstance(post, dict) and post.get("title"):
                        body = str(post.get("selftext") or "")
                        comments = []
                        if len(data) > 1 and isinstance(data[1], dict):
                            c_children = (data[1].get("data") or {}).get("children") or []
                            if isinstance(c_children, list):
                                for child in c_children[:20]:
                                    cdata = (child or {}).get("data") or {}
                                    if isinstance(cdata, dict):
                                        clean = _clean_inline(cdata.get("body"))
                                        if clean:
                                            comments.append(clean)
                        if comments:
                            body = (body + "\n\nComments:\n" + "\n".join(comments))
                        return _result(
                            STATUS_SUCCESS, channel="reddit", action="read", url=url,
                            title=str(post.get("title") or ""),
                            author=str(post.get("author") or ""),
                            published_at=_iso(post.get("created_utc")),
                            text=body[:MAX_TEXT_CHARS], backend="public",
                        )
            public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class LinkedInChannel(_LoginChannelBase):
    channel_id = "linkedin"

    def search(self, query: str) -> dict[str, Any]:
        # Public job search page first; a login wall falls back to the own session.
        url = ("https://www.linkedin.com/jobs/search?keywords="
               + urllib.parse.quote_plus(query))
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            if _detect_login_or_captcha(raw):
                mark = _detect_login_or_captcha(raw)
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                items: list[dict[str, Any]] = []
                rows = data.get("jobs") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    for row in rows[:MAX_ITEMS]:
                        if not isinstance(row, dict):
                            continue
                        link = str(row.get("url") or "")
                        items.append(_item(
                            "linkedin", url=link, title=_clean_inline(row.get("title")),
                            author=str(row.get("company") or ""),
                            published_at=str(row.get("published_at") or ""),
                            text=_clean_inline(row.get("location") or row.get("text")),
                            source_link=link,
                        ))
                if items:
                    return _result(STATUS_SUCCESS, channel="linkedin", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            if _detect_login_or_captcha(raw) and "job" not in url.lower():
                mark = _detect_login_or_captcha(raw)
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                body, title = strip_html(raw)
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="linkedin", action="read",
                                   url=url, title=title, text=body, backend="public")
                data = _parse_json(raw)
                if isinstance(data, dict) and data.get("title"):
                    return _result(STATUS_SUCCESS, channel="linkedin", action="read",
                                   url=url, title=_clean_inline(data.get("title")),
                                   author=str(data.get("company") or ""),
                                   text=_clean_inline(data.get("description")),
                                   backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class XiaoHongShuChannel(_LoginChannelBase):
    channel_id = "xiaohongshu"

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.xiaohongshu.com/search_result?keyword="
               + urllib.parse.quote_plus(query))
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                items = []
                rows = data.get("items") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    for row in rows[:MAX_ITEMS]:
                        if not isinstance(row, dict):
                            continue
                        link = str(row.get("url") or "")
                        items.append(_item(
                            "xiaohongshu", url=link,
                            title=_clean_inline(row.get("title")),
                            author=str(row.get("author") or ""),
                            published_at=str(row.get("published_at") or ""),
                            text=_clean_inline(row.get("text")), source_link=link,
                        ))
                if items:
                    return _result(STATUS_SUCCESS, channel="xiaohongshu", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                body, title = strip_html(raw)
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="xiaohongshu", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class XueqiuChannel(_LoginChannelBase):
    channel_id = "xueqiu"

    @staticmethod
    def symbol(target: str) -> str:
        text = str(target or "").strip()
        match = re.search(r"xueqiu\.com/S/([A-Za-z0-9.]+)", text)
        if match:
            return match.group(1).upper()
        if re.fullmatch(r"[A-Za-z0-9.]{1,12}", text):
            return text.upper()
        return ""

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://xueqiu.com/stock/search.json?code="
               + urllib.parse.quote_plus(query) + "&size=%d" % MAX_ITEMS)
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            if _detect_login_or_captcha(raw):
                mark = _detect_login_or_captcha(raw)
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                items = []
                rows = data.get("stocks") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    for row in rows[:MAX_ITEMS]:
                        if not isinstance(row, dict):
                            continue
                        sym = str(row.get("symbol") or "")
                        link = "https://xueqiu.com/S/" + sym
                        items.append(_item(
                            "xueqiu", url=link, title=str(row.get("name") or sym),
                            author="", published_at="",
                            text=str(row.get("en_name") or row.get("exchange") or ""),
                            source_link=link,
                        ))
                if items:
                    return _result(STATUS_SUCCESS, channel="xueqiu", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        sym = self.symbol(target)
        url = _normalize_url(target)
        if sym and ("xueqiu.com" not in url or "/S/" in url):
            api = ("https://stock.xueqiu.com/v5/stock/quote.json?symbol="
                   + urllib.parse.quote(sym))
            fetched = self._get(api, "read")
            if fetched.get("ok"):
                data = _parse_json(fetched.get("text") or "")
                quote = ((data or {}).get("data") or {}).get("quote") if isinstance(data, dict) else None
                if isinstance(quote, dict) and quote.get("symbol"):
                    body = "\n".join([
                        "symbol: %s" % quote.get("symbol", ""),
                        "name: %s" % quote.get("name", ""),
                        "current: %s" % quote.get("current", ""),
                        "percent: %s" % quote.get("percent", ""),
                        "currency: %s" % quote.get("currency", ""),
                    ])
                    return _result(STATUS_SUCCESS, channel="xueqiu", action="read",
                                   url="https://xueqiu.com/S/" + sym,
                                   title=str(quote.get("name") or sym),
                                   text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
            else:
                public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
                public_reason = str(fetched.get("reason") or "fetch_failed")
            if "xueqiu.com" in url and url.rstrip("/") != "https://xueqiu.com/S/" + sym:
                pass
            return self._login_fallback("read", target, public_status, public_reason)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            if _detect_login_or_captcha(raw):
                mark = _detect_login_or_captcha(raw)
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                body, title = strip_html(raw)
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="xueqiu", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class BossZhipinChannel(_LoginChannelBase):
    channel_id = "boss_zhipin"

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.zhipin.com/web/geek/job?query="
               + urllib.parse.quote_plus(query))
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                items = []
                rows = data.get("jobs") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    for row in rows[:MAX_ITEMS]:
                        if not isinstance(row, dict):
                            continue
                        link = str(row.get("url") or "")
                        items.append(_item(
                            "boss_zhipin", url=link, title=_clean_inline(row.get("title")),
                            author=str(row.get("company") or ""),
                            published_at=str(row.get("published_at") or ""),
                            text=_clean_inline(row.get("salary") or row.get("text")),
                            source_link=link,
                        ))
                if items:
                    return _result(STATUS_SUCCESS, channel="boss_zhipin", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                body, title = strip_html(raw)
                data = _parse_json(raw)
                if isinstance(data, dict) and data.get("title"):
                    return _result(
                        STATUS_SUCCESS, channel="boss_zhipin", action="read", url=url,
                        title=_clean_inline(data.get("title")),
                        author=str(data.get("company") or ""),
                        text=_clean_inline(data.get("description") or body),
                        backend="public",
                    )
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="boss_zhipin", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class XiaoyuzhouChannel(_LoginChannelBase):
    channel_id = "xiaoyuzhou"

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                body, title = strip_html(raw)
                data = _parse_json(raw)
                if isinstance(data, dict) and data.get("title"):
                    return _result(
                        STATUS_SUCCESS, channel="xiaoyuzhou", action="read", url=url,
                        title=_clean_inline(data.get("title")),
                        author=str(data.get("author") or ""),
                        text=_clean_inline(data.get("description") or body),
                        backend="public",
                    )
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="xiaoyuzhou", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "parse_failed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)

    def transcript(self, target: str) -> dict[str, Any]:
        """Subtitle/transcript endpoint approach; honest unavailable when absent.

        Xiaoyuzhou episode pages mostly carry show notes only; if no transcript
        text is present the result is ``unavailable`` (transcript_unavailable)
        - a transcript is never invented. Audio ASR is not seated on the phone
        path for this channel, so no whisper/CLI call is made.
        """
        url = _normalize_url(target)
        fetched = self._get(url, "transcript")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                transcript = ""
                if isinstance(data, dict):
                    transcript = str(data.get("transcript") or "")
                if transcript.strip():
                    return _result(STATUS_SUCCESS, channel="xiaoyuzhou", action="transcript",
                                   url=url, title=_clean_inline((data or {}).get("title")),
                                   text=transcript[:MAX_TEXT_CHARS], backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "transcript_unavailable"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        session = self._service._session_open(self.channel_id, "transcript", target)
        status = str(session.get("status") or "")
        if status == STATUS_SUCCESS and str(session.get("text") or "").strip():
            out = dict(session)
            out["ok"] = True
            out["status"] = STATUS_SUCCESS
            out["channel"] = self.channel_id
            out["action"] = "transcript"
            out["backend"] = "phone_session"
            return out
        if status == "human_check":
            return human_check_result(self.channel_id, action="transcript")
        return _result(STATUS_UNAVAILABLE, channel="xiaoyuzhou", action="transcript",
                       reason="transcript_unavailable")


class FacebookChannel(_LoginChannelBase):
    channel_id = "facebook"
    experimental = True

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.facebook.com/search/top?q="
               + urllib.parse.quote_plus(query))
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                items = []
                rows = data.get("items") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    for row in rows[:MAX_ITEMS]:
                        if not isinstance(row, dict):
                            continue
                        link = str(row.get("url") or "")
                        items.append(_item(
                            "facebook", url=link, title=_clean_inline(row.get("title")),
                            author=str(row.get("author") or ""),
                            published_at=str(row.get("published_at") or ""),
                            text=_clean_inline(row.get("text")), source_link=link,
                        ))
                if items:
                    return _result(STATUS_SUCCESS, channel="facebook", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "layout_changed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                if isinstance(data, dict) and data.get("title"):
                    return _result(
                        STATUS_SUCCESS, channel="facebook", action="read", url=url,
                        title=_clean_inline(data.get("title")),
                        author=str(data.get("author") or ""),
                        text=_clean_inline(data.get("text")),
                        backend="public",
                    )
                body, title = strip_html(raw)
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="facebook", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "layout_changed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


class InstagramChannel(_LoginChannelBase):
    channel_id = "instagram"
    experimental = True

    def search(self, query: str) -> dict[str, Any]:
        url = ("https://www.instagram.com/web/search/topsearch/?query="
               + urllib.parse.quote_plus(query))
        fetched = self._get(url, "search")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                items = []
                rows = data.get("users") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    for row in rows[:MAX_ITEMS]:
                        user = row.get("user") if isinstance(row, dict) else None
                        if not isinstance(user, dict):
                            continue
                        username = str(user.get("username") or "")
                        link = "https://www.instagram.com/" + username + "/"
                        items.append(_item(
                            "instagram", url=link, title=str(user.get("full_name") or username),
                            author=username, published_at="",
                            text=str(user.get("biography") or ""), source_link=link,
                        ))
                if items:
                    return _result(STATUS_SUCCESS, channel="instagram", action="search",
                                   items=items, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "layout_changed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("search", query, public_status, public_reason)

    def read(self, target: str) -> dict[str, Any]:
        url = _normalize_url(target)
        fetched = self._get(url, "read")
        if fetched.get("ok"):
            raw = fetched.get("text") or ""
            mark = _detect_login_or_captcha(raw)
            if mark:
                public_status = STATUS_BLOCKED if mark == "captcha" else STATUS_LOGIN_REQUIRED
                public_reason = "captcha" if mark == "captcha" else "login_wall"
            else:
                data = _parse_json(raw)
                if isinstance(data, dict) and data.get("title"):
                    return _result(
                        STATUS_SUCCESS, channel="instagram", action="read", url=url,
                        title=_clean_inline(data.get("title")),
                        author=str(data.get("author") or ""),
                        text=_clean_inline(data.get("text")),
                        backend="public",
                    )
                body, title = strip_html(raw)
                if body.strip():
                    return _result(STATUS_SUCCESS, channel="instagram", action="read",
                                   url=url, title=title, text=body, backend="public")
                public_status, public_reason = STATUS_UNAVAILABLE, "layout_changed"
        else:
            public_status = str(fetched.get("status") or STATUS_NETWORK_FAILED)
            public_reason = str(fetched.get("reason") or "fetch_failed")
        return self._login_fallback("read", target, public_status, public_reason)


CHANNEL_IMPL_CLASSES: dict[str, type[_ChannelBase]] = {
    "web": WebChannel,
    "github": GitHubChannel,
    "youtube": YouTubeChannel,
    "bilibili": BilibiliChannel,
    "v2ex": V2EXChannel,
    "twitter": TwitterChannel,
    "reddit": RedditChannel,
    "linkedin": LinkedInChannel,
    "xiaohongshu": XiaoHongShuChannel,
    "xueqiu": XueqiuChannel,
    "boss_zhipin": BossZhipinChannel,
    "xiaoyuzhou": XiaoyuzhouChannel,
    "facebook": FacebookChannel,
    "instagram": InstagramChannel,
}


# ---------------------------------------------------------------------------
# URL routing + search intent routing
# ---------------------------------------------------------------------------

_URL_RE = re.compile(
    r"https?://[^\s<>\"')]+|(?:www\.)?(?:youtube\.com|youtu\.be|bilibili\.com|b23\.tv|"
    r"v2ex\.com|github\.com|x\.com|twitter\.com|reddit\.com|redd\.it|linkedin\.com|"
    r"xiaohongshu\.com|xhslink\.com|xueqiu\.com|zhipin\.com|xiaoyuzhoufm\.com|"
    r"facebook\.com|fb\.com|instagram\.com)/[^\s<>\"')]*",
    re.IGNORECASE,
)

_SEARCH_VERB_WORDS = (
    "search", "find", "look up", "lookup", "google", "browse", "show me",
    "check", "read", "open", "please", "for", "about", "koro", "kore dao",
    "khujo", "khojo",
    "খুঁজে", "খুঁজ", "দেখাও", "দাও", "সার্চ", "খোলো", "চাও",
    "搜索", "搜一下", "查一下", "看看", "帮我",
)

_ALL_WORDS = (
    "all channels", "everywhere", "সব চ্যানেল", "সবখানে", "all sites",
    "across channels", "সব সাইট",
)


def channel_for_url(url: Any) -> str:
    host = _host_of(_normalize_url(url))
    if not host:
        return "web"
    for suffix, channel in _HOST_TO_CHANNEL:
        if host == suffix or host.endswith("." + suffix):
            return channel
    return "web"


def _strip_search_words(text: str, channels: list[str]) -> str:
    low = text
    tokens = list(_SEARCH_VERB_WORDS)
    for channel in channels:
        spec = CHANNELS[channel]
        tokens.append(spec.id)
        tokens.extend(spec.aliases)
        tokens.append(spec.label.lower())
    # Longest first so multi-word aliases strip cleanly.
    for token in sorted({t.strip().lower() for t in tokens if t and t.strip()},
                        key=len, reverse=True):
        low = re.sub(re.escape(token), " ", low, flags=re.IGNORECASE)
    cleaned = " ".join(low.replace(":", " ").replace(",", " ").split())
    return cleaned.strip()[:MAX_QUERY_CHARS]


def route_text(text: Any) -> dict[str, Any]:
    """Pick the right channel(s) from the user's words or a pasted URL."""
    raw = str(text or "").strip()
    match = _URL_RE.search(raw)
    if match:
        target = _normalize_url(match.group(0).rstrip(".,;!?"))
        channel = channel_for_url(target)
        action = "read"
        if channel == "youtube":
            action = "transcript"
        elif channel == "xiaoyuzhou":
            action = "transcript"
        return {
            "schema": "jumi.reach.route.v1",
            "action": action,
            "channel": channel,
            "channels": [channel],
            "target": target,
            "query": "",
            "reason": "pasted_url",
        }
    low = raw.lower()
    if any(word in low for word in _ALL_WORDS):
        channels = list(CHANNEL_ORDER)
    else:
        matched: list[str] = []
        for channel in CHANNEL_ORDER:
            spec = CHANNELS[channel]
            needles = [spec.id, spec.label.lower()] + list(spec.aliases)
            for needle in needles:
                token = needle.strip().lower()
                if not token:
                    continue
                if re.search(r"[a-z0-9]", token):
                    pattern = r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])"
                    if re.search(pattern, low):
                        matched.append(channel)
                        break
                elif token in low:
                    matched.append(channel)
                    break
        channels = matched or list(DEFAULT_CHANNELS)
    query = _strip_search_words(raw, channels)
    if not query:
        query = raw[:MAX_QUERY_CHARS]
    return {
        "schema": "jumi.reach.route.v1",
        "action": "search",
        "channel": channels[0] if len(channels) == 1 else "",
        "channels": channels,
        "target": "",
        "query": query,
        "reason": "search_words",
    }


# ---------------------------------------------------------------------------
# Reach service: default-ON Coworker tool surface
# ---------------------------------------------------------------------------


def _args_digest(name: str, args: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {"tool": name, "args": {str(k): args[k] for k in sorted(args)}},
        sort_keys=True, ensure_ascii=False, default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ReachService:
    """Default-ON Reach for Coworker: search/read/transcript over all channels."""

    def __init__(
        self,
        *,
        enabled: bool = DEFAULT_ENABLED,
        fetch: Callable[[str, dict[str, str] | None, float, int], dict[str, Any]] | None = None,
        ledger: EgressLedger | None = None,
        session_reader: PhoneSessionReader | None = None,
        clock: Callable[[], float] | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_bytes: int = MAX_RESPONSE_BYTES,
        rate_per_minute: int = DEFAULT_RATE_PER_MINUTE,
        settings_path: Any = None,
        permission_check: Callable[[], bool] | None = None,
    ) -> None:
        self._fetch = fetch if callable(fetch) else _default_fetch
        self._ledger = ledger
        self._session = session_reader or get_default_session_reader()
        self._clock = clock or time.time
        self._timeout_s = float(timeout_s)
        self._max_bytes = int(max_bytes)
        self._limiter = RateLimiter(per_minute=rate_per_minute, clock=self._clock)
        self._settings_path = Path(str(settings_path)) if settings_path else None
        self._permission_check = permission_check
        self._enabled = bool(enabled)
        if self._settings_path is not None:
            self._enabled = self._load_enabled(self._enabled)
        self._channels: dict[str, _ChannelBase] = {
            cid: CHANNEL_IMPL_CLASSES[cid](self) for cid in CHANNEL_ORDER
        }
        self._cache: dict[str, dict[str, Any]] = {}
        self.audit: list[dict[str, Any]] = []

    # -- settings / status ---------------------------------------------------

    def _load_enabled(self, default: bool) -> bool:
        try:
            if self._settings_path and self._settings_path.exists():
                data = json.loads(self._settings_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("reach_enabled"), bool):
                    return bool(data["reach_enabled"])
        except Exception:  # noqa: BLE001
            pass
        return default

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: Any) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            return {"ok": False, "reason": "bad_enabled_flag",
                    "reach_enabled": self._enabled}
        self._enabled = enabled
        if self._settings_path is not None:
            try:
                self._settings_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._settings_path.with_suffix(self._settings_path.suffix + ".tmp")
                tmp.write_text(json.dumps({"reach_enabled": enabled}), encoding="utf-8")
                os.replace(tmp, self._settings_path)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "reason": "ok", "reach_enabled": enabled}

    def status(self) -> dict[str, Any]:
        return {
            "schema": "jumi.reach.status.v1",
            "reach_enabled": self._enabled,
            "default_enabled": DEFAULT_ENABLED,
            "default_on_in_coworker": True,
            "tools": list(COWORKER_TOOL_NAMES) if self._enabled else [],
            "channels": [
                {
                    "id": cid,
                    "label": CHANNELS[cid].label,
                    "level": CHANNELS[cid].level,
                    "actions": list(CHANNELS[cid].actions),
                    "login_required": CHANNELS[cid].login_required,
                }
                for cid in CHANNEL_ORDER
            ],
            "upstream": {
                "url": REACH_UPSTREAM_URL,
                "commit": REACH_UPSTREAM_COMMIT,
                "license": REACH_UPSTREAM_LICENSE,
            },
            "phone_native": True,
            "external_cli": False,
            "cookie_copying": False,
        }

    def cached(self, tool: str, args: Mapping[str, Any]) -> str | None:
        entry = self._cache.get(_args_digest(tool, args))
        return entry["payload"] if entry else None

    # -- network fetch (validated, capped, ledgered, rate limited) ----------

    def _record_ledger(self, *, channel: str, action: str, url: str,
                       allowed: bool, reason: str, bytes_in: int = 0,
                       bytes_out: int = 0, session: bool = False) -> None:
        if self._ledger is None:
            return
        try:
            host = _host_of(url) if url.startswith("https://") else (url or "phone_session")
            self._ledger.record(
                destination=host or "unknown",
                port=443,
                purpose=("reach:%s:%s" % (channel, action))[:80],
                workspace_id="",
                bytes_out=max(0, int(bytes_out)),
                bytes_in=max(0, int(bytes_in)),
                allowed=bool(allowed),
                reason=scrub_text(reason, max_chars=80),
                detail=("channel=%s;action=%s" % (channel, action))[:80],
            )
        except Exception:  # noqa: BLE001 - ledger fault never crashes or leaks
            pass

    def _fetch_get(self, url: str, *, channel: str, action: str,
                   headers: dict[str, str] | None = None) -> dict[str, Any]:
        target = str(url or "").strip()
        try:
            _validate_syntax_only(target)
        except PermissionDenied:
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="blocked_url")
            return {"ok": False, "status": STATUS_BLOCKED, "reason": "blocked_url"}
        if callable(self._permission_check):
            try:
                permitted = bool(self._permission_check())
            except Exception:  # noqa: BLE001 - permission fault fails closed
                permitted = False
            if not permitted:
                self._record_ledger(channel=channel, action=action, url=target,
                                    allowed=False, reason="permission_denied")
                return {"ok": False, "status": STATUS_BLOCKED,
                        "reason": "permission_denied"}
        if not self._limiter.allow(channel):
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="rate_limited")
            return {"ok": False, "status": STATUS_BLOCKED, "reason": "rate_limited"}
        try:
            reply = self._fetch(target, dict(headers or {}), self._timeout_s,
                                self._max_bytes)
        except PermissionDenied:
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="blocked_url")
            return {"ok": False, "status": STATUS_BLOCKED, "reason": "blocked_url"}
        except ReachBlocked as exc:
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason=exc.reason)
            return {"ok": False, "status": exc.status, "reason": exc.reason}
        except (socket.timeout, TimeoutError):
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="timeout")
            return {"ok": False, "status": STATUS_TIMEOUT, "reason": "timeout"}
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            status = STATUS_BLOCKED if code in (401, 403, 429) else (
                STATUS_UNAVAILABLE if code == 404 else STATUS_NETWORK_FAILED)
            reason = "http_%d" % code
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason=reason)
            return {"ok": False, "status": status, "reason": reason,
                    "http_status": code}
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", "") or "")
            if "timed out" in reason.lower():
                self._record_ledger(channel=channel, action=action, url=target,
                                    allowed=False, reason="timeout")
                return {"ok": False, "status": STATUS_TIMEOUT, "reason": "timeout"}
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="network_failed")
            return {"ok": False, "status": STATUS_NETWORK_FAILED,
                    "reason": "network_failed"}
        except Exception as exc:  # noqa: BLE001 - unknown fetch fault fails closed
            reason = "network_failed:" + type(exc).__name__
            if "timeout" in type(exc).__name__.lower():
                self._record_ledger(channel=channel, action=action, url=target,
                                    allowed=False, reason="timeout")
                return {"ok": False, "status": STATUS_TIMEOUT, "reason": "timeout"}
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason=reason)
            return {"ok": False, "status": STATUS_NETWORK_FAILED, "reason": reason}
        if not isinstance(reply, Mapping):
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="bad_transport_reply")
            return {"ok": False, "status": STATUS_NETWORK_FAILED,
                    "reason": "bad_transport_reply"}
        http = reply.get("status")
        http_code = int(http) if isinstance(http, int) else 200
        text = str(reply.get("text") or "")
        raw_bytes = len(text.encode("utf-8", "replace"))
        if raw_bytes > self._max_bytes:
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason="response_too_large")
            return {"ok": False, "status": STATUS_BLOCKED,
                    "reason": "response_too_large"}
        if http_code >= 400:
            status = STATUS_BLOCKED if http_code in (401, 403, 429) else (
                STATUS_UNAVAILABLE if http_code == 404 else STATUS_NETWORK_FAILED)
            reason = "http_%d" % http_code
            self._record_ledger(channel=channel, action=action, url=target,
                                allowed=False, reason=reason)
            return {"ok": False, "status": status, "reason": reason,
                    "http_status": http_code}
        self._record_ledger(channel=channel, action=action, url=target, allowed=True,
                            reason="ok", bytes_in=raw_bytes)
        return {"ok": True, "status": STATUS_SUCCESS, "reason": "ok", "text": text,
                "url": target, "bytes": raw_bytes}

    def _session_open(self, channel: str, action: str, target: str) -> dict[str, Any]:
        """Ask the phone's OWN logged-in session (hidden screen/in-app browser)."""
        try:
            reply = self._session.open(channel, action, target)
        except Exception:  # noqa: BLE001 - session fault fails closed
            reply = {"status": STATUS_UNAVAILABLE, "reason": "session_error"}
        if not isinstance(reply, Mapping):
            reply = {"status": STATUS_UNAVAILABLE, "reason": "session_bad_reply"}
        status = str(reply.get("status") or "").strip().lower()
        out = dict(reply)
        clean_status = status if status in (
            STATUS_SUCCESS, STATUS_LOGIN_REQUIRED, STATUS_BLOCKED, STATUS_UNAVAILABLE,
            STATUS_NETWORK_FAILED, STATUS_TIMEOUT, "human_check",
        ) else STATUS_UNAVAILABLE
        out["status"] = clean_status
        out["reason"] = str(reply.get("reason") or clean_status)
        if clean_status == STATUS_SUCCESS:
            # Never let a session reply carry passwords/cookies into results.
            for forbidden in ("cookies", "cookie", "password", "passwd", "token",
                              "authorization", "api_key", "secret"):
                out.pop(forbidden, None)
            if out.get("url"):
                out["url"] = _scrub_url(out["url"])
            if out.get("source_link"):
                out["source_link"] = _scrub_url(out["source_link"])
            if out.get("text"):
                out["text"] = scrub_text(str(out["text"]), max_chars=MAX_TEXT_CHARS)
            if out.get("items") is not None and not isinstance(out.get("items"), list):
                out["items"] = []
            elif isinstance(out.get("items"), list):
                cleaned_items = []
                for item in out["items"][:MAX_ITEMS]:
                    if not isinstance(item, dict):
                        continue
                    row = dict(item)
                    for forbidden in ("cookies", "cookie", "password", "passwd",
                                      "token", "authorization", "api_key", "secret"):
                        row.pop(forbidden, None)
                    if row.get("url"):
                        row["url"] = _scrub_url(row["url"])
                    if row.get("source_link"):
                        row["source_link"] = _scrub_url(row["source_link"])
                    if row.get("text"):
                        row["text"] = scrub_text(str(row["text"]),
                                                 max_chars=MAX_EXCERPT_CHARS)
                    cleaned_items.append(row)
                out["items"] = cleaned_items
            self._record_ledger(channel=channel, action=action, url="phone_session:"
                                + channel, allowed=True, reason="ok",
                                bytes_in=len(json.dumps(out, default=str)))
        elif clean_status in ("login_required", "human_check"):
            self._record_ledger(channel=channel, action=action, url="phone_session:"
                                + channel, allowed=False, reason=clean_status)
        return out

    # -- unified search / read / transcript ---------------------------------

    def _resolve_channels(self, channels: Any) -> tuple[list[str], list[dict[str, Any]]]:
        failed: list[dict[str, Any]] = []
        if channels in (None, "", "auto", "all"):
            return [], failed
        raw_items: list[str]
        if isinstance(channels, str):
            raw_items = [part.strip() for part in re.split(r"[,\s;]+", channels) if part.strip()]
        elif isinstance(channels, (list, tuple, set)):
            raw_items = [str(part).strip() for part in channels if str(part).strip()]
        else:
            return [], [{"channel": str(channels)[:32], "status": STATUS_UNAVAILABLE,
                         "reason": "bad_channels_arg"}]
        picked: list[str] = []
        for item in raw_items:
            cid = item.lower()
            if cid in CHANNELS:
                if cid not in picked:
                    picked.append(cid)
            else:
                failed.append({"channel": cid[:32], "status": STATUS_UNAVAILABLE,
                               "reason": "unknown_channel"})
        return picked, failed

    def _search_channel(self, channel: str, query: str) -> dict[str, Any]:
        if "search" not in CHANNELS[channel].actions:
            return _result(STATUS_UNAVAILABLE, channel=channel, action="search",
                           reason="action_not_supported")
        impl = self._channels.get(channel)
        if impl is None:
            return _result(STATUS_UNAVAILABLE, channel=channel, action="search",
                           reason="unknown_channel")
        try:
            return impl.search(query)
        except Exception as exc:  # noqa: BLE001 - channel fault fails closed
            return _result(STATUS_NETWORK_FAILED, channel=channel, action="search",
                           reason="channel_error:" + type(exc).__name__)

    def search(self, query: Any, channels: Any = None) -> dict[str, Any]:
        clean_query = " ".join(str(query or "").split())[:MAX_QUERY_CHARS]
        if not clean_query:
            return {
                "schema": "jumi.reach.v1", "ok": False, "status": STATUS_BLOCKED,
                "reason": "empty_query", "action": "search", "query": "",
                "channels": [], "items": [], "failed_channels": [], "partial": False,
            }
        if not self._enabled:
            self._record_ledger(channel="reach", action="search", url="disabled",
                                allowed=False, reason="reach_disabled_by_user")
            return {
                "schema": "jumi.reach.v1", "ok": False, "status": STATUS_BLOCKED,
                "reason": "reach_disabled_by_user", "action": "search",
                "query": clean_query, "channels": [], "items": [],
                "failed_channels": [], "partial": False,
            }
        picked, failed = self._resolve_channels(channels)
        query_for_search = clean_query
        if not picked and not failed:
            route = route_text(clean_query)
            picked = [c for c in route.get("channels") or ["web"]]
            # Auto routing also strips channel/search words ("search youtube
            # cats" -> query "cats", channels ["youtube"]).
            routed_query = str(route.get("query") or "").strip()
            if routed_query:
                query_for_search = routed_query
        clean_query = query_for_search
        statuses: dict[str, str] = {}
        backends: dict[str, str] = {}
        failed_channels: list[dict[str, Any]] = list(failed)
        merged: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        seen_titles: set[str] = set()
        success_channels: list[str] = []
        human_check = False
        for channel in picked:
            result = self._search_channel(channel, clean_query)
            status = str(result.get("status") or STATUS_UNAVAILABLE)
            statuses[channel] = status
            backends[channel] = str(result.get("backend") or "")
            if status != STATUS_SUCCESS:
                entry: dict[str, Any] = {
                    "channel": channel,
                    "status": status,
                    "reason": str(result.get("reason") or status),
                }
                if isinstance(result.get("login_guide"), dict):
                    entry["login_guide"] = result["login_guide"]
                if isinstance(result.get("public_attempt"), dict):
                    entry["public_attempt"] = result["public_attempt"]
                if result.get("needs_user"):
                    entry["needs_user"] = True
                if result.get("resume_after_confirmation"):
                    entry["resume_after_confirmation"] = True
                if result.get("handoff"):
                    entry["handoff"] = result["handoff"]
                    if result["handoff"] == "human_check":
                        human_check = True
                failed_channels.append(entry)
                continue
            success_channels.append(channel)
            for item in result.get("items") or []:
                if not isinstance(item, dict):
                    continue
                tagged = dict(item)
                tagged["channel"] = channel
                url_key = _dedupe_key(str(tagged.get("url") or ""))
                title_key = " ".join(str(tagged.get("title") or "").lower().split())
                if (url_key and url_key in seen_urls) or (
                    title_key and not url_key and title_key in seen_titles
                ):
                    continue
                if url_key:
                    seen_urls.add(url_key)
                if title_key:
                    seen_titles.add(title_key)
                merged.append(tagged)
                if len(merged) >= 40:
                    break
        partial = bool(success_channels and failed_channels)
        if success_channels:
            status = STATUS_SUCCESS
            reason = "partial" if partial else "ok"
        elif failed_channels:
            status = _dominant_failure([str(f.get("status") or "") for f in failed_channels])
            reason = str(failed_channels[0].get("reason") or status)
        else:
            status = STATUS_UNAVAILABLE
            reason = "no_channels"
        out = {
            "schema": "jumi.reach.v1",
            "ok": status == STATUS_SUCCESS,
            "status": status,
            "reason": reason,
            "action": "search",
            "query": clean_query,
            "channels": picked,
            "sources": statuses,
            "channel_backends": backends,
            "items": merged,
            "failed_channels": failed_channels,
            "partial": partial,
            "backend": "merged",
        }
        if any(f.get("login_guide") for f in failed_channels):
            out["login_guides"] = [
                f["login_guide"] for f in failed_channels if f.get("login_guide")
            ]
        if any(f.get("needs_user") for f in failed_channels):
            out["needs_user"] = True
        if human_check:
            out["handoff"] = "human_check"
            out["resume_after_confirmation"] = True
        return out

    def read(self, channel: Any, target: Any) -> dict[str, Any]:
        target_text = str(target or "").strip()[:MAX_TARGET_CHARS]
        cid = str(channel or "").strip().lower()
        if not cid or cid == "auto":
            cid = channel_for_url(target_text) if target_text else ""
        if not self._enabled:
            return _result(STATUS_BLOCKED, channel=cid, action="read",
                           reason="reach_disabled_by_user")
        if not target_text:
            return _result(STATUS_BLOCKED, channel=cid, action="read",
                           reason="empty_target")
        if not cid or cid == "auto":
            cid = channel_for_url(target_text)
        if cid not in CHANNELS:
            return _result(STATUS_UNAVAILABLE, channel=cid, action="read",
                           reason="unknown_channel")
        if "read" not in CHANNELS[cid].actions:
            return _result(STATUS_UNAVAILABLE, channel=cid, action="read",
                           reason="action_not_supported")
        impl = self._channels[cid]
        try:
            result = impl.read(target_text)
        except Exception as exc:  # noqa: BLE001
            result = _result(STATUS_NETWORK_FAILED, channel=cid, action="read",
                             reason="channel_error:" + type(exc).__name__)
        result["channel"] = cid
        result.setdefault("schema", "jumi.reach.v1")
        result["ok"] = result.get("status") == STATUS_SUCCESS
        return result

    def transcript(self, url: Any) -> dict[str, Any]:
        target = str(url or "").strip()[:MAX_TARGET_CHARS]
        if not self._enabled:
            return _result(STATUS_BLOCKED, channel="", action="transcript",
                           reason="reach_disabled_by_user")
        if not target:
            return _result(STATUS_BLOCKED, channel="", action="transcript",
                           reason="empty_url")
        channel = channel_for_url(_normalize_url(target)) if target.startswith("http") \
            else channel_for_url(target)
        if channel not in ("youtube", "bilibili", "xiaoyuzhou"):
            return _result(STATUS_UNAVAILABLE, channel=channel, action="transcript",
                           reason="transcript_channel_not_supported")
        impl = self._channels[channel]
        try:
            result = impl.transcript(target)
        except Exception as exc:  # noqa: BLE001
            result = _result(STATUS_NETWORK_FAILED, channel=channel, action="transcript",
                             reason="channel_error:" + type(exc).__name__)
        result["channel"] = channel
        result.setdefault("schema", "jumi.reach.v1")
        result["ok"] = result.get("status") == STATUS_SUCCESS
        return result

    # -- Coworker tool contract ---------------------------------------------

    def tool_specs(self) -> list[dict[str, Any]]:
        """Read-only tools exposed to the Coworker agent (default ON)."""
        if not self._enabled:
            return []
        return [
            {
                "name": "reach_search",
                "description": "Search the internet across platforms (web, GitHub, "
                               "YouTube, Bilibili, V2EX, X, Reddit, LinkedIn, "
                               "XiaoHongShu, Xueqiu, Boss Zhipin, Xiaoyuzhou, "
                               "Facebook, Instagram). Returns merged JSON items "
                               "tagged with their source channel.",
                "params": [
                    {"name": "query", "type": "string", "required": True},
                    {"name": "channels", "type": "string", "required": False},
                ],
            },
            {
                "name": "reach_read",
                "description": "Read the clean text of one post/article/video/job "
                               "page from a Reach channel (auto-detected from URL "
                               "when channel is omitted).",
                "params": [
                    {"name": "channel", "type": "string", "required": False},
                    {"name": "target", "type": "string", "required": True},
                ],
            },
            {
                "name": "reach_transcript",
                "description": "Fetch the subtitle/transcript text of one YouTube "
                               "video or Xiaoyuzhou episode; honest unavailable "
                               "when no subtitles exist.",
                "params": [
                    {"name": "url", "type": "string", "required": True},
                ],
            },
        ]

    def coworker_reach(self, text: Any = None) -> dict[str, Any]:
        """Coworker default-ON Reach context: tools + automatic route."""
        ctx: dict[str, Any] = {
            "schema": "jumi.reach.coworker.v1",
            "reach_enabled": self._enabled,
            "setup_required": False,
            "tools": self.tool_specs(),
            "tool_names": [t["name"] for t in self.tool_specs()],
        }
        if text is not None:
            ctx["route"] = route_text(text)
        return ctx

    def dispatch_tool(self, name: Any, args: Any = None) -> str:
        """Run one Coworker Reach tool; returns one JSON string."""
        tool = str(name or "").strip()
        if tool not in COWORKER_TOOL_NAMES:
            payload = {"schema": "jumi.reach.v1", "ok": False,
                       "status": STATUS_UNAVAILABLE, "reason": "unknown_tool",
                       "tool": tool[:64]}
            return json.dumps(payload, ensure_ascii=False)
        arg_map = dict(args) if isinstance(args, Mapping) else {}
        if tool == "reach_search":
            result = self.search(arg_map.get("query"), arg_map.get("channels"))
        elif tool == "reach_read":
            result = self.read(arg_map.get("channel"), arg_map.get("target"))
        else:
            result = self.transcript(arg_map.get("url"))
        result = dict(result)
        result["tool"] = tool
        payload = scrub_text(json.dumps(result, ensure_ascii=False, default=str),
                             max_chars=24_000)
        # Keep the payload JSON-safe after scrubbing: scrubbing text inside a
        # JSON string never breaks its shape (quotes are untouched), so it
        # stays parseable for the gate and the Coworker agent.
        digest = _args_digest(tool, arg_map)
        self._cache[digest] = {"payload": payload,
                               "status": str(result.get("status") or "")}
        self.audit.append({"tool": tool, "args_digest": digest,
                           "status": str(result.get("status") or "")})
        if len(self.audit) > 200:
            del self.audit[:-200]
        return payload

    # -- register as optional Orchestrator tool set --------------------------

    def register_tools(self, registry: Any, *, param_factory: Any, tool_factory: Any,
                       spec_factory: Any) -> None:
        """Add the three reach tools to a typed ToolRegistry (when enabled)."""
        if not self._enabled:
            return
        def _handler_for(tool_name: str):
            def _handler(**kwargs):
                return self.dispatch_tool(tool_name, kwargs)
            # Lets the registry's verifier re-derive evidence for this tool
            # without the tool ever blessing its own payload.
            _handler.reach_service = self
            return _handler
        registry.add(tool_factory(
            spec=spec_factory(
                "reach_search", False,
                "Search the internet across platforms through Jumi Reach and "
                "return merged JSON items tagged with their source channel.",
            ),
            params=(
                param_factory("query", "string", "Search query, max 200 chars."),
                param_factory("channels", "string",
                              "Optional comma-separated channels; empty routes automatically.",
                              False),
            ),
            handler=_handler_for("reach_search"),
        ))
        registry.add(tool_factory(
            spec=spec_factory(
                "reach_read", False,
                "Read the clean text of one post/article/video/job page through "
                "Jumi Reach.",
            ),
            params=(
                param_factory("channel", "string", "Optional channel id.", False),
                param_factory("target", "string", "URL or id to read."),
            ),
            handler=_handler_for("reach_read"),
        ))
        registry.add(tool_factory(
            spec=spec_factory(
                "reach_transcript", False,
                "Fetch the subtitle/transcript text of one YouTube video or "
                "Xiaoyuzhou episode; honest unavailable when absent.",
            ),
            params=(
                param_factory("url", "string", "YouTube or Xiaoyuzhou URL."),
            ),
            handler=_handler_for("reach_transcript"),
        ))


COWORKER_TOOL_NAMES = ("reach_search", "reach_read", "reach_transcript")

_DEFAULT_REACH: dict[str, "ReachService"] = {}


def get_default_reach(root: Any = None) -> "ReachService":
    """Process-wide default-ON Reach for Coworker (one per app-private root)."""
    key = str(Path(str(root)).resolve()) if root else "default"
    service = _DEFAULT_REACH.get(key)
    if service is None:
        base = Path(str(root)) if root else None
        ledger = None
        if base is not None:
            try:
                ledger = EgressLedger(base / "reach_egress.jsonl")
            except Exception:  # noqa: BLE001 - unwritable root: RAM-only Reach
                ledger = None
        service = ReachService(
            enabled=DEFAULT_ENABLED,
            ledger=ledger,
            settings_path=(base / "reach_settings.json") if base else None,
        )
        _DEFAULT_REACH[key] = service
    return service


def _dedupe_key(url: str) -> str:
    text = str(url or "").strip().lower()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text if "://" in text else "https://" + text)
    except ValueError:
        return text
    host = (parts.hostname or "").removeprefix("www.")
    path = parts.path.rstrip("/")
    return host + path


def _dominant_failure(statuses: list[str]) -> str:
    for candidate in (STATUS_LOGIN_REQUIRED, STATUS_TIMEOUT, STATUS_NETWORK_FAILED,
                      STATUS_BLOCKED, STATUS_UNAVAILABLE):
        if candidate in statuses:
            return candidate
    return STATUS_UNAVAILABLE
