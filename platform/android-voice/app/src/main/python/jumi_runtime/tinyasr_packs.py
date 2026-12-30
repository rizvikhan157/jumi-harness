"""TinyASR offline ASR packs + engine status: download-on-demand, verified.

Source: `dkaraush/tinyasr` at commit
`c2e03f26442ab2e4b9e14c3919a85eede2f86d84` (Apache-2.0, including the model
files in `models/`). Only the three locked language packs are registered:

  * bn -> models/bn.tzf.gz          (Bengali,  35,834,382 bytes)
  * en -> models/en-ru-uk.tzf.gz    (English,  33,400,935 bytes)
  * hi -> models/hi-mr-ur.tzf.gz    (Hindi,    31,845,599 bytes)

Decoding also needs the Silero VAD ONNX model the TinyASR recognizer loads
(`models/silero_vad.onnx.gz`, 1,936,861 bytes) - it is downloaded with the
first pack, size + SHA-256 verified the same way, and stored beside the packs.

The TinyASR native engine is seated: `rust/jumi-tinyasr` builds the arm64
`libjumi_tinyasr.so` (JNI + C ABI wrapper over the pinned crate) and the
Kotlin `TinyAsrEngine` decodes PCM through it. This module owns the pack
lifecycle and the honest engine status; it never decodes audio itself.

Honest bounds:

  * Packs and VAD are NOT bundled in the APK and are not committed here. They
    are downloaded on demand only after explicit permission + confirmation,
    with the exact size and SHA-256 verified before a file is accepted. A
    missing, unverified or corrupt pack fails closed with a clear unavailable
    state; a rejected download keeps nothing (no partial file).
  * Only bn / en / hi selection is allowed. Another language inside a
    multi-language pack (ru, uk, mr, ur, ...) is refused as
    ``language_not_supported`` - the language scope is locked.
  * One pack is active at a time; loading another replaces it.
  * There is NO network ASR fallback and no cloud speech service anywhere in
    this module or its callers. The existing JumiAsr engine may run only as a
    clearly-labelled local fallback when the TinyASR pack/library is absent.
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

#: Jumi wrapper ABI version (tinyasr API version * 100 + wrapper version).
TINYASR_WRAPPER_API = 1001
TINYASR_PROVIDER = "tinyasr"


@dataclass(frozen=True)
class PackSpec:
    lang: str
    file: str
    size_bytes: int
    sha256: str
    label: str
    pack_languages: tuple[str, ...]
    #: Measured decompressed .tzf size (peak-storage estimate input).
    extracted_bytes: int = 0

    @property
    def url(self) -> str:
        return (
            "https://raw.githubusercontent.com/dkaraush/tinyasr/"
            + TINYASR_COMMIT
            + "/models/"
            + self.file
        )


@dataclass(frozen=True)
class VadSpec:
    file: str
    size_bytes: int
    sha256: str
    extracted_bytes: int = 0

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
        extracted_bytes=40_115_488,
    ),
    "en": PackSpec(
        lang="en",
        file="en-ru-uk.tzf.gz",
        size_bytes=33_400_935,
        sha256="5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53",
        label="English",
        pack_languages=("en", "ru", "uk"),
        extracted_bytes=38_257_705,
    ),
    "hi": PackSpec(
        lang="hi",
        file="hi-mr-ur.tzf.gz",
        size_bytes=31_845_599,
        sha256="5f537351717b1770462a9d5b5c073e02a8f861b7610afcf517f7b7127cff3840",
        label="Hindi",
        pack_languages=("hi", "mr", "ur"),
        extracted_bytes=42_916_681,
    ),
}

VAD_ASSET = VadSpec(
    file="silero_vad.onnx.gz",
    size_bytes=1_936_861,
    sha256="4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
    extracted_bytes=2_204_103,
)

#: Locked language scope - only these three pack ids can ever be selected.
SUPPORTED_PACK_IDS: tuple[str, ...] = ("bn", "en", "hi")

#: The native TinyASR engine wrapper is seated in rust/jumi-tinyasr.
TINYASR_ENGINE_SEATED = True

_REASON_ENGINE = "tinyasr_engine_unavailable"
_REASON_LIBRARY = "tinyasr_native_library_missing"
_REASON_PACK = "tinyasr_pack_missing"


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


def engine_status(
    *,
    pack_ready: bool = False,
    native_library_present: bool = True,
) -> dict[str, Any]:
    """Honest TinyASR engine status.

    ``ready`` is True only when the wrapper is seated, the native library is
    present in the build and a verified pack (+ VAD) is installed. Otherwise
    the reason names what is missing; the engine is never reported ready
    without both.
    """
    if not native_library_present:
        return {
            "seated": True,
            "ready": False,
            "reason": _REASON_LIBRARY,
            "provider": TINYASR_PROVIDER,
            "wrapper_api": TINYASR_WRAPPER_API,
            "note": "libjumi_tinyasr.so is absent from this build; the existing "
                    "JumiAsr engine may run only as a labelled fallback.",
        }
    if not pack_ready:
        return {
            "seated": True,
            "ready": False,
            "reason": _REASON_PACK,
            "provider": TINYASR_PROVIDER,
            "wrapper_api": TINYASR_WRAPPER_API,
            "note": "No verified TinyASR pack is installed; download a bn/en/hi "
                    "pack first.",
        }
    return {
        "seated": True,
        "ready": True,
        "reason": "ok",
        "provider": TINYASR_PROVIDER,
        "wrapper_api": TINYASR_WRAPPER_API,
        "note": "TinyASR wrapper + verified pack present; decode runs on-device.",
    }


def require_engine(
    *,
    pack_ready: bool = False,
    native_library_present: bool = True,
) -> dict[str, Any]:
    """Fail-closed engine seam; ok only when library and verified pack exist."""
    status = engine_status(
        pack_ready=pack_ready, native_library_present=native_library_present
    )
    if status["ready"]:
        return {"ok": True, "reason": "ok", "provider": TINYASR_PROVIDER}
    return {"ok": False, "reason": status["reason"], "provider": ""}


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

    A pack download also installs the shared Silero VAD asset (verified the
    same way); if the VAD download fails, a pack installed by the same call is
    removed again so nothing partial is kept.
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

    def _asset_path(self, filename: str) -> Path | None:
        root = self._root.resolve() if self._root.exists() else self._root
        target = root / filename
        if self._root.exists() and target.parent != self._root.resolve():
            return None
        return target

    def _pack_path(self, pack_id: str) -> Path | None:
        spec = PACKS.get(pack_id)
        if spec is None:
            return None
        return self._asset_path(spec.file)

    @property
    def vad_asset(self) -> VadSpec:
        return VAD_ASSET

    @property
    def root(self) -> Path:
        return self._root

    # -- verification --------------------------------------------------------

    @staticmethod
    def _verify_asset(path: Path | None, size: int, sha256: str) -> str:
        """Returns ``missing`` / ``corrupt`` / ``verified``."""
        if path is None or not path.is_file() or path.is_symlink():
            return "missing"
        try:
            if path.stat().st_size != size:
                return "corrupt"
            if _sha256_file(path) != sha256:
                return "corrupt"
        except OSError:
            return "corrupt"
        return "verified"

    def state(self, pack_id: Any) -> str:
        """One of: ``unsupported``, ``missing``, ``verified``, ``corrupt``."""
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return "unsupported"
        spec = PACKS[pack_id]
        return self._verify_asset(self._pack_path(pack_id), spec.size_bytes, spec.sha256)

    def vad_state(self) -> str:
        return self._verify_asset(
            self._asset_path(VAD_ASSET.file), VAD_ASSET.size_bytes, VAD_ASSET.sha256
        )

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

    def verify_vad(self) -> dict[str, Any]:
        path = self._asset_path(VAD_ASSET.file)
        try:
            size = path.stat().st_size if path is not None and path.is_file() else -1
            if path is None or not path.is_file() or path.is_symlink():
                return {"ok": False, "reason": "vad_missing", "removed": False}
            if size != VAD_ASSET.size_bytes:
                path.unlink()
                return {"ok": False, "reason": "vad_size_mismatch", "removed": True}
            if _sha256_file(path) != VAD_ASSET.sha256:
                path.unlink()
                return {"ok": False, "reason": "vad_hash_mismatch", "removed": True}
        except OSError:
            return {"ok": False, "reason": "vad_unreadable", "removed": False}
        return {"ok": True, "reason": "ok", "removed": False}

    # -- install -------------------------------------------------------------

    def _install_asset(
        self, filename: str, size: int, sha256: str, data: Any, *, label: str
    ) -> dict[str, Any]:
        if not isinstance(data, (bytes, bytearray)):
            return {"ok": False, "reason": "download_failed", "installed": False}
        payload = bytes(data)
        if len(payload) > MAX_PACK_BYTES:
            return {"ok": False, "reason": f"{label}_too_large", "installed": False}
        if len(payload) != size:
            return {"ok": False, "reason": f"{label}_size_mismatch", "installed": False,
                    "expected_bytes": size, "bytes": len(payload)}
        digest = hashlib.sha256(payload).hexdigest()
        if digest != sha256:
            return {"ok": False, "reason": f"{label}_hash_mismatch", "installed": False,
                    "expected_sha256": sha256, "sha256": digest}
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            root = self._root.resolve(strict=True)
        except OSError:
            return {"ok": False, "reason": "pack_store_unavailable", "installed": False}
        target = root / filename
        tmp = root / (filename + ".part")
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
            return {"ok": False, "reason": "pack_write_failed", "installed": False}
        return {"ok": True, "reason": "ok", "installed": True,
                "bytes": size, "sha256": sha256}

    def _install_bytes(self, pack_id: str, data: Any) -> dict[str, Any]:
        spec = PACKS[pack_id]
        result = self._install_asset(spec.file, spec.size_bytes, spec.sha256, data, label="pack")
        result["pack_id"] = pack_id
        return result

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
        """Download-on-demand: consent first, then size + hash verify pack + VAD.

        With no consent nothing is fetched or written. A rejected download
        leaves no final and no partial file. If the VAD asset fails after a
        new pack was written by this call, that pack is removed again.
        """
        if not isinstance(pack_id, str) or pack_id not in PACKS:
            return {"ok": False, "reason": "language_pack_not_allowed",
                    "installed": False, "fetched": False, "pack_id": str(pack_id or "")}
        if permission_granted is not True or user_confirmed is not True:
            return {"ok": False, "reason": "download_permission_required",
                    "installed": False, "fetched": False, "pack_id": pack_id}
        already_pack = self.state(pack_id) == "verified"
        already_vad = self.vad_state() == "verified"
        if already_pack and already_vad:
            return {"ok": True, "reason": "already_installed", "installed": True,
                    "fetched": False, "pack_id": pack_id}
        spec = PACKS[pack_id]
        transport = fetch if callable(fetch) else self._transport
        if not already_pack:
            try:
                pack_data = transport(spec.url, MAX_PACK_BYTES)
            except Exception as exc:  # noqa: BLE001 - fail closed, nothing kept
                return {"ok": False, "reason": "download_failed:%s" % type(exc).__name__,
                        "installed": False, "fetched": True, "pack_id": pack_id}
            packed = self._install_bytes(pack_id, pack_data)
            if not packed.get("ok"):
                packed["fetched"] = True
                return packed
        if not already_vad:
            try:
                vad_data = transport(VAD_ASSET.url, MAX_PACK_BYTES)
            except Exception as exc:  # noqa: BLE001
                if not already_pack:
                    self.remove(pack_id)
                return {"ok": False,
                        "reason": "vad_download_failed:%s" % type(exc).__name__,
                        "installed": False, "fetched": True, "pack_id": pack_id}
            vad_result = self._install_asset(
                VAD_ASSET.file, VAD_ASSET.size_bytes, VAD_ASSET.sha256, vad_data,
                label="vad",
            )
            if not vad_result.get("ok"):
                if not already_pack:
                    self.remove(pack_id)
                return {"ok": False, "reason": str(vad_result.get("reason")),
                        "installed": False, "fetched": True, "pack_id": pack_id}
        return {"ok": True, "reason": "ok", "installed": True,
                "fetched": not already_pack or not already_vad, "pack_id": pack_id,
                "bytes": spec.size_bytes, "sha256": spec.sha256}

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
        vad = self.verify_vad()
        if not vad.get("ok"):
            return {"ok": False, "reason": str(vad.get("reason") or "vad_missing"),
                    "pack_id": pack_id, "active": self._active,
                    "only_one_active": True,
                    "next_step": "Download the %s voice pack again from Jumi voice "
                                 "settings (it includes the VAD model)."
                                 % PACKS[pack_id].label}
        self._active = pack_id
        spec = PACKS[pack_id]
        return {"ok": True, "reason": "ok", "pack_id": pack_id, "active": pack_id,
                "only_one_active": True, "path": str(self._pack_path(pack_id)),
                "vad_path": str(self._asset_path(VAD_ASSET.file)),
                "bytes": spec.size_bytes, "sha256": spec.sha256,
                "vad_sha256": VAD_ASSET.sha256}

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

    def cleanup_temp(self) -> list[str]:
        """Delete leftover ``*.part`` files from interrupted downloads."""
        removed: list[str] = []
        if not self._root.is_dir():
            return removed
        try:
            for child in sorted(self._root.iterdir()):
                if child.is_file() and child.name.endswith(".part"):
                    try:
                        child.unlink()
                        removed.append(child.name)
                    except OSError:
                        pass
        except OSError:
            pass
        return removed

    def installed_pack_ids(self) -> list[str]:
        return [p for p in SUPPORTED_PACK_IDS if self.state(p) == "verified"]

    def status(self, *, native_library_present: bool = True) -> dict[str, Any]:
        packs: dict[str, dict[str, Any]] = {}
        for pack_id in SUPPORTED_PACK_IDS:
            spec = PACKS[pack_id]
            state = self.state(pack_id)
            packs[pack_id] = {
                "lang": spec.lang,
                "label": spec.label,
                "file": spec.file,
                "size_bytes": spec.size_bytes,
                "extracted_bytes": spec.extracted_bytes,
                "sha256": spec.sha256,
                "source_url": spec.url,
                "state": state,
                "installed": state == "verified",
                "active": self._active == pack_id and state == "verified",
            }
        installed = [p for p in SUPPORTED_PACK_IDS if self.state(p) == "verified"]
        any_ready = bool(installed) and self.vad_state() == "verified"
        return {
            "supported": list(SUPPORTED_PACK_IDS),
            "bundled_in_apk": False,
            "network_asr_fallback": False,
            "cloud_speech": False,
            "one_pack_active_at_a_time": True,
            "active": self._active if self.state(self._active) == "verified" else "",
            "installed": installed,
            "packs": packs,
            "vad": {
                "file": VAD_ASSET.file,
                "size_bytes": VAD_ASSET.size_bytes,
                "extracted_bytes": VAD_ASSET.extracted_bytes,
                "sha256": VAD_ASSET.sha256,
                "state": self.vad_state(),
                "installed": self.vad_state() == "verified",
            },
            "engine": engine_status(
                pack_ready=any_ready,
                native_library_present=native_library_present,
            ),
            "license": TINYASR_LICENSE,
            "source_commit": TINYASR_COMMIT,
        }
