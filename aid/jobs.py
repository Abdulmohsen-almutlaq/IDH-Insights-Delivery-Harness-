"""A tiny in-process job registry for work too slow to hold a request open.

Watch authoring is two model calls and takes minutes. A synchronous POST would
hold a connection for the duration, time out behind any proxy, and give the
browser nothing to show but a spinner it cannot cancel.

This is deliberately not a task queue. There is no broker, no persistence and no
retry: jobs live in this process and die with it, which is honest about what
they are — a foreground action the operator is watching, not scheduled work. A
job lost to a restart costs the price of re-running it, and the *result* (a
draft file on disk) is durable even when the job record is not.

Concurrency is capped at one. Each job spends real money, and a form that
double-submits should not double-charge.
"""

from __future__ import annotations

import threading
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal

JobState = Literal["running", "done", "failed"]

# Completed jobs are kept so a poll that arrives after the work finished still
# finds the result. Bounded, because this dict never gets garbage collected on
# its own and a long-lived server would otherwise accumulate every job it ever ran.
MAX_HISTORY = 50


@dataclass
class Job:
    id: str
    kind: str
    state: JobState = "running"
    started_at: str = ""
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    # Coarse progress for the UI. Not a percentage — the work is two model calls
    # of unpredictable length, and a fake progress bar that stalls at 80% is
    # worse than a label that says what is actually happening.
    stage: str = "queued"

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "stage": self.stage,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result": self.result,
            "error": self.error,
        }


class JobBusy(RuntimeError):
    """A job is already running. Raised instead of queueing, so the caller can
    say so rather than silently charging for a second run."""


class JobRegistry:
    def __init__(self, max_concurrent: int = 1) -> None:
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._lock = threading.Lock()
        self._max_concurrent = max_concurrent

    def running(self) -> list[Job]:
        with self._lock:
            return [j for j in self._jobs.values() if j.state == "running"]

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 10) -> list[Job]:
        with self._lock:
            return [self._jobs[i] for i in reversed(self._order[-limit:]) if i in self._jobs]

    def submit(self, kind: str, work: Callable[[Job], dict[str, Any]]) -> Job:
        """Start `work` on a thread. It receives its own Job so it can set
        `stage` as it goes."""
        with self._lock:
            active = sum(1 for j in self._jobs.values() if j.state == "running")
            if active >= self._max_concurrent:
                raise JobBusy(f"{active} job(s) already running")

            job = Job(id=uuid.uuid4().hex[:12], kind=kind,
                      started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._evict_locked()

        thread = threading.Thread(target=self._run, args=(job, work),
                                  name=f"aid-job-{job.id}", daemon=True)
        thread.start()
        return job

    def _run(self, job: Job, work: Callable[[Job], dict[str, Any]]) -> None:
        try:
            result = work(job)
            job.result = result
            job.state = "done"
        except Exception as exc:                      # noqa: BLE001
            # The traceback goes to the server log; the client gets one line.
            # A stack trace in an HTTP response leaks paths and package versions.
            traceback.print_exc()
            job.error = f"{type(exc).__name__}: {exc}"
            job.state = "failed"
        finally:
            job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            job.stage = job.state

    def _evict_locked(self) -> None:
        while len(self._order) > MAX_HISTORY:
            stale = self._order.pop(0)
            entry = self._jobs.get(stale)
            if entry is not None and entry.state == "running":
                self._order.append(stale)   # never evict live work
                return
            self._jobs.pop(stale, None)


registry = JobRegistry()
