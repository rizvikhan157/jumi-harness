"""Pure-Python Git engine for Jumi Pocket Runtime (on-phone cloud-code core).

Approach follows JGit: implement the Git smart-HTTP protocol, packfile
parsing (including OFS/REF deltas), object store, refs, index, worktree
checkout, history, status and diff in-process, with no native ``git`` binary
and no shell execution.  That keeps it usable inside the Android app through
Chaquopy and keeps every path confined to the app-private workspace.

Everything here is fail-closed: a bad pack checksum, a thin pack without its
base, a corrupt object, an escaping tree entry or a partial clone raises
:class:`GitError` and the caller must discard the staging directory.

Security invariants:
- HTTPS + host allowlist on every request (via ``validate_https_target``).
- Optional egress policy gate; off by default when one is supplied.
- Credentials are opaque :class:`GitCredential` values: never logged, never
  written into the cloned repository's config or files.
- Tree entries that could escape the workspace (``.git``, ``..``, absolute
  names, symlinks/gitlinks on checkout) are rejected or skipped.
"""

from __future__ import annotations

import base64
import difflib
import fnmatch
import hashlib
import heapq
import json
import os
import re
import shutil
import struct
import tempfile
import time
import urllib.error
import uuid
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .transport import validate_https_target

GIT_ALLOWED_HOSTS = frozenset({"github.com", "codeload.github.com"})
_FLUSH = b"0000"
_ZERO_SHA = "0" * 40
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{4,40}$")
_TREE_MODES = frozenset({"40000", "100644", "100755", "120000", "160000"})
_BLOB_MODES = frozenset({"100644", "100755"})
_SKIPPED_CHECKOUT_MODES = frozenset({"120000", "160000"})
_DEFAULT_PACK_CAPS = {"max_objects": 200_000, "max_uncompressed_bytes": 256 * 1024 * 1024}


