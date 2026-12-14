"""
평가용 자료 불러오기

하는 일: 데모 자료 15개를 파싱·분할해 조각 목록을 만들고, 평가 질의의 정답('파일명::발췌')을 조각 번호로 바꾼다.
입력: data/demo/manifest.csv, eval/queries.csv
출력: chunks, manifest(파일명→정답 메타데이터), queries(정답 chunk_id 집합 포함)
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

from kgb.ingest.chunk import Chunk, chunk_document
from kgb.ingest.parse import parse_file

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "data" / "demo"


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


@lru_cache(maxsize=1)
def load_manifest() -> dict[str, dict]:
    with open(DEMO / "manifest.csv", encoding="utf-8") as f:
        return {Path(r["output"]).name: r for r in csv.DictReader(f)}


def load_chunks() -> list[Chunk]:
    chunks: list[Chunk] = []
    for name in load_manifest():
        chunks += chunk_document(parse_file(DEMO / "files" / name))
    return chunks


def load_queries(chunks: list[Chunk]) -> list[dict]:
    out = []
    with open(ROOT / "eval" / "queries.csv", encoding="utf-8") as f:
        for q in csv.DictReader(f):
            gold: set[str] = set()
            for g in filter(None, q["gold"].split(" || ")):
                fname, excerpt = g.split("::", 1)
                hits = [c.chunk_id for c in chunks if c.filename == fname and _norm(excerpt) in _norm(c.text)]
                if not hits:
                    raise ValueError(f"{q['qid']}: 정답 발췌를 찾지 못함 → {g}")
                gold.update(hits)
            out.append({**q, "answerable": q["answerable"] == "1", "gold_ids": gold})
    return out
