"""Office executor boundary. Native sessions never migrate across backends."""
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol, Iterator
import threading


@dataclass(frozen=True)
class NativeSession:
    executor: str
    project: str
    session_id: str


@dataclass(frozen=True)
class ExecutionTask:
    task_id: str
    project: Path
    prompt: str
    trusted_project: str
    timeout: float = 120.0
    resume: Optional[NativeSession] = None


@dataclass(frozen=True)
class ExecutionEvent:
    task_id: str
    kind: str
    data: dict


class Executor(Protocol):
    def run(self, task: ExecutionTask, cancel: threading.Event) -> Iterator[ExecutionEvent]: ...