class GitError(RuntimeError):
    """Fail-closed engine error with a stable machine-readable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail

    def __str__(self) -> str:  # never leak more than the code/detail
        return f"{self.code}:{self.detail}" if self.detail else self.code


class CloneCancelled(GitError):
    def __init__(self) -> None:
        super().__init__("clone_cancelled")


@dataclass(frozen=True)
class GitCredential:
    """Opaque HTTPS basic-auth credential for a private repository.

    The token is excluded from repr/str, never serialized, and only turned
    into an Authorization header inside :class:`GitHttpClient`.
    """

    token: str = field(repr=False, compare=False)
    username: str = "x-access-token"

    def __post_init__(self) -> None:
        if not isinstance(self.token, str) or not self.token.strip():
            raise GitError("credential_empty")
        if "\n" in self.token or "\r" in self.token:
            raise GitError("credential_malformed")

    def authorization_header(self) -> str:
        raw = f"{self.username}:{self.token}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def redact(self, text: str) -> str:
        if not text or not self.token:
            return text
        return text.replace(self.token, "***")

    def __str__(self) -> str:  # pragma: no cover - trivial
        return "GitCredential(<redacted>)"

    def __repr__(self) -> str:
        return "GitCredential(token=<redacted>, username=%r)" % (self.username,)


# -- pkt-line codec --------------------------------------------------------


def pkt_line(payload: bytes) -> bytes:
    total = len(payload) + 4
    if total > 65520:
        raise GitError("pkt_too_large")
    return f"{total:04x}".encode("ascii") + payload


class PktReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def at_end(self) -> bool:
        return self.pos >= len(self.data)

    def next(self) -> bytes | None:
        if self.pos + 4 > len(self.data):
            raise GitError("truncated_pkt")
        header = self.data[self.pos : self.pos + 4]
        try:
            length = int(header.decode("ascii"), 16)
        except (UnicodeDecodeError, ValueError) as exc:
            raise GitError("malformed_pkt") from exc
        self.pos += 4
        if length == 0:
            return None
        if length < 4:
            raise GitError("malformed_pkt")
        end = self.pos + length - 4
        if end > len(self.data):
            raise GitError("truncated_pkt")
        payload = self.data[self.pos : end]
        self.pos = end
        return payload


@dataclass(frozen=True)
class AdvertisedRefs:
    refs: dict[str, str]
    head_sha: str | None
    head_symref: str | None
    capabilities: frozenset[str]
    shallow: tuple[str, ...] = ()


def parse_advertisement(body: bytes, service: str = "git-upload-pack") -> AdvertisedRefs:
    reader = PktReader(body)
    first = reader.next()
    if first is None or not first.startswith(f"# service={service}".encode("ascii")):
        raise GitError("not_git_smart_http")
    if reader.next() is not None:
        raise GitError("malformed_advertisement")

    refs: dict[str, str] = {}
    caps: frozenset[str] = frozenset()
    shallow: list[str] = []
    head_sha: str | None = None
    head_symref: str | None = None

    while not reader.at_end():
        line = reader.next()
        if line is None:
            break
        if line.startswith(b"ERR "):
            raise GitError("remote_error", line[4:].decode("utf-8", errors="replace")[:120])
        if line.startswith(b"shallow "):
            sha = line[8:].decode("ascii", errors="replace").strip()
            if _SHA_RE.fullmatch(sha):
                shallow.append(sha)
            continue
        if line.startswith(b"unshallow "):
            continue
        if not caps:
            payload, _, caps_raw = line.partition(b"\x00")
            caps = frozenset(caps_raw.decode("ascii", errors="replace").split())
        else:
            payload = line
        text = payload.rstrip(b"\n").decode("utf-8", errors="replace")
        if " " not in text:
            raise GitError("malformed_advertisement")
        sha, name = text.split(" ", 1)
        if not _SHA_RE.fullmatch(sha):
            raise GitError("malformed_advertisement")
        if name == "capabilities^{}":
            if sha != _ZERO_SHA:
                raise GitError("malformed_advertisement")
            continue
        if sha == _ZERO_SHA:
            continue
        if name == "HEAD":
            head_sha = sha
            continue
        refs[name] = sha

    for cap in caps:
        if cap.startswith("symref=HEAD:"):
            head_symref = cap[len("symref=HEAD:") :]
    return AdvertisedRefs(
        refs=refs,
        head_sha=head_sha,
        head_symref=head_symref,
        capabilities=caps,
        shallow=tuple(shallow),
    )


# -- HTTP client -----------------------------------------------------------


@dataclass(frozen=True)
class CloneSpec:
    url: str
    depth: int | None = None
    branch: str | None = None


@dataclass(frozen=True)
class FetchPlan:
    branch: str
    head_commit: str
    refs: dict[str, str]
    wants: tuple[str, ...]
    depth: int | None


def plan_clone(advertised: AdvertisedRefs, spec: CloneSpec) -> FetchPlan:
    if not advertised.refs:
        raise GitError("empty_repository")
    heads = {k[len("refs/heads/") :]: v for k, v in advertised.refs.items() if k.startswith("refs/heads/")}
    if not heads:
        raise GitError("no_branches")
    if spec.branch:
        branch = spec.branch
        if branch not in heads:
            raise GitError("branch_not_found")
    elif advertised.head_symref and advertised.head_symref.startswith("refs/heads/"):
        candidate = advertised.head_symref[len("refs/heads/") :]
        branch = candidate if candidate in heads else ""
    else:
        branch = ""
    if not branch:
        if advertised.head_sha:
            matches = sorted(name for name, sha in heads.items() if sha == advertised.head_sha)
            if matches:
                branch = matches[0]
        if not branch and "main" in heads:
            branch = "main"
        if not branch and len(heads) == 1:
            branch = next(iter(heads))
        if not branch:
            raise GitError("head_branch_unknown")
    head_commit = heads[branch]
    wants = sorted(
        {
            sha
            for name, sha in advertised.refs.items()
            if not name.endswith("^{}") and sha != _ZERO_SHA
        }
        | {head_commit}
    )
    depth = spec.depth
    if depth is not None:
        depth = int(depth)
        if depth < 1 or depth > 10_000:
            raise GitError("invalid_depth")
    return FetchPlan(
        branch=branch,
        head_commit=head_commit,
        refs=dict(advertised.refs),
        wants=tuple(wants),
        depth=depth,
    )


def build_fetch_request(plan: FetchPlan) -> bytes:
    caps = "side-band-64k ofs-delta agent=jumi-pocket-runtime/1.0"
    parts: list[bytes] = []
    for idx, sha in enumerate(plan.wants):
        if idx == 0:
            parts.append(pkt_line(f"want {sha} {caps}\n".encode("ascii")))
        else:
            parts.append(pkt_line(f"want {sha}\n".encode("ascii")))
    if plan.depth is not None:
        parts.append(pkt_line(f"deepen {plan.depth}\n".encode("ascii")))
    parts.append(_FLUSH)
    parts.append(pkt_line(b"done\n"))
    return b"".join(parts)


def parse_fetch_response(body: bytes) -> tuple[list[str], bytes]:
    """Return (shallow lines received, raw pack bytes)."""

    reader = PktReader(body)
    shallow: list[str] = []
    while not reader.at_end():
        line = reader.next()
        if line is None:
            continue
        if line.startswith(b"shallow "):
            sha = line[8:].decode("ascii", errors="replace").strip()
            if _SHA_RE.fullmatch(sha):
                shallow.append(sha)
            continue
        if line.startswith(b"unshallow "):
            continue
        if line.startswith(b"ERR "):
            raise GitError("remote_error", line[4:].decode("utf-8", errors="replace")[:120])
        if line.startswith(b"NAK"):
            rest = body[reader.pos :]
            if rest[:4] == b"PACK":
                return shallow, rest
            return shallow, _decode_sideband(rest)
        if line.startswith(b"ACK"):
            continue
        raise GitError("unexpected_upload_pack_response")
    raise GitError("missing_pack_data")


def _decode_sideband(rest: bytes) -> bytes:
    reader = PktReader(rest)
    chunks: list[bytes] = []
    while not reader.at_end():
        line = reader.next()
        if line is None:
            break
        if not line:
            raise GitError("malformed_sideband")
        band, payload = line[0], line[1:]
        if band == 1:
            chunks.append(payload)
        elif band == 2:
            continue
        elif band == 3:
            raise GitError("remote_error", payload.decode("utf-8", errors="replace")[:120])
        else:
            raise GitError("malformed_sideband")
    data = b"".join(chunks)
    if not data:
        raise GitError("missing_pack_data")
    return data


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


TransportFn = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


class GitHttpClient:
    """HTTPS smart-HTTP transport with host allowlist, egress gate and caps."""

    def __init__(
        self,
        *,
        egress: Any | None = None,
        transport: TransportFn | None = None,
        timeout: float = 20.0,
        max_download_bytes: int = 64 * 1024 * 1024,
        max_redirects: int = 3,
    ) -> None:
        self.egress = egress
        self._transport = transport
        self.timeout = float(timeout)
        self.max_download_bytes = int(max_download_bytes)
        self.max_redirects = int(max_redirects)

    def _raw_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        if self._transport is not None:
            return self._transport(method, url, headers, body)
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.max_download_bytes:
                        raise GitError("download_too_large")
                    chunks.append(chunk)
                return int(resp.status), resp_headers, b"".join(chunks)
        except urllib.error.HTTPError as exc:
            try:
                resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            except Exception:  # noqa: BLE001
                resp_headers = {}
            try:
                data = exc.read(self.max_download_bytes) or b""
            except Exception:  # noqa: BLE001
                data = b""
            return int(exc.code), resp_headers, data
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise GitError("network_unavailable", type(exc).__name__) from exc

    def request(
        self,
        method: str,
        url: str,
        *,
        purpose: str,
        workspace_id: str = "",
        credential: GitCredential | None = None,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        egress_detail: str = "",
    ) -> bytes:
        current = url
        carried_credential = credential
        for hop in range(self.max_redirects + 1):
            validate_https_target(current, allowed_hosts=GIT_ALLOWED_HOSTS)
            grant = None
            if self.egress is not None:
                grant = self.egress.authorize(
                    current, purpose=purpose, workspace_id=workspace_id, detail=egress_detail
                )
            req_headers = {
                "User-Agent": "Jumi-Pocket-Git/1.0",
                "Accept": "*/*",
            }
            if headers:
                req_headers.update(headers)
            if carried_credential is not None:
                req_headers["Authorization"] = carried_credential.authorization_header()
            try:
                status, resp_headers, resp_body = self._raw_request(method, current, req_headers, body)
            except GitError as exc:
                if self.egress is not None and grant is not None:
                    self.egress.record_transfer(
                        grant,
                        url=current,
                        purpose=purpose,
                        workspace_id=workspace_id,
                        bytes_out=len(body or b""),
                        bytes_in=0,
                        detail=egress_detail,
                    )
                if carried_credential is not None and exc.detail:
                    raise GitError(exc.code, carried_credential.redact(exc.detail)) from exc
                raise
            if len(resp_body) > self.max_download_bytes:
                raise GitError("download_too_large")
            if self.egress is not None and grant is not None:
                self.egress.record_transfer(
                    grant,
                    url=current,
                    purpose=purpose,
                    workspace_id=workspace_id,
                    bytes_out=len(body or b""),
                    bytes_in=len(resp_body),
                    detail=egress_detail,
                )
            if status in (301, 302, 303, 307, 308):
                location = (resp_headers.get("location") or "").strip()
                if not location:
                    raise GitError("redirect_without_location")
                next_url = location
                if next_url.startswith("/"):
                    base = current.split("://", 1)
                    host = base[1].split("/", 1)[0]
                    next_url = f"{base[0]}://{host}{next_url}"
                current = next_url
                target_host = (current.split("://", 1)[-1].split("/", 1)[0]).lower()
                source_host = (url.split("://", 1)[-1].split("/", 1)[0]).lower()
                if target_host != source_host:
                    carried_credential = None
                continue
            if status in (401, 403):
                raise GitError("authentication_required")
            if status == 404:
                raise GitError("repository_not_found")
            if status >= 400:
                raise GitError(f"http_{status}")
            return resp_body
        raise GitError("too_many_redirects")

    def fetch_advertisement(
        self,
        url: str,
        *,
        credential: GitCredential | None = None,
        workspace_id: str = "",
    ) -> AdvertisedRefs:
        target = f"{url.rstrip('/')}/info/refs?service=git-upload-pack"
        body = self.request(
            "GET",
            target,
            purpose="git_clone",
            workspace_id=workspace_id,
            credential=credential,
            headers={"Accept": "application/x-git-upload-pack-advertisement"},
        )
        return parse_advertisement(body)

    def fetch_pack(
        self,
        url: str,
        plan: FetchPlan,
        *,
        credential: GitCredential | None = None,
        workspace_id: str = "",
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[list[str], bytes]:
        if cancel_check is not None and cancel_check():
            raise CloneCancelled()
        request_body = build_fetch_request(plan)
        body = self.request(
            "POST",
            f"{url.rstrip('/')}/git-upload-pack",
            purpose="git_clone",
            workspace_id=workspace_id,
            credential=credential,
            headers={"Content-Type": "application/x-git-upload-pack-request"},
            body=request_body,
        )
        if cancel_check is not None and cancel_check():
            raise CloneCancelled()
        return parse_fetch_response(body)

    def fetch_receive_advertisement(
        self,
        url: str,
        *,
        credential: GitCredential | None = None,
        workspace_id: str = "",
        egress_detail: str = "",
    ) -> AdvertisedRefs:
        target = f"{url.rstrip('/')}/info/refs?service=git-receive-pack"
        body = self.request(
            "GET",
            target,
            purpose="git_push",
            workspace_id=workspace_id,
            credential=credential,
            headers={"Accept": "application/x-git-receive-pack-advertisement"},
            egress_detail=egress_detail,
        )
        return parse_advertisement(body, service="git-receive-pack")

    def send_receive_pack(
        self,
        url: str,
        *,
        old_sha: str,
        new_sha: str,
        ref_name: str,
        pack_bytes: bytes,
        advertised_capabilities: frozenset[str] | set[str],
        credential: GitCredential | None = None,
        workspace_id: str = "",
        egress_detail: str = "",
    ) -> dict[str, Any]:
        caps = set(advertised_capabilities)
        chosen: list[str] = []
        sideband = False
        report_status = "report-status" in caps or "report-status-v2" in caps
        if "report-status" in caps:
            chosen.append("report-status")
        elif "report-status-v2" in caps:
            chosen.append("report-status-v2")
        if "side-band-64k" in caps:
            chosen.append("side-band-64k")
            sideband = True
        elif "side-band" in caps:
            chosen.append("side-band")
            sideband = True
        if any(c.startswith("agent=") for c in caps):
            chosen.append("agent=Jumi-Pocket-Git/1.0")
        command = f"{old_sha} {new_sha} {ref_name}"
        if chosen:
            command += "\x00" + " ".join(chosen)
        command += "\n"
        payload = pkt_line(command.encode("utf-8")) + _FLUSH + pack_bytes
        body = self.request(
            "POST",
            f"{url.rstrip('/')}/git-receive-pack",
            purpose="git_push",
            workspace_id=workspace_id,
            credential=credential,
            headers={"Content-Type": "application/x-git-receive-pack-request"},
            body=payload,
            egress_detail=egress_detail,
        )
        if not report_status and not sideband:
            return {"status": "ok", "refs": {ref_name: "ok"}, "unpack": "ok"}
        try:
            return parse_receive_pack_response(body, ref_name=ref_name, sideband=sideband)
        except GitError as exc:
            if credential is not None and exc.detail:
                raise GitError(exc.code, credential.redact(exc.detail)) from exc
            raise


def build_pack(objects: list[tuple[str, bytes]]) -> bytes:
    type_codes = {"commit": 1, "tree": 2, "blob": 3, "tag": 4}
    out = bytearray()
    out += b"PACK" + struct.pack(">II", 2, len(objects))
    for obj_type, data in objects:
        code = type_codes.get(obj_type)
        if code is None:
            raise GitError("unsupported_pack_object")
        size = len(data)
        first = (code << 4) | (size & 0x0F)
        size >>= 4
        if size:
            first |= 0x80
        out.append(first)
        while size:
            nxt = size & 0x7F
            size >>= 7
            if size:
                nxt |= 0x80
            out.append(nxt)
        out += zlib.compress(data)
    out += hashlib.sha1(bytes(out)).digest()
    return bytes(out)


def parse_receive_pack_response(body: bytes, *, ref_name: str, sideband: bool) -> dict[str, Any]:
    progress = bytearray()
    if sideband:
        reader = PktReader(body)
        inner = bytearray()
        remote_error = False
        while not reader.at_end():
            line = reader.next()
            if line is None:
                break
            if not line:
                continue
            channel, payload = line[:1], line[1:]
            if channel == b"\x01":
                inner += payload
            elif channel == b"\x02":
                progress += payload
                continue
            elif channel == b"\x03":
                remote_error = True
                progress += payload
                continue
        if remote_error and not inner:
            raise GitError("push_remote_error")
        status_body = bytes(inner)
    else:
        status_body = body
    if not status_body:
        raise GitError("push_no_status")
    hint = progress.decode("utf-8", errors="replace").lower()
    status_reader = PktReader(status_body)
    unpack = ""
    refs: dict[str, str] = {}
    while not status_reader.at_end():
        line = status_reader.next()
        if line is None:
            break
        text = line.rstrip(b"\n").decode("utf-8", errors="replace")
        if text.startswith("unpack "):
            unpack = text[7:].strip()
        elif text.startswith("ok "):
            refs[text[3:].strip()] = "ok"
        elif text.startswith("ng "):
            parts = text[3:].strip().split(" ", 1)
            ref = parts[0]
            reason = parts[1].strip() if len(parts) > 1 else "rejected"
            refs[ref] = reason
        elif text:
            refs[ref_name] = text[:80]
    if unpack and unpack != "ok":
        raise GitError("push_unpack_failed")
    result = refs.get(ref_name)
    if result is None:
        raise GitError("push_no_status")
    if result != "ok":
        lowered = (result + " " + hint).lower()
        stale_markers = (
            "non-fast-forward",
            "non fast forward",
            "fetch first",
            "stale info",
            "failed to update ref",
            "cannot lock ref",
            "but expected",
            "failed to lock",
            "reference already exists",
            "already exists",
            "out of date",
            "stale",
        )
        if any(marker in lowered for marker in stale_markers):
            raise GitError("non_fast_forward")
        raise GitError("push_rejected", result[:80])
    if unpack != "ok":
        raise GitError("push_no_status")
    return {"status": "ok", "refs": refs, "unpack": unpack}


# -- packfiles & deltas ----------------------------------------------------


def _sha_of(obj_type: str, data: bytes) -> str:
    header = f"{obj_type} {len(data)}\x00".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def _read_delta_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise GitError("malformed_delta")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            return result, pos
        if shift > 63:
            raise GitError("malformed_delta")


def apply_delta(base: bytes, delta: bytes) -> bytes:
    pos = 0
    base_size, pos = _read_delta_varint(delta, pos)
    if base_size != len(base):
        raise GitError("delta_base_size_mismatch")
    result_size, pos = _read_delta_varint(delta, pos)
    out = bytearray()
    while pos < len(delta):
        cmd = delta[pos]
        pos += 1
        if cmd & 0x80:
            copy_off = 0
            copy_size = 0
            for i in range(4):
                if cmd & (1 << i):
                    if pos >= len(delta):
                        raise GitError("malformed_delta")
                    copy_off |= delta[pos] << (8 * i)
                    pos += 1
            for i in range(3):
                if cmd & (0x10 << i):
                    if pos >= len(delta):
                        raise GitError("malformed_delta")
                    copy_size |= delta[pos] << (8 * i)
                    pos += 1
            if copy_size == 0:
                copy_size = 0x10000
            if copy_off + copy_size > len(base):
                raise GitError("delta_copy_out_of_range")
            out += base[copy_off : copy_off + copy_size]
        elif cmd:
            if pos + cmd > len(delta):
                raise GitError("malformed_delta")
            out += delta[pos : pos + cmd]
            pos += cmd
        else:
            raise GitError("malformed_delta_opcode")
        if len(out) > result_size:
            raise GitError("delta_result_size_mismatch")
    if len(out) != result_size:
        raise GitError("delta_result_size_mismatch")
    return bytes(out)


_PACK_TYPES = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}


def parse_pack(
    data: bytes,
    *,
    max_objects: int = _DEFAULT_PACK_CAPS["max_objects"],
    max_uncompressed_bytes: int = _DEFAULT_PACK_CAPS["max_uncompressed_bytes"],
) -> dict[str, tuple[str, bytes]]:
    if len(data) < 32:
        raise GitError("pack_truncated")
    if data[:4] != b"PACK":
        raise GitError("pack_bad_magic")
    version = int.from_bytes(data[4:8], "big")
    if version not in (2, 3):
        raise GitError("pack_unsupported_version")
    count = int.from_bytes(data[8:12], "big")
    if count > max_objects:
        raise GitError("pack_too_many_objects")
    if hashlib.sha1(data[:-20]).digest() != data[-20:]:
        raise GitError("bad_pack_checksum")

    end = len(data) - 20
    pos = 12
    raw: dict[int, tuple[int, bytes, Any]] = {}
    order: list[int] = []
    total = 0
    for _ in range(count):
        obj_start = pos
        if pos >= end:
            raise GitError("pack_truncated")
        b = data[pos]
        pos += 1
        otype = (b >> 4) & 7
        size = b & 0x0F
        shift = 4
        while b & 0x80:
            if pos >= end:
                raise GitError("pack_truncated")
            b = data[pos]
            pos += 1
            size |= (b & 0x7F) << shift
            shift += 7
            if shift > 60:
                raise GitError("pack_bad_object_header")
        base: Any = None
        if otype == 6:
            if pos >= end:
                raise GitError("pack_truncated")
            b = data[pos]
            pos += 1
            neg = b & 0x7F
            while b & 0x80:
                if pos >= end:
                    raise GitError("pack_truncated")
                b = data[pos]
                pos += 1
                neg = ((neg + 1) << 7) | (b & 0x7F)
            base = obj_start - neg
            if base < 12 or base >= obj_start or base not in raw:
                raise GitError("pack_bad_delta_base")
        elif otype == 7:
            if pos + 20 > end:
                raise GitError("pack_truncated")
            base = data[pos : pos + 20].hex()
            pos += 20
        elif otype not in _PACK_TYPES:
            raise GitError("pack_bad_object_type")
        dec = zlib.decompressobj()
        try:
            out = dec.decompress(data[pos:end])
            out += dec.flush()
        except zlib.error as exc:
            raise GitError("pack_zlib_error") from exc
        if not dec.eof:
            raise GitError("pack_truncated")
        consumed = (end - pos) - len(dec.unused_data)
        pos += consumed
        if len(out) != size:
            raise GitError("pack_size_mismatch")
        total += len(out)
        if total > max_uncompressed_bytes:
            raise GitError("pack_too_large")
        raw[obj_start] = (otype, out, base)
        order.append(obj_start)
    if pos != end:
        raise GitError("pack_trailing_data")

    resolved: dict[int, tuple[str, bytes]] = {}
    by_sha: dict[str, tuple[str, bytes]] = {}

    def resolve_offset(off: int) -> tuple[str, bytes]:
        if off in resolved:
            return resolved[off]
        if off not in raw:
            raise GitError("pack_missing_delta_base")
        otype, payload, base = raw[off]
        if otype in _PACK_TYPES:
            obj = (_PACK_TYPES[otype], payload)
        elif otype == 6:
            base_obj = resolve_offset(int(base))
            obj = (base_obj[0], apply_delta(base_obj[1], payload))
        else:
            raise GitError("pack_missing_delta_base")
        resolved[off] = obj
        by_sha[_sha_of(obj[0], obj[1])] = obj
        return obj

    pending_ref: list[int] = []
    for off in order:
        if raw[off][0] == 7:
            pending_ref.append(off)
        else:
            resolve_offset(off)
    while pending_ref:
        progressed = False
        remaining: list[int] = []
        for off in pending_ref:
            _, delta, base_sha = raw[off]
            if base_sha in by_sha:
                btype, bdata = by_sha[base_sha]
                obj = (btype, apply_delta(bdata, delta))
                resolved[off] = obj
                by_sha[_sha_of(obj[0], obj[1])] = obj
                progressed = True
            else:
                remaining.append(off)
        if not progressed:
            raise GitError("pack_thin_base_missing")
        pending_ref = remaining
    return by_sha


# -- repository model ------------------------------------------------------

_REQUIRED_MODES = {"40000", "100644", "100755", "120000", "160000"}


def _normalize_mode(raw: str) -> str:
    try:
        value = int(raw, 8)
    except ValueError as exc:
        raise GitError("invalid_tree_mode") from exc
    if value == 0o40000:
        return "40000"
    if value == 0o100644:
        return "100644"
    if value == 0o100755:
        return "100755"
    if value == 0o120000:
        return "120000"
    if value == 0o160000:
        return "160000"
    raise GitError("invalid_tree_mode")


_BRANCH_BAD_CHARS = set(" ~^:?*[\\\x00\x7f")


def validate_branch_name(name: str) -> str:
    """git check-ref-format style validation for a local branch name."""
    text = str(name or "")
    if not text or len(text) > 100:
        raise GitError("invalid_branch_name")
    if text.startswith("-") or text.startswith("/") or text.endswith("/") or text.endswith("."):
        raise GitError("invalid_branch_name")
    if text.startswith(".") or ".." in text or "//" in text or "@{" in text or text == "@":
        raise GitError("invalid_branch_name")
    if text.endswith(".lock") or "/." in text or any(ch in _BRANCH_BAD_CHARS or ord(ch) < 32 for ch in text):
        raise GitError("invalid_branch_name")
    for part in text.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            raise GitError("invalid_branch_name")
    return text


def parse_tree(data: bytes) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    pos = 0
    while pos < len(data):
        sp = data.find(b" ", pos)
        if sp < 0:
            raise GitError("invalid_tree_entry")
        mode = _normalize_mode(data[pos:sp].decode("ascii", errors="replace"))
        nul = data.find(b"\x00", sp + 1)
        if nul < 0 or nul + 21 > len(data):
            raise GitError("invalid_tree_entry")
        name_raw = data[sp + 1 : nul]
        if not name_raw or b"/" in name_raw or b"\\" in name_raw or b"\x00" in name_raw:
            raise GitError("invalid_tree_entry")
        try:
            name = name_raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitError("invalid_tree_entry") from exc
        if name in {".", ".."} or name.lower() == ".git":
            raise GitError("invalid_tree_entry")
        sha = data[nul + 1 : nul + 21].hex()
        out.append((mode, name, sha))
        pos = nul + 21
    return out


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    tree: str
    parents: tuple[str, ...]
    author: str
    author_email: str
    author_ts: int
    author_tz: str
    committer_ts: int
    subject: str
    message: str


def _parse_ident(raw: str) -> tuple[str, str, int, str]:
    lt = raw.find("<")
    gt = raw.find(">", lt + 1)
    if lt < 0 or gt < 0:
        raise GitError("invalid_commit")
    name = raw[:lt].strip()
    email = raw[lt + 1 : gt].strip()
    rest = raw[gt + 1 :].strip().split()
    if len(rest) < 2:
        raise GitError("invalid_commit")
    try:
        ts = int(rest[0])
    except ValueError as exc:
        raise GitError("invalid_commit") from exc
    return name, email, ts, rest[1]


def parse_commit(sha: str, data: bytes) -> CommitInfo:
    head, sep, message = data.partition(b"\n\n")
    if not sep:
        raise GitError("invalid_commit")
    tree = ""
    parents: list[str] = []
    author = ("", "", 0, "")
    committer_ts = 0
    for raw_line in head.split(b"\n"):
        line = raw_line.decode("utf-8", errors="replace")
        if line.startswith("tree "):
            tree = line[5:].strip()
        elif line.startswith("parent "):
            parents.append(line[7:].strip())
        elif line.startswith("author "):
            author = _parse_ident(line[7:])
        elif line.startswith("committer "):
            _, _, ts, _ = _parse_ident(line[10:])
            committer_ts = ts
    if not _SHA_RE.fullmatch(tree) or any(not _SHA_RE.fullmatch(p) for p in parents):
        raise GitError("invalid_commit")
    text = message.decode("utf-8", errors="replace")
    subject = text.split("\n", 1)[0].strip()
    return CommitInfo(
        sha=sha,
        tree=tree,
        parents=tuple(parents),
        author=author[0],
        author_email=author[1],
        author_ts=author[2],
        author_tz=author[3],
        committer_ts=committer_ts or author[2],
        subject=subject,
        message=text,
    )


def _wildcard_match(value: str, pattern: str) -> bool:
    regex = ["^"]
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            if i + 1 < len(pattern) and pattern[i + 1] == "*":
                regex.append(".*")
                i += 2
                continue
            regex.append("[^/]*")
        elif ch == "?":
            regex.append("[^/]")
        else:
            regex.append(re.escape(ch))
        i += 1
    regex.append("$")
    return re.match("".join(regex), value) is not None


def _ignore_rule_matches(rule: str, rel_path: str) -> bool:
    pattern = rule.strip()
    if not pattern or pattern.startswith("#"):
        return False
    dir_only = pattern.endswith("/")
    if dir_only:
        pattern = pattern[:-1]
    anchored = pattern.startswith("/")
    pattern = pattern.lstrip("/")
    if not pattern:
        return False
    parts = rel_path.split("/")
    targets: list[tuple[str, bool]] = []
    if anchored or "/" in pattern:
        targets.append((rel_path, False))
        for idx in range(1, len(parts)):
            targets.append(("/".join(parts[:idx]), True))
    else:
        for idx, part in enumerate(parts):
            targets.append((part, idx < len(parts) - 1))
    for target, is_ancestor_dir in targets:
        if dir_only and not is_ancestor_dir:
            continue
        if _wildcard_match(target, pattern):
            return True
    return False


def is_ignored(rel_path: str, rules: list[str]) -> bool:
    ignored = False
    for rule in rules:
        stripped = rule.strip()
        if not stripped or stripped.startswith("#"):
            continue
        negated = stripped.startswith("!")
        effective = stripped[1:] if negated else stripped
        if effective.startswith("\\"):
            effective = effective[1:]
        if _ignore_rule_matches(effective, rel_path):
            ignored = not negated
    return ignored


class GitRepo:
    """On-disk Git repository inside a confined workspace directory."""

    def __init__(self, root: Path, *, allowed_root: Path | None = None) -> None:
        resolved = Path(root).resolve()
        if allowed_root is not None and not resolved.is_relative_to(Path(allowed_root).resolve()):
            raise GitError("workspace_outside_root")
        self.root = resolved
        self.git_dir = resolved / ".git"

    # -- object store ------------------------------------------------------

    def _object_path(self, sha: str) -> Path:
        if not _SHA_RE.fullmatch(sha):
            raise GitError("invalid_object_id")
        return self.git_dir / "objects" / sha[:2] / sha[2:]

    def has_object(self, sha: str) -> bool:
        try:
            return self._object_path(sha).is_file()
        except GitError:
            return False

    def write_object(self, obj_type: str, data: bytes) -> str:
        sha = _sha_of(obj_type, data)
        path = self._object_path(sha)
        if path.exists():
            return sha
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = zlib.compress(f"{obj_type} {len(data)}\x00".encode("ascii") + data)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-obj-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        return sha

    def read_object(self, sha: str) -> tuple[str, bytes]:
        path = self._object_path(sha)
        if not path.is_file():
            raise GitError("object_missing")
        try:
            raw = zlib.decompress(path.read_bytes())
        except zlib.error as exc:
            raise GitError("corrupt_object") from exc
        nul = raw.find(b"\x00")
        if nul < 0:
            raise GitError("corrupt_object")
        header = raw[:nul].decode("ascii", errors="replace").split(" ")
        if len(header) != 2:
            raise GitError("corrupt_object")
        obj_type, size_raw = header
        if obj_type not in ("commit", "tree", "blob", "tag"):
            raise GitError("corrupt_object")
        try:
            size = int(size_raw)
        except ValueError as exc:
            raise GitError("corrupt_object") from exc
        data = raw[nul + 1 :]
        if len(data) != size:
            raise GitError("corrupt_object")
        if _sha_of(obj_type, data) != sha:
            raise GitError("corrupt_object")
        return obj_type, data

    # -- refs --------------------------------------------------------------

    def _write_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-ref-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def write_ref(self, ref_name: str, sha: str) -> None:
        if not _SHA_RE.fullmatch(sha):
            raise GitError("invalid_ref")
        if not ref_name.startswith("refs/") or ".." in ref_name or "\\" in ref_name:
            raise GitError("invalid_ref")
        target = (self.git_dir / ref_name).resolve()
        if not target.is_relative_to(self.git_dir):
            raise GitError("invalid_ref")
        self._write_text(target, sha + "\n")

    def read_ref(self, ref_name: str) -> str | None:
        if not ref_name.startswith("refs/") or ".." in ref_name or "\\" in ref_name:
            return None
        target = self.git_dir / ref_name
        if not target.is_file():
            return None
        text = target.read_text(encoding="utf-8").strip()
        return text if _SHA_RE.fullmatch(text) else None

    def list_refs(self, prefix: str = "refs/") -> dict[str, str]:
        refs: dict[str, str] = {}
        base = self.git_dir / "refs"
        if not base.is_dir():
            return refs
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.git_dir).as_posix()
            if not rel.startswith(prefix):
                continue
            value = path.read_text(encoding="utf-8").strip()
            if _SHA_RE.fullmatch(value):
                refs[rel] = value
        return refs

    def set_head_symref(self, ref_name: str) -> None:
        self._write_text(self.git_dir / "HEAD", f"ref: {ref_name}\n")

    def head_state(self) -> tuple[str | None, str | None]:
        path = self.git_dir / "HEAD"
        if not path.is_file():
            return None, None
        text = path.read_text(encoding="utf-8").strip()
        if text.startswith("ref: "):
            ref = text[5:].strip()
            return ref, self.read_ref(ref)
        if _SHA_RE.fullmatch(text):
            return None, text
        return None, None

    def resolve_ref(self, name: str) -> str:
        raw = (name or "").strip()
        if not raw:
            raise GitError("invalid_ref")
        if raw == "HEAD" or raw.startswith("refs/"):
            _, sha = self.head_state() if raw == "HEAD" else (raw, self.read_ref(raw))
            if sha:
                return sha
            raise GitError("ref_not_found")
        if _SHA_RE.fullmatch(raw):
            if not self.has_object(raw):
                raise GitError("ref_not_found")
            return raw
        for candidate in (f"refs/heads/{raw}", f"refs/tags/{raw}", f"refs/remotes/origin/{raw}", raw):
            sha = self.read_ref(candidate)
            if sha:
                return sha
        if _HEX_PREFIX_RE.fullmatch(raw):
            matches: set[str] = set()
            for prefix_dir in (self.git_dir / "objects").iterdir() if (self.git_dir / "objects").is_dir() else []:
                if not prefix_dir.is_dir() or len(prefix_dir.name) != 2:
                    continue
                if not raw.startswith(prefix_dir.name) and len(raw) >= 2:
                    if prefix_dir.name != raw[:2]:
                        continue
                for obj in prefix_dir.iterdir():
                    candidate = prefix_dir.name + obj.name
                    if candidate.startswith(raw):
                        matches.add(candidate)
            if len(matches) == 1:
                return next(iter(matches))
            if len(matches) > 1:
                raise GitError("ambiguous_ref")
        raise GitError("ref_not_found")

    # -- config / shallow / index -----------------------------------------

    def write_config(self, url: str, branch: str) -> None:
        if "@" in url.split("://", 1)[-1].split("/", 1)[0]:
            raise GitError("credential_in_url_rejected")
        config = (
            "[core]\n"
            "\trepositoryformatversion = 0\n"
            "\tfilemode = true\n"
            "\tbare = false\n"
            "\tlogallrefupdates = true\n"
            "[remote \"origin\"]\n"
            f"\turl = {url}\n"
            "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
            f"[branch \"{branch}\"]\n"
            "\tremote = origin\n"
            f"\tmerge = refs/heads/{branch}\n"
        )
        self._write_text(self.git_dir / "config", config)

    def write_shallow(self, shas: list[str]) -> None:
        unique = sorted({s for s in shas if _SHA_RE.fullmatch(s)})
        if unique:
            self._write_text(self.git_dir / "shallow", "\n".join(unique) + "\n")

    def read_shallow(self) -> list[str]:
        path = self.git_dir / "shallow"
        if not path.is_file():
            return []
        return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if _SHA_RE.fullmatch(line.strip())]

    def remote_url(self) -> str:
        config = self.git_dir / "config"
        if not config.is_file():
            raise GitError("no_remote")
        in_origin = False
        for raw_line in config.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line.startswith("["):
                in_origin = line == '[remote "origin"]'
                continue
            if not in_origin:
                continue
            key, sep, value = line.partition("=")
            if sep and key.strip() == "url":
                url = value.strip()
                host = url.split("://", 1)[-1].split("/", 1)[0]
                if "@" in host or "\\" in url or " " in url:
                    raise GitError("credential_in_url_rejected")
                return url
        raise GitError("no_remote")

    # -- crash-safe checkpoints -------------------------------------------

    def _checkpoint_path(self, name: str) -> Path:
        if name not in {"commit_tx", "push_tx", "stage_selection"}:
            raise GitError("invalid_checkpoint")
        return self.git_dir / f"jumi-{name}.json"

    def write_checkpoint(self, name: str, data: dict[str, Any]) -> None:
        path = self._checkpoint_path(name)
        self._write_text(path, json.dumps(data, sort_keys=True) + "\n")

    def read_checkpoint(self, name: str) -> dict[str, Any] | None:
        path = self._checkpoint_path(name)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GitError("checkpoint_corrupt", name) from exc
        if not isinstance(data, dict):
            raise GitError("checkpoint_corrupt", name)
        return data

    def clear_checkpoint(self, name: str) -> None:
        try:
            self._checkpoint_path(name).unlink()
        except FileNotFoundError:
            pass

    # -- history / trees ---------------------------------------------------

    def commit_info(self, sha: str) -> CommitInfo:
        obj_type, data = self.read_object(sha)
        if obj_type != "commit":
            raise GitError("not_a_commit")
        return parse_commit(sha, data)

    def log(self, limit: int = 50, rev: str = "HEAD") -> list[dict[str, Any]]:
        start = self.resolve_ref(rev)
        limit = max(1, min(int(limit), 500))
        shallow = set(self.read_shallow())
        heap: list[tuple[int, str]] = [(-self.commit_info(start).committer_ts, start)]
        seen: set[str] = {start}
        out: list[dict[str, Any]] = []
        while heap and len(out) < limit:
            _, sha = heapq.heappop(heap)
            info = self.commit_info(sha)
            out.append(
                {
                    "sha": info.sha,
                    "parents": list(info.parents),
                    "author": info.author,
                    "email": info.author_email,
                    "timestamp": info.committer_ts,
                    "subject": info.subject,
                }
            )
            for parent in info.parents:
                if parent in seen:
                    continue
                if not self.has_object(parent):
                    if sha in shallow:
                        continue
                    raise GitError("missing_parent")
                seen.add(parent)
                heapq.heappush(heap, (-self.commit_info(parent).committer_ts, parent))
        return out

    def branches(self) -> dict[str, Any]:
        head_ref, head_sha = self.head_state()
        current = head_ref[len("refs/heads/") :] if head_ref and head_ref.startswith("refs/heads/") else None
        local = {
            name[len("refs/heads/") :]: sha
            for name, sha in self.list_refs("refs/heads/").items()
        }
        remote = {
            name[len("refs/remotes/origin/") :]: sha
            for name, sha in self.list_refs("refs/remotes/origin/").items()
        }
        return {"current": current, "head": head_sha, "local": local, "remote": remote}

    def tree_files(self, commit_sha: str, *, _prefix: str = "") -> dict[str, tuple[str, str]]:
        info = self.commit_info(commit_sha)
        return self._walk_tree(info.tree, _prefix)

    def _walk_tree(self, tree_sha: str, prefix: str) -> dict[str, tuple[str, str]]:
        obj_type, data = self.read_object(tree_sha)
        if obj_type != "tree":
            raise GitError("not_a_tree")
        out: dict[str, tuple[str, str]] = {}
        for mode, name, sha in parse_tree(data):
            path = f"{prefix}{name}"
            if mode == "40000":
                out.update(self._walk_tree(sha, path + "/"))
            else:
                out[path] = (mode, sha)
        return out

    def read_blob_text(self, sha: str) -> bytes:
        obj_type, data = self.read_object(sha)
        if obj_type != "blob":
            raise GitError("not_a_blob")
        return data

    # -- worktree ----------------------------------------------------------

    def _validate_worktree_path(self, rel_path: str) -> Path:
        if not rel_path or "\\" in rel_path or "\x00" in rel_path:
            raise GitError("invalid_worktree_path")
        parts = rel_path.split("/")
        if any(p in {"", ".", ".."} or p.lower() == ".git" for p in parts):
            raise GitError("invalid_worktree_path")
        target = (self.root / rel_path).resolve()
        if not target.is_relative_to(self.root):
            raise GitError("invalid_worktree_path")
        return target

    def _clear_worktree(self) -> None:
        if not self.root.is_dir():
            return
        for child in list(self.root.iterdir()):
            if child.name == ".git":
                continue
            if child.is_symlink() or child.is_file():
                child.unlink()
            else:
                shutil.rmtree(child)

    def checkout_head(
        self,
        *,
        max_files: int = 20_000,
        max_total_bytes: int = 64 * 1024 * 1024,
    ) -> dict[str, Any]:
        _, head_sha = self.head_state()
        if not head_sha:
            raise GitError("missing_head")
        files = self.tree_files(head_sha)
        self._clear_worktree()
        written = 0
        total_bytes = 0
        skipped: list[str] = []
        for rel in sorted(files):
            mode, sha = files[rel]
            if mode in _SKIPPED_CHECKOUT_MODES:
                skipped.append(rel)
                continue
            if mode not in _BLOB_MODES:
                skipped.append(rel)
                continue
            target = self._validate_worktree_path(rel)
            data = self.read_blob_text(sha)
            total_bytes += len(data)
            if written + 1 > max_files or total_bytes > max_total_bytes:
                raise GitError("worktree_too_large")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            with open(target, "wb") as fh:
                fh.write(data)
            os.chmod(target, 0o755 if mode == "100755" else 0o644)
            written += 1
        self.write_index(files)
        return {"files": written, "bytes": total_bytes, "skipped": skipped}

    def write_index(self, files: dict[str, tuple[str, str]] | None = None) -> None:
        _, head_sha = self.head_state()
        if head_sha is None:
            raise GitError("missing_head")
        entries_src = files if files is not None else self.tree_files(head_sha)
        rows: list[tuple[str, str, str]] = []
        for rel, (mode, sha) in entries_src.items():
            if mode not in _BLOB_MODES:
                continue
            rows.append((rel, mode, sha))
        rows.sort(key=lambda item: item[0].encode("utf-8"))
        body = bytearray()
        body += b"DIRC" + struct.pack(">II", 2, len(rows))
        for rel, mode, sha in rows:
            path = self.root / rel
            try:
                st = path.stat()
                ctime_s, ctime_ns = int(st.st_ctime), int(st.st_ctime_ns % 1_000_000_000)
                mtime_s, mtime_ns = int(st.st_mtime), int(st.st_mtime_ns % 1_000_000_000)
                dev, ino, uid, gid, size = st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_size
            except OSError:
                ctime_s = ctime_ns = mtime_s = mtime_ns = dev = ino = uid = gid = size = 0
            git_mode = 0o100755 if mode == "100755" else 0o100644
            name_bytes = rel.encode("utf-8")
            flags = min(len(name_bytes), 0xFFF)
            body += struct.pack(
                ">IIIIIIIIII",
                ctime_s & 0xFFFFFFFF,
                ctime_ns & 0xFFFFFFFF,
                mtime_s & 0xFFFFFFFF,
                mtime_ns & 0xFFFFFFFF,
                dev & 0xFFFFFFFF,
                ino & 0xFFFFFFFF,
                git_mode,
                uid & 0xFFFFFFFF,
                gid & 0xFFFFFFFF,
                size & 0xFFFFFFFF,
            )
            body += bytes.fromhex(sha)
            body += struct.pack(">H", flags)
            body += name_bytes
            fixed = 62 + len(name_bytes)
            padded = ((fixed + 8) // 8) * 8
            body += b"\x00" * (padded - fixed)
        body += hashlib.sha1(bytes(body)).digest()
        self._write_text(self.git_dir / "index", "")
        (self.git_dir / "index").write_bytes(bytes(body))

    # -- index stages, conflicts, branch switching (gap #6) -----------------

    def read_index_entries(self) -> list[dict[str, Any]]:
        """Parse the git index (DIRC v2/v3) into raw entries including stages."""
        path = self.git_dir / "index"
        if not path.is_file():
            return []
        data = path.read_bytes()
        if len(data) < 12 or data[:4] != b"DIRC":
            raise GitError("index_unreadable")
        version, count = struct.unpack(">II", data[4:12])
        if version not in (2, 3):
            raise GitError("unsupported_index_version", str(version))
        offset = 12
        entries: list[dict[str, Any]] = []
        for _ in range(count):
            start = offset
            if offset + 62 > len(data):
                raise GitError("index_unreadable")
            fields = struct.unpack(">IIIIIIIIII", data[offset : offset + 40])
            mode = fields[6]
            sha = data[offset + 40 : offset + 60].hex()
            (flags,) = struct.unpack(">H", data[offset + 60 : offset + 62])
            offset += 62
            if flags & 0x4000:
                if version < 3:
                    raise GitError("index_unreadable")
                offset += 2
            name_len = flags & 0x0FFF
            if name_len == 0x0FFF:
                end = data.find(b"\x00", offset)
                if end < 0:
                    raise GitError("index_unreadable")
                raw_name = data[offset:end]
                offset = end + 1
            else:
                raw_name = data[offset : offset + name_len]
                offset += name_len
            entry_len = offset - start
            padded = ((entry_len + 8) // 8) * 8
            offset = start + padded
            if offset > len(data):
                raise GitError("index_unreadable")
            stage = (flags >> 12) & 0x3
            entries.append(
                {
                    "path": raw_name.decode("utf-8", errors="replace"),
                    "mode": f"{mode:o}" if mode else "100644",
                    "sha": sha,
                    "stage": stage,
                }
            )
        return entries

    def _write_index_entries(self, entries: list[dict[str, Any]]) -> None:
        def sort_key(item: dict[str, Any]) -> tuple[bytes, int]:
            return item["path"].encode("utf-8"), int(item.get("stage") or 0)

        rows = sorted(entries, key=sort_key)
        body = bytearray()
        body += b"DIRC" + struct.pack(">II", 2, len(rows))
        for item in rows:
            rel = str(item["path"])
            mode = str(item.get("mode") or "100644")
            sha = str(item.get("sha") or "")
            stage = int(item.get("stage") or 0)
            if not _SHA_RE.fullmatch(sha):
                raise GitError("invalid_index_entry", rel)
            target = self._validate_worktree_path(rel)
            try:
                st = target.stat()
                ctime_s, ctime_ns = int(st.st_ctime), int(st.st_ctime_ns % 1_000_000_000)
                mtime_s, mtime_ns = int(st.st_mtime), int(st.st_mtime_ns % 1_000_000_000)
                dev, ino, uid, gid, size = st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_size
            except OSError:
                ctime_s = ctime_ns = mtime_s = mtime_ns = dev = ino = uid = gid = size = 0
            git_mode = 0o100755 if mode == "100755" else 0o100644
            name_bytes = rel.encode("utf-8")
            flags = min(len(name_bytes), 0xFFF) | ((stage & 0x3) << 12)
            body += struct.pack(
                ">IIIIIIIIII",
                ctime_s & 0xFFFFFFFF,
                ctime_ns & 0xFFFFFFFF,
                mtime_s & 0xFFFFFFFF,
                mtime_ns & 0xFFFFFFFF,
                dev & 0xFFFFFFFF,
                ino & 0xFFFFFFFF,
                git_mode,
                uid & 0xFFFFFFFF,
                gid & 0xFFFFFFFF,
                size & 0xFFFFFFFF,
            )
            body += bytes.fromhex(sha)
            body += struct.pack(">H", flags)
            body += name_bytes
            fixed = 62 + len(name_bytes)
            padded = ((fixed + 8) // 8) * 8
            body += b"\x00" * (padded - fixed)
        body += hashlib.sha1(bytes(body)).digest()
        self._write_text(self.git_dir / "index", "")
        (self.git_dir / "index").write_bytes(bytes(body))

    def unmerged_paths(self) -> list[str]:
        try:
            entries = self.read_index_entries()
        except GitError:
            return []
        return sorted({entry["path"] for entry in entries if int(entry.get("stage") or 0) != 0})

    def in_progress_state(self) -> dict[str, Any]:
        """Detect an in-progress merge/rebase/cherry-pick/bisect from .git state."""
        gd = self.git_dir
        markers: list[str] = []
        operation = ""
        if (gd / "MERGE_HEAD").exists():
            operation = "merge"
            for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
                if (gd / name).exists():
                    markers.append(name)
        elif (gd / "REBASE_HEAD").exists() or (gd / "rebase-merge").exists() or (gd / "rebase-apply").exists():
            operation = "rebase"
            for name in ("REBASE_HEAD", "rebase-merge", "rebase-apply"):
                if (gd / name).exists():
                    markers.append(name)
        elif (gd / "CHERRY_PICK_HEAD").exists():
            operation = "cherry-pick"
            if (gd / "CHERRY_PICK_HEAD").exists():
                markers.append("CHERRY_PICK_HEAD")
        elif (gd / "BISECT_LOG").exists():
            operation = "bisect"
            markers.append("BISECT_LOG")
        return {"in_progress": bool(operation), "operation": operation, "markers": markers}

    def mark_resolved(self, rel_path: str) -> dict[str, Any]:
        """Stage a resolved conflicted path at stage 0 (no auto content choice)."""
        unmerged = set(self.unmerged_paths())
        if rel_path not in unmerged:
            raise GitError("not_conflicted", rel_path)
        entries = [e for e in self.read_index_entries() if e["path"] != rel_path]
        target = self._validate_worktree_path(rel_path)
        if target.is_file():
            raw = target.read_bytes()
            entries.append(
                {
                    "path": rel_path,
                    "mode": "100755" if os.access(target, os.X_OK) else "100644",
                    "sha": _sha_of("blob", raw),
                    "stage": 0,
                }
            )
        self._write_index_entries(entries)
        remaining = self.unmerged_paths()
        return {
            "path": rel_path,
            "resolved": True,
            "staged": target.is_file(),
            "conflicted_remaining": remaining,
        }

    def abort_in_progress(self) -> dict[str, Any]:
        """Restore HEAD content and clear an in-progress merge/rebase state.

        Explicit, user-confirmed only.  Never touches untracked files.
        """
        state = self.in_progress_state()
        if not state["in_progress"]:
            raise GitError("no_operation_in_progress")
        head_ref, head_sha = self.head_state()
        if not head_sha:
            raise GitError("missing_head")
        head_files = self.tree_files(head_sha)
        restored: list[str] = []
        removed: list[str] = []
        for rel in sorted(head_files):
            mode, sha = head_files[rel]
            if mode not in _BLOB_MODES:
                continue
            target = self._validate_worktree_path(rel)
            data = self.read_blob_text(sha)
            if target.is_symlink():
                target.unlink()
            if target.is_file() and target.read_bytes() == data:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
            os.chmod(target, 0o755 if mode == "100755" else 0o644)
            restored.append(rel)
        for rel in self.unmerged_paths():
            if rel in head_files:
                continue
            target = self._validate_worktree_path(rel)
            if target.is_file() or target.is_symlink():
                target.unlink()
                removed.append(rel)
        self.write_index(head_files)
        cleared: list[str] = []
        for marker in state["markers"]:
            path = self.git_dir / marker
            if path.is_dir():
                shutil.rmtree(path)
                cleared.append(marker)
            elif path.exists():
                path.unlink()
                cleared.append(marker)
        return {
            "operation": state["operation"],
            "branch": head_ref[len("refs/heads/"):] if head_ref and head_ref.startswith("refs/heads/") else "",
            "head": head_sha,
            "restored": restored,
            "removed": removed,
            "cleared": cleared,
        }

    def create_branch(self, name: str) -> dict[str, Any]:
        """Create a branch at the current HEAD without switching; refuse if it exists."""
        validate_branch_name(name)
        _head_ref, head_sha = self.head_state()
        if not head_sha:
            raise GitError("missing_head")
        existing = self.list_refs("refs/heads/")
        if f"refs/heads/{name}" in existing:
            raise GitError("branch_exists", name)
        if f"refs/remotes/origin/{name}" in self.list_refs("refs/remotes/origin/"):
            raise GitError("branch_exists_remote", name)
        self.write_ref(f"refs/heads/{name}", head_sha)
        return {"branch": name, "head": head_sha}

    @staticmethod
    def checkout_block_reason(status: dict[str, Any]) -> str:
        changed = list(status.get("modified") or []) + list(status.get("deleted") or [])
        lines = ["Your local changes to the following files would be overwritten by checkout:"]
        lines.extend(f"\t{path}" for path in changed)
        lines.append("Please commit your changes or stash them before you switch branches.")
        lines.append("Aborting")
        return "\n".join(lines)

    def switch_branch(self, name: str) -> dict[str, Any]:
        """Switch to an existing local branch.  Refuses dirty/conflicted states
        with Git's own wording; never force, reset --hard or clean."""
        validate_branch_name(name)
        branches = self.branches()
        local = branches.get("local") or {}
        if name not in local:
            raise GitError("branch_not_found", name)
        state = self.in_progress_state()
        if state["in_progress"]:
            raise GitError("repository_state_unsupported", str(state["operation"]))
        unmerged = self.unmerged_paths()
        if unmerged:
            raise GitError("unmerged_conflicts", ", ".join(unmerged))
        status = self.status()
        if not status.get("clean"):
            raise GitError("checkout_dirty_worktree", self.checkout_block_reason(status))
        if branches.get("current") == name:
            return {"branch": name, "head": str(local[name]), "switched": False, "files": 0}
        old_head = branches.get("head")
        old_files = self.tree_files(str(old_head)) if old_head else {}
        target_sha = str(local[name])
        new_files = self.tree_files(target_sha)
        for rel in sorted(old_files):
            if rel in new_files:
                continue
            target = self._validate_worktree_path(rel)
            if target.is_file():
                target.unlink()
        written = 0
        for rel in sorted(new_files):
            mode, sha = new_files[rel]
            if mode not in _BLOB_MODES:
                continue
            target = self._validate_worktree_path(rel)
            data = self.read_blob_text(sha)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            with open(target, "wb") as fh:
                fh.write(data)
            os.chmod(target, 0o755 if mode == "100755" else 0o644)
            written += 1
        self.set_head_symref(f"refs/heads/{name}")
        self.write_index(new_files)
        return {"branch": name, "head": target_sha, "switched": True, "files": written}

    def whitespace_check(self, paths: list[str]) -> dict[str, Any]:
        """Equivalent of `git diff --check` for the selected paths: exact git
        output lines for trailing whitespace, space-before-tab and leftover
        conflict markers in added lines."""
        snapshot = self.selection_snapshot(paths)
        errors: list[dict[str, Any]] = []
        out: list[str] = []
        for entry in snapshot["files"]:
            path = str(entry["path"])
            diff = str(entry.get("diff") or "")
            new_line = 0
            for raw in diff.splitlines():
                if raw.startswith("@@"):
                    match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", raw)
                    new_line = int(match.group(1)) if match else 0
                    continue
                if raw.startswith("+++") or raw.startswith("---") or raw.startswith("index "):
                    continue
                if raw.startswith("\\"):
                    continue
                if raw.startswith("+"):
                    text = raw[1:]
                    is_marker = (
                        text.startswith("<<<<<<< ")
                        or text.startswith(">>>>>>> ")
                        or text.startswith("||||||| ")
                        or text == "======="
                    )
                    if is_marker:
                        out.append(f"{path}:{new_line}: leftover conflict marker")
                        errors.append({"path": path, "line": new_line, "kind": "conflict_marker"})
                    elif text != text.rstrip(" \t"):
                        out.append(f"{path}:{new_line}: trailing whitespace.")
                        out.append(f"+{text}")
                        errors.append({"path": path, "line": new_line, "kind": "trailing_whitespace"})
                    elif re.match(r"^ +\t", text):
                        out.append(f"{path}:{new_line}: space before tab in indent.")
                        out.append(f"+{text}")
                        errors.append({"path": path, "line": new_line, "kind": "space_before_tab"})
                    new_line += 1
                elif raw.startswith("-"):
                    continue
                else:
                    new_line += 1
        return {
            "ok": not errors,
            "output": ("\n".join(out) + "\n") if out else "",
            "errors": errors,
        }

    def _scan_worktree(self) -> tuple[dict[str, tuple[str, str]], list[str]]:
        files: dict[str, tuple[str, str]] = {}
        ignore_rules: list[str] = []
        if not self.root.is_dir():
            return files, ignore_rules
        ignore_file = self.root / ".gitignore"
        if ignore_file.is_file() and not ignore_file.is_symlink():
            ignore_rules = ignore_file.read_text(encoding="utf-8", errors="replace").splitlines()
        for dirpath, dirnames, filenames in os.walk(self.root):
            rel_dir = Path(dirpath).relative_to(self.root).as_posix()
            if rel_dir == ".":
                rel_dir = ""
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                rel = f"{rel_dir}/{filename}" if rel_dir else filename
                if full.is_symlink():
                    continue
                try:
                    raw = full.read_bytes()
                except OSError:
                    continue
                sha = _sha_of("blob", raw)
                mode = "100755" if os.access(full, os.X_OK) else "100644"
                files[rel] = (mode, sha)
        return files, ignore_rules

    def worktree_entry(self, rel_path: str) -> tuple[str, str] | None:
        target = self._validate_worktree_path(rel_path)
        if target.is_symlink():
            raise GitError("unsupported_symlink", rel_path)
        if not target.exists():
            return None
        if not target.is_file():
            raise GitError("not_a_file", rel_path)
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise GitError("file_unreadable", rel_path) from exc
        mode = "100755" if os.access(target, os.X_OK) else "100644"
        return mode, _sha_of("blob", raw)

    def assert_commit_supported(self) -> tuple[str, str]:
        head_ref, head_sha = self.head_state()
        if not head_sha:
            raise GitError("missing_head")
        if not head_ref or not head_ref.startswith("refs/heads/"):
            raise GitError("detached_head")
        unmerged = self.unmerged_paths()
        if unmerged:
            raise GitError("unmerged_conflicts", ", ".join(unmerged))
        for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply"):
            if (self.git_dir / marker).exists():
                raise GitError("repository_state_unsupported", marker)
        for path, (mode, _sha) in self.tree_files(head_sha).items():
            if mode == "160000" or path == ".gitmodules":
                raise GitError("unsupported_submodule", path)
            if mode not in _BLOB_MODES:
                raise GitError("unsupported_tree_entry", path)
        return head_ref, head_sha

    def selection_snapshot(self, paths: list[str]) -> dict[str, Any]:
        head_ref, head_sha = self.head_state()
        if not head_sha:
            raise GitError("missing_head")
        base = self.tree_files(head_sha)
        files: list[dict[str, Any]] = []
        chunks: list[str] = []
        for rel in sorted(set(paths)):
            self._validate_worktree_path(rel)
            old = base.get(rel)
            old_bytes: bytes | None = None
            if old is not None:
                if old[0] not in _BLOB_MODES:
                    raise GitError("unsupported_tree_entry", rel)
                old_bytes = self.read_blob_text(old[1])
            new = self.worktree_entry(rel)
            if old is None and new is None:
                raise GitError("file_not_changed", rel)
            if old is not None and new is not None and old == new:
                raise GitError("file_not_changed", rel)
            new_bytes: bytes | None = None
            if new is not None:
                try:
                    new_bytes = (self.root / rel).read_bytes()
                except OSError as exc:
                    raise GitError("file_unreadable", rel) from exc
            change = "added" if old is None else "deleted" if new is None else "modified"
            diff_piece = self._diff_file(rel, old_bytes, new_bytes)
            chunks.append(diff_piece)
            files.append(
                {
                    "path": rel,
                    "change": change,
                    "old_mode": old[0] if old else "",
                    "mode": new[0] if new else "",
                    "old_sha": old[1] if old else "",
                    "new_sha": new[1] if new else "",
                    "old_sha256": hashlib.sha256(old_bytes).hexdigest() if old_bytes is not None else "",
                    "new_sha256": hashlib.sha256(new_bytes).hexdigest() if new_bytes is not None else "",
                    "diff": diff_piece,
                }
            )
        diff = "".join(chunks)
        return {
            "head": head_sha,
            "branch": head_ref[len("refs/heads/") :] if head_ref else "",
            "files": files,
            "diff": diff,
            "diff_sha256": hashlib.sha256(diff.encode("utf-8")).hexdigest(),
        }

    def _write_tree_from_files(self, files: dict[str, tuple[str, str]]) -> str:
        root: dict[str, Any] = {}
        for rel, entry in files.items():
            parts = rel.split("/")
            if any(p in {"", ".", ".."} or p.lower() == ".git" for p in parts):
                raise GitError("invalid_tree_path", rel)
            node = root
            for part in parts[:-1]:
                child = node.get(part)
                if child is None:
                    child = {}
                    node[part] = child
                elif not isinstance(child, dict):
                    raise GitError("tree_conflict", rel)
                node = child
            if parts[-1] in node:
                raise GitError("tree_conflict", rel)
            node[parts[-1]] = entry

        def write_node(node: dict[str, Any]) -> str:
            entries: list[tuple[str, str, str]] = []
            for name, value in node.items():
                if isinstance(value, dict):
                    entries.append(("40000", name, write_node(value)))
                else:
                    mode, sha = value
                    entries.append((mode, name, sha))
            entries.sort(key=lambda item: (item[1] + ("/" if item[0] == "40000" else "")).encode("utf-8"))
            data = bytearray()
            for mode, name, sha in entries:
                data += f"{mode} {name}".encode("utf-8") + b"\x00" + bytes.fromhex(sha)
            return self.write_object("tree", bytes(data))

        return write_node(root)

    @staticmethod
    def _normalize_message(message: str) -> str:
        text = str(message or "").replace("\r\n", "\n").replace("\r", "\n")
        if "\x00" in text:
            raise GitError("invalid_commit_message")
        text = text.strip("\n").rstrip()
        if not text.strip():
            raise GitError("empty_commit_message")
        if len(text.encode("utf-8")) > 5000:
            raise GitError("commit_message_too_long")
        return text + "\n"

    def commit_selected(
        self,
        paths: list[str],
        message: str,
        *,
        expected_files: list[dict[str, Any]],
        fault_hook: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        head_ref, head_sha = self.assert_commit_supported()
        branches = self.branches()
        branch = str(branches.get("current") or "")
        if not branch or branch != head_ref[len("refs/heads/") :]:
            raise GitError("detached_head")
        if any(p == ".gitmodules" for p in paths):
            raise GitError("unsupported_submodule", ".gitmodules")
        normalized = self._normalize_message(message)
        snapshot = self.selection_snapshot(paths)
        if snapshot["files"] != expected_files:
            raise GitError("stale_preview")
        base_files = {
            path: (mode, sha)
            for path, (mode, sha) in self.tree_files(head_sha).items()
            if mode in _BLOB_MODES
        }
        files = dict(base_files)
        for entry in snapshot["files"]:
            rel = entry["path"]
            if entry["change"] == "deleted":
                files.pop(rel, None)
                continue
            try:
                raw = (self.root / rel).read_bytes()
            except OSError as exc:
                raise GitError("file_unreadable", rel) from exc
            written = self.write_object("blob", raw)
            if written != entry["new_sha"] or written != _sha_of("blob", raw):
                raise GitError("stale_preview")
            files[rel] = (entry["mode"], written)
        if files == base_files:
            raise GitError("empty_commit")
        tree_sha = self._write_tree_from_files(files)
        head_info = self.commit_info(head_sha)
        author_name = (head_info.author or "Jumi Pocket").replace("<", "").replace(">", "").strip() or "Jumi Pocket"
        author_email = (
            (head_info.author_email or "jumi-pocket@localhost").replace("<", "").replace(">", "").replace("\n", "").strip()
            or "jumi-pocket@localhost"
        )
        ts = int(time.time())
        ident = f"{author_name} <{author_email}> {ts} +0000"
        commit_body = (
            f"tree {tree_sha}\nparent {head_sha}\nauthor {ident}\ncommitter {ident}\n\n"
        ).encode("utf-8") + normalized.encode("utf-8")
        commit_sha = self.write_object("commit", commit_body)
        checkpoint = {
            "tx_id": uuid.uuid4().hex,
            "base_head": head_sha,
            "branch": branch,
            "ref": head_ref,
            "parent": head_sha,
            "tree_sha": tree_sha,
            "commit_sha": commit_sha,
            "selected_paths": sorted(paths),
            "file_count": len(snapshot["files"]),
            "ts": int(time.time()),
            "state": "prepared",
        }
        self.write_checkpoint("commit_tx", checkpoint)
        if fault_hook is not None:
            fault_hook("after_checkpoint")
        self.write_ref(head_ref, commit_sha)
        if fault_hook is not None:
            fault_hook("after_ref")
        self.write_index(self.tree_files(commit_sha))
        if fault_hook is not None:
            fault_hook("after_index")
        self.clear_checkpoint("commit_tx")
        return {
            "commit_sha": commit_sha,
            "parent": head_sha,
            "tree_sha": tree_sha,
            "branch": branch,
            "files": [entry["path"] for entry in snapshot["files"]],
            "file_count": len(snapshot["files"]),
            "tx_id": checkpoint["tx_id"],
        }

    def recover_pending_commit(self) -> dict[str, Any]:
        try:
            checkpoint = self.read_checkpoint("commit_tx")
        except GitError:
            return {"state": "corrupt"}
        if checkpoint is None:
            return {"state": "none"}
        ref = str(checkpoint.get("ref") or "")
        base = str(checkpoint.get("base_head") or "")
        commit_sha = str(checkpoint.get("commit_sha") or "")
        tree_sha = str(checkpoint.get("tree_sha") or "")
        branch = str(checkpoint.get("branch") or "")
        if (
            not ref.startswith("refs/heads/")
            or not _SHA_RE.fullmatch(base)
            or not _SHA_RE.fullmatch(commit_sha)
            or not _SHA_RE.fullmatch(tree_sha)
            or ref != f"refs/heads/{branch}"
        ):
            return {"state": "corrupt"}
        current = self.read_ref(ref)
        info_base = {
            "tx_id": str(checkpoint.get("tx_id") or ""),
            "branch": branch,
            "base_head": base,
            "tree_sha": tree_sha,
            "selected_paths": list(checkpoint.get("selected_paths") or []),
        }
        if current == commit_sha:
            if not self.has_object(commit_sha):
                return {"state": "corrupt", **info_base}
            info = self.commit_info(commit_sha)
            if info.tree != tree_sha or (info.parents and info.parents[0] != base):
                return {"state": "ambiguous", "current_head": current or "", **info_base}
            self.write_index(self.tree_files(commit_sha))
            self.clear_checkpoint("commit_tx")
            return {
                "state": "completed",
                "resumed": True,
                "commit_sha": commit_sha,
                "parent": base,
                "head": commit_sha,
                **info_base,
            }
        if current == base:
            if not self.has_object(commit_sha):
                return {"state": "pending_missing_object", "current_head": current or "", **info_base}
            info = self.commit_info(commit_sha)
            if info.tree != tree_sha or tuple(info.parents) != (base,):
                return {"state": "ambiguous", "current_head": current or "", **info_base}
            self.write_ref(ref, commit_sha)
            self.write_index(self.tree_files(commit_sha))
            self.clear_checkpoint("commit_tx")
            return {
                "state": "completed",
                "resumed": True,
                "commit_sha": commit_sha,
                "parent": base,
                "head": commit_sha,
                **info_base,
            }
        return {"state": "ambiguous", "current_head": current or "", "commit_sha": commit_sha, **info_base}

    def _commit_reachable(self, start_sha: str) -> set[str]:
        seen: set[str] = set()
        shallow = set(self.read_shallow())
        stack = [start_sha]
        while stack:
            sha = stack.pop()
            if sha in seen:
                continue
            if not self.has_object(sha):
                continue
            info = self.commit_info(sha)
            seen.add(sha)
            if sha in shallow:
                continue
            for parent in info.parents:
                if self.has_object(parent):
                    stack.append(parent)
        return seen

    def is_ancestor(self, ancestor_sha: str, descendant_sha: str) -> bool:
        if not _SHA_RE.fullmatch(ancestor_sha) or not _SHA_RE.fullmatch(descendant_sha):
            return False
        if ancestor_sha == descendant_sha:
            return True
        if not self.has_object(descendant_sha) or not self.has_object(ancestor_sha):
            return False
        return ancestor_sha in self._commit_reachable(descendant_sha)

    def ahead_commits(self, branch: str, remote_sha: str) -> dict[str, Any]:
        local_sha = self.read_ref(f"refs/heads/{branch}")
        if not local_sha:
            raise GitError("unknown_branch", branch)
        if not remote_sha:
            raise GitError("no_upstream", branch)
        if not self.has_object(remote_sha):
            return {
                "local_head": local_sha,
                "remote_sha": remote_sha,
                "ahead": [],
                "ahead_count": 0,
                "behind_count": 0,
                "fast_forward": False,
                "diverged": True,
                "remote_known": False,
            }
        remote_set = self._commit_reachable(remote_sha)
        local_set = self._commit_reachable(local_sha)
        ahead_infos = []
        for sha in local_set - remote_set:
            info = self.commit_info(sha)
            ahead_infos.append(
                {
                    "sha": info.sha,
                    "short": info.sha[:7],
                    "subject": info.subject,
                    "author": info.author,
                    "timestamp": info.committer_ts,
                }
            )
        ahead_infos.sort(key=lambda item: item["timestamp"], reverse=True)
        ahead_infos = ahead_infos[:100]
        fast_forward = remote_sha in local_set
        return {
            "local_head": local_sha,
            "remote_sha": remote_sha,
            "ahead": ahead_infos,
            "ahead_count": len(ahead_infos),
            "behind_count": len(remote_set - local_set),
            "fast_forward": fast_forward,
            "diverged": not fast_forward,
            "remote_known": True,
        }

    def _collect_reachable_objects(self, start_sha: str, *, exclude: set[str] | None = None) -> set[str]:
        seen: set[str] = set()
        shallow = set(self.read_shallow())
        stack = [start_sha]
        while stack:
            sha = stack.pop()
            if sha in seen:
                continue
            if exclude is not None and sha in exclude:
                continue
            if not self.has_object(sha):
                if exclude is not None:
                    raise GitError("upstream_object_missing", sha[:8])
                raise GitError("missing_object_for_push", sha[:8])
            obj_type, data = self.read_object(sha)
            seen.add(sha)
            if obj_type == "commit":
                info = parse_commit(sha, data)
                stack.append(info.tree)
                if sha not in shallow:
                    stack.extend(info.parents)
            elif obj_type == "tree":
                for mode, _name, child_sha in parse_tree(data):
                    if mode == "160000":
                        raise GitError("unsupported_submodule", _name)
                    stack.append(child_sha)
        return seen

    def pack_for_push(self, new_sha: str, old_sha: str) -> tuple[bytes, int]:
        if not _SHA_RE.fullmatch(new_sha) or not _SHA_RE.fullmatch(old_sha):
            raise GitError("invalid_ref")
        if old_sha == new_sha:
            raise GitError("nothing_to_push")
        if not self.has_object(new_sha):
            raise GitError("missing_object_for_push", new_sha[:8])
        exclude = self._collect_reachable_objects(old_sha) if old_sha != _ZERO_SHA else set()
        include = self._collect_reachable_objects(new_sha, exclude=exclude)
        if not include:
            raise GitError("nothing_to_push")
        objects: list[tuple[str, bytes]] = []
        for sha in sorted(include):
            obj_type, data = self.read_object(sha)
            objects.append((obj_type, data))
        return build_pack(objects), len(objects)

    def status(self) -> dict[str, Any]:
        _, head_sha = self.head_state()
        head_sha = head_sha or ""
        tracked = {
            path: (mode, sha)
            for path, (mode, sha) in (self.tree_files(head_sha).items() if head_sha else {})
            if mode in _BLOB_MODES
        }
        on_disk, ignore_rules = self._scan_worktree()
        modified: list[str] = []
        deleted: list[str] = []
        untracked: list[str] = []
        for path in sorted(tracked):
            mode, sha = tracked[path]
            if path not in on_disk:
                deleted.append(path)
            elif on_disk[path] != (mode, sha):
                modified.append(path)
        for path in sorted(on_disk):
            if path in tracked:
                continue
            if is_ignored(path, ignore_rules):
                continue
            untracked.append(path)
        return {
            "clean": not (modified or deleted or untracked),
            "modified": modified,
            "deleted": deleted,
            "untracked": untracked,
            "head": head_sha,
        }

    # -- diff --------------------------------------------------------------

    @staticmethod
    def _diff_file(path: str, old: bytes | None, new: bytes | None) -> str:
        header = f"diff --git a/{path} b/{path}\n"
        if old is None and new is None:
            return ""
        old_is_binary = old is not None and b"\x00" in old[:8000]
        new_is_binary = new is not None and b"\x00" in new[:8000]
        if old_is_binary or new_is_binary:
            return header + f"Binary files a/{path} and b/{path} differ\n"
        try:
            old_text = old.decode("utf-8") if old is not None else ""
            new_text = new.decode("utf-8") if new is not None else ""
        except UnicodeDecodeError:
            return header + f"Binary files a/{path} and b/{path} differ\n"
        fromfile = f"a/{path}" if old is not None else "/dev/null"
        tofile = f"b/{path}" if new is not None else "/dev/null"
        lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=fromfile,
                tofile=tofile,
                lineterm="\n",
            )
        )
        if not lines:
            return ""
        return header + "".join(lines)

    def _tree_contents(self, rev: str) -> dict[str, bytes]:
        sha = self.resolve_ref(rev)
        out: dict[str, bytes] = {}
        for path, (mode, blob_sha) in self.tree_files(sha).items():
            if mode in _BLOB_MODES:
                out[path] = self.read_blob_text(blob_sha)
        return out

    def _worktree_contents(self) -> dict[str, bytes]:
        files, _ = self._scan_worktree()
        out: dict[str, bytes] = {}
        for rel in files:
            try:
                out[rel] = (self.root / rel).read_bytes()
            except OSError:
                continue
        return out

    def diff(self, rev_a: str | None = None, rev_b: str | None = None, *, path: str | None = None) -> str:
        if path is not None:
            self._validate_worktree_path(path)
        if rev_a is None and rev_b is None:
            left = self._tree_contents("HEAD")
            right = self._worktree_contents()
        elif rev_b is None:
            left = self._tree_contents(rev_a) if rev_a != "WORKTREE" else self._worktree_contents()
            right = self._worktree_contents()
        else:
            left = self._tree_contents(rev_a)
            right = self._tree_contents(rev_b)
        chunks: list[str] = []
        for rel in sorted(set(left) | set(right)):
            if path is not None and rel != path:
                continue
            if left.get(rel) == right.get(rel):
                continue
            chunks.append(self._diff_file(rel, left.get(rel), right.get(rel)))
        return "".join(chunks)

    # -- integrity ---------------------------------------------------------

    def verify(self) -> dict[str, int]:
        """Parse every loose commit/tree and confirm HEAD connectivity."""

        counts = {"commit": 0, "tree": 0, "blob": 0, "tag": 0}
        objects_dir = self.git_dir / "objects"
        if not objects_dir.is_dir():
            raise GitError("missing_object_store")
        shallow = set(self.read_shallow())
        for prefix_dir in sorted(objects_dir.iterdir()):
            if not prefix_dir.is_dir() or len(prefix_dir.name) != 2:
                continue
            for obj in sorted(prefix_dir.iterdir()):
                sha = prefix_dir.name + obj.name
                obj_type, data = self.read_object(sha)
                if obj_type == "commit":
                    info = parse_commit(sha, data)
                    if not self.has_object(info.tree):
                        raise GitError("missing_tree")
                    for parent in info.parents:
                        if not self.has_object(parent) and sha not in shallow:
                            raise GitError("missing_parent")
                elif obj_type == "tree":
                    for mode, _name, child_sha in parse_tree(data):
                        if not self.has_object(child_sha):
                            raise GitError("missing_tree_entry")
                counts[obj_type] = counts.get(obj_type, 0) + 1
        _, head_sha = self.head_state()
        if not head_sha:
            raise GitError("missing_head")
        files = self.tree_files(head_sha)
        for _path, (mode, sha) in files.items():
            if mode in _BLOB_MODES and not self.has_object(sha):
                raise GitError("missing_blob")
        counts["head_files"] = len(files)
        return counts


