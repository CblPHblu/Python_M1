import copy
import json
from dataclasses import replace
from pathlib import Path
import pytest
from school_lab.lr2_generate import TEMPLATE, code_for, generate
from school_lab.lr2_pipeline import read_features, read_jsonl
from school_lab.lr2_experiment import evaluate_pairs
from school_lab.similarity import (ast_similarity, eligible, jaccard,
                                   template_line_numbers, token_similarity, top_k)
from school_lab.parsing import parse_submission


def test_exact_copy():
    value = code_for(0, 0)
    assert token_similarity(value, value, TEMPLATE).score == 1.0
    assert ast_similarity(value, value).score == 1.0


def test_renamed_vars_and_format():
    assert ast_similarity(code_for(0, 0), code_for(0, 1)).score is not None
    assert token_similarity(code_for(0, 0), code_for(0, 2), TEMPLATE).score is not None


def test_independent_solution_not_guaranteed_zero():
    assert 0 <= token_similarity(code_for(0, 0), code_for(1, 0), TEMPLATE).score <= 1


def test_template_only_not_an_accusation():
    x = TEMPLATE + "\na=1\n"
    y = TEMPLATE + "\nprint(7)\n"
    assert template_line_numbers(x, TEMPLATE) == frozenset({1, 2})
    assert token_similarity(TEMPLATE, TEMPLATE, TEMPLATE).score is None
    assert token_similarity(TEMPLATE, TEMPLATE, TEMPLATE).review_required is False


def test_empty_code():
    assert token_similarity('', '').score is None
    assert ast_similarity('', '').score is None


def test_ast_syntax_error():
    assert ast_similarity('def fail(:', 'x=1').score is None
    assert 'SyntaxError' in ast_similarity('def fail(:', 'x=1').status


def test_evidence_real_line_numbers():
    x = code_for(2, 0)
    r = token_similarity(x, x, TEMPLATE)
    assert r.evidence
    for evidence in r.evidence:
        assert 1 <= evidence.left_start <= evidence.left_end <= len(x.splitlines())
        assert 1 <= evidence.right_start <= evidence.right_end <= len(x.splitlines())
        assert evidence.left_start > 2  # не принадлежит шаблону


def test_source_unchanged():
    x = code_for(0, 0)
    before = copy.deepcopy(x)
    token_similarity(x, code_for(0, 1), TEMPLATE)
    ast_similarity(x, code_for(0, 1))
    assert before == x


def test_symmetry_and_range():
    for i in range(12):
        a, b = code_for(i, 0), code_for((i + 1) % 12, 0)
        t1 = token_similarity(a, b, TEMPLATE).score
        t2 = token_similarity(b, a, TEMPLATE).score
        assert t1 == t2 and 0 <= t1 <= 1
        a1 = ast_similarity(a, b).score
        assert a1 == ast_similarity(b, a).score


def test_self_same_student_another_version_and_assignment():
    from school_lab.lr2_generate import generate
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as path:
        file, _ = generate(path)
        docs = [x.submission for x in read_features(file, TEMPLATE)]
    assert not eligible(docs[0], docs[0])
    assert not eligible(docs[0], replace(docs[1], student_id=docs[0].student_id))
    assert not eligible(docs[0], replace(docs[1], assignment_id='other'))
    assert eligible(docs[0], docs[1])
    assert len(top_k(docs[0], docs, 4, TEMPLATE)) == 4
    assert all(id != docs[0].submission_id for id, _ in top_k(docs[0], docs, 8, TEMPLATE))


def test_streaming_and_validated_corpus(tmp_path):
    path, pairs = generate(tmp_path)
    iterator = read_features(path, TEMPLATE)
    assert iter(iterator) is iterator
    first = next(iterator)
    assert first.submission.submission_id == 'lab2-f00-v0'
    assert len(list(iterator)) == 35
    assert len(list(read_jsonl(path))) == 36


def test_corpus_and_disjoint_families(tmp_path):
    path, pairs = generate(tmp_path)
    output = evaluate_pairs(path, pairs, TEMPLATE)
    assert output['counts']['submissions'] >= 30
    assert output['counts']['pairs'] >= 40
    with path.open(encoding='utf-8') as file:
        docs = [json.loads(line) for line in file]
    assert {x['family_id'] for x in docs if x['split'] == 'tune'}.isdisjoint(
           {x['family_id'] for x in docs if x['split'] == 'eval'})
    with pairs.open(encoding='utf-8') as file:
        rows = [json.loads(line) for line in file]
    assert sum(x['template_only'] for x in rows) >= 5
    assert len({x['student_id'] for x in docs}) == len(docs)


def test_bad_json_line_identified(tmp_path):
    path = tmp_path / 'bad.jsonl'
    path.write_text('{broken\n', encoding='utf-8')
    with pytest.raises(Exception):
        list(read_jsonl(path))


def test_jaccard_empty_and_disjoint():
    assert jaccard(frozenset(), frozenset()) is None
    assert jaccard(frozenset({1}), frozenset({2})) == 0


def test_bad_configuration(tmp_path):
    corpus, labels = generate(tmp_path)
    docs = [json.loads(line) for line in corpus.read_text(encoding='utf-8').splitlines()]
    docs[-1]['split'] = 'tune'
    corpus.write_text(''.join(json.dumps(x) + '\n' for x in docs), encoding='utf-8')
    with pytest.raises(ValueError):
        evaluate_pairs(corpus, labels, TEMPLATE)
