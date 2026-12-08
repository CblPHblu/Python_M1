"""Синтетический учебный корпус: никакого реального студенческого кода."""
from __future__ import annotations
import json
from datetime import datetime, timezone
from pathlib import Path

TEMPLATE = "# Разрешённый шаблон\nfrom typing import Iterable"


def code_for(family: int, variant: int) -> str:
    # Двенадцать разных семейств базовых решений, внутри каждого — версии с
    # переименованием переменных и изменением форматирования.
    operations = [
        "total += value * value", "total += abs(value)", "total += value + 1",
        "total += value ** 3", "total += value % 3", "total += value // 2",
        "total += value * 2", "total += value - 1", "total += value ** 2 + 1",
        "total += value * (value + 1)", "total += value % 5", "total += value // 3",
    ]
    op = operations[family]
    if variant == 1:
        op = op.replace("total", "result").replace("value", "element")
        code = f"def solve(numbers):\n    result=0\n    for element in numbers:\n        {op}\n    return result\n"
    elif variant == 2:
        code = f"def solve ( values ):\n    total = 0\n    # Комментарий не влияет на токены\n    for value in values :\n        {op}\n    return total\n"
    else:
        code = f"def solve(values):\n    total = 0\n    for value in values:\n        {op}\n    return total\n"
    return TEMPLATE + "\n\n" + code


def generate(destination: str | Path) -> tuple[Path, Path]:
    target = Path(destination)
    target.mkdir(parents=True, exist_ok=True)
    docs: list[dict] = []
    for family in range(12):
        for variant in range(3):
            record = {
                "schema_version": 1,
                "submission_id": f"lab2-f{family:02d}-v{variant}",
                "student_id": f"student-f{family:02d}-v{variant}",
                "assignment_id": "assignment-01",
                "submitted_at": f"2026-10-{family + 1:02d}T12:00:00+03:00",
                "text": f"Синтетический вариант {variant} семейства {family}",
                "code": code_for(family, variant),
                "template_id": "starter-01",
                "ai_declaration": {"used": False, "tool": None, "purpose": None, "verified_by_student": True},
                "family_id": f"family-{family:02d}",
                "provenance": "synthetic-original" if variant == 0 else ("synthetic-renaming" if variant == 1 else "synthetic-formatting"),
                "split": "tune" if family < 6 else "eval",
            }
            docs.append(record)
    pairs: list[dict] = []
    for split, first in (("tune", 0), ("eval", 6)):
        for f in range(first, first + 6):
            for i, j in ((0, 1), (0, 2), (1, 2)):
                pairs.append({"left_id": f"lab2-f{f:02d}-v{i}", "right_id": f"lab2-f{f:02d}-v{j}",
                              "split": split, "derivation_relation": True, "template_only": False})
            # Пары из различных семейств имеют одинаковый разрешённый шаблон.
            next_family = first + ((f - first + 1) % 6)
            pairs.append({"left_id": f"lab2-f{f:02d}-v0", "right_id": f"lab2-f{next_family:02d}-v0",
                          "split": split, "derivation_relation": False, "template_only": True})
            other_family = first + ((f - first + 3) % 6)
            pairs.append({"left_id": f"lab2-f{f:02d}-v1", "right_id": f"lab2-f{other_family:02d}-v2",
                          "split": split, "derivation_relation": False, "template_only": False})
    corpus, labels = target / "corpus.jsonl", target / "pairs.jsonl"
    for path, rows in ((corpus, docs), (labels, pairs)):
        with path.open("w", encoding="utf-8") as out:
            for row in rows:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
    (target / "template.txt").write_text(TEMPLATE + "\n", encoding="utf-8")
    return corpus, labels
