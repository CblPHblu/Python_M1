"""ЛР3: обязательные сценарии исполнителя и хранения."""
from dataclasses import replace
from threading import Event, Lock
from time import sleep, monotonic
import json
import pytest
from school_lab.analyzers import LengthAnalyzer, make_report
from school_lab.hashing import stable_hash, submission_hash
from school_lab.job_models import AnalysisJob, JobConflict, QueueFull
from school_lab.job_runner import ControlledDemoAnalyzer, JobRunner, SyncAdapter
from school_lab.job_store import MemoryJobRepository, SQLiteJobRepository, now
from school_lab.models import AIDeclaration, AnalysisContext, Assignment, Submission


def sample(n=0):
    return Submission(1, f"s{n}", f"student{n}", "a", "2026-10-01T10:00:00+03:00",
                      "Текст", "print(2)", None, AIDeclaration(False, None, None, True))


def context():
    return AnalysisContext(Assignment("a", "", ()))


def adapter(**kwargs):
    return ControlledDemoAnalyzer(LengthAnalyzer(), **kwargs)


def wait_status(store, job_id, status, seconds=2):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if store.get_job(job_id).status == status:
            return
        sleep(.002)
    pytest.fail(f"status {status} not reached; actual={store.get_job(job_id).status}")


@pytest.fixture(params=["memory", "sqlite"])
def repository(request, tmp_path):
    store = MemoryJobRepository() if request.param == "memory" else SQLiteJobRepository(tmp_path / "db.sqlite")
    yield store
    store.close()


def make_job(n=0, key="key"):
    ts=now()
    return AnalysisJob(f"job{n}", f"s{n}", submission_hash(sample(n)), "length",
                       stable_hash(context().config_payload()), key, "pending", 1, ts, ts)


def test_contract_idempotency_conflict_attempts(repository):
    repository.save_submission(sample(0))
    job = make_job()
    assert repository.add_job(job) == job
    assert repository.add_job(replace(job, job_id="new")) == job
    assert repository.attempts("s0", "length", job.config_hash) == 1
    with pytest.raises(JobConflict):
        repository.add_job(replace(job, job_id="new", submission_hash="different"))
    with pytest.raises(JobConflict):
        repository.save_submission(replace(sample(), code="changed"))
    assert repository.get_submission("s0") == sample()


def test_contract_success_requires_report(repository):
    repository.save_submission(sample())
    job = repository.add_job(make_job())
    with pytest.raises(ValueError):
        repository.update(job.job_id, "succeeded")
    assert repository.get_job(job.job_id).status == "pending"
    report=LengthAnalyzer().analyze(sample(), context())
    repository.update(job.job_id, "succeeded", report=report)
    assert repository.get_job(job.job_id).status == "succeeded"
    assert repository.reports("s0") == [report]


def test_rollback_sqlite(tmp_path):
    repo=SQLiteJobRepository(tmp_path / "db.sqlite")
    repo.save_submission(sample())
    repo.add_job(make_job())
    report=LengthAnalyzer().analyze(sample(),context())
    # Дублирование report_id не требуется; PK reports.job_id вызывает ошибку при повторной вставке.
    repo.update("job0", "succeeded", report=report)
    with pytest.raises(Exception):
        repo.update("job0", "succeeded", report=report)
    assert repo.get_job("job0").status == "succeeded"
    assert len(repo.reports("s0")) == 1
    repo.close()


def test_restart_and_recovery(tmp_path):
    db=tmp_path / "state.db"
    repo=SQLiteJobRepository(db)
    repo.save_submission(sample())
    repo.add_job(make_job())
    repo.close()
    again=SQLiteJobRepository(db)
    assert again.get_job("job0").status == "failed"
    assert again.get_job("job0").error == "interrupted by restart"
    assert again.get_submission("s0") == sample()
    again.close()


