"""Network OFF by default with a recorded egress ledger for Pocket Runtime.

Every outbound byte from a Pocket clone job or wrapped transport must pass
through :class:`EgressPolicy`.  There is no implicit access: a destination is
reachable only after an explicit, user-confirmed, scoped grant, and every
attempt -- allowed or denied -- lands in an append-only JSONL ledger with the
destination host, byte counts, purpose and time.  Credentials never enter the
ledger, and denied attempts are recorded with zero bytes so a silent attempt
to phone home is visible after the fact.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse


class EgressDenied(PermissionError):
    """Raised before any socket is opened when egress is not explicitly granted."""


@dataclass(frozen=True)
class EgressEntry:
    ts: float
    destination: str
    port: int
    purpose: str
    workspace_id: str
    bytes_out: int
    bytes_in: int
    allowed: bool
    reason: str
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


class EgressLedger:
    """Append-only JSONL ledger of every egress attempt (metadata only)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(
        self,
        *,
        destination: str,
        port: int,
        purpose: str,
        workspace_id: str,
        bytes_out: int,
        bytes_in: int,
        allowed: bool,
        reason: str,
        detail: str = "",
    ) -> EgressEntry:
        entry = EgressEntry(
            ts=time.time(),
            destination=str(destination)[:255],
            port=int(port),
            purpose=str(purpose)[:80],
            workspace_id=str(workspace_id)[:64],
            bytes_out=max(0, int(bytes_out)),
            bytes_in=max(0, int(bytes_in)),
            allowed=bool(allowed),
            reason=str(reason)[:120],
            detail=str(detail)[:240],
        )
        line = json.dumps(entry.as_dict(), sort_keys=True) + "\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        return entry

    def entries(self) -> list[EgressEntry]:
        if not self.path.exists():
            return []
        out: list[EgressEntry] = []
        with self._lock:
            with open(self.path, "r", encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        data = json.loads(raw)
                        out.append(EgressEntry(**data))
                    except (ValueError, TypeError):
                        continue
        return out

    def summary(self) -> dict[str, object]:
        entries = self.entries()
        allowed = [e for e in entries if e.allowed]
        denied = [e for e in entries if not e.allowed]
        by_dest: dict[str, int] = {}
        for e in allowed:
            by_dest[e.destination] = by_dest.get(e.destination, 0) + e.bytes_out + e.bytes_in
        return {
            "total_attempts": len(entries),
            "allowed_attempts": len(allowed),
            "denied_attempts": len(denied),
            "allowed_bytes_total": sum(e.bytes_out + e.bytes_in for e in allowed),
            "by_destination_bytes": by_dest,
        }


@dataclass(frozen=True)
class NetworkGrant:
    grant_id: str
    destination: str
    purpose: str
    workspace_id: str
    uses_remaining: int
    max_bytes: int
    expires_at: float
    issued_ts: float


class EgressPolicy:
    """Default-deny egress: only an explicit user-confirmed grant opens a host."""

    def __init__(self, ledger: EgressLedger) -> None:
        self.ledger = ledger
        self._grants: list[NetworkGrant] = []
        self._bytes_used: dict[str, int] = {}
        self._lock = threading.Lock()
        self._seq = 0

    @staticmethod
    def _parse(url: str) -> tuple[str, int]:
        parsed = urlparse(str(url))
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        return host, int(port)

    def grant(
        self,
        destination: str,
        *,
        purpose: str,
        user_confirmed: bool,
        workspace_id: str = "",
        uses: int = 1,
        max_bytes: int = 64 * 1024 * 1024,
        ttl_seconds: float = 300.0,
    ) -> NetworkGrant:
        host, _port = self._parse(destination if "://" in destination else f"https://{destination}")
        if not host:
            raise EgressDenied("egress_destination_invalid")
        if not user_confirmed:
            raise EgressDenied("egress_requires_explicit_user_permission")
        with self._lock:
            self._seq += 1
            grant = NetworkGrant(
                grant_id=f"egress_{self._seq}",
                destination=host,
                purpose=str(purpose)[:80],
                workspace_id=str(workspace_id)[:64],
                uses_remaining=max(1, int(uses)),
                max_bytes=max(0, int(max_bytes)),
                expires_at=time.time() + max(1.0, float(ttl_seconds)),
                issued_ts=time.time(),
            )
            self._grants.append(grant)
            return grant

    def authorize(self, url: str, *, purpose: str, workspace_id: str = "", detail: str = "") -> NetworkGrant:
        host, port = self._parse(url)
        now = time.time()
        with self._lock:
            for grant in reversed(self._grants):
                if (
                    grant.destination == host
                    and grant.purpose == str(purpose)[:80]
                    and grant.uses_remaining > 0
                    and grant.expires_at > now
                    and grant.max_bytes >= self._bytes_used.get(grant.grant_id, 0)
                    and (grant.workspace_id == str(workspace_id)[:64] or not workspace_id)
                ):
                    grant_ok = grant
                    break
            else:
                grant_ok = None
            if grant_ok is None:
                self.ledger.record(
                    destination=host,
                    port=port,
                    purpose=purpose,
                    workspace_id=workspace_id,
                    bytes_out=0,
                    bytes_in=0,
                    allowed=False,
                    reason="network_off_by_default",
                    detail=detail,
                )
                raise EgressDenied("network_off_by_default")
        return grant_ok

    def record_transfer(
        self,
        grant: NetworkGrant,
        *,
        url: str,
        purpose: str,
        workspace_id: str,
        bytes_out: int,
        bytes_in: int,
        detail: str = "",
    ) -> EgressEntry:
        host, port = self._parse(url)
        with self._lock:
            used = self._bytes_used.get(grant.grant_id, 0) + max(0, int(bytes_out)) + max(0, int(bytes_in))
            self._bytes_used[grant.grant_id] = used
            remaining_index = self._grants.index(grant)
            updated = NetworkGrant(
                grant_id=grant.grant_id,
                destination=grant.destination,
                purpose=grant.purpose,
                workspace_id=grant.workspace_id,
                uses_remaining=max(0, grant.uses_remaining - 1),
                max_bytes=grant.max_bytes,
                expires_at=grant.expires_at,
                issued_ts=grant.issued_ts,
            )
            self._grants[remaining_index] = updated
        return self.ledger.record(
            destination=host,
            port=port,
            purpose=purpose,
            workspace_id=workspace_id,
            bytes_out=bytes_out,
            bytes_in=bytes_in,
            allowed=True,
            reason="granted",
            detail=detail,
        )


def grant_hosts(
    policy: EgressPolicy,
    url: str,
    *,
    purpose: str,
    user_confirmed: bool,
    workspace_id: str,
    uses: int = 4,
) -> list[NetworkGrant]:
    """Grant one clone job its fixed destination set: host + codeload.github.com."""
    host = (urlparse(url).hostname or "").lower()
    hosts = [host]
    if host == "github.com":
        hosts.append("codeload.github.com")
    return [
        policy.grant(
            h,
            purpose=purpose,
            user_confirmed=user_confirmed,
            workspace_id=workspace_id,
            uses=uses,
        )
        for h in hosts
    ]
