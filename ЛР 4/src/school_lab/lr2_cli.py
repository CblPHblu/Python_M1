"""Команды лабораторной 2 (у ЛР1 собственный CLI остаётся без изменений)."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from .lr2_generate import TEMPLATE, generate
from .lr2_experiment import evaluate_pairs
from .lr2_benchmark import benchmark
from .lr2_pipeline import read_features
from .similarity import top_k


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ЛР2 — анализ сходства")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("generate", help="Сгенерировать учебный корпус")
    create.add_argument("--out", default="data/lr2")
    evaluate = commands.add_parser("evaluate", help="Сравнить методы и посчитать метрики")
    evaluate.add_argument("--data", default="data/lr2")
    evaluate.add_argument("--output", default="results/evaluation.json")
    perf = commands.add_parser("benchmark", help="Замерить время и пиковую память")
    perf.add_argument("--output", default="results/benchmark.json")
    search = commands.add_parser("top", help="Показать похожие работы")
    search.add_argument("submission_id")
    search.add_argument("--data", default="data/lr2")
    search.add_argument("--k", type=int, default=5)
    args = parser.parse_args(argv)
    if args.command == "generate":
        paths = generate(args.out)
        print(json.dumps({"created": [str(x) for x in paths]}, ensure_ascii=False))
        return 0
    if args.command == "evaluate":
        root = Path(args.data)
        result = evaluate_pairs(root / "corpus.jsonl", root / "pairs.jsonl", TEMPLATE)
    elif args.command == "benchmark":
        result = benchmark()
    else:
        docs = [x.submission for x in read_features(Path(args.data) / "corpus.jsonl", TEMPLATE)]
        query = next((x for x in docs if x.submission_id == args.submission_id), None)
        if query is None:
            parser.error("Не найдена сдача с указанным идентификатором")
        result = [{"submission_id": identifier, "score": match.score, "evidence": [e.__dict__ if hasattr(e, '__dict__') else {"left_start": e.left_start, "left_end": e.left_end, "right_start": e.right_start, "right_end": e.right_end} for e in match.evidence]}
                  for identifier, match in top_k(query, docs, args.k, TEMPLATE)]
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    destination = Path(args.output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Сохранено: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
