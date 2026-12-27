"""End-to-end Pocket Runtime service (repo clone -> inspect -> report -> approve -> run).

This is the on-phone cloud-code core:
- real Git clone over smart HTTP with history (pure-Python engine, JGit-style)
- archive snapshot kept only as a labelled fallback when Git transport cannot proceed
- persisted clone jobs with checkpoints, pause/resume/stop/take-control
- project index (files/languages/entry points/symbols) rebuilt on clone and edit
- strict tool-call schema, no-model fast path, egress ledger, thermal/battery pacing
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .classifier import SupportLevel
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
    plan_clone,
)
from .importer import ImportAssessment, PocketRepoImporter
from .index import WorkspaceIndexStore, search_index
from .jobs import JobControlError, PocketJob, PocketJobRunner, PocketJobStore
from .pacing import DeviceState, PacingDecision, ThermalPacer, parse_device_state_payload
from .sandbox import ExecutionRequest, ExecutionResult, IsolatedWorkspaceRunner, ResourceLimits
from .tool_schema import PocketToolExecutor, TOOL_SPECS
from .transport import validate_https_target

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
        self._credential_resolver = credential_resolver or resolve_custody_credential
        self._device_state_provider = device_state_provider
        self.pacer = pacer or ThermalPacer()
        self._device_state = DeviceState(source="unknown")
        self._pacing_state: PacingDecision = self.pacer.decide(self._device_state)
        self._sleeper: Callable[[float], None] = time.sleep
        self._assessments: dict[str, ImportAssessment] = {}
        self._clone_meta: dict[str, dict[str, Any]] = {}
        self._fast: FastPathDispatcher | None = None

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
        self.indexes.build_and_save(assessment.workspace_id, assessment.workspace_path)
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
        self.indexes.build_and_save(assessment.workspace_id, assessment.workspace_path)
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
                "branch": plan.get("branch", ""),
                "head": plan.get("head_commit", ""),
                "shallow": bool(fetch_result.get("shallow", False)),
                "depth": depth,
                "job_id": job.job_id,
                "counts": fetch_result.get("counts", {}),
                "checked_out_files": checkout_result.get("files", 0),
                "skipped_entries": len(checkout_result.get("skipped", []) or []),
            }
            index = self.indexes.build_and_save(workspace_id, final)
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
                if k in ("url", "depth", "branch", "workspace_id", "pacing")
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

    # -- project index -----------------------------------------------------

    def workspace_index(self, workspace_id: str, *, rebuild: bool = False) -> dict[str, Any]:
        assessment = self._require(workspace_id)
        if not rebuild:
            loaded = self.indexes.load(workspace_id)
            if loaded is not None:
                return loaded
        return self.indexes.build_and_save(workspace_id, assessment.workspace_path)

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
        index = self.workspace_index(workspace_id)
        return search_index(index, query, limit=limit)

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
        needle = query.strip().lower()
        if not needle:
            raise ValueError("search_query_required")
        hits: list[str] = []
        for rel in self.list_files(workspace_id, limit=1000):
            try:
                text, _ = self.read_file(workspace_id, rel, max_bytes=256 * 1024)
            except (OSError, ValueError):
                continue
            if needle in text.lower():
                hits.append(rel)
                if len(hits) >= max(1, min(limit, 200)):
                    break
        return hits

    def preview_edit(self, workspace_id: str, relative_path: str, replacement: str) -> tuple[str, str, str]:
        old, old_sha = self.read_file(workspace_id, relative_path)
        if len(replacement.encode("utf-8")) > 512 * 1024:
            raise ValueError("replacement_too_large")
        diff = "".join(difflib.unified_diff(
            old.splitlines(keepends=True), replacement.splitlines(keepends=True),
            fromfile=f"a/{relative_path}", tofile=f"b/{relative_path}",
        ))
        new_sha = hashlib.sha256(replacement.encode("utf-8")).hexdigest()
        return old_sha, new_sha, diff[:128 * 1024]

    def apply_edit(
        self, workspace_id: str, relative_path: str, replacement: str,
        *, expected_sha256: str, user_confirmed: bool,
    ) -> str:
        if not user_confirmed:
            raise PermissionError("explicit_edit_approval_required")
        assessment, path = self._file_path(workspace_id, relative_path)
        old, actual_sha = self.read_file(workspace_id, relative_path)
        if actual_sha != expected_sha256:
            raise RuntimeError("edit_conflict_file_changed_since_preview")
        del old
        payload = replacement.encode("utf-8")
        if len(payload) > 512 * 1024:
            raise ValueError("replacement_too_large")
        fd, tmp_name = tempfile.mkstemp(prefix=".jumi-edit-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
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
        self.indexes.build_and_save(workspace_id, updated.workspace_path)
        return hashlib.sha256(payload).hexdigest()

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

    def set_device_state(self, thermal_status: Any, battery_percent: Any, charging: Any) -> dict[str, Any]:
        state = parse_device_state_payload(thermal_status, battery_percent, charging)
        if state.source != "android_host":
            return {"ok": False, "reason": "invalid_device_state", **self.pacing_state()}
        self._device_state = state
        self._pacing_state = self.pacer.decide(state)
        return {"ok": True, **self.pacing_state()}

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

    # -- no-model fast path / strict tool executor --------------------------

    def _tool_handlers(self) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "pocket_list_files": lambda a: {"files": self.list_files(a["workspace_id"])},
            "pocket_read_file": lambda a: dict(
                zip(("content", "sha256"), self.read_file(a["workspace_id"], a["relative_path"]))
            ),
            "pocket_search_files": lambda a: {
                "files": self.search_files(a["workspace_id"], a["query"])
            },
            "pocket_git_log": lambda a: {
                "commits": self.git_log(a["workspace_id"], limit=a.get("limit", 50))
            },
            "pocket_git_branches": lambda a: self.git_branches(a["workspace_id"]),
            "pocket_git_status": lambda a: self.git_status(a["workspace_id"]),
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
            )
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
        )

    def kill_workspace(self) -> None:
        self.runner.trigger_kill_switch()

    def get_inspection(self, workspace_id: str) -> PocketInspectionCard:
        return self._to_card(self._require(workspace_id))

    def list_workspaces(self) -> list[PocketInspectionCard]:
        return [self._to_card(a) for a in self._assessments.values()]
