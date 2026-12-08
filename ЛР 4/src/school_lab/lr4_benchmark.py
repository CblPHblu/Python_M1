"""Небольшое воспроизводимое измерение CLI-исполнителя ЛР4."""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time
from .analyzers import LengthAnalyzer
from .lr4_service import ReleaseRunner, ReleaseStore, RetryPolicy
from .models import AIDeclaration, AnalysisContext, Assignment, Submission


def measure(size: int, repeats: int = 3) -> dict:
    runs = []
    for _ in range(repeats):
        with tempfile.TemporaryDirectory() as temp:
            with ReleaseStore(Path(temp) / "bench.db") as store:
                runner = ReleaseRunner(store, {"length": LengthAnalyzer},
                                       RetryPolicy(1, 0, 0), sleeper=lambda _: None)
                context = AnalysisContext(Assignment("benchmark", "", ()))
                started = time.perf_counter()
                for i in range(size):
                    submission = Submission(1, f"bench-{i}", f"student-{i}", "benchmark",
                                            "2026-10-29T11:00:00+03:00", "Example text",
                                            "x = 1\nprint(x)", None,
                                            AIDeclaration(False, None, None, True))
                    job = runner.submit(submission, context, "length", f"key-{i}")
                    runner.run(job["job_id"])
                elapsed = time.perf_counter() - started
                summary = store.summary()
                runs.append(dict(wall_s=round(elapsed, 6), throughput_jobs_s=round(size/elapsed, 2),
                                 errors=summary["statuses"].get("failed", 0)))
    return dict(jobs=size, repeats=repeats, wall_median_s=round(statistics.median(r["wall_s"] for r in runs), 6),
                throughput_median_jobs_s=round(statistics.median(r["throughput_jobs_s"] for r in runs), 2),
                errors=sum(r["errors"] for r in runs), runs=runs)


def main() -> None:
    results = dict(python=platform.python_version(), platform=platform.platform(),
                   mode="sequential sqlite analysis, without external services", seed=42,
                   measurements=[measure(10), measure(30)])
    output = Path("results/lr4_benchmark.json")
    output.parent.mkdir(exist_ok=True, parents=True)
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Сохранено: {output}")


if __name__ == "__main__":
    main()
