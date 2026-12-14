"""
BM25 (키워드 검색)

하는 일: 토큰 목록들의 묶음에서 질의 토큰과 겹치는 정도로 점수를 매긴다 (Okapi BM25).
입력: 문서별 토큰 목록, 질의 토큰
출력: 문서 번호별 점수 (numpy 배열)
라이브러리 대신 직접 쓴 이유: 30줄이면 되고, 점수가 어떻게 나오는지 그대로 읽을 수 있다.
"""
from __future__ import annotations

import math
from collections import Counter

import numpy as np


class BM25:
    def __init__(self, docs: list[tuple[str, ...]], k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = np.array([len(d) for d in docs], dtype=float)
        self.avg = float(self.len.mean()) if len(docs) else 0.0
        df = Counter(t for d in self.tf for t in d)
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: tuple[str, ...]) -> np.ndarray:
        out = np.zeros(len(self.tf))
        for t in set(query):
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i, tf in enumerate(self.tf):
                f = tf.get(t)
                if f:
                    out[i] += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
        return out
