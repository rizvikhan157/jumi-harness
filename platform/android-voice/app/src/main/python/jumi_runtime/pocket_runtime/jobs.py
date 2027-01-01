"""Persisted Pocket job state: checkpoints, pause/resume/stop/take-control.

Android can kill the app at any time.  Every step result is checkpointed to
an atomic JSON file under the app-private workspace root, so a new service
instance after the kill resumes from the last completed step instead of
starting over.  Completed steps are never re-run, step functions are written
to be idempotent, and control changes (pause / stop / take_control) are
re-read from disk before each step so another caller can stop the job.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

TERMINAL_STATES = frozenset({"completed", "failed", "stopped"})
ACTIVE_STATES = frozenset({"queued", "running", "paused"})


class JobControlError(RuntimeError):
    pass


class JobPaused(Exception):
    """Raised by a step when the job must pause (e.g. thermal/battery gate)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SimulatedAppKill(BaseException):
    """Test hook modelling Android killing the process mid-job.

    It deliberately derives from BaseException so ordinary ``except Exception``
    cleanup paths do not run: the persisted state must look like an abrupt kill.
    """


@dataclass
class PocketJob:
    job_id: str
    kind: str
    workspace_id: str
    state: str
    steps: list[str]
    completed_steps: list[str] = field(default_factory=list)
    step_results: dict[str, Any] = field(default_factory=dict)
    step_attempts: dict[str, int] = field(default_factory=dict)
    control: str = "auto"
    control_owner: str = "jumi"
    pause_reason: str = ""
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    created_ts: float = 0.0
    updated_ts: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def next_step(self) -> str | None:
        for step in self.steps:
            if step not in self.completed_steps:
                return step
        return None


