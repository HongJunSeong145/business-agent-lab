"""
로컬 임베딩: LSA (TF-IDF + 특이값 분해)

하는 일:
    조각들의 TF-IDF 행렬을 특이값 분해(SVD)해 '자주 함께 나오는 말'을 묶은 저차원 벡터를 만든다.
    질의도 같은 공간으로 옮겨 코사인 유사도로 순위를 매긴다. 키워드가 정확히 같지 않아도
    (예: '견적'과 '대행사'가 같은 문서들에 자주 함께 나옴) 비슷한 조각을 찾을 수 있다.
왜 외부 임베딩 모델이 아닌가:
    이 개발 환경에서는 임베딩 API·모델 다운로드 주소가 막혀 있고, 무료 배포 서버(메모리 512MB)에도
    신경망 모델을 올리기 어렵다. 의존성이 numpy 하나라 재현이 쉽다. 신경망 임베딩보다 의미 파악은 약하다
    → 한계로 기록 (docs/decisions.md). EMBEDDER 를 바꿔 끼울 수 있게 인터페이스를 단순하게 둔다.
입력: 문서별 토큰 목록
출력: 질의에 대한 문서별 코사인 점수
"""
from __future__ import annotations

import math
from collections import Counter

import numpy as np


class LSAEmbedder:
    def __init__(self, docs: list[tuple[str, ...]], dim: int = 64):
        vocab = sorted({t for d in docs for t in d})
        self.index = {t: i for i, t in enumerate(vocab)}
        n = len(docs)
        df = Counter(t for d in docs for t in set(d))
        self.idf = np.array([math.log((1 + n) / (1 + df[t])) + 1 for t in vocab])
        X = np.vstack([self._tfidf(d) for d in docs]) if docs else np.zeros((0, len(vocab)))
        k = max(1, min(dim, min(X.shape) - 1)) if X.size else 1
        U, S, Vt = np.linalg.svd(X, full_matrices=False)
        self.Vt = Vt[:k]                       # 말 → 개념 공간
        self.doc_vecs = self._norm(X @ self.Vt.T)

    def _tfidf(self, tokens: tuple[str, ...]) -> np.ndarray:
        v = np.zeros(len(self.index))
        for t, f in Counter(tokens).items():
            i = self.index.get(t)
            if i is not None:
                v[i] = (1 + math.log(f)) * self.idf[i]
        n = np.linalg.norm(v)
        return v / n if n else v

    @staticmethod
    def _norm(M: np.ndarray) -> np.ndarray:
        n = np.linalg.norm(M, axis=-1, keepdims=True)
        n[n == 0] = 1
        return M / n

    def scores(self, query: tuple[str, ...]) -> np.ndarray:
        q = self._norm(self._tfidf(query) @ self.Vt.T)
        return self.doc_vecs @ q
