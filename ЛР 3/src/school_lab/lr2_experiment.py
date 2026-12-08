"""Метрики и настройка порога без утечки между семействами."""
from __future__ import annotations
import json
from collections import Counter
from pathlib import Path
from .similarity import ast_similarity, token_similarity


def evaluate_pairs(corpus_path: str | Path, pairs_path: str | Path, template: str) -> dict:
    with open(corpus_path, encoding="utf-8") as stream:
        docs = {doc["submission_id"]: doc for line in stream if (doc := json.loads(line))}
    with open(pairs_path, encoding="utf-8") as stream:
        pairs = [json.loads(line) for line in stream if line.strip()]
    families = {part: {d["family_id"] for d in docs.values() if d["split"] == part} for part in ("tune", "eval")}
    if families["tune"] & families["eval"]:
        raise ValueError("Утечка: семейства разделены неверно")
    all_rows = []
    for pair in pairs:
        a, b = docs[pair["left_id"]], docs[pair["right_id"]]
        if a["split"] != b["split"] or a["split"] != pair["split"]:
            raise ValueError("Пара пересекает границу tune/eval")
        if a["student_id"] == b["student_id"] or a["assignment_id"] != b["assignment_id"]:
            raise ValueError("Недопустимая пара")
        all_rows.append({**pair,
                         "token": token_similarity(a["code"], b["code"], template).score,
                         "ast": ast_similarity(a["code"], b["code"]).score})
    results = {}
    for method in ("token", "ast"):
        tuning = [x for x in all_rows if x["split"] == "tune"]
        options = [i / 20 for i in range(1, 21)]
        threshold = max(options, key=lambda val: (measure(tuning, method, val)["f1"] or 0, val))
        evaluated = [x for x in all_rows if x["split"] == "eval"]
        results[method] = {"threshold": threshold, "tune": measure(tuning, method, threshold), "eval": measure(evaluated, method, threshold),
                           "examples": diagnostic_examples(evaluated, method, threshold)}
    return {"counts": {"submissions": len(docs), "pairs": len(pairs), "families": len(families["tune"] | families["eval"]),
                       "tune_pairs": len([x for x in pairs if x["split"] == "tune"]),
                       "eval_pairs": len([x for x in pairs if x["split"] == "eval"])}, "methods": results}


def measure(rows: list[dict], method: str, threshold: float) -> dict:
    c = Counter({"tp": 0, "tn": 0, "fp": 0, "fn": 0, "undefined": 0})
    for row in rows:
        score = row[method]
        if score is None:
            c["undefined"] += 1
            continue
        actual = bool(row["derivation_relation"])
        predicted = score >= threshold
        key = ("tp" if predicted else "fn") if actual else ("fp" if predicted else "tn")
        c[key] += 1
    p = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else 0.0
    r = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else 0.0
    return {**dict(c), "precision": round(p, 4), "recall": round(r, 4), "f1": round(2*p*r/(p+r), 4) if p+r else 0.0,
            "undefined_share": round(c["undefined"]/len(rows), 4) if rows else 0.0}


def diagnostic_examples(rows: list[dict], method: str, threshold: float) -> list[dict]:
    errors = []
    for x in rows:
        val = x[method]
        if val is None or (val >= threshold) != x["derivation_relation"]:
            errors.append({"left_id": x["left_id"], "right_id": x["right_id"], "score": val, "template_only": x["template_only"], "relation": x["derivation_relation"], "reason": "ошибка/неопределённость, нужен ручной разбор"})
    # Если ошибок меньше трёх, дополнительные примеры остаются диагностическими, не называются ошибками.
    diagnostic = [{"left_id": x["left_id"], "right_id": x["right_id"], "score": x[method],
                   "template_only": x["template_only"], "relation": x["derivation_relation"], "reason": "диагностический случай, не ошибка"}
                  for x in rows if x not in errors]
    return (errors + diagnostic)[:max(3, min(len(errors), 6))]
