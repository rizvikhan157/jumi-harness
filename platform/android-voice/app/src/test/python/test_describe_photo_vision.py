"""describe-photo vision tool tests (1 Jan 2027).

Task: seat the missing describe-photo vision tool behind the permission
gate, confined to user-selected / app-private confined photos, with an
explicit confirmation before ANY provider send and metadata-only logs
(never photo bytes). Unconfigured -> honest unavailable (no tool, no
endpoint, no key invented). MOCK-PROVIDER tests only: no network, no live
vision provider, no phone proof claimed.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "main" / "python"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jumi_runtime import android_bridge  # noqa: E402
from jumi_runtime.orchestrator import Orchestrator  # noqa: E402
from jumi_runtime.policy import CONFIRM, EXTERNAL, ToolPolicyTable  # noqa: E402
from jumi_runtime.security import Outcome, PermissionDenied, Status  # noqa: E402
from jumi_runtime.skill_manifest import required_permission_for  # noqa: E402
from jumi_runtime.specialist_executor import (  # noqa: E402
    ROLE_TOOLS,
    TASK_TOOL,
    UNMAPPED_TASK_REASONS,
    SpecialistExecutor,
    default_orchestrator,
)
from jumi_runtime.tool_registry import build_typed_registry  # noqa: E402
from jumi_runtime.tools import ConfinedPhotoReader  # noqa: E402
from jumi_runtime.vision import (  # noqa: E402
    PhotoDescribeTool,
    VisionProvider,
    validate_vision_endpoint,
)

SECRET = b"PRIVATE_PHOTO_BYTES_DO_NOT_LOG"
JPEG = b"\xff\xd8\xff\xe0" + SECRET + b"\x00" * 24
ENDPOINT = "https://vision.example.com/v1/describe"


class _MockTransport:
    """Mock vision provider transport (labelled mock - no network)."""

    def __init__(self, reply: str = "a cat sitting on a blue chair") -> None:
        self.reply = reply
        self.calls: list[tuple] = []

    def __call__(self, endpoint: str, model: str, mime: str, data: bytes) -> str:
        self.calls.append((endpoint, model, mime, bytes(data)))
        return self.reply


def _reader(tmp_path: Path, files: dict[str, bytes] | None = None) -> ConfinedPhotoReader:
    photos = tmp_path / "jumi-photos"
    photos.mkdir(parents=True, exist_ok=True)
    for name, data in (files if files is not None else {"cat.jpg": JPEG}).items():
        (photos / name).write_bytes(data)
    return ConfinedPhotoReader(str(photos))


# ---------------------------------------------------------------------
# Provider seam: unconfigured fail-closed, validated endpoint only
# ---------------------------------------------------------------------


def test_unconfigured_provider_registers_no_tool_and_no_skill(tmp_path):
    reader = _reader(tmp_path)
    reg = build_typed_registry(local_photo_reader=reader, vision_provider=VisionProvider())
    assert "local_photo_describe" not in reg.names()
    orch = Orchestrator(local_photo_reader=reader, vision_provider=VisionProvider())
    assert "local_photo_describe" not in orch.registry.names()
    assert "photo_describe" not in {s.name for s in orch.skills.all()}

    # Endpoint configured but no transport injected: still unconfigured.
    provider = VisionProvider(ENDPOINT)
    assert provider.configured is False
    reg2 = build_typed_registry(local_photo_reader=reader, vision_provider=provider)
    assert "local_photo_describe" not in reg2.names()


def test_endpoint_validation_is_fail_closed():
    for bad in (
        "http://vision.example.com/v1",
        "https://localhost/v1",
        "https://127.0.0.1/v1",
        "https://user:pass@vision.example.com/v1",
        ENDPOINT + "?key=abc",
        ENDPOINT + "#frag",
        "",
        None,
        123,
    ):
        with pytest.raises(ValueError):
            validate_vision_endpoint(bad)
    assert validate_vision_endpoint(" " + ENDPOINT + " ") == ENDPOINT


def test_configure_refusal_keeps_previous_configuration():
    transport = _MockTransport()
    provider = VisionProvider()
    ok, reason = provider.configure(ENDPOINT, transport=transport, model="vision-1")
    assert ok is True and reason == "ok" and provider.configured is True
    assert provider.host() == "vision.example.com"
    ok, reason = provider.configure("http://bad.example.com/v1")
    assert ok is False and reason == "vision_endpoint_refused"
    assert provider.configured is True and provider.host() == "vision.example.com"
    ok, reason = provider.configure(ENDPOINT, transport="not-callable")
    assert ok is False and reason == "vision_transport_refused"
    # Status never echoes the full endpoint path (host only).
    status = provider.status()
    assert status["configured"] is True and status["host"] == "vision.example.com"
    assert "/v1/describe" not in str(status)


def test_describe_is_metadata_only_and_never_logs_bytes():
    transport = _MockTransport()
    provider = VisionProvider(ENDPOINT, transport=transport, model="vision-1")
    out = provider.describe("cat.jpg", "jpeg", JPEG)
    assert out.startswith("vision description of cat.jpg (image/jpeg) via vision.example.com:")
    assert "a cat sitting on a blue chair" in out
    assert len(transport.calls) == 1
    assert transport.calls[0][2] == "image/jpeg"
    assert transport.calls[0][3] == JPEG
    rows = provider.audit()
    assert rows[-1] == {
        "filename": "cat.jpg",
        "format": "jpeg",
        "bytes": len(JPEG),
        "sha256": hashlib.sha256(JPEG).hexdigest()[:12],
        "host": "vision.example.com",
        "response_chars": len("a cat sitting on a blue chair"),
    }
    blob = str(rows) + str(provider.status()) + provider.cached("cat.jpg")
    assert "PRIVATE_PHOTO_BYTES" not in blob
    assert SECRET.decode() not in blob
    # The cached payload (used by the verifier) is text only, never bytes.
    assert isinstance(provider.cached("cat.jpg"), str)
    assert "PRIVATE_PHOTO_BYTES" not in provider.cached("cat.jpg")


def test_provider_faults_fail_closed():
    unconfigured = VisionProvider()
    with pytest.raises(PermissionDenied):
        unconfigured.describe("cat.jpg", "jpeg", JPEG)

    def boom(*_args):
        raise RuntimeError("network down")

    with pytest.raises(PermissionDenied):
        VisionProvider(ENDPOINT, transport=boom).describe("cat.jpg", "jpeg", JPEG)
    with pytest.raises(PermissionDenied):
        VisionProvider(ENDPOINT, transport=lambda *a: b"bytes").describe("cat.jpg", "jpeg", JPEG)
    with pytest.raises(PermissionDenied):
        VisionProvider(ENDPOINT, transport=lambda *a: "  ").describe("cat.jpg", "jpeg", JPEG)
    with pytest.raises(PermissionDenied):
        VisionProvider(ENDPOINT, transport=_MockTransport()).describe("cat.jpg", "bmp", JPEG)


# ---------------------------------------------------------------------
# Confined reader: only the app-private confined photos folder
# ---------------------------------------------------------------------


def test_confined_reader_payload_rejects_traversal_symlinks_and_non_images(tmp_path):
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(JPEG)
    photos = tmp_path / "jumi-photos"
    photos.mkdir()
    (photos / "cat.jpg").write_bytes(JPEG)
    (photos / "fake.jpg").write_bytes(b"NOT AN IMAGE" + b"\x00" * 20)
    reader = ConfinedPhotoReader(str(photos))
    for bad in ("../outside.jpg", "/etc/passwd", "sub/cat.jpg", "", "..", "cat.txt", "cat.jpg\x00"):
        with pytest.raises(PermissionDenied):
            reader._photo_payload(bad)
    with pytest.raises(PermissionDenied):
        reader._photo_payload("missing.jpg")
    with pytest.raises(PermissionDenied):
        reader._photo_payload("fake.jpg")
    try:
        (photos / "link.jpg").symlink_to(outside)
    except (OSError, NotImplementedError):
        pass
    else:
        with pytest.raises(PermissionDenied):
            reader._photo_payload("link.jpg")
    payload = reader._photo_payload("cat.jpg")
    assert payload["filename"] == "cat.jpg" and payload["format"] == "jpeg"
    assert payload["data"] == JPEG
    # Private helper only: the reader's public surface still never returns bytes.
    public = {n for n in dir(reader) if not n.startswith("_")}
    assert public == {"audit", "list_photos", "photo_info", "root", "search_photos"}


# ---------------------------------------------------------------------
# Gated tool: registered only when configured; confirm before any send
# ---------------------------------------------------------------------


def test_policy_and_manifest_rows():
    policy = ToolPolicyTable.builtin().get("local_photo_describe")
    assert policy.decision == CONFIRM and policy.category == EXTERNAL
    assert ToolPolicyTable.builtin().is_declared("local_photo_describe") is True
    mapped, permission = required_permission_for("local_photo_describe")
    assert mapped is True and permission == "confined_photos.read"


def test_tool_requires_explicit_confirmation_before_sending(tmp_path):
    reader = _reader(tmp_path)
    transport = _MockTransport()
    provider = VisionProvider(ENDPOINT, transport=transport, model="vision-1")
    orch = Orchestrator(local_photo_reader=reader, vision_provider=provider)

    registered = orch.registry.names()
    assert "local_photo_describe" in registered
    spec = orch.registry.get("local_photo_describe")
    assert spec is not None and spec.risky is True
    assert "photo_describe" in {s.name for s in orch.skills.all()}

    outcome = orch.execute_verified("local_photo_describe", {"filename": "cat.jpg"})
    assert outcome.status == Status.NEEDS_CONFIRMATION, outcome
    # The gate stopped BEFORE any provider send: zero transport calls, no audit.
    assert transport.calls == []
    assert provider.audit() == []

    token = orch._defer("local_photo_describe", {"filename": "cat.jpg"})
    turn = orch.confirm(token)
    assert turn.status == Status.SUCCEEDED.value and turn.verified is True, turn
    assert len(transport.calls) == 1
    sent = transport.calls[0][3]
    assert sent == JPEG  # the exact confined photo bytes, once
    assert provider.audit()[-1]["filename"] == "cat.jpg"


def test_denied_photo_or_unknown_file_never_reaches_provider(tmp_path):
    reader = _reader(tmp_path)
    transport = _MockTransport()
    provider = VisionProvider(ENDPOINT, transport=transport)
    orch = Orchestrator(local_photo_reader=reader, vision_provider=provider)
    token = orch._defer("local_photo_describe", {"filename": "../escape.jpg"})
    turn = orch.confirm(token)
    assert turn.status != Status.SUCCEEDED.value
    assert transport.calls == []


def test_verifier_rejects_forged_payload_and_blesses_real_one(tmp_path):
    reader = _reader(tmp_path)
    transport = _MockTransport()
    provider = VisionProvider(ENDPOINT, transport=transport)
    orch = Orchestrator(local_photo_reader=reader, vision_provider=provider)
    checker = orch.registry.verifiers()["local_photo_describe"]
    tool = PhotoDescribeTool(reader, provider)
    real = tool.describe("cat.jpg")
    good = checker({"filename": "cat.jpg"}, Outcome(Status.SUCCEEDED, "ok", payload=real))
    assert good.status == Status.SUCCEEDED
    forged = checker({"filename": "cat.jpg"},
                     Outcome(Status.SUCCEEDED, "ok", payload="a dog in a park"))
    assert forged.status == Status.FAILED
    stranger = checker({"filename": "other.jpg"},
                       Outcome(Status.SUCCEEDED, "ok", payload=real))
    assert stranger.status == Status.FAILED


def test_gateway_scope_is_provider_host_only(tmp_path):
    reader = _reader(tmp_path)
    transport = _MockTransport()
    provider = VisionProvider(ENDPOINT, transport=transport)
    orch = Orchestrator(local_photo_reader=reader, vision_provider=provider)
    scope = orch._tool_scope("local_photo_describe", {"filename": "cat.jpg"})
    assert scope["resource"] == "browser" and scope["capability"] == "execute"
    assert scope["resource_id"] == "vision.example.com"  # host only, never the photo


# ---------------------------------------------------------------------
# Specialist executor: describe-photo maps only when the tool exists
# ---------------------------------------------------------------------


def test_specialist_executor_describe_photo_dynamic_mapping(tmp_path):
    assert "describe-photo" not in TASK_TOOL  # mapping is provider-conditional
    assert "local_photo_describe" in ROLE_TOOLS["photo"]
    assert UNMAPPED_TASK_REASONS["describe-photo"] == "vision_tool_not_available"

    reader = _reader(tmp_path)
    transport = _MockTransport()
    provider = VisionProvider(ENDPOINT, transport=transport)
    orch = Orchestrator(local_photo_reader=reader, vision_provider=provider)

    # Confirmation still required: the executor never auto-confirms.
    out = SpecialistExecutor(orchestrator=orch)(
        {"role": "photo", "task": "describe-photo", "instruction": "cat.jpg"})
    assert out["status"] == "needs_confirmation" and transport.calls == []

    # Unconfigured orchestrator: honest tool_unmapped, nothing runs.
    plain = Orchestrator(local_photo_reader=reader, vision_provider=VisionProvider())
    out = SpecialistExecutor(orchestrator=plain)(
        {"role": "photo", "task": "describe-photo", "instruction": "cat.jpg"})
    assert out["status"] == "tool_unmapped" and transport.calls == []


def test_default_orchestrator_carries_vision_provider_when_books_installed(tmp_path):
    reader = _reader(tmp_path)
    provider = VisionProvider(ENDPOINT, transport=_MockTransport())
    orch = default_orchestrator(
        scoped_memory=object(), network_ledger=object(), shared_project_flow=object(),
        local_photo_reader=reader, vision_provider=provider,
    )
    assert orch is not None
    assert "local_photo_describe" in orch.registry.names()


# ---------------------------------------------------------------------
# Bridge surface: unconfigured by default, configure validates, never invents
# ---------------------------------------------------------------------


def test_bridge_vision_provider_is_unconfigured_and_validates():
    # `close_storage()` drops the shared-book globals; snapshot them first so
    # this test leaves the bridge exactly as earlier tests left it (other
    # suites in the same pytest process rely on installed books).
    book_globals = (
        "_SCOPED_MEMORY", "_NETWORK_LEDGER", "_SHARED_FLOW", "_SHARED_BOOKS_DB",
        "_PAIRING_BOOK", "_PEER_E2E_BOOK", "_GROUP_BOOK", "_GROUP_BOOK_LEDGER",
        "_PERMISSION_GATEWAY", "_GATEWAY_OPT_OUT", "_GATEWAY_SOURCE",
        "_AGENT_ROSTER", "_AGENT_TEAM", "_COWORKER_AUTO", "_SCOPE_REGISTRY",
        "_DAILY_LEARNING",
    )
    saved = {name: getattr(android_bridge, name) for name in book_globals}
    try:
        status = android_bridge.vision_provider_status()
        assert status["ok"] is True and status["configured"] is False
        bad = android_bridge.configure_vision_provider("http://vision.example.com/v1")
        assert bad["ok"] is False and bad["reason"] == "vision_endpoint_refused"
        assert android_bridge.vision_provider_status()["configured"] is False
        # Endpoint alone (no host transport) is still honestly unconfigured.
        no_transport = android_bridge.configure_vision_provider(ENDPOINT, None, "vision-1")
        assert no_transport["ok"] is True
        assert no_transport["configured"] is False
        assert no_transport["transport_injected"] is False
        assert "/v1/describe" not in str(no_transport)
        assert android_bridge.vision_provider_status()["host"] == "vision.example.com"

        transport = _MockTransport()
        configured = android_bridge.configure_vision_provider(ENDPOINT, transport, "vision-1")
        assert configured["ok"] is True and configured["configured"] is True
    finally:
        android_bridge.close_storage()
        for name, value in saved.items():
            setattr(android_bridge, name, value)
    assert android_bridge.vision_provider_status()["configured"] is False


def test_source_contract_bridge_passes_vision_provider_to_orchestrators():
    source = Path(android_bridge.__file__).read_text(encoding="utf-8")
    assert source.count("vision_provider=_VISION_PROVIDER") == 4
    assert "def configure_vision_provider" in source
    assert "def vision_provider_status" in source


def test_vision_module_has_no_network_or_key_surface():
    source = (ROOT / "jumi_runtime" / "vision.py").read_text(encoding="utf-8")
    for banned in ("urllib.request", "urlopen", "socket", "requests.", "api_key",
                   "Authorization", "Bearer "):
        assert banned not in source, banned