# -- clone installation steps ---------------------------------------------


def install_pack(
    staging_repo_dir: Path,
    *,
    url: str,
    plan: FetchPlan,
    pack_bytes: bytes,
    shallow_after: list[str],
) -> dict[str, int]:
    """Parse + verify the pack, then write objects/refs/config into staging."""

    objects = parse_pack(pack_bytes)
    if plan.head_commit not in objects and not _SHA_RE.fullmatch(plan.head_commit):
        raise GitError("pack_missing_head")
    if plan.head_commit not in objects:
        raise GitError("pack_missing_head")
    repo = GitRepo(staging_repo_dir)
    for sha, (obj_type, data) in objects.items():
        if obj_type == "commit":
            parse_commit(sha, data)
        elif obj_type == "tree":
            parse_tree(data)
        written = repo.write_object(obj_type, data)
        if written != sha:
            raise GitError("object_hash_mismatch")
    repo.write_config(url, plan.branch)
    repo.set_head_symref(f"refs/heads/{plan.branch}")
    repo.write_ref(f"refs/heads/{plan.branch}", plan.head_commit)
    for name, sha in sorted(plan.refs.items()):
        if name.endswith("^{}") or sha == _ZERO_SHA:
            continue
        if name.startswith("refs/heads/"):
            branch_name = name[len("refs/heads/") :]
            repo.write_ref(f"refs/remotes/origin/{branch_name}", sha)
        elif name.startswith("refs/tags/"):
            if repo.has_object(sha):
                repo.write_ref(name, sha)
    repo.write_ref(f"refs/remotes/origin/{plan.branch}", plan.head_commit)
    if plan.depth is not None:
        shallow_set = sorted(set(shallow_after) | set(plan.refs.values()))
        repo.write_shallow(shallow_after if shallow_after else shallow_set)
    counts = repo.verify()
    return counts


def staging_repo_complete(staging_repo_dir: Path) -> bool:
    """True when a previously fetched staging repo can be resumed without network."""

    try:
        repo = GitRepo(staging_repo_dir)
        if not (staging_repo_dir / ".git" / "config").is_file():
            return False
        _, head_sha = repo.head_state()
        if not head_sha:
            return False
        repo.verify()
        return True
    except (GitError, OSError):
        return False
