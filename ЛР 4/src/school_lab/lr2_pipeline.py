"""Ленивое чтение и валидация корпуса; данные загрузки не изменяются."""
from __future__ import annotations
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from .parsing import decode_json, parse_submission
from .models import Submission
from .similarity import Gram, token_occurrences


@dataclass(frozen=True)
class DocumentFeatures:
    submission: Submission
    grams: frozenset[Gram]
    family_id: str
    provenance: str


def read_jsonl(path: str | Path) -> Iterator[tuple[int, object]]:
    with open(path, encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            if line.strip():
                yield number, decode_json(line)


def read_features(path: str | Path, template: str = "") -> Iterator[DocumentFeatures]:
    for line_no, raw in read_jsonl(path):
        if not isinstance(raw, dict):
            raise ValueError(f"Строка {line_no}: ожидается объект")
        try:
            submission = parse_submission({key: value for key, value in raw.items()
                                           if key not in {"family_id", "provenance", "split"}})
        except Exception as exc:
            raise ValueError(f"Строка {line_no}: {exc}") from exc
        if not isinstance(raw.get("family_id"), str) or not raw["family_id"]:
            raise ValueError(f"Строка {line_no}: нет family_id")
        if not isinstance(raw.get("provenance"), str) or not raw["provenance"]:
            raise ValueError(f"Строка {line_no}: нет provenance")
        yield DocumentFeatures(submission, frozenset(o.gram for o in token_occurrences(submission.code, template)), raw["family_id"], raw["provenance"])
