"""Модель задания и общие ошибки ЛР 3."""
from dataclasses import dataclass
from typing import Literal

JobStatus = Literal["pending", "running", "succeeded", "failed", "timed_out", "cancelled"]

@dataclass(frozen=True, slots=True)
class AnalysisJob:
    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    idempotency_key: str
    status: JobStatus
    attempt_no: int
    created_at: str
    updated_at: str
    error: str | None = None

class JobConflict(ValueError):
    pass

class QueueFull(RuntimeError):
    pass

class JobCancelled(Exception):
    pass
