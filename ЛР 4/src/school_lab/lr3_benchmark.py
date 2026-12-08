"""Повторяемые замеры последовательного/поточного I/O и CPU-процессов."""
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from statistics import median
from time import perf_counter, sleep
import argparse
import json
import os
import platform


def io_task(_: int) -> int:
    sleep(0.025)
    return 1


def cpu_task(n: int) -> int:
    # Задача чисто CPU, независимо от GIL.
    return sum((i * i) % 97 for i in range(80000 + n % 17))


def bench(fn, items: list[int], kind: str) -> float:
    start = perf_counter()
    if kind == "sequential":
        results = [fn(i) for i in items]
    else:
        executor = ThreadPoolExecutor if kind == "threads" else ProcessPoolExecutor
        with executor(max_workers=3) as pool:
            results = list(pool.map(fn, items))
    assert len(results) == len(items)
    return perf_counter() - start


def run() -> dict:
    data = {"python": platform.python_version(), "platform": platform.platform(),
            "workers": 3, "io_delay_s": 0.025, "io_jobs": 18,
            "cpu_jobs": 12, "cpu_iterations_approx": 80000, "repeats": 3,
            "measurements": []}
    for name, fn, size, kinds in (("io", io_task, 18, ("sequential", "threads")),
                                  ("cpu", cpu_task, 12, ("sequential", "processes"))):
        for kind in kinds:
            times = [bench(fn, list(range(size)), kind) for _ in range(3)]
            data["measurements"].append({"task": name, "mode": kind,
                "wall_seconds": [round(x, 5) for x in times],
                "wall_median_s": round(median(times), 5),
                "throughput_jobs_s": round(size / median(times), 2), "errors": 0})
    return data


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="results/lr3_benchmark.json")
    args = parser.parse_args()
    from pathlib import Path
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    values = run()
    output.write_text(json.dumps(values, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Сохранено:", output)


if __name__ == "__main__":
    main()
