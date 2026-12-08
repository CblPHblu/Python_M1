"""CLI третьей лабораторной. БД сохраняется между запусками."""
from __future__ import annotations
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from uuid import uuid4
from .analyzers import default_registry
from .job_runner import JobRunner, SyncAdapter
from .job_store import SQLiteJobRepository
from .models import AnalysisContext, Assignment
from .parsing import decode_json, parse_assignments, parse_submission


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ЛР3: обработка и история анализов")
    parser.add_argument("--db", default="results/lr3.sqlite3", help="Путь к SQLite")
    cmd = parser.add_subparsers(dest="command", required=True)
    submit = cmd.add_parser("submit", help="Загрузить JSONL-файл работ")
    submit.add_argument("file", type=Path)
    analyze = cmd.add_parser("analyze", help="Выполнить один анализ")
    analyze.add_argument("submission_id")
    analyze.add_argument("--analyzer", default="length", choices=["length", "template"])
    analyze.add_argument("--key", help="Ключ идемпотентности; по умолчанию новый UUID")
    analyze.add_argument("--assignments", type=Path, default=Path("data/assignments.json"))
    analyze.add_argument("--timeout", type=float, default=5.0)
    batch = cmd.add_parser("batch", help="Обработать пакет сдач с лимитом потоков")
    batch.add_argument("file", type=Path)
    batch.add_argument("--analyzer", default="length", choices=["length", "template"])
    batch.add_argument("--assignments", type=Path, default=Path("data/assignments.json"))
    batch.add_argument("--workers", type=int, default=3)
    batch.add_argument("--queue", type=int, default=20)
    batch.add_argument("--timeout", type=float, default=5.0)
    status = cmd.add_parser("status", help="Показать статус задания")
    status.add_argument("job_id")
    report = cmd.add_parser("report", help="Показать сохранённые отчёты сдачи")
    report.add_argument("submission_id")
    args = parser.parse_args(argv)
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    store = SQLiteJobRepository(args.db)
    try:
        if args.command == "submit":
            accepted, errors = 0, []
            with args.file.open(encoding="utf-8") as source:
                for i, line in enumerate(source, 1):
                    if not line.strip():
                        continue
                    try:
                        store.save_submission(parse_submission(decode_json(line)))
                        accepted += 1
                    except Exception as exc:
                        errors.append({"line": i, "error": str(exc)})
            print(json.dumps({"accepted_or_duplicate": accepted, "errors": errors}, ensure_ascii=False, indent=2))
            return 0 if not errors else 1
        if args.command == "analyze":
            submission = store.get_submission(args.submission_id)
            if submission is None:
                parser.error("Не найдена сдача; сначала запустите submit")
            assignments = parse_assignments(json.loads(args.assignments.read_text(encoding="utf-8")))
            assignment = assignments.get(submission.assignment_id)
            if assignment is None:
                # Для анализатора длины требования могут отсутствовать в справочнике.
                assignment = Assignment(submission.assignment_id, "", ())
            context = AnalysisContext(assignment)
            with JobRunner(store, concurrency_limit=1, queue_limit=1, timeout=args.timeout) as runner:
                job = runner.submit(submission, context, args.analyzer, args.key or str(uuid4()),
                                    SyncAdapter(default_registry().create(args.analyzer)))
                runner.wait()
                print(json.dumps(asdict(store.get_job(job.job_id)), ensure_ascii=False, indent=2))
            return 0 if store.get_job(job.job_id).status == "succeeded" else 1
        if args.command == "batch":
            from .job_models import QueueFull
            assignments = parse_assignments(json.loads(args.assignments.read_text(encoding="utf-8")))
            jobs, errors = [], []
            with JobRunner(store, args.workers, args.queue, args.timeout) as runner:
                with args.file.open(encoding="utf-8") as source:
                    for i, line in enumerate(source, 1):
                        if not line.strip():
                            continue
                        try:
                            submission = parse_submission(decode_json(line))
                            assignment = assignments.get(submission.assignment_id,
                                Assignment(submission.assignment_id, "", ()))
                            job = runner.submit(submission, AnalysisContext(assignment),
                                args.analyzer, f"batch:{uuid4()}",
                                SyncAdapter(default_registry().create(args.analyzer)))
                            jobs.append(job.job_id)
                        except Exception as exc:
                            errors.append({"line": i, "error": str(exc)})
                runner.wait()
            output = {"jobs": [{"job_id": jid, "status": store.get_job(jid).status}
                               for jid in jobs], "errors": errors}
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return 0 if not errors else 1
        if args.command == "status":
            result = store.get_job(args.job_id)
            print(json.dumps(asdict(result) if result else {"error": "not found"}, ensure_ascii=False, indent=2))
            return 0 if result else 1
        if args.command == "report":
            found = store.reports(args.submission_id)
            print(json.dumps([asdict(r) for r in found], ensure_ascii=False, indent=2))
            return 0
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
