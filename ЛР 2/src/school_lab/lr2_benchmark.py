"""Измерения одного и того же потока read → validate → tokenize."""
from __future__ import annotations
import gc
import json
import platform
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from .lr2_pipeline import read_features
from .lr2_generate import code_for, TEMPLATE


def benchmark(sizes: tuple[int, ...] = (100, 1000, 5000), repeats: int = 3) -> dict:
    results = []
    with tempfile.TemporaryDirectory() as location:
        for size in sizes:
            path = Path(location) / f"load-{size}.jsonl"
            with path.open("w", encoding="utf-8") as output:
                for i in range(size):
                    row = {"schema_version": 1, "submission_id": f"load-{i}",
                           "student_id": f"load-student-{i}", "assignment_id": "assignment-01",
                           "submitted_at": "2026-10-01T10:00:00+03:00",
                           "text": "Учебная синтетическая сдача", "code": code_for(i % 12, 0),
                           "template_id": "starter-01", "ai_declaration": {"used": False, "tool": None,
                           "purpose": None, "verified_by_student": True}, "family_id": f"load-{i}",
                           "provenance": "synthetic-load"}
                    output.write(json.dumps(row, ensure_ascii=False) + "\n")
            runs = []
            for _ in range(repeats):
                gc.collect()
                tracemalloc.start()
                start = time.perf_counter()
                count = sum(1 for _ in read_features(path, TEMPLATE))
                duration = time.perf_counter() - start
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                assert count == size
                runs.append({"seconds": duration, "peak_mb": peak / 1024**2})
            results.append({"size": size, "repeats": repeats,
                            "wall_median_s": round(statistics.median(x["seconds"] for x in runs), 4),
                            "wall_mean_s": round(statistics.mean(x["seconds"] for x in runs), 4),
                            "peak_median_mb": round(statistics.median(x["peak_mb"] for x in runs), 4),
                            "runs": runs})
    return {"python": sys.version.split()[0], "platform": platform.platform(), "seed": 42,
            "pipeline": "read/validate/tokenize; without full index or pairwise scan", "results": results}