def test_20_jobs_three_workers_and_collect_errors(repository):
    class CountingAdapter:
        def __init__(self):
            self.running=0
            self.maximum=0
            self.lock=Lock()
        def analyze_controlled(self, submission, ctx, cancel):
            with self.lock:
                self.running+=1
                self.maximum=max(self.maximum,self.running)
            sleep(.005)
            with self.lock:
                self.running-=1
            if submission.submission_id == "s7":
                raise RuntimeError("boom")
            return LengthAnalyzer().analyze(submission,ctx)
    counting=CountingAdapter()
    with JobRunner(repository, concurrency_limit=3, queue_limit=17, timeout=3) as runner:
        jobs=[runner.submit(sample(i),context(), "length",f"k{i}", counting) for i in range(20)]
        runner.wait()
        assert counting.maximum <= 3
        assert sum(repository.get_job(j.job_id).status == "succeeded" for j in jobs) == 19
        assert sum(repository.get_job(j.job_id).status == "failed" for j in jobs) == 1
        assert len(repository.reports("s0")) == 1


def test_full_queue_preserves_submission(repository):
    started=Event(); release=Event()
    with JobRunner(repository, concurrency_limit=1, queue_limit=1, timeout=2) as runner:
        first=runner.submit(sample(),context(),"length","a",adapter(started=started, release=release))
        assert started.wait(1)
        runner.submit(sample(1),context(),"length","b",adapter())
        with pytest.raises(QueueFull):
            runner.submit(sample(2),context(),"length","c",adapter())
        assert repository.get_submission("s2") is None
        assert repository.get_submission("s0") is not None
        release.set()
        runner.wait()


def test_cancel_running(repository):
    started=Event()
    with JobRunner(repository,1,1,2) as runner:
        job=runner.submit(sample(),context(),"length","a",adapter(started=started,release=Event()))
        assert started.wait(1)
        assert runner.cancel(job.job_id)
        runner.wait()
        assert repository.get_job(job.job_id).status == "cancelled"
        assert not repository.reports("s0")


def test_cancel_pending(repository):
    started=Event(); release=Event()
    with JobRunner(repository,1,1,2) as runner:
        job1=runner.submit(sample(),context(),"length","a",adapter(started=started,release=release))
        assert started.wait(1)
        job2=runner.submit(sample(1),context(),"length","b",adapter())
        assert runner.cancel(job2.job_id)
        wait_status(repository,job2.job_id,"cancelled")
        release.set()
        runner.wait()
        assert repository.get_job(job1.job_id).status == "succeeded"


def test_timeout(repository):
    with JobRunner(repository,1,1,.04) as runner:
        job=runner.submit(sample(),context(),"length","a",adapter(release=Event()))
        runner.wait()
        assert repository.get_job(job.job_id).status == "timed_out"


def test_adapter_error(repository):
    with JobRunner(repository,1,1,2) as runner:
        job=runner.submit(sample(),context(),"length","a",adapter(fail=True))
        runner.wait()
        assert repository.get_job(job.job_id).status == "failed"
        assert "Тестовая ошибка" in repository.get_job(job.job_id).error


def test_retry_requires_new_key(repository):
    with JobRunner(repository,1,1,2) as runner:
        old=runner.submit(sample(),context(),"length","old",adapter(fail=True))
        runner.wait()
        repeat=runner.submit(sample(),context(),"length","old",adapter())
        assert repeat.job_id == old.job_id
        fresh=runner.submit(sample(),context(),"length","new",adapter())
        runner.wait()
        assert fresh.attempt_no == 2
        assert repository.get_job(fresh.job_id).status == "succeeded"


def test_success_report_persist_after_restart(tmp_path):
    db=tmp_path / "db.sqlite"
    repo=SQLiteJobRepository(db)
    with JobRunner(repo,1,1,2) as runner:
        job=runner.submit(sample(),context(),"length","k",SyncAdapter(LengthAnalyzer()))
        runner.wait()
        assert repo.get_job(job.job_id).status == "succeeded"
    repo.close()
    again=SQLiteJobRepository(db)
    assert again.get_job(job.job_id).status == "succeeded"
    assert len(again.reports("s0")) == 1
    again.close()


def test_rollback_new_job_when_report_insert_fails(tmp_path):
    import sqlite3
    db = tmp_path / "broken.db"
    repo = SQLiteJobRepository(db)
    repo.save_submission(sample())
    repo.add_job(make_job())
    repo.conn.execute("""CREATE TRIGGER reject_report BEFORE INSERT ON reports
                         BEGIN SELECT RAISE(FAIL, 'test report insert failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        repo.update("job0", "succeeded", report=LengthAnalyzer().analyze(sample(),context()))
    assert repo.get_job("job0").status == "pending"
    assert repo.reports("s0") == []
    repo.close()
