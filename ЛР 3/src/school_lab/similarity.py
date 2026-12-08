"""ЛР 2: признаки токенов, нормализованное AST и сравнение работ."""
from __future__ import annotations

import ast
import io
import tokenize
from dataclasses import dataclass
from typing import Iterator

from .models import Submission

Token = tuple[str, str]
Gram = tuple[Token, Token, Token]


@dataclass(frozen=True)
class Occurrence:
    gram: Gram
    start_line: int
    end_line: int


@dataclass(frozen=True)
class MatchEvidence:
    left_start: int
    left_end: int
    right_start: int
    right_end: int
    template_excluded: bool = True


@dataclass(frozen=True)
class SimilarityResult:
    method: str
    score: float | None
    status: str
    evidence: tuple[MatchEvidence, ...] = ()
    review_required: bool = False


def template_line_numbers(source: str, template: str) -> frozenset[int]:
    """Исключаются только точные строки полного разрешённого блока."""
    if not template.strip():
        return frozenset()
    source_lines, block = source.splitlines(), template.splitlines()
    found: set[int] = set()
    for i in range(len(source_lines) - len(block) + 1):
        if source_lines[i:i + len(block)] == block:
            found.update(range(i + 1, i + 1 + len(block)))
    return frozenset(found)


def token_occurrences(source: str, template: str = "") -> tuple[Occurrence, ...]:
    excluded = template_line_numbers(source, template)
    ignored = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
               tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER,
               tokenize.ENCODING}
    segments: list[list[tuple[Token, int]]] = [[]]
    try:
        for item in tokenize.generate_tokens(io.StringIO(source).readline):
            if item.type in ignored:
                continue
            line = item.start[0]
            if line in excluded:
                if segments[-1]:
                    segments.append([])
                continue
            value: Token = (tokenize.tok_name[item.type], item.string)
            # Запрещаем n-граммам перескакивать через разрешённый блок.
            if segments[-1] and any(x in excluded for x in range(segments[-1][-1][1] + 1, line + 1)):
                segments.append([])
            segments[-1].append((value, line))
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise ValueError(f"Ошибка токенизации: {exc}") from exc
    out = []
    for segment in segments:
        for i in range(len(segment) - 2):
            trio = segment[i:i + 3]
            out.append(Occurrence((trio[0][0], trio[1][0], trio[2][0]), trio[0][1], trio[-1][1]))
    return tuple(out)


def jaccard(a: frozenset[object], b: frozenset[object]) -> float | None:
    union = a | b
    return len(a & b) / len(union) if union else None


def token_similarity(left: str, right: str, template: str = "", threshold: float = 0.8) -> SimilarityResult:
    one, two = token_occurrences(left, template), token_occurrences(right, template)
    a, b = frozenset(x.gram for x in one), frozenset(x.gram for x in two)
    score = jaccard(a, b)
    shared = a & b
    locations: list[MatchEvidence] = []
    for gram in sorted(shared):
        l = next(x for x in one if x.gram == gram)
        r = next(x for x in two if x.gram == gram)
        locations.append(MatchEvidence(l.start_line, l.end_line, r.start_line, r.end_line))
        if len(locations) == 3:
            break
    return SimilarityResult("token", score, "insufficient_data" if score is None else "ok", tuple(locations), score is not None and score >= threshold)


class _Rename(ast.NodeTransformer):
    """Последовательно заменяет имена по первому появлению (упрощённый подход)."""
    def __init__(self) -> None:
        self.names: dict[str, str] = {}

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id not in self.names:
            self.names[node.id] = f"v{len(self.names)}"
        node.id = self.names[node.id]
        return self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> ast.AST:
        if node.arg not in self.names:
            self.names[node.arg] = f"v{len(self.names)}"
        node.arg = self.names[node.arg]
        return self.generic_visit(node)


def ast_features(source: str) -> frozenset[tuple[str, str, str]]:
    try:
        tree = _Rename().visit(ast.parse(source))
    except SyntaxError as exc:
        raise ValueError(f"SyntaxError в исходном коде: строка {exc.lineno}: {exc.msg}") from exc
    # ast.dump включает структуру и литералы, но не номера строк.
    nodes = [ast.dump(node, annotate_fields=False, include_attributes=False)
             for node in ast.walk(tree)]
    return frozenset(tuple(nodes[i:i + 3]) for i in range(len(nodes) - 2))


def ast_similarity(left: str, right: str, threshold: float = 0.8) -> SimilarityResult:
    try:
        score = jaccard(ast_features(left), ast_features(right))
    except ValueError as exc:
        return SimilarityResult("ast", None, str(exc))
    return SimilarityResult("ast", score, "insufficient_data" if score is None else "ok", review_required=score is not None and score >= threshold)


def eligible(left: Submission, right: Submission) -> bool:
    return (left.submission_id != right.submission_id
            and left.assignment_id == right.assignment_id
            and left.student_id != right.student_id)


def top_k(query: Submission, candidates: list[Submission], k: int = 5, template: str = "") -> list[tuple[str, SimilarityResult]]:
    if k < 0:
        raise ValueError("k должен быть неотрицательным")
    rows = [(other.submission_id, token_similarity(query.code, other.code, template))
            for other in candidates if eligible(query, other)]
    rows.sort(key=lambda x: (-1 if x[1].score is None else -x[1].score, x[0]))
    return rows[:k]
