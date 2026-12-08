"""Контрактные и интеграционные тесты финального учебного релиза."""
from dataclasses import replace
import json
from pathlib import Path
import random
import sqlite3
import pytest
from school_lab.analyzers import LengthAnalyzer, TemplateAnalyzer
from school_lab.lr4_service import (
    ReleaseStore, ReleaseRunner, RetryPolicy, DiagnosticLog, TransientFailure, SyntaxAnalyzer,
    PermanentFailure, FailingPlugin, SimulatedCrash, IdempotencyConflict,
)
from school_lab.models import AnalysisContext, Assignment, AIDeclaration, Submission


def sample(n: int = 1) -> Submission:
    return Submission(1, f"s-{n}", f"student-{n}", "a-1", "2026-10-29T11:00:00+03:00",
                      "Отчёт\nготов", "def solve():\n    return 3", None,
                      AIDeclaration(False, None, None, True))


def context() -> AnalysisContext:
    return AnalysisContext(Assignment("a-1", "def solve():", ("Решение",)))


def registry() -> dict:
    return {"length": LengthAnalyzer, "template": TemplateAnalyzer}


def setup(tmp_path: Path):
    store = ReleaseStore(tmp_path / "release.sqlite3")
    log = DiagnosticLog(tmp_path / "events.jsonl")
    runner = ReleaseRunner(store, registry(), RetryPolicy(3, 0, 0), log, sleeper=lambda _: None)
    return store, runner, log


def test_success_and_restart(tmp_path):
    store, runner, _ = setup(tmp_path)
    job = runner.submit(sample(), context(), "length", "key-1")
    assert runner.run(job["job_id"])["status"] == "succeeded"
    report_id = store.report(job["job_id"]).report_id
    store.close()
    with ReleaseStore(tmp_path / "release.sqlite3") as new:
        assert new.report(job["job_id"]).report_id == report_id
        assert new.recover() == []
        assert new.job(job["job_id"])["status"] == "succeeded"


def test_idempotent_key_and_conflict(tmp_path):
    store, runner, _ = setup(tmp_path)
    first = runner.submit(sample(), context(), "length", "same")
    assert runner.submit(sample(), context(), "length", "same")["job_id"] == first["job_id"]
    with pytest.raises(IdempotencyConflict):
        runner.submit(sample(), context(), "template", "same")
    assert store.job(first["job_id"])["status"] == "pending"
    store.close()


def test_crash_before_commit_recovered(tmp_path):
    store, runner, _ = setup(tmp_path)
    jid = runner.submit(sample(), context(), "length", "crash-before")["job_id"]
    with pytest.raises(SimulatedCrash):
        runner.run(jid, crash="before_save")
    assert store.report(jid) is None
    store.close()
    with ReleaseStore(tmp_path / "release.sqlite3") as new:
        new_runner = ReleaseRunner(new, registry(), RetryPolicy(3, 0, 0), sleeper=lambda _: None)
        assert [j["job_id"] for j in new_runner.resume_all()] == [jid]
        assert new.job(jid)["status"] == "succeeded"
        assert [a["status"] for a in new.attempt_history(jid)] == ["interrupted", "succeeded"]
        assert len(new.reports_for_submission("s-1")) == 1


def test_crash_after_commit_does_not_duplicate(tmp_path):
    store, runner, _ = setup(tmp_path)
    jid = runner.submit(sample(), context(), "length", "crash-after")["job_id"]
    with pytest.raises(SimulatedCrash):
        runner.run(jid, crash="after_save")
    rid = store.report(jid).report_id
    store.close()
    with ReleaseStore(tmp_path / "release.sqlite3") as new:
        new_runner = ReleaseRunner(new, registry(), RetryPolicy(3, 0, 0), sleeper=lambda _: None)
        assert new_runner.resume_all() == []
        assert new.report(jid).report_id == rid
        assert new.conn.execute("SELECT COUNT(*) FROM reports WHERE job_id=?", (jid,)).fetchone()[0] == 1
        assert len(new.attempt_history(jid)) == 1


def test_transient_retries_then_success(tmp_path):
    store, runner, log = setup(tmp_path)
    plug = FailingPlugin("transient", 2)
    runner.registry["failing"] = lambda: plug
    jid = runner.submit(sample(), context(), "failing", "retry")["job_id"]
    # FailingPlugin returns LengthAnalyzer report with different analyzer_id -> permanent validation failure.
    # Use a correctly-identified success plugin for retry test.
    from school_lab.analyzers import make_report
    from school_lab.models import Finding
    class RetryPlugin:
        analyzer_id = "retry"
        analyzer_version = "1.0"
        calls = 0
        def analyze(self, sub, ctx):
            self.calls += 1
            if self.calls <= 2:
                raise TransientFailure("secret-password-should-not-be-logged")
            return make_report(sub, ctx, "retry", "1.0", (Finding("rubric_feedback", None, (), "ОК"),))
    plugin = RetryPlugin()
    runner.registry["retry"] = lambda: plugin
    jid = runner.submit(sample(2), context(), "retry", "retry-2")["job_id"]
    assert runner.run(jid)["status"] == "succeeded"
    assert len(store.attempt_history(jid)) == 3
    assert [a["error_code"] for a in store.attempt_history(jid)] == ["TRANSIENT", "TRANSIENT", None]
    content = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert "secret-password" not in content
    assert "def solve" not in content
    store.close()


