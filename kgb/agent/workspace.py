"""
에이전트 작업 공간: 올라온 자료, 사업 배정, 업무 보드, 보드 변경 제안

하는 일: 파일을 읽어 조각으로 만들고(ingest), 사업 그룹을 배정하고, 검색기를 최신 상태로 유지한다.
    업무 보드는 사용자가 승인한 것만 바뀐다. 에이전트는 proposals 에 제안만 쌓는다.
입력: 파일 경로, 오늘 날짜, (선택) 업무 보드 초기 상태
출력: Workspace 객체 (chunks, files, board, proposals, retriever)
"""
from __future__ import annotations

import copy
import itertools
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from kgb.groups import DEMO_PROJECTS, Assignment, GroupedRetriever, assign_projects
from kgb.ingest.chunk import Chunk, chunk_document
from kgb.ingest.parse import parse_file

_ids = itertools.count(1)


@dataclass
class Task:
    title: str
    department: str
    due: str | None = None          # YYYY-MM-DD
    status: str = "todo"            # todo | doing | done
    project: str | None = None
    source: str | None = None       # 출처 조각 id (회의 결정·업무 지시)
    id: str = field(default_factory=lambda: f"T{next(_ids)}")

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class FileInfo:
    filename: str
    doc_type: str
    doc_date: str | None
    n_chunks: int
    project: str | None = None      # None = 아직 배정 전
    assign_reason: str = ""


class Workspace:
    def __init__(self, today: date, projects: dict[str, str] | None = None, board: list[Task] | None = None):
        self.today = today
        # None 일 때만 데모 사업(평가·시나리오용). 빈 사업표 {} 는 '사업 없음' 그대로 — 데모 사업으로 바꾸지 않는다
        self.projects = dict(DEMO_PROJECTS if projects is None else projects)
        self.chunks: list[Chunk] = []
        self.files: dict[str, FileInfo] = {}
        self.board: list[Task] = list(board or [])
        self.proposals: list[dict] = []
        self.feedback: list[dict] = []      # 이전 추천에 남긴 피드백 (feedback.py 형식, 웹 서비스가 채움)
        self._retriever: GroupedRetriever | None = None

    # ── 자료 넣기 ──
    def add_file(self, path: str | Path) -> FileInfo:
        doc = parse_file(Path(path))
        cs = chunk_document(doc)
        name = Path(path).name
        self.chunks = [c for c in self.chunks if c.filename != name] + cs
        info = FileInfo(name, cs[0].doc_type if cs else "other", cs[0].doc_date if cs else None, len(cs))
        self.files[name] = info
        self._retriever = None
        return info

    def add_parsed(self, name: str, cs: list[Chunk]) -> FileInfo:
        """이미 분할한 조각을 넣는다 (웹: DB 에 저장된 파일을 매 요청마다 다시 읽지 않도록)"""
        self.chunks = [c for c in self.chunks if c.filename != name] + cs
        info = FileInfo(name, cs[0].doc_type if cs else "other", cs[0].doc_date if cs else None, len(cs))
        self.files[name] = info
        self._retriever = None
        return info

    def preload(self, paths: list[Path]) -> None:
        """미리 올려 둔 자료: 한꺼번에 넣고 사업을 배정한다 (업로드된 새 파일은 assign_group 도구가 배정)"""
        for p in paths:
            self.add_file(p)
        for name, a in assign_projects(self.chunks, self.projects).items():
            self.files[name].project, self.files[name].assign_reason = a.project, a.reason
        self._retriever = None

    def assign_file(self, filename: str) -> Assignment:
        """filename 의 사업만 정한다. 다른 파일의 배정은 바꾸지 않는다 (사본에서 계산)"""
        trial = [copy.copy(c) for c in self.chunks]
        result = assign_projects(trial, self.projects)
        by_id = {c.chunk_id: c.project for c in trial}
        for c in self.chunks:
            if c.filename == filename:
                c.project = by_id[c.chunk_id]
        a = result[filename]
        self.files[filename].project, self.files[filename].assign_reason = a.project, a.reason
        self._retriever = None
        return a

    def set_project(self, filename: str, project: str, reason: str) -> None:
        """사업을 직접 정한다 (LLM 이 원문을 읽고 판단한 경우). 조각의 사업도 바꿔 검색 범위가 따라가게"""
        for c in self.chunks:
            if c.filename == filename:
                c.project = project
        self.files[filename].project, self.files[filename].assign_reason = project, reason
        self._retriever = None

    # ── 조회 ──
    @property
    def retriever(self) -> GroupedRetriever:
        if self._retriever is None:
            self._retriever = GroupedRetriever(self.chunks, projects=self.projects, assign=False)
        return self._retriever

    def chunk(self, chunk_id: str) -> Chunk | None:
        return next((c for c in self.chunks if c.chunk_id == chunk_id), None)

    def file_chunks(self, filename: str) -> list[Chunk]:
        return [c for c in self.chunks if c.filename == filename]

    def task(self, task_id: str) -> Task | None:
        return next((t for t in self.board if t.id == task_id), None)

    def project_docs(self, project: str) -> dict[str, int]:
        """사업별 자료 현황 (관찰에 넣는다): 문서 종류 → 파일 수"""
        out: dict[str, int] = {}
        for f in self.files.values():
            if f.project == project:
                out[f.doc_type] = out.get(f.doc_type, 0) + 1
        return out
