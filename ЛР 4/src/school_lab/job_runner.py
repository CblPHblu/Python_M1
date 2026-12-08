"""Ограниченный executor, управляемые отмена и тайм-аут."""
from __future__ import annotations
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event, RLock, Timer
from uuid import uuid4
from typing import Callable, Protocol
from .analyzers import Analyzer, validate_report
from .hashing import stable_hash, submission_hash
from .job_models import AnalysisJob, JobCancelled, QueueFull
from .job_store import JobRepository, now
from .models import AnalysisContext, AnalysisReport, Submission


class CooperativeAnalyzer(Protocol):
    def analyze_controlled(self, submission: Submission, context: AnalysisContext,
                           cancel: Event) -> AnalysisReport: ...


class SyncAdapter:
    """Адаптер синхронного analyze из ЛР1; для CPU-зависания гарантированной остановки нет."""
    def __init__(self, analyzer: Analyzer) -> None:
        self.analyzer = analyzer

    def analyze_controlled(self, submission: Submission, context: AnalysisContext,
                           cancel: Event) -> AnalysisReport:
        if cancel.is_set():
            raise JobCancelled("Отменено до начала анализа")
        return self.analyzer.analyze(submission, context)


@dataclass
class _Task:
    future: Future[None]
    cancel: Event
    timeout: Event
    timer: Timer


class JobRunner:
    """Синхронный API; пул потоков ограничен, очередь тоже.

    Политика collect-errors: ошибка одной задачи не отменяет остальные.
    Для остановки *во время* работы адаптер должен проверять cancel.
    """
    def __init__(self, store: JobRepository, concurrency_limit: int = 3,
                 queue_limit: int = 5, timeout: float = 2.0) -> None:
        if concurrency_limit < 1 or queue_limit < 0 or timeout <= 0:
            raise ValueError("Неверные ограничения исполнителя")
        self.store = store
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.timeout = timeout
        self._pool = ThreadPoolExecutor(max_workers=concurrency_limit)
        self._lock = RLock()
        self._tasks: dict[str, _Task] = {}
        self._admitted = 0
        self._closed = False

    def submit(self, submission: Submission, context: AnalysisContext, analyzer_id: str,
               key: str, adapter: CooperativeAnalyzer) -> AnalysisJob:
        if not key.strip():
            raise ValueError("idempotency_key обязателен")
        digest, config = submission_hash(submission), stable_hash(context.config_payload())
        with self._lock:
            old = self.store.by_key(key)
            if old is not None:
                if (old.submission_hash, old.analyzer_id, old.config_hash) != (digest, analyzer_id, config):
                    from .job_models import JobConflict
                    raise JobConflict("Повтор ключа с другой нагрузкой")
                return old
            if self._closed:
                raise RuntimeError("Исполнитель закрыт")
            if self._admitted >= self.concurrency_limit + self.queue_limit:
                raise QueueFull("Очередь исполнителя заполнена")
            self.store.save_submission(submission)
            ts = now()
            job = AnalysisJob(str(uuid4()), submission.submission_id, digest, analyzer_id,
                              config, key, "pending", self.store.attempts(submission.submission_id,
                              analyzer_id, config) + 1, ts, ts)
            self.store.add_job(job)
            self._admitted += 1
            cancel, timed_out = Event(), Event()
            timer = Timer(self.timeout, lambda: (timed_out.set(), cancel.set()))
            try:
                future = self._pool.submit(self._run, job.job_id, submission, context, adapter,
                                           cancel, timed_out)
            except BaseException:
                self._admitted -= 1
                self.store.update(job.job_id, "failed", "executor rejected task")
                raise
            self._tasks[job.job_id] = _Task(future, cancel, timed_out, timer)
            timer.start()
            future.add_done_callback(lambda f, job_id=job.job_id: self._done(job_id, f))
            return job

    def _run(self, job_id: str, submission: Submission, context: AnalysisContext,
             adapter: CooperativeAnalyzer, cancel: Event, timed_out: Event) -> None:
        try:
            if cancel.is_set():
                raise JobCancelled("Отменено до старта")
            self.store.update(job_id, "running")
            report = adapter.analyze_controlled(submission, context, cancel)
            if timed_out.is_set():
                self.store.update(job_id, "timed_out", "timeout")
            elif cancel.is_set():
                self.store.update(job_id, "cancelled", "cancelled")
            else:
                validate_report(report, submission, context)
                self.store.update(job_id, "succeeded", report=report)
        except JobCancelled:
            self.store.update(job_id, "timed_out" if timed_out.is_set() else "cancelled",
                              "timeout" if timed_out.is_set() else "cancelled")
        except Exception as exc:
            self.store.update(job_id, "timed_out" if timed_out.is_set() else "cancelled" if cancel.is_set() else "failed",
                              "timeout" if timed_out.is_set() else "cancelled" if cancel.is_set() else str(exc))

    def _done(self, job_id: str, future: Future[None]) -> None:
        # Если future.cancel() сработал, _run не запускался вообще.
        if future.cancelled():
            self.store.update(job_id, "cancelled", "cancelled before start")
        with self._lock:
            task = self._tasks.pop(job_id, None)
            self._admitted -= 1
        if task:
            task.timer.cancel()

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(job_id)
            if task is None:
                return False
            task.cancel.set()
            task.future.cancel()
            return True

    def status(self, job_id: str) -> AnalysisJob | None:
        return self.store.get_job(job_id)

    def wait(self) -> None:
        with self._lock:
            futures = [t.future for t in self._tasks.values()]
        for f in futures:
            try:
                f.result()
            except Exception:
                pass

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            tasks = list(self._tasks.values())
        # Не бросаем работающий поток: просим завершиться кооперативно.
        for t in tasks:
            if not t.future.done():
                t.cancel.set()
        self._pool.shutdown(wait=True, cancel_futures=False)

    def __enter__(self) -> JobRunner:
        return self

    def __exit__(self, *_: object) -> None:
        self.shutdown()


class ControlledDemoAnalyzer:
    """Тестовый адаптер: успех, ошибка или удержание через Event.wait."""
    def __init__(self, analyzer: Analyzer, delay: float = 0.0, fail: bool = False,
                 started: Event | None = None, release: Event | None = None) -> None:
        self.analyzer, self.delay, self.fail = analyzer, delay, fail
        self.started, self.release = started, release

    def analyze_controlled(self, submission: Submission, context: AnalysisContext,
                           cancel: Event) -> AnalysisReport:
        if self.started:
            self.started.set()
        if self.release is not None:
            while not self.release.wait(0.005):
                if cancel.is_set():
                    raise JobCancelled("cancelled")
        elif self.delay:
            from time import monotonic
            end = monotonic() + self.delay
            while monotonic() < end:
                if cancel.wait(0.005):
                    raise JobCancelled("cancelled")
        if cancel.is_set():
            raise JobCancelled("cancelled")
        if self.fail:
            raise RuntimeError("Тестовая ошибка анализатора")
        return self.analyzer.analyze(submission, context)
