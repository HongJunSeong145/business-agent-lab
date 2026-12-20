"""
평가 실행: python -m eval.run

하는 일:
    1) 검색(AC2): 방법별 Precision@5, Recall@10, nDCG@10, MRR, 응답 시간(p50/p95)을 dev/test 로 나눠 잰다
       방법: P1 기준선 / BM25 / Dense(LSA) / Hybrid(RRF) / Hybrid+그룹 (그룹은 kgb/groups.py 가 있을 때)
    2) 일반론 차단(AC3), 에이전트 행동 선택(AC4)은 해당 모듈이 생기면 같은 명령에 추가된다
입력: data/demo (자료), eval/queries.csv, eval/scenarios.json
출력: 표준 출력 + eval/results/latest.md (마크다운 표, 커밋 대상)

옵션:
    --section retrieval|abstain|agent|task|minutes|all   (기본 all. task = 업무 도움 요청 시나리오, 참고용,
              minutes = 자유 서술 회의록에서 할 일 추출)
    --live    에이전트 평가에 실제 LLM(Anthropic)을 쓴다. 없으면 규칙 기반 정책으로만 잰다
    --repeat N  --live 일 때 시나리오 반복 횟수 (기본 3)
"""
from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path

from kgb.retrieval.index import SearchIndex

from .corpus import load_chunks, load_manifest, load_queries
from .metrics import mrr, ndcg_at, percentile, precision_at, recall_at
from .p1_baseline import p1_context

RESULTS = Path(__file__).resolve().parent / "results"


def retrieval_methods(chunks, manifest, index):
    """방법 이름 → (질의 dict → 순위 매긴 chunk_id 목록)"""
    methods = {
        "P1 기준선": lambda q: p1_context(chunks, manifest, q["context_project"]),
        "BM25": lambda q: [h.chunk.chunk_id for h in index.search(q["query"], k=10, method="bm25")],
        "Dense(LSA)": lambda q: [h.chunk.chunk_id for h in index.search(q["query"], k=10, method="dense")],
        "Hybrid(RRF)": lambda q: [h.chunk.chunk_id for h in index.search(q["query"], k=10)],
    }
    try:
        from kgb.groups import GroupedRetriever
    except ImportError:
        return methods
    grouped = GroupedRetriever(chunks, index)
    methods["Hybrid+그룹"] = lambda q: [h.chunk.chunk_id for h in grouped.search(q["query"], project=q["context_project"], k=10)]
    return methods


def eval_retrieval(lines: list[str]) -> dict:
    chunks = load_chunks()
    manifest = load_manifest()
    index = SearchIndex(chunks)
    queries = [q for q in load_queries(chunks) if q["answerable"]]
    methods = retrieval_methods(chunks, manifest, index)
    summary = {}
    lines.append("## AC2 검색 정확도 (답 있는 질의 30개)\n")
    lines.append(f"자료 15개, 조각 {len(chunks)}개. P1 기준선의 '포함률'은 순위와 관계없이 정답 조각이 LLM에 전달된 비율.\n")
    lines.append("| 방법 | 분할 | P@5 | Recall@10 | nDCG@10 | MRR | 포함률 | p50 ms | p95 ms |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    per_query: dict[str, dict[str, float]] = {}
    for name, fn in methods.items():
        for split in ("dev", "test", "all"):
            qs = [q for q in queries if split == "all" or q["split"] == split]
            vals = {"p5": [], "r10": [], "ndcg": [], "mrr": [], "cover": [], "ms": []}
            for q in qs:
                t0 = time.perf_counter()
                ranked = fn(q)
                vals["ms"].append((time.perf_counter() - t0) * 1000)
                g = q["gold_ids"]
                vals["p5"].append(precision_at(ranked, g, 5))
                vals["r10"].append(recall_at(ranked, g, 10))
                vals["ndcg"].append(ndcg_at(ranked, g, 10))
                vals["mrr"].append(mrr(ranked, g))
                vals["cover"].append(recall_at(ranked, g, 10**6))
                if split == "all":
                    per_query.setdefault(q["qid"], {})[name] = recall_at(ranked, g, 10)
            m = {k: statistics.mean(v) for k, v in vals.items() if k != "ms"}
            summary[(name, split)] = m
            lines.append(f"| {name} | {split} | {m['p5']:.2f} | {m['r10']:.2f} | {m['ndcg']:.2f} | {m['mrr']:.2f} | "
                         f"{m['cover']:.2f} | {percentile(vals['ms'], 50):.1f} | {percentile(vals['ms'], 95):.1f} |")
    # 질의별 Recall@10 (실패 사례를 숨기지 않는다)
    names = list(methods)
    lines.append("\n<details><summary>질의별 Recall@10</summary>\n")
    lines.append("| qid | 분할 | 질의 | " + " | ".join(names) + " |")
    lines.append("|---|---|---|" + "---|" * len(names))
    for q in queries:
        row = per_query[q["qid"]]
        lines.append(f"| {q['qid']} | {q['split']} | {q['query']} | " + " | ".join(f"{row[n]:.2f}" for n in names) + " |")
    lines.append("\n</details>\n")
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="KGB_Agent 2.0 평가")
    ap.add_argument("--section", default="all", choices=["retrieval", "abstain", "agent", "task", "minutes", "all"])
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--repeat", type=int, default=3)
    args = ap.parse_args(argv)
    lines = ["# 평가 결과 (`python -m eval.run`)\n"]
    if args.section in ("retrieval", "all"):
        eval_retrieval(lines)
    if args.section in ("abstain", "all"):
        try:
            from .run_agent import eval_abstain
            eval_abstain(lines, live=args.live)
        except ImportError:
            lines.append("## AC3 — 아직 구현 전\n")
    if args.section in ("agent", "all"):
        try:
            from .run_agent import eval_scenarios
            eval_scenarios(lines, live=args.live, repeat=args.repeat)
        except ImportError:
            lines.append("## AC4 — 아직 구현 전\n")
    if args.section in ("task", "all"):
        from .run_agent import eval_task_scenarios
        eval_task_scenarios(lines, live=args.live, repeat=args.repeat)
    if args.section in ("minutes", "all"):
        from .run_minutes import eval_minutes
        eval_minutes(lines, live=args.live, repeat=args.repeat)
    text = "\n".join(lines)
    print(text)
    if args.section == "all":
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / ("latest_live.md" if args.live else "latest.md")).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