class PocketJobStore:
    """Atomic JSON job store in the app-private directory (no SQLite needed)."""

    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir).resolve()
        self.jobs_dir = self.root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, job_id: str) -> Path:
        if not job_id or any(ch not in "0123456789abcdef-" for ch in job_id):
            raise JobControlError("invalid_job_id")
        target = (self.jobs_dir / f"{job_id}.json").resolve()
        if not target.is_relative_to(self.jobs_dir):
            raise JobControlError("invalid_job_id")
        return target

    def save(self, job: PocketJob) -> None:
        job.updated_ts = time.time()
        path = self._path(job.job_id)
        payload = json.dumps(job.as_dict(), sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-job-", dir=str(self.jobs_dir))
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

    def create(
        self,
        kind: str,
        steps: list[str],
        *,
        workspace_id: str = "",
        meta: dict[str, Any] | None = None,
    ) -> PocketJob:
        now = time.time()
        job = PocketJob(
            job_id=uuid.uuid4().hex[:16],
            kind=kind,
            workspace_id=workspace_id,
            state="queued",
            steps=list(steps),
            meta=dict(meta or {}),
            created_ts=now,
            updated_ts=now,
        )
        self.save(job)
        return job

    def get(self, job_id: str) -> PocketJob:
        path = self._path(job_id)
        if not path.is_file():
            raise KeyError("unknown_job")
        data = json.loads(path.read_text(encoding="utf-8"))
        return PocketJob(**data)

    def all_jobs(self) -> list[PocketJob]:
        out: list[PocketJob] = []
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                out.append(PocketJob(**json.loads(path.read_text(encoding="utf-8"))))
            except (ValueError, TypeError):
                continue
        out.sort(key=lambda j: j.created_ts)
        return out

    def by_workspace(self, workspace_id: str) -> list[PocketJob]:
        return [j for j in self.all_jobs() if j.workspace_id == workspace_id]

    def latest_for_workspace(self, workspace_id: str) -> PocketJob | None:
        jobs = self.by_workspace(workspace_id)
        return jobs[-1] if jobs else None

    # -- control transitions ----------------------------------------------

    def request_pause(self, job_id: str, *, reason: str = "user_pause") -> PocketJob:
        job = self.get(job_id)
        if job.state in TERMINAL_STATES:
            raise JobControlError("job_already_finished")
        if job.state != "paused":
            job.state = "paused"
            job.pause_reason = reason
            self.save(job)
        return job

    def request_stop(self, job_id: str) -> PocketJob:
        job = self.get(job_id)
        if job.state not in TERMINAL_STATES:
            job.state = "stopped"
            job.pause_reason = ""
            self.save(job)
        return job

    def request_resume(self, job_id: str) -> PocketJob:
        job = self.get(job_id)
        if job.state in TERMINAL_STATES:
            raise JobControlError("job_already_finished")
        if job.control == "user":
            raise JobControlError("user_took_control")
        if job.state in ("paused", "running", "queued"):
            job.state = "queued"
            job.pause_reason = ""
            self.save(job)
        return job

    def take_control(self, job_id: str) -> PocketJob:
        job = self.get(job_id)
        if job.state in TERMINAL_STATES:
            return job
        job.control = "user"
        job.control_owner = "user"
        job.state = "paused"
        job.pause_reason = "user_took_control"
        self.save(job)
        return job

    def release_control(self, job_id: str) -> PocketJob:
        job = self.get(job_id)
        job.control = "auto"
        job.control_owner = "jumi"
        if job.state == "paused" and job.pause_reason == "user_took_control":
            job.state = "queued"
            job.pause_reason = ""
        self.save(job)
        return job


StepFn = Callable[[PocketJob], Any]
BeforeStepFn = Callable[[PocketJob, str], str | None]


class PocketJobRunner:
    """Runs a stored job's remaining steps with checkpointing."""

    def __init__(self, store: PocketJobStore) -> None:
        self.store = store

    def run(
        self,
        job_id: str,
        step_fns: dict[str, StepFn],
        *,
        before_step: BeforeStepFn | None = None,
    ) -> PocketJob:
        job = self.store.get(job_id)
        if job.state in TERMINAL_STATES:
            return job
        if job.control == "user" or job.state == "paused":
            return job
        job.state = "running"
        job.error = ""
        self.store.save(job)
        for step in job.steps:
            job = self.store.get(job_id)
            if job.state == "stopped":
                return job
            if job.control == "user":
                job.state = "paused"
                job.pause_reason = "user_took_control"
                self.store.save(job)
                return job
            if job.state == "paused":
                return job
            if job.state in TERMINAL_STATES:
                return job
            if step in job.completed_steps:
                continue
            if before_step is not None:
                gate = before_step(job, step)
                if gate == "pause":
                    job = self.store.get(job_id)
                    if job.state not in TERMINAL_STATES:
                        job.state = "paused"
                        if not job.pause_reason:
                            job.pause_reason = "pacing"
                        self.store.save(job)
                    return self.store.get(job_id)
                if gate == "stop":
                    job = self.store.get(job_id)
                    job.state = "stopped"
                    job.error = "pacing_stop"
                    self.store.save(job)
                    return job
            fn = step_fns.get(step)
            if fn is None:
                job.state = "failed"
                job.error = f"missing_step:{step}"
                self.store.save(job)
                return job
            job = self.store.get(job_id)
            job.step_attempts[step] = int(job.step_attempts.get(step, 0)) + 1
            self.store.save(job)
            try:
                result = fn(job)
            except SimulatedAppKill:
                raise
            except JobPaused as exc:
                job = self.store.get(job_id)
                if job.state in TERMINAL_STATES:
                    return job
                job.state = "paused"
                job.pause_reason = exc.reason
                self.store.save(job)
                return job
            except Exception as exc:  # noqa: BLE001 - persist fail-closed state
                job = self.store.get(job_id)
                code = getattr(exc, "code", None) or type(exc).__name__
                if job.state == "stopped":
                    job.error = str(code)
                    self.store.save(job)
                    return job
                if job.state == "paused" or job.control == "user":
                    job.error = str(code)
                    self.store.save(job)
                    return job
                job.state = "failed"
                job.error = str(code)
                self.store.save(job)
                return job
            job = self.store.get(job_id)
            if step not in job.completed_steps:
                job.completed_steps.append(step)
            job.step_results[step] = result if isinstance(result, dict) else {"ok": True}
            self.store.save(job)
        job = self.store.get(job_id)
        if job.state not in ("paused", "stopped", "failed"):
            job.state = "completed"
            self.store.save(job)
        return job
