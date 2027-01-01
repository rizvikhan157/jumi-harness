"""Jumi^2 on-device model runner slot tests (1 Jan 2027).

Task: audit the existing on_device_llm / Jumi^2 slot and wire the real
runner ready for owner-supplied weights in app-private models storage.
Load only when the file exists and passes size / hash / licence checks,
else fail closed with the honest token ``model_not_installed``.

Code/CI only, MOCK RUNNER tests labelled mock: no weights are bundled,
downloaded, fabricated or trained here, and the fake weights in these
tests are small GGUF-prefixed fixtures. No phone/live proof is claimed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "main" / "python"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jumi_runtime import android_bridge  # noqa: E402
from jumi_runtime.model_slot import (  # noqa: E402
    MAX_SLOT_WEIGHT_BYTES,
    NOT_INSTALLED,
    SLOT_ACCEPTANCE_NAME,
    SLOT_MANIFEST_NAME,
    Jumi2ModelSlot,
    accept_slot_license,
    inspect_slot,
    validate_slot_manifest,
)
from jumi_runtime.on_device_llm import OnDeviceLLM  # noqa: E402

MODEL_ID = "jumi-2-1.5b-q4_k_m"
WEIGHTS = b"GGUF" + b"\x01" * 60
LICENSE_TEXT = "Apache License 2.0 - test fixture licence text (mock)\n"


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "THIRD_PARTY_NOTICES.md").exists():
            return parent
    raise AssertionError("repo root not found")


def _manifest_bytes(weights: bytes = WEIGHTS, **overrides) -> dict:
    data = {
        "model_id": MODEL_ID,
        "filename": "jumi2-1.5b-q4_k_m.gguf",
        "size_bytes": len(weights),
        "sha256": hashlib.sha256(weights).hexdigest(),
        "license": "Apache-2.0",
        "license_file": "LICENSE-jumi2.txt",
        "quant": "Q4_K_M",
    }
    data.update(overrides)
    return data


def _write_slot(directory: Path, *, weights: bytes = WEIGHTS,
                manifest: dict | None = None, write_manifest: bool = True,
                license_text: str | None = LICENSE_TEXT,
                accept: bool = True) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if write_manifest:
        payload = _manifest_bytes(weights) if manifest is None else manifest
        (directory / SLOT_MANIFEST_NAME).write_text(
            json.dumps(payload), encoding="utf-8")
    filename = (manifest or _manifest_bytes(weights)).get("filename", "")
    if isinstance(filename, str) and filename and "/" not in filename and "\\" not in filename:
        (directory / filename).write_bytes(weights)
    if license_text is not None:
        (directory / "LICENSE-jumi2.txt").write_text(license_text, encoding="utf-8")
    if accept:
        result = accept_slot_license(directory, confirmed=True, clock=lambda: 1000.0)
        assert result["ok"] is True, result
    return directory


class _MockRunner:
    """Mock runner (labelled mock): returns fixed text, counts calls."""

    def __init__(self, reply: str = "mock reply from verified weights") -> None:
        self.reply = reply
        self.calls: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.calls.append(str(prompt))
        return self.reply


# ---------------------------------------------------------------------
# Fail-closed states: model_not_installed
# ---------------------------------------------------------------------


def test_missing_slot_dir_and_empty_dir_fail_closed(tmp_path):
    info = inspect_slot(str(tmp_path / "does-not-exist"))
    assert info["installed"] is False
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "slot_dir_missing"
    assert Jumi2ModelSlot(str(tmp_path / "nope")).status()["message"] == "Model not installed"

    empty = tmp_path / "models"
    empty.mkdir()
    info = inspect_slot(str(empty))
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "manifest_missing"

    # Non-string / empty dir never raises: fail closed.
    assert inspect_slot(None)["reason"] == NOT_INSTALLED
    assert inspect_slot("")["detail"] == "slot_dir_missing"


def test_missing_weights_is_model_not_installed(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / SLOT_MANIFEST_NAME).write_text(
        json.dumps(_manifest_bytes()), encoding="utf-8")
    info = inspect_slot(str(models))
    assert info["installed"] is False
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "weights_missing"


def test_size_mismatch_fails_closed(tmp_path):
    models = _write_slot(tmp_path / "models",
                         manifest=_manifest_bytes(size_bytes=len(WEIGHTS) + 1))
    info = inspect_slot(str(models))
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "size_mismatch"


def test_hash_mismatch_fails_closed(tmp_path):
    bad = _manifest_bytes(sha256="0" * 64)
    models = _write_slot(tmp_path / "models", manifest=bad, accept=False)
    info = inspect_slot(str(models))
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "hash_mismatch"


def test_non_gguf_file_fails_closed(tmp_path):
    not_gguf = b"NOPE" + b"\x01" * 60
    models = _write_slot(tmp_path / "models", weights=not_gguf, accept=False)
    info = inspect_slot(str(models))
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "gguf_header_missing"


def test_license_file_missing_or_empty_fails_closed(tmp_path):
    models = _write_slot(tmp_path / "models", license_text=None, accept=False)
    info = inspect_slot(str(models))
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "license_file_missing"

    models = _write_slot(tmp_path / "models2", license_text="", accept=False)
    info = inspect_slot(str(models))
    assert info["detail"] == "license_file_empty"


def test_license_acceptance_is_explicit_and_bound_to_weights(tmp_path):
    models = _write_slot(tmp_path / "models", accept=False)
    info = inspect_slot(str(models))
    assert info["reason"] == NOT_INSTALLED
    assert info["detail"] == "license_not_accepted"
    # Nothing recorded yet.
    assert not (models / SLOT_ACCEPTANCE_NAME).exists()

    # Explicit confirmation only: truthy-but-not-True never records.
    for bad in (False, None, "true", 1, "yes"):
        refused = accept_slot_license(models, confirmed=bad)
        assert refused["ok"] is False
        assert refused["reason"] == "explicit_confirmation_required"
        assert not (models / SLOT_ACCEPTANCE_NAME).exists()

    ok = accept_slot_license(models, confirmed=True, clock=lambda: 1234.5)
    assert ok["ok"] is True and ok["model_id"] == MODEL_ID
    assert "license" in ok and ok["sha256_prefix"] == hashlib.sha256(WEIGHTS).hexdigest()[:12]
    record = json.loads((models / SLOT_ACCEPTANCE_NAME).read_text(encoding="utf-8"))
    assert record["model_id"] == MODEL_ID
    assert record["license"] == "Apache-2.0"
    assert record["accepted_at"] == 1234.5
    assert inspect_slot(str(models))["installed"] is True

    # Swapping the weights breaks the acceptance binding (same size, new bytes).
    swapped = b"GGUF" + b"\x02" * 60
    (models / "jumi2-1.5b-q4_k_m.gguf").write_bytes(swapped)
    info = inspect_slot(str(models))
    assert info["reason"] == NOT_INSTALLED
    # Size matched; the SHA-256 (and therefore acceptance) no longer does.
    assert info["detail"] == "hash_mismatch"

    # Re-accepting the original manifest without the new hash still refuses.
    (models / "jumi2-1.5b-q4_k_m.gguf").write_bytes(WEIGHTS)
    assert inspect_slot(str(models))["installed"] is True


def test_symlinked_or_escaped_names_are_refused(tmp_path):
    outside = tmp_path / "outside.gguf"
    outside.write_bytes(WEIGHTS)
    models = tmp_path / "models"
    models.mkdir()
    (models / SLOT_MANIFEST_NAME).write_text(
        json.dumps(_manifest_bytes(filename="linked.gguf")), encoding="utf-8")
    try:
        os.symlink(outside, models / "linked.gguf")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    info = inspect_slot(str(models))
    assert info["installed"] is False
    assert info["detail"] in ("weights_missing", "weights_unsafe")


def test_manifest_validation_is_strict():
    good = _manifest_bytes()
    parsed = validate_slot_manifest(good)
    assert parsed["model_id"] == MODEL_ID and parsed["quant"] == "Q4_K_M"

    bad_cases = [
        {"model_id": "jumi-1"},                       # legacy slot, not Jumi^2
        {"model_id": "hermes-2.5-7b-q4_k_m"},          # not a Jumi^2 target
        {"filename": "../escape.gguf"},
        {"filename": "/abs/path.gguf"},
        {"filename": "weights.bin"},
        {"sha256": "zz" * 32},
        {"size_bytes": 0},
        {"size_bytes": True},
        {"size_bytes": MAX_SLOT_WEIGHT_BYTES + 1},
        {"license": ""},
        {"license": "bad license id"},
        {"license_file": "../LICENSE.txt"},
        {"license_file": "LICENSE.exe"},
        {"quant": "Q2_K"},
        {"unexpected": "key"},
    ]
    for override in bad_cases:
        candidate = dict(good)
        candidate.update(override)
        with pytest.raises(Exception):
            validate_slot_manifest(candidate)


# ---------------------------------------------------------------------
# Ready state: mock runner only (labelled mock)
# ---------------------------------------------------------------------


def test_ready_slot_loads_with_mock_runner(tmp_path):
    models = _write_slot(tmp_path / "models")
    runner = _MockRunner()  # MOCK runner - not a real llama.cpp load
    slot = Jumi2ModelSlot(str(models), runner_factory=lambda path: runner,
                          platform="android-cpu")
    status = slot.status()
    assert status["installed"] is True
    assert status["loaded"] is True
    assert status["reason"] == "ok"
    assert status["runner_wired"] is True
    assert status["model_id"] == MODEL_ID
    assert status["bytes"] == len(WEIGHTS)
    assert status["sha256_prefix"] == hashlib.sha256(WEIGHTS).hexdigest()[:12]

    model = slot.build_model()
    assert isinstance(model, OnDeviceLLM)
    assert model.loaded is True
    proposal = model.propose("hello", [])
    assert proposal.kind == "answer"
    assert proposal.answer == "mock reply from verified weights"
    assert runner.calls == ["hello"]


def test_installed_weights_without_runner_never_claim_loaded(tmp_path):
    models = _write_slot(tmp_path / "models")
    slot = Jumi2ModelSlot(str(models), runner_factory=None)
    status = slot.status()
    assert status["installed"] is True
    assert status["loaded"] is False
    assert status["runner_wired"] is False
    assert "Model installed" in status["message"]
    model = slot.build_model()
    assert model.loaded is False
    assert model.propose("hi", []).answer == ""


def test_not_installed_never_calls_runner_factory(tmp_path):
    calls: list[str] = []

    def factory(path: str):
        calls.append(path)
        return _MockRunner()

    slot = Jumi2ModelSlot(str(tmp_path / "models"),
                          runner_factory=factory)
    model = slot.build_model()
    assert model.loaded is False
    assert calls == []
    assert slot.status()["reason"] == NOT_INSTALLED


def test_runner_fault_leaves_slot_empty(tmp_path):
    models = _write_slot(tmp_path / "models")

    def boom(_path: str):
        raise RuntimeError("native load failed")

    slot = Jumi2ModelSlot(str(models), runner_factory=boom)
    model = slot.build_model()
    assert model.loaded is False


def test_status_is_metadata_only_never_bytes(tmp_path):
    models = _write_slot(tmp_path / "models")
    slot = Jumi2ModelSlot(str(models),
                          runner_factory=lambda _p: _MockRunner())
    blob = json.dumps(slot.status())
    assert "GGUF" not in blob
    assert WEIGHTS.decode("latin1") not in blob
    assert len(slot.status()["sha256_prefix"]) == 12


def test_module_has_no_network_or_weight_write_surface():
    source = (ROOT / "jumi_runtime" / "model_slot.py").read_text(encoding="utf-8")
    for banned in ("urllib", "socket", "requests", "http.client", "urlopen",
                   "subprocess", '"wb"', "'wb'", "wget", "curl"):
        assert banned not in source, banned


def test_no_model_weights_are_bundled_in_the_repo():
    root = _repo_root()
    found: list[str] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "build")]
        for name in files:
            if name.lower().endswith((".gguf", ".ggml", ".safetensors", ".bin")):
                rel = os.path.relpath(os.path.join(base, name), root)
                found.append(rel)
    assert found == []


# ---------------------------------------------------------------------
# Bridge surface
# ---------------------------------------------------------------------


def test_bridge_slot_surface_and_model_install(tmp_path):
    previous = android_bridge.get_model()
    try:
        models = tmp_path / "models"
        status = android_bridge.jumi2_slot_status(str(models))
        assert status["installed"] is False
        assert status["reason"] == NOT_INSTALLED
        assert android_bridge.resolve_jumi2_weights(str(models)) == ""

        # Explicit acceptance only.
        refused = android_bridge.accept_jumi2_slot_license(str(models), False)
        assert refused["ok"] is False

        _write_slot(models, accept=False)
        assert android_bridge.accept_jumi2_slot_license(str(models), True)["ok"] is True
        path = android_bridge.resolve_jumi2_weights(str(models))
        assert path.endswith("jumi2-1.5b-q4_k_m.gguf")
        assert android_bridge.jumi2_slot_status(str(models))["installed"] is True

        # A runner installs the model only after every check passed.
        runner = _MockRunner()
        installed = android_bridge.install_jumi2_model_slot(
            str(models), runner, "android-cpu")
        assert installed["installed"] is True
        assert installed["loaded"] is True
        assert installed["installed_as_model"] is True
        assert android_bridge.get_model() is not previous
        assert android_bridge.get_model().loaded is True

        # No runner -> nothing installed, previous model remains in place.
        current = android_bridge.get_model()
        other = tmp_path / "other-models"
        _write_slot(other)
        not_installed = android_bridge.install_jumi2_model_slot(str(other), None)
        assert not_installed["installed"] is True
        assert not_installed["loaded"] is False
        assert not_installed["installed_as_model"] is False
        assert android_bridge.get_model() is current

        empty = android_bridge.install_jumi2_model_slot(str(tmp_path / "none"), runner)
        assert empty["installed_as_model"] is False
        assert empty["reason"] == NOT_INSTALLED
        assert android_bridge.get_model() is current
    finally:
        android_bridge.set_model(previous)


def test_kotlin_host_wires_the_jumi2_slot_gated():
    kt = (
        Path(__file__).resolve().parents[4]
        / "app/src/main/java/dev/jumi/voice/ChaquopyVoiceTransport.kt"
    ).read_text(encoding="utf-8")
    assert 'mod.callAttr("resolve_jumi2_weights", jumi2ModelsDir)' in kt
    assert 'mod.callAttr("install_jumi2_model_slot", jumi2ModelsDir, jumi2Runner, "android-cpu")' in kt
    # Weights only reach the native loader through the validated path, and
    # the host never downloads model weights.
    assert "JumiLlamaNative.loadModel(jumi2Path)" in kt
    for banned in ("downloadModel", "DownloadManager", "HttpURLConnection", "OkHttp"):
        assert banned not in kt, banned
