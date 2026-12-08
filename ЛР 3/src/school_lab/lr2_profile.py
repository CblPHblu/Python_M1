"""Небольшой воспроизводимый эксперимент с повторной токенизацией."""
from __future__ import annotations
import cProfile
import io
import json
import pstats
import statistics
import time
from pathlib import Path
from .similarity import jaccard, token_occurrences
from .lr2_generate import TEMPLATE


def run(corpus: str | Path = 'data/lr2/corpus.jsonl', pairs: str | Path = 'data/lr2/pairs.jsonl') -> dict:
    docs = {d['submission_id']: d['code'] for line in Path(corpus).read_text(encoding='utf-8').splitlines() if (d := json.loads(line))}
    labeled = [json.loads(line) for line in Path(pairs).read_text(encoding='utf-8').splitlines()]

    def without_cache() -> list[float | None]:
        return [jaccard(frozenset(o.gram for o in token_occurrences(docs[p['left_id']], TEMPLATE)),
                        frozenset(o.gram for o in token_occurrences(docs[p['right_id']], TEMPLATE))) for p in labeled]

    def with_cache() -> list[float | None]:
        index = {id_: frozenset(o.gram for o in token_occurrences(code, TEMPLATE)) for id_, code in docs.items()}
        return [jaccard(index[p['left_id']], index[p['right_id']]) for p in labeled]

    assert without_cache() == with_cache(), 'Оптимизация изменила результат'
    profile = cProfile.Profile()
    profile.enable()
    without_cache()
    profile.disable()
    buffer = io.StringIO()
    pstats.Stats(profile, stream=buffer).sort_stats('cumtime').print_stats(8)
    results = {}
    for key, action in [('before', without_cache), ('after', with_cache)]:
        runs = []
        for _ in range(5):
            start = time.perf_counter()
            action()
            runs.append(time.perf_counter() - start)
        results[key] = {'seconds': runs, 'median_s': statistics.median(runs)}
    return {'pairs': len(labeled), 'documents': len(docs), 'profiling': buffer.getvalue(),
            'timings': results, 'same_results': True,
            'speedup': round(results['before']['median_s'] / results['after']['median_s'], 2)}


if __name__ == '__main__':
    dest = Path('results/profile.json')
    dest.parent.mkdir(exist_ok=True, parents=True)
    result = run()
    dest.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding='utf-8')
    print('Профиль сохранён:', dest, 'ускорение:', result['speedup'])
