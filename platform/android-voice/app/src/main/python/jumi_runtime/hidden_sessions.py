"""Per-agent hidden display sessions for Coworker's parallel lanes.

Owner order (30 Dec 2026): 3-4 Coworker agents work at the same time on
hidden screens, each with its own display session, queue and state, with
no cross-agent leakage and no silent fallback to another agent's display
or to the main display labelled as hidden.

This module is the Python side of the seated Kotlin hidden-display host
(``JumiPhoneSessions`` / ``AgentDisplay`` / ``JumiAgentQueue``, up to
``MAX_HIDDEN_DISPLAYS`` = 4 virtual displays). It is Jumi-original stdlib
code: nothing is copied from any upstream project, and no dependency is
added.

What a session owns
-------------------

  * exactly one hidden display id from the bounded pool ``1..4``;
  * its own FIFO turnstile, so ops for the same agent never overlap while
    ops for different agents run concurrently;
  * its own metadata-only tape (``agent_id``, op, ok, reason, display id)
    capped at ``TAPE_CAPACITY`` entries; another agent's tape can never
    contain this agent's entries.

Fail closed
-----------

A session is only created when a host provider (the Kotlin bridge object
in the app, a test double in tests) confirms a display was really created
for that agent id. Without a provider, when the pool is exhausted, when
the provider refuses, or when a provider hands out a display id that
already belongs to another live agent, ``acquire`` returns
``hidden_display_unavailable`` / ``hidden_display_limit_reached`` /
``hidden_display_conflict`` and no session exists. There is no fallback
path: callers must treat a refused acquire as "this agent does not run".
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable

#: Matches JumiPhoneCommandLimits.MAX_HIDDEN_DISPLAYS (1..4 displays).
MAX_HIDDEN_DISPLAYS = 4
TAPE_CAPACITY = 64
MAX_AGENT_ID_CHARS = 96

REASON_OK = "ok"
REASON_UNAVAILABLE = "hidden_display_unavailable"
REASON_LIMIT = "hidden_display_limit_reached"
REASON_CONFLICT = "hidden_display_conflict"
REASON_BAD_AGENT = "missing_agent_id"
REASON_CLOSED = "hidden_display_closed"

_CLOSED_REASONS = frozenset({REASON_UNAVAILABLE, REASON_LIMIT, REASON_CONFLICT,
                             REASON_BAD_AGENT, REASON_CLOSED})


def _clean_agent(agent_id: Any) -> str:
    text = str(agent_id or "").strip()
    if not text or len(text) > MAX_AGENT_ID_CHARS or "\n" in text:
        return ""
    return text


class HiddenDisplaySession:
    """One agent's own hidden display session: display id, FIFO turn, tape."""

    def __init__(
        self,
        session_id: str,
        agent_id: str,
        display_id: int,
        *,
        tape_capacity: int = TAPE_CAPACITY,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.session_id = str(session_id)
        self.agent_id = str(agent_id)
        self.session_tag = str(agent_id)
        self.display_id = int(display_id)
        self._clock = clock or time.monotonic
        self._turnstile = threading.Condition()
        self._tickets: deque[object] = deque()
        self._active_thread: int | None = None
        self._tape: deque[dict[str, Any]] = deque(maxlen=max(1, int(tape_capacity)))
        self._tape_lock = threading.Lock()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def queue_depth(self) -> int:
        with self._turnstile:
            return len(self._tickets) + int(self._active_thread is not None)

    def run(self, op: str, fn: Callable[[], Any]) -> Any:
        """Run one op inside this session's own FIFO turn (per-agent serial)."""
        ticket = object()
        thread_id = threading.get_ident()
        with self._turnstile:
            if self._closed:
                raise RuntimeError(REASON_CLOSED)
            if self._active_thread == thread_id:
                raise RuntimeError("hidden_session_reentrant")
            self._tickets.append(ticket)
            try:
                self._turnstile.wait_for(
                    lambda: self._closed or (
                        self._active_thread is None and self._tickets[0] is ticket
                    )
                )
                if self._closed:
                    raise RuntimeError(REASON_CLOSED)
                self._tickets.popleft()
                self._active_thread = thread_id
            finally:
                if ticket in self._tickets:
                    self._tickets.remove(ticket)
                self._turnstile.notify_all()
        try:
            return fn()
        finally:
            with self._turnstile:
                self._active_thread = None
                self._turnstile.notify_all()

    def record(self, op: Any, ok: Any, reason: Any) -> None:
        """Metadata-only tape row; never content, always this agent's id."""
        entry = {
            "agent_id": self.agent_id,
            "session_tag": self.session_tag,
            "display_id": self.display_id,
            "op": str(op or "")[:48],
            "ok": bool(ok),
            "reason": str(reason or "")[:64],
            "at": float(self._clock()),
        }
        with self._tape_lock:
            self._tape.append(entry)

    def tape_snapshot(self) -> list[dict[str, Any]]:
        with self._tape_lock:
            return [dict(row) for row in self._tape]

    def info(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_tag": self.session_tag,
            "agent_id": self.agent_id,
            "display_id": self.display_id,
            "closed": self._closed,
        }

    def _close(self) -> bool:
        """Reject new work and wake waiters. A running op cannot close itself."""
        with self._turnstile:
            if self._active_thread == threading.get_ident():
                return False
            self._closed = True
            self._turnstile.notify_all()
            return True

    def _wait_idle(self) -> None:
        with self._turnstile:
            self._turnstile.wait_for(lambda: self._active_thread is None)


class HiddenDisplayHost:
    """Bounded pool of per-agent hidden display sessions, fail closed.

    ``provider`` is the host adapter: a callable ``(agent_id) -> dict``
    returning ``{"ok": True, "display_id": <int>, "session_tag": <str>}``
    when a hidden display was really created for that agent id, or
    ``{"ok": False, "reason": <token>}``. ``None`` means no hidden
    display host is attached and every acquire fails closed.
    """

    def __init__(
        self,
        provider: Callable[[str], Any] | None = None,
        *,
        max_displays: int = MAX_HIDDEN_DISPLAYS,
        clock: Callable[[], float] | None = None,
        release_provider: Callable[[str], Any] | None = None,
    ) -> None:
        self._provider = provider
        self._release_provider = release_provider
        self._clock = clock or time.monotonic
        self._max = max(1, min(MAX_HIDDEN_DISPLAYS, int(max_displays)))
        self._lock = threading.RLock()
        self._sessions: dict[str, HiddenDisplaySession] = {}
        self._display_owner: dict[int, str] = {}
        self._releasing: set[str] = set()
        self._seq = 0

    @property
    def max_displays(self) -> int:
        return self._max

    @property
    def attached(self) -> bool:
        return self._provider is not None

    def acquire(self, agent_id: Any) -> dict[str, Any]:
        """Ensure [agent_id] owns one hidden display session (or fail)."""
        aid = _clean_agent(agent_id)
        if not aid:
            return {"ok": False, "reason": REASON_BAD_AGENT, "session": None}
        with self._lock:
            if aid in self._releasing:
                return {"ok": False, "reason": "hidden_display_releasing", "session": None}
            existing = self._sessions.get(aid)
            if existing is not None and not existing.closed:
                return {"ok": True, "reason": REASON_OK, "session": existing}
            if self._provider is None:
                return {"ok": False, "reason": REASON_UNAVAILABLE, "session": None}
            if len(self._sessions) >= self._max:
                return {"ok": False, "reason": REASON_LIMIT, "session": None}
            try:
                reply = self._provider(aid)
            except Exception:  # noqa: BLE001 - provider fault fails closed
                return {"ok": False, "reason": REASON_UNAVAILABLE, "session": None}
            if not isinstance(reply, dict) or not reply.get("ok"):
                reason = str((reply or {}).get("reason") or "") if isinstance(reply, dict) else ""
                return {
                    "ok": False,
                    "reason": reason[:64] if reason else REASON_UNAVAILABLE,
                    "session": None,
                }
            try:
                display_id = int(reply.get("display_id"))
            except (TypeError, ValueError):
                return {"ok": False, "reason": REASON_UNAVAILABLE, "session": None}
            # Fail closed: display id 0 (or negative) is the MAIN display.
            # Hidden work must never be relabelled onto the main display.
            if display_id <= 0:
                return {"ok": False, "reason": REASON_CONFLICT, "session": None}
            if str(reply.get("session_tag") or aid) != aid:
                # A provider answer for another agent is never accepted.
                return {"ok": False, "reason": REASON_CONFLICT, "session": None}
            owner = self._display_owner.get(display_id)
            if owner is not None and owner != aid:
                return {"ok": False, "reason": REASON_CONFLICT, "session": None}
            if display_id not in self._display_owner and len(self._display_owner) >= self._max:
                return {"ok": False, "reason": REASON_LIMIT, "session": None}
            self._seq += 1
            session = HiddenDisplaySession(
                session_id="hds-%d" % self._seq,
                agent_id=aid,
                display_id=display_id,
                clock=self._clock,
            )
            self._sessions[aid] = session
            self._display_owner[display_id] = aid
            return {"ok": True, "reason": REASON_OK, "session": session}

    def release(self, agent_id: Any) -> dict[str, Any]:
        aid = _clean_agent(agent_id)
        with self._lock:
            session = self._sessions.get(aid)
            if session is None:
                return {"ok": False, "reason": "session_not_found"}
            if not session._close():
                return {"ok": False, "reason": "hidden_session_busy"}
            self._sessions.pop(aid)
            self._releasing.add(aid)
        # Do not hold the host lock while an in-flight operation finishes.
        # Retain display ownership until the provider has released it.
        try:
            session._wait_idle()
            if self._release_provider is not None:
                self._release_provider(aid)
        except Exception:  # noqa: BLE001 - provider close is best effort
            pass
        finally:
            with self._lock:
                self._display_owner.pop(session.display_id, None)
                self._releasing.discard(aid)
        return {"ok": True, "reason": REASON_OK, "display_id": session.display_id}

    def release_all(self) -> None:
        with self._lock:
            agents = list(self._sessions.keys())
        for aid in agents:
            self.release(aid)

    def session_for(self, agent_id: Any) -> HiddenDisplaySession | None:
        aid = _clean_agent(agent_id)
        with self._lock:
            session = self._sessions.get(aid)
        return session if (session is not None and not session.closed) else None

    def gate(self, agent_id: Any) -> tuple[bool, str]:
        """Fail-closed guard: this agent still owns a live display session."""
        session = self.session_for(agent_id)
        if session is None:
            return False, REASON_UNAVAILABLE
        if session.closed:
            return False, REASON_CLOSED
        return True, REASON_OK

    def active_displays(self) -> dict[str, int]:
        with self._lock:
            return {
                aid: session.display_id
                for aid, session in self._sessions.items()
                if not session.closed
            }

    def snapshot(self) -> dict[str, Any]:
        active = self.active_displays()
        pairs = ";".join(f"{aid}={display}" for aid, display in sorted(active.items()))
        return {
            "attached": self._provider is not None,
            "max_displays": self._max,
            "active_count": len(active),
            "active_pairs": pairs,
        }


def is_hidden_reason(reason: Any) -> bool:
    return str(reason or "") in _CLOSED_REASONS
