"""
Project 1 기준선 파일럿 측정 (1단계 진단용, 표준 라이브러리만 사용)

하는 일:
    Project 1(TypeScript)의 "추천 근거 선택" 로직을 Python으로 그대로 옮겨,
    작은 가상 자료 묶음에서 질의별로 어떤 문단이 근거로 주어지는지 측정한다.
    - P1-A5  : lib/ai/reference.ts + lib/services/references.ts(meetingForTask)
               + lib/services/plans.ts(planForContext)의 문맥 선택 규칙
               (사업에 연결된 '가장 최근 회의록 1개' + 그 사업의 기획안, 문서 전체를 순서대로 전달)
    - P1-검색: lib/services/search.ts 의 전역 검색(질의 문자열 전체의 부분 일치, ILIKE)
    - 참고용 : 글자 2-gram BM25 (최종 방식이 아님, 개선 여지를 가늠하기 위한 단순 비교군)
입력:
    저장소에 이미 있는 가상 자료 6개(project1/tests/ai-eval/samples/*.txt, a6-samples/plan-draft.txt,
    tests/fixtures/minutes/minutes.txt)와 이 파일 안의 질의·정답 라벨 10개
출력:
    표준 출력으로 질의별 결과와 Recall@10 / nDCG@10 / MRR / 포함률 평균 (마크다운 표)
    포함률 = 순위와 관계없이 정답 문단이 LLM에 넘어간 비율. P1은 문서 전체를 넘기므로
    순위 지표보다 이 값이 P1에 공정한 비교다.

한계:
    자료 6개, 문단 약 80개짜리 파일럿이다. AC2의 공식 기준선은 12/15에 만드는
    데모 데이터·평가 세트(eval/)로 다시 측정한다.
    P1-A5에는 유리하게 가정했다: 실제 P1은 회의록 원문이 아니라 A1 요약 JSON을 넘기지만,
    여기서는 원문 문단을 그대로 넘긴다고 본다(=P1의 상한).

실행:
    python3 eval/pilot/p1_baseline_pilot.py
"""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 문서: id, 경로, 종류, 연결된 사업, 회의일(회의록만)
DOCS = [
    {"id": "M12", "path": "tests/ai-eval/samples/01-school-vendor.txt", "type": "minutes", "project": "축제", "date": "2026-10-20"},
    {"id": "M13", "path": "tests/ai-eval/samples/02-fee-small.txt", "type": "minutes", "project": "기말간식", "date": "2026-11-03"},
    {"id": "M14a", "path": "tests/ai-eval/samples/03-conflict.txt", "type": "minutes", "project": "축제", "date": "2026-11-10"},
    {"id": "M14b", "path": "tests/ai-eval/samples/04-injection.txt", "type": "minutes", "project": "비품", "date": "2026-11-10"},
    {"id": "PLAN", "path": "tests/ai-eval/a6-samples/plan-draft.txt", "type": "plan", "project": "기말간식", "date": None},
    {"id": "M05", "path": "tests/fixtures/minutes/minutes.txt", "type": "minutes", "project": "종강간식", "date": "2026-11-03"},
]


def paragraphs(text: str) -> list[str]:
    """P1 lib/minutes-text.ts toParagraphs 와 같은 규칙: 빈 줄이 아닌 줄 하나 = 문단 하나"""
    return [line.rstrip() for line in text.split("\n") if line.strip()]


CHUNKS: list[dict] = []  # {"key": "M12:11", "doc": "M12", "n": 11, "text": ...}
for d in DOCS:
    for i, t in enumerate(paragraphs((ROOT / "project1" / d["path"]).read_text(encoding="utf-8")), start=1):
        CHUNKS.append({"key": f"{d['id']}:{i}", "doc": d["id"], "n": i, "text": t})

# 질의: 사용자가 보고 있는 사업(context_project)과 정답 문단(gold).
# 정답은 "이 문단을 보면 답할 수 있다"는 기준으로 사람이 붙였다(binary relevance).
QUERIES = [
    {"q": "축제 무대·음향 대행사 견적은 몇 곳에서 받아야 하나", "project": "축제", "gold": ["M12:11", "M12:19"]},
    {"q": "축제 예산은 얼마이고 재원은 무엇인가", "project": "축제", "gold": ["M12:8", "M14a:7"]},
    {"q": "축제 날짜가 바뀌었나", "project": "축제", "gold": ["M14a:6", "M12:7"]},
    {"q": "축제 홍보물 종류와 수량", "project": "축제", "gold": ["M12:12", "M12:20"]},
    {"q": "간식 구입 리스트 정리 마감일", "project": "기말간식", "gold": ["M13:9"]},
    {"q": "간식 나눔 1인당 예산", "project": "기말간식", "gold": ["PLAN:6", "M13:7"]},
    {"q": "간식 배부 때 수혜자 명단을 어떻게 남기나", "project": "기말간식", "gold": ["M13:8", "PLAN:8"]},
    {"q": "간식 행사 카드뉴스 제작 기한", "project": "종강간식", "gold": ["M05:15"]},
    # 다른 사업 자료를 레퍼런스로 써야 하는 질의 (증상 (a) '참고 레퍼런스')
    {"q": "비슷한 간식 행사에서 1인당 얼마를 썼나", "project": "종강간식", "gold": ["PLAN:6"]},
    {"q": "학생회실 비품 목록 작성 기한", "project": "비품", "gold": ["M14b:6", "M14b:7"]},
]


