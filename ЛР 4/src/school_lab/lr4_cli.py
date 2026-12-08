"""CLI ЛР4. Все команды используют постоянную SQLite-базу."""
from __future__ import annotations
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from uuid import uuid4
from .analyzers import LengthAnalyzer, TemplateAnalyzer
from .lr4_service import DiagnosticLog, FailingPlugin, SyntaxAnalyzer, ReleaseRunner, ReleaseStore, RetryPolicy, SimulatedCrash
from .models import AnalysisContext, Assignment
from .parsing import decode_json, parse_assignments, parse_submission


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ЛР4 — надёжный CLI и ручной разбор")
    parser.add_argument("--db", default="results/lr4.sqlite3")
    parser.add_argument("--log", default="results/lr4_events.jsonl")
    cmd = parser.add_subparsers(dest="cmd", required=True)
    add = cmd.add_parser("submit", help="Импорт работ")
    add.add_argument("file", type=Path)
    analyze = cmd.add_parser("analyze", help="Создать и выполнить анализ")
    analyze.add_argument("submission_id")
    analyze.add_argument("--analyzer", default="length", choices=["length", "template", "syntax", "failing"])
    analyze.add_argument("--key", default=None)
    analyze.add_argument("--assignments", type=Path, default=Path("data/assignments.json"))
    analyze.add_argument("--crash", choices=["before_save", "after_save"])
    analyze.add_argument("--max-attempts", type=int, default=3)
    analyze.add_argument("--plugin-mode", choices=["transient", "permanent"], default="transient")
    analyze.add_argument("--plugin-fail-count", type=int, default=1)
    recover = cmd.add_parser("recover", help="Восстановить незавершённые задания")
    recover.add_argument("--max-attempts", type=int, default=3)
    status = cmd.add_parser("status")
    status.add_argument("job_id")
    report = cmd.add_parser("report")
    report.add_argument("submission_id")
    attempts = cmd.add_parser("attempts")
    attempts.add_argument("job_id")
    decision = cmd.add_parser("decide", help="Ручное решение преподавателя")
    decision.add_argument("report_id")
    decision.add_argument("--teacher", required=True)
    decision.add_argument("--outcome", required=True, choices=["no_issue", "needs_clarification", "policy_violation"])
    decision.add_argument("--rationale", default="")
    history = cmd.add_parser("decisions")
    history.add_argument("report_id")
    feedback = cmd.add_parser("feedback", help="Показать разрешённый feedback студенту")
    feedback.add_argument("submission_id")
    feedback.add_argument("--student", required=True)
    cmd.add_parser("diagnostics")
    backup = cmd.add_parser("backup")
    backup.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    registry = {"length": LengthAnalyzer, "template": TemplateAnalyzer, "syntax": SyntaxAnalyzer, "failing": FailingPlugin}
    try:
        with ReleaseStore(args.db) as store:
            if args.cmd == "submit":
                accepted, errors = 0, []
                with args.file.open(encoding="utf-8") as file:
                    for i, line in enumerate(file, 1):
                        if not line.strip():
                            continue
                        try:
                            store.save_submission(parse_submission(decode_json(line)))
                            accepted += 1
                        except Exception as exc:
                            errors.append({"line": i, "error": str(exc)})
                output = {"accepted_or_duplicate": accepted, "errors": errors}
            elif args.cmd == "analyze":
                sub = store.submission(args.submission_id)
                if sub is None:
                    parser.error("Работа не найдена: сначала submit")
                assignments = parse_assignments(json.loads(args.assignments.read_text(encoding="utf-8")))
                assignment = assignments.get(sub.assignment_id, Assignment(sub.assignment_id, "", ()))
                if args.analyzer == "failing":
                    registry["failing"] = lambda: FailingPlugin(args.plugin_mode, args.plugin_fail_count)
                runner = ReleaseRunner(store, registry, RetryPolicy(args.max_attempts), DiagnosticLog(args.log))
                job = runner.submit(sub, AnalysisContext(assignment), args.analyzer, args.key or str(uuid4()))
                result = runner.run(job["job_id"], crash=args.crash)
                output = {k: v for k, v in result.items() if k != "context_json"}
            elif args.cmd == "recover":
                runner = ReleaseRunner(store, registry, RetryPolicy(args.max_attempts), DiagnosticLog(args.log))
                output = [{k: v for k, v in job.items() if k != "context_json"} for job in runner.resume_all()]
            elif args.cmd == "status":
                job = store.job(args.job_id)
                output = {k: v for k, v in job.items() if k != "context_json"} if job else {"error": "not found"}
            elif args.cmd == "report":
                output = [asdict(r) for r in store.reports_for_submission(args.submission_id)]
            elif args.cmd == "attempts":
                output = store.attempt_history(args.job_id)
            elif args.cmd == "decide":
                output = store.decision(args.report_id, args.teacher, args.outcome, args.rationale)
            elif args.cmd == "decisions":
                output = store.decisions(args.report_id)
            elif args.cmd == "feedback":
                output = store.feedback(args.submission_id, args.student)
            elif args.cmd == "diagnostics":
                output = store.summary()
            elif args.cmd == "backup":
                args.file.parent.mkdir(parents=True, exist_ok=True)
                store.backup(args.file)
                output = {"backup": str(args.file)}
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return 0
    except SimulatedCrash as exc:
        print(json.dumps({"simulated_crash": str(exc)}, ensure_ascii=False))
        return 2
    except (ValueError, KeyError, PermissionError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
