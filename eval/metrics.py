"""순위 지표: Precision@k, Recall@k, nDCG@k, MRR (정답은 0/1)"""
from __future__ import annotations

import math


def precision_at(ranked: list[str], gold: set[str], k: int) -> float:
    return sum(1 for x in ranked[:k] if x in gold) / k


def recall_at(ranked: list[str], gold: set[str], k: int) -> float:
    return len(set(ranked[:k]) & gold) / len(gold) if gold else 0.0


def ndcg_at(ranked: list[str], gold: set[str], k: int) -> float:
    dcg = sum(1 / math.log2(i + 2) for i, x in enumerate(ranked[:k]) if x in gold)
    idcg = sum(1 / math.log2(i + 2) for i in range(min(len(gold), k)))
    return dcg / idcg if idcg else 0.0


def mrr(ranked: list[str], gold: set[str]) -> float:
    for i, x in enumerate(ranked):
        if x in gold:
            return 1 / (i + 1)
    return 0.0


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    i = min(len(s) - 1, max(0, math.ceil(p / 100 * len(s)) - 1))
    return s[i]
