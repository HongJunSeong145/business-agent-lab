"""
Project 1 근거 선택 로직의 Python 이식 (AC2 기준선)

P1 코드(project1/lib/ai/reference.ts, lib/services/references.ts meetingForTask, lib/services/plans.ts planForContext):
  - 질의 내용은 근거 선택에 쓰지 않는다. 사용자가 보고 있는 사업에 '연결된' 자료만 쓴다
  - 그 사업의 기획안 1개(최신) + 그 사업의 회의록 중 회의일이 가장 최근인 1개 → 문서 전체를 순서대로 LLM에 넘김
  - 정산·결과보고·세칙·다른 사업·이전 기수 자료는 쓰지 않는다 (과거 작업물은 '완료 업무의 첨부'만 해당 — 데모에 없음)
P1에 유리한 가정: 실제 P1은 회의록을 A1 요약 JSON으로 넘기지만 여기서는 원문 조각을 넘긴다고 본다.
사업 연결은 P1의 DB 연결 관계를 대신해 manifest.csv 의 정답 사업을 쓴다 (P1에 유리).
"""
from __future__ import annotations

from kgb.ingest.chunk import Chunk


def p1_context(chunks: list[Chunk], manifest: dict[str, dict], project: str) -> list[str]:
    if not project:
        return []
    by_file: dict[str, list[Chunk]] = {}
    for c in chunks:
        by_file.setdefault(c.filename, []).append(c)
    meta = {f: manifest[f] for f in by_file}
    plans = sorted((f for f, m in meta.items() if m["project"] == project and m["doc_type"] == "plan"),
                   key=lambda f: meta[f]["doc_date"], reverse=True)
    minutes = sorted((f for f, m in meta.items() if m["project"] == project and m["doc_type"] == "minutes"),
                     key=lambda f: meta[f]["doc_date"], reverse=True)
    picked = plans[:1] + minutes[:1]
    return [c.chunk_id for f in picked for c in by_file[f]]
