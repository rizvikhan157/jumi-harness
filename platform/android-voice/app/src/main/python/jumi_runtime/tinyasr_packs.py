"""TinyASR offline ASR packs: download-on-demand, verified, one at a time.

Model source: `dkaraush/tinyasr` at commit
`c2e03f26442ab2e4b9e14c3919a85eede2f86d84` (Apache-2.0, including the model
files in `models/`). Only the three locked packs are registered here:

  * bn -> models/bn.tzf.gz          (Bengali,  35,834,382 bytes)
  * en -> models/en-ru-uk.tzf.gz    (English,  33,400,935 bytes)
  * hi -> models/hi-mr-ur.tzf.gz    (Hindi,    31,845,599 bytes)

Honest bounds:

  * The packs are NOT bundled in the APK and are not committed here. They are
    downloaded on demand only after explicit permission + confirmation, with
    the exact size and SHA-256 verified before the file is accepted. A
    missing, unverified or corrupt pack fails closed with a clear
    unavailable state; a rejected download keeps nothing (no partial file).
  * Only bn / en / hi selection is allowed. Another language inside a
    multi-language pack (ru, uk, mr, ur, ...) is refused as
    ``language_not_supported`` - the language scope is locked.
  * One pack is active at a time; loading another replaces it.
  * There is NO network ASR fallback and no cloud speech service anywhere in
    this module or its callers.
  * The TinyASR native inference core is Rust and is not built in this repo's
    CI, so the engine seam fails closed with ``tinyasr_engine_unavailable``.
    Jumi's shipped on-device engine (JumiAsr / sherpa-onnx for the bundled
    bn assets) is unchanged; this module owns the pack lifecycle only.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

TINYASR_COMMIT = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
TINYASR_SOURCE_URL = (
    "https://github.com/dkaraush/tinyasr/tree/" + TINYASR_COMMIT + "/models"
)
TINYASR_LICENSE = "Apache-2.0"

#: Upper bound for one pack (largest registered pack is ~34 MiB).
MAX_PACK_BYTES = 64 * 1024 * 1024
_READ_CHUNK = 64 * 1024


@dataclass(frozen=True)
class PackSpec:
    lang: str
    file: str
    size_bytes: int
    sha256: str
    label: str
    pack_languages: tuple[str, ...]

    @property
    def url(self) -> str:
        return (
            "https://raw.githubusercontent.com/dkaraush/tinyasr/"
            + TINYASR_COMMIT
            + "/models/"
            + self.file
        )


PACKS: dict[str, PackSpec] = {
    "bn": PackSpec(
        lang="bn",
        file="bn.tzf.gz",
        size_bytes=35_834_382,
        sha256="acf676cdf33b97072f83224a5af7af105f1a4d86d7e448b6a4afc5d387cba791",
        label="Bengali",
        pack_languages=("bn",),
    ),
    "en": PackSpec(
        lang="en",
        file="en-ru-uk.tzf.gz",
        size_bytes=33_400_935,
        sha256="5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53",
        label="English",
        pack_languages=("en", "ru", "uk"),
    ),
    "hi": PackSpec(
        lang="hi",
        file="hi-mr-ur.tzf.gz",
        size_bytes=31_845_599,
        sha256="5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840",
        label="Hindi",
        pack_languages=("hi", "mr", "ur"),
    ),
}

#: Locked language scope - only these three pack ids can ever be selected.
SUPPORTED_PACK_IDS: tuple[str, ...] = ("bn", "en", "hi")

#: The TinyASR Rust inference core is not built in this repo's CI.
TINYASR_ENGINE_SEATED = False
_REASON_ENGINE = "tinyasr_engine_unavailable"


def resolve_pack(language: Any) -> str | None:
    """Map a requested language tag to one of the three allowed pack ids.

    Accepts tags such as ``bn``, ``bn-BD``, ``en_US``, ``hi-IN``. Any other
    language - including languages stored inside a multi-language pack file
    (ru, uk, mr, ur) - returns None so the caller fails closed.
    """
    if not isinstance(language, str):
        return None
    tag = language.strip().lower().replace("_", "-")
    if not tag:
        return None
    primary = tag.split("-", 1)[0]
    if primary in PACKS:
        return primary
    return None


def engine_status() -> dict[str, Any]:
    """Honest status of the TinyASR inference seam."""
    return {
        "seated": False,
        "reason": _REASON_ENGINE,
        "note": (
            "Pack registry, permission-gated download, size+SHA-256 verification "
            "and one-pack loader are seated. The TinyASR native engine (Rust) is "
            "not built in this repo; JumiAsr remains the on-device engine."
        ),
    }


def require_engine() -> dict[str, Any]:
    """Fail-closed engine seam: inference cannot run until the core is seated."""
    if TINYASR_ENGINE_SEATED:
        return {"ok": True, "reason": "ok"}
    return {"ok": False, "reason": _REASON_ENGINE, "seeded_modules": []}


def _default_transport(url: str, max_bytes: int) -> bytes:
    """Validated https GET, hard-capped. Only reached after explicit consent."""
    from .tools import open_validated_https

    with open_validated_https(
        url, headers={"User-Agent": "Jumi-TinyASR-Pack/1.0"}, timeout=20
    ) as response:
        return response.read(max_bytes + 1)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_READ_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class TinyAsrPackStore:
    """Download-on-demand pack store with size + SHA-256 verification.

    The store directory is host-chosen (app-private on the phone). Nothing is
    written for a pack that fails verification and no partial file survives a
    rejected download. ``transport`` is injectable so tests never touch the
    network; the default transport is the existing validated https opener and
    only runs when both permission flags are set.
    """

    def __init__(
        self,
        root: Any,
        *,
        transport: Callable[[str, int], bytes] | None = None,
    ) -> None:
        self._root = Path(str(root))
        self._transport = transport if callable(transport) else _default_transport
        self._active: str = ""

    # -- paths ---------------------------------------------------------------

    def _pack_path(self, pack_id: str) -> Path | None:
        spec = PACKS.get(pack_id)
        if spec is None:
            return None
        root = self._root.resolve() if self._root.exists() else self._root
        target = root / spec.file
        if self._root.exists() and not target.parent == self._root.resolve():
            return None
        return target

    # -- verification --------------------------------------------------------

    def state(self, pack_id: Any) -> str:
        """One of: ``unsupported``, ``missing``, ``verified``, ``corrupt``."""
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return "unsupported"
        spec = PACKS[pack_id]
        path = self._pack_path(pack_id)
        if path is None or not path.is_file() or path.is_symlink():
            return "missing"
        try:
            if path.stat().st_size != spec.size_bytes:
                return "corrupt"
            if _sha256_file(path) != spec.sha256:
                return "corrupt"
        except OSError:
            return "corrupt"
        return "verified"

    def verify(self, pack_id: Any) -> dict[str, Any]:
        """Verify one installed pack. A corrupt file is removed (nothing kept)."""
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return {"ok": False, "reason": "language_pack_not_allowed",
                    "pack_id": str(pack_id or ""), "removed": False}
        spec = PACKS[pack_id]
        path = self._pack_path(pack_id)
        if path is None or not path.is_file() or path.is_symlink():
            return {"ok": False, "reason": "pack_missing", "pack_id": pack_id,
                    "removed": False}
        removed = False
        try:
            size = path.stat().st_size
            if size != spec.size_bytes:
                path.unlink()
                removed = True
                if self._active == pack_id:
                    self._active = ""
                return {"ok": False, "reason": "pack_size_mismatch", "pack_id": pack_id,
                        "removed": True, "expected_bytes": spec.size_bytes, "bytes": size}
            digest = _sha256_file(path)
            if digest != spec.sha256:
                path.unlink()
                removed = True
                if self._active == pack_id:
                    self._active = ""
                return {"ok": False, "reason": "pack_hash_mismatch", "pack_id": pack_id,
                        "removed": True, "expected_sha256": spec.sha256, "sha256": digest}
        except OSError:
            return {"ok": False, "reason": "pack_unreadable", "pack_id": pack_id,
                    "removed": removed}
        return {"ok": True, "reason": "ok", "pack_id": pack_id,
                "bytes": spec.size_bytes, "sha256": spec.sha256}

    # -- install -------------------------------------------------------------

    def _install_bytes(self, pack_id: str, data: Any) -> dict[str, Any]:
        spec = PACKS[pack_id]
        if not isinstance(data, (bytes, bytearray)):
            return {"ok": False, "reason": "download_failed", "installed": False,
                    "pack_id": pack_id}
        payload = bytes(data)
        if len(payload) > MAX_PACK_BYTES:
            return {"ok": False, "reason": "pack_too_large", "installed": False,
                    "pack_id": pack_id}
        if len(payload) != spec.size_bytes:
            return {"ok": False, "reason": "pack_size_mismatch", "installed": False,
                    "pack_id": pack_id, "expected_bytes": spec.size_bytes,
                    "bytes": len(payload)}
        digest = hashlib.sha256(payload).hexdigest()
        if digest != spec.sha256:
            return {"ok": False, "reason": "pack_hash_mismatch", "installed": False,
                    "pack_id": pack_id, "expected_sha256": spec.sha256, "sha256": digest}
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            root = self._root.resolve(strict=True)
        except OSError:
            return {"ok": False, "reason": "pack_store_unavailable", "installed": False,
                    "pack_id": pack_id}
        target = root / spec.file
        tmp = root / (spec.file + ".part")
        try:
            with tmp.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            return {"ok": False, "reason": "pack_write_failed", "installed": False,
                    "pack_id": pack_id}
        return {"ok": True, "reason": "ok", "installed": True, "pack_id": pack_id,
                "bytes": spec.size_bytes, "sha256": spec.sha256}

    def install_bytes(
        self,
        pack_id: Any,
        data: Any,
        *,
        permission_granted: bool = False,
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Install from already-fetched bytes. Requires explicit consent flags."""
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return {"ok": False, "reason": "language_pack_not_allowed",
                    "installed": False, "pack_id": str(pack_id or "")}
        if permission_granted is not True or user_confirmed is not True:
            return {"ok": False, "reason": "download_permission_required",
                    "installed": False, "pack_id": pack_id}
        return self._install_bytes(pack_id, data)

    def download(
        self,
        pack_id: Any,
        *,
        permission_granted: bool = False,
        user_confirmed: bool = False,
        fetch: Callable[[str, int], bytes] | None = None,
    ) -> dict[str, Any]:
        """Download-on-demand: explicit consent first, then size + hash verify.

        With no consent nothing is fetched or written. A rejected download
        leaves no final and no partial file.
        """
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return {"ok": False, "reason": "language_pack_not_allowed",
                    "installed": False, "fetched": False, "pack_id": str(pack_id or "")}
        if permission_granted is not True or user_confirmed is not True:
            return {"ok": False, "reason": "download_permission_required",
                    "installed": False, "fetched": False, "pack_id": pack_id}
        if self.state(pack_id) == "verified":
            return {"ok": True, "reason": "already_installed", "installed": True,
                    "fetched": False, "pack_id": pack_id}
        spec = PACKS[pack_id]
        transport = fetch if callable(fetch) else self._transport
        try:
            data = transport(spec.url, MAX_PACK_BYTES)
        except Exception as exc:  # noqa: BLE001 - fail closed, nothing kept
            return {"ok": False, "reason": "download_failed:%s" % type(exc).__name__,
                    "installed": False, "fetched": True, "pack_id": pack_id}
        result = self._install_bytes(pack_id, data)
        result["fetched"] = True
        return result

    # -- lazy single-pack load ----------------------------------------------

    def load(self, pack_id: Any) -> dict[str, Any]:
        """Verify and make ONE pack active; loading another replaces it."""
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return {"ok": False, "reason": "language_pack_not_allowed",
                    "pack_id": str(pack_id or ""), "active": self._active,
                    "only_one_active": True}
        verified = self.verify(pack_id)
        if not verified.get("ok"):
            return {"ok": False, "reason": verified.get("reason", "pack_unverified"),
                    "pack_id": pack_id, "active": self._active,
                    "only_one_active": True,
                    "next_step": "Download the %s voice pack from Jumi voice settings."
                    % PACKS[pack_id].label}
        self._active = pack_id
        spec = PACKS[pack_id]
        return {"ok": True, "reason": "ok", "pack_id": pack_id, "active": pack_id,
                "only_one_active": True, "path": str(self._pack_path(pack_id)),
                "bytes": spec.size_bytes, "sha256": spec.sha256}

    def unload(self) -> None:
        self._active = ""

    @property
    def active(self) -> str:
        return self._active

    def remove(self, pack_id: Any) -> dict[str, Any]:
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return {"ok": False, "reason": "language_pack_not_allowed", "removed": False}
        path = self._pack_path(pack_id)
        if path is None or not path.is_file():
            return {"ok": False, "reason": "pack_missing", "removed": False}
        try:
            path.unlink()
        except OSError:
            return {"ok": False, "reason": "pack_remove_failed", "removed": False}
        if self._active == pack_id:
            self._active = ""
        return {"ok": True, "reason": "ok", "removed": True}

    def status(self) -> dict[str, Any]:
        packs: dict[str, dict[str, Any]] = {}
        for pack_id in SUPPORTED_PACK_IDS:
            spec = PACKS[pack_id]
            state = self.state(pack_id)
            packs[pack_id] = {
                "lang": spec.lang,
                "label": spec.label,
                "file": spec.file,
                "size_bytes": spec.size_bytes,
                "sha256": spec.sha256,
                "source_url": spec.url,
                "state": state,
                "installed": state == "verified",
                "active": self._active == pack_id and state == "verified",
            }
        return {
            "supported": list(SUPPORTED_PACK_IDS),
            "bundled_in_apk": False,
            "network_asr_fallback": False,
            "cloud_speech": False,
            "one_pack_active_at_a_time": True,
            "active": self._active if self.state(self._active) == "verified" else "",
            "installed": [p for p in SUPPORTED_PACK_IDS if self.state(p) == "verified"],
            "packs": packs,
            "engine": engine_status(),
            "license": TINYASR_LICENSE,
            "source_commit": TINYASR_COMMIT,
        }