def test_transient_exhaustion_and_no_retries_permanent(tmp_path):
    store, runner, _ = setup(tmp_path)
    transient = FailingPlugin("transient", 100)
    runner.registry["failing"] = lambda: transient
    a = runner.submit(sample(), context(), "failing", "a")
    assert runner.run(a["job_id"])["status"] == "failed"
    assert len(store.attempt_history(a["job_id"])) == 3
    permanent = FailingPlugin("permanent", 100)
    runner.registry["failing"] = lambda: permanent
    b = runner.submit(sample(2), context(), "failing", "b")
    assert runner.run(b["job_id"])["status"] == "failed"
    assert len(store.attempt_history(b["job_id"])) == 1
    assert store.report(a["job_id"]) is None
    store.close()


def test_faulty_plugin_does_not_affect_other_submissions(tmp_path):
    store, runner, _ = setup(tmp_path)
    runner.registry["failing"] = lambda: FailingPlugin("permanent", 100)
    bad = runner.submit(sample(), context(), "failing", "bad")
    good = runner.submit(sample(2), context(), "length", "good")
    assert runner.run(bad["job_id"])["status"] == "failed"
    assert runner.run(good["job_id"])["status"] == "succeeded"
    store.close()


def test_no_duplicate_canonical_even_if_result_rewritten(tmp_path):
    store, runner, _ = setup(tmp_path)
    job = runner.submit(sample(), context(), "length", "one")
    runner.run(job["job_id"])
    old = store.report(job["job_id"])
    store.finish_success(job["job_id"], 1, replace(old, report_id="another"), 1)
    assert store.report(job["job_id"]).report_id == old.report_id
    store.close()


def test_teacher_decisions_history_and_student_feedback(tmp_path):
    store, runner, _ = setup(tmp_path)
    jid = runner.submit(sample(), context(), "length", "x")["job_id"]
    runner.run(jid)
    report = store.report(jid)
    assert store.decisions(report.report_id) == []
    with pytest.raises(ValueError):
        store.decision(report.report_id, "teacher", "policy_violation", "")
    store.decision(report.report_id, "teacher", "needs_clarification", "Проверить пояснение")
    store.decision(report.report_id, "teacher", "no_issue", "Проверено")
    assert len(store.decisions(report.report_id)) == 2
    assert store.feedback("s-1", "student-1")[0]["teacher_outcome"] == "no_issue"
    with pytest.raises(PermissionError):
        store.feedback("s-1", "student-2")
    store.close()


def test_bad_plugin_contract_and_version(tmp_path):
    store, runner, _ = setup(tmp_path)
    class WrongVersion:
        analyzer_id = "wrong"
        analyzer_version = "2.0"
        def analyze(self, sub, ctx):
            from school_lab.analyzers import make_report
            from school_lab.models import Finding
            return make_report(sub, ctx, "wrong", "1.0", (Finding("rubric_feedback", None, (), "ОК"),))
    runner.registry["wrong"] = WrongVersion
    j = runner.submit(sample(), context(), "wrong", "v")
    assert runner.run(j["job_id"])["status"] == "failed"
    assert len(store.attempt_history(j["job_id"])) == 1
    store.close()


def test_backup_sqlite_and_summary(tmp_path):
    store, runner, _ = setup(tmp_path)
    j = runner.submit(sample(), context(), "length", "b")
    runner.run(j["job_id"])
    s = store.summary()
    assert s["jobs"] == 1 and s["retries"] == 0
    backup = tmp_path / "backup.db"
    store.backup(backup)
    store.close()
    with ReleaseStore(backup) as restored:
        assert restored.report(j["job_id"]) is not None


def test_recovery_exhausted_does_not_start_further_work(tmp_path):
    store, runner, _ = setup(tmp_path)
    jid = runner.submit(sample(), context(), "length", "limit")["job_id"]
    with pytest.raises(SimulatedCrash):
        runner.run(jid, crash="before_save")
    store.close()
    with ReleaseStore(tmp_path / "release.sqlite3") as s:
        r = ReleaseRunner(s, registry(), RetryPolicy(1, 0, 0), sleeper=lambda _: None)
        [j] = r.resume_all()
        assert j["status"] == "failed"
        assert len(s.attempt_history(jid)) == 1


def test_dependency_unavailable(tmp_path):
    store, runner, _ = setup(tmp_path)
    class Unavailable:
        analyzer_id = "unavailable"
        analyzer_version = "1.0"
        def analyze(self, sub, ctx):
            raise sqlite3.OperationalError("connection lost")
    runner.registry["unavailable"] = Unavailable
    job = runner.submit(sample(), context(), "unavailable", "dep")
    assert runner.run(job["job_id"])["status"] == "failed"
    assert len(store.attempt_history(job["job_id"])) == 3
    store.close()


def test_invalid_python_syntax_permanent_no_execution(tmp_path):
    store, runner, _ = setup(tmp_path)
    runner.registry["syntax"] = SyntaxAnalyzer
    malformed = replace(sample(), code="def broken(:\n    pass")
    j = runner.submit(malformed, context(), "syntax", "invalid-code")
    assert runner.run(j["job_id"])["status"] == "failed"
    assert store.job(j["job_id"])["error_code"] == "PERMANENT"
    assert len(store.attempt_history(j["job_id"])) == 1
    store.close()
