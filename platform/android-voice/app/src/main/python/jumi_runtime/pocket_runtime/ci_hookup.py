"""User-repository CI hookup: trigger/status/log/cancel from inside Jumi.

Gradle/Android/Node builds do NOT run on the phone. For a user repository
with a GitHub Actions workflow, Jumi triggers the workflow, watches its
status, reads bounded secret-scrubbed logs, cancels it on request and shows
artifact summaries (name/size/link only - an APK is NEVER auto-downloaded or
auto-installed).

Honest bounds:
  * the GitHub token is supplied transiently by a custody ``token_provider``
    per call; it is never stored in settings/state, never returned and never
    logged (all strings pass `secretfree.scrub_text`, and the literal token is
    stripped from any reply);
  * the repository is pinned (`allowed_repo`) and every request path must stay
    under ``/repos/<allowed_repo>/`` on ``api.github.com``;
  * missing token / missing workflow (404) / permission denied (401/403) are
    reported as honest states - a run is ``success`` ONLY when the API says
    ``status == completed`` and ``conclusion == success``;
  * polling uses bounded exponential backoff and the persisted watch state
    resumes after an app restart (``resume()``) - reusing the existing
    background-resume + completion-notification pattern;
  * logs are capped and scrubbed before they leave this module;
  * artifacts are summaries/links only: ``auto_install`` is always false.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ..tools import validate_https_url
from .secretfree import scrub_obj, scrub_text

STATE_VERSION = 1
API_HOST = "api.github.com"
MAX_LOG_CHARS = 16_000
MAX_INPUT_KEYS = 10
MAX_ERROR_CHARS = 200
POLL_BASE_SECONDS = 30.0
POLL_MAX_SECONDS = 600.0

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}$")
_WORKFLOW_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}\.ya?ml$")
_REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
_RUN_ID_RE = re.compile(r"^[0-9]{1,20}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, "redirect_refused", headers, fp)


def _default_http_transport(
    method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None
) -> dict[str, Any]:
    """Direct GitHub HTTPS call with redirects refused; fails closed."""
    validate_https_url(url)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=15) as response:
            raw = response.read(256 * 1024)
            text = raw.decode("utf-8", errors="replace")
            parsed = None
            try:
                parsed = json.loads(text) if text else None
            except ValueError:
                parsed = None
            return {"status": int(response.status), "json": parsed, "text": text}
    except urllib.error.HTTPError as exc:
        return {"status": int(exc.code), "json": None, "text": ""}
    except Exception as exc:  # noqa: BLE001 - transport faults are reported honestly
        return {"status": 0, "json": None, "text": "", "error": type(exc).__name__}


def _strip_token(text: str, token: str) -> str:
    if token and isinstance(text, str):
        text = text.replace(token, "[REDACTED]")
    return scrub_text(text, max_chars=MAX_LOG_CHARS)


class GitHubActionsClient:
    """Small pinned client over the GitHub Actions REST API."""

    def __init__(
        self,
        *,
        allowed_repo: str,
        token_provider: Callable[[], str] | None = None,
        transport: Callable[[str, str, dict[str, str], dict[str, Any] | None], dict[str, Any]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._repo = str(allowed_repo or "").strip()
        self._token_provider = token_provider
        self._transport = transport if callable(transport) else _default_http_transport
        self._clock = clock or time.time
        if not _REPO_RE.match(self._repo):
            raise ValueError("invalid_repo_pin")

    # -- internals -----------------------------------------------------------

    def _token(self) -> str:
        if not callable(self._token_provider):
            return ""
        try:
            token = self._token_provider()
        except Exception:  # noqa: BLE001 - custody faults fail closed
            return ""
        return token.strip() if isinstance(token, str) else ""

    def _request(
        self, method: str, path: str, *, body: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], str]:
        token = self._token()
        if not token:
            return {"status": 0, "json": None, "text": "", "error": "token_missing"}, ""
        prefix = "/repos/" + self._repo + "/"
        if not path.startswith(prefix) or ".." in path:
            return {"status": 0, "json": None, "text": "", "error": "repo_pin_mismatch"}, ""
        url = "https://" + API_HOST + path
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            reply = self._transport(method, url, headers, body)
        except Exception as exc:  # noqa: BLE001
            return {"status": 0, "json": None, "text": "", "error": type(exc).__name__}, token
        if not isinstance(reply, dict):
            return {"status": 0, "json": None, "text": "", "error": "transport_bad_reply"}, token
        # Never let the token leave this module, even if a mock echoed headers.
        clean = dict(reply)
        if isinstance(clean.get("text"), str):
            clean["text"] = _strip_token(clean["text"], token)
            if "error" not in clean:
                clean.pop("error", None)
        return clean, token

    @staticmethod
    def _error_reason(reply: dict[str, Any]) -> str:
        err = str(reply.get("error") or "")
        if err:
            return err
        status = int(reply.get("status") or 0)
        if status in (401, 403):
            return "permission_denied"
        if status == 404:
            return "not_found"
        if status == 422:
            return "invalid_request"
        if status >= 500:
            return "ci_unavailable"
        return "ci_failed"

    def _latest_run_id(self, workflow: str, ref: str) -> str:
        reply, _ = self._request(
            "GET",
            "/repos/%s/actions/workflows/%s/runs?branch=%s&per_page=1"
            % (self._repo, workflow, urllib.parse.quote(ref, safe="")),
        )
        if int(reply.get("status") or 0) != 200:
            return ""
        body = reply.get("json") if isinstance(reply.get("json"), dict) else {}
        runs = body.get("workflow_runs") if isinstance(body.get("workflow_runs"), list) else []
        if runs and isinstance(runs[0], dict):
            run_id = str(runs[0].get("id") or "")
            return run_id if _RUN_ID_RE.match(run_id) else ""
        return ""

    # -- public API ----------------------------------------------------------

    def trigger(self, workflow: str, ref: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(workflow, str) or not _WORKFLOW_RE.match(workflow):
            return {"ok": False, "status": "invalid_workflow", "reason": "invalid_workflow_name"}
        if not isinstance(ref, str) or not _REF_RE.match(ref) or ".." in ref:
            return {"ok": False, "status": "invalid_ref", "reason": "invalid_ref"}
        clean_inputs: dict[str, str] = {}
        for key, value in list((inputs or {}).items())[:MAX_INPUT_KEYS]:
            if not isinstance(key, str) or not re.match(r"^[A-Za-z0-9_]{1,40}$", key):
                continue
            clean = scrub_text(str(value), max_chars=200)
            clean_inputs[key] = clean
        reply, token = self._request(
            "POST",
            "/repos/%s/actions/workflows/%s/dispatches" % (self._repo, workflow),
            body={"ref": ref, "inputs": clean_inputs},
        )
        status = int(reply.get("status") or 0)
        if status == 404:
            return {"ok": False, "status": "workflow_missing", "reason": "workflow_not_found"}
        if status in (401, 403):
            return {"ok": False, "status": "permission_denied", "reason": "permission_denied"}
        if status not in (200, 201, 204):
            reason = self._error_reason(reply)
            return {"ok": False, "status": "trigger_failed", "reason": reason}
        run_id = self._latest_run_id(workflow, ref)
        return {
            "ok": True,
            "status": "triggered",
            "reason": "ok",
            "repo": self._repo,
            "workflow": workflow,
            "ref": ref,
            "run_id": run_id,
            "inputs_redacted": True,
            "token_included": False,
        }

    def status(self, run_id: Any) -> dict[str, Any]:
        rid = str(run_id or "")
        if not _RUN_ID_RE.match(rid):
            return {"ok": False, "status": "invalid_run", "reason": "invalid_run_id",
                    "state": "unknown"}
        reply, _ = self._request("GET", "/repos/%s/actions/runs/%s" % (self._repo, rid))
        http = int(reply.get("status") or 0)
        if http in (401, 403):
            return {"ok": False, "status": "permission_denied", "reason": "permission_denied",
                    "state": "unknown", "run_id": rid}
        if http == 404:
            return {"ok": False, "status": "run_missing", "reason": "run_not_found",
                    "state": "unknown", "run_id": rid}
        if http != 200:
            return {"ok": False, "status": "status_failed", "reason": self._error_reason(reply),
                    "state": "unknown", "run_id": rid}
        body = reply.get("json") if isinstance(reply.get("json"), dict) else {}
        api_status = str(body.get("status") or "").strip().lower()
        conclusion = str(body.get("conclusion") or "").strip().lower()
        if api_status != "completed":
            state = "pending"
        elif conclusion == "success":
            state = "success"
        elif conclusion == "cancelled":
            state = "cancelled"
        elif conclusion in ("failure", "timed_out", "action_required", "startup_failure",
                            "stale", "neutral"):
            state = "failure"
        else:
            state = "pending"
        return {
            "ok": True,
            "status": state,
            "api_status": api_status,
            "conclusion": conclusion,
            "state": state,
            "run_id": rid,
            "html_url": scrub_text(str(body.get("html_url") or ""), max_chars=200),
            "never_green_without_api": True,
        }

    def logs(self, run_id: Any) -> dict[str, Any]:
        rid = str(run_id or "")
        if not _RUN_ID_RE.match(rid):
            return {"ok": False, "reason": "invalid_run_id", "text": "", "truncated": False}
        reply, _ = self._request("GET", "/repos/%s/actions/runs/%s/logs" % (self._repo, rid))
        http = int(reply.get("status") or 0)
        if http == 404:
            return {"ok": False, "reason": "logs_not_found", "text": "", "truncated": False}
        if http not in (200, 302):
            return {"ok": False, "reason": self._error_reason(reply), "text": "",
                    "truncated": False}
        raw = reply.get("text") if isinstance(reply.get("text"), str) else ""
        if not raw and isinstance(reply.get("json"), dict):
            raw = str(reply["json"].get("text") or "")
        clean = scrub_text(raw, max_chars=MAX_LOG_CHARS)
        return {
            "ok": True,
            "reason": "ok",
            "run_id": rid,
            "text": clean,
            "truncated": len(raw) > MAX_LOG_CHARS,
            "scrubbed": True,
        }

    def cancel(self, run_id: Any) -> dict[str, Any]:
        rid = str(run_id or "")
        if not _RUN_ID_RE.match(rid):
            return {"ok": False, "status": "invalid_run", "reason": "invalid_run_id"}
        reply, _ = self._request(
            "POST", "/repos/%s/actions/runs/%s/cancel" % (self._repo, rid)
        )
        http = int(reply.get("status") or 0)
        if http in (202, 200, 204):
            return {"ok": True, "status": "cancel_requested", "reason": "ok", "run_id": rid}
        if http == 409:
            return {"ok": False, "status": "already_finished", "reason": "run_already_finished"}
        if http in (401, 403):
            return {"ok": False, "status": "permission_denied", "reason": "permission_denied"}
        return {"ok": False, "status": "cancel_failed", "reason": self._error_reason(reply)}

    def artifacts(self, run_id: Any) -> dict[str, Any]:
        """Artifact summaries/links only - never downloads or auto-installs."""
        rid = str(run_id or "")
        if not _RUN_ID_RE.match(rid):
            return {"ok": False, "reason": "invalid_run_id", "artifacts": [],
                    "auto_install": False}
        reply, _ = self._request(
            "GET", "/repos/%s/actions/runs/%s/artifacts" % (self._repo, rid)
        )
        http = int(reply.get("status") or 0)
        if http != 200:
            return {"ok": False, "reason": self._error_reason(reply), "artifacts": [],
                    "auto_install": False}
        body = reply.get("json") if isinstance(reply.get("json"), dict) else {}
        rows = body.get("artifacts") if isinstance(body.get("artifacts"), list) else []
        out = []
        for row in rows[:20]:
            if not isinstance(row, dict):
                continue
            out.append({
                "id": str(row.get("id") or ""),
                "name": scrub_text(str(row.get("name") or ""), max_chars=80),
                "size_bytes": int(row.get("size_in_bytes") or 0),
                "expired": bool(row.get("expired")),
                "link": scrub_text(str(row.get("html_url") or ""), max_chars=200),
            })
        return {
            "ok": True,
            "reason": "ok",
            "run_id": rid,
            "artifacts": out,
            "summary_only": True,
            "auto_install": False,
            "download_started": False,
        }


class CiWatchService:
    """Persisted CI watch list with backoff polling, resume and notifications."""

    def __init__(
        self,
        state_path: Any,
        client: GitHubActionsClient,
        *,
        clock: Callable[[], float] | None = None,
        poll_base_s: float = POLL_BASE_SECONDS,
        poll_max_s: float = POLL_MAX_SECONDS,
        notify: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self._path = Path(str(state_path))
        self._client = client
        self._clock = clock or time.time
        self._base = float(poll_base_s)
        self._cap = float(poll_max_s)
        self._notify = notify

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"version": STATE_VERSION, "watches": {}}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
                return {"version": STATE_VERSION, "watches": {}}
            if not isinstance(data.get("watches"), dict):
                data["watches"] = {}
            return data
        except Exception:  # noqa: BLE001
            return {"version": STATE_VERSION, "watches": {}}

    def _save(self, state: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(scrub_obj(state), sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._path)

    def start_watch(
        self, workflow: str, ref: str, inputs: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now = float(self._clock())
        result = self._client.trigger(workflow, ref, inputs)
        watch_id = "ci-" + format(int(now * 1000) % (1 << 40), "x")
        watch = {
            "watch_id": watch_id,
            "workflow": workflow,
            "ref": ref,
            "run_id": str(result.get("run_id") or ""),
            "state": "triggered" if result.get("ok") else "blocked",
            "reason": str(result.get("reason") or ""),
            "status_word": str(result.get("status") or ""),
            "attempts": 0,
            "next_poll_at": 0.0,
            "created_ts": now,
            "updated_ts": now,
            "notified": False,
            "auto_install": False,
        }
        state = self._load()
        state["watches"][watch_id] = watch
        self._save(state)
        return {"ok": bool(result.get("ok")), "watch_id": watch_id,
                "status": watch["state"], "reason": watch["reason"],
                "run_id": watch["run_id"], "trigger": scrub_obj(result)}

    def poll(self, watch_id: str, now: float | None = None) -> dict[str, Any]:
        now_ts = float(self._clock() if now is None else now)
        state = self._load()
        watch = state["watches"].get(str(watch_id))
        if not isinstance(watch, dict):
            return {"ok": False, "reason": "watch_not_found", "polled": False}
        if watch.get("state") in ("success", "failure", "cancelled"):
            return {"ok": True, "polled": False, "state": watch["state"],
                    "reason": "terminal", "next_poll_in": 0}
        if not watch.get("run_id"):
            watch["attempts"] = int(watch.get("attempts") or 0) + 1
            delay = min(self._base * (2 ** (watch["attempts"] - 1)), self._cap)
            watch["next_poll_at"] = now_ts + delay
            watch["updated_ts"] = now_ts
            self._save(state)
            return {"ok": True, "polled": False, "state": watch.get("state"),
                    "reason": "run_id_pending", "next_poll_in": int(math.ceil(delay))}
        next_poll = float(watch.get("next_poll_at") or 0.0)
        if now_ts < next_poll:
            return {"ok": True, "polled": False, "state": watch.get("state"),
                    "reason": "backoff",
                    "next_poll_in": int(math.ceil(next_poll - now_ts))}
        reply = self._client.status(watch["run_id"])
        watch["updated_ts"] = now_ts
        watch["last_api_status"] = str(reply.get("api_status") or "")
        if not reply.get("ok"):
            watch["reason"] = str(reply.get("reason") or "status_failed")
            watch["attempts"] = int(watch.get("attempts") or 0) + 1
            delay = min(self._base * (2 ** (watch["attempts"] - 1)), self._cap)
            watch["next_poll_at"] = now_ts + delay
            self._save(state)
            return {"ok": False, "polled": True, "state": watch.get("state"),
                    "reason": watch["reason"], "next_poll_in": int(math.ceil(delay))}
        new_state = str(reply.get("state") or "pending")
        watch["state"] = new_state
        watch["reason"] = "ok" if new_state != "pending" else "pending"
        if new_state == "pending":
            watch["attempts"] = int(watch.get("attempts") or 0) + 1
            delay = min(self._base * (2 ** (watch["attempts"] - 1)), self._cap)
            watch["next_poll_at"] = now_ts + delay
            self._save(state)
            return {"ok": True, "polled": True, "state": "pending", "reason": "pending",
                    "next_poll_in": int(math.ceil(delay))}
        watch["next_poll_at"] = 0.0
        notification = None
        if new_state in ("success", "failure") and not watch.get("notified"):
            watch["notified"] = True
            title = "Jumi CI"
            body = ("User-repo CI finished — success." if new_state == "success"
                    else "User-repo CI finished — failure.")
            notification = {
                "notification_id": "ci-" + str(watch.get("run_id") or watch_id)[-12:],
                "watch_id": str(watch_id),
                "run_id": str(watch.get("run_id") or ""),
                "title": title,
                "body": body,
                "status": "pending",
                "created_ts": now_ts,
                "auto_install": False,
            }
            watch["notification"] = notification
            if callable(self._notify):
                try:
                    self._notify(notification)
                except Exception:  # noqa: BLE001 - notification fault never fakes status
                    pass
        self._save(state)
        return {"ok": True, "polled": True, "state": new_state, "reason": "ok",
                "conclusion": str(reply.get("conclusion") or ""),
                "next_poll_in": 0, "notification": notification}

    def resume(self, now: float | None = None) -> dict[str, Any]:
        """Resume due watches after an app restart (background-resume reuse)."""
        state = self._load()
        polled: list[dict[str, Any]] = []
        for watch_id in sorted(state["watches"]):
            result = self.poll(watch_id, now=now)
            if result.get("polled"):
                polled.append({"watch_id": watch_id, **result})
        return {"ok": True, "resumed": len(polled), "results": polled}

    def cancel(self, watch_id: str) -> dict[str, Any]:
        state = self._load()
        watch = state["watches"].get(str(watch_id))
        if not isinstance(watch, dict):
            return {"ok": False, "reason": "watch_not_found"}
        if not watch.get("run_id"):
            return {"ok": False, "reason": "run_id_missing"}
        reply = self._client.cancel(watch["run_id"])
        if reply.get("ok"):
            watch["state"] = "cancelled"
            watch["reason"] = "cancel_requested"
            watch["updated_ts"] = float(self._clock())
            self._save(state)
        return {**scrub_obj(reply), "watch_id": str(watch_id)}

    def logs(self, watch_id: str) -> dict[str, Any]:
        watch = self._load()["watches"].get(str(watch_id))
        if not isinstance(watch, dict) or not watch.get("run_id"):
            return {"ok": False, "reason": "watch_not_found", "text": "", "truncated": False}
        return self._client.logs(watch["run_id"])

    def artifacts(self, watch_id: str) -> dict[str, Any]:
        watch = self._load()["watches"].get(str(watch_id))
        if not isinstance(watch, dict) or not watch.get("run_id"):
            return {"ok": False, "reason": "watch_not_found", "artifacts": [],
                    "auto_install": False}
        return self._client.artifacts(watch["run_id"])

    def list_watches(self) -> list[dict[str, Any]]:
        state = self._load()
        return [dict(state["watches"][k]) for k in sorted(state["watches"])]
