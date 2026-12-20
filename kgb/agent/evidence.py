"""
근거 점수·근거 충분성 판단·인용 검증

하는 일:
    1) 근거 점수: 질문의 내용어 중 조각에 있는 비율을 '드문 말일수록 무겁게'(IDF 가중) 잰다.
       자료 어디에도 없는 말(예: '라인업', '연락처')은 가장 무겁게 쳐서, 흔한 말만 맞아도 근거가 있다고 착각하지 않게 한다.
    2) 답의 형태 확인: '얼마'를 물으면 금액, '언제'를 물으면 날짜, '몇 명'을 물으면 수량이 근거에 있어야 한다.
    3) 충분성 판단(sufficiency gate): 1)과 2)를 모두 만족하는 근거가 있어야 recommend 가 허용된다.
    4) 인용 검증: 근거 카드의 인용문이 그 위치의 원문에 실제로 있는지(공백 무시) 확인한다.
입력: SearchIndex, 질문, 검색 결과(Hit)
출력: Evidence(조각·점수·인용문), Sufficiency(판정·이유·빠진 말)
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from kgb.ingest.chunk import Chunk
from kgb.retrieval.index import Hit, SearchIndex
from kgb.retrieval.korean import _KEEP, _kiwi, index_tokens, tokenize

# 근거 충분성 기준: dev 질의(답 있는 15개 + 답 없는 5개)에서만 정했다 (docs/decisions.md "근거 충분성 판단")
SUFFICIENT_MIN = 0.60   # dev: 0.5~0.6 에서 답 있는 질의 통과 12/15, 0.6 에서 답 없는 질의 차단 4/5 로 가장 균형
TOP_K = 5
# 동사·형용사는 바꿔 말하기 쉬워('뽑다'↔'인쇄', '붙이다'↔'게시') 명사보다 가볍게 센다.
# 자료에 아예 없는 명사('라인업', '주무관')가 '답 없음'의 가장 강한 신호다.
VERB_WEIGHT = 0.3

# 질문에 붙지만 내용을 가리키지 않는 말 (형태소 원형 기준)
QUESTION_WORDS = {
    "하다", "있다", "되다", "얼마", "알리", "알려주", "주다", "정하", "쓰다", "어떻", "무엇", "누구", "뭐", "언제",
    "어디", "몇", "왜", "어떠", "이번", "지금", "어느", "받다", "나다", "가다", "오다", "보다", "같다", "많다",
    "처리", "방법",   # '어떻게 처리해/처리 방법'은 방법을 묻는 말이지 내용이 아니다 (자체 점검: '영수증은 어떻게 처리해야 해?'가 세칙 근거가 있는데 막힘)
    "때",   # dev Q23: "…할 때" 의 의존적 쓰임. 자료에 거의 없어 IDF 가 커서 근거 점수를 부당하게 깎았다
}

_AMOUNT_Q = re.compile(r"얼마|금액|비용|총액|잔액|예산")
_DATE_Q = re.compile(r"언제|기한|며칠|날짜|마감일")
_COUNT_Q = re.compile(r"몇\s*(명|장|곳|개|대|회|시간|인분|명분)")
_CONTACT_Q = re.compile(r"연락처|전화번호|이메일|메일 주소")

_AMOUNT = re.compile(r"\d+\s*(원|만\s*원|천\s*원)|\d{1,3}(,\d{3})+")   # 연도(2027) 같은 네 자리 수는 금액이 아니다
_DATE = re.compile(r"\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}\.\s*\d{1,2}\s*\(|\d{4}-\d{2}-\d{2}|\d+\s*일\s*(전|이내)")
_COUNT = re.compile(r"\d+\s*(명|장|곳|개|대|회|시간|인분)")
_CONTACT = re.compile(r"\d{2,3}-\d{3,4}-\d{4}|[\w.]+@[\w.]+")

# 아직 정해지지 않았음을 뜻하는 말: 이런 근거만 있으면 '추천' 대신 '필요한 자료 요청'
PENDING = re.compile(r"다음 회의에서|추후|미정|정하기로|확정되지|논의 예정")


@dataclass
class Evidence:
    chunk: Chunk
    score: float          # IDF 가중 포함률 (0~1)
    quote: str            # 근거 카드에 보일 인용문 (원문 그대로의 한 줄)
    missing: list[str] = field(default_factory=list)   # 조각에 없는 질문 내용어

    def card(self) -> dict:
        c = self.chunk
        return {"chunk_id": c.chunk_id, "file": c.filename, "location": c.location_label(),
                "quote": self.quote, "score": round(self.score, 2), "project": c.project}


@dataclass
class Sufficiency:
    ok: bool
    reason: str
    best: float
    answer_types: list[str]
    missing_terms: list[str]
    pending: list[Evidence]   # '다음 회의에서 정하기로' 같은 미정 근거, 또는 아직 할 일로 남은 업무 지시


@dataclass(frozen=True)
class Term:
    form: str
    noun: bool
    alts: tuple[str, ...]   # 사전의 같은 뜻 말 포함 (총액 → 합계)


def content_terms(query: str) -> list[Term]:
    kiwi, dic = _kiwi()
    out: list[Term] = []
    for t in kiwi.tokenize(query):
        if not (t.tag.startswith(_KEEP) or t.tag in _KEEP):
            continue
        form = t.form.lower()
        verb = t.tag in ("VV", "VA")
        if (verb and len(form) == 1) or form in QUESTION_WORDS or any(x.form == form for x in out):
            continue
        alts = [form] + [a for syn in dic.get(t.form, []) for a in tokenize(syn, expand=False)]
        out.append(Term(form, not verb, tuple(dict.fromkeys(alts))))
    return out


def idf_table(index: SearchIndex) -> dict[str, float]:
    if not hasattr(index, "_idf"):
        n = len(index.token_sets)
        df: dict[str, int] = {}
        for s in index.token_sets:
            for t in s:
                df[t] = df.get(t, 0) + 1
        index._idf = {t: math.log((n + 1) / (d + 0.5)) for t, d in df.items()}
        index._idf_max = math.log((n + 1) / 0.5)
    return index._idf


def weighted_coverage(index: SearchIndex, terms: list[Term], chunk_pos: int) -> tuple[float, list[str]]:
    if not terms:
        return 0.0, []
    idf = idf_table(index)
    have = index.token_sets[chunk_pos]
    total = got = 0.0
    missing = []
    for t in terms:
        w = idf.get(t.form, index._idf_max) * (1.0 if t.noun else VERB_WEIGHT)
        total += w
        if any(a in have for a in t.alts):
            got += w
        else:
            missing.append(t.form)
    return got / total, missing


def answer_types(query: str) -> list[str]:
    types = []
    if _COUNT_Q.search(query):
        types.append("count")
    elif _AMOUNT_Q.search(query):
        types.append("amount")
    if _DATE_Q.search(query):
        types.append("date")
    if _CONTACT_Q.search(query):
        types.append("contact")
    return types


_TYPE_RE = {"amount": _AMOUNT, "date": _DATE, "count": _COUNT, "contact": _CONTACT}


def lines_of(text: str) -> list[str]:
    """줄 목록. 머리의 '- ', '-> ' 표시는 뗀다 (뗀 뒤에도 원문의 부분 문자열이라 인용 검증을 통과한다)"""
    out = []
    for ln in text.splitlines():
        ln = re.sub(r"^[\s\->]+", "", ln).strip()
        if ln:
            out.append(ln)
    return out


def cite(chunk: Chunk, quote: str) -> str:
    """인용문을 원문 그대로의 글로 맞춘다.
    표의 한 행을 다시 쓴 조각('[업무 지시] 재정국: … (기한 …)', '[집행내역] 항목: … | 증빙: 없음')에서 뽑은 인용은
    화면의 원문(행 그대로)과 다르므로, 그 행의 원문 전체로 바꾼다. 이미 원문에 있으면 그대로."""
    src = chunk.source or chunk.text
    if _squash(quote) in _squash(src):
        return quote
    if len(chunk.block_ids) == 1:
        return src.strip()
    return quote   # 여러 블록 조각인데 원문에 없으면 그대로 둔다 → quote_in_chunk 에서 걸린다


def best_line(chunk: Chunk, focus: str, prefer: str | None = None) -> str:
    """조각에서 focus(질문이나 항목 문장)와 가장 많이 겹치는 한 줄. 인용문으로 쓴다 (원문 그대로)"""
    want = set(index_tokens(focus))   # 형태소 + 글자 2-gram: 형태소 분석이 틀려도('다과비') 줄을 맞춘다
    best, best_s = "", -1.0
    header = " | ".join(chunk.table[0]).strip() if chunk.table else None
    for i, ln in enumerate(lines_of(chunk.text)):
        if i == 0 and chunk.part in ("논의", "결정", "보고") and len(lines_of(chunk.text)) > 1:
            continue   # 안건 제목 줄보다 내용 줄을 인용
        if header and ln.strip() == header:
            continue   # 표 머리 행은 내용이 아니다
        s = len(want & set(index_tokens(ln)))
        if prefer and _TYPE_RE[prefer].search(ln):
            s += 0.5
        if s > best_s:
            best, best_s = ln, s
    return cite(chunk, best or chunk.text.strip()[:120])


def score_hits(index: SearchIndex, query: str, hits: list[Hit]) -> list[Evidence]:
    terms = content_terms(query)
    pos = {c.chunk_id: i for i, c in enumerate(index.chunks)}
    types = answer_types(query)
    out = []
    for h in hits:
        p = pos.get(h.chunk.chunk_id)
        if p is None:
            continue
        cov, missing = weighted_coverage(index, terms, p)
        out.append(Evidence(h.chunk, cov, best_line(h.chunk, query, types[0] if types else None), missing))
    return out


def judge(query: str, evidence: list[Evidence], threshold: float = SUFFICIENT_MIN) -> Sufficiency:
    """근거 충분성 판단. ok=False 면 recommend 가 막힌다"""
    types = answer_types(query)
    related = [e for e in evidence if e.score >= threshold]
    best = max((e.score for e in evidence), default=0.0)
    missing_terms = sorted(set.intersection(*(set(e.missing) for e in evidence))) if evidence else [t.form for t in content_terms(query)]
    pending = [e for e in related if PENDING.search(e.chunk.text)
               or (e.chunk.part in ("결정", "업무지시") and not _answers(e, types))]
    if not content_terms(query):
        return Sufficiency(False, "질문에 찾을 내용어가 없음", best, types, [], [])
    if not related:
        return Sufficiency(False, f"질문의 핵심어를 충분히 담은 자료가 없음 (최고 {best:.2f} < {threshold})",
                           best, types, missing_terms, [])
    lacking = [t for t in types if not any(_TYPE_RE[t].search(e.chunk.text) for e in related)]
    if lacking:
        names = {"amount": "금액", "date": "날짜", "count": "수량", "contact": "연락처"}
        return Sufficiency(False, "관련 자료는 있으나 묻는 " + "·".join(names[t] for t in lacking) + "이(가) 자료에 없음",
                           best, types, missing_terms, pending)
    return Sufficiency(True, f"핵심어 포함 근거 {len(related)}건 (최고 {best:.2f})", best, types, missing_terms, pending)


def _answers(e: Evidence, types: list[str]) -> bool:
    return bool(types) and all(_TYPE_RE[t].search(e.chunk.text) for t in types)


# ── 인용 검증 (P1 grounding.ts 를 옮김: 공백 무시 부분 문자열 일치) ─────────────────────────────
_MASKED = re.compile(r"\[[^\[\]]{1,6}가림\]")


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def quote_in_chunk(quote: str, chunk: Chunk) -> bool:
    """인용문이 원문(chunk.source)에 그대로 있는가 (공백 무시). 다시 쓴 검색용 글(chunk.text)은 기준이 아니다."""
    q, src = _squash(quote), _squash(chunk.source or chunk.text)
    if _MASKED.search(q):                       # 개인정보를 가린 원문을 보고 옮긴 인용: 가린 자리는 아무 글자(짧게)로 본다
        parts = _MASKED.split(q)
        if sum(len(p) for p in parts) < 4:
            return False
        return re.search(".{1,40}?".join(re.escape(p) for p in parts), src) is not None
    return len(q) >= 4 and q in src
