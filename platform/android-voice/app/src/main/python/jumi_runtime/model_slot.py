"""Jumi^2 on-device model slot: owner-supplied weights, fail-closed load.

Audit finding this pass: `on_device_llm.OnDeviceLLM` already validates a
manifest and can check file size, SHA-256 and the GGUF header, and the
Kotlin host already wraps the vendored llama.cpp bridge as a `prompt -> str`
runner (`JumiLlamaNative` via `make_native_runner`) - but nothing bound the
two together for a Jumi^2 slot in app-private storage, and no license gate
existed. This module is that binding (original Jumi code).

Rules enforced here:

  * Owner-supplied weights live in ONE app-private `models/` directory the
    host passes in (on device: `context.filesDir/models`), beside a sidecar
    manifest `jumi2-slot.json` naming the Jumi^2 target model id, the bare
    `.gguf` filename, exact byte size, SHA-256, quant, license id and the
    license text file. A missing or invalid manifest is the honest
    `model_not_installed`, never a guess.
  * This module never downloads, bundles, fabricates or trains weights and
    never touches the network. It only *reads* the owner's files to verify
    them.
  * Load is fail-closed: the slot is ready only when the weights file
    exists (bare name, no symlink, inside the models directory), the exact
    size matches, the GGUF magic is present, the SHA-256 matches, the
    license text file exists, and the owner's recorded license acceptance
    matches (model id + SHA-256 + license id). Anything else reports
    `reason="model_not_installed"` plus a short `detail` code.
  * The owner acceptance is a separate explicit act (`accept_slot_license`,
    `confirmed=True` only), mirroring the skill catalog's install rule.
    Editing or swapping the weights breaks the binding (SHA-256 changes).
  * `build_model(runner_factory)` returns a ready `OnDeviceLLM` only when
    every check passed AND the host supplied a real runner factory (the
    native bridge). Without a runner the returned model proposes nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any, Callable

from .on_device_llm import OnDeviceLLM, has_gguf_header, is_jumi2_target

SLOT_MANIFEST_NAME = "jumi2-slot.json"
SLOT_ACCEPTANCE_NAME = "jumi2-slot-accepted.json"

#: Fixed honest token for every failed check (brief wording: fail-closed
#: "model not installed").
NOT_INSTALLED = "model_not_installed"

#: Sanity caps only - never a weight budget claim.
MAX_SLOT_MANIFEST_BYTES = 8 * 1024
MAX_SLOT_WEIGHT_BYTES = 8 * 1024 ** 3
MAX_FILENAME_CHARS = 120

_MANIFEST_KEYS = frozenset({
    "model_id", "filename", "size_bytes", "sha256", "license",
    "license_file", "quant",
})
_WEIGHT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.gguf$")
_LICENSE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(txt|md)$", re.IGNORECASE)
_LICENSE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_QUANTS = ("Q4_K_M", "Q4_0", "Q8_0")

#: Small in-process cache: (path, size, mtime_ns) -> sha256 hex. Hashing a
#: multi-GB file on every status call would be wasteful; a changed file
#: changes size or mtime_ns and misses the cache.
_SHA_CACHE: dict[tuple[str, int, int], str] = {}


class ModelSlotError(ValueError):
    """A slot manifest is malformed. Message is a fixed code."""


def _not_installed(detail: str) -> dict[str, Any]:
    return {"installed": False, "reason": NOT_INSTALLED, "detail": detail}


def _clean_models_dir(models_dir: Any) -> str:
    if isinstance(models_dir, os.PathLike):
        try:
            models_dir = os.fspath(models_dir)
        except TypeError:
            return ""
    if not isinstance(models_dir, str):
        return ""
    text = models_dir.strip()
    if not text or "\x00" in text:
        return ""
    return text


def validate_slot_manifest(data: Any) -> dict[str, Any]:
    """Return the normalized manifest or raise ModelSlotError(fixed code)."""
    if not isinstance(data, dict):
        raise ModelSlotError("manifest_invalid:not_object")
    extra = set(data) - _MANIFEST_KEYS
    if extra:
        raise ModelSlotError("manifest_invalid:unexpected_key")
    model_id = data.get("model_id")
    if not isinstance(model_id, str) or not is_jumi2_target(model_id.strip()):
        raise ModelSlotError("manifest_invalid:model_id")
    model_id = model_id.strip()
    filename = data.get("filename")
    if (
        not isinstance(filename, str)
        or not filename
        or len(filename) > MAX_FILENAME_CHARS
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or not _WEIGHT_NAME_RE.match(filename)
    ):
        raise ModelSlotError("manifest_invalid:filename")
    size_bytes = data.get("size_bytes")
    if (
        not isinstance(size_bytes, int)
        or isinstance(size_bytes, bool)
        or size_bytes <= 0
        or size_bytes > MAX_SLOT_WEIGHT_BYTES
    ):
        raise ModelSlotError("manifest_invalid:size_bytes")
    sha256 = data.get("sha256")
    if not isinstance(sha256, str) or not _SHA256_RE.match(sha256.strip().lower()):
        raise ModelSlotError("manifest_invalid:sha256")
    sha256 = sha256.strip().lower()
    license_id = data.get("license")
    if not isinstance(license_id, str) or not _LICENSE_ID_RE.match(license_id.strip()):
        raise ModelSlotError("manifest_invalid:license")
    license_id = license_id.strip()
    license_file = data.get("license_file")
    if (
        not isinstance(license_file, str)
        or len(license_file) > MAX_FILENAME_CHARS
        or "/" in license_file
        or "\\" in license_file
        or ".." in license_file
        or "\x00" in license_file
        or not _LICENSE_FILE_RE.match(license_file)
    ):
        raise ModelSlotError("manifest_invalid:license_file")
    quant = data.get("quant", "Q4_K_M")
    if not isinstance(quant, str) or quant not in _ALLOWED_QUANTS:
        raise ModelSlotError("manifest_invalid:quant")
    return {
        "model_id": model_id,
        "filename": filename,
        "size_bytes": int(size_bytes),
        "sha256": sha256,
        "license": license_id,
        "license_file": license_file,
        "quant": quant,
    }


def _read_manifest(models_dir: str) -> tuple[dict[str, Any] | None, str]:
    manifest_path = os.path.join(models_dir, SLOT_MANIFEST_NAME)
    if os.path.islink(manifest_path):
        return None, "manifest_symlink"
    if not os.path.isfile(manifest_path):
        return None, "manifest_missing"
    try:
        if os.stat(manifest_path).st_size > MAX_SLOT_MANIFEST_BYTES:
            return None, "manifest_invalid:too_large"
        with open(manifest_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None, "manifest_invalid:unreadable"
    try:
        return validate_slot_manifest(raw), "ok"
    except ModelSlotError as exc:
        return None, str(exc)


def _inside_dir(models_dir: str, name: str) -> str:
    """Resolved path of `name` inside `models_dir`, or "" when unsafe."""
    try:
        root = os.path.realpath(models_dir)
        candidate = os.path.join(models_dir, name)
        if os.path.islink(candidate):
            return ""
        resolved = os.path.realpath(candidate)
        if os.path.dirname(resolved) != root:
            return ""
        return resolved
    except OSError:
        return ""


def _sha256_cached(path: str, size: int, mtime_ns: int) -> str:
    key = (path, size, mtime_ns)
    cached = _SHA_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    if len(_SHA_CACHE) >= 8:
        _SHA_CACHE.clear()
    _SHA_CACHE[key] = value
    return value


def _acceptance_path(models_dir: str) -> str:
    return os.path.join(models_dir, SLOT_ACCEPTANCE_NAME)


def _acceptance_matches(models_dir: str, manifest: dict[str, Any]) -> bool:
    path = _acceptance_path(models_dir)
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    try:
        if os.stat(path).st_size > MAX_SLOT_MANIFEST_BYTES:
            return False
        with open(path, "r", encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    return (
        record.get("model_id") == manifest["model_id"]
        and record.get("sha256") == manifest["sha256"]
        and record.get("license") == manifest["license"]
    )


def inspect_slot(models_dir: Any, *, weight_paths_out: list | None = None) -> dict[str, Any]:
    """Run every fail-closed check. Metadata only; never returns weight bytes.

    `weight_paths_out`, when a list is supplied, receives the validated
    absolute weights path (only when every check passed) so callers never
    re-derive it from untrusted input.
    """
    directory = _clean_models_dir(models_dir)
    if not directory or not os.path.isdir(directory):
        return {**_not_installed("slot_dir_missing"), "model_id": "",
                "bytes": 0, "sha256_prefix": "", "license": "", "quant": ""}
    manifest, detail = _read_manifest(directory)
    if manifest is None:
        return {**_not_installed(detail), "model_id": "",
                "bytes": 0, "sha256_prefix": "", "license": "", "quant": ""}
    base = {
        "model_id": manifest["model_id"],
        "bytes": 0,
        "sha256_prefix": manifest["sha256"][:12],
        "license": manifest["license"],
        "quant": manifest["quant"],
    }

    def fail(detail_code: str) -> dict[str, Any]:
        return {**_not_installed(detail_code), **base}

    weights_path = _inside_dir(directory, manifest["filename"])
    if not weights_path or not os.path.isfile(weights_path):
        return fail("weights_missing")
    try:
        st = os.stat(weights_path)
    except OSError:
        return fail("weights_missing")
    if st.st_size != manifest["size_bytes"]:
        return fail("size_mismatch")
    if not has_gguf_header(weights_path):
        return fail("gguf_header_missing")
    try:
        digest = _sha256_cached(weights_path, st.st_size, st.st_mtime_ns)
    except OSError:
        return fail("weights_unreadable")
    if digest != manifest["sha256"]:
        return fail("hash_mismatch")
    license_path = _inside_dir(directory, manifest["license_file"])
    if not license_path or not os.path.isfile(license_path):
        return fail("license_file_missing")
    try:
        if os.stat(license_path).st_size <= 0:
            return fail("license_file_empty")
    except OSError:
        return fail("license_file_missing")
    if not _acceptance_matches(directory, manifest):
        return fail("license_not_accepted")
    if weight_paths_out is not None:
        weight_paths_out.append(weights_path)
    return {
        **base,
        "bytes": st.st_size,
        "installed": True,
        "reason": "ok",
        "detail": "ok",
    }


def accept_slot_license(models_dir: Any, *, confirmed: Any = False,
                        clock: Callable[[], float] | None = None) -> dict[str, Any]:
    """Owner act: record acceptance for the current manifest. Explicit only.

    `confirmed` must be literally `True` (the same rule as the skill
    catalog install). Writes only the small acceptance record; weights are
    never touched. A refused or incomplete manifest records nothing.
    """
    if confirmed is not True:
        return {"ok": False, "reason": "explicit_confirmation_required"}
    directory = _clean_models_dir(models_dir)
    if not directory or not os.path.isdir(directory):
        return {"ok": False, "reason": "slot_dir_missing"}
    manifest, detail = _read_manifest(directory)
    if manifest is None:
        return {"ok": False, "reason": detail}
    now = float((clock or time.time)())
    record = {
        "model_id": manifest["model_id"],
        "sha256": manifest["sha256"],
        "license": manifest["license"],
        "accepted_at": now,
    }
    path = _acceptance_path(directory)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=True, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return {"ok": False, "reason": "acceptance_write_failed"}
    return {
        "ok": True,
        "reason": "ok",
        "model_id": manifest["model_id"],
        "license": manifest["license"],
        "sha256_prefix": manifest["sha256"][:12],
    }


class Jumi2ModelSlot:
    """The Jumi^2 slot over one app-private models directory.

    `runner_factory(weights_path) -> runner` is the host's real loader (the
    native llama.cpp bridge). None means this build has no runner: the slot
    still reports its honest state and builds a model that proposes nothing.
    """

    def __init__(self, models_dir: Any, runner_factory: Any = None,
                 platform: str = "android") -> None:
        self._models_dir = models_dir
        self._runner_factory = runner_factory if callable(runner_factory) else None
        self._platform = str(platform or "android")

    @property
    def models_dir(self) -> Any:
        return self._models_dir

    def inspect(self) -> dict[str, Any]:
        return inspect_slot(self._models_dir)

    def status(self) -> dict[str, Any]:
        info = self.inspect()
        installed = bool(info.get("installed"))
        runner_wired = self._runner_factory is not None
        loaded = installed and runner_wired
        reason = "ok" if installed else NOT_INSTALLED
        if not installed:
            message = "Model not installed"
        elif not runner_wired:
            message = "Model installed; no on-device runner in this build"
        else:
            message = "Model ready"
        return {
            "slot": "jumi2",
            **info,
            "loaded": loaded,
            "runner_wired": runner_wired,
            "platform": self._platform,
            "message": message,
        }

    def build_model(self) -> OnDeviceLLM:
        """Ready OnDeviceLLM when every check passes and a runner is wired.

        Fail-closed otherwise: returns an unloaded OnDeviceLLM (no runner,
        empty proposal) so the runtime answers honestly instead of loading
        an unverified file.
        """
        from .on_device_llm import BACKENDS, ModelManifest

        paths: list[str] = []
        info = inspect_slot(self._models_dir, weight_paths_out=paths)
        if not info.get("installed") or not paths or self._runner_factory is None:
            fallback = ModelManifest(
                model_id=info.get("model_id") or "jumi-1",
                path="",
                quant="Q4_K_M",
                backend=BACKENDS.get(self._platform, "CPU"),
            )
            return OnDeviceLLM(fallback, runner=None, platform=self._platform)
        weights_path = paths[0]
        manifest = ModelManifest(
            model_id=info["model_id"],
            path=weights_path,
            quant=str(info.get("quant") or "Q4_K_M"),
            backend=BACKENDS.get(self._platform, "CPU"),
        )
        try:
            runner = self._runner_factory(weights_path)
        except Exception:  # noqa: BLE001 - a loader fault leaves the slot empty
            runner = None
        if runner is None:
            return OnDeviceLLM(manifest, runner=None, platform=self._platform)
        return OnDeviceLLM(
            manifest,
            runner=runner,
            platform=self._platform,
            expected_size_bytes=info.get("bytes") or None,
            require_gguf_header=True,
        )
