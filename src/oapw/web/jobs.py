"""Background jobs for the web app: knowledge imports and the dispatcher, each in its own thread and
event loop, with a live log the page polls."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
import traceback
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

Work = Callable[[Callable[[str], None], threading.Event], Coroutine[Any, Any, Any]]


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "running"            # running | done | failed | cancelled
    started: str = field(default_factory=lambda: dt.datetime.now().isoformat(timespec="seconds"))
    finished: str = ""
    log: deque = field(default_factory=lambda: deque(maxlen=3000))
    result: Any = None
    cancel: threading.Event = field(default_factory=threading.Event)

    def view(self, with_log: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {"id": self.id, "kind": self.kind, "title": self.title, "status": self.status,
             "started": self.started, "finished": self.finished}
        if with_log:
            d["log"] = list(self.log)
        return d


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._n = 0
        self._lock = threading.Lock()

    def start(self, kind: str, title: str, work: Work) -> Job:
        with self._lock:
            self._n += 1
            job = Job(id=f"J{self._n}", kind=kind, title=title)
            self._jobs[job.id] = job

        def log(line: str) -> None:
            job.log.append(f"{dt.datetime.now():%H:%M:%S}  {line}")

        def runner() -> None:
            try:
                job.result = asyncio.run(work(log, job.cancel))
                job.status = "cancelled" if job.cancel.is_set() else "done"
            except Exception as exc:
                job.status = "failed"
                log(f"✗ {type(exc).__name__}: {exc}")
                for line in traceback.format_exc().splitlines()[-6:]:
                    log("   " + line)
            finally:
                job.finished = dt.datetime.now().isoformat(timespec="seconds")

        threading.Thread(target=runner, name=f"oapw-{job.id}", daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def all(self) -> list[Job]:
        return list(reversed(self._jobs.values()))

    def running(self, kind: str | None = None) -> list[Job]:
        return [j for j in self._jobs.values() if j.status == "running" and (kind is None or j.kind == kind)]
