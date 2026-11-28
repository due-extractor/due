"""Background runs started from the UI (UI_WIREFRAMES §10).

Each run gets its own thread and event loop, so a slow lake write never stalls the web server. The
runner's progress callback appends small events to the job; the live page streams them with
server-sent events.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from due.errors import DueError, ExitCode
from due.run.runner import RunResult, run_project
from due.spec.loader import LoadedProject


@dataclass
class Job:
    id: str
    label: str
    started_at: str
    events: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None
    done: bool = False
    exit_code: int | None = None
    error: str | None = None
    units: list[dict[str, Any]] = field(default_factory=list)

    def add(self, event: dict[str, Any]) -> None:
        event = {**event, "at": datetime.now(UTC).strftime("%H:%M:%S")}
        if event.get("event") == "run.started":
            self.run_id = str(event.get("run_id"))
        self.events.append(event)  # list.append is atomic under the GIL; readers copy by index


class Jobs:
    def __init__(self, keep: int) -> None:
        self.keep = keep
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def by_run(self, run_id: str) -> Job | None:
        return next((j for j in self._jobs.values() if j.run_id == run_id), None)

    def active(self) -> list[Job]:
        return [j for j in self._jobs.values() if not j.done]

    def _trim(self) -> None:
        finished = [j for j in self._jobs.values() if j.done]
        for job in finished[: max(len(finished) - self.keep, 0)]:
            del self._jobs[job.id]

    def start(
        self,
        load: Callable[[], LoadedProject],
        selection: Sequence[str] | None,
        *,
        label: str,
        retry_of: str | None = None,
        transport: Any = None,
    ) -> Job:
        job = Job(uuid.uuid4().hex, label, datetime.now(UTC).isoformat())
        with self._lock:
            self._trim()
            self._jobs[job.id] = job

        def work() -> None:
            try:
                project = load()
                result: RunResult = asyncio.run(
                    run_project(
                        project,
                        selection,
                        retry_of=retry_of,
                        progress=job.add,
                        transport=transport,
                        notify_transport=transport,
                    )
                )
                job.exit_code = result.exit_code
                job.units = [
                    {"source": u.source, "stream": u.stream, "partition": u.partition, "window": u.window,
                     "status": u.status, "error": u.error, "counts": dict(u.counts or {})}
                    for u in result.units
                ]  # fmt: skip
            except DueError as exc:
                job.error = str(exc)
                job.exit_code = ExitCode.CONFIG
            except Exception as exc:  # the UI must report, not swallow, an unexpected failure
                job.error = f"{type(exc).__name__}: {exc}"
                job.exit_code = ExitCode.FAILED
            finally:
                job.done = True
                job.add({"event": "job.done", "exit_code": job.exit_code, "error": job.error})

        threading.Thread(target=work, name=f"due-ui-run-{job.id}", daemon=True).start()
        return job
