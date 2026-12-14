"""
하이브리드 검색 색인

하는 일:
    조각 목록으로 BM25(키워드)와 LSA(로컬 임베딩) 색인을 만들고, 두 순위를
    Reciprocal Rank Fusion(RRF: 점수 = Σ 1/(60+순위))으로 합친다.
    검색 범위를 좁히는 필터(사업 그룹 등)와, 근거 충분성 판단에 쓰는 '질의어 포함률'도 함께 돌려준다.
입력: Chunk 목록 (kgb/ingest/chunk.py), 질의 문자열
출력: Hit 목록 (조각, 결합 점수, 방법별 점수·순위, 질의어 포함률)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

import numpy as np

from kgb.ingest.chunk import Chunk

from .bm25 import BM25
from .dense import LSAEmbedder
from .korean import index_tokens, tokenize

RRF_K = 60
# 질문에 자주 붙지만 내용을 가리지 않는 말 (포함률 계산에서 뺀다)
_GENERIC = {"하다", "있다", "되다", "얼마", "알리", "주다", "정하", "쓰다", "어떻", "무엇", "누구"}


@dataclass
class Hit:
    chunk: Chunk
    score: float            # 사용한 방법의 최종 점수 (hybrid 면 RRF)
    bm25: float
    dense: float
    rank_bm25: int | None   # 1부터, 점수 0이면 None
    rank_dense: int
    coverage: float         # 질의의 내용어 중 이 조각에 있는 비율 (0~1)


def index_text(c: Chunk) -> str:
    """색인에 넣는 글: 파일명·문서 제목·절 제목(+배정된 사업 그룹)을 붙여 조각만 떼어 봐도 맥락이 남게 한다.
    파일명을 넣는 이유: 정산 xlsx 는 제목 줄이 없어 '무엇의 정산인지'가 파일명에만 있다 (dev Q19·Q25 실패 원인)"""
    stem = re.sub(r"[_\-]+", " ", c.filename.rsplit(".", 1)[0])
    project = f"\n사업: {c.project}" if c.project else ""
    return f"{stem}\n{c.doc_title}\n{c.section}{project}\n{c.text}"


class SearchIndex:
    def __init__(self, chunks: list[Chunk]):
        self.chunks = chunks
        self.tokens = [index_tokens(index_text(c)) for c in chunks]
        self.token_sets = [set(tokenize(index_text(c))) for c in chunks]  # 포함률은 형태소로만
        self.bm25 = BM25(self.tokens)
        self.dense = LSAEmbedder(self.tokens) if chunks else None

    def query_terms(self, query: str) -> set[str]:
        return {t for t in tokenize(query) if t not in _GENERIC}

    def search(self, query: str, k: int = 10, method: str = "hybrid",
               where: Callable[[Chunk], bool] | None = None) -> list[Hit]:
        if not self.chunks:
            return []
        q = index_tokens(query)
        terms = self.query_terms(query)
        allowed = np.array([where(c) if where else True for c in self.chunks])
        b = np.where(allowed, self.bm25.scores(q), -1.0)
        d = np.where(allowed, self.dense.scores(q), -2.0)
        rb = _ranks(b, positive_only=True)
        rd = _ranks(d)
        if method == "bm25":
            final = np.where(b > 0, b, -1.0)
        elif method == "dense":
            final = d
        else:  # hybrid: RRF
            final = np.array([(1 / (RRF_K + rb[i]) if rb[i] else 0) + 1 / (RRF_K + rd[i]) for i in range(len(b))])
            final = np.where(allowed, final, -1.0)
        order = [i for i in np.argsort(-final, kind="stable") if allowed[i] and final[i] > (0 if method == "bm25" else -1)]
        hits = []
        for i in order[:k]:
            cov = len(terms & self.token_sets[i]) / len(terms) if terms else 0.0
            hits.append(Hit(self.chunks[i], float(final[i]), float(b[i]), float(d[i]), rb[i], rd[i], cov))
        return hits


def _ranks(scores: np.ndarray, positive_only: bool = False) -> list[int | None]:
    order = np.argsort(-scores, kind="stable")
    ranks: list[int | None] = [None] * len(scores)
    for r, i in enumerate(order, start=1):
        if positive_only and scores[i] <= 0:
            continue
        ranks[i] = r
    return ranks
