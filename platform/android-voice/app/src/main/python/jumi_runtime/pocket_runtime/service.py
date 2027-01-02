"""End-to-end Pocket Runtime service (repo clone -> inspect -> report -> approve -> run).

This is the on-phone cloud-code core:
- real Git clone over smart HTTP with history (pure-Python engine, JGit-style)
- archive snapshot kept only as a labelled fallback when Git transport cannot proceed
- persisted clone jobs with checkpoints, pause/resume/stop/take-control
- project index (files/languages/entry points/symbols) rebuilt on clone and edit
- strict tool-call schema, no-model fast path, egress ledger, thermal/battery pacing
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .classifier import RepoCategory, SupportLevel
from .build_intel import describe_project as build_intel_describe, run_task as build_intel_run
from .code_search import search_code as search_workspace_code
from .code_graph import call_references, definitions as graph_definitions, traverse as traverse_graph
from .diagnostics import failure_context as diagnostic_failure_context
from .codeloop import (
    GENERATION_TOOL_DOCS,
    MAX_FIX_ROUNDS,
    MAX_INSTRUCTION_CHARS,
    MAX_MODEL_CALLS,
    MAX_PROPOSED_FILES,
    MAX_TASK_MODEL_CALLS,
    MAX_TASK_ROUNDS,
    EditPayloadError,
    GenerationFailed,
    GenerationSlot,
    GenerationUnavailable,
    NotificationStore,
    PatchStore,
    PlanStore,
    RelevantFile,
    TaskStore,
    build_prompt,
    error_fingerprint,
    failure_stop_decision,
    generation_executor,
    new_hex_id,
    now_ts,
    parse_edits_payload,
    parse_model_proposal,
    select_diagnostic_files,
    select_relevant_files,
    test_summary,
)
from .notify import (
    OUTCOME_DONE,
    OUTCOME_FAILED,
    OUTCOME_NEEDS_APPROVAL,
    build_notification,
    public_notification,
)
from .egress import EgressLedger, EgressPolicy, grant_hosts
from .fastpath import FastPathDispatcher
from .gitengine import (
    CloneCancelled,
    CloneSpec,
    FetchPlan,
    GitCredential,
    GitError,
    GitHttpClient,
    GitRepo,
    install_pack,
    is_ignored,
    plan_clone,
)
from .gitguard import analyze_candidate
from . import ide as ide_view
from .recovery import RecoveryCrash, RecoveryStore, RecoveryUnavailable
from .hunks import (
    Hunk,
    HunkApplyError,
    HunkParseError,
    apply_hunks,
    approval_digest as compute_hunk_approval_digest,
    approval_digest_from_accepted,
    build_unified_diff,
    hunk_digest,
    parse_hunks,
    public_hunks,
)
from .importer import ImportAssessment, PocketRepoImporter
from .index import WorkspaceIndexStore, find_references as index_find_references, search_index
from .isolated_runner import infer_toolchain
from .jobs import JobControlError, PocketJob, PocketJobRunner, PocketJobStore
from .pacing import DeviceState, PacingDecision, ThermalPacer, parse_device_state_payload
from .perf_budget import (
    PROFILE_PAUSED,
    PROFILE_THROTTLED,
    SIGNAL_UNKNOWN,
    PerfBudget,
    PerfRecordStore,
    PressureSignals,
    new_perf_record,
)
from .project_rules import (
    ProjectRulesStore,
    public_rules_state,
    render_rules_context,
)
from .sandbox import ExecutionRequest, ExecutionResult, IsolatedWorkspaceRunner, ResourceLimits
from .secretfree import scrub_obj, scrub_text
from .testrunner import (
    DEFAULT_TIMEOUT_SECONDS,
    BlockedRunError,
    TestPlan,
    build_test_limits,
    discover_test_plan,
    read_receipt,
    workspace_fingerprint,
    write_receipt,
)
from .tool_schema import PocketToolExecutor, TOOL_SPECS
from .transport import validate_https_target
from .undo import UndoStore, public_entry as public_undo_entry

_ALLOWED_SCHEMES = frozenset({"https"})
_FORBIDDEN_URL_CHARS = re.compile(r"[\s;&|`$<>]")
_GITHUB_PART = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_FALLBACK_ELIGIBLE = frozenset(
    {
        "not_git_smart_http",
        "repository_not_found",
        "network_unavailable",
        "http_422",
        "empty_repository",
        "protocol_unsupported",
        "unsupported_git_transport",
    }
)
_CLONE_STEPS = ("request_refs", "fetch_pack", "checkout_worktree", "publish_workspace")
_DEFAULT = object()


@dataclass(frozen=True)
class PocketInspectionCard:
    workspace_id: str
    source_label: str
    category: str
    support_level: str
    detected_languages: tuple[str, ...]
    detected_dependencies: tuple[str, ...]
    compatibility_reason: str
    security_overall_severity: str
    security_findings: tuple[dict[str, str], ...]
    run_approved: bool
    dependency_download_approved: bool
    can_run: bool
    block_reason: str
    network_policy: str = "denied_by_default"
    personal_memory_access: bool = False
    credentials_access: bool = False
    source_mode: str = ""
    clone_state: str = ""
    history_available: bool = False
    index_files: int = 0
    branch: str = ""
    head: str = ""
    job_id: str = ""
    pacing_state: str = ""


@dataclass(frozen=True)
class PocketRunReceipt:
    workspace_id: str
    status: str
    exit_code: int | None
    stdout_log: str
    stderr_log: str
    duration_seconds: float
    killed_by_switch: bool
    timed_out: bool
    network_allowed: bool = False
    limits: dict[str, float | int] = field(default_factory=dict)
    isolation_level: str = ""
    proposed_diffs: tuple[dict[str, Any], ...] = ()
    cleanup_ok: bool = True
    network_isolation: str = ""
    denied_attempts: dict[str, int] = field(default_factory=dict)


ClonerFn = Callable[[str, Path], None]


def validate_repo_link(repo_ref: str) -> tuple[str, str]:
    """Accept only a public github.com owner/repository URL."""
    raw = repo_ref.strip()
    if not raw:
        raise ValueError("Repository link must not be empty.")
    if _FORBIDDEN_URL_CHARS.search(raw):
        raise ValueError("Repository link contains forbidden characters.")

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ValueError("Only https:// GitHub repository links are accepted.")
    if "@" in parsed.netloc or parsed.username or parsed.password:
        raise ValueError("Embedded credentials in repository URLs are not allowed.")
    if (parsed.hostname or "").lower() != "github.com" or parsed.port not in (None, 443):
        raise ValueError("Only the public github.com host is allowed.")
    if parsed.query or parsed.fragment:
        raise ValueError("Query strings and fragments are not accepted in repository links.")
    parts = parsed.path.strip("/").split("/")
    if len(parts) != 2:
        raise ValueError("Repository URL must contain exactly owner/repository.")
    owner, repo = parts
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not _GITHUB_PART.fullmatch(owner) or not _GITHUB_PART.fullmatch(repo):
        raise ValueError("Repository owner or name is invalid.")
    if owner in {".", ".."} or repo in {".", ".."}:
        raise ValueError("Repository path is invalid.")
    return "url", f"https://github.com/{owner}/{repo}"


def resolve_custody_credential(handle: str) -> GitCredential:
    """Resolve a private-repo token from the shipped Keystore-backed custody only."""
    from ..secure_custody import SHIPPED_CUSTODY, durable_allowed

    if not handle:
        raise PermissionError("credential_handle_required")
    if not durable_allowed(SHIPPED_CUSTODY):
        raise PermissionError("secure_custody_unavailable")
    try:
        backend = SHIPPED_CUSTODY.backend()
        secret = backend.get(handle)  # type: ignore[union-attr]
    except Exception as exc:  # noqa: BLE001 - custody faults fail closed
        raise PermissionError("secure_custody_unavailable") from exc
    if not secret:
        raise PermissionError("credential_not_found")
    return GitCredential(token=str(secret))


class PocketClonePaused(RuntimeError):
    def __init__(self, job_id: str, reason: str) -> None:
        super().__init__(f"paused:{reason}")
        self.code = f"paused:{reason}"
        self.job_id = job_id


class TestRunError(RuntimeError):
    """Raised by the test job finalize step so a non-passing run is never 'completed'."""

    def __init__(self, status: str, reason: str = "") -> None:
        super().__init__(status)
        self.code = status
        self.status = status
        self.reason = reason


def _pack_size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for filename in filenames:
            try:
                total += (Path(dirpath) / filename).stat().st_size
            except OSError:
                continue
    return total


class PocketRuntimeService:
    """High-level caller entry point for Jumi Pocket Runtime."""

    def __init__(
        self,
        app_private_workspaces_root: Path,
        *,
        cloner: ClonerFn | None = None,
        git_client: Any = _DEFAULT,
        fallback_cloner: ClonerFn | None = None,
        egress: EgressPolicy | None = None,
        job_store: PocketJobStore | None = None,
        index_store: WorkspaceIndexStore | None = None,
        credential_resolver: Callable[[str], GitCredential] | None = None,
        device_state_provider: Callable[[], Any] | None = None,
        pacer: ThermalPacer | None = None,
        generator: Any = None,
    ) -> None:
        self.root = app_private_workspaces_root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.importer = PocketRepoImporter(self.root)
        self.runner = IsolatedWorkspaceRunner(self.root)
        # `cloner` is the legacy/injected archive snapshot path (also used by tests
        # to stay offline). `fallback_cloner` is only used when the real Git
        # transport cannot proceed and is always labelled as a snapshot fallback.
        self._cloner = cloner
        self._fallback_cloner = fallback_cloner
        self.egress = egress or EgressPolicy(EgressLedger(self.root / "_egress" / "ledger.jsonl"))
        self._git_client = GitHttpClient(egress=self.egress) if git_client is _DEFAULT else git_client
        self.jobs = job_store or PocketJobStore(self.root / "_state")
        self.indexes = index_store or WorkspaceIndexStore(self.root / "_state" / "indexes")
        self.rules = ProjectRulesStore(self.root / "_state" / "rules")
        self._credential_resolver = credential_resolver or resolve_custody_credential
        self._device_state_provider = device_state_provider
        self.pacer = pacer or ThermalPacer()
        self.perf = PerfBudget(self.pacer)
        self._perf_store = PerfRecordStore(self.root / "_state" / "perf")
        self._perf_heavy_lock = threading.RLock()
        self._perf_active: str = ""
        self._device_state = DeviceState(source="unknown")
        self._pacing_state: PacingDecision = self.pacer.decide(self._device_state)
        self._sleeper: Callable[[float], None] = time.sleep
        self._assessments: dict[str, ImportAssessment] = {}
        self._clone_meta: dict[str, dict[str, Any]] = {}
        self._fast: FastPathDispatcher | None = None
        self.generation = GenerationSlot(generator)
        self.patches = PatchStore(self.root / "_state" / "patches")
        self.tasks = TaskStore(self.root / "_state" / "tasks")
        self.plans = PlanStore(self.root / "_state" / "plans")
        self.notifications = NotificationStore(self.root / "_state" / "notifications")
        self.undo = UndoStore(self.root / "_state" / "undo")
        self.recovery = RecoveryStore(self.root / "_state" / "recovery")
        self._recovery_fault_hook: Callable[[str], None] | None = None
        self._test_state_root = self.root / "_state" / "testruns"
        self._build_state_root = self.root / "_state" / "builds"
        self._git_lock = threading.RLock()
        self._commit_previews: dict[str, dict[str, Any]] = {}
        self._push_previews: dict[str, dict[str, Any]] = {}
        self._git_audit_path = self.root / "_state" / "git_audit.jsonl"
        self._git_audit_path.parent.mkdir(parents=True, exist_ok=True)
        self._git_results_dir = self.root / "_state" / "git_results"
        self._git_results_dir.mkdir(parents=True, exist_ok=True)
        self._git_fault_hook: Callable[[str], None] | None = None
        self._generation_totals: dict[str, Any] = {
            "attempts": 0,
            "accepted": 0,
            "rejected": 0,
            "executed_ok": 0,
            "executed_failed": 0,
            "rejection_reasons": {},
            "model_calls": 0,
            "latency_ms": [],
        }

    # -- cards -------------------------------------------------------------

    def _to_card(self, assessment: ImportAssessment) -> PocketInspectionCard:
        can_run, reason = assessment.can_request_run()
        findings = tuple(
            {
                "code": f.code,
                "severity": f.severity.value,
                "file": f.file_rel_path,
                "detail": f.detail,
            }
            for f in assessment.security.findings
        )
        meta = self._clone_meta.get(assessment.workspace_id, {})
        index = self.indexes.load(assessment.workspace_id) or {}
        pacing = self.current_pacing()
        return PocketInspectionCard(
            workspace_id=assessment.workspace_id,
            source_label=assessment.source_label,
            category=assessment.compatibility.category.value,
            support_level=assessment.compatibility.support_level.value,
            detected_languages=assessment.compatibility.detected_languages,
            detected_dependencies=assessment.compatibility.detected_dependencies,
            compatibility_reason=assessment.compatibility.reason,
            security_overall_severity=assessment.security.overall_severity.value,
            security_findings=findings,
            run_approved=assessment.run_approved_by_user,
            dependency_download_approved=assessment.dependency_download_approved,
            can_run=can_run,
            block_reason="" if can_run else reason,
            source_mode=str(meta.get("source_mode", "")),
            clone_state=str(meta.get("clone_state", "")),
            history_available=bool(meta.get("history_available", False)),
            index_files=int(index.get("file_count", 0) or 0),
            branch=str(meta.get("branch", "")),
            head=str(meta.get("head", "")),
            job_id=str(meta.get("job_id", "")),
            pacing_state=pacing.visible,
        )

    def _require(self, workspace_id: str) -> ImportAssessment:
        assessment = self._assessments.get(workspace_id)
        if assessment is None:
            raise KeyError("unknown_workspace")
        return assessment

    # -- repo submission ---------------------------------------------------

    def _archive_import(
        self,
        url: str,
        *,
        cloner: ClonerFn,
        workspace_id: str | None = None,
        source_mode: str = "archive_snapshot_fallback",
        fallback_reason: str = "",
        user_confirmed_network: bool = False,
        gated: bool = False,
    ) -> PocketInspectionCard:
        staging_root = self.root / "_staging_import"
        staging_root.mkdir(parents=True, exist_ok=True)
        clone_target = staging_root / f"import_{uuid.uuid4().hex[:8]}"
        clone_target.mkdir(parents=True, exist_ok=True)
        try:
            if gated:
                if not user_confirmed_network:
                    raise PermissionError("network_permission_required")
                archive_grant = self.egress.grant(
                    "codeload.github.com",
                    purpose="archive_fallback",
                    user_confirmed=True,
                    workspace_id=workspace_id or "",
                    uses=1,
                )
                self.egress.authorize(
                    "https://codeload.github.com/", purpose="archive_fallback", workspace_id=workspace_id or ""
                )
                cloner(url, clone_target)
                self.egress.record_transfer(
                    archive_grant,
                    url="https://codeload.github.com/",
                    purpose="archive_fallback",
                    workspace_id=workspace_id or "",
                    bytes_out=0,
                    bytes_in=_pack_size(clone_target),
                )
            else:
                cloner(url, clone_target)
            assessment = self.importer.import_local_snapshot(clone_target, source_label=url)
        finally:
            shutil.rmtree(clone_target, ignore_errors=True)
        self._assessments[assessment.workspace_id] = assessment
        self._clone_meta[assessment.workspace_id] = {
            "source_mode": source_mode,
            "clone_state": "imported",
            "history_available": False,
            "fallback_reason": fallback_reason,
        }
        self._reindex_workspace(assessment.workspace_id, assessment.workspace_path)
        return self._to_card(assessment)

    def _resolve_credential(self, handle: str | None) -> GitCredential | None:
        if not handle:
            return None
        try:
            return self._credential_resolver(handle)
        except PermissionError as exc:
            raise GitError("credential_unavailable", str(exc)[:60]) from exc

    def submit_repo_link(
        self,
        repo_link: str,
        *,
        user_confirmed_network: bool = False,
        depth: int | None = None,
        branch: str | None = None,
        credential_handle: str | None = None,
        transport: str = "auto",
    ) -> PocketInspectionCard:
        """Clone a repo into an isolated workspace, then classify and scan it.

        Default path: real Git clone with history. Archive snapshot is a
        labelled fallback only when the real transport cannot proceed.
        """
        kind, value = validate_repo_link(repo_link)
        if kind != "url":
            raise ValueError("Only GitHub URLs can be imported from Pocket Runtime.")

        if transport not in ("auto", "git", "archive"):
            raise ValueError("invalid_transport_mode")

        if transport == "archive" or (transport == "auto" and self._cloner is not None and self._git_client is None):
            cloner = self._cloner or self._fallback_cloner
            if cloner is None:
                raise RuntimeError("Repository archive transport is unavailable.")
            return self._archive_import(
                value,
                cloner=cloner,
                source_mode="archive_snapshot_fallback",
                fallback_reason="transport_mode_archive",
                gated=(cloner is self._fallback_cloner),
                user_confirmed_network=user_confirmed_network,
            )

        if self._cloner is not None and transport == "auto":
            # Caller injected a custom cloner (tests/offline fixtures).
            return self._archive_import(
                value,
                cloner=self._cloner,
                source_mode="archive_snapshot_fallback",
                fallback_reason="injected_cloner",
            )

        if self._git_client is None:
            if self._fallback_cloner is not None:
                return self._archive_import(
                    value,
                    cloner=self._fallback_cloner,
                    source_mode="archive_snapshot_fallback",
                    fallback_reason="git_transport_unavailable",
                    gated=True,
                    user_confirmed_network=user_confirmed_network,
                )
            raise RuntimeError("Git transport is unavailable.")

        credential = self._resolve_credential(credential_handle)
        if not user_confirmed_network:
            host = (urlparse(value).hostname or "").lower()
            self.egress.ledger.record(
                destination=host,
                port=443,
                purpose="git_clone",
                workspace_id="",
                bytes_out=0,
                bytes_in=0,
                allowed=False,
                reason="network_permission_required",
            )
            raise PermissionError("network_permission_required")
        workspace_id = uuid.uuid4().hex[:12]
        meta = {
            "url": value,
            "depth": depth,
            "branch": branch,
            "credential_handle": credential_handle or "",
            "workspace_id": workspace_id,
            "user_confirmed_network": bool(user_confirmed_network),
        }
        job = self.jobs.create("clone", list(_CLONE_STEPS), workspace_id=workspace_id, meta=meta)
        try:
            grant_hosts(
                self.egress,
                value,
                purpose="git_clone",
                user_confirmed=user_confirmed_network,
                workspace_id=workspace_id,
                uses=8,
            )
            job = self._run_clone_job(job.job_id, credential=credential)
        except Exception:
            self._cleanup_staging(job.job_id)
            raise

        if job.state == "completed":
            assessment = self._assessments.get(workspace_id)
            if assessment is None:
                raise GitError("clone_completed_without_workspace")
            return self._to_card(assessment)
        if job.state == "paused":
            raise PocketClonePaused(job.job_id, job.pause_reason or "paused")
        if job.state == "stopped":
            self._cleanup_staging(job.job_id)
            raise GitError("clone_cancelled")
        error_code = job.error or "clone_failed"
        self._cleanup_staging(job.job_id)
        if (
            error_code in _FALLBACK_ELIGIBLE
            and self._fallback_cloner is not None
            and transport == "auto"
        ):
            return self._archive_import(
                value,
                cloner=self._fallback_cloner,
                source_mode="archive_snapshot_fallback",
                fallback_reason=error_code,
                gated=True,
                user_confirmed_network=user_confirmed_network,
            )
        raise GitError(error_code)

    def submit_local_snapshot(self, source_dir: Path, *, source_label: str = "") -> PocketInspectionCard:
        """Import a caller-selected snapshot; the Android repo-link screen does not expose this path."""
        assessment = self.importer.import_local_snapshot(source_dir, source_label=source_label)
        self._assessments[assessment.workspace_id] = assessment
        self._clone_meta[assessment.workspace_id] = {
            "source_mode": "local_snapshot",
            "clone_state": "imported",
            "history_available": False,
        }
        self._reindex_workspace(assessment.workspace_id, assessment.workspace_path)
        return self._to_card(assessment)

    # -- clone job steps ---------------------------------------------------

    def _staging_root(self, job_id: str) -> Path:
        if not job_id or any(ch not in "0123456789abcdef-" for ch in job_id):
            raise GitError("invalid_job_id")
        target = (self.root / "_staging" / job_id).resolve()
        if not target.is_relative_to(self.root):
            raise GitError("invalid_job_id")
        return target

    def _staging_repo_dir(self, job_id: str) -> Path:
        return self._staging_root(job_id) / "repo"

    def _cleanup_staging(self, job_id: str) -> None:
        try:
            root = self._staging_root(job_id)
        except GitError:
            return
        shutil.rmtree(root, ignore_errors=True)

    def _plan_from_result(self, result: dict[str, Any]) -> FetchPlan:
        plan = result["plan"]
        return FetchPlan(
            branch=str(plan["branch"]),
            head_commit=str(plan["head_commit"]),
            refs=dict(plan["refs"]),
            wants=tuple(plan["wants"]),
            depth=plan.get("depth"),
        )

    def _clone_step_fns(
        self,
        job_id: str,
        *,
        url: str,
        workspace_id: str,
        depth: int | None,
        branch: str | None,
        credential: GitCredential | None,
    ) -> dict[str, Callable[[PocketJob], Any]]:
        client = self._git_client

        def request_refs(job: PocketJob) -> dict[str, Any]:
            advertised = client.fetch_advertisement(url, credential=credential, workspace_id=workspace_id)
            plan = plan_clone(advertised, CloneSpec(url=url, depth=depth, branch=branch))
            return {
                "plan": {
                    "branch": plan.branch,
                    "head_commit": plan.head_commit,
                    "refs": dict(plan.refs),
                    "wants": list(plan.wants),
                    "depth": plan.depth,
                },
                "capabilities": sorted(advertised.capabilities),
                "advertised_shallow": list(advertised.shallow),
            }

        def fetch_pack(job: PocketJob) -> dict[str, Any]:
            plan = self._plan_from_result(job.step_results["request_refs"])
            staging_root = self._staging_root(job.job_id)
            staging_repo = self._staging_repo_dir(job.job_id)
            shutil.rmtree(staging_root, ignore_errors=True)
            staging_repo.mkdir(parents=True, exist_ok=True)

            def _cancelled() -> bool:
                try:
                    latest = self.jobs.get(job.job_id)
                except KeyError:
                    return False
                return latest.state == "stopped" or latest.control == "user"

            try:
                shallow_after, pack_bytes = client.fetch_pack(
                    url,
                    plan,
                    credential=credential,
                    workspace_id=workspace_id,
                    cancel_check=_cancelled,
                )
                counts = install_pack(
                    staging_repo,
                    url=url,
                    plan=plan,
                    pack_bytes=pack_bytes,
                    shallow_after=shallow_after,
                )
            except CloneCancelled:
                self._cleanup_staging(job.job_id)
                raise
            except Exception:
                self._cleanup_staging(job.job_id)
                raise
            return {"counts": counts, "pack_bytes": len(pack_bytes), "shallow": bool(plan.depth)}

        def checkout_worktree(job: PocketJob) -> dict[str, Any]:
            staging_repo = self._staging_repo_dir(job.job_id)
            if not staging_repo.is_dir():
                raise GitError("clone_staging_lost")
            repo = GitRepo(staging_repo, allowed_root=self.root)
            return repo.checkout_head()

        def publish_workspace(job: PocketJob) -> dict[str, Any]:
            final = (self.root / workspace_id).resolve()
            if not final.is_relative_to(self.root):
                raise GitError("workspace_outside_root")
            staging_repo = self._staging_repo_dir(job.job_id)
            if staging_repo.is_dir():
                if final.exists():
                    shutil.rmtree(final)
                os.replace(staging_repo, final)
            self._cleanup_staging(job.job_id)
            if not (final / ".git").is_dir():
                raise GitError("clone_staging_lost")
            assessment = self.importer.assess_existing(
                final, workspace_id=workspace_id, source_label=url
            )
            self._assessments[workspace_id] = assessment
            plan_result = job.step_results.get("request_refs", {})
            plan = plan_result.get("plan", {})
            fetch_result = job.step_results.get("fetch_pack", {})
            checkout_result = job.step_results.get("checkout_worktree", {})
            self._clone_meta[workspace_id] = {
                "source_mode": "git_clone",
                "clone_state": "published",
                "history_available": True,
                "url": url,
                "credential_handle": str(job.meta.get("credential_handle") or ""),
                "branch": plan.get("branch", ""),
                "head": plan.get("head_commit", ""),
                "shallow": bool(fetch_result.get("shallow", False)),
                "depth": depth,
                "job_id": job.job_id,
                "counts": fetch_result.get("counts", {}),
                "checked_out_files": checkout_result.get("files", 0),
                "skipped_entries": len(checkout_result.get("skipped", []) or []),
            }
            index = self._reindex_workspace(workspace_id, final)
            return {"workspace_id": workspace_id, "index_files": index["file_count"]}

        return {
            "request_refs": request_refs,
            "fetch_pack": fetch_pack,
            "checkout_worktree": checkout_worktree,
            "publish_workspace": publish_workspace,
        }

    def _pacing_gate(self, job: PocketJob, step: str) -> str | None:
        decision = self.current_pacing()
        job.meta["pacing"] = decision.visible
        self.jobs.save(job)
        if decision.action == "pause":
            job.pause_reason = decision.reason
            self.jobs.save(job)
            return "pause"
        if decision.action == "stop":
            return "stop"
        if decision.action == "throttle" and decision.delay_seconds > 0:
            self._sleeper(min(float(decision.delay_seconds), 5.0))
        return None

    def _run_clone_job(
        self,
        job_id: str,
        *,
        credential: GitCredential | None = None,
    ) -> PocketJob:
        job = self.jobs.get(job_id)
        meta = job.meta
        if credential is None and meta.get("credential_handle"):
            credential = self._resolve_credential(str(meta["credential_handle"]))
        fns = self._clone_step_fns(
            job_id,
            url=str(meta["url"]),
            workspace_id=str(meta["workspace_id"]),
            depth=meta.get("depth"),
            branch=meta.get("branch"),
            credential=credential,
        )
        runner = PocketJobRunner(self.jobs)
        final = runner.run(job_id, fns, before_step=self._pacing_gate)
        if final.state == "failed":
            self._cleanup_staging(job_id)
        return final

    # -- job control -------------------------------------------------------

    def _job_dict(self, job: PocketJob) -> dict[str, Any]:
        return {
            "job_id": job.job_id,
            "kind": job.kind,
            "workspace_id": job.workspace_id,
            "state": job.state,
            "steps": list(job.steps),
            "completed_steps": list(job.completed_steps),
            "next_step": job.next_step(),
            "step_attempts": dict(job.step_attempts),
            "control": job.control,
            "control_owner": job.control_owner,
            "pause_reason": job.pause_reason,
            "error": job.error,
            "meta": {
                k: v
                for k, v in job.meta.items()
                if k
                in (
                    "url",
                    "depth",
                    "branch",
                    "workspace_id",
                    "pacing",
                    "agent_id",
                    "timeout_seconds",
                    "task_id",
                    "toolchain",
                    "plan",
                )
            },
        }

    def _resolve_job(self, workspace_or_job: str) -> PocketJob:
        try:
            return self.jobs.get(workspace_or_job)
        except KeyError:
            pass
        job = self.jobs.latest_for_workspace(workspace_or_job)
        if job is None:
            raise KeyError("unknown_job")
        return job

    def pause_job(self, workspace_or_job: str) -> dict[str, Any]:
        job = self.jobs.request_pause(self._resolve_job(workspace_or_job).job_id)
        return self._job_dict(job)

    def stop_job(self, workspace_or_job: str) -> dict[str, Any]:
        job = self.jobs.request_stop(self._resolve_job(workspace_or_job).job_id)
        if job.kind == "clone":
            self._cleanup_staging(job.job_id)
        return self._job_dict(job)

    def take_control(self, workspace_or_job: str) -> dict[str, Any]:
        job = self.jobs.take_control(self._resolve_job(workspace_or_job).job_id)
        return self._job_dict(job)

    def resume_job(self, workspace_or_job: str) -> dict[str, Any]:
        job = self._resolve_job(workspace_or_job)
        if job.kind == "test":
            if job.control == "user":
                raise JobControlError("user_took_control")
            if job.state in ("completed", "failed", "stopped"):
                return self._job_dict(job)
            self.jobs.request_resume(job.job_id)
            final = self._run_test_job(job.job_id)
            return self._job_dict(final)
        if job.kind != "clone":
            raise JobControlError("unsupported_job_kind")
        if job.control == "user":
            raise JobControlError("user_took_control")
        if job.state in ("completed", "failed", "stopped"):
            return self._job_dict(job)
        self.jobs.request_resume(job.job_id)
        if "fetch_pack" not in job.completed_steps:
            grant_hosts(
                self.egress,
                str(job.meta["url"]),
                purpose="git_clone",
                user_confirmed=True,
                workspace_id=str(job.meta["workspace_id"]),
                uses=8,
            )
        final = self._run_clone_job(job.job_id)
        return self._job_dict(final)

    def job_control(self, workspace_or_job: str, action: str) -> dict[str, Any]:
        if action == "pause":
            return self.pause_job(workspace_or_job)
        if action == "resume":
            return self.resume_job(workspace_or_job)
        if action == "stop":
            return self.stop_job(workspace_or_job)
        if action == "take_control":
            return self.take_control(workspace_or_job)
        raise ValueError("invalid_job_action")

    def clone_state(self, workspace_id: str) -> dict[str, Any]:
        self._require(workspace_id)
        meta = dict(self._clone_meta.get(workspace_id, {}))
        job = self.jobs.latest_for_workspace(workspace_id)
        state = str(meta.get("clone_state") or (job.state if job else "unknown"))
        return {
            "workspace_id": workspace_id,
            "source_mode": str(meta.get("source_mode", "")),
            "clone_state": state,
            "history_available": bool(meta.get("history_available", False)),
            "branch": str(meta.get("branch", "")),
            "head": str(meta.get("head", "")),
            "shallow": bool(meta.get("shallow", False)),
            "fallback_reason": str(meta.get("fallback_reason", "")),
            "job": self._job_dict(job) if job is not None else None,
            "pacing": self.pacing_state(),
        }

    # -- git operations (real history/status/diff) -------------------------

    def _repo(self, workspace_id: str) -> GitRepo:
        assessment = self._require(workspace_id)
        if not (assessment.workspace_path / ".git").is_dir():
            raise GitError("not_a_git_workspace")
        return GitRepo(assessment.workspace_path, allowed_root=self.root)

    def git_log(self, workspace_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._repo(workspace_id).log(limit=limit)

    def git_branches(self, workspace_id: str) -> dict[str, Any]:
        return self._repo(workspace_id).branches()

    def git_status(self, workspace_id: str) -> dict[str, Any]:
        return self._repo(workspace_id).status()

    def git_diff(
        self,
        workspace_id: str,
        rev_a: str | None = None,
        rev_b: str | None = None,
        *,
        path: str | None = None,
    ) -> str:
        return self._repo(workspace_id).diff(rev_a, rev_b, path=path)

    # -- commit / push (explicit, approval-bound, crash-safe) --------------

    @staticmethod
    def _redact_remote(url: str) -> str:
        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        port = f":{parsed.port}" if parsed.port and parsed.port not in (443,) else ""
        return f"{parsed.scheme or 'https'}://{host}{port}{parsed.path or ''}"

    @staticmethod
    def _repo_slug(url: str) -> str:
        path = urlparse(str(url or "")).path.strip("/")
        return path[:-4] if path.endswith(".git") else path

    @staticmethod
    def _valid_sha(value: str) -> bool:
        return bool(re.fullmatch(r"[0-9a-f]{40}", str(value or "")))

    @staticmethod
    def _validate_branch_name(branch: str) -> str:
        name = str(branch or "").strip()
        if (
            not name
            or not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", name)
            or name.startswith(("-", ".", "/"))
            or name.endswith(("/", ".", ".lock"))
            or ".." in name
            or "//" in name
        ):
            raise GitError("invalid_branch_name")
        return name

    def _git_audit(self, event: str, workspace_id: str, **fields: Any) -> None:
        record: dict[str, Any] = {"ts": time.time(), "event": event, "workspace_id": str(workspace_id)}
        for key, value in fields.items():
            record[key] = scrub_obj(value, max_chars=240)
        line = json.dumps(record, sort_keys=True) + "\n"
        with self._git_lock:
            self._git_audit_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._git_audit_path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())

    def _save_git_result(self, workspace_id: str, result: dict[str, Any]) -> None:
        if not re.fullmatch(r"[0-9a-f]{12}", str(workspace_id or "")):
            return
        path = self._git_results_dir / f"{workspace_id}.json"
        payload = json.dumps(scrub_obj(result, max_chars=300), sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-git-", dir=str(self._git_results_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def _load_git_result(self, workspace_id: str) -> dict[str, Any]:
        path = self._git_results_dir / f"{workspace_id}.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _result_text(result: dict[str, Any]) -> str:
        if not result:
            return ""
        action = str(result.get("action") or "")
        status = str(result.get("status") or "")
        short = str(result.get("short") or "")[:7]
        branch = str(result.get("branch") or "")
        if action == "commit":
            return f"commit {short} {status}".strip()
        if action == "push":
            text = f"push {branch} {short} {status}".replace("  ", " ").strip()
            reason = str(result.get("reason") or "")
            if status != "success" and reason:
                text += f": {reason}"
            stage = str(result.get("stage") or "")
            if status != "success" and stage:
                text += f" ({stage})"
            return text
        return ""

    def _record_git_failure(
        self,
        workspace_id: str,
        action: str,
        reason: str,
        *,
        stage: str = "",
        branch: str = "",
        commit_sha: str = "",
        remote: str = "",
    ) -> dict[str, Any]:
        result = {
            "action": action,
            "status": "failed",
            "reason": str(reason),
            "stage": str(stage),
            "branch": str(branch),
            "commit_sha": str(commit_sha),
            "short": str(commit_sha)[:7],
            "remote": str(remote),
            "ts": time.time(),
        }
        self._save_git_result(workspace_id, result)
        self._git_audit(
            f"{action}_rejected",
            workspace_id,
            reason=reason,
            stage=stage,
            branch=branch,
            commit_sha=commit_sha,
        )
        return result

    def _credential_handle_for(self, workspace_id: str) -> str:
        meta = self._clone_meta.get(workspace_id, {})
        handle = str(meta.get("credential_handle") or "")
        if handle:
            return handle
        try:
            for job in reversed(self.jobs.by_workspace(workspace_id)):
                if job.kind == "clone" and job.state == "completed":
                    handle = str(job.meta.get("credential_handle") or "")
                    if handle:
                        return handle
        except Exception:  # noqa: BLE001 - handle lookup must not crash state reads
            return ""
        return ""

    @staticmethod
    def _commit_preview_id(
        workspace_id: str, branch: str, head: str, files: list[dict[str, Any]], diff_sha256: str
    ) -> str:
        bound = [
            {
                key: entry.get(key, "")
                for key in ("path", "change", "old_mode", "mode", "old_sha", "new_sha", "old_sha256", "new_sha256")
            }
            for entry in sorted(files, key=lambda item: item["path"])
        ]
        payload = {
            "workspace_id": workspace_id,
            "branch": branch,
            "head": head,
            "files": bound,
            "diff_sha256": diff_sha256,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    @staticmethod
    def _push_preview_id(
        workspace_id: str,
        branch: str,
        local_head: str,
        remote: str,
        remote_sha: str,
        ahead_shas: list[str],
    ) -> str:
        payload = {
            "workspace_id": workspace_id,
            "branch": branch,
            "local_head": local_head,
            "remote": remote,
            "remote_sha": remote_sha,
            "ahead": list(ahead_shas),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    @staticmethod
    def _message_suggestion(files: list[dict[str, Any]]) -> str:
        if not files:
            return ""
        changes = [str(entry.get("change") or "") for entry in files]
        if len(files) == 1:
            entry = files[0]
            verb = {"added": "Add", "deleted": "Remove"}.get(changes[0], "Update")
            text = f"{verb} {entry['path']}"
        elif all(change == "added" for change in changes):
            text = f"Add {len(files)} files"
        elif all(change == "deleted" for change in changes):
            text = f"Remove {len(files)} files"
        else:
            text = f"Update {len(files)} files"
        return text[:72]

    def _recover_commit_pending(self, repo: GitRepo, workspace_id: str) -> dict[str, Any]:
        recovery = repo.recover_pending_commit()
        state = str(recovery.get("state") or "")
        if state == "completed" and recovery.get("resumed"):
            commit_sha = str(recovery.get("commit_sha") or "")
            result = {
                "action": "commit",
                "status": "success",
                "reason": "resumed_after_interrupt",
                "stage": "",
                "branch": str(recovery.get("branch") or ""),
                "commit_sha": commit_sha,
                "short": commit_sha[:7],
                "parent": str(recovery.get("parent") or ""),
                "file_count": len(recovery.get("selected_paths") or []),
                "ts": time.time(),
            }
            self._save_git_result(workspace_id, result)
            self._git_audit(
                "commit_resumed",
                workspace_id,
                branch=result["branch"],
                commit_sha=commit_sha,
                parent=result["parent"],
            )
        elif state not in ("none", "completed"):
            self._git_audit("commit_recovery_blocked", workspace_id, state=state)
        return recovery

    def git_state(self, workspace_id: str) -> dict[str, Any]:
        with self._git_lock:
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            status = repo.status()
            branches = repo.branches()
            conflicted = repo.unmerged_paths()
            in_progress = repo.in_progress_state()
            changed_all = (
                set(status.get("modified") or [])
                | set(status.get("deleted") or [])
                | set(status.get("untracked") or [])
            )
            staged = sorted(p for p in self._staged_selection(repo) if p in changed_all)
            current = str(branches.get("current") or "")
            head = str(branches.get("head") or "")
            commits = repo.log(limit=1) if head else []
            last_commit = commits[0] if commits else None
            upstream = str((branches.get("remote") or {}).get(current) or "") if current else ""
            ahead: list[dict[str, Any]] = []
            ahead_count = 0
            behind_count = 0
            fast_forward = True
            diverged = False
            ahead_reason = ""
            if current and upstream:
                info = repo.ahead_commits(current, upstream)
                ahead = info["ahead"]
                ahead_count = int(info["ahead_count"])
                behind_count = int(info["behind_count"])
                fast_forward = bool(info["fast_forward"])
                diverged = bool(info["diverged"])
            elif current:
                ahead_reason = "no_upstream"
            remote = ""
            try:
                remote = self._redact_remote(repo.remote_url())
            except GitError:
                remote = ""
            try:
                push_tx = repo.read_checkpoint("push_tx")
            except GitError:
                push_tx = {"state": "corrupt"}
            push_pending: dict[str, Any] | None = None
            if push_tx:
                push_pending = {
                    "state": str(push_tx.get("state") or ""),
                    "branch": str(push_tx.get("branch") or ""),
                    "old_remote": str(push_tx.get("old_remote") or ""),
                    "local_head": str(push_tx.get("local_head") or ""),
                    "short": str(push_tx.get("local_head") or "")[:7],
                    "ts": float(push_tx.get("ts") or 0),
                }
            last_result = self._load_git_result(workspace_id)
            recovery_blocked = recovery.get("state") not in ("none", "completed")
            return {
                "workspace_id": workspace_id,
                "branch": current,
                "head": head,
                "head_short": head[:7],
                "last_commit": last_commit,
                "last_commit_sha": str(last_commit["sha"]) if last_commit else "",
                "clean": bool(status.get("clean")),
                "dirty": not bool(status.get("clean")),
                "modified": list(status.get("modified") or []),
                "deleted": list(status.get("deleted") or []),
                "untracked": list(status.get("untracked") or []),
                "staged": staged,
                "conflicted": conflicted,
                "in_progress": in_progress,
                "remote": remote,
                "upstream_sha": upstream,
                "ahead": ahead,
                "ahead_count": ahead_count,
                "behind_count": behind_count,
                "fast_forward": fast_forward,
                "diverged": diverged,
                "ahead_reason": ahead_reason,
                "recovery": recovery,
                "recovery_blocked": recovery_blocked,
                "push_pending": push_pending,
                "last_result": last_result,
                "last_result_text": self._result_text(last_result),
            }

    @staticmethod
    def _blocked_commit_preview(
        workspace_id: str,
        reason: str,
        *,
        files: list[dict[str, Any]] | None = None,
        selected: list[str] | None = None,
        blocked_files: list[dict[str, str]] | None = None,
        branch: str = "",
        head: str = "",
        diff: str = "",
        message_suggestion: str = "",
        detail: str = "",
    ) -> dict[str, Any]:
        return {
            "workspace_id": workspace_id,
            "status": "blocked",
            "reason": reason,
            "detail": detail,
            "preview_id": "",
            "branch": branch,
            "head": head,
            "head_short": head[:7],
            "files": files or [],
            "selected_paths": sorted(selected or []),
            "blocked_files": blocked_files or [],
            "diff": diff,
            "diff_sha256": hashlib.sha256(diff.encode("utf-8")).hexdigest(),
            "message_suggestion": message_suggestion,
        }

    def git_commit_preview(self, workspace_id: str, paths: list[str] | None = None) -> dict[str, Any]:
        with self._git_lock:
            assessment = self._require(workspace_id)
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            if recovery.get("state") not in ("none", "completed"):
                return self._blocked_commit_preview(workspace_id, "commit_state_ambiguous")
            try:
                _head_ref, head = repo.assert_commit_supported()
            except GitError as exc:
                return self._blocked_commit_preview(workspace_id, exc.code, detail=exc.detail)
            status = repo.status()
            current = str(repo.branches().get("current") or "")
            changed: dict[str, str] = {}
            for rel in status.get("untracked") or []:
                changed[rel] = "added"
            for rel in status.get("modified") or []:
                changed[rel] = "modified"
            for rel in status.get("deleted") or []:
                changed[rel] = "deleted"
            if ".gitmodules" in changed:
                self._git_audit(
                    "commit_previewed",
                    workspace_id,
                    status="blocked",
                    reason="unsupported_submodule",
                    branch=current,
                    head=head,
                )
                return self._blocked_commit_preview(
                    workspace_id,
                    "unsupported_submodule",
                    detail=".gitmodules",
                    branch=current,
                    head=head,
                )
            selection_source = "explicit"
            if paths is None:
                staged_sel = sorted(p for p in self._staged_selection(repo) if p in changed)
                if staged_sel:
                    selected = staged_sel
                    selection_source = "staged"
                else:
                    selected = sorted(changed)
                    selection_source = "all_changed"
            else:
                if not isinstance(paths, list) or len(paths) > 500:
                    raise GitError("invalid_selection")
                tracked = set(repo.tree_files(head).keys())
                ignore_file = assessment.workspace_path / ".gitignore"
                ignore_rules = (
                    ignore_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    if ignore_file.is_file() and not ignore_file.is_symlink()
                    else []
                )
                explicit: set[str] = set()
                for raw in paths:
                    if not isinstance(raw, str) or not raw:
                        raise GitError("invalid_selection")
                    repo._validate_worktree_path(raw)
                    if raw not in changed:
                        if raw not in tracked and is_ignored(raw, ignore_rules):
                            raise GitError("ignored_file_excluded", raw)
                        raise GitError("file_not_changed", raw)
                    explicit.add(raw)
                selected = sorted(explicit)
            if not changed:
                self._git_audit("commit_previewed", workspace_id, status="blocked", reason="nothing_to_commit")
                return self._blocked_commit_preview(
                    workspace_id, "nothing_to_commit", branch=current, head=head
                )
            try:
                snapshot_all = repo.selection_snapshot(sorted(changed))
            except GitError as exc:
                return self._blocked_commit_preview(
                    workspace_id, exc.code, detail=exc.detail, branch=current, head=head
                )
            selected_set = set(selected)
            entries_by_path = {entry["path"]: entry for entry in snapshot_all["files"]}
            selected_entries = [entries_by_path[path] for path in sorted(selected_set)]
            findings = {
                entry["path"]: analyze_candidate(entry["path"], str(entry.get("diff") or ""))
                for entry in snapshot_all["files"]
            }
            files_public = [
                {
                    "path": entry["path"],
                    "change": entry["change"],
                    "selected": entry["path"] in selected_set,
                    "blocked": bool(findings[entry["path"]]),
                    "block_reason": findings[entry["path"]],
                }
                for entry in snapshot_all["files"]
            ]
            blocked_selected = [
                {"path": entry["path"], "reason": findings[entry["path"]]}
                for entry in selected_entries
                if findings[entry["path"]]
            ]
            safe_diff = "".join(
                str(entry.get("diff") or "") for entry in selected_entries if not findings[entry["path"]]
            )
            suggestion = self._message_suggestion(selected_entries)
            if not selected:
                reason = "empty_selection"
                self._git_audit(
                    "commit_previewed", workspace_id, status="blocked", reason=reason, changed_count=len(changed)
                )
                return self._blocked_commit_preview(
                    workspace_id,
                    reason,
                    files=files_public,
                    selected=[],
                    branch=current,
                    head=head,
                    message_suggestion="",
                )
            if blocked_selected:
                names = [item["path"] for item in blocked_selected]
                self._git_audit(
                    "commit_previewed",
                    workspace_id,
                    status="blocked",
                    reason="secret_guard_blocked",
                    blocked_files=names,
                )
                return self._blocked_commit_preview(
                    workspace_id,
                    "secret_guard_blocked",
                    files=files_public,
                    selected=selected,
                    blocked_files=blocked_selected,
                    branch=current,
                    head=head,
                    diff=safe_diff,
                    message_suggestion=suggestion,
                    detail=", ".join(names),
                )
            check = repo.whitespace_check(selected)
            if not check["ok"]:
                self._git_audit(
                    "commit_previewed",
                    workspace_id,
                    status="blocked",
                    reason="diff_check_failed",
                    branch=current,
                    head=head,
                )
                blocked = self._blocked_commit_preview(
                    workspace_id,
                    "diff_check_failed",
                    files=files_public,
                    selected=selected,
                    branch=current,
                    head=head,
                    diff="".join(
                        str(entry.get("diff") or "")
                        for entry in selected_entries
                        if not findings[entry["path"]]
                    ),
                    message_suggestion=suggestion,
                    detail=check["output"],
                )
                blocked["check_output"] = check["output"]
                blocked["selection_source"] = selection_source
                return blocked
            selected_diff = "".join(str(entry.get("diff") or "") for entry in selected_entries)
            diff_sha256 = hashlib.sha256(selected_diff.encode("utf-8")).hexdigest()
            preview_id = self._commit_preview_id(workspace_id, current, head, selected_entries, diff_sha256)
            self._commit_previews[preview_id] = {
                "workspace_id": workspace_id,
                "branch": current,
                "head": head,
                "paths": sorted(selected),
                "files": selected_entries,
                "diff_sha256": diff_sha256,
                "ts": time.time(),
            }
            if len(self._commit_previews) > 32:
                oldest = sorted(self._commit_previews.items(), key=lambda item: item[1]["ts"])[:8]
                for key, _value in oldest:
                    self._commit_previews.pop(key, None)
            self._git_audit(
                "commit_previewed",
                workspace_id,
                status="ready",
                preview_id=preview_id,
                branch=current,
                head=head,
                selected_count=len(selected),
            )
            return {
                "workspace_id": workspace_id,
                "status": "ready",
                "reason": "",
                "detail": "",
                "preview_id": preview_id,
                "branch": current,
                "head": head,
                "head_short": head[:7],
                "files": files_public,
                "selected_paths": sorted(selected),
                "blocked_files": [],
                "diff": selected_diff,
                "diff_sha256": diff_sha256,
                "message_suggestion": suggestion,
                "check_output": "",
                "selection_source": selection_source,
            }

    def git_commit(
        self,
        workspace_id: str,
        message: str,
        preview_id: str,
        selected_paths: list[str],
        *,
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        if not user_confirmed:
            self._record_git_failure(workspace_id, "commit", "explicit_commit_approval_required", stage="permission")
            raise PermissionError("explicit_commit_approval_required")
        with self._git_lock:
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            if recovery.get("state") not in ("none", "completed"):
                self._record_git_failure(workspace_id, "commit", "commit_state_ambiguous", stage="recovery")
                raise GitError("commit_state_ambiguous")
            try:
                repo._normalize_message(str(message or ""))
            except GitError as exc:
                self._record_git_failure(workspace_id, "commit", exc.code, stage="message")
                raise
            preview = self._commit_previews.get(str(preview_id or ""))
            if preview is None or preview.get("workspace_id") != workspace_id:
                self._record_git_failure(workspace_id, "commit", "stale_preview", stage="stale_preview")
                raise GitError("stale_preview")
            paths = list(preview["paths"])
            if not isinstance(selected_paths, list) or sorted(str(p) for p in selected_paths) != paths:
                self._record_git_failure(
                    workspace_id,
                    "commit",
                    "stale_preview",
                    stage="stale_preview",
                    branch=preview["branch"],
                    commit_sha=preview["head"],
                )
                raise GitError("stale_preview")
            try:
                current_snap = repo.selection_snapshot(paths)
            except GitError as exc:
                if exc.code == "file_not_changed":
                    self._record_git_failure(
                        workspace_id, "commit", "stale_preview", stage="stale_preview", branch=preview["branch"]
                    )
                    raise GitError("stale_preview") from exc
                self._record_git_failure(
                    workspace_id, "commit", exc.code, stage="git", branch=preview["branch"]
                )
                raise
            current_id = self._commit_preview_id(
                workspace_id, current_snap["branch"], current_snap["head"], current_snap["files"], current_snap["diff_sha256"]
            )
            if (
                current_id != preview_id
                or current_snap["head"] != preview["head"]
                or current_snap["branch"] != preview["branch"]
                or current_snap["files"] != preview["files"]
            ):
                self._commit_previews.pop(str(preview_id), None)
                self._record_git_failure(
                    workspace_id,
                    "commit",
                    "stale_preview",
                    stage="stale_preview",
                    branch=preview["branch"],
                    commit_sha=preview["head"],
                )
                raise GitError("stale_preview")
            for entry in current_snap["files"]:
                if analyze_candidate(entry["path"], str(entry.get("diff") or "")):
                    self._commit_previews.pop(str(preview_id), None)
                    names = ", ".join(sorted(item["path"] for item in current_snap["files"]))
                    self._record_git_failure(
                        workspace_id,
                        "commit",
                        "secret_guard_blocked",
                        stage="secret_guard",
                        branch=preview["branch"],
                        commit_sha=preview["head"],
                    )
                    self._git_audit(
                        "commit_blocked",
                        workspace_id,
                        branch=preview["branch"],
                        head=preview["head"],
                        reason="secret_guard_blocked",
                    )
                    raise GitError("secret_guard_blocked", names)
            check = repo.whitespace_check(paths)
            if not check["ok"]:
                self._commit_previews.pop(str(preview_id), None)
                self._record_git_failure(
                    workspace_id,
                    "commit",
                    "diff_check_failed",
                    stage="diff_check",
                    branch=preview["branch"],
                    commit_sha=preview["head"],
                )
                raise GitError("diff_check_failed", check["output"])
            try:
                outcome = repo.commit_selected(
                    paths,
                    str(message),
                    expected_files=preview["files"],
                    fault_hook=self._git_fault_hook,
                )
            except GitError as exc:
                self._record_git_failure(
                    workspace_id,
                    "commit",
                    exc.code,
                    stage="commit",
                    branch=preview["branch"],
                    commit_sha=preview["head"],
                )
                raise
            except BaseException:
                self._git_audit(
                    "commit_interrupted",
                    workspace_id,
                    preview_id=str(preview_id),
                    branch=preview["branch"],
                    head=preview["head"],
                )
                raise
            self._commit_previews.pop(str(preview_id), None)
            commit_sha = str(outcome["commit_sha"])
            branch = str(outcome["branch"])
            result = {
                "action": "commit",
                "status": "success",
                "reason": "",
                "stage": "",
                "branch": branch,
                "commit_sha": commit_sha,
                "short": commit_sha[:7],
                "parent": str(outcome["parent"]),
                "file_count": int(outcome["file_count"]),
                "ts": time.time(),
            }
            self._save_git_result(workspace_id, result)
            self._git_audit(
                "commit_applied",
                workspace_id,
                branch=branch,
                commit_sha=commit_sha,
                parent=result["parent"],
                file_count=result["file_count"],
            )
            assessment = self._require(workspace_id)
            self._reindex_workspace(workspace_id, assessment.workspace_path)
            return {
                **outcome,
                "status": "committed",
                "reason": "",
                "head": commit_sha,
                "head_short": commit_sha[:7],
                "last_result_text": self._result_text(result),
            }

    # -- git workflow: explicit stage, branch, conflict state (gap #6) -------

    @staticmethod
    def _staged_selection(repo: GitRepo) -> list[str]:
        try:
            checkpoint = repo.read_checkpoint("stage_selection") or {}
        except GitError:
            return []
        raw = checkpoint.get("paths") if isinstance(checkpoint, dict) else []
        if not isinstance(raw, list):
            return []
        return [str(p) for p in raw if isinstance(p, str) and p]

    def git_stage(self, workspace_id: str, paths: list[str], *, staged: bool = True) -> dict[str, Any]:
        """Explicit per-file stage selection (never an implicit add-all)."""
        with self._git_lock:
            self._require(workspace_id)
            repo = self._repo(workspace_id)
            if not isinstance(paths, list) or len(paths) > 500:
                raise GitError("invalid_selection")
            status = repo.status()
            changed = (
                set(status.get("modified") or [])
                | set(status.get("deleted") or [])
                | set(status.get("untracked") or [])
            )
            selection = set(self._staged_selection(repo))
            for raw in paths:
                if not isinstance(raw, str) or not raw:
                    raise GitError("invalid_selection")
                repo._validate_worktree_path(raw)
                if staged:
                    if raw not in changed:
                        raise GitError("file_not_changed", raw)
                    selection.add(raw)
                else:
                    if raw not in selection:
                        raise GitError("not_staged", raw)
                    selection.discard(raw)
            kept = sorted(p for p in selection if p in changed)
            repo.write_checkpoint("stage_selection", {"paths": kept, "ts": int(time.time())})
            self._git_audit("stage_selection_changed", workspace_id, staged_count=len(kept))
            branches = repo.branches()
            return {
                "workspace_id": workspace_id,
                "staged": kept,
                "changed": sorted(changed),
                "branch": str(branches.get("current") or ""),
                "head": str(branches.get("head") or ""),
            }

    def git_branch_create(
        self, workspace_id: str, name: str, *, user_confirmed: bool = False
    ) -> dict[str, Any]:
        if not user_confirmed:
            self._record_git_failure(
                workspace_id, "branch_create", "explicit_branch_confirmation_required", stage="permission"
            )
            raise PermissionError("explicit_branch_confirmation_required")
        with self._git_lock:
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            if recovery.get("state") not in ("none", "completed"):
                raise GitError("commit_state_ambiguous")
            branch = self._validate_branch_name(name)
            try:
                outcome = repo.create_branch(branch)
            except GitError as exc:
                self._record_git_failure(workspace_id, "branch_create", exc.code, stage="branch")
                raise
            self._git_audit("branch_created", workspace_id, branch=outcome["branch"], head=outcome["head"])
            return {
                "workspace_id": workspace_id,
                "status": "created",
                "reason": "",
                "branch": outcome["branch"],
                "head": outcome["head"],
                "branches": repo.branches(),
            }

    def git_branch_switch(
        self, workspace_id: str, name: str, *, user_confirmed: bool = False
    ) -> dict[str, Any]:
        if not user_confirmed:
            self._record_git_failure(
                workspace_id, "branch_switch", "explicit_branch_confirmation_required", stage="permission"
            )
            raise PermissionError("explicit_branch_confirmation_required")
        with self._git_lock:
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            if recovery.get("state") not in ("none", "completed"):
                raise GitError("commit_state_ambiguous")
            branch = self._validate_branch_name(name)
            try:
                outcome = repo.switch_branch(branch)
            except GitError as exc:
                self._record_git_failure(
                    workspace_id, "branch_switch", exc.code, stage="branch", branch=branch
                )
                raise
            try:
                repo.clear_checkpoint("stage_selection")
            except GitError:
                pass
            assessment = self._require(workspace_id)
            self._reindex_workspace(workspace_id, assessment.workspace_path)
            self._git_audit(
                "branch_switched", workspace_id, branch=outcome["branch"], head=outcome["head"]
            )
            return {
                "workspace_id": workspace_id,
                "status": "switched" if outcome["switched"] else "already_on",
                "reason": "",
                "branch": outcome["branch"],
                "head": outcome["head"],
                "files": int(outcome["files"]),
                "branches": repo.branches(),
            }

    def git_mark_resolved(
        self, workspace_id: str, relative_path: str, *, user_confirmed: bool = False
    ) -> dict[str, Any]:
        if not user_confirmed:
            raise PermissionError("explicit_mark_resolved_required")
        with self._git_lock:
            repo = self._repo(workspace_id)
            self._file_path(workspace_id, relative_path)
            try:
                outcome = repo.mark_resolved(relative_path)
            except GitError:
                raise
            self._git_audit(
                "conflict_mark_resolved",
                workspace_id,
                path=relative_path,
                remaining=len(outcome["conflicted_remaining"]),
            )
            return {
                "workspace_id": workspace_id,
                "status": "resolved",
                "reason": "",
                "path": relative_path,
                "staged": bool(outcome["staged"]),
                "conflicted": outcome["conflicted_remaining"],
                "in_progress": repo.in_progress_state(),
            }

    def git_abort(self, workspace_id: str, *, user_confirmed: bool = False) -> dict[str, Any]:
        if not user_confirmed:
            self._record_git_failure(
                workspace_id, "abort", "explicit_abort_confirmation_required", stage="permission"
            )
            raise PermissionError("explicit_abort_confirmation_required")
        with self._git_lock:
            repo = self._repo(workspace_id)
            try:
                outcome = repo.abort_in_progress()
            except GitError as exc:
                self._record_git_failure(workspace_id, "abort", exc.code, stage="abort")
                raise
            try:
                repo.clear_checkpoint("stage_selection")
            except GitError:
                pass
            assessment = self._require(workspace_id)
            self._reindex_workspace(workspace_id, assessment.workspace_path)
            self._git_audit(
                "operation_aborted",
                workspace_id,
                operation=outcome["operation"],
                restored=len(outcome["restored"]),
                removed=len(outcome["removed"]),
            )
            return {
                "workspace_id": workspace_id,
                "status": "aborted",
                "reason": "",
                **outcome,
            }

    @staticmethod
    def _blocked_push_state(workspace_id: str, branch: str, reason: str, detail: str = "") -> dict[str, Any]:
        return {
            "workspace_id": workspace_id,
            "branch": str(branch or ""),
            "status": "blocked",
            "reason": reason,
            "detail": detail,
            "preview_id": "",
            "remote": "",
            "remote_sha": "",
            "local_head": "",
            "head_short": "",
            "ahead": [],
            "ahead_count": 0,
            "behind_count": 0,
            "fast_forward": True,
            "diverged": False,
        }

    def _compute_push_state(self, repo: GitRepo, workspace_id: str, branch: str | None) -> dict[str, Any]:
        branches = repo.branches()
        current = str(branches.get("current") or "")
        local_map = branches.get("local") or {}
        remote_map = branches.get("remote") or {}
        target = str(branch or current or "").strip()
        state: dict[str, Any] = {
            "workspace_id": workspace_id,
            "branch": target,
            "current_branch": current,
            "status": "blocked",
            "reason": "",
            "preview_id": "",
            "remote": "",
            "url": "",
            "remote_sha": "",
            "local_head": "",
            "head_short": "",
            "ahead": [],
            "ahead_count": 0,
            "behind_count": 0,
            "fast_forward": True,
            "diverged": False,
        }
        if not current:
            state["reason"] = "detached_head"
            return state
        if not target:
            state["reason"] = "unknown_branch"
            return state
        try:
            target = self._validate_branch_name(target)
        except GitError:
            state["reason"] = "invalid_branch_name"
            return state
        state["branch"] = target
        local_sha = str(local_map.get(target) or "")
        if not local_sha:
            state["reason"] = "unknown_branch"
            return state
        state["local_head"] = local_sha
        state["head_short"] = local_sha[:7]
        try:
            url = repo.remote_url()
        except GitError as exc:
            state["reason"] = exc.code
            return state
        state["url"] = url
        state["remote"] = self._redact_remote(url)
        tracking = str(remote_map.get(target) or "")
        state["remote_sha"] = tracking
        if not tracking:
            state["reason"] = "no_upstream"
            return state
        try:
            info = repo.ahead_commits(target, tracking)
        except GitError as exc:
            state["reason"] = exc.code
            return state
        state["ahead"] = info["ahead"]
        state["ahead_count"] = int(info["ahead_count"])
        state["behind_count"] = int(info["behind_count"])
        state["fast_forward"] = bool(info["fast_forward"])
        state["diverged"] = bool(info["diverged"])
        if not info["remote_known"] or info["diverged"]:
            state["reason"] = "non_fast_forward"
            return state
        if info["ahead_count"] == 0:
            state["reason"] = "nothing_to_push"
            return state
        state["status"] = "ready"
        state["preview_id"] = self._push_preview_id(
            workspace_id, target, local_sha, state["remote"], tracking, [c["sha"] for c in info["ahead"]]
        )
        return state

    @staticmethod
    def _public_push_state(state: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in state.items() if key != "url"}

    def git_push_preview(self, workspace_id: str, branch: str | None = None) -> dict[str, Any]:
        with self._git_lock:
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            if recovery.get("state") not in ("none", "completed"):
                return {
                    "workspace_id": workspace_id,
                    "branch": str(branch or ""),
                    "status": "blocked",
                    "reason": "commit_state_ambiguous",
                    "preview_id": "",
                    "remote": "",
                    "remote_sha": "",
                    "local_head": "",
                    "head_short": "",
                    "ahead": [],
                    "ahead_count": 0,
                    "behind_count": 0,
                    "fast_forward": True,
                    "diverged": False,
                }
            unmerged = repo.unmerged_paths()
            if unmerged:
                return self._blocked_push_state(
                    workspace_id, str(branch or ""), "unmerged_conflicts", ", ".join(unmerged)
                )
            in_progress = repo.in_progress_state()
            if in_progress.get("in_progress"):
                return self._blocked_push_state(
                    workspace_id,
                    str(branch or ""),
                    "repository_state_unsupported",
                    str(in_progress.get("operation") or ""),
                )
            state = self._compute_push_state(repo, workspace_id, branch)
            public = self._public_push_state(state)
            if state["status"] == "ready":
                self._push_previews[state["preview_id"]] = {
                    "workspace_id": workspace_id,
                    "url": state["url"],
                    "remote": state["remote"],
                    "branch": state["branch"],
                    "local_head": state["local_head"],
                    "remote_sha": state["remote_sha"],
                    "ahead": state["ahead"],
                    "ahead_count": state["ahead_count"],
                    "ts": time.time(),
                }
                if len(self._push_previews) > 32:
                    oldest = sorted(self._push_previews.items(), key=lambda item: item[1]["ts"])[:8]
                    for key, _value in oldest:
                        self._push_previews.pop(key, None)
            self._git_audit(
                "push_previewed",
                workspace_id,
                status=state["status"],
                reason=state["reason"],
                preview_id=state["preview_id"],
                branch=state["branch"],
                head=state["local_head"],
                ahead_count=state["ahead_count"],
            )
            return public

    @staticmethod
    def _push_stage(code: str) -> str:
        if code in {"authentication_required", "credential_unavailable"}:
            return "auth"
        if code in {"network_unavailable", "network_off_by_default", "egress_denied", "push_result_unknown"} or code.startswith("http_5"):
            return "network"
        if code == "non_fast_forward":
            return "non_fast_forward"
        if code == "no_upstream":
            return "no_upstream"
        if code in {"stale_push_preview", "stale_preview", "remote_moved_stale_preview"}:
            return "stale_preview"
        if code in {"push_rejected", "push_unpack_failed", "push_remote_error", "push_no_status"}:
            return "rejected"
        if code == "push_verification_failed":
            return "verify"
        if code in {"unsupported_submodule", "unsupported_tree_entry"}:
            return "unsupported"
        if code in {"no_remote", "repository_not_found", "upstream_object_missing"}:
            return "remote"
        return "push"

    def _finish_push_verified(
        self,
        repo: GitRepo,
        workspace_id: str,
        branch: str,
        new_sha: str,
        old_remote: str,
        remote_redacted: str,
    ) -> dict[str, Any]:
        try:
            repo.write_ref(f"refs/remotes/origin/{branch}", new_sha)
        except GitError:
            self._git_audit("push_tracking_update_failed", workspace_id, branch=branch, commit_sha=new_sha)
        repo.clear_checkpoint("push_tx")
        result = {
            "action": "push",
            "status": "success",
            "reason": "",
            "stage": "",
            "branch": branch,
            "commit_sha": new_sha,
            "short": new_sha[:7],
            "parent": old_remote,
            "remote": remote_redacted,
            "remote_sha": new_sha,
            "verified": True,
            "ts": time.time(),
        }
        self._save_git_result(workspace_id, result)
        self._git_audit(
            "push_verified",
            workspace_id,
            branch=branch,
            commit_sha=new_sha,
            old_remote=old_remote,
            remote=remote_redacted,
        )
        return result

    def _reconcile_push_tx(
        self,
        repo: GitRepo,
        client: Any,
        workspace_id: str,
        checkpoint: dict[str, Any],
        url: str,
        credential: GitCredential | None,
        egress_detail: str,
    ) -> dict[str, Any]:
        tx_branch = str(checkpoint.get("branch") or "")
        old_remote = str(checkpoint.get("old_remote") or "")
        local_head = str(checkpoint.get("local_head") or "")
        if not tx_branch or not self._valid_sha(old_remote) or not self._valid_sha(local_head):
            raise GitError("push_checkpoint_corrupt")
        ref_name = f"refs/heads/{tx_branch}"
        advertised = client.fetch_receive_advertisement(
            url, credential=credential, workspace_id=workspace_id, egress_detail=egress_detail
        )
        remote_sha = str(advertised.refs.get(ref_name) or "")
        if remote_sha == local_head:
            result = self._finish_push_verified(
                repo, workspace_id, tx_branch, local_head, old_remote, str(checkpoint.get("remote") or "")
            )
            self._git_audit(
                "push_resumed_verified",
                workspace_id,
                branch=tx_branch,
                commit_sha=local_head,
                old_remote=old_remote,
            )
            return {"verified": True, "result": result}
        if remote_sha == old_remote:
            repo.clear_checkpoint("push_tx")
            self._git_audit(
                "push_resumed_not_applied", workspace_id, branch=tx_branch, commit_sha=local_head, old_remote=old_remote
            )
            return {"verified": False, "applied": False}
        repo.clear_checkpoint("push_tx")
        self._git_audit(
            "push_resumed_remote_changed",
            workspace_id,
            branch=tx_branch,
            commit_sha=local_head,
            old_remote=old_remote,
            remote_sha=remote_sha,
        )
        raise GitError("remote_moved_stale_preview")

    def _execute_push(
        self,
        repo: GitRepo,
        workspace_id: str,
        target: str,
        preview_id: str,
    ) -> dict[str, Any]:
        preview = self._push_previews.get(str(preview_id or ""))
        if preview is None or preview.get("workspace_id") != workspace_id:
            raise GitError("stale_push_preview")
        state = self._compute_push_state(repo, workspace_id, target)
        if state["branch"] != preview["branch"] or state["status"] != "ready" or state["preview_id"] != preview_id:
            if state["reason"] in ("non_fast_forward", "no_upstream"):
                raise GitError(state["reason"])
            raise GitError("stale_push_preview")
        if state["local_head"] != preview["local_head"] or state["remote_sha"] != preview["remote_sha"]:
            raise GitError("stale_push_preview")
        url = str(preview["url"])
        host = (urlparse(url).hostname or "").lower()
        slug = self._repo_slug(url)
        detail = f"repo={host}/{slug} branch={target} commit={preview['local_head']}"
        client = self._git_client
        if client is None:
            raise GitError("git_transport_unavailable")
        handle = self._credential_handle_for(workspace_id)
        credential = self._resolve_credential(handle or None)
        self.egress.grant(
            host,
            purpose="git_push",
            user_confirmed=True,
            workspace_id=workspace_id,
            uses=5,
        )
        try:
            pending = repo.read_checkpoint("push_tx")
        except GitError as exc:
            raise GitError("push_checkpoint_corrupt") from exc
        if pending:
            resolved = self._reconcile_push_tx(
                repo, client, workspace_id, pending, url, credential, detail
            )
            if resolved.get("verified"):
                return resolved["result"]
            state_after = self._compute_push_state(repo, workspace_id, target)
            if (
                state_after["status"] != "ready"
                or state_after["preview_id"] != preview_id
                or state_after["local_head"] != preview["local_head"]
                or state_after["remote_sha"] != preview["remote_sha"]
            ):
                if state_after["reason"] in ("non_fast_forward", "no_upstream"):
                    raise GitError(state_after["reason"])
                raise GitError("stale_push_preview")

        ref_name = f"refs/heads/{target}"
        advertised = client.fetch_receive_advertisement(
            url, credential=credential, workspace_id=workspace_id, egress_detail=detail
        )
        remote_sha = str(advertised.refs.get(ref_name) or "")
        if not remote_sha:
            raise GitError("no_upstream")
        if remote_sha != preview["remote_sha"]:
            try:
                repo.write_ref(f"refs/remotes/origin/{target}", remote_sha)
            except GitError:
                pass
            self._git_audit(
                "push_remote_moved",
                workspace_id,
                branch=target,
                previewed_remote=preview["remote_sha"],
                remote_sha=remote_sha,
            )
            raise GitError("remote_moved_stale_preview")
        new_sha = str(preview["local_head"])
        if not repo.is_ancestor(remote_sha, new_sha):
            raise GitError("non_fast_forward")
        pack_bytes, _object_count = repo.pack_for_push(new_sha, remote_sha)
        checkpoint = {
            "tx_id": uuid.uuid4().hex,
            "workspace_id": workspace_id,
            "branch": target,
            "ref": ref_name,
            "old_remote": remote_sha,
            "local_head": new_sha,
            "remote": preview["remote"],
            "state": "prepared",
            "ts": time.time(),
        }
        repo.write_checkpoint("push_tx", checkpoint)
        checkpoint["state"] = "sending"
        repo.write_checkpoint("push_tx", checkpoint)
        uncertain_codes = {
            "network_unavailable",
            "download_too_large",
            "push_no_status",
            "http_502",
            "http_503",
            "http_504",
            "http_500",
            "http_408",
        }
        try:
            client.send_receive_pack(
                url,
                old_sha=remote_sha,
                new_sha=new_sha,
                ref_name=ref_name,
                pack_bytes=pack_bytes,
                advertised_capabilities=advertised.capabilities,
                credential=credential,
                workspace_id=workspace_id,
                egress_detail=detail,
            )
        except GitError as exc:
            if exc.code == "push_rejected":
                repo.clear_checkpoint("push_tx")
                try:
                    check = client.fetch_receive_advertisement(
                        url, credential=credential, workspace_id=workspace_id, egress_detail=detail
                    )
                    remote_now = str(check.refs.get(ref_name) or "")
                except GitError:
                    remote_now = ""
                if remote_now and remote_now != remote_sha:
                    raise GitError("non_fast_forward") from exc
                raise
            if exc.code not in uncertain_codes:
                repo.clear_checkpoint("push_tx")
                raise
            checkpoint["state"] = "unknown"
            checkpoint["last_error"] = exc.code
            repo.write_checkpoint("push_tx", checkpoint)
            self._git_audit(
                "push_result_uncertain",
                workspace_id,
                branch=target,
                commit_sha=new_sha,
                reason=exc.code,
            )
            try:
                after = client.fetch_receive_advertisement(
                    url, credential=credential, workspace_id=workspace_id, egress_detail=detail
                )
            except GitError as exc2:
                raise GitError("push_result_unknown", exc2.code) from exc2
            remote_after = str(after.refs.get(ref_name) or "")
            if remote_after == new_sha:
                result = self._finish_push_verified(
                    repo, workspace_id, target, new_sha, remote_sha, preview["remote"]
                )
                self._git_audit(
                    "push_resumed_verified",
                    workspace_id,
                    branch=target,
                    commit_sha=new_sha,
                    old_remote=remote_sha,
                )
                return result
            if remote_after == remote_sha:
                repo.clear_checkpoint("push_tx")
                raise GitError("network_unavailable") from exc
            repo.clear_checkpoint("push_tx")
            raise GitError("remote_moved_stale_preview") from exc
        try:
            verified = client.fetch_receive_advertisement(
                url, credential=credential, workspace_id=workspace_id, egress_detail=detail
            )
        except GitError as exc:
            checkpoint["state"] = "unknown"
            checkpoint["last_error"] = exc.code
            repo.write_checkpoint("push_tx", checkpoint)
            raise GitError("push_result_unknown", exc.code) from exc
        remote_after = str(verified.refs.get(ref_name) or "")
        if remote_after != new_sha:
            checkpoint["state"] = "unknown"
            repo.write_checkpoint("push_tx", checkpoint)
            self._git_audit(
                "push_verification_failed",
                workspace_id,
                branch=target,
                commit_sha=new_sha,
                remote_sha=remote_after,
            )
            raise GitError("push_verification_failed")
        result = self._finish_push_verified(repo, workspace_id, target, new_sha, remote_sha, preview["remote"])
        return result

    def git_push(
        self,
        workspace_id: str,
        branch: str | None = None,
        preview_id: str = "",
        *,
        user_confirmed: bool = False,
        user_confirmed_network: bool = False,
    ) -> dict[str, Any]:
        if not user_confirmed:
            self._record_git_failure(workspace_id, "push", "explicit_push_approval_required", stage="permission")
            raise PermissionError("explicit_push_approval_required")
        with self._git_lock:
            repo = self._repo(workspace_id)
            recovery = self._recover_commit_pending(repo, workspace_id)
            branches = repo.branches()
            current = str(branches.get("current") or "")
            target = str(branch or current or "").strip()
            local_map = branches.get("local") or {}
            local_sha = str(local_map.get(target) or "")
            remote_redacted = ""
            try:
                url = repo.remote_url()
                remote_redacted = self._redact_remote(url)
            except GitError:
                url = ""
            if recovery.get("state") not in ("none", "completed"):
                self._record_git_failure(
                    workspace_id,
                    "push",
                    "commit_state_ambiguous",
                    stage="recovery",
                    branch=target,
                    commit_sha=local_sha,
                    remote=remote_redacted,
                )
                raise GitError("commit_state_ambiguous")
            unmerged = repo.unmerged_paths()
            if unmerged:
                self._record_git_failure(
                    workspace_id,
                    "push",
                    "unmerged_conflicts",
                    stage="conflict",
                    branch=target,
                    commit_sha=local_sha,
                )
                raise GitError("unmerged_conflicts", ", ".join(unmerged))
            in_progress = repo.in_progress_state()
            if in_progress.get("in_progress"):
                self._record_git_failure(
                    workspace_id,
                    "push",
                    "repository_state_unsupported",
                    stage="conflict",
                    branch=target,
                    commit_sha=local_sha,
                )
                raise GitError("repository_state_unsupported", str(in_progress.get("operation") or ""))
            if not url:
                self._record_git_failure(
                    workspace_id,
                    "push",
                    "no_remote",
                    stage="remote",
                    branch=target,
                    commit_sha=local_sha,
                )
                raise GitError("no_remote")
            if not user_confirmed_network:
                host = (urlparse(url).hostname or "").lower()
                slug = self._repo_slug(url)
                detail = f"repo={host}/{slug} branch={target} commit={local_sha}"
                self.egress.ledger.record(
                    destination=host,
                    port=443,
                    purpose="git_push",
                    workspace_id=workspace_id,
                    bytes_out=0,
                    bytes_in=0,
                    allowed=False,
                    reason="network_permission_required",
                    detail=detail,
                )
                self._record_git_failure(
                    workspace_id,
                    "push",
                    "network_permission_required",
                    stage="network",
                    branch=target,
                    commit_sha=local_sha,
                    remote=remote_redacted,
                )
                raise PermissionError("network_permission_required")
            try:
                return self._execute_push(repo, workspace_id, target, str(preview_id or ""))
            except GitError as exc:
                stage = self._push_stage(exc.code)
                self._record_git_failure(
                    workspace_id,
                    "push",
                    exc.code,
                    stage=stage,
                    branch=target,
                    commit_sha=local_sha,
                    remote=remote_redacted,
                )
                raise

    # -- project index -----------------------------------------------------

    def _reindex_workspace(self, workspace_id: str, workspace_path: Path) -> dict[str, Any]:
        """Rebuild the project index and re-read project rules when hashes changed."""
        plan = self.perf_plan()
        limits = {
            "profile": plan.profile,
            "caps_reduced": plan.caps_reduced,
            "index_max_files": plan.caps["index_max_files"],
            "index_max_symbols_per_file": plan.caps["index_max_symbols_per_file"],
            "index_max_references": plan.caps["index_max_references"],
        }
        # Serialized behind any running heavy job (reentrant inside build/test).
        with self._perf_heavy_lock:
            index = self.indexes.build_and_save(workspace_id, workspace_path, limits=limits)
            self.rules.refresh(workspace_id, Path(workspace_path))
        return index

    def reindex_workspace(self, workspace_id: str) -> dict[str, Any]:
        """Explicit heavy index rebuild: paused/deferred under pressure, capped when throttled."""
        assessment = self._require_for_job(workspace_id)
        gate = self._perf_begin(workspace_id, "index", "reindex")
        if not gate["proceed"]:
            self._perf_record(
                workspace_id=workspace_id,
                kind="index",
                task="reindex",
                outcome=gate["status"],
                duration_seconds=0.0,
                plan=gate["plan"],
                signals_before=gate["signals_before"],
                pause_reason=gate["reason"],
                events=gate["events"],
                resumed_by_user=gate["resumed_by_user"],
            )
            return {
                "workspace_id": workspace_id,
                "status": gate["status"],
                "reason": gate["reason"],
                "paused": gate["status"] == "paused",
                "recovery_task_id": gate["recovery_task_id"],
                "file_count": 0,
                "truncated": False,
                "budget_truncated": False,
                "perf": gate["plan"].as_dict(),
            }
        started = time.monotonic()
        try:
            self._perf_throttle_sleep(gate["plan"])
            index = self._reindex_workspace(workspace_id, assessment.workspace_path)
            self._perf_record(
                workspace_id=workspace_id,
                kind="index",
                task="reindex",
                outcome="completed",
                duration_seconds=time.monotonic() - started,
                plan=gate["plan"],
                signals_before=gate["signals_before"],
                events=gate["events"],
                resumed_by_user=gate["resumed_by_user"],
                detail={
                    "file_count": int(index.get("file_count") or 0),
                    "truncated": bool(index.get("truncated")),
                    "budget_truncated": bool(index.get("budget_truncated")),
                },
            )
            return {
                "workspace_id": workspace_id,
                "status": "completed",
                "reason": "",
                "paused": False,
                "recovery_task_id": gate["recovery_task_id"],
                "file_count": int(index.get("file_count") or 0),
                "truncated": bool(index.get("truncated")),
                "budget_profile": str(index.get("budget_profile") or gate["plan"].profile),
                "budget_caps_reduced": bool(index.get("budget_caps_reduced")),
                "budget_truncated": bool(index.get("budget_truncated")),
                "budget_caps": dict(index.get("budget_caps") or {}),
                "perf": gate["plan"].as_dict(),
            }
        finally:
            self._perf_end()

    def workspace_index(self, workspace_id: str, *, rebuild: bool = False) -> dict[str, Any]:
        assessment = self._require(workspace_id)
        if not rebuild:
            loaded = self.indexes.load(workspace_id)
            if loaded is not None:
                return loaded
        return self._reindex_workspace(workspace_id, assessment.workspace_path)

    # -- repository project rules -----------------------------------------

    def project_rules_state(self, workspace_id: str) -> dict[str, Any]:
        """Detected rules files, active/inactive state and the per-repo toggle.

        After an app kill the persisted record is read back as-is: no workspace
        file is re-read and nothing is rewritten while the hashes are unchanged.
        """
        assessment = self._require_for_job(workspace_id)
        record = self.rules.load_or_discover(workspace_id, assessment.workspace_path)
        return public_rules_state(record)

    def refresh_project_rules(self, workspace_id: str) -> dict[str, Any]:
        assessment = self._require_for_job(workspace_id)
        record = self.rules.refresh(workspace_id, assessment.workspace_path)
        return {**public_rules_state(record), "changed": bool(record.get("changed")), "reused": bool(record.get("reused"))}

    def set_project_rules_enabled(self, workspace_id: str, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ValueError("invalid_enabled")
        assessment = self._require_for_job(workspace_id)
        record = self.rules.set_enabled(workspace_id, enabled, assessment.workspace_path)
        return public_rules_state(record)

    def _project_rules_for_generation(self, workspace_id: str) -> tuple[str, dict[str, Any]]:
        """Bounded rules text + compact metadata for one generation context."""
        try:
            assessment = self._require_for_job(workspace_id)
        except KeyError:
            return "", {"active": False, "enabled": False, "state": "unknown_workspace", "files": [], "conflicts": []}
        record = self.rules.load_or_discover(workspace_id, assessment.workspace_path)
        text = render_rules_context(record)
        conflicts = list(record.get("conflicts") or [])
        return text, {
            "enabled": bool(record.get("enabled")),
            "active": bool(record.get("active")),
            "state": str(record.get("state") or ""),
            "files": [
                {
                    "path": str(item.get("path") or ""),
                    "status": str(item.get("status") or ""),
                    "sha256": str(item.get("sha256") or ""),
                    "chars": int(item.get("chars") or 0),
                    "reason": str(item.get("reason") or ""),
                }
                for item in (record.get("files") or [])
                if isinstance(item, dict)
            ],
            "chars": len(text),
            "conflicts": conflicts,
        }

    def index_summary(self, workspace_id: str) -> dict[str, Any]:
        index = self.workspace_index(workspace_id)
        return {
            "file_count": index.get("file_count", 0),
            "truncated": bool(index.get("truncated", False)),
            "languages": index.get("languages", {}),
            "entry_points": index.get("entry_points", []),
            "symbols": index.get("symbols", [])[:200],
        }

    def search_index(self, workspace_id: str, query: str, *, limit: int = 50) -> dict[str, Any]:
        plan = self.perf_plan()
        cap = int(plan.caps.get("search_index_limit") or 200)
        effective = max(1, min(int(limit), cap))
        index = self.workspace_index(workspace_id)
        result = search_index(
            index,
            query,
            limit=effective,
            max_limit=cap,
            budget_profile=plan.profile,
            caps_reduced=plan.caps_reduced,
        )
        result["requested_limit"] = int(limit)
        result["budget_capped"] = bool(int(limit) > effective)
        return result

    def find_references(self, workspace_id: str, symbol: str, *, limit: int = 50) -> dict[str, Any]:
        """Resolve a symbol's definitions and cross-file references from the index."""
        index = self.workspace_index(workspace_id)
        return index_find_references(index, symbol, limit=limit)

    def lookup_definitions(self, workspace_id: str, symbol: str) -> dict[str, Any]:
        if not symbol or len(symbol) > 256:
            raise ValueError("invalid_symbol")
        return graph_definitions(self.workspace_index(workspace_id), symbol)

    def lookup_calls(self, workspace_id: str, symbol: str, *, limit: int = 100) -> dict[str, Any]:
        if not symbol or len(symbol) > 256:
            raise ValueError("invalid_symbol")
        return call_references(self.workspace_index(workspace_id), symbol, limit=limit)

    def dependency_paths(self, workspace_id: str, relative_path: str, *,
                         max_nodes: int = 100, max_depth: int = 4) -> dict[str, Any]:
        index = self.workspace_index(workspace_id)
        result = traverse_graph(index.get("dependency_graph") or {}, relative_path,
                                max_nodes=max_nodes, max_depth=max_depth)
        result["index_truncated"] = bool(index.get("truncated"))
        result["analysis_complete"] = bool((index.get("dependency_graph") or {}).get("complete"))
        return result

    # -- workspace files (no-model fast path) ------------------------------

    def _file_path(self, workspace_id: str, relative_path: str) -> tuple[ImportAssessment, Path]:
        assessment = self._require(workspace_id)
        if not relative_path or "\\" in relative_path or "\x00" in relative_path:
            raise ValueError("invalid_relative_path")
        parts = relative_path.split("/")
        if any(p in ("", ".", "..") for p in parts) or parts[0] in {".git", ".tmp"}:
            raise ValueError("invalid_relative_path")
        root = assessment.workspace_path.resolve()
        current = root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("symlink_path_rejected")
        resolved = current.resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise ValueError("workspace_path_escape")
        return assessment, resolved

    def list_files(self, workspace_id: str, *, limit: int = 500) -> list[str]:
        assessment = self._require(workspace_id)
        root = assessment.workspace_path.resolve()
        out: list[str] = []
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if any(part in {".git", ".tmp", "node_modules"} for part in rel.parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            out.append(rel.as_posix())
            if len(out) >= max(1, min(limit, 1000)):
                break
        return out

    def read_file(self, workspace_id: str, relative_path: str, *, max_bytes: int = 512 * 1024) -> tuple[str, str]:
        _, path = self._file_path(workspace_id, relative_path)
        if not path.is_file() or path.stat().st_size > max_bytes:
            raise ValueError("file_missing_or_too_large")
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("file_is_not_utf8_text") from exc
        return text, hashlib.sha256(data).hexdigest()

    def search_files(self, workspace_id: str, query: str, *, limit: int = 100) -> list[str]:
        needle = query.strip()
        if not needle:
            raise ValueError("search_query_required")
        hits: list[str] = []
        seen: set[str] = set()
        offset, line = 0, 1
        while True:
            page = self.search_code(workspace_id, needle, offset=offset, start_line=line, limit=100)
            for match in page["matches"]:
                rel = match["path"]
                if rel not in seen:
                    seen.add(rel)
                    hits.append(rel)
                    if len(hits) >= max(1, min(limit, 200)):
                        return hits
            if page["complete"]:
                break
            cursor = (page["next_offset"], page["next_line"])
            if cursor <= (offset, line):
                raise RuntimeError("search_cursor_did_not_advance")
            offset, line = cursor
        return hits

    def search_code(
        self, workspace_id: str, query: str, *, prefix: str = "",
        offset: int = 0, start_line: int = 1, limit: int = 30,
    ) -> dict[str, Any]:
        """Return line-level matches and a cursor, including files beyond the index cap."""
        assessment = self._require(workspace_id)
        plan = self.perf_plan()
        requested = int(limit)
        page_cap = int(plan.caps.get("search_code_page") or 100)
        effective = max(1, min(requested, page_cap))
        result = search_workspace_code(
            assessment.workspace_path,
            lambda rel: self.read_file(workspace_id, rel),
            query, prefix=prefix, offset=offset, start_line=start_line, limit=effective,
        )
        result["effective_limit"] = effective
        result["budget_profile"] = plan.profile
        result["budget_capped"] = bool(requested > effective)
        result["truncated_by_budget"] = bool(plan.caps_reduced and requested > effective)
        return result

    def preview_edit(self, workspace_id: str, relative_path: str, replacement: str, *,
                     allow_create: bool = False) -> tuple[str, str, str]:
        _, path = self._file_path(workspace_id, relative_path)
        if path.exists():
            old, old_sha = self.read_file(workspace_id, relative_path)
        elif allow_create:
            old, old_sha = "", ""
        else:
            raise ValueError("file_missing_or_too_large")
        if len(replacement.encode("utf-8")) > 512 * 1024:
            raise ValueError("replacement_too_large")
        diff = build_unified_diff(old, replacement, relative_path)
        if not old_sha:
            diff = (diff.replace(f"--- a/{relative_path}\n", "--- /dev/null\n", 1)
                    if diff else f"Create empty file {relative_path}\n")
        new_sha = hashlib.sha256(replacement.encode("utf-8")).hexdigest()
        return old_sha, new_sha, diff[:128 * 1024]

    def apply_edit(
        self, workspace_id: str, relative_path: str, replacement: str,
        *, expected_sha256: str, user_confirmed: bool,
    ) -> str:
        digests = self.apply_edits(
            workspace_id,
            [
                {
                    "relative_path": relative_path,
                    "replacement": replacement,
                    "expected_sha256": expected_sha256,
                }
            ],
            user_confirmed=user_confirmed,
        )
        return digests[0]

    @staticmethod
    def _drop_staged(staged: list[dict[str, Any]], key: str = "tmp") -> None:
        for item in staged:
            tmp = item.get(key)
            if not tmp:
                continue
            try:
                os.unlink(tmp)
            except OSError:
                pass
            item[key] = ""

    @staticmethod
    def _publish_new_file(tmp: str, path: Path) -> None:
        # Windows rename refuses an existing destination. POSIX rename replaces
        # it, so use a hard link for exclusive publication there.
        if os.name == "nt":
            os.rename(tmp, path)
        else:
            os.link(tmp, path)

    def _rollback_edits(self, staged: list[dict[str, Any]]) -> bool:
        """Best-effort restore of every file this set already replaced."""
        restored = True
        for item in staged:
            if not item.get("replaced"):
                continue
            tmp_name = ""
            try:
                if item["backup"] is None:
                    item["path"].unlink()
                    continue
                fd, tmp_name = tempfile.mkstemp(prefix=".jumi-rollback-", dir=str(item["path"].parent))
                with os.fdopen(fd, "wb") as out:
                    out.write(item["backup"])
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp_name, item["path"])
            except OSError:
                restored = False
            finally:
                if tmp_name:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
        return restored

    def apply_edits(
        self,
        workspace_id: str,
        edits: list[dict[str, Any]],
        *,
        user_confirmed: bool,
        context: dict[str, Any] | None = None,
    ) -> list[str]:
        """Confined atomic multi-file apply: verify every file, then swap all or none.

        Phase 1 validates every path (workspace-confined, no symlinks), every
        expected sha256 and every size before anything is written.  Phase 2
        snapshots every touched file's preimage into the app-private undo
        checkpoint (a snapshot failure aborts before any write).  Phase 3
        stages every replacement in a sibling temp file and swaps them in,
        rolling every already-replaced file back from its captured bytes on
        any failure, so a multi-file patch never lands half-applied.  Scans and
        the index refresh run once, after the whole set is on disk.

        ``context`` (optional) names the caller for undo history (source,
        patch_id, task_id, task_label); when passed it receives ``undo_id``.
        """
        if not user_confirmed:
            raise PermissionError("explicit_edit_approval_required")
        assessment = self._require(workspace_id)
        if not isinstance(edits, list) or not edits or len(edits) > MAX_PROPOSED_FILES:
            raise ValueError("invalid_edit_set")
        staged: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for raw in edits:
            if not isinstance(raw, dict):
                raise ValueError("invalid_edit_set")
            rel = raw.get("relative_path")
            replacement = raw.get("replacement")
            expected = raw.get("expected_sha256")
            operation = raw.get("operation", "write")
            if operation not in ("write", "delete"):
                raise ValueError("invalid_edit_operation")
            if operation == "delete" and replacement != "":
                raise ValueError("invalid_delete_replacement")
            if type(rel) is not str or type(replacement) is not str or type(expected) is not str:
                raise ValueError("invalid_edit_set")
            if rel in seen_paths:
                raise ValueError("duplicate_edit_path")
            seen_paths.add(rel)
            _assessment, path = self._file_path(workspace_id, rel)
            if path.exists():
                _old, actual_sha = self.read_file(workspace_id, rel)
                backup = path.read_bytes()
            else:
                actual_sha, backup = "", None
            if operation == "delete" and backup is None:
                raise RuntimeError("edit_conflict_file_missing")
            if actual_sha != expected:
                raise RuntimeError("edit_conflict_file_changed_since_preview")
            payload = replacement.encode("utf-8")
            if len(payload) > 512 * 1024:
                raise ValueError("replacement_too_large")
            staged.append(
                {
                    "relative_path": rel,
                    "path": path,
                    "payload": payload,
                    "backup": backup,
                    "operation": operation,
                    "replaced": False,
                    "tmp": "",
                }
            )
        # Snapshot every touched file's preimage in app-private checkpoint
        # state BEFORE any write, so one-tap undo survives an app kill.  A
        # snapshot that cannot be stored aborts the whole apply with no write.
        binding = self._git_binding(workspace_id)
        undo_context = dict(context) if context is not None else {}
        undo_context.setdefault("source", "edit")
        if not undo_context.get("task_label"):
            count = len(staged)
            undo_context["task_label"] = f"Direct file edit ({count} file{'' if count == 1 else 's'})"
        undo_entry = self.undo.record(
            workspace_id,
            [
                {
                    "relative_path": item["relative_path"],
                    "existed_before": item["backup"] is not None,
                    "preimage_text": item["backup"].decode("utf-8") if item["backup"] is not None else "",
                    "post_exists": item["operation"] != "delete",
                    "post_text": item["payload"].decode("utf-8"),
                }
                for item in staged
            ],
            binding=binding,
            context=undo_context,
        )
        if context is not None:
            context["undo_id"] = str(undo_entry["undo_id"])
        # Durable recovery journal (gap #7): secret-free metadata + op hashes;
        # pre-images stay in the undo store referenced by undo_id.
        recovery_task = str(undo_entry["undo_id"])
        recovery_ops = [
            {
                "op_id": hashlib.sha256(
                    f"{recovery_task}:{item['relative_path']}".encode("utf-8")
                ).hexdigest()[:16],
                "relative_path": item["relative_path"],
                "operation": item["operation"],
                "old_sha256": hashlib.sha256(item["backup"]).hexdigest() if item["backup"] is not None else "",
                "new_sha256": hashlib.sha256(item["payload"]).hexdigest() if item["operation"] != "delete" else "",
            }
            for item in staged
        ]
        self.recovery.write_task(
            kind="edit_apply",
            task_id=recovery_task,
            workspace_id=workspace_id,
            phase="pre_apply",
            detail={
                "source": str(undo_context.get("source") or "edit"),
                "task_label": str(undo_context.get("task_label") or ""),
                "patch_id": str(undo_context.get("patch_id") or ""),
                "task_id": str(undo_context.get("task_id") or ""),
                "file_count": len(staged),
            },
            ops=recovery_ops,
            undo_id=recovery_task,
        )
        if context is not None:
            context["recovery_task_id"] = recovery_task
        self._recovery_fault("pre_apply")
        # Directories this set will create (parents first). A rollback removes
        # exactly these when they are empty again, so a failed atomic apply
        # leaves no orphan files and no orphan folders behind.
        created_dirs: list[Path] = []
        workspace_root = assessment.workspace_path.resolve()
        for item in staged:
            missing: list[Path] = []
            cursor = item["path"].parent
            while cursor != workspace_root and cursor.is_relative_to(workspace_root) and not cursor.exists():
                missing.append(cursor)
                cursor = cursor.parent
            for directory in reversed(missing):
                if directory not in created_dirs:
                    created_dirs.append(directory)
        # Stage every temp file before touching any real file.
        try:
            for item in staged:
                item["path"].parent.mkdir(parents=True, exist_ok=True)
                if item["operation"] == "delete":
                    continue
                fd, tmp_name = tempfile.mkstemp(prefix=".jumi-edit-", dir=str(item["path"].parent))
                item["tmp"] = tmp_name
                with os.fdopen(fd, "wb") as out:
                    out.write(item["payload"])
                    out.flush()
                    os.fsync(out.fileno())
            self.recovery.update(recovery_task, phase="mid_apply")
            self._recovery_fault("mid_apply")
            for index, item in enumerate(staged):
                if item["backup"] is not None:
                    if not item["path"].is_file() or item["path"].read_bytes() != item["backup"]:
                        raise RuntimeError("edit_conflict_file_changed_since_preview")
                if item["operation"] == "delete":
                    if item["backup"] is None:
                        raise RuntimeError("edit_conflict_file_missing")
                    item["path"].unlink()
                elif item["backup"] is None:
                    try:
                        self._publish_new_file(item["tmp"], item["path"])
                    except FileExistsError as exc:
                        raise RuntimeError("edit_conflict_file_changed_since_preview") from exc
                    item["replaced"] = True
                    if os.path.exists(item["tmp"]):
                        os.unlink(item["tmp"])
                else:
                    os.replace(item["tmp"], item["path"])
                item["tmp"] = ""
                item["replaced"] = True
                self._recovery_fault(f"mid_apply_replaced:{index}")
        except BaseException as exc:
            if isinstance(exc, RecoveryCrash):
                # Simulated abrupt app kill: no in-process cleanup; the durable
                # journal decides the next step on a fresh instance.
                raise
            self._drop_staged(staged)
            rolled_back = self._rollback_edits(staged)
            for directory in reversed(created_dirs):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            try:
                self.undo.mark(workspace_id, str(undo_entry["undo_id"]), "aborted")
            except (OSError, ValueError, KeyError):
                pass
            try:
                if rolled_back:
                    self.recovery.finish(
                        recovery_task,
                        "cancelled",
                        detail={"rolled_back": True, "reason": str(exc)[:120]},
                    )
                else:
                    self.recovery.update(
                        recovery_task, error=f"rollback_failed:{str(exc)[:80]}", detail={"rolled_back": False}
                    )
            except Exception:  # noqa: BLE001 - journal best effort on failure path
                pass
            if not rolled_back:
                raise RuntimeError("atomic_apply_rollback_failed") from exc
            raise RuntimeError("atomic_apply_failed_rolled_back") from exc
        self.undo.mark(workspace_id, str(undo_entry["undo_id"]), "applied", extra={"applied_ts": now_ts()})
        self.recovery.update(recovery_task, phase="post_apply")
        self._recovery_fault("post_apply")
        # Re-run scans after an approved edit so the displayed risk report cannot go stale.
        from .classifier import classify_repository
        from .security_report import scan_repository_security

        updated = replace(
            assessment,
            compatibility=classify_repository(assessment.workspace_path),
            security=scan_repository_security(assessment.workspace_path),
            run_approved_by_user=False,
            dependency_download_approved=False,
        )
        self._assessments[workspace_id] = updated
        self._reindex_workspace(workspace_id, updated.workspace_path)
        return ["" if item["operation"] == "delete" else hashlib.sha256(item["payload"]).hexdigest()
                for item in staged]

    # -- long-task recovery (gap #7) ---------------------------------------

    def _recovery_fault(self, stage: str) -> None:
        hook = self._recovery_fault_hook
        if hook is not None:
            hook(stage)

    def recovery_scan(self) -> dict[str, Any]:
        """List resumable tasks (phase + last error).  Never resumes anything:
        execution only happens after explicit confirmation via recovery_resume."""
        tasks = self.recovery.scan()
        return {
            "tasks": tasks,
            "resumable": [task for task in tasks if task.get("resumable")],
            "auto_resumed": 0,
        }

    def _recovery_path(self, workspace_id: str, relative_path: str) -> Path:
        """Workspace-confined path that also works on a fresh service instance."""
        assessment = self._require_for_job(workspace_id)
        if not relative_path or "\\" in relative_path or "\x00" in relative_path:
            raise ValueError("invalid_relative_path")
        parts = relative_path.split("/")
        if any(p in ("", ".", "..") for p in parts) or parts[0] in {".git", ".tmp"}:
            raise ValueError("invalid_relative_path")
        root = assessment.workspace_path.resolve()
        current = root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("symlink_path_rejected")
        resolved = current.resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise ValueError("workspace_path_escape")
        return resolved

    def _recovery_current_sha(self, workspace_id: str, relative_path: str) -> str:
        try:
            path = self._recovery_path(workspace_id, relative_path)
        except (KeyError, ValueError):
            return ""
        if not path.is_file():
            return ""
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return ""

    def _recovery_ops_state(self, record: dict[str, Any]) -> dict[str, Any]:
        workspace_id = str(record.get("workspace_id") or "")
        matched_old: list[dict[str, Any]] = []
        matched_new: list[dict[str, Any]] = []
        mismatched: list[dict[str, Any]] = []
        for op in record.get("ops") or []:
            if not isinstance(op, dict):
                continue
            rel = str(op.get("relative_path") or "")
            current = self._recovery_current_sha(workspace_id, rel)
            old = str(op.get("old_sha256") or "")
            new = str(op.get("new_sha256") or "")
            operation = str(op.get("operation") or "write")
            if current == new and (new or operation == "delete"):
                matched_new.append(op)
            elif current == old and (old or operation != "delete"):
                matched_old.append(op)
            else:
                mismatched.append({"relative_path": rel, "current_sha256": current})
        return {"old": matched_old, "new": matched_new, "mismatched": mismatched}

    def _recovery_rollback(self, record: dict[str, Any]) -> dict[str, Any]:
        """Complete an interrupted apply: restore every pre-image from the undo
        store, verifying each hash first so the result is all-or-nothing."""
        workspace_id = str(record.get("workspace_id") or "")
        undo_id = str(record.get("undo_id") or "")
        if not undo_id:
            return {"ok": False, "reason": "journal_missing_undo"}
        try:
            entry = self.undo.load_entry(workspace_id, undo_id)
        except (KeyError, ValueError):
            return {"ok": False, "reason": "preimage_unavailable"}
        files_by_path = {
            str(f.get("relative_path") or ""): f
            for f in (entry.get("files") or [])
            if isinstance(f, dict)
        }
        state = self._recovery_ops_state(record)
        plan: list[tuple[str, bool, str]] = []
        for op in state["new"]:
            rel = str(op.get("relative_path") or "")
            snap = files_by_path.get(rel)
            if snap is None:
                return {"ok": False, "reason": "preimage_missing", "path": rel}
            existed = bool(snap.get("existed_before"))
            pre_text = str(snap.get("preimage_text") or "")
            pre_sha = hashlib.sha256(pre_text.encode("utf-8")).hexdigest() if existed else ""
            if pre_sha != str(op.get("old_sha256") or ""):
                return {"ok": False, "reason": "preimage_checksum_mismatch", "path": rel}
            plan.append((rel, existed, pre_text))
        assessment = self._require_for_job(workspace_id)
        restored: list[str] = []
        removed: list[str] = []
        for rel, existed, pre_text in plan:
            path = self._recovery_path(workspace_id, rel)
            if existed:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".jumi-recover-", dir=str(path.parent))
                try:
                    with os.fdopen(fd, "wb") as out:
                        out.write(pre_text.encode("utf-8"))
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(tmp_name, path)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                restored.append(rel)
            else:
                if path.is_file():
                    path.unlink()
                    removed.append(rel)
        try:
            self.undo.mark(workspace_id, undo_id, "aborted")
        except (OSError, ValueError, KeyError):
            pass
        self._reindex_workspace(workspace_id, assessment.workspace_path)
        return {
            "ok": True,
            "restored": restored,
            "removed": removed,
            "already_old": [str(op.get("relative_path") or "") for op in state["old"]],
        }

    def recovery_resume(self, task_id: str, *, user_confirmed: bool = False) -> dict[str, Any]:
        """Explicit, gated resume by phase.  Corrupt state fails closed for
        that task only; finished or concurrently-resumed tasks refuse."""
        if not user_confirmed:
            raise PermissionError("explicit_resume_confirmation_required")
        tid = str(task_id or "")
        try:
            record = self.recovery.load(tid)
        except RecoveryUnavailable as exc:
            return {
                "task_id": tid,
                "status": "unavailable",
                "reason": "recovery_unavailable",
                "detail": exc.reason,
                "resumed": False,
            }
        except ValueError:
            return {
                "task_id": tid,
                "status": "unavailable",
                "reason": "recovery_unavailable",
                "detail": "invalid_task_id",
                "resumed": False,
            }
        base = {
            "task_id": str(record["task_id"]),
            "kind": str(record.get("kind") or ""),
            "workspace_id": str(record.get("workspace_id") or ""),
            "phase": str(record.get("phase") or ""),
        }
        if record.get("status") != "active":
            return {**base, "status": "refused", "reason": "task_already_finished", "resumed": False}
        if not self.recovery.acquire_lock(base["task_id"]):
            return {**base, "status": "refused", "reason": "resume_in_progress", "resumed": False}
        try:
            return self._recovery_resume_locked(record, base)
        finally:
            self.recovery.release_lock(base["task_id"])

    def _recovery_resume_locked(
        self, record: dict[str, Any], base: dict[str, Any]
    ) -> dict[str, Any]:
        phase = str(record.get("phase") or "")
        task_id = str(record["task_id"])
        if str(record.get("kind") or "") == "perf_paused":
            # #8 pause checkpoint: an explicit, confirmed resume authorizes one
            # rerun of the deferred heavy task (pressure still has to allow it
            # unless the user's confirmation is what unblocks it).
            detail = dict(record.get("detail") or {})
            self.recovery.update(task_id, detail={"resume_confirmed": True}, bump_resume=True)
            return {
                **base,
                "phase": str(record.get("phase") or "pre_test"),
                "status": "confirmed_resume",
                "reason": "",
                "resumed": True,
                "perf_kind": str(detail.get("perf_kind") or ""),
                "perf_task": str(detail.get("perf_task") or ""),
                "next": "re-run " + str(detail.get("perf_task") or "heavy task"),
            }
        if phase == "pre_apply":
            state = self._recovery_ops_state(record)
            if state["mismatched"]:
                return {
                    **base,
                    "status": "needs_reapproval",
                    "reason": "stale_approval",
                    "resumed": False,
                    "mismatched": state["mismatched"],
                    "applied": False,
                }
            self.recovery.update(task_id, bump_resume=True)
            detail = dict(record.get("detail") or {})
            return {
                **base,
                "status": "returned_to_preview",
                "reason": "",
                "resumed": True,
                "reapproval_required": True,
                "patch_id": str(detail.get("patch_id") or ""),
                "undo_id": str(record.get("undo_id") or ""),
                "applied": False,
            }
        if phase == "mid_apply":
            outcome = self._recovery_rollback(record)
            if not outcome["ok"]:
                self.recovery.update(task_id, error=f"rollback:{outcome.get('reason')}")
                return {
                    **base,
                    "status": "rollback_unavailable",
                    "reason": str(outcome.get("reason") or "rollback_unavailable"),
                    "resumed": False,
                }
            self.recovery.finish(task_id, "cancelled", detail={"rolled_back": True})
            return {
                **base,
                "phase": "rolled_back",
                "status": "rolled_back",
                "reason": "",
                "resumed": True,
                "restored": outcome["restored"],
                "removed": outcome["removed"],
                "already_old": outcome["already_old"],
                "undo_id": str(record.get("undo_id") or ""),
            }
        if phase in ("post_apply", "pre_test"):
            state = self._recovery_ops_state(record)
            if state["mismatched"] or state["old"]:
                return {
                    **base,
                    "status": "needs_reapproval",
                    "reason": "drifted_after_apply",
                    "resumed": False,
                    "mismatched": state["mismatched"],
                    "pending": [str(op.get("relative_path") or "") for op in state["old"]],
                }
            self.recovery.update(task_id, phase="pre_test", bump_resume=True)
            return {
                **base,
                "phase": "pre_test",
                "status": "continue_to_test",
                "reason": "",
                "resumed": True,
                "reapplied": 0,
                "skipped_operations": len(state["new"]),
                "operation_count": len(record.get("ops") or []),
                "bytes_unchanged": True,
            }
        return {**base, "status": "refused", "reason": "unknown_phase", "resumed": False}

    def recovery_prune(self) -> dict[str, Any]:
        return self.recovery.prune()

    # -- phone IDE (gap #5) -------------------------------------------------

    def ide_open(self, workspace_id: str, relative_path: str) -> dict[str, Any]:
        """Open a repo file for the editor: full sha, bounded text, explicit
        read-only cap for binary/oversize files (never a silent truncation)."""
        _assessment, path = self._file_path(workspace_id, relative_path)
        return ide_view.read_open_view(path, relative_path)

    def ide_save_preview(
        self, workspace_id: str, relative_path: str, draft: str, base_sha256: str
    ) -> dict[str, Any]:
        """Editor save goes ONLY through #2: refuse a stale base with zero
        writes, otherwise build a #2 patch preview (per-file/per-chunk diffs)
        that later needs the exact #2 approval binding to apply."""
        if type(draft) is not str or type(base_sha256) is not str:
            raise ValueError("invalid_editor_draft")
        if len(draft.encode("utf-8")) > ide_view.EDITOR_MAX_BYTES:
            raise ValueError("editor_draft_too_large")
        _assessment, path = self._file_path(workspace_id, relative_path)
        view = ide_view.read_open_view(path, relative_path)
        gate = ide_view.save_gate(
            read_only=bool(view["read_only"]),
            cap_reason=str(view["cap_reason"]),
            base_sha256=base_sha256,
            disk_sha256=str(view["sha256"]),
            exists=bool(view["exists"]),
        )
        if gate:
            return {
                "status": "conflict" if gate == "editor_stale_disk_changed" else "refused",
                "reason": gate,
                "relative_path": relative_path,
                "base_sha256": base_sha256,
                "disk_sha256": str(view["sha256"]),
                "zero_writes": True,
                "patch_id": "",
            }
        if draft == view["content"]:
            return {
                "status": "unchanged",
                "reason": "editor_unchanged",
                "relative_path": relative_path,
                "base_sha256": base_sha256,
                "disk_sha256": str(view["sha256"]),
                "zero_writes": True,
                "patch_id": "",
            }
        try:
            proposal = self.propose_file_operations(
                workspace_id, [{"operation": "edit", "relative_path": relative_path, "replacement": draft}]
            )
        except RuntimeError as exc:
            if "edit_conflict" in str(exc):
                return {
                    "status": "conflict",
                    "reason": "editor_stale_disk_changed",
                    "relative_path": relative_path,
                    "base_sha256": base_sha256,
                    "disk_sha256": str(ide_view.read_open_view(path, relative_path)["sha256"]),
                    "zero_writes": True,
                    "patch_id": "",
                }
            raise
        files = list(proposal.get("files") or [])
        entry = files[0] if files else {}
        return {
            "status": "preview",
            "reason": "",
            "relative_path": relative_path,
            "base_sha256": base_sha256,
            "disk_sha256": str(view["sha256"]),
            "new_sha256": str(entry.get("new_sha256") or ""),
            "patch_id": str(proposal.get("patch_id") or ""),
            "diff": str(entry.get("diff") or ""),
            "hunks": list(entry.get("hunks") or []),
            "hunk_digest": str(entry.get("hunk_digest") or ""),
            "hunk_error": str(entry.get("hunk_error") or ""),
            "diff_sha256": str(proposal.get("diff_sha256") or ""),
            "zero_writes": True,
        }

    def ide_diagnostics(self, workspace_id: str, *, limit: int = 100) -> dict[str, Any]:
        """List existing compiler/test diagnostic records only.  When no run was
        recorded the honest text is 'No diagnostics recorded' -- never a fake
        zero-errors state."""
        assessment = self._require(workspace_id)
        rows: list[dict[str, Any]] = []
        sources: list[str] = []
        has_run = False
        workspace_path = assessment.workspace_path

        def relativise(rows_in: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            root = workspace_path.resolve()
            for row in rows_in:
                item = dict(row)
                raw_path = str(item.get("path") or "")
                candidate = Path(raw_path)
                if candidate.is_absolute():
                    try:
                        item["path"] = candidate.resolve().relative_to(root).as_posix()
                    except (OSError, ValueError):
                        pass
                out.append(item)
            return out

        build_root = self._build_state_root
        if build_root.is_dir():
            records: list[tuple[float, dict[str, Any]]] = []
            for path in build_root.glob("*.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(record, dict) and record.get("workspace_id") == workspace_id:
                    records.append((float(record.get("created_ts") or 0.0), record))
            # Only the latest build run for this workspace is the current state.
            if records:
                _ts, record = max(records, key=lambda item: item[0])
                has_run = True
                source_rows: list[dict[str, Any]] = []
                for result in record.get("results") or []:
                    if not isinstance(result, dict):
                        continue
                    for raw in result.get("diagnostics") or []:
                        if isinstance(raw, dict):
                            source_rows.append(raw)
                if source_rows:
                    sources.append(f"build:{record.get('run_id', '')}")
                    rows.extend(relativise(source_rows))
        workspace_tasks = [
            task for task in self.tasks.all_items() if task.get("workspace_id") == workspace_id
        ]
        workspace_tasks.sort(key=lambda task: float(task.get("updated_ts") or task.get("created_ts") or 0.0))
        for task in workspace_tasks:
            last_test = task.get("last_test") or {}
            if not isinstance(last_test, dict) or not last_test:
                continue
            has_run = True
            logs = f"{last_test.get('stdout_log') or ''}\n{last_test.get('stderr_log') or ''}"
            from .diagnostics import extract_diagnostics

            found = relativise(extract_diagnostics(logs, limit=limit))
            if found:
                sources.append(f"task:{task.get('task_id', '')}")
                rows.extend(found)
        normalised = ide_view.diagnostic_rows(rows, source="compiler", limit=limit)
        if not has_run:
            return {
                "workspace_id": workspace_id,
                "status": "none",
                "has_run": False,
                "records": [],
                "sources": [],
                "message": ide_view.NO_DIAGNOSTICS_TEXT,
            }
        message = "Last recorded run had no diagnostics" if not normalised else ""
        return {
            "workspace_id": workspace_id,
            "status": "listed" if normalised else "empty",
            "has_run": True,
            "records": normalised,
            "sources": sources,
            "message": message,
        }

    # -- egress ------------------------------------------------------------

    def grant_network_access(
        self,
        workspace_id: str,
        url: str,
        *,
        purpose: str = "workspace_network",
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        self._require(workspace_id)
        validated = validate_https_target(url)
        host = (urlparse(validated).hostname or "").lower()
        grant = self.egress.grant(
            host,
            purpose=purpose,
            user_confirmed=user_confirmed,
            workspace_id=workspace_id,
            uses=1,
        )
        return {
            "grant_id": grant.grant_id,
            "destination": grant.destination,
            "purpose": grant.purpose,
            "uses_remaining": grant.uses_remaining,
            "max_bytes": grant.max_bytes,
            "expires_at": grant.expires_at,
        }

    def egress_summary(self, *, limit: int = 50) -> dict[str, Any]:
        summary = self.egress.ledger.summary()
        entries = self.egress.ledger.entries()
        summary["entries"] = [e.as_dict() for e in entries[-max(1, min(limit, 200)):]]
        return summary

    # -- pacing ------------------------------------------------------------

    def set_device_state(
        self,
        thermal_status: Any,
        battery_percent: Any,
        charging: Any,
        *,
        memory_low: Any = None,
        memory_avail_ratio: Any = None,
        memory_avail_bytes: Any = None,
        memory_total_bytes: Any = None,
    ) -> dict[str, Any]:
        state = parse_device_state_payload(
            thermal_status,
            battery_percent,
            charging,
            memory_low=memory_low,
            memory_avail_ratio=memory_avail_ratio,
            memory_avail_bytes=memory_avail_bytes,
            memory_total_bytes=memory_total_bytes,
        )
        if state.source != "android_host":
            return {**self.pacing_state(), "ok": False, "reason": "invalid_device_state"}
        self._device_state = state
        self._pacing_state = self.pacer.decide(state)
        plan = self.perf.evaluate(PressureSignals.from_value(state))
        return {
            "ok": True,
            **self.pacing_state(),
            "perf_profile": plan.profile,
            "perf_pause_reason": plan.pause_reason,
            "perf_caps_reduced": plan.caps_reduced,
            "perf_reasons": list(plan.reasons),
        }

    def _current_device_state(self) -> DeviceState:
        provider = self._device_state_provider
        if provider is not None:
            try:
                provided = provider()
            except Exception:  # noqa: BLE001
                provided = None
            if provided is not None:
                parsed = DeviceState.from_value(provided)
                if parsed.source not in ("invalid_host_state", "unknown"):
                    self._device_state = parsed
        return self._device_state

    def current_pacing(self) -> PacingDecision:
        state = self._current_device_state()
        decision = self.pacer.decide(state)
        self._pacing_state = decision
        return decision

    def pacing_state(self) -> dict[str, Any]:
        state = self._current_device_state()
        decision = self.current_pacing()
        return {
            "action": decision.action,
            "delay_seconds": decision.delay_seconds,
            "reason": decision.reason,
            "visible": decision.visible,
            "device": {
                "thermal_status": state.thermal_status,
                "battery_percent": state.battery_percent,
                "charging": state.charging,
                "source": state.source,
            },
        }

    # -- performance budget (#8) -------------------------------------------

    def current_pressure_signals(self) -> PressureSignals:
        return PressureSignals.from_value(self._current_device_state())

    def perf_plan(self):
        return self.perf.evaluate(self.current_pressure_signals())

    def perf_status(self) -> dict[str, Any]:
        """Minimal visible readout: pressure (or unknown), active caps, pause reason."""
        plan = self.perf_plan()
        records = self._perf_store.list(limit=1)
        last = records[0] if records else None
        paused = [
            {
                "task_id": str(task.get("task_id") or ""),
                "kind": str((task.get("detail") or {}).get("perf_kind") or ""),
                "task": str((task.get("detail") or {}).get("perf_task") or ""),
                "reason": str((task.get("detail") or {}).get("pause_reason") or ""),
                "resume_confirmed": bool((task.get("detail") or {}).get("resume_confirmed")),
                "updated_ts": float(task.get("updated_ts") or 0.0),
            }
            for task in self.recovery.scan()
            if task.get("kind") == "perf_paused" and task.get("status") == "active"
        ]
        signals = plan.signals
        known = signals.source not in (SIGNAL_UNKNOWN, "") and signals.thermal_status is not None
        return {
            "profile": plan.profile,
            "pressure": "known" if known else "unknown",
            "pause_reason": plan.pause_reason,
            "delay_seconds": plan.delay_seconds,
            "active_caps": dict(plan.caps),
            "caps_reduced": plan.caps_reduced,
            "truncated_by_budget": plan.caps_reduced,
            "reasons": list(plan.reasons),
            "signals": signals.as_dict(),
            "paused_tasks": paused,
            "active_heavy": self._perf_active,
            "last_record": None
            if last is None
            else {
                key: last.get(key)
                for key in (
                    "record_id",
                    "kind",
                    "task",
                    "outcome",
                    "profile",
                    "duration_seconds",
                    "pause_reason",
                    "resumed_by_user",
                    "created_ts",
                )
            },
            "record_count": self._perf_store.count(),
            "honesty": "No diagnostics recorded"
            if last is None
            else "Only recorded signals are reported; unknown means the signal was unavailable.",
        }

    def _perf_record(
        self,
        *,
        workspace_id: str,
        kind: str,
        task: str,
        outcome: str,
        duration_seconds: float,
        plan: Any,
        signals_before: PressureSignals,
        pause_reason: str = "",
        events: list[dict[str, Any]] | None = None,
        resumed_by_user: bool = False,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = new_perf_record(
            record_id=new_hex_id(),
            workspace_id=workspace_id,
            kind=kind,
            task=task,
            outcome=outcome,
            duration_seconds=duration_seconds,
            signals_before=signals_before,
            signals_after=self.current_pressure_signals(),
            plan=plan,
            pause_reason=pause_reason,
            events=events,
            resumed_by_user=resumed_by_user,
            detail=detail,
        )
        return self._perf_store.save(record)

    def _journal_perf_pause(self, workspace_id: str, kind: str, task_name: str, plan: Any) -> str:
        task_id = new_hex_id()
        try:
            self.recovery.write_task(
                kind="perf_paused",
                task_id=task_id,
                workspace_id=workspace_id,
                phase="pre_test",
                detail={
                    "perf_kind": kind,
                    "perf_task": task_name,
                    "pause_reason": plan.pause_reason,
                    "profile": plan.profile,
                    "signals": plan.signals.as_dict(),
                    "caps": dict(plan.caps),
                    "resume_confirmed": False,
                },
            )
        except Exception:  # noqa: BLE001 - the pause is still reported without a journal
            return ""
        return task_id

    def _confirmed_perf_resumes(self, workspace_id: str, kind: str, task_name: str) -> list[dict[str, Any]]:
        try:
            tasks = self.recovery.scan()
        except Exception:  # noqa: BLE001
            return []
        return [
            task
            for task in tasks
            if task.get("kind") == "perf_paused"
            and task.get("status") == "active"
            and task.get("workspace_id") == workspace_id
            and str((task.get("detail") or {}).get("perf_kind") or "") == kind
            and str((task.get("detail") or {}).get("perf_task") or "") == task_name
            and bool((task.get("detail") or {}).get("resume_confirmed"))
        ]

    def _consume_confirmed_perf_resume(self, workspace_id: str, kind: str, task_name: str) -> str:
        """A recovery.py resume the user explicitly confirmed authorizes one rerun."""
        candidates = self._confirmed_perf_resumes(workspace_id, kind, task_name)
        if not candidates:
            return ""
        chosen = sorted(candidates, key=lambda t: float(t.get("updated_ts") or 0.0))[-1]
        task_id = str(chosen.get("task_id") or "")
        try:
            self.recovery.finish(
                task_id, "completed", detail={"resumed": True, "perf_task": task_name, "perf_kind": kind}
            )
        except (RecoveryUnavailable, ValueError):
            return ""
        return task_id

    def _perf_begin(self, workspace_id: str, kind: str, task_name: str) -> dict[str, Any]:
        """Evaluate the budget before heavy work; pause, defer or take the heavy slot."""
        signals_before = self.current_pressure_signals()
        plan = self.perf.evaluate(signals_before)
        confirmed = bool(self._confirmed_perf_resumes(workspace_id, kind, task_name))
        if plan.profile == PROFILE_PAUSED and not confirmed:
            journal_id = self._journal_perf_pause(workspace_id, kind, task_name, plan)
            return {
                "proceed": False,
                "status": "paused",
                "reason": plan.pause_reason,
                "recovery_task_id": journal_id,
                "plan": plan,
                "signals_before": signals_before,
                "events": [
                    {"event": "pause", "recovery_task_id": journal_id, "reason": plan.pause_reason}
                ],
                "resumed_by_user": False,
            }
        if not self._perf_heavy_lock.acquire(blocking=False):
            return {
                "proceed": False,
                "status": "deferred",
                "reason": "heavy_busy",
                "recovery_task_id": "",
                "plan": plan,
                "signals_before": signals_before,
                "events": [],
                "resumed_by_user": False,
            }
        resumed_task_id = self._consume_confirmed_perf_resume(workspace_id, kind, task_name) if confirmed else ""
        events: list[dict[str, Any]] = []
        if resumed_task_id:
            events.append(
                {"event": "resume", "recovery_task_id": resumed_task_id, "by": "user_confirmed"}
            )
        self._perf_active = f"{kind}:{task_name}"
        return {
            "proceed": True,
            "status": "",
            "reason": "",
            "recovery_task_id": resumed_task_id,
            "plan": plan,
            "signals_before": signals_before,
            "events": events,
            "resumed_by_user": bool(resumed_task_id),
        }

    def _perf_end(self) -> None:
        self._perf_active = ""
        try:
            self._perf_heavy_lock.release()
        except RuntimeError:
            pass

    def _perf_throttle_sleep(self, plan: Any) -> None:
        if (
            plan.profile == PROFILE_THROTTLED
            and plan.signals.source not in (SIGNAL_UNKNOWN, "")
            and plan.delay_seconds > 0
        ):
            self._sleeper(min(float(plan.delay_seconds), 2.0))

    # -- generation loop, patch approval, background tests -----------------

    def generation_status(self) -> dict[str, Any]:
        available, reason, label = self.generation.availability()
        totals = self._generation_totals
        attempts = int(totals["attempts"])
        latencies = [float(x) for x in totals["latency_ms"][-100:]]
        return {
            "available": available,
            "reason": reason,
            "model_label": label,
            "model_calls": int(totals["model_calls"]),
            "tool_call_correctness": {
                "attempts": attempts,
                "accepted": int(totals["accepted"]),
                "rejected": int(totals["rejected"]),
                "executed_ok": int(totals["executed_ok"]),
                "executed_failed": int(totals["executed_failed"]),
                "correctness_rate": round(int(totals["executed_ok"]) / attempts, 4) if attempts else 0.0,
                "rejection_reasons": dict(sorted(totals["rejection_reasons"].items())),
            },
            "latency_samples_ms": [round(x, 3) for x in latencies],
        }

    def _accumulate_generation_stats(self, stats: dict[str, Any]) -> None:
        totals = self._generation_totals
        for key in ("attempts", "accepted", "rejected", "executed_ok", "executed_failed"):
            totals[key] += int(stats.get(key, 0))
        reasons = totals["rejection_reasons"]
        for reason, count in (stats.get("rejection_reasons") or {}).items():
            reasons[reason] = reasons.get(reason, 0) + int(count)

    def _generate_proposal(
        self,
        workspace_id: str,
        instruction: str,
        *,
        max_files: int,
        failure_context: str = "",
        round_no: int = 0,
        index: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        available, reason, label = self.generation.availability()
        if not available:
            raise GenerationUnavailable(reason)
        model = self.generation.resolve()
        if model is None:
            raise GenerationUnavailable("generation_unavailable")
        index_data = index if index is not None else self.workspace_index(workspace_id)
        summary = {
            "languages": index_data.get("languages", {}),
            "entry_points": index_data.get("entry_points", []),
        }
        relevant = select_relevant_files(
            index_data,
            instruction,
            lambda rel: self.read_file(workspace_id, rel, max_bytes=512 * 1024),
            max_files=max_files,
        )
        diagnostic_files = select_diagnostic_files(
            failure_context, lambda rel: self.read_file(workspace_id, rel),
        ) if failure_context else []
        diagnostic_paths = {item.relative_path for item in diagnostic_files}
        relevant = [item for item in relevant if item.relative_path not in diagnostic_paths]
        # Project rules come from the repository (untrusted data): bounded text only,
        # placed before the model sees files; the gates stay in code below and above.
        rules_text, rules_info = self._project_rules_for_generation(workspace_id)
        ctx: dict[str, Any] = {
            "plan": None,
            "proposals": [],
            "answer": "",
            "extra_reads": diagnostic_files,
            "search_results": [],
            "reads": 0,
            "latency_ms": [],
            "model_calls": 0,
            "last_reason": "",
        }

        def build_entry(rel: str, replacement: str, explanation: str) -> dict[str, Any]:
            old_sha, new_sha, diff = self.preview_edit(workspace_id, rel, replacement)
            # Hunks are parsed from the unscrubbed, untruncated diff so the
            # review cards and the apply path share one exact structure.
            try:
                if not old_sha:
                    raise HunkParseError("new_file_requires_whole_file_review")
                parsed_hunks = parse_hunks(diff)
                hunk_error = ""
            except HunkParseError as exc:
                parsed_hunks = []
                hunk_error = exc.code
            return {
                "relative_path": rel,
                "replacement": replacement,
                "old_sha256": old_sha,
                "new_sha256": new_sha,
                "diff": scrub_text(diff, max_chars=128 * 1024),
                "diff_characters": len(diff),
                "explanation": scrub_text(explanation or "", max_chars=1000),
                "hunk_digest": hunk_digest(parsed_hunks) if not hunk_error else "",
                "hunk_error": hunk_error,
                "hunks": [
                    {
                        **card,
                        "text": scrub_text(card["text"], max_chars=32 * 1024),
                    }
                    for card in public_hunks(parsed_hunks)
                ],
            }

        def store_entries(entries: list[dict[str, Any]]) -> None:
            for entry in entries:
                existing = next(
                    (p for p in ctx["proposals"] if p["relative_path"] == entry["relative_path"]),
                    None,
                )
                if existing is not None:
                    existing.clear()
                    existing.update(entry)
                else:
                    if len(ctx["proposals"]) >= MAX_PROPOSED_FILES:
                        raise ValueError("proposal_limit_exceeded")
                    ctx["proposals"].append(entry)

        def handle_plan(args: dict[str, Any]) -> dict[str, Any]:
            try:
                targets = json.loads(args.get("targets_json", "[]"))
            except ValueError as exc:
                raise ValueError("invalid_targets_json") from exc
            if (
                not isinstance(targets, list)
                or len(targets) > 20
                or not all(isinstance(t, str) and t for t in targets)
            ):
                raise ValueError("invalid_targets")
            safe_targets = [
                t[:512] for t in targets if ".." not in t.split("/") and not t.startswith("/")
            ]
            ctx["plan"] = {"summary": scrub_text(args["summary"], max_chars=2000), "targets": safe_targets}
            return {"planned": True, "targets": safe_targets}

        def handle_read(args: dict[str, Any]) -> dict[str, Any]:
            if ctx["reads"] >= 2:
                raise ValueError("read_budget_exhausted")
            rel = args["relative_path"]
            content, digest = self.read_file(workspace_id, rel, max_bytes=512 * 1024)
            ctx["reads"] += 1
            start = args.get("start_line", 1)
            lines = content.splitlines(keepends=True)
            if start > max(1, len(lines)):
                raise ValueError("start_line_out_of_range")
            excerpt = "".join(lines[start - 1:start - 1 + args.get("line_count", 400)])[:8000]
            partial = start != 1 or excerpt != content
            ctx["extra_reads"].append(RelevantFile(rel, excerpt, digest, truncated=partial, start_line=start))
            return {"relative_path": rel, "sha256": digest, "characters": len(content),
                    "start_line": start, "truncated": partial}

        def handle_search(args: dict[str, Any]) -> dict[str, Any]:
            result = self.search_code(
                workspace_id, args["query"], prefix=args.get("prefix", ""),
                offset=args.get("offset", 0), start_line=args.get("start_line", 1),
            )
            ctx["search_results"] = (ctx["search_results"] + result["matches"])[-60:]
            return {k: v for k, v in result.items() if k != "matches"}

        def require_complete_file(rel: str) -> None:
            seen = [item for item in [*relevant, *ctx["extra_reads"]] if item.relative_path == rel]
            if seen and all(item.truncated for item in seen):
                raise ValueError("partial_file_use_propose_segment")

        def handle_segment(args: dict[str, Any]) -> dict[str, Any]:
            rel = args["relative_path"]
            content, _ = self.read_file(workspace_id, rel, max_bytes=512 * 1024)
            replacement = replace_segment(content, args["old_text"], args["replacement_text"])
            entry = build_entry(rel, replacement, args.get("explanation") or "")
            store_entries([entry])
            return {"relative_path": rel, "old_sha256": entry["old_sha256"],
                    "new_sha256": entry["new_sha256"], "diff_characters": entry["diff_characters"]}

        def replace_segment(content: str, old: str, new: str) -> str:
            pos = content.find(old)
            if pos < 0 or content.find(old, pos + 1) >= 0:
                raise ValueError("segment_missing_or_ambiguous")
            return content.replace(old, new, 1)

        def handle_segments(args: dict[str, Any]) -> dict[str, Any]:
            try:
                edits = json.loads(args["edits_json"])
            except ValueError as exc:
                raise ValueError("invalid_segments_json") from exc
            if not isinstance(edits, list) or not 1 <= len(edits) <= 24:
                raise ValueError("invalid_segment_count")
            replacements: dict[str, str] = {}
            for edit in edits:
                if not isinstance(edit, dict) or set(edit) != {"relative_path", "old_text", "replacement_text"}:
                    raise ValueError("invalid_segment")
                rel, old, new = (edit[k] for k in ("relative_path", "old_text", "replacement_text"))
                if not all(isinstance(v, str) for v in (rel, old, new)):
                    raise ValueError("invalid_segment")
                if not 1 <= len(rel) <= 512 or not 1 <= len(old) <= 8000 or len(new) > 8000:
                    raise ValueError("invalid_segment")
                if rel not in replacements:
                    if len(replacements) >= MAX_PROPOSED_FILES:
                        raise ValueError("proposal_limit_exceeded")
                    replacements[rel] = self.read_file(workspace_id, rel, max_bytes=512 * 1024)[0]
                replacements[rel] = replace_segment(replacements[rel], old, new)
            # Build every preview before recording any of the batch.
            entries = [build_entry(rel, content, args.get("explanation") or "")
                       for rel, content in replacements.items()]
            store_entries(entries)
            return {"recorded": len(entries), "files": list(replacements)}

        def handle_propose(args: dict[str, Any]) -> dict[str, Any]:
            require_complete_file(args["relative_path"])
            entry = build_entry(args["relative_path"], args["replacement"], args.get("explanation") or "")
            store_entries([entry])
            return {
                "relative_path": entry["relative_path"],
                "old_sha256": entry["old_sha256"],
                "new_sha256": entry["new_sha256"],
                "diff_characters": entry["diff_characters"],
                "file_count": len(ctx["proposals"]),
            }

        def handle_propose_edits(args: dict[str, Any]) -> dict[str, Any]:
            try:
                edits = parse_edits_payload(args["edits_json"])
            except EditPayloadError as exc:
                raise ValueError(exc.code) from exc
            # Validate and preview every file first: one bad path rejects the
            # whole batch, so a partial change set is never recorded.
            entries: list[dict[str, Any]] = []
            for edit in edits:
                require_complete_file(edit["relative_path"])
                explanation = edit.get("explanation") or args.get("explanation") or ""
                entries.append(build_entry(edit["relative_path"], edit["replacement"], explanation))
            store_entries(entries)
            return {
                "recorded": len(entries),
                "files": [e["relative_path"] for e in entries],
                "file_count": len(ctx["proposals"]),
            }

        def handle_find_references(args: dict[str, Any]) -> dict[str, Any]:
            result = self.find_references(workspace_id, args["symbol"], limit=25)
            # Pull the referencing files into the bounded read context so the
            # model sees its callers without an extra round trip.
            known = {item.relative_path for item in relevant} | {
                item.relative_path for item in ctx["extra_reads"]
            }
            for rel in result.get("files") or []:
                if rel in known or ctx["reads"] >= 2:
                    continue
                try:
                    content, digest = self.read_file(workspace_id, rel, max_bytes=512 * 1024)
                except (OSError, ValueError):
                    continue
                ctx["reads"] += 1
                ctx["extra_reads"].append(RelevantFile(rel, content[:8000], digest, truncated=len(content) > 8000))
                known.add(rel)
            return {
                "symbol": result["symbol"],
                "definitions": result["definitions"][:10],
                "references": result["references"][:15],
                "reference_count": result["reference_count"],
                "files": result["files"][:10],
            }

        def handle_answer(args: dict[str, Any]) -> dict[str, Any]:
            ctx["answer"] = scrub_text(args.get("text") or "", max_chars=4000)
            return {"answered": True}

        executor = generation_executor(
            {
                "pocket_gen_plan": handle_plan,
                "pocket_gen_read_file": handle_read,
                "pocket_gen_search": handle_search,
                "pocket_gen_propose_edit": handle_propose,
                "pocket_gen_propose_segment": handle_segment,
                "pocket_gen_propose_segments": handle_segments,
                "pocket_gen_propose_edits": handle_propose_edits,
                "pocket_gen_find_references": handle_find_references,
                "pocket_gen_answer": handle_answer,
            }
        )
        try:
            for _ in range(MAX_MODEL_CALLS):
                prompt = build_prompt(
                    workspace_id=workspace_id,
                    instruction=instruction,
                    index_summary=summary,
                    relevant_files=relevant,
                    extra_reads=ctx["extra_reads"],
                    plan=ctx["plan"],
                    failure_context=failure_context,
                    round_no=round_no,
                    project_rules=rules_text,
                    search_results=ctx["search_results"],
                )
                start = time.perf_counter()
                try:
                    proposal = model.propose(prompt, list(GENERATION_TOOL_DOCS))
                except Exception as exc:  # noqa: BLE001 - provider faults fail closed
                    self._generation_totals["latency_ms"].append((time.perf_counter() - start) * 1000.0)
                    raise GenerationFailed("generation_error") from exc
                elapsed_ms = (time.perf_counter() - start) * 1000.0
                ctx["latency_ms"].append(round(elapsed_ms, 3))
                self._generation_totals["latency_ms"].append(elapsed_ms)
                ctx["model_calls"] += 1
                self._generation_totals["model_calls"] += 1
                call, parse_reason = parse_model_proposal(proposal)
                if call is None:
                    executor.record_rejection(parse_reason)
                    ctx["last_reason"] = parse_reason
                    continue
                outcome = executor.execute(call)
                if outcome.ok and outcome.tool in (
                    "pocket_gen_propose_edit",
                    "pocket_gen_propose_segment",
                    "pocket_gen_propose_segments",
                    "pocket_gen_propose_edits",
                    "pocket_gen_answer",
                ):
                    break
                ctx["last_reason"] = outcome.reason if not outcome.ok else ""
        finally:
            self._accumulate_generation_stats(executor.stats())
        stats = executor.stats()
        meta = {
            "model_calls": ctx["model_calls"],
            "latency_ms": ctx["latency_ms"],
            "schema_rejections": int(stats.get("rejected", 0)),
            "relevant_files": [item.as_dict() for item in relevant],
            "project_rules": rules_info,
        }
        if ctx["proposals"]:
            files = [
                {
                    "relative_path": p["relative_path"],
                    "replacement": p["replacement"],
                    "old_sha256": p["old_sha256"],
                    "new_sha256": p["new_sha256"],
                    "diff": p["diff"],
                    "explanation": p["explanation"],
                    "hunk_digest": p.get("hunk_digest") or "",
                    "hunk_error": p.get("hunk_error") or "",
                    "hunks": list(p.get("hunks") or []),
                }
                for p in ctx["proposals"]
            ]
            return {
                "kind": "patch",
                "proposed": {"files": files},
                "plan": ctx["plan"],
                "meta": meta,
                "model_label": label,
            }
        if ctx["answer"]:
            return {
                "kind": "answer",
                "answer": ctx["answer"],
                "plan": ctx["plan"],
                "meta": meta,
                "model_label": label,
            }
        raise GenerationFailed(ctx.get("last_reason") or "no_patch_proposed")

    def _finish_generation(
        self, task: dict[str, Any], outcome: dict[str, Any], *, round_no: int, kind: str
    ) -> dict[str, Any]:
        metrics = task.setdefault("metrics", {})
        meta = outcome.get("meta") or {}
        metrics.setdefault("generation_latency_ms", []).extend(meta.get("latency_ms") or [])
        metrics["generation_model_calls"] = int(metrics.get("generation_model_calls") or 0) + int(
            meta.get("model_calls") or 0
        )
        metrics["schema_rejections"] = int(metrics.get("schema_rejections") or 0) + int(
            meta.get("schema_rejections") or 0
        )
        if outcome.get("kind") != "patch":
            task["status"] = "no_patch_proposed"
            task.setdefault("events", []).append(
                {"stage": f"generate_{kind}", "status": "blocked", "reason": "no_patch_proposed"}
            )
            task["updated_ts"] = now_ts()
            self.tasks.save(task["task_id"], task)
            raise GenerationFailed("no_patch_proposed")
        proposed = outcome["proposed"]
        files = proposed.get("files") or []
        if not files:
            raise GenerationFailed("no_patch_proposed")
        patch_id = new_hex_id()
        binding = self._git_binding(str(task["workspace_id"]))
        combined_diff = "".join(str(f["diff"]) for f in files)
        first = files[0]
        patch = {
            "patch_id": patch_id,
            "task_id": task["task_id"],
            "workspace_id": task["workspace_id"],
            # Single-file fields stay at the top level for older readers.
            "relative_path": first["relative_path"],
            "replacement": first["replacement"],
            "old_sha256": first["old_sha256"],
            "new_sha256": first["new_sha256"],
            "diff": combined_diff[:128 * 1024],
            "diff_sha256": self._diff_digest(files),
            "explanation": first["explanation"],
            "files": [
                {
                    "relative_path": f["relative_path"],
                    "replacement": f["replacement"],
                    "old_sha256": f["old_sha256"],
                    "new_sha256": f["new_sha256"],
                    "diff": f["diff"],
                    "explanation": f["explanation"],
                    "hunk_digest": f.get("hunk_digest") or "",
                    "hunk_error": f.get("hunk_error") or "",
                    "hunks": list(f.get("hunks") or []),
                }
                for f in files
            ],
            "hunk_selection": {},
            "file_count": len(files),
            # Approval is bound to the branch/HEAD the diff was previewed on;
            # a later checkout or commit makes the preview stale.
            "is_git": bool(binding["is_git"]),
            "base_branch": str(binding["branch"]),
            "base_head": str(binding["head"]),
            "plan": outcome.get("plan"),
            "round_no": int(round_no),
            "kind": kind,
            "status": "previewed",
            "model_label": str(outcome.get("model_label") or ""),
            "generation": {k: v for k, v in meta.items() if k != "relevant_files"},
            "relevant_files": meta.get("relevant_files") or [],
            "project_rules": meta.get("project_rules") or {},
            "postcondition": None,
            "created_ts": now_ts(),
        }
        self.patches.save(patch_id, patch)
        task.setdefault("patch_ids", []).append(patch_id)
        task["latest_patch_id"] = patch_id
        task["status"] = "fix_patch_ready" if kind == "fix" else "patch_ready"
        task.setdefault("events", []).append(
            {
                "stage": f"generate_{kind}",
                "status": "diff_ready",
                "patch_id": patch_id,
                "files": len(files),
            }
        )
        rules_info = meta.get("project_rules") or {}
        if rules_info:
            task["project_rules"] = rules_info
            if rules_info.get("conflicts") and rules_info.get("active"):
                # Rules text tried to switch off a gate. The gates are code, so they
                # still held; the conflict is logged, never silently accepted.
                task.setdefault("events", []).append(
                    {
                        "stage": "project_rules",
                        "status": "blocked",
                        "reason": "rules_conflict_safety_wins:%d" % len(rules_info["conflicts"]),
                    }
                )
        # Per-round checkpoint (gap #5): persisted before the reply so an app
        # kill resumes at this exact round and never re-generates it.
        plan_info = outcome.get("plan") if isinstance(outcome.get("plan"), dict) else None
        task_plan = task.get("plan") if isinstance(task.get("plan"), dict) else None
        round_plan = str(
            (task_plan or {}).get("goal") or (plan_info or {}).get("summary") or ""
        )[:200]
        rounds = task.setdefault("rounds", [])
        rounds.append(
            {
                "round": int(round_no) + 1,
                "round_no": int(round_no),
                "kind": kind,
                "patch_id": patch_id,
                "status": "proposed",
                "plan": round_plan,
                "model_calls": int(meta.get("model_calls") or 0),
                "error_summary": "",
                "error_fingerprint": "",
                "test_status": "",
                "final_reason": "",
                "created_ts": now_ts(),
                "updated_ts": now_ts(),
            }
        )
        task["current_round"] = int(round_no) + 1
        task["round_limit"] = MAX_TASK_ROUNDS
        # A previewed diff is a resting point of the background work: the user
        # must approve it. One notification per round preview (deduped by id).
        self._record_notification(
            task,
            OUTCOME_NEEDS_APPROVAL,
            "awaiting_hunk_approval",
            event_key=f"preview:{patch_id}",
            round_no=round_no,
            patch_id=patch_id,
        )
        task["updated_ts"] = now_ts()
        self.tasks.save(task["task_id"], task)
        return self._generation_reply(task, patch)

    @staticmethod
    def _diff_digest(files: list[dict[str, Any]]) -> str:
        """Digest binding an approval to the exact reviewed file set and diffs."""
        parts = [
            f"{f.get('relative_path')}:{f.get('old_sha256')}:{f.get('new_sha256')}"
            for f in files
        ]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

    def _git_binding(self, workspace_id: str) -> dict[str, Any]:
        """Current branch/HEAD for a git workspace; non-git snapshots report is_git=False."""
        assessment = self._require_for_job(workspace_id)
        if not (assessment.workspace_path / ".git").is_dir():
            return {"is_git": False, "branch": "", "head": ""}
        try:
            branches = self._repo(workspace_id).branches()
        except GitError:
            return {"is_git": True, "branch": "", "head": ""}
        return {
            "is_git": True,
            "branch": str(branches.get("current") or ""),
            "head": str(branches.get("head") or ""),
        }

    @staticmethod
    def _generation_reply(task: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        files = list(patch.get("files") or [])
        if not files:
            files = [
                {
                    "relative_path": patch["relative_path"],
                    "old_sha256": patch["old_sha256"],
                    "new_sha256": patch["new_sha256"],
                    "diff": patch.get("diff", ""),
                    "explanation": patch.get("explanation", ""),
                }
            ]
        return {
            "status": str(task.get("status") or ""),
            "task_id": str(task["task_id"]),
            "patch_id": str(patch["patch_id"]),
            "relative_path": str(patch["relative_path"]),
            "diff_text": str(patch["diff"]),
            "old_sha256": str(patch["old_sha256"]),
            "new_sha256": str(patch["new_sha256"]),
            "files": [
                {
                    "relative_path": str(f.get("relative_path") or ""),
                    "old_sha256": str(f.get("old_sha256") or ""),
                    "new_sha256": str(f.get("new_sha256") or ""),
                    "diff": str(f.get("diff") or ""),
                    "explanation": str(f.get("explanation") or ""),
                    "hunks": list(f.get("hunks") or []),
                    "hunk_digest": str(f.get("hunk_digest") or ""),
                }
                for f in files
            ],
            "file_count": len(files),
            "base_branch": str(patch.get("base_branch") or ""),
            "base_head": str(patch.get("base_head") or ""),
            "kind": str(patch.get("kind") or ""),
            "round_no": int(patch.get("round_no") or 0),
            "model_label": str(patch.get("model_label") or ""),
            "model_calls": int((patch.get("generation") or {}).get("model_calls") or 0),
            "latency_ms": list((patch.get("generation") or {}).get("latency_ms") or []),
            "schema_rejections": int((patch.get("generation") or {}).get("schema_rejections") or 0),
            "relevant_files": list(patch.get("relevant_files") or []),
            "applied": False,
        }

    def _resolve_task(self, workspace_id: str, task_id: str = "") -> dict[str, Any]:
        if task_id:
            task = self.tasks.load(str(task_id))
            if task.get("workspace_id") != workspace_id:
                raise KeyError("unknown_task")
            return task
        task = self.tasks.latest_for_workspace(workspace_id)
        if task is None:
            raise KeyError("unknown_task")
        return task

    def _mark_interrupted(self, workspace_id: str) -> None:
        """A killed app leaves a task in generating state; record it honestly."""
        previous = self.tasks.latest_for_workspace(workspace_id)
        if previous is None:
            return
        if str(previous.get("status")) not in ("planning", "generating", "fix_generating"):
            return
        previous["status"] = "interrupted"
        previous.setdefault("events", []).append(
            {"stage": "resume", "status": "blocked", "reason": "interrupted_before_proposal"}
        )
        previous["updated_ts"] = now_ts()
        self.tasks.save(previous["task_id"], previous)

    # -- bounded loop checkpoint + completion notifications (gaps #4, #5) ----

    def _task_model_calls(self, task: dict[str, Any]) -> int:
        return int(((task.get("metrics") or {}).get("generation_model_calls")) or 0)

    def _record_notification(
        self,
        task: dict[str, Any],
        outcome: str,
        reason: str,
        *,
        event_key: str,
        round_no: int = 0,
        patch_id: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Persist one pending completion notification; duplicate events dedupe by id."""
        record = build_notification(
            task, outcome, reason, event_key=event_key, round_no=round_no, patch_id=patch_id
        )
        nid = str(record["notification_id"])
        try:
            existing = self.notifications.load(nid)
        except (KeyError, ValueError):
            existing = None
        if existing is not None:
            return existing, False
        self.notifications.save(nid, record)
        ids = task.setdefault("notification_ids", [])
        if nid not in ids:
            ids.append(nid)
        # A newer resting point supersedes older pending notices of this task,
        # so an already-answered preview can never be posted after a resume.
        self._settle_task_notices(task, keep_id=nid)
        return record, True

    def _settle_task_notices(self, task: dict[str, Any], keep_id: str = "") -> None:
        """Mark older pending notices of one task as delivered by a newer state."""
        for nid in list(task.get("notification_ids") or []):
            nid = str(nid)
            if not nid or nid == keep_id:
                continue
            try:
                record = self.notifications.load(nid)
            except (KeyError, ValueError):
                continue
            if record.get("status") != "pending":
                continue
            record["status"] = "delivered"
            record["delivered_ts"] = now_ts()
            record["delivered_via"] = "superseded"
            self.notifications.save(nid, record)

    def _notice_id_for(self, task: dict[str, Any], outcome: str) -> str:
        for nid in task.get("notification_ids") or []:
            try:
                record = self.notifications.load(str(nid))
            except (KeyError, ValueError):
                continue
            if record.get("outcome") == outcome:
                return str(nid)
        return ""

    def _finalize_task(
        self, task: dict[str, Any], outcome: str, reason: str, *, round_no: int = 0, patch_id: str = ""
    ) -> dict[str, Any]:
        """Record the terminal state once; the first final state is never rewritten."""
        existing = task.get("final")
        if isinstance(existing, dict) and existing.get("outcome"):
            return existing
        final = {
            "outcome": outcome,
            "reason": str(reason or ""),
            "round": int(round_no) + 1,
            "round_limit": MAX_TASK_ROUNDS,
            "patch_id": str(patch_id or ""),
            "recorded_ts": now_ts(),
        }
        task["final"] = final
        return final

    def _stop_task(
        self,
        task: dict[str, Any],
        outcome: str,
        reason: str,
        *,
        round_no: int = 0,
        patch_id: str = "",
        event_key: str = "",
    ) -> dict[str, Any]:
        """Finalize + notify + save in one place so a stop is recorded exactly once."""
        final = self._finalize_task(task, outcome, reason, round_no=round_no, patch_id=patch_id)
        rounds = task.get("rounds") or []
        if rounds and not rounds[-1].get("final_reason"):
            rounds[-1]["final_reason"] = str(reason or "")
            rounds[-1]["updated_ts"] = now_ts()
        if outcome in (OUTCOME_DONE, OUTCOME_FAILED, OUTCOME_NEEDS_APPROVAL):
            self._record_notification(
                task,
                outcome,
                reason,
                event_key=event_key or f"final:{outcome}:{reason}",
                round_no=round_no,
                patch_id=patch_id,
            )
        task["updated_ts"] = now_ts()
        self.tasks.save(task["task_id"], task)
        return final

    def _fail_task_preview(self, patch: dict[str, Any], reason: str) -> None:
        """A previewed patch died (stale drift): stop the task honestly, recorded once."""
        task_id = str(patch.get("task_id") or "")
        if not task_id:
            return
        try:
            task = self.tasks.load(task_id)
        except (KeyError, ValueError):
            return
        if task.get("final"):
            return
        rounds = task.get("rounds") or []
        patch_id = str(patch.get("patch_id") or "")
        for record in reversed(rounds):
            if str(record.get("patch_id") or "") == patch_id:
                record["status"] = "stale"
                record["stale_reason"] = str(reason or "")
                record["updated_ts"] = now_ts()
                break
        task["status"] = "stale"
        task.setdefault("events", []).append(
            {"stage": f"apply_{patch.get('kind')}", "status": "blocked", "reason": str(reason or "")[:120]}
        )
        round_no = max(len(rounds) - 1, 0)
        self._finalize_task(
            task,
            OUTCOME_FAILED,
            f"stale_preview:{str(reason or 'stale')[:100]}",
            round_no=round_no,
            patch_id=patch_id,
        )
        self._record_notification(
            task,
            OUTCOME_FAILED,
            "stale_preview",
            event_key=f"final:failed:stale:{patch_id}",
            round_no=round_no,
            patch_id=patch_id,
        )
        task["updated_ts"] = now_ts()
        self.tasks.save(task["task_id"], task)

    @staticmethod
    def _mark_round_applied(task: dict[str, Any], patch: dict[str, Any]) -> None:
        patch_id = str(patch.get("patch_id") or "")
        for record in reversed(list(task.get("rounds") or [])):
            if str(record.get("patch_id") or "") == patch_id:
                record["status"] = "applied"
                record["applied_ts"] = now_ts()
                record["updated_ts"] = now_ts()
                break

    def _save_generation_failure(
        self, task: dict[str, Any], status: str, reason: str, *, round_no: int = 0
    ) -> None:
        task["status"] = status
        task.setdefault("events", []).append({"stage": "generate", "status": "blocked", "reason": reason})
        self._stop_task(
            task,
            OUTCOME_FAILED,
            str(reason or "generation_failed"),
            round_no=round_no,
            event_key=f"final:failed:generate:{status}:{reason}",
        )

    # -- plan preview before the first generation (gap #5) -------------------

    @staticmethod
    def _goal_line(instruction: str) -> str:
        one = " ".join(str(instruction or "").split())
        if len(one) > 120:
            one = one[:117].rstrip() + "..."
        return one

    @staticmethod
    def _plan_test_label(test_plan: TestPlan) -> str:
        if test_plan.ready and test_plan.command:
            return f"{test_plan.toolchain or 'tests'} — {' '.join(test_plan.command)}"[:180]
        return f"no runnable test command ({test_plan.reason or 'blocked'})"

    def plan_task(self, workspace_id: str, instruction: str, *, max_files: int = 4) -> dict[str, Any]:
        """Short numbered plan preview before any generation (read-only, no model call).

        Cancelling a plan leaves zero tasks, zero patches, zero workspace writes
        and zero tests. Approving only starts generation; it never applies.
        """
        assessment = self._require_for_job(workspace_id)
        text = str(instruction or "").strip()
        if not text:
            raise ValueError("instruction_required")
        if len(text) > MAX_INSTRUCTION_CHARS:
            raise ValueError("instruction_too_long")
        safe_instruction = scrub_text(text, max_chars=MAX_INSTRUCTION_CHARS)
        available, reason, label = self.generation.availability()
        if not available:
            raise GenerationUnavailable(reason)
        index = self.workspace_index(workspace_id)
        relevant = select_relevant_files(
            index,
            safe_instruction,
            lambda rel: self.read_file(workspace_id, rel, max_bytes=512 * 1024),
            max_files=max_files,
        )
        files = [item.relative_path for item in relevant]
        test_plan = discover_test_plan(assessment.workspace_path, assessment.compatibility)
        goal = self._goal_line(safe_instruction)
        test_label = self._plan_test_label(test_plan)
        steps = [
            "Read the project index and the listed files (read-only).",
            "Propose a narrow diff. Nothing is written yet.",
            "You review each hunk and approve what to apply — every round needs your approval.",
            f"Run the project tests in the isolated runner ({test_label}).",
            f"If tests fail: at most {MAX_FIX_ROUNDS} more fix round(s) — "
            f"{MAX_TASK_ROUNDS} rounds total, {MAX_TASK_MODEL_CALLS} model calls max.",
        ]
        plan_id = new_hex_id()
        lines = [
            "Plan",
            f"Goal: {goal}",
            "Files likely touched: " + (", ".join(files) if files else "(none selected from the index)"),
            "Steps:",
            *[f"  {i}. {step}" for i, step in enumerate(steps, start=1)],
            f"Test that will run: {test_label}",
            "Approve starts generation only — it does not apply anything.",
        ]
        plan = {
            "plan_id": plan_id,
            "workspace_id": workspace_id,
            "instruction": safe_instruction,
            "goal": goal,
            "files": files,
            "steps": steps,
            "test": {
                "toolchain": test_plan.toolchain,
                "command": list(test_plan.command),
                "ready": bool(test_plan.ready),
                "reason": test_plan.reason,
                "label": test_label,
            },
            "round_limit": MAX_TASK_ROUNDS,
            "fix_limit": MAX_FIX_ROUNDS,
            "model_call_limit": MAX_TASK_MODEL_CALLS,
            "model_label": label,
            "text": "\n".join(lines),
            "state": "pending",
            "created_ts": now_ts(),
            "approved_ts": 0.0,
            "cancelled_ts": 0.0,
        }
        self.plans.save(plan_id, plan)
        return plan

    def approve_plan(self, workspace_id: str, plan_id: str, *, user_confirmed: bool = False) -> dict[str, Any]:
        """Approve a plan preview: starts the first generation only (never applies)."""
        if not user_confirmed:
            raise PermissionError("explicit_plan_approval_required")
        self._require_for_job(workspace_id)
        try:
            plan = self.plans.load(str(plan_id or ""))
        except (KeyError, ValueError) as exc:
            raise KeyError("unknown_plan") from exc
        if plan.get("workspace_id") != workspace_id:
            raise PermissionError("plan_workspace_mismatch")
        state = str(plan.get("state") or "")
        if state == "approved":
            raise RuntimeError("plan_already_approved")
        if state == "cancelled":
            raise RuntimeError("plan_cancelled")
        if state != "pending":
            raise RuntimeError("plan_not_pending")
        plan["state"] = "approved"
        plan["approved_ts"] = now_ts()
        self.plans.save(str(plan_id), plan)
        reply = self.generate_patch(
            workspace_id, str(plan.get("instruction") or ""), plan_id=str(plan_id)
        )
        return {**reply, "plan_id": str(plan_id), "plan_state": "approved"}

    def cancel_plan(self, workspace_id: str, plan_id: str) -> dict[str, Any]:
        """Cancel a plan preview: zero generation, zero writes, zero tests."""
        self._require_for_job(workspace_id)
        try:
            plan = self.plans.load(str(plan_id or ""))
        except (KeyError, ValueError) as exc:
            raise KeyError("unknown_plan") from exc
        if plan.get("workspace_id") != workspace_id:
            raise PermissionError("plan_workspace_mismatch")
        state = str(plan.get("state") or "")
        if state == "approved":
            raise RuntimeError("plan_already_approved")
        if state != "cancelled":
            plan["state"] = "cancelled"
            plan["cancelled_ts"] = now_ts()
            self.plans.save(str(plan_id), plan)
        return {
            "plan_id": str(plan_id),
            "workspace_id": workspace_id,
            "state": "cancelled",
            "generated": False,
            "written": False,
            "tests_run": False,
        }

    # -- generation (round 1 + bounded fix rounds) ----------------------------

    def generate_patch(
        self, workspace_id: str, instruction: str, *, max_files: int = 4, plan_id: str = ""
    ) -> dict[str, Any]:
        """Plan, read index-selected files, generate a narrow patch and return its diff."""
        self._require_for_job(workspace_id)
        text = str(instruction or "").strip()
        if not text:
            raise ValueError("instruction_required")
        if len(text) > MAX_INSTRUCTION_CHARS:
            raise ValueError("instruction_too_long")
        safe_instruction = scrub_text(text, max_chars=MAX_INSTRUCTION_CHARS)
        approved_plan: dict[str, Any] | None = None
        if plan_id:
            try:
                approved_plan = self.plans.load(str(plan_id))
            except (KeyError, ValueError):
                approved_plan = None
            if (
                approved_plan is None
                or approved_plan.get("workspace_id") != workspace_id
                or approved_plan.get("state") != "approved"
            ):
                raise RuntimeError("plan_not_approved")
        available, reason, _label = self.generation.availability()
        if not available:
            raise GenerationUnavailable(reason)
        self._mark_interrupted(workspace_id)
        task = {
            "task_id": new_hex_id(),
            "workspace_id": workspace_id,
            "instruction": safe_instruction,
            "status": "generating",
            "fix_rounds": 0,
            "round_limit": MAX_TASK_ROUNDS,
            "rounds": [],
            "current_round": 0,
            "final": None,
            "notification_ids": [],
            "patch_ids": [],
            "test_job_ids": [],
            "last_test": None,
            "events": [],
            "metrics": {"generation_latency_ms": [], "test_durations_seconds": []},
            "created_ts": now_ts(),
            "updated_ts": now_ts(),
        }
        if approved_plan is not None:
            task["plan"] = self._public_plan(approved_plan)
        # Persist the checkpoint before any model call: an app kill mid-generation
        # leaves a visible interrupted task and never a half-written patch.
        self.tasks.save(task["task_id"], task)
        try:
            index = self.workspace_index(workspace_id)
            outcome = self._generate_proposal(
                workspace_id, safe_instruction, max_files=max_files, round_no=0, index=index
            )
        except GenerationUnavailable as exc:
            self._save_generation_failure(task, "generation_unavailable", exc.code)
            raise
        except GenerationFailed as exc:
            self._save_generation_failure(task, "no_patch_proposed", exc.code)
            raise
        return self._finish_generation(task, outcome, round_no=0, kind="initial")

    def generate_fix(self, workspace_id: str, task_id: str = "") -> dict[str, Any]:
        """One bounded fix round (up to MAX_TASK_ROUNDS total) from the real redacted failure output."""
        self._require_for_job(workspace_id)
        task = self._resolve_task(workspace_id, task_id)
        if task.get("final"):
            raise GenerationFailed("task_already_final")
        last_test = task.get("last_test") or {}
        if last_test.get("status") not in ("failed", "timed_out"):
            raise GenerationFailed("no_failing_test_to_fix")
        for pid in reversed(task.get("patch_ids") or []):
            try:
                existing = self.patches.load(str(pid))
            except (KeyError, ValueError):
                continue
            if existing.get("kind") == "fix" and existing.get("status") == "previewed":
                raise GenerationFailed("fix_patch_already_pending")
        rounds = list(task.get("rounds") or [])
        if not rounds or str(rounds[-1].get("status") or "") != "tested_failed":
            # The latest proposal is still waiting for approval, or the latest
            # applied round has not been tested: never fix from a stale failure.
            raise GenerationFailed("no_failing_test_to_fix")
        next_round_no = int(task.get("fix_rounds") or 0) + 1
        last_round_no = int(rounds[-1].get("round_no") or max(len(rounds) - 1, 0))
        if next_round_no > MAX_FIX_ROUNDS or len(rounds) >= MAX_TASK_ROUNDS:
            self._stop_task(
                task, OUTCOME_FAILED, "round_budget_exhausted", round_no=last_round_no,
                patch_id=str(rounds[-1].get("patch_id") or ""),
            )
            raise GenerationFailed("fix_round_limit_reached")
        if self._task_model_calls(task) >= MAX_TASK_MODEL_CALLS:
            self._stop_task(
                task, OUTCOME_FAILED, "model_call_budget_exhausted", round_no=last_round_no,
                patch_id=str(rounds[-1].get("patch_id") or ""),
            )
            raise GenerationFailed("task_model_call_budget_exhausted")
        failure_context = diagnostic_failure_context(
            str(last_test.get("stdout_log") or ""), str(last_test.get("stderr_log") or ""),
            max_chars=4000,
        )
        available, reason, _label = self.generation.availability()
        if not available:
            self._save_generation_failure(
                task, "fix_generation_unavailable", reason, round_no=next_round_no
            )
            raise GenerationUnavailable(reason)
        task["fix_rounds"] = next_round_no
        task["status"] = "fix_generating"
        task["updated_ts"] = now_ts()
        self.tasks.save(task["task_id"], task)
        try:
            index = self.workspace_index(workspace_id)
            outcome = self._generate_proposal(
                workspace_id,
                str(task.get("instruction") or ""),
                max_files=4,
                failure_context=failure_context,
                round_no=next_round_no,
                index=index,
            )
        except GenerationUnavailable as exc:
            self._save_generation_failure(
                task, "fix_generation_unavailable", exc.code, round_no=next_round_no
            )
            raise
        except GenerationFailed as exc:
            self._save_generation_failure(task, "fix_failed", exc.code, round_no=next_round_no)
            raise
        return self._finish_generation(task, outcome, round_no=next_round_no, kind="fix")

    # -- resume + notification delivery state ---------------------------------

    @staticmethod
    def _public_rounds(task: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for record in task.get("rounds") or []:
            if not isinstance(record, dict):
                continue
            out.append(
                {
                    "round": int(record.get("round") or 0),
                    "kind": str(record.get("kind") or ""),
                    "status": str(record.get("status") or ""),
                    "patch_id": str(record.get("patch_id") or ""),
                    "model_calls": int(record.get("model_calls") or 0),
                    "error_summary": str(record.get("error_summary") or ""),
                    "test_status": str(record.get("test_status") or ""),
                    "final_reason": str(record.get("final_reason") or ""),
                }
            )
        return out

    @staticmethod
    def _public_plan(plan: Any) -> dict[str, Any] | None:
        if not isinstance(plan, dict) or not plan:
            return None
        return {
            "plan_id": str(plan.get("plan_id") or ""),
            "goal": str(plan.get("goal") or ""),
            "files": list(plan.get("files") or []),
            "steps": list(plan.get("steps") or []),
            "test": dict(plan.get("test") or {}),
            "state": str(plan.get("state") or ""),
        }

    def _resume_state(self, task: dict[str, Any], workspace_id: str = "") -> dict[str, Any]:
        rounds = list(task.get("rounds") or [])
        base: dict[str, Any] = {
            "workspace_id": str(task.get("workspace_id") or workspace_id),
            "task_id": str(task.get("task_id") or ""),
            "status": str(task.get("status") or ""),
            "round": int(task.get("current_round") or 0) or len(rounds),
            "round_limit": MAX_TASK_ROUNDS,
            "fix_rounds": int(task.get("fix_rounds") or 0),
            "fix_limit": MAX_FIX_ROUNDS,
            "model_calls": self._task_model_calls(task),
            "model_call_limit": MAX_TASK_MODEL_CALLS,
            "test_attempts": int(((task.get("metrics") or {}).get("test_attempts")) or 0),
            "final": task.get("final"),
            "plan": self._public_plan(task.get("plan")),
            "test_summary": task.get("last_test_summary") or None,
            "rounds": self._public_rounds(task),
        }
        final = task.get("final")
        if isinstance(final, dict) and final.get("outcome"):
            return {
                **base, "state": "final", "next_action": "none",
                "reason": str(final.get("reason") or ""), "patch_id": "",
            }
        status = str(task.get("status") or "")
        if status in ("interrupted", "generating", "fix_generating", "planning"):
            return {
                **base, "state": "interrupted", "next_action": "generate",
                "reason": "interrupted_before_proposal", "patch_id": "",
            }
        if not rounds:
            return {
                **base, "state": status or "no_round", "next_action": "none",
                "reason": "no_round_recorded", "patch_id": "",
            }
        last = rounds[-1] if isinstance(rounds[-1], dict) else {}
        patch_id = str(last.get("patch_id") or "")
        try:
            patch = self.patches.load(patch_id) if patch_id else None
        except (KeyError, ValueError):
            patch = None
        patch_status = str((patch or {}).get("status") or "")
        last_status = str(last.get("status") or "")
        if patch_status == "previewed":
            return {
                **base, "state": "awaiting_approval", "next_action": "await_hunk_approval",
                "reason": "patch_previewed", "patch_id": patch_id,
            }
        if patch_status == "stale":
            return {
                **base, "state": "stale", "next_action": "none",
                "reason": str(last.get("stale_reason") or "stale"), "patch_id": patch_id,
            }
        if patch_status == "rejected":
            return {
                **base, "state": "rejected", "next_action": "none",
                "reason": "patch_rejected", "patch_id": patch_id,
            }
        if patch_status == "applied_unverified":
            return {
                **base, "state": "unverified", "next_action": "none",
                "reason": "postcondition_verification_failed", "patch_id": patch_id,
            }
        if last_status == "tested_failed" and patch_status == "applied":
            if int(task.get("fix_rounds") or 0) >= MAX_FIX_ROUNDS or len(rounds) >= MAX_TASK_ROUNDS:
                return {
                    **base, "state": "failed", "next_action": "none",
                    "reason": "round_budget_exhausted", "patch_id": patch_id,
                }
            if self._task_model_calls(task) >= MAX_TASK_MODEL_CALLS:
                return {
                    **base, "state": "failed", "next_action": "none",
                    "reason": "model_call_budget_exhausted", "patch_id": patch_id,
                }
            return {
                **base, "state": "ready_for_fix", "next_action": "fix",
                "reason": "failing_test_recorded", "patch_id": patch_id,
            }
        if patch_status == "applied":
            if last_status == "tested_passed":
                return {
                    **base, "state": "final", "next_action": "none",
                    "reason": "tests_passed", "patch_id": patch_id,
                }
            return {
                **base, "state": "awaiting_tests", "next_action": "run_tests",
                "reason": "patch_applied_untested", "patch_id": patch_id,
            }
        return {
            **base, "state": status or "unknown", "next_action": "none",
            "reason": "no_resume_action", "patch_id": patch_id,
        }

    def resume_task(self, workspace_id: str, task_id: str = "") -> dict[str, Any]:
        """Checkpoint-derived resume point: which round and which next action; never replays one."""
        self._require_for_job(workspace_id)
        self._mark_interrupted(workspace_id)
        task = self._resolve_task(workspace_id, task_id)
        return self._resume_state(task, workspace_id)

    def workspace_card(self, workspace_id: str) -> PocketInspectionCard:
        """Recovered inspection card for an on-disk workspace (tap-to-result after an app kill)."""
        assessment = self._require_for_job(workspace_id)
        return self._to_card(assessment)

    def _notice_still_current(self, record: dict[str, Any]) -> bool:
        """A queued preview notice is only valid while its patch still awaits approval."""
        reason = str(record.get("reason") or "")
        patch_id = str(record.get("patch_id") or "")
        if reason == "awaiting_hunk_approval" and patch_id:
            try:
                patch = self.patches.load(patch_id)
            except (KeyError, ValueError):
                return False
            return patch.get("status") == "previewed"
        return True

    def _supersede_notice(self, record: dict[str, Any]) -> None:
        nid = str(record.get("notification_id") or "")
        if not nid:
            return
        record["status"] = "delivered"
        record["delivered_ts"] = now_ts()
        record["delivered_via"] = "superseded"
        self.notifications.save(nid, record)

    def pending_notifications(self, workspace_id: str = "") -> list[dict[str, Any]]:
        """Undelivered completion notifications, oldest first (delivered ones never return)."""
        items: list[dict[str, Any]] = []
        for record in self.notifications.all_items():
            if record.get("status") != "pending":
                continue
            if workspace_id and record.get("workspace_id") != workspace_id:
                continue
            if not self._notice_still_current(record):
                # The preview was applied or died through another path since it
                # was queued: never post a notice for a state that already moved on.
                self._supersede_notice(record)
                continue
            items.append(public_notification(record))
        items.sort(key=lambda r: float(r.get("created_ts") or 0.0))
        return items

    _NOTIFICATION_VIA = frozenset({"posted", "foreground_result", "permission_denied", "disabled"})

    def mark_notification_delivered(self, notification_id: str, *, via: str = "posted") -> dict[str, Any]:
        """Mark one notification handled (posted or honestly suppressed). Idempotent."""
        if via not in self._NOTIFICATION_VIA:
            raise ValueError("invalid_notification_delivery")
        try:
            record = self.notifications.load(str(notification_id or ""))
        except (KeyError, ValueError) as exc:
            raise KeyError("unknown_notification") from exc
        already = record.get("status") == "delivered"
        if not already:
            record["status"] = "delivered"
            record["delivered_ts"] = now_ts()
            record["delivered_via"] = via
            self.notifications.save(str(notification_id), record)
        return {**public_notification(record), "already_delivered": already}

    @staticmethod
    def _patch_files(patch: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize a patch record to its file list (older patches are single-file)."""
        files = patch.get("files")
        if isinstance(files, list) and files:
            return [f for f in files if isinstance(f, dict) and f.get("relative_path")]
        return [
            {
                "relative_path": str(patch.get("relative_path") or ""),
                "replacement": str(patch.get("replacement") or ""),
                "old_sha256": str(patch.get("old_sha256") or ""),
                "new_sha256": str(patch.get("new_sha256") or ""),
                "diff": str(patch.get("diff") or ""),
                "explanation": str(patch.get("explanation") or ""),
                "hunks": [],
                "hunk_digest": "",
            }
        ]

    def _mark_stale(self, patch_id: str, patch: dict[str, Any]) -> None:
        patch["status"] = "stale"
        self.patches.save(str(patch_id), patch)

    def _stale_preview(
        self, patch_id: str, patch: dict[str, Any], reason: str, *, files: list[str] | None = None
    ) -> None:
        """Mark a preview stale and stop its task honestly (final + notice, once)."""
        patch["stale_reason"] = reason
        conflict = [str(f) for f in (files or []) if f][:MAX_PROPOSED_FILES]
        if conflict:
            patch["stale_files"] = conflict
        self._mark_stale(str(patch_id), patch)
        self._fail_task_preview(patch, reason)

    def propose_file_operations(self, workspace_id: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
        """Preview writes, creates and renames as one approval-bound file set.

        A rename is represented by a source deletion and destination creation.
        Approval uses the same patch path as generated edits.
        """
        self._require(workspace_id)
        if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_PROPOSED_FILES:
            raise ValueError("invalid_edit_set")
        files: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(rel: str, op: str, replacement: str = "") -> None:
            if rel in seen or len(files) >= MAX_PROPOSED_FILES:
                raise ValueError("duplicate_or_excessive_edit_path")
            _, path = self._file_path(workspace_id, rel)
            exists = path.exists()
            if (op == "create" and exists) or (op in ("edit", "delete") and not exists):
                raise RuntimeError("edit_conflict_file_changed_since_preview")
            seen.add(rel)
            old, old_sha = self.read_file(workspace_id, rel) if exists else ("", "")
            if op == "delete":
                new_sha = ""
                diff = build_unified_diff(old, "", rel).replace(f"+++ b/{rel}\n", "+++ /dev/null\n", 1)
                diff = diff or f"Delete empty file {rel}\n"
            else:
                _, new_sha, diff = self.preview_edit(workspace_id, rel, replacement, allow_create=op == "create")
            hunks = []
            error = "whole_file_operation" if op != "edit" else ""
            digest = ""
            try:
                parsed = parse_hunks(diff)
                hunks, digest = public_hunks(parsed), hunk_digest(parsed)
            except HunkParseError as exc:
                if not error:
                    error = exc.code
            hunks = [{**card, "text": scrub_text(card["text"], max_chars=32 * 1024)} for card in hunks]
            files.append({"relative_path": rel, "operation": "delete" if op == "delete" else "write",
                          "replacement": replacement, "old_sha256": old_sha, "new_sha256": new_sha,
                          "diff": scrub_text(diff, max_chars=128 * 1024), "explanation": op, "hunks": hunks,
                          "hunk_digest": digest, "hunk_error": error})

        for operation in operations:
            if not isinstance(operation, dict):
                raise ValueError("invalid_file_operation")
            op, rel = operation.get("operation"), operation.get("relative_path")
            if not isinstance(rel, str):
                raise ValueError("invalid_file_operation")
            if op == "rename":
                dest = operation.get("destination")
                if not isinstance(dest, str) or dest == rel:
                    raise ValueError("invalid_rename")
                content, _ = self.read_file(workspace_id, rel)
                add(rel, "delete")
                add(dest, "create", content)
            elif op in ("edit", "create"):
                content = operation.get("replacement")
                if not isinstance(content, str):
                    raise ValueError("invalid_file_operation")
                add(rel, op, content)
            else:
                raise ValueError("invalid_file_operation")
        binding = self._git_binding(workspace_id)
        patch_id = new_hex_id()
        patch = {"patch_id": patch_id, "workspace_id": workspace_id, "task_id": "",
                 "status": "previewed", "kind": "direct", "files": files,
                 "relative_path": files[0]["relative_path"], "replacement": files[0]["replacement"],
                 "old_sha256": files[0]["old_sha256"], "new_sha256": files[0]["new_sha256"],
                 "diff": "".join(f["diff"] for f in files)[:128 * 1024],
                 "diff_sha256": self._diff_digest(files), "created_ts": now_ts(),
                 "is_git": binding["is_git"], "base_branch": binding["branch"], "base_head": binding["head"]}
        self.patches.save(patch_id, patch)
        return {"status": "previewed", "patch_id": patch_id, "files": [
            {k: v for k, v in f.items() if k != "replacement"} for f in files
        ], "diff_sha256": patch["diff_sha256"]}

    def approve_patch(
        self,
        workspace_id: str,
        patch_id: str,
        *,
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Apply a previewed multi-file patch only after explicit approval.

        Approval is bound to the exact reviewed file set (old/new sha256 +
        diff digest) and to the branch/HEAD the diff was previewed on.  Any
        drift makes the preview stale and nothing is written.  Apply is atomic
        across all files, then reindexed and verified before success is claimed.
        """
        if not user_confirmed:
            raise PermissionError("explicit_patch_approval_required")
        self._require(workspace_id)
        try:
            patch = self.patches.load(str(patch_id))
        except (KeyError, ValueError) as exc:
            raise KeyError("unknown_patch") from exc
        if patch.get("workspace_id") != workspace_id:
            raise PermissionError("patch_workspace_mismatch")
        if patch.get("status") != "previewed":
            raise RuntimeError("patch_not_awaiting_approval")
        files = self._patch_files(patch)
        if not files:
            self._mark_stale(patch_id, patch)
            raise RuntimeError("patch_has_no_files")
        # Stale check 1: branch/HEAD binding recorded at preview time.
        binding = self._git_binding(workspace_id)
        previewed_is_git = bool(patch.get("is_git")) if "is_git" in patch else None
        if previewed_is_git is not None:
            base_branch = str(patch.get("base_branch") or "")
            base_head = str(patch.get("base_head") or "")
            if previewed_is_git != bool(binding["is_git"]) or (
                binding["is_git"]
                and (base_branch != binding["branch"] or base_head != binding["head"])
            ):
                self._stale_preview(patch_id, patch, "edit_conflict_branch_or_head_changed_since_preview")
                raise RuntimeError("edit_conflict_branch_or_head_changed_since_preview")
        # Stale check 2: the exact reviewed file set and diffs are unchanged.
        expected_edits: list[dict[str, str]] = []
        for f in files:
            rel = str(f.get("relative_path") or "")
            replacement = str(f.get("replacement") or "")
            operation = str(f.get("operation") or "write")
            try:
                if operation == "delete":
                    _, old_sha = self.read_file(workspace_id, rel)
                    new_sha = ""
                elif operation == "write":
                    old_sha, new_sha, _diff = self.preview_edit(
                        workspace_id, rel, replacement, allow_create=f.get("old_sha256") == ""
                    )
                else:
                    raise ValueError("invalid_edit_operation")
            except (OSError, ValueError, KeyError):
                self._stale_preview(
                    patch_id, patch, "edit_conflict_file_changed_since_preview", files=[rel]
                )
                raise RuntimeError(f"edit_conflict_file_changed_since_preview:{rel}")
            if old_sha != f.get("old_sha256") or new_sha != f.get("new_sha256"):
                self._stale_preview(
                    patch_id, patch, "edit_conflict_file_changed_since_preview", files=[rel]
                )
                raise RuntimeError(f"edit_conflict_file_changed_since_preview:{rel}")
            expected_edits.append(
                {"relative_path": rel, "replacement": replacement, "expected_sha256": old_sha,
                 "operation": operation}
            )
        if "diff_sha256" in patch and self._diff_digest(files) != patch.get("diff_sha256"):
            self._stale_preview(
                patch_id,
                patch,
                "edit_conflict_diff_changed_since_preview",
                files=[str(f.get("relative_path") or "") for f in files],
            )
            raise RuntimeError("edit_conflict_diff_changed_since_preview")
        undo_context: dict[str, Any] = {
            "source": "patch",
            "patch_id": str(patch_id),
            "task_id": str(patch.get("task_id") or ""),
            "task_label": "",
        }
        try:
            preview_task = self.tasks.load(str(patch.get("task_id") or ""))
        except (KeyError, ValueError):
            preview_task = None
        if preview_task is not None:
            label = str(preview_task.get("instruction") or "").strip()[:160]
            if label:
                undo_context["task_label"] = f"{label} ({patch.get('kind') or 'patch'} patch)"
        if not undo_context["task_label"]:
            undo_context["task_label"] = f"{len(files)}-file patch {patch_id}"
        patch["files"] = files
        try:
            digests = self.apply_edits(
                workspace_id, expected_edits, user_confirmed=True, context=undo_context
            )
        except RuntimeError as exc:
            if "edit_conflict" in str(exc):
                reason, _, conflict_path = str(exc).partition(":")
                self._stale_preview(
                    patch_id, patch, reason, files=[conflict_path] if conflict_path else None
                )
            raise
        assessment = self._require(workspace_id)
        index = self.indexes.load(workspace_id) or {}
        per_file: list[dict[str, Any]] = []
        for f, digest in zip(files, digests):
            rel = str(f["relative_path"])
            if f.get("operation") == "delete":
                _, path = self._file_path(workspace_id, rel)
                absent = not path.exists()
                per_file.append({"relative_path": rel, "digest_matches": digest == "",
                                 "content_sha_matches": absent, "index_rebuilt": absent,
                                 "index_has_path": rel not in (index.get("paths") or [])})
                continue
            content, sha = self.read_file(workspace_id, rel)
            try:
                mtime_ns = (assessment.workspace_path / rel).stat().st_mtime_ns
            except OSError:
                mtime_ns = -1
            entry = (index.get("files") or {}).get(rel) or {}
            per_file.append(
                {
                    "relative_path": rel,
                    "digest_matches": digest == f["new_sha256"],
                    "content_sha_matches": sha == f["new_sha256"] and content == f["replacement"],
                    "index_rebuilt": bool(entry) and int(entry.get("mtime_ns") or -1) == mtime_ns,
                    "index_has_path": rel in (index.get("paths") or []),
                }
            )
        post = {
            "digest_matches": all(p["digest_matches"] for p in per_file),
            "content_sha_matches": all(p["content_sha_matches"] for p in per_file),
            "index_rebuilt": all(p["index_rebuilt"] for p in per_file),
            "index_has_path": all(p["index_has_path"] for p in per_file),
            "index_file_count": int(index.get("file_count") or 0),
            "file_count": len(per_file),
            "files": per_file,
        }
        verified = bool(
            post["digest_matches"]
            and post["content_sha_matches"]
            and post["index_rebuilt"]
            and post["index_has_path"]
        )
        patch["postcondition"] = post
        patch["undo_id"] = str(undo_context.get("undo_id") or "")
        if not verified:
            patch["status"] = "applied_unverified"
            self.patches.save(str(patch_id), patch)
            raise RuntimeError("postcondition_verification_failed")
        patch["status"] = "applied"
        patch["applied_ts"] = now_ts()
        self.patches.save(str(patch_id), patch)
        task: dict[str, Any] | None = None
        try:
            task = self.tasks.load(str(patch.get("task_id") or ""))
        except (KeyError, ValueError):
            task = None
        task_id = str(patch.get("task_id") or "")
        if task is not None:
            task.setdefault("events", []).append(
                {
                    "stage": f"apply_{patch.get('kind')}",
                    "status": "verified",
                    "files": len(files),
                }
            )
            # apply_edits resets run approval by design: modified code needs a
            # fresh explicit approval before the test runner may execute it.
            task["status"] = "fix_applied" if patch.get("kind") == "fix" else "applied"
            self._mark_round_applied(task, patch)
            self._settle_task_notices(task)
            task["updated_ts"] = now_ts()
            self.tasks.save(task["task_id"], task)
        first = files[0]
        return {
            "status": "applied",
            "patch_id": str(patch_id),
            "task_id": task_id,
            "relative_path": str(first["relative_path"]),
            "new_sha256": str(first["new_sha256"]),
            "files": [
                {
                    "relative_path": str(f["relative_path"]),
                    "new_sha256": str(f["new_sha256"]),
                }
                for f in files
            ],
            "file_count": len(files),
            "undo_id": patch["undo_id"],
            "verified": verified,
            "postcondition": post,
            "kind": str(patch.get("kind") or ""),
            "undo_id": str(undo_context.get("undo_id") or ""),
            "test": None,
        }

    def reject_patch(self, workspace_id: str, patch_id: str) -> dict[str, Any]:
        """Explicit rejection through the approval gate: nothing is applied."""
        self._require(workspace_id)
        try:
            patch = self.patches.load(str(patch_id))
        except (KeyError, ValueError) as exc:
            raise KeyError("unknown_patch") from exc
        if patch.get("workspace_id") != workspace_id:
            raise PermissionError("patch_workspace_mismatch")
        if patch.get("status") != "previewed":
            raise RuntimeError("patch_not_awaiting_approval")
        patch["status"] = "rejected"
        patch["rejected_ts"] = now_ts()
        self.patches.save(str(patch_id), patch)
        task_id = str(patch.get("task_id") or "")
        if task_id:
            try:
                task = self.tasks.load(task_id)
            except (KeyError, ValueError):
                task = None
            if task is not None:
                task.setdefault("events", []).append(
                    {"stage": f"reject_{patch.get('kind')}", "status": "rejected"}
                )
                if str(task.get("latest_patch_id") or "") == str(patch_id):
                    task["status"] = "patch_rejected"
                rounds = task.get("rounds") or []
                for record in reversed(rounds):
                    if isinstance(record, dict) and str(record.get("patch_id") or "") == str(patch_id):
                        record["status"] = "rejected"
                        record["updated_ts"] = now_ts()
                        break
                # A user rejection is a deliberate stop, not background completion:
                # the terminal state is recorded once and no notification is queued.
                if task.get("final") is None:
                    self._finalize_task(
                        task, "stopped", "patch_rejected",
                        round_no=max(len(rounds) - 1, 0), patch_id=str(patch_id),
                    )
                self._settle_task_notices(task)
                task["updated_ts"] = now_ts()
                self.tasks.save(task["task_id"], task)
        return {
            "status": "rejected",
            "patch_id": str(patch_id),
            "task_id": task_id,
            "relative_path": str(patch.get("relative_path") or ""),
            "file_count": len(self._patch_files(patch)),
        }

    # -- hunk-level review + selective apply (gap #2) ------------------------

    @staticmethod
    def _hunk_id(file_index: int, hunk_index: int) -> str:
        return f"{file_index}:{hunk_index}"

    def _load_patch_for_workspace(self, workspace_id: str, patch_id: str) -> dict[str, Any]:
        self._require_for_job(workspace_id)
        try:
            patch = self.patches.load(str(patch_id or ""))
        except (KeyError, ValueError) as exc:
            raise KeyError("unknown_patch") from exc
        if patch.get("workspace_id") != workspace_id:
            raise PermissionError("patch_workspace_mismatch")
        return patch

    def _authoritative_hunks(self, workspace_id: str, file_entry: dict[str, Any]) -> list[Hunk]:
        """Recompute hunks from the exact current base + stored replacement."""
        rel = str(file_entry.get("relative_path") or "")
        base_text, _base_sha = self.read_file(workspace_id, rel)
        replacement = str(file_entry.get("replacement") or "")
        return parse_hunks(build_unified_diff(base_text, replacement, rel))

    @staticmethod
    def _stored_hunk_cards(raw_cards: Any) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        if not isinstance(raw_cards, list):
            return cards
        for pos, card in enumerate(raw_cards):
            if not isinstance(card, dict):
                continue
            cards.append(
                {
                    "id": "",
                    "file_index": 0,
                    "index": int(card.get("index", pos)),
                    "header": str(card.get("header") or ""),
                    "old_start": int(card.get("old_start") or 0),
                    "old_count": int(card.get("old_count") or 0),
                    "new_start": int(card.get("new_start") or 0),
                    "new_count": int(card.get("new_count") or 0),
                    "added": int(card.get("added") or 0),
                    "removed": int(card.get("removed") or 0),
                    "hunk_sha256": str(card.get("hunk_sha256") or ""),
                    "text": str(card.get("text") or ""),
                }
            )
        return cards

    def _hunk_digest_from_cards(
        self,
        patch: dict[str, Any],
        files: list[dict[str, Any]],
        selection: dict[str, Any],
    ) -> str:
        accepted: list[str] = []
        for file_index, entry in enumerate(files):
            rel = str(entry.get("relative_path") or "")
            for card in self._stored_hunk_cards(entry.get("hunks")):
                hid = self._hunk_id(file_index, card["index"])
                if str(selection.get(hid) or "pending") == "accepted":
                    accepted.append(
                        f"{rel}:{card['index']}:{card['header']}:{card['hunk_sha256']}"
                    )
        return approval_digest_from_accepted(
            patch_id=str(patch.get("patch_id") or ""),
            workspace_id=str(patch.get("workspace_id") or ""),
            diff_sha256=str(patch.get("diff_sha256") or ""),
            is_git=bool(patch.get("is_git")),
            base_branch=str(patch.get("base_branch") or ""),
            base_head=str(patch.get("base_head") or ""),
            files=files,
            accepted=accepted,
        )

    def hunk_review_state(self, workspace_id: str, patch_id: str) -> dict[str, Any]:
        """Hunk cards + per-hunk selection state + the approval digest.

        Selections live in the patch checkpoint record, so they survive an
        app kill.  Reading state never writes to the workspace.
        """
        patch = self._load_patch_for_workspace(workspace_id, patch_id)
        files = self._patch_files(patch)
        raw_selection = patch.get("hunk_selection")
        selection: dict[str, Any] = raw_selection if isinstance(raw_selection, dict) else {}
        status = str(patch.get("status") or "")
        patched = False
        public_files: list[dict[str, Any]] = []
        accepted_total = rejected_total = pending_total = 0
        accepted_paths: list[str] = []
        for file_index, entry in enumerate(files):
            rel = str(entry.get("relative_path") or "")
            cards: list[dict[str, Any]] = []
            if not entry.get("hunks") and not entry.get("hunk_error"):
                # Patch records written before hunk review existed: derive the
                # cards from the exact base + stored replacement, then persist.
                try:
                    computed = self._authoritative_hunks(workspace_id, entry)
                except (OSError, ValueError, KeyError, HunkParseError) as exc:
                    code = str(getattr(exc, "code", "") or "") or "hunk_unavailable"
                    entry["hunk_error"] = code[:80]
                    entry["hunks"] = []
                    entry["hunk_digest"] = ""
                    patched = True
                else:
                    entry["hunks"] = [
                        {**card, "text": scrub_text(card["text"], max_chars=32 * 1024)}
                        for card in public_hunks(computed)
                    ]
                    entry["hunk_digest"] = hunk_digest(computed)
                    entry["hunk_error"] = ""
                    patched = True
            file_accepted = 0
            for card in self._stored_hunk_cards(entry.get("hunks")):
                hid = self._hunk_id(file_index, card["index"])
                card["id"] = hid
                card["file_index"] = file_index
                hunk_state = str(selection.get(hid) or "pending")
                if hunk_state not in ("pending", "accepted", "rejected"):
                    hunk_state = "pending"
                card["state"] = hunk_state
                if hunk_state == "accepted":
                    accepted_total += 1
                    file_accepted += 1
                elif hunk_state == "rejected":
                    rejected_total += 1
                else:
                    pending_total += 1
                cards.append(card)
            if file_accepted > 0:
                accepted_paths.append(rel)
            public_files.append(
                {
                    "relative_path": rel,
                    "old_sha256": str(entry.get("old_sha256") or ""),
                    "new_sha256": str(entry.get("new_sha256") or ""),
                    "hunk_error": str(entry.get("hunk_error") or ""),
                    "hunks": cards,
                    "accepted": file_accepted,
                }
            )
        if patched:
            patch["files"] = files
            self.patches.save(str(patch_id), patch)
        digest = ""
        if status == "previewed" and accepted_total > 0:
            digest = self._hunk_digest_from_cards(patch, files, selection)
        return {
            "patch_id": str(patch.get("patch_id") or patch_id),
            "workspace_id": workspace_id,
            "status": status,
            "diff_sha256": str(patch.get("diff_sha256") or ""),
            "is_git": bool(patch.get("is_git")),
            "base_branch": str(patch.get("base_branch") or ""),
            "base_head": str(patch.get("base_head") or ""),
            "file_count": len(public_files),
            "files": public_files,
            "counts": {
                "accepted": accepted_total,
                "rejected": rejected_total,
                "pending": pending_total,
                "hunks": accepted_total + rejected_total + pending_total,
            },
            "accepted_hunk_count": accepted_total,
            "accepted_files": accepted_paths,
            "can_apply": bool(status == "previewed" and accepted_total > 0),
            "approval_digest": digest,
        }

    def _save_hunk_selection(
        self, workspace_id: str, patch_id: str, updates: dict[str, str]
    ) -> dict[str, Any]:
        patch = self._load_patch_for_workspace(workspace_id, patch_id)
        if patch.get("status") != "previewed":
            raise RuntimeError("patch_not_awaiting_approval")
        files = self._patch_files(patch)
        if any(f.get("hunk_error") == "whole_file_operation" for f in files):
            raise RuntimeError("whole_file_operation_requires_file_approval")
        valid_ids = {
            self._hunk_id(file_index, card["index"])
            for file_index, entry in enumerate(files)
            for card in self._stored_hunk_cards(entry.get("hunks"))
        }
        selection = patch.get("hunk_selection")
        if not isinstance(selection, dict):
            selection = {}
        for hunk_id, hunk_state in updates.items():
            if hunk_id not in valid_ids:
                raise ValueError("unknown_hunk")
            if hunk_state not in ("pending", "accepted", "rejected"):
                raise ValueError("invalid_hunk_state")
            selection[hunk_id] = hunk_state
        patch["hunk_selection"] = selection
        patch["hunk_selection_updated_ts"] = now_ts()
        self.patches.save(str(patch_id), patch)
        return self.hunk_review_state(workspace_id, patch_id)

    def set_hunk_selection(
        self, workspace_id: str, patch_id: str, hunk_id: str, state: str
    ) -> dict[str, Any]:
        """Accept / reject / reset one hunk card. Selecting is never applying."""
        return self._save_hunk_selection(workspace_id, patch_id, {str(hunk_id or ""): str(state or "")})

    def set_file_hunk_selection(
        self, workspace_id: str, patch_id: str, relative_path: str, state: str
    ) -> dict[str, Any]:
        """Per-file shortcut: accept all or reject all hunks of one file."""
        patch = self._load_patch_for_workspace(workspace_id, patch_id)
        files = self._patch_files(patch)
        updates: dict[str, str] = {}
        for file_index, entry in enumerate(files):
            if str(entry.get("relative_path") or "") != str(relative_path or ""):
                continue
            for card in self._stored_hunk_cards(entry.get("hunks")):
                updates[self._hunk_id(file_index, card["index"])] = str(state or "")
        if not updates:
            raise ValueError("unknown_hunk_file")
        return self._save_hunk_selection(workspace_id, patch_id, updates)

    def approve_hunks(
        self,
        workspace_id: str,
        patch_id: str,
        *,
        approval_digest: str = "",
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Apply ONLY the accepted hunks after an explicit, bound approval.

        Approval is bound to the exact accepted-hunk set, the diff digest, each
        file's base hash and the branch/HEAD the diff was previewed on.  Any
        drift (base content, hunk structure, selection digest, branch/HEAD)
        marks the patch stale and writes nothing.  Every hunk is validated
        against the exact base before the first write; accepted hunks land via
        the existing atomic apply path (one reindex, per-file postcondition).
        """
        if not user_confirmed:
            raise PermissionError("explicit_hunk_approval_required")
        patch = self._load_patch_for_workspace(workspace_id, patch_id)
        if patch.get("status") != "previewed":
            raise RuntimeError("patch_not_awaiting_approval")
        files = self._patch_files(patch)
        if not files:
            self._mark_stale(str(patch_id), patch)
            raise RuntimeError("patch_has_no_files")
        selection = patch.get("hunk_selection")
        if not isinstance(selection, dict):
            selection = {}

        def fail_stale(reason: str) -> None:
            self._stale_preview(str(patch_id), patch, reason)
            raise RuntimeError(reason)

        # Stale check 1: the exact reviewed file set and diffs are unchanged.
        if "diff_sha256" in patch and self._diff_digest(files) != patch.get("diff_sha256"):
            fail_stale("edit_conflict_diff_changed_since_preview")
        # Stale check 2: branch/HEAD binding recorded at preview time.
        binding = self._git_binding(workspace_id)
        if "is_git" in patch:
            base_branch = str(patch.get("base_branch") or "")
            base_head = str(patch.get("base_head") or "")
            if bool(patch.get("is_git")) != bool(binding["is_git"]) or (
                binding["is_git"]
                and (base_branch != binding["branch"] or base_head != binding["head"])
            ):
                fail_stale("edit_conflict_branch_or_head_changed_since_preview")

        # Validate every file against its exact base and recompute the
        # authoritative hunks; the stored hunk digest must still match.
        hunks_by_path: dict[str, list[Hunk]] = {}
        base_by_path: dict[str, str] = {}
        for entry in files:
            rel = str(entry.get("relative_path") or "")
            replacement = str(entry.get("replacement") or "")
            try:
                base_text, base_sha = self.read_file(workspace_id, rel)
                _old_sha, new_sha, diff = self.preview_edit(workspace_id, rel, replacement)
            except (OSError, ValueError, KeyError):
                fail_stale("edit_conflict_file_changed_since_preview")
            if base_sha != entry.get("old_sha256") or new_sha != entry.get("new_sha256"):
                fail_stale("edit_conflict_file_changed_since_preview")
            try:
                hunks = parse_hunks(diff)
            except HunkParseError as exc:
                fail_stale(f"hunk_parse_failed:{exc.code}")
            stored_digest = str(entry.get("hunk_digest") or "")
            if stored_digest and hunk_digest(hunks) != stored_digest:
                fail_stale("hunk_set_drift")
            hunks_by_path[rel] = hunks
            base_by_path[rel] = base_text

        # Approval tamper check: the digest must match the current selection,
        # exact accepted hunk set, diff digest, base hashes and branch/HEAD.
        current_digest = compute_hunk_approval_digest(
            patch_id=str(patch.get("patch_id") or patch_id),
            workspace_id=workspace_id,
            diff_sha256=str(patch.get("diff_sha256") or ""),
            is_git=bool(patch.get("is_git")),
            base_branch=str(patch.get("base_branch") or ""),
            base_head=str(patch.get("base_head") or ""),
            files=files,
            hunks_by_path=hunks_by_path,
            selection=selection,
        )
        accepted_by_path: dict[str, list[int]] = {}
        for file_index, entry in enumerate(files):
            rel = str(entry.get("relative_path") or "")
            picked = [
                hunk.index
                for hunk in hunks_by_path.get(rel, [])
                if str(selection.get(self._hunk_id(file_index, hunk.index)) or "pending") == "accepted"
            ]
            if picked:
                accepted_by_path[rel] = picked
        if not accepted_by_path:
            raise RuntimeError("no_hunks_accepted")
        if not approval_digest or str(approval_digest) != current_digest:
            fail_stale("approval_digest_mismatch")

        # Build the selective result for each file before the first write.
        expected_edits: list[dict[str, str]] = []
        planned: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for entry in files:
            rel = str(entry.get("relative_path") or "")
            acceptance = accepted_by_path.get(rel)
            if not acceptance:
                skipped.append({"relative_path": rel, "expected_sha256": str(entry.get("old_sha256") or "")})
                continue
            hunks = hunks_by_path.get(rel, [])
            try:
                result_text = apply_hunks(base_by_path[rel], hunks, acceptance)
            except HunkApplyError as exc:
                code = str(getattr(exc, "code", "") or "unclean_apply")
                fail_stale(f"hunk_apply_failed:{rel}:{code}")
            expected_edits.append(
                {
                    "relative_path": rel,
                    "replacement": result_text,
                    "expected_sha256": str(entry.get("old_sha256") or ""),
                }
            )
            planned.append(
                {
                    "relative_path": rel,
                    "replacement": result_text,
                    "new_sha256": hashlib.sha256(result_text.encode("utf-8")).hexdigest(),
                    "accepted_hunks": len(acceptance),
                    "skipped_hunks": len(hunks) - len(acceptance),
                }
            )

        undo_context: dict[str, Any] = {
            "source": "hunks",
            "patch_id": str(patch_id),
            "task_id": str(patch.get("task_id") or ""),
            "task_label": "",
        }
        try:
            preview_task = self.tasks.load(str(patch.get("task_id") or ""))
        except (KeyError, ValueError):
            preview_task = None
        if preview_task is not None:
            label = str(preview_task.get("instruction") or "").strip()[:160]
            if label:
                undo_context["task_label"] = f"{label} ({len(planned)} file hunk apply)"
        if not undo_context["task_label"]:
            undo_context["task_label"] = f"{len(planned)}-file hunk apply {patch_id}"

        try:
            digests = self.apply_edits(
                workspace_id, expected_edits, user_confirmed=True, context=undo_context
            )
        except RuntimeError as exc:
            if "edit_conflict" in str(exc):
                self._mark_stale(str(patch_id), patch)
            raise

        assessment = self._require(workspace_id)
        index = self.indexes.load(workspace_id) or {}
        per_file: list[dict[str, Any]] = []
        for item, digest in zip(planned, digests):
            rel = item["relative_path"]
            content, sha = self.read_file(workspace_id, rel)
            try:
                mtime_ns = (assessment.workspace_path / rel).stat().st_mtime_ns
            except OSError:
                mtime_ns = -1
            index_entry = (index.get("files") or {}).get(rel) or {}
            per_file.append(
                {
                    "relative_path": rel,
                    "applied_hunks": item["accepted_hunks"],
                    "skipped_hunks": item["skipped_hunks"],
                    "digest_matches": digest == item["new_sha256"],
                    "content_sha_matches": sha == item["new_sha256"] and content == item["replacement"],
                    "index_rebuilt": bool(index_entry)
                    and int(index_entry.get("mtime_ns") or -1) == mtime_ns,
                    "index_has_path": rel in (index.get("paths") or []),
                }
            )
        skipped_unchanged = True
        for item in skipped:
            rel = item["relative_path"]
            try:
                _content, sha = self.read_file(workspace_id, rel)
            except (OSError, ValueError, KeyError):
                sha = ""
            if sha != item["expected_sha256"]:
                skipped_unchanged = False
        post = {
            "digest_matches": all(p["digest_matches"] for p in per_file),
            "content_sha_matches": all(p["content_sha_matches"] for p in per_file),
            "index_rebuilt": all(p["index_rebuilt"] for p in per_file),
            "index_has_path": all(p["index_has_path"] for p in per_file),
            "skipped_unchanged": skipped_unchanged,
            "index_file_count": int(index.get("file_count") or 0),
            "file_count": len(per_file),
            "skipped_file_count": len(skipped),
            "accepted_hunk_count": sum(p["applied_hunks"] for p in per_file),
            "skipped_hunk_count": sum(p["skipped_hunks"] for p in per_file),
            "files": per_file,
        }
        verified = bool(
            post["digest_matches"]
            and post["content_sha_matches"]
            and post["index_rebuilt"]
            and post["index_has_path"]
            and post["skipped_unchanged"]
        )
        patch["postcondition"] = post
        patch["applied_hunks"] = [
            {"relative_path": rel, "hunk_index": index_no}
            for rel, indexes in accepted_by_path.items()
            for index_no in indexes
        ]
        patch["undo_id"] = str(undo_context.get("undo_id") or "")
        if not verified:
            patch["status"] = "applied_unverified"
            self.patches.save(str(patch_id), patch)
            raise RuntimeError("postcondition_verification_failed")
        patch["status"] = "applied"
        patch["applied_ts"] = now_ts()
        self.patches.save(str(patch_id), patch)
        task: dict[str, Any] | None = None
        try:
            task = self.tasks.load(str(patch.get("task_id") or ""))
        except (KeyError, ValueError):
            task = None
        task_id = str(patch.get("task_id") or "")
        if task is not None:
            task.setdefault("events", []).append(
                {
                    "stage": f"apply_hunks_{patch.get('kind')}",
                    "status": "verified" if verified else "unverified",
                    "files": len(per_file),
                    "hunks": post["accepted_hunk_count"],
                }
            )
            task["status"] = "fix_applied" if patch.get("kind") == "fix" else "applied"
            self._mark_round_applied(task, patch)
            self._settle_task_notices(task)
            task["updated_ts"] = now_ts()
            self.tasks.save(task["task_id"], task)
        first = planned[0]
        return {
            "status": "applied",
            "patch_id": str(patch_id),
            "task_id": task_id,
            "relative_path": str(first["relative_path"]),
            "new_sha256": str(first["new_sha256"]),
            "files": [
                {
                    "relative_path": item["relative_path"],
                    "new_sha256": item["new_sha256"],
                    "applied_hunks": item["accepted_hunks"],
                    "skipped_hunks": item["skipped_hunks"],
                }
                for item in planned
            ],
            "file_count": len(per_file),
            "applied_hunk_count": post["accepted_hunk_count"],
            "skipped_hunk_count": post["skipped_hunk_count"],
            "skipped_files": [item["relative_path"] for item in skipped],
            "verified": verified,
            "postcondition": post,
            "kind": str(patch.get("kind") or ""),
            "undo_id": str(undo_context.get("undo_id") or ""),
            "test": None,
        }

    # -- one-tap undo (gap #3) ------------------------------------------------

    def undo_history(self, workspace_id: str) -> dict[str, Any]:
        """Applied/undone change history, newest first (content never exposed)."""
        entries = [public_undo_entry(entry) for entry in self.undo.entries(workspace_id)]
        latest = next((e for e in entries if e.get("can_undo")), None)
        return {
            "workspace_id": workspace_id,
            "entries": entries,
            "entry_count": len(entries),
            "latest_undo_id": str((latest or {}).get("undo_id") or ""),
        }

    def _undo_confined_path(self, assessment: ImportAssessment, relative_path: str) -> Path:
        if (
            not isinstance(relative_path, str)
            or not relative_path
            or "\\" in relative_path
            or "\x00" in relative_path
        ):
            raise RuntimeError("undo_blocked_invalid_path")
        parts = relative_path.split("/")
        if any(p in ("", ".", "..") for p in parts) or parts[0] in {".git", ".tmp"}:
            raise RuntimeError("undo_blocked_invalid_path")
        root = assessment.workspace_path.resolve()
        current = root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise RuntimeError(f"undo_blocked_symlink_path_rejected:{relative_path}")
        resolved = current.resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise RuntimeError(f"undo_blocked_workspace_path_escape:{relative_path}")
        return resolved

    def undo_apply(
        self,
        workspace_id: str,
        undo_id: str,
        *,
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Restore the pre-apply snapshot of one applied change.

        The confirmation argument is mandatory in code every time: undo
        restores and removes files, so no rule or prompt can bypass it.  Undo
        runs only when every current file hash equals its post-apply hash and
        the branch/HEAD are unchanged since the apply; any drift blocks the
        whole undo with zero writes.  A second undo of the same entry is
        rejected (no redo is claimed).
        """
        if not user_confirmed:
            raise PermissionError("explicit_undo_confirmation_required")
        assessment = self._require_for_job(workspace_id)
        try:
            entry = self.undo.load_entry(str(workspace_id), str(undo_id or ""))
        except KeyError as exc:
            raise KeyError("unknown_undo_entry") from exc
        if entry.get("workspace_id") != workspace_id:
            raise PermissionError("undo_workspace_mismatch")
        status = str(entry.get("status") or "")
        if status == "undone":
            raise RuntimeError("undo_already_undone")
        if status != "applied":
            raise RuntimeError("undo_entry_not_applied")
        binding = self._git_binding(workspace_id)
        if bool(entry.get("is_git")) != bool(binding["is_git"]) or (
            binding["is_git"]
            and (
                str(entry.get("base_branch") or "") != str(binding["branch"])
                or str(entry.get("base_head") or "") != str(binding["head"])
            )
        ):
            raise RuntimeError("undo_blocked_branch_or_head_changed")
        files = [f for f in (entry.get("files") or []) if isinstance(f, dict)]
        if not files:
            raise RuntimeError("undo_entry_has_no_files")

        # Validate every file (reverse order) before the first write.
        planned: list[dict[str, Any]] = []
        for item in reversed(files):
            rel = str(item.get("relative_path") or "")
            path = self._undo_confined_path(assessment, rel)
            existed = bool(item.get("existed_before"))
            post_exists = bool(item.get("post_exists"))
            pre_text = str(item.get("preimage_text") or "") if existed else ""
            pre_bytes = pre_text.encode("utf-8")
            preimage_sha = str(item.get("preimage_sha256") or "")
            if existed and hashlib.sha256(pre_bytes).hexdigest() != preimage_sha:
                raise RuntimeError(f"undo_snapshot_corrupt:{rel}")
            if existed and not path.parent.is_dir():
                raise RuntimeError(f"undo_blocked_parent_missing:{rel}")
            current_bytes = b""
            if post_exists:
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError(f"undo_blocked_file_missing:{rel}")
                current_bytes = path.read_bytes()
                if hashlib.sha256(current_bytes).hexdigest() != str(item.get("post_sha256") or ""):
                    raise RuntimeError(f"undo_blocked_file_changed:{rel}")
            else:
                if path.exists() or path.is_symlink():
                    raise RuntimeError(f"undo_blocked_file_recreated:{rel}")
            planned.append(
                {
                    "relative_path": rel,
                    "path": path,
                    "restore": existed,
                    "pre_bytes": pre_bytes,
                    "preimage_sha256": preimage_sha,
                    "current_bytes": current_bytes,
                    "tmp": "",
                    "done": "",
                }
            )

        # Stage every restoration temp file, then apply in reverse order.
        try:
            for item in planned:
                if not item["restore"]:
                    continue
                fd, tmp_name = tempfile.mkstemp(prefix=".jumi-undo-", dir=str(item["path"].parent))
                item["tmp"] = tmp_name
                with os.fdopen(fd, "wb") as out:
                    out.write(item["pre_bytes"])
                    out.flush()
                    os.fsync(out.fileno())
            for item in planned:
                if item["restore"]:
                    os.replace(item["tmp"], item["path"])
                    item["tmp"] = ""
                    item["done"] = "restored"
                else:
                    os.unlink(item["path"])
                    item["done"] = "removed"
        except BaseException as exc:
            for item in planned:
                if item.get("tmp"):
                    try:
                        os.unlink(item["tmp"])
                    except OSError:
                        pass
            rollback_ok = True
            for item in reversed(planned):
                if not item["done"]:
                    continue
                tmp_name = ""
                try:
                    fd, tmp_name = tempfile.mkstemp(
                        prefix=".jumi-undo-rollback-", dir=str(item["path"].parent)
                    )
                    with os.fdopen(fd, "wb") as out:
                        out.write(item["current_bytes"])
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(tmp_name, item["path"])
                except OSError:
                    rollback_ok = False
                finally:
                    if tmp_name:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
            if not rollback_ok:
                raise RuntimeError("undo_restore_failed_rollback_failed") from exc
            raise RuntimeError("undo_restore_failed_rolled_back") from exc

        # Postcondition: every file hash is back to its pre-apply value.
        for item in planned:
            rel = item["relative_path"]
            path = item["path"]
            if item["restore"]:
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["preimage_sha256"]:
                    raise RuntimeError(f"undo_postcondition_failed:{rel}")
            elif path.exists() or path.is_symlink():
                raise RuntimeError(f"undo_postcondition_failed:{rel}")

        # Removed files may have lived in folders the change created; prune
        # those folders only when empty so undo restores the exact prior tree.
        workspace_root = assessment.workspace_path.resolve()
        for item in planned:
            if item["restore"]:
                continue
            cursor = item["path"].parent
            while cursor != workspace_root and cursor.is_relative_to(workspace_root):
                try:
                    cursor.rmdir()
                except OSError:
                    break
                cursor = cursor.parent

        # Rescan + one reindex through the existing path.
        from .classifier import classify_repository
        from .security_report import scan_repository_security

        updated = replace(
            assessment,
            compatibility=classify_repository(assessment.workspace_path),
            security=scan_repository_security(assessment.workspace_path),
            run_approved_by_user=False,
            dependency_download_approved=False,
        )
        self._assessments[workspace_id] = updated
        self._reindex_workspace(workspace_id, updated.workspace_path)

        undone_ts = now_ts()
        self.undo.mark(str(workspace_id), str(undo_id), "undone", extra={"undone_ts": undone_ts})
        patch_id = str(entry.get("patch_id") or "")
        if patch_id:
            try:
                patch = self.patches.load(patch_id)
            except (KeyError, ValueError):
                patch = None
            if patch is not None and str(patch.get("workspace_id") or "") == workspace_id:
                patch["status"] = "undone"
                patch["undone_ts"] = undone_ts
                self.patches.save(patch_id, patch)
        task_id = str(entry.get("task_id") or "")
        if task_id:
            try:
                task = self.tasks.load(task_id)
            except (KeyError, ValueError):
                task = None
            if task is not None:
                task.setdefault("events", []).append(
                    {
                        "stage": "undo",
                        "status": "undone",
                        "undo_id": str(undo_id),
                        "files": len(planned),
                    }
                )
                if str(task.get("status") or "") in ("applied", "applied_unverified", "fix_applied"):
                    task["status"] = "undone"
                task["updated_ts"] = now_ts()
                self.tasks.save(task_id, task)
        restored = [item["relative_path"] for item in planned if item["restore"]]
        removed = [item["relative_path"] for item in planned if not item["restore"]]
        return {
            "status": "undone",
            "undo_id": str(undo_id),
            "workspace_id": workspace_id,
            "patch_id": patch_id,
            "task_id": task_id,
            "restored": restored,
            "removed": removed,
            "files": [
                {
                    "relative_path": item["relative_path"],
                    "action": "restore" if item["restore"] else "remove",
                    "preimage_sha256": item["preimage_sha256"],
                    "verified": True,
                }
                for item in planned
            ],
            "verified": True,
            "reindexed": True,
        }

    # -- background test job ------------------------------------------------

    @staticmethod
    def _test_blocked_reply(
        workspace_id: str, reason: str, *, toolchain: str = "", job_id: str = ""
    ) -> dict[str, Any]:
        return {
            "workspace_id": workspace_id,
            "status": "blocked",
            "reason": reason,
            "blocked": True,
            "toolchain": toolchain,
            "command": [],
            "exit_code": None,
            "duration_seconds": 0.0,
            "timed_out": False,
            "job_id": job_id,
            "job_state": "",
            "network_allowed": False,
            "stdout_log": "",
            "stderr_log": reason,
            "isolation_level": "",
            "proposed_diffs": [],
            "proposed_patch_ids": [],
            "denied_attempts": {},
        }

    def _applied_round_for_test(self, task: dict[str, Any]) -> dict[str, Any] | None:
        """Newest round whose patch is applied: the code a test run actually tested."""
        for record in reversed(list(task.get("rounds") or [])):
            if not isinstance(record, dict):
                continue
            pid = str(record.get("patch_id") or "")
            if not pid:
                continue
            try:
                patch = self.patches.load(pid)
            except (KeyError, ValueError):
                continue
            if patch.get("status") == "applied":
                return record
        return None

    def _record_task_test(self, task_id: str, reply: dict[str, Any]) -> None:
        if not task_id:
            return
        try:
            task = self.tasks.load(str(task_id))
        except (KeyError, ValueError):
            return
        last = scrub_obj(
            {
                k: reply.get(k)
                for k in (
                    "status",
                    "reason",
                    "toolchain",
                    "command",
                    "exit_code",
                    "duration_seconds",
                    "timed_out",
                    "job_id",
                    "stdout_log",
                    "stderr_log",
                )
            }
        )
        task["last_test"] = last
        try:
            recovery_task = str(task.get("task_id") or "")
            if recovery_task:
                if str(reply.get("status") or "") == "passed":
                    self.recovery.finish(
                        recovery_task,
                        "completed",
                        detail={"test_status": "passed", "round": int(task.get("current_round") or 0)},
                    )
                else:
                    self.recovery.write_task(
                        kind="coworker_loop",
                        task_id=recovery_task,
                        workspace_id=str(task.get("workspace_id") or ""),
                        phase="pre_test",
                        detail={
                            "task_id": recovery_task,
                            "round": int(task.get("current_round") or 0),
                            "test_status": str(reply.get("status") or ""),
                        },
                        error=str(reply.get("reason") or ""),
                    )
        except (RecoveryUnavailable, ValueError, KeyError):
            pass
        if reply.get("job_id"):
            ids = task.setdefault("test_job_ids", [])
            if reply["job_id"] not in ids:
                ids.append(reply["job_id"])
        status = str(reply.get("status") or "")
        summary = test_summary(reply)
        reply["summary"] = summary
        task["last_test_summary"] = summary
        rounds = task.setdefault("rounds", [])
        task.setdefault("events", [])
        round_record = (
            self._applied_round_for_test(task)
            if status in ("passed", "failed", "timed_out", "killed")
            else None
        )
        if status == "passed":
            task["status"] = "tests_passed"
            task["events"].append({"stage": "test", "status": "passed"})
            rn = int((round_record or {}).get("round_no") or max(len(rounds) - 1, 0))
            pid = str((round_record or {}).get("patch_id") or "")
            if round_record is not None:
                round_record["status"] = "tested_passed"
                round_record["test_status"] = "passed"
                round_record["error_summary"] = ""
                round_record["error_fingerprint"] = ""
                round_record["updated_ts"] = now_ts()
            if task.get("final") is None:
                self._stop_task(
                    task, OUTCOME_DONE, "tests_passed",
                    round_no=rn, patch_id=pid, event_key=f"passed:{pid or rn}",
                )
            else:
                # Duplicate completion event: keep the existing done notice.
                self._settle_task_notices(task, keep_id=self._notice_id_for(task, OUTCOME_DONE))
        elif status in ("failed", "timed_out", "killed"):
            task["status"] = "tests_failed"
            task["events"].append({"stage": "test", "status": "failed", "reason": status})
            previous_fingerprints = [
                str(r.get("error_fingerprint") or "")
                for r in rounds
                if r is not round_record and isinstance(r, dict)
            ]
            if round_record is not None:
                round_record["status"] = "tested_failed"
                round_record["test_status"] = status
                round_record["error_summary"] = str(summary.get("one_line") or "")
                round_record["error_fingerprint"] = error_fingerprint(
                    reply, str(summary.get("one_line") or "")
                )
                round_record["updated_ts"] = now_ts()
            decision = failure_stop_decision(task, reply, summary, previous_fingerprints)
            if decision.get("stop") and task.get("final") is None:
                rn = int((round_record or {}).get("round_no") or max(len(rounds) - 1, 0))
                pid = str((round_record or {}).get("patch_id") or "")
                self._stop_task(
                    task, OUTCOME_FAILED, str(decision["reason"]),
                    round_no=rn, patch_id=pid,
                )
            elif decision.get("stop"):
                self._settle_task_notices(task, keep_id=self._notice_id_for(task, OUTCOME_FAILED))
            else:
                # A recorded failure with rounds left is an intermediate state:
                # no final notice, and older notices are already answered.
                self._settle_task_notices(task)
        elif status == "blocked":
            task["status"] = "tests_blocked"
            reason = str(reply.get("reason") or "")
            task["events"].append({"stage": "test", "status": "blocked", "reason": reason})
            rn = int((rounds[-1] or {}).get("round_no") or 0) if rounds else 0
            pid = str((rounds[-1] or {}).get("patch_id") or "") if rounds else ""
            if reason == "explicit_user_approval_required_before_run":
                self._record_notification(
                    task, OUTCOME_NEEDS_APPROVAL, "run_approval_required",
                    event_key=f"run_approval:{pid or rn}", round_no=rn, patch_id=pid,
                )
            elif task.get("final") is None:
                self._stop_task(
                    task, OUTCOME_FAILED, "tests_blocked",
                    round_no=rn, patch_id=pid,
                    event_key=f"final:failed:tests_blocked:{pid or rn}",
                )
        elif status == "paused":
            task["status"] = "tests_paused"
        elif status == "stopped":
            task["status"] = "tests_stopped"
        if status in ("passed", "failed", "timed_out", "killed", "blocked"):
            metrics = task.setdefault("metrics", {})
            durations = metrics.setdefault("test_durations_seconds", [])
            durations.append(round(float(reply.get("duration_seconds") or 0.0), 4))
            metrics["test_attempts"] = int(metrics.get("test_attempts") or 0) + 1
        task["updated_ts"] = now_ts()
        self.tasks.save(task["task_id"], task)

    def discover_tests(self, workspace_id: str) -> dict[str, Any]:
        assessment = self._require(workspace_id)
        return discover_test_plan(assessment.workspace_path, assessment.compatibility).as_dict()

    # -- honest live preview ------------------------------------------------

    @staticmethod
    def _preview_entry(workspace: Path) -> Path | None:
        root_index = workspace / "index.html"
        if root_index.is_file() and not root_index.is_symlink():
            return root_index
        candidates: list[Path] = []
        for path in sorted(workspace.rglob("*.html")):
            parts = path.relative_to(workspace).parts
            if any(part in {".git", ".tmp", "node_modules"} for part in parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            candidates.append(path)
        return candidates[0] if candidates else None

    def _inline_local_styles(
        self, base_dir: Path, workspace_root: Path, html: str
    ) -> tuple[str, list[str], list[str]]:
        """Inline same-workspace stylesheets; report what cannot be inlined."""
        inlined: list[str] = []
        skipped: list[str] = []
        root = workspace_root.resolve()

        def replace(match: re.Match[str]) -> str:
            href = match.group(1).strip()
            if not href or re.match(r"^(?:[a-z]+:|//)", href, re.IGNORECASE):
                skipped.append(href[:200])
                return match.group(0)
            target = (base_dir / href.split("?")[0].split("#")[0]).resolve(strict=False)
            try:
                if not target.is_relative_to(root) or target.is_symlink() or not target.is_file():
                    skipped.append(href[:200])
                    return match.group(0)
                if target.stat().st_size > 256 * 1024:
                    skipped.append(href[:200])
                    return match.group(0)
                text = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                skipped.append(href[:200])
                return match.group(0)
            inlined.append(href[:200])
            return f"<style data-jumi-inlined=\"{href[:120]}\">{text}</style>"

        pattern = re.compile(
            r"<link[^>]+rel=\"?stylesheet\"?[^>]*href=\"([^\"]+)\"[^>]*>", re.IGNORECASE
        )
        updated = pattern.sub(replace, html)
        return updated, inlined, skipped

    def build_preview(self, workspace_id: str) -> dict[str, Any]:
        """Preview payload for project types the runtime genuinely supports.

        Static web projects (HTML/CSS, no server, no JS network) preview as a
        confined HTML document with local stylesheets inlined.  Everything
        else is BLOCKED with the exact reason; no preview is ever fabricated.
        """
        assessment = self._require(workspace_id)
        compat = assessment.compatibility
        base = {
            "workspace_id": workspace_id,
            "category": compat.category.value,
            "support_level": compat.support_level.value,
            "network_allowed": False,
            "personal_memory_access": False,
            "credentials_access": False,
        }
        if compat.category != RepoCategory.STATIC_WEB or compat.support_level == SupportLevel.UNSUPPORTED:
            return {
                **base,
                "status": "blocked",
                "previewable": False,
                "reason": f"preview_not_supported_for_{compat.category.value}",
                "detail": (
                    "Only static HTML/CSS projects can be previewed on-device without running "
                    "a server. This project type is blocked instead of showing a fake preview."
                ),
                "kind": "none",
                "entry_path": "",
                "html": "",
                "inlined_styles": [],
                "blocked_assets": [],
                "scripts_blocked": False,
            }
        entry = self._preview_entry(assessment.workspace_path)
        if entry is None:
            return {
                **base,
                "status": "blocked",
                "previewable": False,
                "reason": "preview_entry_not_found",
                "detail": "No HTML entry file was found in this workspace.",
                "kind": "none",
                "entry_path": "",
                "html": "",
                "inlined_styles": [],
                "blocked_assets": [],
                "scripts_blocked": False,
            }
        rel = entry.relative_to(assessment.workspace_path).as_posix()
        try:
            html, _digest = self.read_file(workspace_id, rel, max_bytes=512 * 1024)
        except (OSError, ValueError):
            return {
                **base,
                "status": "blocked",
                "previewable": False,
                "reason": "preview_entry_unreadable",
                "detail": "The HTML entry file is not readable UTF-8 text within the size limit.",
                "kind": "none",
                "entry_path": rel,
                "html": "",
                "inlined_styles": [],
                "blocked_assets": [],
                "scripts_blocked": False,
            }
        inline_parent = entry.parent
        try:
            inline_rel = inline_parent.relative_to(assessment.workspace_path).as_posix()
        except ValueError:
            inline_rel = ""
        html, inlined, skipped = self._inline_local_styles(
            inline_parent, assessment.workspace_path, html
        )
        has_scripts = bool(re.search(r"<script\b", html, re.IGNORECASE))
        return {
            **base,
            "status": "ready",
            "previewable": True,
            "reason": "",
            "detail": (
                "Confined static preview. JavaScript is disabled and every network request is "
                "blocked by the preview client; scripts and external assets are not executed."
            ),
            "kind": "static_html",
            "entry_path": rel,
            "base_dir": inline_rel,
            "html": html,
            "html_characters": len(html),
            "inlined_styles": inlined,
            "blocked_assets": skipped,
            "scripts_blocked": has_scripts,
        }

    def _normalize_execution(self, res: ExecutionResult, plan: TestPlan) -> dict[str, Any]:
        raw = res.status
        if raw == "completed":
            status, reason = "passed", ""
        elif raw == "failed":
            status, reason = "failed", "nonzero_exit"
        elif raw == "timed_out":
            status, reason = "timed_out", "timeout"
        elif raw == "killed_by_switch":
            status, reason = "killed", "kill_switch"
        elif raw.startswith("denied:"):
            status, reason = "blocked", raw.split(":", 1)[1]
        elif raw.startswith("failed:"):
            status, reason = "blocked", raw.split(":", 1)[1]
        else:
            status, reason = "failed", raw
        return scrub_obj(
            {
                "status": status,
                "reason": reason,
                "toolchain": res.toolchain or plan.toolchain,
                "command": list(plan.command),
                "exit_code": res.exit_code,
                "stdout_log": scrub_text(res.stdout_log, max_chars=8192),
                "stderr_log": scrub_text(res.stderr_log, max_chars=8192),
                "duration_seconds": float(res.duration_seconds),
                "timed_out": bool(res.timed_out),
                "killed_by_switch": bool(res.killed_by_switch),
                "network_allowed": False,
                "isolation_level": res.isolation_level,
                "network_isolation": res.network_isolation,
                "setup_seconds": round(float(res.setup_seconds), 4),
                "proposed_diffs": list(res.proposed_diffs),
                "denied_attempts": dict(res.denied_attempts),
                "cleanup": {"disposable_workspace_removed": bool(res.cleanup_ok)},
            }
        )

    def _require_for_job(self, workspace_id: str) -> ImportAssessment:
        assessment = self._assessments.get(workspace_id)
        if assessment is not None:
            return assessment
        if not workspace_id or any(ch not in "0123456789abcdef-" for ch in workspace_id):
            raise KeyError("unknown_workspace")
        ws_dir = (self.root / workspace_id).resolve()
        if not ws_dir.is_relative_to(self.root) or not ws_dir.is_dir():
            raise KeyError("unknown_workspace")
        assessment = self.importer.assess_existing(ws_dir, workspace_id=workspace_id, source_label="")
        self._assessments[workspace_id] = assessment
        self._clone_meta.setdefault(
            workspace_id,
            {
                "source_mode": "recovered_workspace",
                "clone_state": "recovered",
                "history_available": (ws_dir / ".git").is_dir(),
            },
        )
        return assessment

    def _approved_assessment_for_job(self, job: PocketJob) -> ImportAssessment:
        assessment = self._require_for_job(job.workspace_id)
        if assessment.run_approved_by_user:
            return assessment
        # A persisted test job carries the approval that was explicitly granted
        # when it was created; resume after an app kill re-applies that gate
        # decision, never a fresh implicit one.
        if job.meta.get("approved") is True and assessment.compatibility.support_level != SupportLevel.UNSUPPORTED:
            approved = self.importer.approve_run(assessment)
            self._assessments[job.workspace_id] = approved
            return approved
        return assessment

    def _record_runner_denied_egress(self, workspace_id: str, result: dict[str, Any]) -> None:
        """Record any network attempt the runner denied in the egress ledger."""
        denied = result.get("denied_attempts") or {}
        count = int(denied.get("network_denied", 0) or 0) if isinstance(denied, dict) else 0
        if "network_denied_by_runner" in str(result.get("stderr_log") or ""):
            count = max(count, 1)
        if count <= 0:
            return
        try:
            self.egress.ledger.record(
                destination="runner_network_attempt",
                port=0,
                purpose="runner_tests",
                workspace_id=workspace_id,
                bytes_out=0,
                bytes_in=0,
                allowed=False,
                reason=f"runner_network_denied:{min(count, 99)}",
            )
        except Exception:  # noqa: BLE001 - ledger write must not mask the run receipt
            pass

    def _propose_runner_diffs(
        self, workspace_id: str, job: PocketJob, result: dict[str, Any]
    ) -> list[str]:
        """Turn isolated-runner writes into previewed patches for the approval gate.

        Nothing is written to the real workspace here: each proposal becomes a
        persisted ``previewed`` patch and is applied only through the existing
        ``approve_patch(user_confirmed=True)`` gate.  Added/deleted files that
        the existing gate cannot represent stay as report-only diff proposals.
        """
        patch_ids: list[str] = []
        diffs = result.get("proposed_diffs") or []
        if not isinstance(diffs, list):
            return patch_ids
        for proposal in diffs[:8]:
            if not isinstance(proposal, dict) or not proposal.get("apply_supported"):
                continue
            rel = str(proposal.get("relative_path") or "")
            replacement = proposal.get("replacement")
            if not rel or not isinstance(replacement, str):
                continue
            try:
                old_sha, new_sha, diff_text = self.preview_edit(workspace_id, rel, replacement)
            except (OSError, ValueError, KeyError, PermissionError):
                continue
            if old_sha != proposal.get("old_sha256") or new_sha != proposal.get("new_sha256"):
                continue
            patch_id = new_hex_id()
            patch = {
                "patch_id": patch_id,
                "task_id": str(job.meta.get("task_id") or ""),
                "workspace_id": workspace_id,
                "relative_path": rel,
                "replacement": replacement,
                "old_sha256": old_sha,
                "new_sha256": new_sha,
                "diff": diff_text,
                "explanation": "isolated runner diff proposal",
                "plan": None,
                "round_no": 0,
                "kind": "runner_diff",
                "status": "previewed",
                "model_label": "isolated_runner",
                "generation": {},
                "relevant_files": [],
                "postcondition": None,
                "created_ts": now_ts(),
            }
            self.patches.save(patch_id, patch)
            patch_ids.append(patch_id)
        return patch_ids

    def runner_isolation(self) -> dict[str, Any]:
        """Honest per-platform isolation levels and support matrix."""
        return IsolatedWorkspaceRunner.isolation_report()

    def runner_support(self, workspace_id: str) -> dict[str, Any]:
        assessment = self._require(workspace_id)
        plan = discover_test_plan(assessment.workspace_path, assessment.compatibility)
        return IsolatedWorkspaceRunner.support_matrix(
            toolchain=plan.toolchain,
            discovery_status=plan.status,
            discovery_reason=plan.reason,
        ) | {"workspace_id": workspace_id, "plan": plan.as_dict()}

    def _test_step_fns(self, job_id: str) -> dict[str, Callable[[PocketJob], Any]]:
        def discover(job: PocketJob) -> dict[str, Any]:
            assessment = self._approved_assessment_for_job(job)
            plan = discover_test_plan(assessment.workspace_path, assessment.compatibility)
            if not plan.ready:
                raise BlockedRunError(plan.reason)
            if not assessment.run_approved_by_user:
                raise BlockedRunError("explicit_user_approval_required_before_run")
            return plan.as_dict()

        def run(job: PocketJob) -> dict[str, Any]:
            plan = TestPlan.from_dict(job.step_results.get("discover") or {})
            if not plan.ready:
                raise BlockedRunError("test_plan_unavailable")
            index = self.indexes.load(job.workspace_id)
            if index is None:
                assessment_for_index = self._approved_assessment_for_job(job)
                index = self._reindex_workspace(
                    job.workspace_id, assessment_for_index.workspace_path
                )
            fingerprint = workspace_fingerprint(index)
            existing = read_receipt(self._test_state_root, job.job_id)
            if existing and existing.get("fingerprint") == fingerprint:
                # A receipt written before an abrupt app kill is reused: no
                # duplicate test execution side effects on resume.
                return {"receipt": existing.get("result") or {}, "reused": True}
            assessment = self._approved_assessment_for_job(job)
            if not assessment.run_approved_by_user:
                raise BlockedRunError("explicit_user_approval_required_before_run")
            limits = build_test_limits(job.meta.get("timeout_seconds"))
            res = self.runner.run(
                ExecutionRequest(
                    workspace_path=assessment.workspace_path,
                    command=plan.command,
                    user_approved=assessment.run_approved_by_user,
                    allow_network=False,
                    requires_dependency_download=False,
                    limits=limits,
                    toolchain=plan.toolchain,
                )
            )
            result = self._normalize_execution(res, plan)
            self._record_runner_denied_egress(job.workspace_id, result)
            result["proposed_patch_ids"] = self._propose_runner_diffs(
                job.workspace_id, job, result
            )
            receipt = write_receipt(
                self._test_state_root,
                job.job_id,
                fingerprint=fingerprint,
                plan=plan,
                result=result,
            )
            return {"receipt": scrub_obj(receipt.get("result") or {}), "reused": False}

        def finalize(job: PocketJob) -> dict[str, Any]:
            run_res = job.step_results.get("run") or {}
            receipt = run_res.get("receipt") or {}
            status = str(receipt.get("status") or "failed")
            if status != "passed":
                raise TestRunError(status, str(receipt.get("reason") or status))
            return {"status": "passed"}

        return {"discover": discover, "run": run, "finalize": finalize}

    def _run_test_job(self, job_id: str) -> PocketJob:
        runner = PocketJobRunner(self.jobs)
        return runner.run(job_id, self._test_step_fns(job_id), before_step=self._pacing_gate)

    def _test_reply_from_job(self, job: PocketJob, plan: TestPlan | None = None) -> dict[str, Any]:
        if plan is None:
            plan = TestPlan.from_dict(job.meta.get("plan") or {})
        base: dict[str, Any] = {
            "workspace_id": job.workspace_id,
            "toolchain": plan.toolchain,
            "command": list(plan.command),
            "exit_code": None,
            "duration_seconds": 0.0,
            "timed_out": False,
            "job_id": job.job_id,
            "job_state": job.state,
            "network_allowed": False,
            "stdout_log": "",
            "stderr_log": "",
            "isolation_level": "",
            "network_isolation": "",
            "setup_seconds": 0.0,
            "proposed_diffs": [],
            "proposed_patch_ids": [],
            "denied_attempts": {},
        }
        receipt = (job.step_results.get("run") or {}).get("receipt") or {}
        if job.state == "paused":
            return {**base, "status": "paused", "reason": job.pause_reason or "paused", "blocked": False}
        if job.state == "stopped":
            return {**base, "status": "stopped", "reason": "job_stopped", "blocked": False}
        if receipt:
            status = str(receipt.get("status") or "failed")
            return {
                **base,
                **scrub_obj(
                    {
                        k: receipt.get(k)
                        for k in (
                            "exit_code",
                            "duration_seconds",
                            "timed_out",
                            "stdout_log",
                            "stderr_log",
                            "isolation_level",
                            "network_isolation",
                            "setup_seconds",
                            "proposed_diffs",
                            "proposed_patch_ids",
                            "denied_attempts",
                            "cleanup",
                        )
                    }
                ),
                "status": status,
                "reason": str(receipt.get("reason") or ""),
                "blocked": status == "blocked",
                "toolchain": str(receipt.get("toolchain") or base["toolchain"]),
                "command": list(receipt.get("command") or base["command"]),
            }
        err = str(job.error or "test_job_failed")
        if err.startswith("blocked:"):
            return {**base, "status": "blocked", "reason": err.split(":", 1)[1], "blocked": True}
        return {**base, "status": "failed", "reason": err, "blocked": False}

    def run_tests(
        self,
        workspace_id: str,
        *,
        timeout_seconds: int | None = None,
        agent_id: str = "",
        task_id: str = "",
    ) -> dict[str, Any]:
        assessment = self._require_for_job(workspace_id)
        resolved_task = str(task_id or "")
        if not resolved_task:
            latest = self.tasks.latest_for_workspace(workspace_id)
            resolved_task = str((latest or {}).get("task_id") or "")
        plan = discover_test_plan(assessment.workspace_path, assessment.compatibility)
        if not plan.ready:
            reply = self._test_blocked_reply(workspace_id, plan.reason, toolchain=plan.toolchain)
            self._record_task_test(resolved_task, reply)
            return reply
        if not assessment.run_approved_by_user:
            reply = self._test_blocked_reply(
                workspace_id,
                "explicit_user_approval_required_before_run",
                toolchain=plan.toolchain,
            )
            self._record_task_test(resolved_task, reply)
            return reply
        meta = {
            "plan": plan.as_dict(),
            "timeout_seconds": timeout_seconds if timeout_seconds is not None else DEFAULT_TIMEOUT_SECONDS,
            "agent_id": str(agent_id or ""),
            "task_id": resolved_task,
            "toolchain": plan.toolchain,
            "approved": True,
        }
        gate = self._perf_begin(workspace_id, "test", "run_tests")
        if not gate["proceed"]:
            if gate["status"] == "paused":
                # A real, paused test job (never executed) so the seated job
                # control flow (pause reason, take_control, stop) still applies.
                job = self.jobs.create(
                    "test", ["discover", "run", "finalize"], workspace_id=workspace_id, meta=meta
                )
                paused_job = self.jobs.request_pause(job.job_id, reason=gate["reason"])
                reply = self._test_reply_from_job(paused_job, plan)
            else:
                reply = self._test_blocked_reply(workspace_id, gate["reason"], toolchain=plan.toolchain)
                reply["status"] = gate["status"]
                reply["blocked"] = False
            reply["recovery_task_id"] = gate["recovery_task_id"]
            reply["paused_reason"] = gate["reason"]
            reply["paused"] = gate["status"] == "paused"
            reply["perf"] = gate["plan"].as_dict()
            self._perf_record(
                workspace_id=workspace_id,
                kind="test",
                task="run_tests",
                outcome=gate["status"],
                duration_seconds=0.0,
                plan=gate["plan"],
                signals_before=gate["signals_before"],
                pause_reason=gate["reason"],
                events=gate["events"],
                resumed_by_user=gate["resumed_by_user"],
                detail={"task_id": resolved_task, "job_id": str(reply.get("job_id") or "")},
            )
            self._record_task_test(resolved_task, reply)
            return reply
        started = time.monotonic()
        try:
            self._perf_throttle_sleep(gate["plan"])
            job = self.jobs.create("test", ["discover", "run", "finalize"], workspace_id=workspace_id, meta=meta)
            final = self._run_test_job(job.job_id)
            reply = self._test_reply_from_job(final, plan)
            self._record_task_test(resolved_task, reply)
            self._perf_record(
                workspace_id=workspace_id,
                kind="test",
                task="run_tests",
                outcome=str(reply.get("status") or ""),
                duration_seconds=time.monotonic() - started,
                plan=gate["plan"],
                signals_before=gate["signals_before"],
                events=gate["events"],
                resumed_by_user=gate["resumed_by_user"],
                detail={
                    "job_id": job.job_id,
                    "task_id": resolved_task,
                    "exit_code": reply.get("exit_code"),
                },
            )
            return reply
        finally:
            self._perf_end()

    def _resolve_test_job(self, workspace_id: str, job_id: str | None = None) -> PocketJob:
        if job_id:
            job = self.jobs.get(str(job_id))
            if job.workspace_id != workspace_id or job.kind != "test":
                raise KeyError("unknown_job")
            return job
        test_jobs = [j for j in self.jobs.by_workspace(workspace_id) if j.kind == "test"]
        if not test_jobs:
            raise KeyError("unknown_job")
        return test_jobs[-1]

    def test_control(self, workspace_id: str, action: str, job_id: str | None = None) -> dict[str, Any]:
        self._require(workspace_id)
        if action not in ("pause", "resume", "stop", "take_control"):
            raise ValueError("invalid_job_action")
        job = self._resolve_test_job(workspace_id, job_id)
        if action == "pause":
            final = self.jobs.request_pause(job.job_id)
        elif action == "stop":
            self.runner.cancel_active()
            final = self.jobs.request_stop(job.job_id)
        elif action == "take_control":
            final = self.jobs.take_control(job.job_id)
        else:
            if job.control == "user":
                raise JobControlError("user_took_control")
            if job.state in ("completed", "failed", "stopped"):
                final = job
            else:
                self.jobs.request_resume(job.job_id)
                final = self._run_test_job(job.job_id)
        plan = TestPlan.from_dict(final.meta.get("plan") or {})
        reply = self._test_reply_from_job(final, plan)
        self._record_task_test(str(final.meta.get("task_id") or ""), reply)
        return {"job": self._job_dict(final), "test": reply}

    # -- build intelligence (Android/Gradle + CI mirror) -----------------------

    def _build_record_path(self, run_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{8,32}", str(run_id or "")):
            raise ValueError("invalid_run_id")
        return self._build_state_root / f"{run_id}.json"

    def _save_build_record(self, record: dict[str, Any]) -> None:
        self._build_state_root.mkdir(parents=True, exist_ok=True)
        path = self._build_record_path(str(record.get("run_id") or ""))
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(scrub_obj(record), sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)

    def get_build_run(self, workspace_id: str, run_id: str) -> dict[str, Any]:
        self._require(workspace_id)
        path = self._build_record_path(run_id)
        if not path.is_file():
            raise KeyError("unknown_build_run")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("build_run_unreadable") from exc
        if not isinstance(record, dict) or record.get("workspace_id") != workspace_id:
            raise PermissionError("build_run_workspace_mismatch")
        return record

    def detect_build(
        self, workspace_id: str, *, env: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Read-only project shape, mirrored CI tasks and per-task toolchain status."""
        assessment = self._require(workspace_id)
        described = build_intel_describe(assessment.workspace_path, env=env)
        described["workspace_id"] = workspace_id
        return described

    def _build_index_paths(self, workspace_id: str) -> set[str]:
        index = self.indexes.load(workspace_id)
        if index is None:
            assessment = self._require(workspace_id)
            index = self._reindex_workspace(workspace_id, assessment.workspace_path)
        return set(index.get("paths") or [])

    @staticmethod
    def _build_aggregate(
        workspace_id: str,
        results: list[dict[str, Any]],
        *,
        retry_of: str = "",
    ) -> dict[str, Any]:
        statuses = [str(r.get("status") or "") for r in results]
        if results and all(s == "passed" for s in statuses):
            status = "passed"
        elif results and all(s == "not_run" for s in statuses):
            status = "not_run"
        elif "passed" in statuses and any(s != "passed" for s in statuses):
            status = "partial"
        elif results and all(s == "timed_out" for s in statuses):
            status = "timed_out"
        else:
            status = "failed"
        record = {
            "run_id": new_hex_id(),
            "workspace_id": workspace_id,
            "created_ts": now_ts(),
            "status": status,
            "ok": status == "passed",
            "tasks": [str(r.get("task") or "") for r in results],
            "task_count": len(results),
            "failed_tasks": [
                str(r.get("task") or "") for r in results if r.get("retryable")
            ],
            "results": results,
        }
        if retry_of:
            record["retry_of"] = retry_of
        return record

    def _perf_build_deferred(
        self,
        workspace_id: str,
        task: dict[str, Any],
        task_name: str,
        gate: dict[str, Any],
        *,
        retry_of: str = "",
    ) -> dict[str, Any]:
        result = {
            "task": str(task.get("task") or task_name),
            "kind": str(task.get("kind") or ""),
            "toolchain": str(task.get("toolchain") or ""),
            "command": [str(a) for a in (task.get("command") or [])],
            "cwd": str(task.get("cwd") or "."),
            "timeout_seconds": int(task.get("timeout_seconds") or 0),
            "exit_code": None,
            "duration_seconds": 0.0,
            "timed_out": False,
            "status": gate["status"],
            "failure_class": "",
            "reason": gate["reason"],
            "missing_tools": [],
            "diagnostics": [],
            "diagnostic_count": 0,
            "log_tail": "",
            "log_bytes": 0,
            "log_truncated": False,
            "steps": [],
            "retryable": True,
            "paused": gate["status"] == "paused",
            "paused_reason": gate["reason"],
            "recovery_task_id": gate["recovery_task_id"],
        }
        record = self._build_aggregate(workspace_id, [result], retry_of=retry_of)
        record["status"] = gate["status"]
        record["ok"] = False
        record["paused_reason"] = gate["reason"]
        record["recovery_task_id"] = gate["recovery_task_id"]
        record["perf"] = gate["plan"].as_dict()
        self._save_build_record(record)
        self._perf_record(
            workspace_id=workspace_id,
            kind="build",
            task=task_name,
            outcome=gate["status"],
            duration_seconds=0.0,
            plan=gate["plan"],
            signals_before=gate["signals_before"],
            pause_reason=gate["reason"],
            events=gate["events"],
            resumed_by_user=gate["resumed_by_user"],
            detail={"run_id": record.get("run_id"), "retry_of": retry_of},
        )
        return record

    def run_build_task(
        self,
        workspace_id: str,
        task_name: str,
        *,
        timeout_seconds: int | None = None,
        user_confirmed: bool = False,
        executor: Callable[..., dict[str, Any]] | None = None,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Run one planned build/test task with an explicit approval and timeout cap."""
        if not user_confirmed:
            raise PermissionError("explicit_build_approval_required")
        assessment = self._require_for_job(workspace_id)
        described = self.detect_build(workspace_id, env=env)
        task = next((t for t in described["tasks"] if t.get("task") == task_name), None)
        if task is None:
            raise KeyError("unknown_build_task")
        gate = self._perf_begin(workspace_id, "build", task_name)
        if not gate["proceed"]:
            return self._perf_build_deferred(workspace_id, task, task_name, gate)
        started = time.monotonic()
        try:
            self._perf_throttle_sleep(gate["plan"])
            index_paths = self._build_index_paths(workspace_id)
            result = build_intel_run(
                assessment.workspace_path,
                task,
                timeout_seconds=timeout_seconds,
                executor=executor,
                env=env,
                index_paths=index_paths,
            )
            record = self._build_aggregate(workspace_id, [result])
            self._save_build_record(record)
            self._register_build_recovery(record, task_name)
            self._perf_record(
                workspace_id=workspace_id,
                kind="build",
                task=task_name,
                outcome=str(record.get("status") or ""),
                duration_seconds=time.monotonic() - started,
                plan=gate["plan"],
                signals_before=gate["signals_before"],
                events=gate["events"],
                resumed_by_user=gate["resumed_by_user"],
                detail={
                    "run_id": record.get("run_id"),
                    "exit_code": result.get("exit_code"),
                    "failure_class": result.get("failure_class"),
                },
            )
            return record
        finally:
            self._perf_end()

    def _register_build_recovery(
        self, record: dict[str, Any], task_name: str = "", retry_of: str = ""
    ) -> None:
        """Persist failed build runs as resumable retry tasks (gap #7)."""
        run_id = str(record.get("run_id") or "")
        try:
            if record.get("status") == "passed":
                if retry_of:
                    try:
                        self.recovery.finish(
                            retry_of, "completed", detail={"retry_run_id": run_id, "retried_passed": True}
                        )
                    except (RecoveryUnavailable, ValueError):
                        pass
                return
            self.recovery.write_task(
                kind="build_retry",
                task_id=run_id,
                workspace_id=str(record.get("workspace_id") or ""),
                phase="pre_test",
                detail={
                    "task": task_name or ",".join(str(t) for t in (record.get("tasks") or [])),
                    "failed_tasks": [str(t) for t in (record.get("failed_tasks") or [])],
                    "run_id": run_id,
                    "retry_of": str(retry_of or ""),
                    "status": str(record.get("status") or ""),
                },
            )
        except Exception:  # noqa: BLE001 - journal is best effort for build records
            pass

    def retry_failed_build(
        self,
        workspace_id: str,
        run_id: str,
        *,
        timeout_seconds: int | None = None,
        user_confirmed: bool = False,
        executor: Callable[..., dict[str, Any]] | None = None,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Targeted rerun: only the tasks that failed or timed out in ``run_id``."""
        if not user_confirmed:
            raise PermissionError("explicit_build_approval_required")
        assessment = self._require_for_job(workspace_id)
        previous = self.get_build_run(workspace_id, run_id)
        failed = [str(t) for t in (previous.get("failed_tasks") or []) if t]
        if not failed:
            raise RuntimeError("no_failed_tasks_to_retry")
        described = self.detect_build(workspace_id, env=env)
        by_name = {str(t.get("task") or ""): t for t in described["tasks"]}
        retry_name = "retry:" + str(run_id)
        gate = self._perf_begin(workspace_id, "build", retry_name)
        if not gate["proceed"]:
            pseudo = by_name.get(failed[0]) or {
                "task": failed[0] if len(failed) == 1 else ",".join(failed),
                "kind": "build",
                "command": [],
                "cwd": ".",
            }
            return self._perf_build_deferred(
                workspace_id, pseudo, retry_name, gate, retry_of=str(run_id)
            )
        started = time.monotonic()
        try:
            self._perf_throttle_sleep(gate["plan"])
            index_paths = self._build_index_paths(workspace_id)
            results: list[dict[str, Any]] = []
            for name in failed:
                task = by_name.get(name)
                if task is None:
                    results.append(
                        {
                            "task": name,
                            "status": "not_run",
                            "failure_class": "task_not_planned",
                            "reason": "task_not_planned",
                            "retryable": False,
                            "exit_code": None,
                            "duration_seconds": 0.0,
                            "timed_out": False,
                            "diagnostics": [],
                            "log_tail": "",
                        }
                    )
                    continue
                results.append(
                    build_intel_run(
                        assessment.workspace_path,
                        task,
                        timeout_seconds=timeout_seconds,
                        executor=executor,
                        env=env,
                        index_paths=index_paths,
                    )
                )
            record = self._build_aggregate(workspace_id, results, retry_of=str(run_id))
            self._save_build_record(record)
            self._register_build_recovery(record, "", retry_of=str(run_id))
            self._perf_record(
                workspace_id=workspace_id,
                kind="build",
                task=retry_name,
                outcome=str(record.get("status") or ""),
                duration_seconds=time.monotonic() - started,
                plan=gate["plan"],
                signals_before=gate["signals_before"],
                events=gate["events"],
                resumed_by_user=gate["resumed_by_user"],
                detail={"run_id": record.get("run_id"), "retry_of": str(run_id)},
            )
            return record
        finally:
            self._perf_end()

    def report_task(self, workspace_id: str, task_id: str = "") -> dict[str, Any]:
        self._require_for_job(workspace_id)
        try:
            task = self._resolve_task(workspace_id, task_id)
        except KeyError:
            return {
                "workspace_id": workspace_id,
                "task_id": "",
                "status": "no_task",
                "passed": [],
                "failed": [],
                "blocked": [{"stage": "task", "reason": "no_task_recorded"}],
                "tests": None,
                "honesty": "No task was recorded for this workspace.",
            }
        passed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        for event in task.get("events") or []:
            stage = str(event.get("stage") or "")
            status = str(event.get("status") or "")
            row = {"stage": stage, "reason": scrub_text(event.get("reason") or "", max_chars=200)}
            if status in ("verified", "passed", "diff_ready", "applied"):
                passed.append(row)
            elif status == "blocked":
                blocked.append(row)
            else:
                failed.append(row)
        last_test = task.get("last_test") or {}
        tests_row = None
        if last_test:
            tests_row = {
                "status": str(last_test.get("status") or ""),
                "reason": str(last_test.get("reason") or ""),
                "toolchain": str(last_test.get("toolchain") or ""),
                "exit_code": last_test.get("exit_code"),
                "timed_out": bool(last_test.get("timed_out")),
                "duration_seconds": float(last_test.get("duration_seconds") or 0.0),
                "job_id": str(last_test.get("job_id") or ""),
            }
        metrics = task.get("metrics") or {}
        latencies = [float(x) for x in (metrics.get("generation_latency_ms") or [])]
        return {
            "workspace_id": workspace_id,
            "task_id": str(task["task_id"]),
            "instruction": str(task.get("instruction") or ""),
            "status": str(task.get("status") or ""),
            "fix_rounds": int(task.get("fix_rounds") or 0),
            "fix_limit": MAX_FIX_ROUNDS,
            "round_limit": MAX_TASK_ROUNDS,
            "current_round": int(task.get("current_round") or 0),
            "rounds": self._public_rounds(task),
            "final": task.get("final"),
            "plan": self._public_plan(task.get("plan")),
            "model_call_limit": MAX_TASK_MODEL_CALLS,
            "test_attempts": int(((task.get("metrics") or {}).get("test_attempts")) or 0),
            "test_summary": task.get("last_test_summary") or None,
            "resume": self._resume_state(task, workspace_id),
            "latest_patch_id": str(task.get("latest_patch_id") or ""),
            "patch_ids": list(task.get("patch_ids") or []),
            "passed": passed,
            "failed": failed,
            "blocked": blocked,
            "tests": tests_row,
            "generation": {
                "model_calls": int(metrics.get("generation_model_calls") or 0),
                "schema_rejections": int(metrics.get("schema_rejections") or 0),
                "latency_ms_total": round(sum(latencies), 3),
                "latency_ms_calls": latencies,
            },
            "test_duration_seconds": round(
                sum(float(x) for x in (metrics.get("test_durations_seconds") or [])), 4
            ),
            "generation_status": self.generation_status(),
            "honesty": "Only recorded steps are reported; a blocked or failed step is never counted as a pass.",
        }

    # -- no-model fast path / strict tool executor --------------------------

    def _tool_handlers(self) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "pocket_list_files": lambda a: {"files": self.list_files(a["workspace_id"])},
            "pocket_read_file": lambda a: dict(
                zip(("content", "sha256"), self.read_file(a["workspace_id"], a["relative_path"]))
            ),
            "pocket_ide_open": lambda a: self.ide_open(a["workspace_id"], a["relative_path"]),
            "pocket_ide_save_preview": lambda a: self.ide_save_preview(
                a["workspace_id"], a["relative_path"], a["draft"], a["base_sha256"]
            ),
            "pocket_ide_diagnostics": lambda a: self.ide_diagnostics(a["workspace_id"]),
            "pocket_search_files": lambda a: {
                "files": self.search_files(a["workspace_id"], a["query"])
            },
            "pocket_git_log": lambda a: {
                "commits": self.git_log(a["workspace_id"], limit=a.get("limit", 50))
            },
            "pocket_git_branches": lambda a: self.git_branches(a["workspace_id"]),
            "pocket_git_status": lambda a: self.git_status(a["workspace_id"]),
            "pocket_git_stage": lambda a: self.git_stage(
                a["workspace_id"], json.loads(a["selected_paths_json"]), staged=a.get("staged", True)
            ),
            "pocket_git_branch_create": lambda a: self.git_branch_create(
                a["workspace_id"], a["name"], user_confirmed=a["user_confirmed"]
            ),
            "pocket_git_branch_switch": lambda a: self.git_branch_switch(
                a["workspace_id"], a["name"], user_confirmed=a["user_confirmed"]
            ),
            "pocket_git_mark_resolved": lambda a: self.git_mark_resolved(
                a["workspace_id"], a["relative_path"], user_confirmed=a["user_confirmed"]
            ),
            "pocket_git_abort": lambda a: self.git_abort(
                a["workspace_id"], user_confirmed=a["user_confirmed"]
            ),
            "pocket_git_diff": lambda a: {
                "diff": self.git_diff(
                    a["workspace_id"], a.get("rev_a"), a.get("rev_b"), path=a.get("path")
                )
            },
            "pocket_clone_state": lambda a: self.clone_state(a["workspace_id"]),
            "pocket_index": lambda a: self.index_summary(a["workspace_id"]),
            "pocket_index_search": lambda a: self.search_index(a["workspace_id"], a["query"]),
            "pocket_preview_edit": lambda a: {
                k: v
                for k, v in zip(
                    ("old_sha256", "new_sha256", "diff"),
                    self.preview_edit(a["workspace_id"], a["relative_path"], a["replacement"]),
                )
            },
            "pocket_apply_edit": lambda a: {
                "new_sha256": self.apply_edit(
                    a["workspace_id"],
                    a["relative_path"],
                    a["replacement"],
                    expected_sha256=a["expected_sha256"],
                    user_confirmed=a["user_confirmed"],
                )
            },
            "pocket_job_control": lambda a: {
                "job": self.job_control(a["workspace_id"], a["action"])
            },
            "pocket_egress_ledger": lambda _a: self.egress_summary(),
            "pocket_grant_network": lambda a: self.grant_network_access(
                a["workspace_id"],
                a["url"],
                purpose=a.get("purpose", "workspace_network"),
                user_confirmed=a["user_confirmed"],
            ),
            "pocket_generate_patch": lambda a: self.generate_patch(
                a["workspace_id"], a["instruction"], max_files=a.get("max_files", 4)
            ),
            "pocket_propose_file_operations": lambda a: self.propose_file_operations(
                a["workspace_id"], json.loads(a["operations_json"])
            ),
            "pocket_lookup_definitions": lambda a: self.lookup_definitions(a["workspace_id"], a["symbol"]),
            "pocket_lookup_calls": lambda a: self.lookup_calls(a["workspace_id"], a["symbol"]),
            "pocket_dependency_paths": lambda a: self.dependency_paths(a["workspace_id"], a["relative_path"]),
            "pocket_task_fix": lambda a: self.generate_fix(
                a["workspace_id"], a.get("task_id") or ""
            ),
            "pocket_recovery_scan": lambda _a: self.recovery_scan(),
            "pocket_recovery_resume": lambda a: self.recovery_resume(
                a["task_id"], user_confirmed=a["user_confirmed"]
            ),
            "pocket_recovery_prune": lambda _a: self.recovery_prune(),
            "pocket_approve_patch": lambda a: self.approve_patch(
                a["workspace_id"],
                a["patch_id"],
                user_confirmed=a["user_confirmed"],
            ),
            "pocket_run_tests": lambda a: self.run_tests(
                a["workspace_id"],
                timeout_seconds=a.get("timeout_seconds"),
                agent_id=a.get("agent_id", ""),
            ),
            "pocket_test_control": lambda a: self.test_control(
                a["workspace_id"], a["action"], job_id=a.get("job_id")
            ),
            "pocket_detect_build": lambda a: self.detect_build(a["workspace_id"]),
            "pocket_run_build": lambda a: self.run_build_task(
                a["workspace_id"],
                a["task"],
                timeout_seconds=a.get("timeout_seconds"),
                user_confirmed=a["user_confirmed"],
            ),
            "pocket_retry_build": lambda a: self.retry_failed_build(
                a["workspace_id"],
                a["run_id"],
                user_confirmed=a["user_confirmed"],
            ),
            "pocket_perf_status": lambda _a: self.perf_status(),
            "pocket_reindex": lambda a: self.reindex_workspace(a["workspace_id"]),
            "pocket_task_status": lambda a: self.report_task(
                a["workspace_id"], a.get("task_id") or ""
            ),
        }
        if set(handlers) != set(TOOL_SPECS):
            raise RuntimeError("tool_handler_table_mismatch")
        return handlers

    def tool_executor(self) -> PocketToolExecutor:
        return PocketToolExecutor(self._tool_handlers())

    def fast_path(self) -> FastPathDispatcher:
        if self._fast is None:
            self._fast = FastPathDispatcher(self.tool_executor())
        return self._fast

    def _resolve_text_workspace(self, text: str, explicit: str = "") -> str:
        cards = self.list_workspaces()
        ids = [card.workspace_id for card in cards if card.workspace_id]
        if explicit:
            return explicit if explicit in ids else ""
        for wid in ids:
            if wid and wid in text:
                return wid
        return ids[0] if len(ids) == 1 else ""

    def run_text_task(self, text: str, workspace_id: str = "") -> dict[str, Any]:
        """Voice/text task entry: fast path first, otherwise the same patch loop.

        Simple file/clone/status/diff text stays on the deterministic no-model
        fast path.  Anything else escalates into generate_patch, which only
        proposes a diff behind the approval gate.  No model configured ->
        fail closed with the exact reason; nothing is fabricated and nothing
        is applied here.
        """
        raw = str(text or "").strip()
        if not raw:
            return {"route": "none", "status": "blocked", "reason": "empty_request"}
        fast = self.fast_path().handle_text(raw)
        if fast.handled:
            return {
                "route": "fast_path",
                "status": "ok" if fast.ok else "blocked",
                "reason": "" if fast.ok else fast.reason,
                "tool": fast.tool,
                "model_calls": 0,
                "data": fast.data,
            }
        wid = self._resolve_text_workspace(raw, str(workspace_id or ""))
        if not wid:
            return {
                "route": "needs_workspace",
                "status": "blocked",
                "reason": "workspace_required",
                "workspaces": [card.workspace_id for card in self.list_workspaces()],
            }
        try:
            reply = self.generate_patch(wid, raw)
        except GenerationUnavailable as exc:
            return {
                "route": "generation",
                "status": "blocked",
                "reason": exc.code,
                "workspace_id": wid,
                "detail": "No generation model is loaded or configured. Nothing was proposed.",
            }
        except GenerationFailed as exc:
            return {
                "route": "generation",
                "status": "blocked",
                "reason": exc.code,
                "workspace_id": wid,
            }
        except ValueError as exc:
            return {
                "route": "generation",
                "status": "blocked",
                "reason": str(exc) or "invalid_instruction",
                "workspace_id": wid,
            }
        return {"route": "generation", "workspace_id": wid, "reason": "", **reply}

    # -- approval / run (unchanged gating) ---------------------------------

    def approve_inspection(
        self,
        workspace_id: str,
        *,
        user_confirmed: bool,
        allow_dependency_download: bool = False,
    ) -> PocketInspectionCard:
        if not user_confirmed:
            raise PermissionError("Explicit user approval is required before running any imported repository.")
        assessment = self._require(workspace_id)
        if assessment.compatibility.support_level == SupportLevel.UNSUPPORTED:
            raise ValueError(f"Unsupported repository cannot be approved: {assessment.compatibility.reason}")
        updated = self.importer.approve_run(assessment, allow_dependency_download=allow_dependency_download)
        self._assessments[workspace_id] = updated
        return self._to_card(updated)

    def run_workspace(
        self,
        workspace_id: str,
        command: tuple[str, ...],
        *,
        requires_dependency_download: bool = False,
        limits: ResourceLimits | None = None,
    ) -> PocketRunReceipt:
        assessment = self._assessments.get(workspace_id)
        if assessment is None:
            raise KeyError(f"Unknown workspace: {workspace_id}")
        if assessment.compatibility.support_level == SupportLevel.UNSUPPORTED:
            return PocketRunReceipt(
                workspace_id=workspace_id,
                status="denied:unsupported_repo",
                exit_code=None,
                stdout_log="",
                stderr_log=assessment.compatibility.reason,
                duration_seconds=0.0,
                killed_by_switch=False,
                timed_out=False,
            )

        effective_limits = limits or ResourceLimits()
        res: ExecutionResult = self.runner.run(
            ExecutionRequest(
                workspace_path=assessment.workspace_path,
                command=command,
                user_approved=assessment.run_approved_by_user,
                allow_network=False,
                requires_dependency_download=requires_dependency_download,
                dependency_download_approved=assessment.dependency_download_approved,
                limits=effective_limits,
                toolchain=infer_toolchain(command),
            )
        )
        self._record_runner_denied_egress(
            workspace_id,
            {"denied_attempts": res.denied_attempts, "stderr_log": res.stderr_log},
        )
        return PocketRunReceipt(
            workspace_id=workspace_id,
            status=res.status,
            exit_code=res.exit_code,
            stdout_log=res.stdout_log,
            stderr_log=res.stderr_log,
            duration_seconds=res.duration_seconds,
            killed_by_switch=res.killed_by_switch,
            timed_out=res.timed_out,
            network_allowed=res.network_allowed,
            limits={
                "max_cpu_seconds": effective_limits.max_cpu_seconds,
                "max_memory_mb": effective_limits.max_memory_mb,
                "max_wall_seconds": effective_limits.max_wall_seconds,
            },
            isolation_level=res.isolation_level,
            proposed_diffs=tuple(res.proposed_diffs),
            cleanup_ok=res.cleanup_ok,
            network_isolation=res.network_isolation,
            denied_attempts=dict(res.denied_attempts),
        )

    def kill_workspace(self) -> None:
        self.runner.trigger_kill_switch()

    def get_inspection(self, workspace_id: str) -> PocketInspectionCard:
        return self._to_card(self._require(workspace_id))

    def list_workspaces(self) -> list[PocketInspectionCard]:
        return [self._to_card(a) for a in self._assessments.values()]
