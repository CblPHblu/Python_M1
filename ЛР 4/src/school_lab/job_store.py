"""Хранение в памяти и SQLite. Завершение job и запись отчёта атомарны."""
from __future__ import annotations
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import RLock
from functools import wraps
from typing import Protocol
from .hashing import submission_hash
from .job_models import AnalysisJob, JobConflict
from .models import AIDeclaration, AnalysisReport, Evidence, Finding, Submission


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_submission(raw: str) -> Submission:
    data = json.loads(raw)
    data["ai_declaration"] = AIDeclaration(**data["ai_declaration"])
    return Submission(**data)


def load_report(raw: str) -> AnalysisReport:
    data = json.loads(raw)
    data["findings"] = tuple(Finding(f["kind"], f["score"],
        tuple(Evidence(**e) for e in f["evidence"]), f["explanation"])
        for f in data["findings"])
    return AnalysisReport(**data)


class JobRepository(Protocol):
    def save_submission(self, submission: Submission) -> None: ...
    def get_submission(self, submission_id: str) -> Submission | None: ...
    def by_key(self, key: str) -> AnalysisJob | None: ...
    def add_job(self, job: AnalysisJob) -> AnalysisJob: ...
    def get_job(self, job_id: str) -> AnalysisJob | None: ...
    def update(self, job_id: str, status: str, error: str | None = None,
               report: AnalysisReport | None = None) -> AnalysisJob: ...
    def reports(self, submission_id: str) -> list[AnalysisReport]: ...
    def attempts(self, submission_id: str, analyzer_id: str, config_hash: str) -> int: ...
    def close(self) -> None: ...


def verify_same(old: AnalysisJob, new: AnalysisJob) -> None:
    if (old.submission_hash, old.analyzer_id, old.config_hash) != (
        new.submission_hash, new.analyzer_id, new.config_hash):
        raise JobConflict("idempotency_key уже использован для другой нагрузки")


class MemoryJobRepository:
    def __init__(self) -> None:
        self.submissions: dict[str, Submission] = {}
        self.jobs: dict[str, AnalysisJob] = {}
        self.keys: dict[str, str] = {}
        self.results: dict[str, AnalysisReport] = {}

    def save_submission(self, submission: Submission) -> None:
        old = self.submissions.get(submission.submission_id)
        if old is not None and submission_hash(old) != submission_hash(submission):
            raise JobConflict("Конфликт submission_id")
        self.submissions[submission.submission_id] = submission

    def get_submission(self, submission_id: str) -> Submission | None:
        return self.submissions.get(submission_id)

    def by_key(self, key: str) -> AnalysisJob | None:
        job_id = self.keys.get(key)
        return self.jobs.get(job_id) if job_id else None

    def add_job(self, job: AnalysisJob) -> AnalysisJob:
        old = self.by_key(job.idempotency_key)
        if old:
            verify_same(old, job)
            return old
        self.jobs[job.job_id] = job
        self.keys[job.idempotency_key] = job.job_id
        return job

    def get_job(self, job_id: str) -> AnalysisJob | None:
        return self.jobs.get(job_id)

    def update(self, job_id: str, status: str, error: str | None = None,
               report: AnalysisReport | None = None) -> AnalysisJob:
        if status == "succeeded" and report is None:
            raise ValueError("Успешное задание требует отчёт")
        old = self.jobs[job_id]
        if report is not None and (report.submission_id != old.submission_id or
                                    report.submission_hash != old.submission_hash or
                                    report.analyzer_id != old.analyzer_id or
                                    report.config_hash != old.config_hash):
            raise ValueError("Отчёт не соответствует заданию")
        updated = replace(old, status=status, updated_at=now(), error=error)
        self.jobs[job_id] = updated
        if report is not None:
            self.results[job_id] = report
        return updated

    def reports(self, submission_id: str) -> list[AnalysisReport]:
        return [r for r in self.results.values() if r.submission_id == submission_id]

    def attempts(self, submission_id: str, analyzer_id: str, config_hash: str) -> int:
        return sum(j.submission_id == submission_id and j.analyzer_id == analyzer_id
                   and j.config_hash == config_hash for j in self.jobs.values())

    def close(self) -> None:
        pass