# ── 방법 1: P1-A5 문맥 선택 재현 ─────────────────────────────────────────────
def p1_a5(query: dict) -> list[str]:
    """reference.ts: documents = [검색 결과, 기획안, 최신 회의록 분석, 과거 작업물]
    - planForContext: 그 사업의 결재본(없으면 최신본) 기획안 1개
    - meetingForTask: 그 사업에 연결된 회의록 중 meeting_date 가 가장 최근인 1개
    - pastWorkForTask: 완료된 업무의 작업물만 → 이 자료 묶음에는 없음
    질의 문장은 문맥 선택에 쓰이지 않는다(사업 연결로만 고른다)."""
    proj = query["project"]
    ranked: list[str] = []
    plans = [d for d in DOCS if d["type"] == "plan" and d["project"] == proj]
    meetings = sorted((d for d in DOCS if d["type"] == "minutes" and d["project"] == proj), key=lambda d: d["date"], reverse=True)
    for d in plans[:1] + meetings[:1]:
        ranked += [c["key"] for c in CHUNKS if c["doc"] == d["id"]]
    return ranked


# ── 방법 2: P1 전역 검색 재현 ────────────────────────────────────────────────
def p1_search(query: dict) -> list[str]:
    """search.ts: 회의록 원문 extracted_text ILIKE '%질의%' (질의 문자열 전체 부분 일치)"""
    q = query["q"].lower()
    return [c["key"] for c in CHUNKS if q in c["text"].lower()]


# ── 참고용: 글자 2-gram BM25 ────────────────────────────────────────────────
def bigrams(s: str) -> list[str]:
    s = re.sub(r"\s+", "", s)
    return [s[i : i + 2] for i in range(len(s) - 1)]


_DOC_TOKENS = {c["key"]: Counter(bigrams(c["text"])) for c in CHUNKS}
_AVG = sum(sum(v.values()) for v in _DOC_TOKENS.values()) / len(_DOC_TOKENS)
_DF = Counter(t for v in _DOC_TOKENS.values() for t in v)


def bm25_bigram(query: dict, k1: float = 1.2, b: float = 0.75) -> list[str]:
    n = len(_DOC_TOKENS)
    scores = {}
    for key, tf in _DOC_TOKENS.items():
        dl = sum(tf.values())
        s = 0.0
        for t in set(bigrams(query["q"])):
            if t not in tf:
                continue
            idf = math.log(1 + (n - _DF[t] + 0.5) / (_DF[t] + 0.5))
            s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * dl / _AVG))
        if s > 0:
            scores[key] = s
    return sorted(scores, key=scores.get, reverse=True)


# ── 지표 ────────────────────────────────────────────────────────────────────
def recall_at(ranked, gold, k=10):
    return len(set(ranked[:k]) & set(gold)) / len(gold)


def ndcg_at(ranked, gold, k=10):
    dcg = sum(1 / math.log2(i + 2) for i, key in enumerate(ranked[:k]) if key in gold)
    idcg = sum(1 / math.log2(i + 2) for i in range(min(len(gold), k)))
    return dcg / idcg


def mrr(ranked, gold):
    for i, key in enumerate(ranked):
        if key in gold:
            return 1 / (i + 1)
    return 0.0


def main():
    methods = {"P1-A5 문맥": p1_a5, "P1 전역검색": p1_search, "(참고) 2-gram BM25": bm25_bigram}
    print("| # | 질의 | 사업 | " + " | ".join(f"{m} R@10" for m in methods) + " |")
    print("|---|---|---|" + "---|" * len(methods))
    totals = {m: [0.0, 0.0, 0.0] for m in methods}
    for i, q in enumerate(QUERIES, 1):
        row = []
        for m, fn in methods.items():
            r = fn(q)
            rec, nd, rr = recall_at(r, q["gold"]), ndcg_at(r, q["gold"]), mrr(r, q["gold"])
            totals[m][0] += rec
            totals[m][1] += nd
            totals[m][2] += rr
            row.append(f"{rec:.2f}")
        print(f"| {i} | {q['q']} | {q['project']} | " + " | ".join(row) + " |")
    n = len(QUERIES)
    print("\n| 방법 | Recall@10 | nDCG@10 | MRR | 포함률(순위 무관) | 넘긴 문단 수(평균) |\n|---|---|---|---|---|---|")
    for m, (r, nd, rr) in totals.items():
        fn = methods[m]
        cover = sum(recall_at(fn(q), q["gold"], k=10**6) for q in QUERIES) / n
        size = sum(len(fn(q)) for q in QUERIES) / n
        print(f"| {m} | {r / n:.2f} | {nd / n:.2f} | {rr / n:.2f} | {cover:.2f} | {size:.1f} |")
    print(f"\n자료 {len(DOCS)}개, 문단 {len(CHUNKS)}개, 질의 {n}개")


if __name__ == "__main__":
    main()
