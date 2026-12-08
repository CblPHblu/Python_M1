"""ЛР4: восстановление, ограниченные повторы, SQLite-журнал и решения преподавателя.

Система учебная: не исполняет присланный код и не является многопользовательским API.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import sqlite3
import time
from typing import Callable, Protocol
from uuid import uuid4

from .analyzers import Analyzer, validate_report
from .hashing import stable_hash, submission_hash
from .job_store import load_report, load_submission
from .models import AnalysisContext, AnalysisReport, Submission


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TransientFailure(Exception):
    """Временная недоступность; допустим ограниченный повтор."""


class PermanentFailure(Exception):
    """Неверная схема или недопустимый анализ; повтор не поможет."""


class SimulatedCrash(BaseException):
    """Имитируем внезапный выход процесса; намеренно не ловим как Exception."""


class IdempotencyConflict(ValueError):
    pass


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    backoff_seconds: float = 0.02
    jitter_seconds: float = 0.01

    def __post_init__(self) -> None:
        if self.max_attempts < 1 or self.backoff_seconds < 0 or self.jitter_seconds < 0:
            raise ValueError("Неверные параметры повторов")


class Plugin(Protocol):
    analyzer_id: str
    analyzer_version: str
    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport: ...


class FailingPlugin:
    """Плагин для тестирования постоянных и временных отказов."""
    analyzer_id = "failing"
    analyzer_version = "1.0"

    def __init__(self, mode: str = "transient", fail_count: int = 1) -> None:
        self.mode, self.fail_count, self.calls = mode, fail_count, 0

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        self.calls += 1
        if self.calls <= self.fail_count:
            if self.mode == "permanent":
                raise PermanentFailure("Некорректный формат (демонстрация)")
            raise TransientFailure("Временная недоступность (демонстрация)")
        from .analyzers import make_report
        from .models import Finding
        return make_report(submission, context, self.analyzer_id, self.analyzer_version,
                           (Finding("rubric_feedback", None, (), "Демонстрационный анализатор завершён."),))


class SyntaxAnalyzer:
    """Статическая проверка синтаксиса без исполнения недоверенного кода."""
    analyzer_id = "syntax"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        import ast
        from .analyzers import make_report
        from .models import Finding
        try:
            ast.parse(submission.code)
        except SyntaxError as exc:
            raise PermanentFailure("Код содержит синтаксическую ошибку") from exc
        return make_report(submission, context, self.analyzer_id, self.analyzer_version,
                           (Finding("rubric_feedback", None, (),
                                    "Синтаксис Python корректен; код не исполнялся."),))


class DiagnosticLog:
    """Структурированные события. В журнал не попадают код, токены и текст сдачи."""
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self.events: list[dict] = []

    def write(self, *, correlation_id: str, job_id: str, attempt_no: int,
              status: str, duration_ms: float, error_code: str | None,
              analyzer_version: str) -> None:
        event = dict(timestamp=utc_now(), correlation_id=correlation_id,
                     job_id=job_id, attempt_no=attempt_no, status=status,
                     duration_ms=round(duration_ms, 3), error_code=error_code,
                     analyzer_version=analyzer_version)
        self.events.append(event)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(event, ensure_ascii=False) + "\n")


class ReleaseStore:
    """SQLite. Успех и канонический отчёт коммитятся одной транзакцией."""
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, timeout=10)
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS submissions (
                submission_id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
                submission_id TEXT NOT NULL, submission_hash TEXT NOT NULL,
                analyzer_id TEXT NOT NULL, config_hash TEXT NOT NULL,
                status TEXT NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 0,
                analyzer_version TEXT NOT NULL, context_json TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error_code TEXT,
                FOREIGN KEY(submission_id) REFERENCES submissions(submission_id));
            CREATE TABLE IF NOT EXISTS attempts (
                job_id TEXT NOT NULL, attempt_no INTEGER NOT NULL,
                status TEXT NOT NULL, error_code TEXT, started_at TEXT NOT NULL,
                finished_at TEXT, duration_ms REAL,
                PRIMARY KEY(job_id, attempt_no), FOREIGN KEY(job_id) REFERENCES jobs(job_id));
            CREATE TABLE IF NOT EXISTS reports (
                job_id TEXT PRIMARY KEY, report_id TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL, FOREIGN KEY(job_id) REFERENCES jobs(job_id));
            CREATE TABLE IF NOT EXISTS decisions (
                decision_id TEXT PRIMARY KEY, report_id TEXT NOT NULL,
                teacher_id TEXT NOT NULL, outcome TEXT NOT NULL,
                rationale TEXT NOT NULL, created_at TEXT NOT NULL,
                FOREIGN KEY(report_id) REFERENCES reports(report_id));
        """)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> ReleaseStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def submission(self, submission_id: str) -> Submission | None:
        row = self.conn.execute("SELECT payload FROM submissions WHERE submission_id=?", (submission_id,)).fetchone()
        return load_submission(row[0]) if row else None

    def save_submission(self, submission: Submission) -> None:
        digest = submission_hash(submission)
        old = self.conn.execute("SELECT digest FROM submissions WHERE submission_id=?", (submission.submission_id,)).fetchone()
        if old is not None:
            if old[0] != digest:
                raise IdempotencyConflict("submission_id уже существует с другим содержимым")
            return
        with self.conn:
            self.conn.execute("INSERT INTO submissions VALUES (?,?,?)", (
                submission.submission_id, digest, json.dumps(asdict(submission), ensure_ascii=False)))

    def job(self, job_id: str) -> dict | None:
        self.conn.row_factory = sqlite3.Row
        try:
            row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return dict(row) if row else None
        finally:
            self.conn.row_factory = None

    def by_key(self, key: str) -> dict | None:
        row = self.conn.execute("SELECT job_id FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        return self.job(row[0]) if row else None

    def create_job(self, submission: Submission, context: AnalysisContext,
                   analyzer: Plugin, key: str) -> dict:
        if not key.strip():
            raise ValueError("Нужен непустой idempotency_key")
        self.save_submission(submission)
        digest, config = submission_hash(submission), stable_hash(context.config_payload())
        existing = self.by_key(key)
        if existing:
            if (existing["submission_hash"], existing["analyzer_id"], existing["config_hash"]) != (
                digest, analyzer.analyzer_id, config):
                raise IdempotencyConflict("idempotency_key использован для другой нагрузки")
            return existing
        job_id, timestamp = str(uuid4()), utc_now()
        with self.conn:
            self.conn.execute("""INSERT INTO jobs (
                job_id, idempotency_key, submission_id, submission_hash, analyzer_id,
                config_hash, status, attempt_no, analyzer_version, context_json,
                created_at, updated_at, error_code) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, key, submission.submission_id, digest, analyzer.analyzer_id,
                 config, "pending", 0, analyzer.analyzer_version,
                 json.dumps(asdict(context), ensure_ascii=False), timestamp, timestamp, None))
        return self.job(job_id)  # type: ignore[return-value]

    def context(self, job: dict) -> AnalysisContext:
        from .models import Assignment
        data = json.loads(job["context_json"])
        assignment = data["assignment"]
        return AnalysisContext(Assignment(assignment["assignment_id"],
                               assignment["allowed_template"], tuple(assignment["requirements"])),
                               data["mode"], data["config_version"])

    def start_attempt(self, job_id: str) -> int:
        job = self.job(job_id)
        if not job or job["status"] not in ("pending", "running"):
            raise ValueError("Задание недоступно для запуска")
        number = job["attempt_no"] + 1
        with self.conn:
            self.conn.execute("UPDATE jobs SET attempt_no=?, status='running', updated_at=? WHERE job_id=?",
                              (number, utc_now(), job_id))
            self.conn.execute("INSERT INTO attempts VALUES (?,?, 'running',NULL,?,NULL,NULL)",
                              (job_id, number, utc_now()))
        return number

    def finish_failure(self, job_id: str, attempt: int, code: str, duration_ms: float,
                       final: bool) -> None:
        with self.conn:
            self.conn.execute("""UPDATE attempts SET status='failed', error_code=?, finished_at=?,
                                duration_ms=? WHERE job_id=? AND attempt_no=?""",
                              (code, utc_now(), duration_ms, job_id, attempt))
            self.conn.execute("UPDATE jobs SET status=?, error_code=?, updated_at=? WHERE job_id=?",
                              ("failed" if final else "pending", code, utc_now(), job_id))

    def finish_success(self, job_id: str, attempt: int, report: AnalysisReport, duration_ms: float) -> None:
        job = self.job(job_id)
        if not job:
            raise KeyError(job_id)
        if (report.submission_id, report.submission_hash, report.analyzer_id, report.config_hash) != (
            job["submission_id"], job["submission_hash"], job["analyzer_id"], job["config_hash"]):
            raise ValueError("Отчёт не соответствует заданию")
        # INSERT OR IGNORE не позволяет создать второй канонический отчёт.
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO reports VALUES (?,?,?)",
                              (job_id, report.report_id, json.dumps(asdict(report), ensure_ascii=False)))
            self.conn.execute("""UPDATE attempts SET status='succeeded', finished_at=?,
                                duration_ms=? WHERE job_id=? AND attempt_no=?""",
                              (utc_now(), duration_ms, job_id, attempt))
            self.conn.execute("UPDATE jobs SET status='succeeded', error_code=NULL, updated_at=? WHERE job_id=?",
                              (utc_now(), job_id))

    def report(self, job_id: str) -> AnalysisReport | None:
        row = self.conn.execute("SELECT payload FROM reports WHERE job_id=?", (job_id,)).fetchone()
        return load_report(row[0]) if row else None

    def reports_for_submission(self, submission_id: str) -> list[AnalysisReport]:
        rows = self.conn.execute("""SELECT r.payload FROM reports r JOIN jobs j ON j.job_id=r.job_id
                              WHERE j.submission_id=? ORDER BY j.created_at""", (submission_id,)).fetchall()
        return [load_report(r[0]) for r in rows]

    def recover(self) -> list[str]:
        """После аварии: сохранённый отчёт => success; незавершённое => pending.

        Устаревшая running-попытка остаётся в журнале со статусом interrupted.
        """
        rows = self.conn.execute("SELECT job_id,attempt_no FROM jobs WHERE status IN ('pending','running')").fetchall()
        pending = []
        with self.conn:
            for job_id, number in rows:
                if self.report(job_id) is not None:
                    self.conn.execute("UPDATE jobs SET status='succeeded', updated_at=? WHERE job_id=?",
                                      (utc_now(), job_id))
                else:
                    self.conn.execute("""UPDATE attempts SET status='interrupted',
                        error_code='CRASH', finished_at=? WHERE job_id=? AND status='running'""",
                        (utc_now(), job_id))
                    self.conn.execute("UPDATE jobs SET status='pending', error_code='CRASH', updated_at=? WHERE job_id=?",
                                      (utc_now(), job_id))
                    pending.append(job_id)
        return pending

    def attempt_history(self, job_id: str) -> list[dict]:
        self.conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in self.conn.execute("SELECT * FROM attempts WHERE job_id=? ORDER BY attempt_no", (job_id,))]
        finally:
            self.conn.row_factory = None

    def decision(self, report_id: str, teacher_id: str, outcome: str, rationale: str) -> dict:
        if outcome not in {"no_issue", "needs_clarification", "policy_violation"}:
            raise ValueError("Недопустимый outcome")
        if not teacher_id.strip():
            raise ValueError("teacher_id обязателен")
        if outcome == "policy_violation" and not rationale.strip():
            raise ValueError("При policy_violation требуется rationale")
        if not self.conn.execute("SELECT 1 FROM reports WHERE report_id=?", (report_id,)).fetchone():
            raise KeyError("Отчёт не существует")
        record = dict(decision_id=str(uuid4()), report_id=report_id, teacher_id=teacher_id,
                      outcome=outcome, rationale=rationale, created_at=utc_now())
        with self.conn:
            self.conn.execute("INSERT INTO decisions VALUES (:decision_id,:report_id,:teacher_id,:outcome,:rationale,:created_at)", record)
        return record

    def decisions(self, report_id: str) -> list[dict]:
        self.conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in self.conn.execute("SELECT * FROM decisions WHERE report_id=? ORDER BY created_at, rowid", (report_id,))]
        finally:
            self.conn.row_factory = None

    def feedback(self, submission_id: str, student_id: str) -> list[dict]:
        sub = self.submission(submission_id)
        if sub is None or sub.student_id != student_id:
            raise PermissionError("Нет доступа к этой сдаче")
        # Только разрешённое содержимое: пояснения анализатора и последнее решение человека,
        # без чужих данных, текста программы, служебных кодов и диагностических логов.
        output = []
        for report in self.reports_for_submission(submission_id):
            decisions = self.decisions(report.report_id)
            output.append(dict(report_id=report.report_id,
                analyzer_id=report.analyzer_id, explanations=[f.explanation for f in report.findings],
                teacher_outcome=decisions[-1]["outcome"] if decisions else None))
        return output

    def summary(self) -> dict:
        statuses = dict(self.conn.execute("SELECT status,count(*) FROM jobs GROUP BY status").fetchall())
        attempts = self.conn.execute("SELECT count(*) FROM attempts").fetchone()[0]
        durations = [r[0] for r in self.conn.execute("SELECT duration_ms FROM attempts WHERE duration_ms IS NOT NULL")]
        return dict(statuses=statuses, jobs=sum(statuses.values()), attempts=attempts,
                    retries=max(0, attempts - sum(statuses.values())),
                    total_duration_ms=round(sum(durations), 3),
                    mean_duration_ms=round(sum(durations)/len(durations), 3) if durations else 0)

    def backup(self, destination: str | Path) -> None:
        with sqlite3.connect(str(destination)) as target:
            self.conn.backup(target)


class ReleaseRunner:
    """Синхронный восстанавливаемый CLI-исполнитель: один процесс / один worker."""
    def __init__(self, store: ReleaseStore, registry: dict[str, Callable[[], Plugin]],
                 policy: RetryPolicy | None = None, logger: DiagnosticLog | None = None,
                 *, sleeper: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None) -> None:
        self.store, self.registry = store, registry
        self.policy = policy or RetryPolicy()
        self.logger = logger or DiagnosticLog()
        self.sleeper = sleeper
        self.rng = rng or random.Random(42)

    def submit(self, submission: Submission, context: AnalysisContext, analyzer_id: str, key: str) -> dict:
        if analyzer_id not in self.registry:
            raise PermanentFailure("Анализатор не зарегистрирован")
        analyzer = self.registry[analyzer_id]()
        return self.store.create_job(submission, context, analyzer, key)

    def run(self, job_id: str, *, crash: str | None = None, on_attempt: Callable[[int], None] | None = None) -> dict:
        job = self.store.job(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["status"] in {"succeeded", "failed"}:
            return job
        if job["analyzer_id"] not in self.registry:
            raise PermanentFailure("Анализатор не зарегистрирован")
        submission = self.store.submission(job["submission_id"])
        assert submission is not None
        context = self.store.context(job)
        analyzer = self.registry[job["analyzer_id"]]()
        self.store.recover()
        job = self.store.job(job_id)
        while job["attempt_no"] < self.policy.max_attempts:
            attempt = self.store.start_attempt(job_id)
            if on_attempt:
                on_attempt(attempt)
            start = time.perf_counter()
            correlation_id = job["idempotency_key"]
            try:
                result = analyzer.analyze(submission, context)
                validate_report(result, submission, context)
                if result.analyzer_id != job["analyzer_id"] or result.analyzer_version != job["analyzer_version"]:
                    raise PermanentFailure("Несовместимая версия plugin API")
                if crash == "before_save":
                    raise SimulatedCrash("Crash: after calculation, before save")
                duration = (time.perf_counter() - start) * 1000
                self.store.finish_success(job_id, attempt, result, duration)
                self.logger.write(correlation_id=correlation_id, job_id=job_id, attempt_no=attempt,
                    status="succeeded", duration_ms=duration, error_code=None,
                    analyzer_version=analyzer.analyzer_version)
                if crash == "after_save":
                    raise SimulatedCrash("Crash: after commit, before acknowledgment")
                break
            except (TransientFailure, PermanentFailure, Exception) as exc:
                # PermanentFailure и ошибка контракта не повторяются, transient -- повторяется.
                transient = isinstance(exc, TransientFailure)
                code = "TRANSIENT" if transient else "PERMANENT"
                if isinstance(exc, sqlite3.Error):
                    code, transient = "DEPENDENCY_UNAVAILABLE", True
                final = not transient or attempt >= self.policy.max_attempts
                duration = (time.perf_counter() - start) * 1000
                self.store.finish_failure(job_id, attempt, code, duration, final)
                self.logger.write(correlation_id=correlation_id, job_id=job_id, attempt_no=attempt,
                    status="failed" if final else "retry", duration_ms=duration,
                    error_code=code, analyzer_version=analyzer.analyzer_version)
                if final:
                    break
                delay = self.policy.backoff_seconds * (2 ** (attempt - 1)) + self.rng.uniform(0, self.policy.jitter_seconds)
                self.sleeper(delay)
            job = self.store.job(job_id)
        job = self.store.job(job_id)
        if job and job["status"] == "pending" and job["attempt_no"] >= self.policy.max_attempts:
            with self.store.conn:
                self.store.conn.execute("UPDATE jobs SET status='failed',error_code='ATTEMPTS_EXHAUSTED' WHERE job_id=?", (job_id,))
            job = self.store.job(job_id)
        assert job is not None
        return job

    def resume_all(self) -> list[dict]:
        jobs = self.store.recover()
        for job_id in jobs:
            job = self.store.job(job_id)
            if job and job["attempt_no"] > 0:
                self.logger.write(correlation_id=job["idempotency_key"], job_id=job_id,
                    attempt_no=job["attempt_no"], status="interrupted", duration_ms=0,
                    error_code="CRASH", analyzer_version=job["analyzer_version"])
        return [self.run(jid) for jid in jobs]