class SQLiteJobRepository:
    def __init__(self, path: str | Path) -> None:
        self._lock = RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS submissions (id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE,
              submission_id TEXT NOT NULL, submission_hash TEXT NOT NULL,
              analyzer_id TEXT NOT NULL, config_hash TEXT NOT NULL,
              status TEXT NOT NULL, attempt_no INTEGER NOT NULL,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT,
              FOREIGN KEY(submission_id) REFERENCES submissions(id));
            CREATE TABLE IF NOT EXISTS reports (
              job_id TEXT PRIMARY KEY, submission_id TEXT NOT NULL, payload TEXT NOT NULL,
              FOREIGN KEY(job_id) REFERENCES jobs(id));
        """)
        # После аварийного выхода незавершённые попытки нельзя выдавать за успешные.
        with self.conn:
            self.conn.execute("UPDATE jobs SET status='failed', error='interrupted by restart', updated_at=? WHERE status IN ('pending','running')", (now(),))

    def save_submission(self, submission: Submission) -> None:
        digest = submission_hash(submission)
        with self.conn:
            old = self.conn.execute("SELECT digest FROM submissions WHERE id=?", (submission.submission_id,)).fetchone()
            if old:
                if old[0] != digest:
                    raise JobConflict("Конфликт submission_id")
                return
            self.conn.execute("INSERT INTO submissions VALUES (?,?,?)", (
                submission.submission_id, digest, json.dumps(asdict(submission), ensure_ascii=False)))

    def get_submission(self, submission_id: str) -> Submission | None:
        row = self.conn.execute("SELECT payload FROM submissions WHERE id=?", (submission_id,)).fetchone()
        return load_submission(row[0]) if row else None

    def _job(self, row: tuple | None) -> AnalysisJob | None:
        return AnalysisJob(*row) if row else None

    def by_key(self, key: str) -> AnalysisJob | None:
        return self._job(self.conn.execute("SELECT id, submission_id, submission_hash, analyzer_id, config_hash, key, status, attempt_no, created_at, updated_at, error FROM jobs WHERE key=?", (key,)).fetchone())

    def add_job(self, job: AnalysisJob) -> AnalysisJob:
        old = self.by_key(job.idempotency_key)
        if old:
            verify_same(old, job)
            return old
        try:
            with self.conn:
                self.conn.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                    job.job_id, job.idempotency_key, job.submission_id, job.submission_hash,
                    job.analyzer_id, job.config_hash, job.status, job.attempt_no,
                    job.created_at, job.updated_at, job.error))
        except sqlite3.IntegrityError:
            old = self.by_key(job.idempotency_key)
            if old:
                verify_same(old, job)
                return old
            raise
        return job

    def get_job(self, job_id: str) -> AnalysisJob | None:
        return self._job(self.conn.execute("SELECT id, submission_id, submission_hash, analyzer_id, config_hash, key, status, attempt_no, created_at, updated_at, error FROM jobs WHERE id=?", (job_id,)).fetchone())

    def update(self, job_id: str, status: str, error: str | None = None,
               report: AnalysisReport | None = None) -> AnalysisJob:
        if status == "succeeded" and report is None:
            raise ValueError("Успешное задание требует отчёт")
        old = self.get_job(job_id)
        if old is None:
            raise KeyError(job_id)
        if report is not None and (report.submission_id != old.submission_id or
                                    report.submission_hash != old.submission_hash or
                                    report.analyzer_id != old.analyzer_id or
                                    report.config_hash != old.config_hash):
            raise ValueError("Отчёт не соответствует заданию")
        # Один commit на статус и отчёт; ошибка вставки откатывает оба изменения.
        with self.conn:
            self.conn.execute("UPDATE jobs SET status=?, error=?, updated_at=? WHERE id=?", (status, error, now(), job_id))
            if report is not None:
                self.conn.execute("INSERT INTO reports VALUES (?,?,?)", (
                    job_id, report.submission_id, json.dumps(asdict(report), ensure_ascii=False)))
        return self.get_job(job_id)  # type: ignore[return-value]

    def reports(self, submission_id: str) -> list[AnalysisReport]:
        rows = self.conn.execute("SELECT payload FROM reports WHERE submission_id=? ORDER BY rowid", (submission_id,)).fetchall()
        return [load_report(r[0]) for r in rows]

    def attempts(self, submission_id: str, analyzer_id: str, config_hash: str) -> int:
        return self.conn.execute("SELECT count(*) FROM jobs WHERE submission_id=? AND analyzer_id=? AND config_hash=?", (
            submission_id, analyzer_id, config_hash)).fetchone()[0]

    def close(self) -> None:
        self.conn.close()


# Один SQLite connection используется несколькими worker-потоками;
# блокировка охватывает целиком каждый публичный метод, включая транзакцию.
def _synchronized(fn):
    @wraps(fn)
    def inner(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return inner

for _method in ("save_submission", "get_submission", "by_key", "add_job", "get_job",
                "update", "reports", "attempts", "close"):
    setattr(SQLiteJobRepository, _method, _synchronized(getattr(SQLiteJobRepository, _method)))
