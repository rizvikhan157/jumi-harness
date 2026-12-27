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
import os
import re
import shutil
import struct
import tempfile
import time
import urllib.error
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


def parse_advertisement(body: bytes) -> AdvertisedRefs:
    reader = PktReader(body)
    first = reader.next()
    if first is None or not first.startswith(b"# service=git-upload-pack"):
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
    ) -> bytes:
        current = url
        carried_credential = credential
        for hop in range(self.max_redirects + 1):
            validate_https_target(current, allowed_hosts=GIT_ALLOWED_HOSTS)
            grant = None
            if self.egress is not None:
                grant = self.egress.authorize(current, purpose=purpose, workspace_id=workspace_id)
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
