"""Jumi Reach tests (30 Dec 2026) - mock transports only, no live scraping.

Every channel is exercised through an injected `fetch` double and a fake
`PhoneSessionReader`; no test touches the network. CI makes no live scrape
claim and no phone/device claim.

Covered:
  * every Agent-Reach channel (web, GitHub, YouTube, Bilibili, V2EX; login:
    X/Twitter, Reddit, LinkedIn, XiaoHongShu, Xueqiu, Boss Zhipin,
    Xiaoyuzhou; experimental: Facebook, Instagram) mock success returns clean
    structured JSON;
  * login-required fallback: public path tried first, then login_required with
    a login guide; a logged-in phone session succeeds on the own session;
  * merged cross-channel search dedupes and tags each item with its source
    channel; partial results report the failed channels;
  * transcript mock success + genuinely-unavailable case;
  * failure cases fail closed (network, timeout, oversized, blocked URL,
    CAPTCHA pause handoff) with no fake data; egress ledger secret scan clean;
  * default ON inside Coworker + settings toggle; automatic routing from words
    or a pasted URL; Coworker tool contract through the Orchestrator gate;
  * Kotlin/strings/docs source contracts for the Reach toggle.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "main" / "python"))

from jumi_runtime import android_bridge as bridge  # noqa: E402
from jumi_runtime import reach as reach_mod  # noqa: E402
from jumi_runtime.model import Proposal  # noqa: E402
from jumi_runtime.orchestrator import Orchestrator  # noqa: E402
from jumi_runtime.pocket_runtime.egress import EgressLedger  # noqa: E402
from jumi_runtime.providers import ScriptedProvider  # noqa: E402
from jumi_runtime.reach import (  # noqa: E402
    CHANNEL_ORDER,
    CHANNELS,
    CHANNEL_IMPL_CLASSES,
    COWORKER_TOOL_NAMES,
    DEFAULT_ENABLED,
    REACH_UPSTREAM_COMMIT,
    REACH_UPSTREAM_LICENSE,
    REACH_UPSTREAM_URL,
    NullSessionReader,
    ReachService,
    channel_for_url,
    get_default_reach,
    route_text,
)
from jumi_runtime.security import Outcome, Status  # noqa: E402

REPO_ROOT = None
for _p in Path(__file__).resolve().parents:
    if (_p / "THIRD_PARTY_NOTICES.md").exists():
        REPO_ROOT = _p
        break
ANDROID = (REPO_ROOT or Path(__file__).resolve().parents[3]) / "platform/android-voice"


class FakeFetch:
    """Route-by-substring transport double; records every URL (no network)."""

    def __init__(self, routes=None, *, default=None, exc=None):
        self.routes = routes or {}
        self.default = default
        self.exc = exc
        self.calls: list[dict] = []

    def __call__(self, url, headers, timeout_s, max_bytes):
        self.calls.append({"url": url, "headers": dict(headers or {}),
                           "timeout_s": timeout_s, "max_bytes": max_bytes})
        if self.exc is not None:
            raise self.exc
        for key, value in self.routes.items():
            if key in url:
                if callable(value):
                    return value(url, headers, timeout_s, max_bytes)
                if isinstance(value, Exception):
                    raise value
                return dict(value)
        if self.default is not None:
            return dict(self.default)
        raise OSError("no mock route for " + url)


class FakeSession:
    """Fake phone session reader (own logged-in app session)."""

    def __init__(self, replies=None, default=None):
        self.replies = replies or {}
        self.default = default
        self.calls: list[tuple] = []

    def open(self, channel, action, target):
        self.calls.append((channel, action, target))
        if (channel, action) in self.replies:
            return dict(self.replies[(channel, action)])
        if channel in self.replies:
            return dict(self.replies[channel])
        if self.default is not None:
            return dict(self.default)
        return {"status": "login_required", "reason": "not_logged_in"}


# -- mock page/endpoint fixtures -------------------------------------------

WEB_SEARCH_HTML = (
    '<div><a class="result__a" href="https://example.com/article">Example Article</a>'
    '<a class="result__snippet">A clean web snippet about Jumi.</a></div>'
    '<div><a class="result__a" href="https://github.com/rizvikhan157/jumi-harness">'
    'jumi-harness repo</a><a class="result__snippet">Duplicate of the GitHub hit.</a></div>'
)
WEB_PAGE_HTML = (
    "<html><head><title>Example Page</title></head><body>"
    "<p>Hello Reach readers, this is the clean body text.</p>"
    "<script>evil()</script></body></html>"
)
GITHUB_SEARCH_JSON = json.dumps({"items": [{
    "full_name": "rizvikhan157/jumi-harness",
    "html_url": "https://github.com/rizvikhan157/jumi-harness",
    "owner": {"login": "rizvikhan157"},
    "updated_at": "2026-12-30T00:00:00Z",
    "description": "Jumi Harness repo",
}]})
GITHUB_REPO_JSON = json.dumps({
    "full_name": "rizvikhan157/jumi-harness",
    "html_url": "https://github.com/rizvikhan157/jumi-harness",
    "description": "Jumi Harness repo", "language": "Kotlin",
    "stargazers_count": 3, "default_branch": "main",
    "updated_at": "2026-12-30T00:00:00Z", "owner": {"login": "rizvikhan157"},
})
YT_SEARCH_HTML = (
    "<html><script>var ytInitialData = " + json.dumps({
        "contents": {"a": {"videoRenderer": {
            "videoId": "abc12345678",
            "title": {"runs": [{"text": "Jumi Demo Video"}]},
            "ownerText": {"runs": [{"text": "Jumi Channel"}]},
            "publishedTimeText": {"simpleText": "2 days ago"},
            "descriptionSnippet": {"runs": [{"text": "Demo snippet"}]},
        }}}
    }) + ";</script></html>"
)
YT_WATCH_HTML = (
    "<html><head><title>Jumi Demo Video - YouTube</title></head><body>"
    "<script>var ytInitialPlayerResponse = " + json.dumps({
        "videoDetails": {"title": "Jumi Demo Video", "author": "Jumi Channel",
                         "shortDescription": "Video description body."},
        "microformat": {"playerMicroformatRenderer":
                        {"publishDate": "2026-12-28T00:00:00Z"}},
        "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [{
            "baseUrl": "https://www.youtube.com/api/timedtext?v=abc12345678&lang=en",
            "languageCode": "en", "kind": "manual",
        }]}},
    }) + ";</script></body></html>"
)
YT_WATCH_NO_SUBS_HTML = (
    "<html><head><title>No Subs Video - YouTube</title></head><body>"
    "<script>var ytInitialPlayerResponse = " + json.dumps({
        "videoDetails": {"title": "No Subs Video", "author": "Jumi Channel",
                         "shortDescription": "No captions here."},
    }) + ";</script></body></html>"
)
YT_CAPTIONS_JSON = json.dumps({"events": [
    {"segs": [{"utf8": "hello from subtitles"}]},
    {"segs": [{"utf8": "second caption line"}]},
]})
BILI_SEARCH_JSON = json.dumps({"code": 0, "data": {"result": [{
    "bvid": "BV1xx411c7mD", "title": '<em class="keyword">Jumi</em> demo',
    "author": "UP owner", "pubdate": 1767139200,
    "arcurl": "https://www.bilibili.com/video/BV1xx411c7mD",
    "description": "bilibili desc",
}]}})
BILI_VIEW_JSON = json.dumps({"code": 0, "data": {
    "bvid": "BV1xx411c7mD", "title": "Jumi Demo", "owner": {"name": "UP owner"},
    "pubdate": 1767139200, "desc": "Bilibili description",
    "subtitle": {"list": [{"lan": "ai-zh",
                           "subtitle_url": "//aisubtitle.example.com/sub.json"}]},
}})
BILI_VIEW_NO_SUBS_JSON = json.dumps({"code": 0, "data": {
    "bvid": "BV1xx411c7mD", "title": "Jumi Demo", "owner": {"name": "UP owner"},
    "pubdate": 1767139200, "desc": "Bilibili description", "subtitle": {"list": []},
}})
BILI_SUB_JSON = json.dumps({"body": [{"content": "first subtitle"},
                                     {"content": "second subtitle"}]})
V2EX_SEARCH_JSON = json.dumps({"hits": [{"_source": {
    "id": 1000, "title": "Jumi V2EX topic", "author": "alice",
    "created": "2026-12-29T00:00:00Z", "content": "topic content"}}]})
V2EX_TOPIC_JSON = json.dumps([{
    "id": 1000, "title": "Jumi V2EX topic", "content": "<p>Hello v2ex body</p>",
    "created": 1767139200, "member": {"username": "alice"},
}])
V2EX_REPLIES_JSON = json.dumps([{"content": "reply one"}, {"content": "reply two"}])

TWITTER_SEARCH_JSON = json.dumps({"results": [{
    "url": "https://x.com/alice/status/1", "title": "Tweet title",
    "author": "alice", "published_at": "2026-12-29T00:00:00Z", "text": "tweet body",
}]})
TWITTER_LOGIN_HTML = "<html><body>Log in to X to see this page</body></html>"
REDDIT_SEARCH_JSON = json.dumps({"data": {"children": [{"data": {
    "title": "Reddit post", "permalink": "/r/test/comments/abc/post/",
    "author": "bob", "created_utc": 1767139200, "selftext": "reddit body",
}}]}})
REDDIT_READ_JSON = json.dumps([
    {"data": {"children": [{"data": {
        "title": "Reddit post", "author": "bob", "created_utc": 1767139200,
        "selftext": "reddit body",
    }}]}},
    {"data": {"children": [{"data": {"body": "comment one"}}]}},
])
LINKEDIN_SEARCH_JSON = json.dumps({"jobs": [{
    "url": "https://www.linkedin.com/jobs/view/1", "title": "Kotlin Developer",
    "company": "Acme", "location": "Remote",
}]})
LINKEDIN_JOB_HTML = (
    "<html><head><title>Kotlin Developer | Acme</title></head><body>"
    "<p>Job description body text</p></body></html>"
)
XHS_SEARCH_JSON = json.dumps({"items": [{
    "url": "https://www.xiaohongshu.com/explore/1", "title": "Note title",
    "author": "note author", "text": "note text body",
}]})
XHS_NOTE_HTML = (
    "<html><head><title>Note title</title></head><body>"
    "<p>XiaoHongShu note body</p></body></html>"
)
XUEQIU_SEARCH_JSON = json.dumps({"stocks": [{
    "symbol": "AAPL", "name": "Apple", "en_name": "Apple Inc", "exchange": "NASDAQ",
}]})
XUEQIU_QUOTE_JSON = json.dumps({"data": {"quote": {
    "symbol": "AAPL", "name": "Apple", "current": 123.4, "percent": 1.2,
    "currency": "USD",
}}})
BOSS_SEARCH_JSON = json.dumps({"jobs": [{
    "url": "https://www.zhipin.com/job_detail/1.html", "title": "Kotlin Engineer",
    "company": "Acme", "salary": "20-30K",
}]})
BOSS_JOB_JSON = json.dumps({
    "title": "Kotlin Engineer", "company": "Acme", "description": "JD text",
})
XYZ_READ_JSON = json.dumps({
    "title": "Episode 1", "author": "Show Name", "description": "Show notes body",
})
XYZ_TRANSCRIPT_JSON = json.dumps({
    "title": "Episode 1", "transcript": "podcast transcript text",
})
FB_SEARCH_JSON = json.dumps({"items": [{
    "url": "https://www.facebook.com/post/1", "title": "FB post",
    "author": "Page", "text": "fb text",
}]})
FB_PAGE_HTML = (
    "<html><head><title>FB post</title></head><body>"
    "<p>Facebook page body</p></body></html>"
)
IG_SEARCH_JSON = json.dumps({"users": [{"user": {
    "username": "gram", "full_name": "Gram Name", "biography": "bio",
}}]})
IG_PAGE_HTML = (
    "<html><head><title>Gram Name</title></head><body>"
    "<p>Instagram page body</p></body></html>"
)


def _success_routes() -> dict:
    return {
        "html.duckduckgo.com": {"status": 200, "text": WEB_SEARCH_HTML},
        "api.github.com/search/repositories": {"status": 200, "text": GITHUB_SEARCH_JSON},
        "api.github.com/repos/rizvikhan157/jumi-harness": {"status": 200, "text": GITHUB_REPO_JSON},
        "youtube.com/results?": {"status": 200, "text": YT_SEARCH_HTML},
        "api/timedtext": {"status": 200, "text": YT_CAPTIONS_JSON},
        "youtube.com/watch": {"status": 200, "text": YT_WATCH_HTML},
        "api.bilibili.com/x/web-interface/search/type": {"status": 200, "text": BILI_SEARCH_JSON},
        "api.bilibili.com/x/web-interface/view": {"status": 200, "text": BILI_VIEW_JSON},
        "aisubtitle.example.com": {"status": 200, "text": BILI_SUB_JSON},
        "sov2ex.com/api/search": {"status": 200, "text": V2EX_SEARCH_JSON},
        "v2ex.com/api/topics/show.json": {"status": 200, "text": V2EX_TOPIC_JSON},
        "v2ex.com/api/replies/show.json": {"status": 200, "text": V2EX_REPLIES_JSON},
        "x.com/search": {"status": 200, "text": TWITTER_SEARCH_JSON},
        "x.com/alice/status/1": {"status": 200, "text": TWITTER_SEARCH_JSON},
        "reddit.com/search.json": {"status": 200, "text": REDDIT_SEARCH_JSON},
        "reddit.com/r/test/comments/abc/post/.json": {"status": 200, "text": REDDIT_READ_JSON},
        "linkedin.com/jobs/search": {"status": 200, "text": LINKEDIN_SEARCH_JSON},
        "linkedin.com/jobs/view/1": {"status": 200, "text": LINKEDIN_JOB_HTML},
        "xiaohongshu.com/search_result": {"status": 200, "text": XHS_SEARCH_JSON},
        "xiaohongshu.com/explore/1": {"status": 200, "text": XHS_NOTE_HTML},
        "xueqiu.com/stock/search.json": {"status": 200, "text": XUEQIU_SEARCH_JSON},
        "stock.xueqiu.com/v5/stock/quote.json": {"status": 200, "text": XUEQIU_QUOTE_JSON},
        "zhipin.com/web/geek/job": {"status": 200, "text": BOSS_SEARCH_JSON},
        "zhipin.com/job_detail/1.html": {"status": 200, "text": BOSS_JOB_JSON},
        "xiaoyuzhoufm.com/episode/1": {"status": 200, "text": XYZ_READ_JSON},
        "facebook.com/search/top": {"status": 200, "text": FB_SEARCH_JSON},
        "facebook.com/post/1": {"status": 200, "text": FB_PAGE_HTML},
        "instagram.com/web/search/topsearch": {"status": 200, "text": IG_SEARCH_JSON},
        "instagram.com/gram/": {"status": 200, "text": IG_PAGE_HTML},
        "example.com/article": {"status": 200, "text": WEB_PAGE_HTML},
    }


def _assert_item_shape(case: unittest.TestCase, item: dict) -> None:
    for key in ("channel", "url", "title", "author", "published_at", "text",
                "source_link"):
        case.assertIn(key, item)
        case.assertIsInstance(item[key], str)
    case.assertTrue(item["channel"] in CHANNELS, item["channel"])
    case.assertTrue(item["url"] or item["source_link"], item)


class TestChannelRegistry(unittest.TestCase):
    def test_every_upstream_channel_is_accounted_for(self) -> None:
        expected_default = {"web", "github", "youtube", "bilibili", "v2ex"}
        expected_login = {"twitter", "reddit", "linkedin", "xiaohongshu",
                          "xueqiu", "boss_zhipin", "xiaoyuzhou"}
        expected_experimental = {"facebook", "instagram"}
        self.assertEqual(set(CHANNEL_ORDER),
                         expected_default | expected_login | expected_experimental)
        self.assertEqual(len(CHANNEL_ORDER), 14)
        self.assertEqual(set(CHANNEL_IMPL_CLASSES), set(CHANNEL_ORDER))
        for cid in expected_default:
            self.assertEqual(CHANNELS[cid].level, "default")
            self.assertFalse(CHANNELS[cid].login_required)
        for cid in expected_login:
            self.assertEqual(CHANNELS[cid].level, "login")
            self.assertTrue(CHANNELS[cid].login_required)
        for cid in expected_experimental:
            self.assertEqual(CHANNELS[cid].level, "experimental")
        self.assertEqual(REACH_UPSTREAM_LICENSE, "MIT")
        self.assertEqual(REACH_UPSTREAM_COMMIT,
                         "6b0b283ef90c6078ba1e49d84bfd8b1b24b05722")
        self.assertIn("agent-reach", REACH_UPSTREAM_URL)


class TestChannelMockSuccess(unittest.TestCase):
    def setUp(self) -> None:
        self.fetch = FakeFetch(_success_routes())
        self.service = ReachService(fetch=self.fetch)

    def test_no_login_channels_search_and_read_structured_json(self) -> None:
        # web
        web = self.service.search("jumi harness", "web")
        self.assertEqual(web["status"], "success")
        self.assertGreaterEqual(len(web["items"]), 1)
        for item in web["items"]:
            _assert_item_shape(self, item)
            self.assertEqual(item["channel"], "web")
        self.assertEqual(web["items"][0]["url"], "https://example.com/article")
        self.assertEqual(web["items"][0]["author"], "")
        page = self.service.read("web", "https://example.com/article")
        self.assertEqual(page["status"], "success")
        self.assertIn("clean body text", page["text"])
        self.assertNotIn("evil()", page["text"])
        self.assertEqual(page["title"], "Example Page")
        self.assertEqual(page["channel"], "web")

        # github
        gh = self.service.search("jumi harness", "github")
        self.assertEqual(gh["status"], "success")
        self.assertEqual(gh["items"][0]["title"], "rizvikhan157/jumi-harness")
        self.assertEqual(gh["items"][0]["author"], "rizvikhan157")
        self.assertEqual(gh["items"][0]["channel"], "github")
        repo = self.service.read("github", "https://github.com/rizvikhan157/jumi-harness")
        self.assertEqual(repo["status"], "success")
        self.assertEqual(repo["title"], "rizvikhan157/jumi-harness")
        self.assertIn("stars: 3", repo["text"])

        # youtube search + read
        yt = self.service.search("jumi demo", "youtube")
        self.assertEqual(yt["status"], "success")
        self.assertEqual(yt["items"][0]["url"],
                         "https://www.youtube.com/watch?v=abc12345678")
        self.assertEqual(yt["items"][0]["title"], "Jumi Demo Video")
        self.assertEqual(yt["items"][0]["author"], "Jumi Channel")
        video = self.service.read("youtube", "https://www.youtube.com/watch?v=abc12345678")
        self.assertEqual(video["status"], "success")
        self.assertIn("Video description body", video["text"])

        # bilibili search + read
        bili = self.service.search("jumi", "bilibili")
        self.assertEqual(bili["status"], "success")
        self.assertEqual(bili["items"][0]["title"], "Jumi demo")
        self.assertEqual(bili["items"][0]["author"], "UP owner")
        bvid = self.service.read("bilibili",
                                 "https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(bvid["status"], "success")
        self.assertIn("Bilibili description", bvid["text"])

        # v2ex search + read (topic + replies)
        v2 = self.service.search("jumi", "v2ex")
        self.assertEqual(v2["status"], "success")
        self.assertEqual(v2["items"][0]["url"], "https://www.v2ex.com/t/1000")
        topic = self.service.read("v2ex", "https://www.v2ex.com/t/1000")
        self.assertEqual(topic["status"], "success")
        self.assertIn("Hello v2ex body", topic["text"])
        self.assertIn("reply one", topic["text"])
        self.assertEqual(topic["author"], "alice")

    def test_each_channel_transcript_mock_success(self) -> None:
        yt = self.service.transcript("https://www.youtube.com/watch?v=abc12345678")
        self.assertEqual(yt["status"], "success")
        self.assertEqual(yt["channel"], "youtube")
        self.assertIn("hello from subtitles", yt["text"])
        self.assertEqual(yt["language"], "en")
        bili = self.service.transcript("https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(bili["status"], "success")
        self.assertIn("first subtitle", bili["text"])
        self.assertEqual(bili["channel"], "bilibili")
        routes = _success_routes()
        routes["xiaoyuzhoufm.com/episode/1"] = {"status": 200, "text": XYZ_TRANSCRIPT_JSON}
        svc = ReachService(fetch=FakeFetch(routes))
        xyz = svc.transcript("https://www.xiaoyuzhoufm.com/episode/1")
        self.assertEqual(xyz["status"], "success")
        self.assertEqual(xyz["channel"], "xiaoyuzhou")
        self.assertIn("podcast transcript text", xyz["text"])

    def test_login_channels_public_success_path(self) -> None:
        cases = [
            ("twitter", "search", "jumi", "https://www.youtube.com/"),  # placeholder
        ]
        tw = self.service.search("jumi", "twitter")
        self.assertEqual(tw["status"], "success")
        self.assertEqual(tw["channel_backends"]["twitter"], "public")
        self.assertEqual(tw["items"][0]["channel"], "twitter")
        tw_read = self.service.read("twitter", "https://x.com/alice/status/1")
        self.assertEqual(tw_read["status"], "success")
        self.assertIn("tweet body", tw_read["text"])
        rd = self.service.search("jumi", "reddit")
        self.assertEqual(rd["status"], "success")
        self.assertEqual(rd["items"][0]["channel"], "reddit")
        rd_read = self.service.read(
            "reddit", "https://www.reddit.com/r/test/comments/abc/post/")
        self.assertEqual(rd_read["status"], "success")
        self.assertIn("comment one", rd_read["text"])
        li = self.service.search("kotlin remote", "linkedin")
        self.assertEqual(li["status"], "success")
        self.assertEqual(li["items"][0]["title"], "Kotlin Developer")
        li_read = self.service.read("linkedin", "https://www.linkedin.com/jobs/view/1")
        self.assertEqual(li_read["status"], "success")
        self.assertIn("Job description body", li_read["text"])
        xhs = self.service.search("jumi note", "xiaohongshu")
        self.assertEqual(xhs["status"], "success")
        self.assertEqual(xhs["items"][0]["title"], "Note title")
        xhs_read = self.service.read("xiaohongshu",
                                     "https://www.xiaohongshu.com/explore/1")
        self.assertEqual(xhs_read["status"], "success")
        self.assertIn("XiaoHongShu note body", xhs_read["text"])
        xq = self.service.search("apple", "xueqiu")
        self.assertEqual(xq["status"], "success")
        self.assertEqual(xq["items"][0]["title"], "Apple")
        xq_read = self.service.read("xueqiu", "https://xueqiu.com/S/AAPL")
        self.assertEqual(xq_read["status"], "success")
        self.assertIn("current: 123.4", xq_read["text"])
        boss = self.service.search("kotlin", "boss_zhipin")
        self.assertEqual(boss["status"], "success")
        self.assertEqual(boss["items"][0]["title"], "Kotlin Engineer")
        boss_read = self.service.read("boss_zhipin",
                                      "https://www.zhipin.com/job_detail/1.html")
        self.assertEqual(boss_read["status"], "success")
        self.assertIn("JD text", boss_read["text"])
        xyz = self.service.read("xiaoyuzhou", "https://www.xiaoyuzhoufm.com/episode/1")
        self.assertEqual(xyz["status"], "success")
        self.assertEqual(xyz["title"], "Episode 1")
        self.assertIn("Show notes body", xyz["text"])
        fb = self.service.search("jumi", "facebook")
        self.assertEqual(fb["status"], "success")
        self.assertEqual(fb["items"][0]["channel"], "facebook")
        fb_read = self.service.read("facebook", "https://www.facebook.com/post/1")
        self.assertEqual(fb_read["status"], "success")
        self.assertIn("Facebook page body", fb_read["text"])
        ig = self.service.search("gram", "instagram")
        self.assertEqual(ig["status"], "success")
        self.assertEqual(ig["items"][0]["title"], "Gram Name")
        ig_read = self.service.read("instagram", "https://www.instagram.com/gram/")
        self.assertEqual(ig_read["status"], "success")
        self.assertIn("Instagram page body", ig_read["text"])
        for item in tw["items"] + rd["items"] + li["items"] + xhs["items"] \
                + xq["items"] + boss["items"] + fb["items"] + ig["items"]:
            _assert_item_shape(self, item)

    def test_transcript_genuinely_unavailable_is_honest(self) -> None:
        routes = _success_routes()
        routes["youtube.com/watch"] = {"status": 200, "text": YT_WATCH_NO_SUBS_HTML}
        routes["xiaoyuzhoufm.com/episode/1"] = {"status": 200, "text": XYZ_READ_JSON}
        routes["api.bilibili.com/x/web-interface/view"] = {
            "status": 200, "text": BILI_VIEW_NO_SUBS_JSON}
        svc = ReachService(fetch=FakeFetch(routes))
        yt = svc.transcript("https://www.youtube.com/watch?v=abc12345678")
        self.assertEqual(yt["status"], "unavailable")
        self.assertEqual(yt["reason"], "subtitles_unavailable")
        self.assertEqual(yt.get("text", ""), "")
        xyz = svc.transcript("https://www.xiaoyuzhoufm.com/episode/1")
        self.assertEqual(xyz["status"], "unavailable")
        self.assertEqual(xyz["reason"], "transcript_unavailable")
        self.assertEqual(xyz.get("text", ""), "")
        bili = svc.transcript("https://www.bilibili.com/video/BV1xx411c7mD")
        self.assertEqual(bili["status"], "unavailable")
        self.assertEqual(bili["reason"], "subtitles_unavailable")
        # unsupported channel transcript is honestly unavailable
        other = svc.transcript("https://example.com/article")
        self.assertEqual(other["status"], "unavailable")
        self.assertEqual(other["reason"], "transcript_channel_not_supported")


class TestLoginRequiredFallback(unittest.TestCase):
    LOGIN_CASES = [
        ("twitter", "search", "jumi", "https://x.com/search?q=jumi"),
        ("reddit", "search", "jumi", "https://www.reddit.com/search.json?q=jumi"),
        ("linkedin", "search", "kotlin", "https://www.linkedin.com/jobs/search?keywords=kotlin"),
        ("xiaohongshu", "search", "note", "https://www.xiaohongshu.com/search_result?keyword=note"),
        ("xueqiu", "search", "apple", "https://xueqiu.com/stock/search.json?code=apple"),
        ("boss_zhipin", "search", "kotlin", "https://www.zhipin.com/web/geek/job?query=kotlin"),
    ]

    def test_public_path_tried_then_login_required(self) -> None:
        fetch = FakeFetch(default={"status": 403, "text": "forbidden"})
        service = ReachService(fetch=fetch, session_reader=NullSessionReader())
        for channel, action, query, expected_url_part in self.LOGIN_CASES:
            before = len(fetch.calls)
            res = service.search(query, channel)
            self.assertEqual(res["status"], "login_required", channel)
            self.assertFalse(res["ok"], channel)
            self.assertEqual(res["failed_channels"][0]["channel"], channel)
            self.assertIn("login_guide", res["failed_channels"][0])
            guide = res["failed_channels"][0]["login_guide"]
            self.assertEqual(guide["channel"], channel)
            self.assertTrue(guide["login_url"].startswith("https://"))
            self.assertTrue(guide["needs_user"])
            self.assertFalse(guide["passwords_or_cookies_requested"])
            # the public path was tried before falling back
            self.assertEqual(len(fetch.calls), before + 1, channel)
            self.assertIn(expected_url_part.split("?")[0], fetch.calls[-1]["url"])
            self.assertEqual(res["items"], [])
        # read fallback also tries public first
        fetch2 = FakeFetch(default={"status": 403, "text": "forbidden"})
        svc2 = ReachService(fetch=fetch2, session_reader=NullSessionReader())
        for channel, target in (
            ("twitter", "https://x.com/alice/status/1"),
            ("reddit", "https://www.reddit.com/r/test/comments/abc/post/"),
            ("linkedin", "https://www.linkedin.com/jobs/view/1"),
            ("xiaohongshu", "https://www.xiaohongshu.com/explore/1"),
            ("xueqiu", "https://xueqiu.com/S/AAPL"),
            ("boss_zhipin", "https://www.zhipin.com/job_detail/1.html"),
            ("xiaoyuzhou", "https://www.xiaoyuzhoufm.com/episode/1"),
        ):
            before = len(fetch2.calls)
            res = svc2.read(channel, target)
            self.assertEqual(res["status"], "login_required", channel)
            self.assertEqual(len(fetch2.calls), before + 1, channel)
            self.assertIn("login_guide", res)
            self.assertEqual(res["login_guide"]["channel"], channel)
            self.assertEqual(res.get("text", ""), "")

    def test_twitter_login_wall_html_falls_back(self) -> None:
        fetch = FakeFetch({"x.com/search": {"status": 200, "text": TWITTER_LOGIN_HTML}})
        svc = ReachService(fetch=fetch, session_reader=NullSessionReader())
        res = svc.search("jumi", "twitter")
        self.assertEqual(res["status"], "login_required")
        self.assertEqual(res["failed_channels"][0]["reason"], "login_required")
        self.assertEqual(res["failed_channels"][0]["public_attempt"]["reason"], "login_wall")

    def test_phone_session_logged_in_success(self) -> None:
        items = [{
            "channel": "twitter", "url": "https://x.com/a/status/2", "title": "own feed",
            "author": "a", "published_at": "", "text": "session item",
            "source_link": "https://x.com/a/status/2",
        }]
        replies = {}
        for channel, _action, _q, _u in self.LOGIN_CASES:
            replies[(channel, "search")] = {
                "status": "success", "items": [
                    {**items[0], "channel": channel}
                ], "text": "ok",
            }
        replies[("xiaoyuzhou", "read")] = {
            "status": "success", "title": "Ep", "text": "own session notes",
        }
        fetch = FakeFetch(default={"status": 403, "text": "forbidden"})
        session = FakeSession(replies)
        svc = ReachService(fetch=fetch, session_reader=session)
        for channel, _action, query, _u in self.LOGIN_CASES:
            res = svc.search(query, channel)
            self.assertEqual(res["status"], "success", channel)
            self.assertEqual(res["channel_backends"][channel], "phone_session", channel)
            self.assertEqual(res["items"][0]["channel"], channel)
        xyz = svc.read("xiaoyuzhou", "https://www.xiaoyuzhoufm.com/episode/1")
        self.assertEqual(xyz["status"], "success")
        self.assertEqual(xyz["backend"], "phone_session")
        self.assertTrue(any(c[0] == "xiaoyuzhou" for c in session.calls))

    def test_experimental_channels_honestly_unavailable_when_blocked(self) -> None:
        fetch = FakeFetch(default={"status": 403, "text": "forbidden"})
        svc = ReachService(fetch=fetch, session_reader=NullSessionReader())
        for channel, query in (("facebook", "jumi"), ("instagram", "gram")):
            res = svc.search(query, channel)
            self.assertEqual(res["status"], "unavailable", channel)
            self.assertEqual(res["failed_channels"][0]["reason"],
                             "layout_or_login_blocked", channel)
            self.assertEqual(res["items"], [])
            read = svc.read(channel, "https://www.facebook.com/post/1"
                            if channel == "facebook" else "https://www.instagram.com/gram/")
            self.assertEqual(read["status"], "unavailable")
            self.assertEqual(read["reason"], "layout_or_login_blocked")
        # a logged-in own session can still deliver best-effort success
        session = FakeSession({
            ("facebook", "search"): {"status": "success", "items": [{
                "channel": "facebook", "url": "https://www.facebook.com/post/1",
                "title": "FB", "author": "a", "published_at": "", "text": "x",
                "source_link": "https://www.facebook.com/post/1",
            }]},
        })
        svc2 = ReachService(fetch=FakeFetch(default={"status": 403, "text": ""}),
                            session_reader=session)
        res = svc2.search("jumi", "facebook")
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["channel_backends"]["facebook"], "phone_session")


class TestMergedSearch(unittest.TestCase):
    def test_cross_channel_search_dedupes_and_tags_sources(self) -> None:
        svc = ReachService(fetch=FakeFetch(_success_routes()))
        res = svc.search("jumi harness", "web,github")
        self.assertEqual(res["status"], "success")
        self.assertFalse(res["partial"])
        self.assertEqual(res["channels"], ["web", "github"])
        self.assertEqual(len(res["items"]), 2)  # web dup collapsed with github
        # first occurrence wins, tagged with its source channel
        self.assertEqual(res["items"][0]["channel"], "web")
        self.assertEqual(res["items"][0]["url"], "https://example.com/article")
        self.assertEqual(res["items"][1]["channel"], "web")
        self.assertEqual(res["items"][1]["url"],
                         "https://github.com/rizvikhan157/jumi-harness")
        urls = [i["url"].lower() for i in res["items"]]
        self.assertEqual(len(urls), len(set(urls)))
        for item in res["items"]:
            self.assertIn("channel", item)
        self.assertEqual(res["sources"], {"web": "success", "github": "success"})
        # reverse channel order: the GitHub hit wins and is tagged github
        rev = svc.search("jumi harness", "github,web")
        self.assertEqual(rev["items"][0]["channel"], "github")
        self.assertEqual(rev["items"][0]["url"],
                         "https://github.com/rizvikhan157/jumi-harness")
        self.assertEqual(len(rev["items"]), 2)

    def test_partial_results_report_failed_channels(self) -> None:
        routes = _success_routes()
        routes["api.github.com/search/repositories"] = {"status": 403, "text": ""}
        svc = ReachService(fetch=FakeFetch(routes),
                           session_reader=NullSessionReader())
        res = svc.search("jumi harness", "web,github")
        self.assertEqual(res["status"], "success")
        self.assertTrue(res["partial"])
        self.assertEqual(res["sources"]["web"], "success")
        self.assertEqual(res["sources"]["github"], "blocked")
        failed = [f for f in res["failed_channels"] if f["channel"] == "github"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["status"], "blocked")
        # never fabricated github items
        self.assertTrue(all(i["channel"] == "web" for i in res["items"]))
        # all failed -> failure status (no fake success)
        svc2 = ReachService(fetch=FakeFetch(default={"status": 500, "text": ""}))
        bad = svc2.search("jumi", "github")
        self.assertEqual(bad["status"], "network_failed")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["items"], [])

    def test_unknown_channel_is_reported_not_dropped(self) -> None:
        svc = ReachService(fetch=FakeFetch(_success_routes()))
        res = svc.search("jumi", "web,discord")
        self.assertEqual(res["status"], "success")
        self.assertTrue(res["partial"])
        self.assertIn({"channel": "discord", "status": "unavailable",
                       "reason": "unknown_channel"}, res["failed_channels"])

    def test_auto_search_routes_from_words_and_strips_channel_words(self) -> None:
        fetch = FakeFetch(_success_routes())
        svc = ReachService(fetch=fetch)
        res = svc.search("search github for jumi harness")
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["channels"], ["github"])
        self.assertEqual(res["query"], "jumi harness")
        self.assertIn("api.github.com/search/repositories", fetch.calls[0]["url"])
        res2 = svc.search("search youtube for jumi demo")
        self.assertEqual(res2["channels"], ["youtube"])
        self.assertEqual(res2["query"], "jumi demo")
        res3 = svc.search("jumi harness")  # no channel words -> web default
        self.assertEqual(res3["channels"], ["web"])


class TestFailClosed(unittest.TestCase):
    def test_network_timeout_and_oversized_fail_closed(self) -> None:
        net = ReachService(fetch=FakeFetch(exc=OSError("boom")))
        res = net.search("jumi", "web")
        self.assertEqual(res["status"], "network_failed")
        self.assertFalse(res["ok"])
        self.assertEqual(res["items"], [])

        timeout = ReachService(fetch=FakeFetch(exc=socket.timeout("timed out")))
        res = timeout.search("jumi", "web")
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["items"], [])
        res_read = timeout.read("web", "https://example.com/article")
        self.assertEqual(res_read["status"], "timeout")

        big = ReachService(fetch=FakeFetch({"html.duckduckgo.com": {
            "status": 200, "text": "x" * 500}}), max_bytes=200)
        res = big.search("jumi", "web")
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "response_too_large")
        self.assertEqual(res["items"], [])

    def test_blocked_urls_send_no_request(self) -> None:
        fetch = FakeFetch(_success_routes())
        svc = ReachService(fetch=fetch)
        bad_targets = [
            "http://example.com/article",
            "https://10.0.0.5/secret",
            "https://192.168.1.9/secret",
            "https://127.0.0.1/secret",
            "https://localhost/secret",
            "https://169.254.169.254/latest/meta-data",
            "https://user:pw@example.com/article",
            "https://[::1]/secret",
        ]
        for target in bad_targets:
            res = svc.read("web", target)
            self.assertEqual(res["status"], "blocked", target)
            self.assertEqual(res["reason"], "blocked_url", target)
            self.assertEqual(res.get("text", ""), "")
        self.assertEqual(fetch.calls, [])

    def test_permission_gate_and_rate_limit_fail_closed(self) -> None:
        fetch = FakeFetch(_success_routes())
        denied = ReachService(fetch=fetch, permission_check=lambda: False)
        res = denied.search("jumi", "web")
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "permission_denied")
        self.assertEqual(fetch.calls, [])

        now = {"t": 1000.0}
        limited_fetch = FakeFetch(_success_routes())
        limited = ReachService(fetch=limited_fetch, rate_per_minute=2,
                               clock=lambda: now["t"])
        self.assertEqual(limited.search("jumi", "web")["status"], "success")
        self.assertEqual(limited.search("jumi", "web")["status"], "success")
        third = limited.search("jumi", "web")
        self.assertEqual(third["status"], "blocked")
        self.assertEqual(third["reason"], "rate_limited")
        self.assertEqual(len(limited_fetch.calls), 2)  # third never fetched

    def test_captcha_pause_hands_control_to_user_no_data(self) -> None:
        fetch = FakeFetch({"html.duckduckgo.com": {
            "status": 200, "text": "<html>Verify you are human - captcha</html>"}})
        svc = ReachService(fetch=fetch)
        res = svc.search("jumi", "web")
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "captcha_pause_handoff_to_user")
        self.assertTrue(res["needs_user"])
        self.assertTrue(res["resume_after_confirmation"])
        self.assertEqual(res["handoff"], "human_check")
        self.assertEqual(res["items"], [])
        self.assertEqual(len(fetch.calls), 1)  # paused, no retry / no bypass
        # human check inside the phone's own session also pauses
        session = FakeSession({"twitter": {"status": "human_check",
                                          "reason": "2fa_required"}})
        svc2 = ReachService(fetch=FakeFetch(default={"status": 403, "text": ""}),
                            session_reader=session)
        res2 = svc2.search("jumi", "twitter")
        self.assertEqual(res2["status"], "blocked")
        self.assertEqual(res2["handoff"], "human_check")
        self.assertTrue(res2["needs_user"])
        self.assertEqual(res2["items"], [])
        self.assertNotIn('"password":', json.dumps(res2).lower())
        self.assertFalse(res2["login_guides"][0]["passwords_or_cookies_requested"])


class TestSecretsAndLedger(unittest.TestCase):
    def test_ledger_and_results_never_carry_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = EgressLedger(tmp_path / "reach_egress.jsonl")
            routes = _success_routes()
            routes["example.com/article"] = {"status": 200, "text": WEB_PAGE_HTML}
            # Force the X public path to fail so the own session is used.
            routes["x.com/search"] = {"status": 200, "text": TWITTER_LOGIN_HTML}
            session = FakeSession({
                ("twitter", "search"): {
                    "status": "success",
                    "cookies": "sessionid=SECRETCOOKIE123",
                    "password": "hunter2-secret-pass",
                    "token": "sk-sessiontoken1234567890",
                    "items": [{
                        "channel": "twitter", "url": "https://x.com/a/status/2",
                        "title": "own feed", "author": "a", "published_at": "",
                        "text": "clean session item", "source_link": "https://x.com/a/status/2",
                    }],
                },
            })
            svc = ReachService(fetch=FakeFetch(routes, default={"status": 403, "text": ""}),
                               ledger=ledger, session_reader=session)
            res = svc.search("jumi", "web")
            self.assertEqual(res["status"], "success")
            page = svc.read("web", "https://example.com/article?token=SECRETQUERY999")
            self.assertEqual(page["status"], "success")
            tw = svc.search("jumi", "twitter")
            self.assertEqual(tw["status"], "success")
            out_json = json.dumps([res, page, tw], default=str)
            raw_ledger = (tmp_path / "reach_egress.jsonl").read_text(encoding="utf-8")
            for secret in ("SECRETCOOKIE123", "hunter2-secret-pass",
                           "sk-sessiontoken1234567890", "SECRETQUERY999"):
                self.assertNotIn(secret, out_json)
                self.assertNotIn(secret, raw_ledger)
            self.assertNotIn("cookies", out_json.lower())
            lines = [json.loads(line) for line in raw_ledger.splitlines() if line.strip()]
            self.assertGreaterEqual(len(lines), 3)
            for row in lines:
                self.assertEqual(row.get("port"), 443)
                self.assertTrue(str(row.get("purpose", "")).startswith("reach:"))
                self.assertEqual(row.get("workspace_id"), "")
                self.assertNotIn("?", str(row.get("detail") or ""))
            hosts = {row.get("destination") for row in lines}
            self.assertIn("html.duckduckgo.com", hosts)
            self.assertIn("phone_session:twitter", hosts)


class TestDefaultOnToggleAndCoworker(unittest.TestCase):
    def test_default_on_and_settings_toggle_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "reach_settings.json"
            svc = ReachService(fetch=FakeFetch(default={"status": 500, "text": ""}),
                               settings_path=settings)
            self.assertTrue(DEFAULT_ENABLED)
            self.assertTrue(svc.enabled)
            status = svc.status()
            self.assertTrue(status["reach_enabled"])
            self.assertTrue(status["default_on_in_coworker"])
            self.assertEqual(status["tools"], list(COWORKER_TOOL_NAMES))
            self.assertEqual([c["id"] for c in status["channels"]],
                             list(CHANNEL_ORDER))
            ctx = svc.coworker_reach("search github for jumi")
            self.assertTrue(ctx["reach_enabled"])
            self.assertFalse(ctx["setup_required"])
            self.assertEqual(ctx["tool_names"],
                             ["reach_search", "reach_read", "reach_transcript"])
            self.assertEqual(ctx["route"]["channels"], ["github"])
            self.assertEqual(ctx["route"]["query"], "jumi")

            off = svc.set_enabled(False)
            self.assertTrue(off["ok"])
            self.assertFalse(off["reach_enabled"])
            self.assertEqual(svc.tool_specs(), [])
            self.assertEqual(svc.coworker_reach("search web jumi")["tool_names"], [])
            fetch = FakeFetch(_success_routes())
            svc._fetch = fetch
            blocked = svc.search("jumi", "web")
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["reason"], "reach_disabled_by_user")
            self.assertEqual(fetch.calls, [])
            self.assertEqual(svc.read("web", "https://example.com/article")["status"],
                             "blocked")
            self.assertEqual(svc.transcript(
                "https://www.youtube.com/watch?v=abc12345678")["status"], "blocked")
            # persisted: a fresh service on the same settings stays off
            reloaded = ReachService(settings_path=settings)
            self.assertFalse(reloaded.enabled)
            # no settings file -> default ON again
            fresh = ReachService()
            self.assertTrue(fresh.enabled)
            svc.set_enabled(True)
            self.assertTrue(ReachService(settings_path=settings).enabled)

    def test_route_from_pasted_url_and_words(self) -> None:
        url_cases = [
            ("https://www.youtube.com/watch?v=abc12345678", "youtube", "transcript"),
            ("https://youtu.be/abc12345678", "youtube", "transcript"),
            ("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili", "read"),
            ("https://www.v2ex.com/t/1000", "v2ex", "read"),
            ("https://github.com/rizvikhan157/jumi-harness", "github", "read"),
            ("https://x.com/alice/status/1", "twitter", "read"),
            ("https://www.reddit.com/r/test/comments/abc/post/", "reddit", "read"),
            ("https://www.linkedin.com/jobs/view/1", "linkedin", "read"),
            ("https://www.xiaohongshu.com/explore/1", "xiaohongshu", "read"),
            ("https://xueqiu.com/S/AAPL", "xueqiu", "read"),
            ("https://www.zhipin.com/job_detail/1.html", "boss_zhipin", "read"),
            ("https://www.xiaoyuzhoufm.com/episode/1", "xiaoyuzhou", "transcript"),
            ("https://www.facebook.com/post/1", "facebook", "read"),
            ("https://www.instagram.com/gram/", "instagram", "read"),
            ("https://example.com/article", "web", "read"),
        ]
        for url, channel, action in url_cases:
            route = route_text("please read this link " + url)
            self.assertEqual(route["action"], action, url)
            self.assertEqual(route["channel"], channel, url)
            self.assertEqual(route["channels"], [channel], url)
            self.assertEqual(route["target"], url, url)
        self.assertEqual(channel_for_url("https://m.youtube.com/watch?v=abc12345678"),
                         "youtube")
        self.assertEqual(route_text("search reddit for kotlin tips")["channels"],
                         ["reddit"])
        self.assertEqual(route_text("search xiaohongshu for food")["channels"],
                         ["xiaohongshu"])
        self.assertEqual(route_text("search boss zhipin for kotlin")["channels"],
                         ["boss_zhipin"])
        self.assertEqual(route_text("search all channels for jumi")["channels"],
                         list(CHANNEL_ORDER))
        self.assertEqual(route_text("search for jumi harness")["channels"], ["web"])
        self.assertEqual(route_text("search for jumi harness")["query"],
                         "jumi harness")
        self.assertEqual(route_text("github ে jumi খুঁজে দাও")["channels"], ["github"])

    def test_orchestrator_exposes_reach_tools_default_on_and_verifies(self) -> None:
        fetch = FakeFetch(_success_routes())
        svc = ReachService(fetch=fetch)
        orch = Orchestrator(
            provider=ScriptedProvider([
                Proposal(kind="tool", tool="reach_search", args={"query": "jumi"}),
            ]),
            reach_service=svc,
        )
        names = orch.registry.names()
        for tool_name in COWORKER_TOOL_NAMES:
            self.assertIn(tool_name, names)
        turn = orch.handle("search jumi on the web")
        self.assertEqual(turn.status, "succeeded")
        self.assertTrue(turn.verified)
        self.assertEqual(turn.tool, "reach_search")
        self.assertEqual(len(fetch.calls), 1)

        # forged payload never passes the registry verifier
        verifier = orch.registry.verifiers()["reach_search"]
        args = {"query": "jumi"}
        genuine = svc.dispatch_tool("reach_search", args)
        blessed = verifier(args, Outcome(Status.SUCCEEDED, "ok", genuine))
        self.assertEqual(blessed.status, Status.SUCCEEDED)
        forged = verifier(args, Outcome(Status.SUCCEEDED, "ok",
                                        '{"status": "success", "items": []}'))
        self.assertEqual(forged.status, Status.FAILED)
        self.assertEqual(forged.reason, "verification_mismatch")

        # disabled Reach registers no tools -> allowlist refuses (fail closed)
        svc.set_enabled(False)
        orch_off = Orchestrator(
            provider=ScriptedProvider([
                Proposal(kind="tool", tool="reach_search", args={"query": "jumi"}),
            ]),
            reach_service=svc,
        )
        for tool_name in COWORKER_TOOL_NAMES:
            self.assertNotIn(tool_name, orch_off.registry.names())
        off_turn = orch_off.handle("search jumi")
        self.assertNotEqual(off_turn.status, "succeeded")
        self.assertFalse(off_turn.verified)
        # without a reach_service the registry is unchanged
        plain = Orchestrator(provider=ScriptedProvider([]))
        for tool_name in COWORKER_TOOL_NAMES:
            self.assertNotIn(tool_name, plain.registry.names())


class TestReachBridgeAndContracts(unittest.TestCase):
    def test_bridge_status_toggle_and_coworker_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_root = bridge._HUB_ROOT
            old_reach = dict(reach_mod._DEFAULT_REACH)
            reach_mod._DEFAULT_REACH.clear()
            bridge._HUB_ROOT = tmp
            try:
                status = bridge.reach_status()
                self.assertTrue(status["ok"])
                self.assertEqual(status["reach_enabled"], "true")
                self.assertEqual(status["default_enabled"], "true")
                self.assertEqual(json.loads(status["tools_json"]),
                                 ["reach_search", "reach_read", "reach_transcript"])
                channels = json.loads(status["channels_json"])
                self.assertEqual([c["id"] for c in channels], list(CHANNEL_ORDER))
                self.assertEqual(status["upstream_commit"], REACH_UPSTREAM_COMMIT)

                ctx = bridge.coworker_reach("search github for jumi harness")
                self.assertEqual(ctx["reach_enabled"], "true")
                self.assertEqual(ctx["setup_required"], "false")
                self.assertEqual(ctx["tool_names"],
                                 "reach_search,reach_read,reach_transcript")
                route = json.loads(ctx["route_json"])
                self.assertEqual(route["channels"], ["github"])
                self.assertEqual(route["query"], "jumi harness")

                off = bridge.reach_set_enabled(False)
                self.assertTrue(off["ok"])
                self.assertEqual(off["reach_enabled"], "false")
                self.assertEqual(bridge.reach_status()["reach_enabled"], "false")
                blocked = bridge.reach_search("jumi")
                self.assertEqual(blocked["status"], "blocked")
                self.assertEqual(blocked["reason"], "reach_disabled_by_user")
                self.assertEqual(bridge.coworker_reach("jumi")["tool_names"], "")
                bridge.reach_set_enabled(True)
                self.assertEqual(bridge.reach_status()["reach_enabled"], "true")
                empty = bridge.reach_search("")
                self.assertEqual(empty["status"], "blocked")
                self.assertEqual(empty["reason"], "empty_query")
                missing = bridge.reach_read("", "")
                self.assertEqual(missing["status"], "blocked")
                self.assertEqual(missing["reason"], "empty_target")
                no_url = bridge.reach_transcript("")
                self.assertEqual(no_url["status"], "blocked")
                self.assertEqual(no_url["reason"], "empty_url")
            finally:
                bridge._HUB_ROOT = old_root
                reach_mod._DEFAULT_REACH.clear()
                reach_mod._DEFAULT_REACH.update(old_reach)

    def test_default_reach_singleton_is_default_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = get_default_reach(tmp)
            self.assertTrue(svc.enabled)
            self.assertIs(svc, get_default_reach(tmp))
            self.assertTrue((Path(tmp).exists()))
            reach_mod._DEFAULT_REACH.pop(str(Path(tmp).resolve()), None)

    def test_unwritable_root_never_breaks_bridge_reach(self) -> None:
        from unittest import mock

        old_root = bridge._HUB_ROOT
        old_fallback = bridge._REACH_FALLBACK
        old_reach = dict(reach_mod._DEFAULT_REACH)
        reach_mod._DEFAULT_REACH.clear()
        bridge._REACH_FALLBACK = None
        bridge._HUB_ROOT = "/nonexistent-reach-root-xyz"
        try:
            with mock.patch.object(reach_mod, "EgressLedger",
                                   side_effect=PermissionError("read-only")):
                service = reach_mod.get_default_reach("/nonexistent-reach-root-xyz")
                self.assertTrue(service.enabled)
                self.assertIsNone(service._ledger)
                # the bridge accessor falls back to RAM-only Reach, never raises
                with mock.patch.object(reach_mod, "get_default_reach",
                                       side_effect=PermissionError("bad root")):
                    fallback = bridge._reach_service()
                    self.assertTrue(fallback.enabled)
                    status = bridge.reach_status()
                    self.assertTrue(status["ok"])
                    self.assertEqual(status["reach_enabled"], "true")
        finally:
            bridge._HUB_ROOT = old_root
            bridge._REACH_FALLBACK = old_fallback
            reach_mod._DEFAULT_REACH.clear()
            reach_mod._DEFAULT_REACH.update(old_reach)

    def test_kotlin_strings_and_docs_contracts(self) -> None:
        def read(rel: str) -> str:
            return (ANDROID / rel).read_text(encoding="utf-8")

        prefs = read("app/src/main/java/dev/jumi/voice/JumiPrefs.kt")
        self.assertIn("var reachEnabled: Boolean", prefs)
        self.assertIn("getBoolean(KEY_REACH_ENABLED, true)", prefs)
        reachkt = read("app/src/main/java/dev/jumi/voice/JumiReach.kt")
        self.assertIn("const val DEFAULT_ENABLED = true", reachkt)
        self.assertIn("transport.reachSetEnabled(enabled)", reachkt)
        main = read("app/src/main/java/dev/jumi/voice/MainActivity.kt")
        self.assertIn("reachToggleButton", main)
        self.assertIn("updateReachToggleLabel", main)
        self.assertIn("JumiReach.setEnabled", main)
        transport = read("app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt")
        for method in ("reachStatus", "reachSetEnabled", "coworkerReach"):
            self.assertIn("fun " + method + "(", transport)
        strings = read("app/src/main/res/values/strings.xml")
        self.assertIn("Reach: %1$s", strings)
        self.assertIn(">On<", strings)
        self.assertIn(">Off<", strings)
        self.assertIn("reach_toggle_desc", strings)

        policy = read("app/src/main/python/jumi_runtime/policy.py")
        for tool_name in COWORKER_TOOL_NAMES:
            self.assertIn('ToolPolicy("%s", ALLOW, ROUTINE' % tool_name, policy)

        docs = (REPO_ROOT / "docs/JUMI_REACH.md").read_text(encoding="utf-8")
        for cid in CHANNEL_ORDER:
            self.assertIn(cid, docs)
        self.assertIn(REACH_UPSTREAM_COMMIT, docs)
        self.assertIn("Jumi Reach", docs)
        for label in ("web", "github", "youtube", "bilibili", "v2ex", "twitter",
                      "reddit", "linkedin", "xiaohongshu", "xueqiu", "boss_zhipin",
                      "xiaoyuzhou", "facebook", "instagram"):
            self.assertIn(label, docs)

        notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("Agent-Reach", notices)
        self.assertIn(REACH_UPSTREAM_COMMIT, notices)
        self.assertIn("MIT", notices)


if __name__ == "__main__":
    unittest.main()
