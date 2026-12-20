"""
Group Partitioning (해석에 의한 구현 — docs/proposal_mapping.md C절)

하는 일:
    자료와 업무를 성격별 그룹으로 나눈다.
      자료 그룹 = (사업, 문서 성격)    예: (가을축제, 정산), (공통, 세칙)
      업무 그룹 = (부서, 진행 단계)    예: (재정국, 정산), (홍보국, 준비)
    그룹은 실제로 쓰인다:
      1) 검색 범위 좁히기: 지금 보고 있는 사업 그룹의 순위를 전체 순위와 RRF로 합쳐 앞세우되,
         다른 사업·공통 자료(세칙, 이전 기수 결과보고서)도 빠지지 않게 한다 (증상 a2·a3)
      2) 다양성 조정: 상위 결과가 한 문서에 몰리지 않게 문서당 조각 수를 제한한다
      3) 국서별 업무 공간에서 업무를 (국서, 진행 단계)로 묶는다 (task_group, task_stage)
    사업 배정 (2단계):
      ① 이름 단계: 사업 이름의 글자 2-gram 이 '파일명 + 문서 제목 + 조각'에 절반 이상 나오면 배정 (확실한 것만)
      ② 그룹 단계: ①에서 정해진 자료로 사업 그룹마다 '말 분포'(TF-IDF 중심)를 만들고, 남은 자료를
         가장 비슷한 그룹에 배정한다. 유사도가 낮거나 1·2등 차이가 작으면 '공통'으로 둔다.
         → '축제'처럼 줄여 쓴 회의록, 제목 없는 정산 파일, 이전 기수 보고서도 내용으로 묶인다.
      회의록은 안건마다 따로 배정한다 (한 회의록에 여러 사업 안건이 있다).
      사용자가 바꿀 수 있다 (웹 화면의 그룹 수정 → Chunk.project 갱신).
입력: Chunk 목록, 사업 목록(이름)
출력: Chunk.project 를 채운 목록, 그룹별 묶음, 그룹 단위 검색 결과
"""
from __future__ import annotations

import copy
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from kgb.ingest.chunk import Chunk
from kgb.retrieval.index import RRF_K, Hit, SearchIndex
from kgb.retrieval.korean import index_tokens, tokenize

COMMON = "공통"
ASSIGN_MIN = 0.5        # 사업 이름 토큰의 절반 이상이 나와야 배정 (근거: docs/decisions.md "사업 배정")
PER_DOC_LIMIT = 3       # 상위 결과에서 한 문서당 최대 조각 수 (다양성 조정, 기본 꺼짐: dev 에서 손해)
LOCAL_WEIGHT = 0.5      # 사업 그룹 순위의 RRF 가중 (dev 에서 0~1 중 선택, docs/decisions.md "그룹 검색")
SIM_MIN = 0.15          # 그룹 단계: 그룹 중심과의 코사인 유사도 하한
SIM_MARGIN = 1.3        # 그룹 단계: 1등이 2등보다 이 배수 이상 높아야 배정 (애매하면 공통)

# 데모 사업 목록. 실제 앱에서는 사용자가 사업을 만들 때 입력한 이름을 쓴다.
DEMO_PROJECTS = {
    "가을축제": "가을 축제 온새미로",
    "간식나눔": "기말고사 간식 나눔 꿀잠 키트",
    "취업특강": "취업 특강 외국계 기업 현직자",
    "사전설명회": "새내기 배움터 사전 설명회",
}


@dataclass
class Assignment:
    project: str
    score: float
    reason: str


def _score(name: str, text: str) -> float:
    """사업 이름의 2-gram 중 본문에 있는 비율 (띄어쓰기 차이: '꿀잠 키트'↔'꿀잠키트'에 강하다)"""
    want = {t for t in index_tokens(name) if t.startswith("#")}
    have = {t for t in index_tokens(text) if t.startswith("#")}
    return len(want & have) / len(want) if want else 0.0


def assign_text(text: str, projects: dict[str, str]) -> Assignment:
    scored = sorted(((_score(name, text), key) for key, name in projects.items()), reverse=True)
    best, key = scored[0] if scored else (0.0, COMMON)
    if best < ASSIGN_MIN:
        return Assignment(COMMON, best, f"어느 사업 이름과도 충분히 겹치지 않음(최고 {best:.2f})")
    return Assignment(key, best, f"사업 이름 '{projects[key]}'의 {best:.0%}가 자료에 나옴")


def _units(chunks: list[Chunk]) -> list[tuple[str, list[Chunk]]]:
    """배정 단위: 회의록은 안건(같은 section 의 논의·결정·보고), 그 밖의 문서는 파일 전체"""
    units: dict[tuple[str, str], list[Chunk]] = defaultdict(list)
    for c in chunks:
        if c.doc_type == "minutes":
            if c.part in ("논의", "결정", "보고", "기타"):
                units[(c.filename, c.section)].append(c)
        else:
            units[(c.filename, "")].append(c)
    out = []
    for (fname, section), cs in units.items():
        stem = fname.rsplit(".", 1)[0].replace("_", " ")
        head = f"{stem} {cs[0].doc_title}" if not section else section
        out.append((head + "\n" + " ".join(c.text for c in cs), cs))
    return out


def _tfidf(texts: list[str]) -> tuple[list[Counter], dict[str, float]]:
    import math
    toks = [Counter(t for t in tokenize(x)) for x in texts]
    df = Counter(t for c in toks for t in c)
    idf = {t: math.log((1 + len(texts)) / (1 + f)) + 1 for t, f in df.items()}
    return toks, idf


def _cos(a: Counter, b: Counter, idf: dict[str, float]) -> float:
    import math
    dot = sum(a[t] * b[t] * idf.get(t, 1) ** 2 for t in a if t in b)
    na = math.sqrt(sum((v * idf.get(t, 1)) ** 2 for t, v in a.items()))
    nb = math.sqrt(sum((v * idf.get(t, 1)) ** 2 for t, v in b.items()))
    return dot / (na * nb) if na and nb else 0.0


def assign_projects(chunks: list[Chunk], projects: dict[str, str] = DEMO_PROJECTS) -> dict[str, Assignment]:
    """조각마다 사업을 정해 Chunk.project 에 넣는다. 반환: 파일별 대표 배정"""
    units = _units(chunks)
    decided: dict[int, Assignment] = {}
    # ① 이름 단계
    for i, (text, _) in enumerate(units):
        a = assign_text(text, projects)
        if a.project != COMMON:
            decided[i] = a
    # ② 그룹 단계: 이름으로 정해진 단위들로 그룹 중심을 만든다
    toks, idf = _tfidf([t for t, _ in units])
    centroid: dict[str, Counter] = defaultdict(Counter)
    for i, a in decided.items():
        centroid[a.project].update(toks[i])
    for i, (text, cs) in enumerate(units):
        if i in decided:
            continue
        if cs[0].doc_type == "rule":  # 세칙·회칙은 모든 사업에 적용되는 기준 → 항상 공통
            decided[i] = Assignment(COMMON, 0, "세칙·규정은 사업 공통 기준")
            continue
        sims = sorted(((_cos(toks[i], cen, idf), p) for p, cen in centroid.items()), reverse=True)
        if not sims:
            decided[i] = Assignment(COMMON, 0, "그룹이 아직 없음")
            continue
        best, p = sims[0]
        second = sims[1][0] if len(sims) > 1 else 0.0
        if best >= SIM_MIN and best >= SIM_MARGIN * second:
            decided[i] = Assignment(p, best, f"그룹 '{p}'과 내용이 가장 비슷함(유사도 {best:.2f}, 2등 {second:.2f})")
        else:
            decided[i] = Assignment(COMMON, best, f"특정 사업 그룹과 뚜렷이 비슷하지 않음(1등 {best:.2f}, 2등 {second:.2f})")
    for i, (_, cs) in enumerate(units):
        for c in cs:
            c.project = decided[i].project
    # 회의록의 회의정보·업무지시 조각
    by_file: dict[str, list[Chunk]] = defaultdict(list)
    for c in chunks:
        by_file[c.filename].append(c)
    doc_assign: dict[str, Assignment] = {}
    for fname, cs in by_file.items():
        if cs[0].doc_type != "minutes":
            doc_assign[fname] = next(decided[i] for i, (_, u) in enumerate(units) if u[0].filename == fname)
            continue
        agenda = Counter(c.project for c in cs if c.project and c.project != COMMON and c.part != "업무지시")
        main = agenda.most_common(1)[0][0] if agenda else COMMON
        for c in cs:
            if c.part == "업무지시":
                a = assign_text(c.text, projects)
                if a.project == COMMON:  # 짧은 업무 지시 행 → 같은 부서의 회의 결정을 따른다
                    same = [d.project for d in cs if d.part == "결정" and set(d.departments) & set(c.departments)]
                    a = Assignment(same[0] if same else main, 0, "같은 부서의 회의 결정을 따름")
                c.project = a.project
            elif c.project is None:
                c.project = main
        doc_assign[fname] = Assignment(main, 0, f"안건 배정 다수결 {dict(agenda)}")
    return doc_assign


def material_group(c: Chunk) -> tuple[str, str]:
    return (c.project or COMMON, c.doc_type)


def task_group(department: str, title: str) -> tuple[str, str]:
    """업무 그룹 = (국서, 진행 단계). 국서별 업무 공간이 이 기준으로 묶는다 (kgb/web/service.py dept_data)"""
    return (department, task_stage(title))


def group_counts(chunks: list[Chunk]) -> dict[tuple[str, str], int]:
    return dict(Counter(material_group(c) for c in chunks))


class GroupedRetriever:
    """그룹을 쓰는 검색: 전체 순위 + 현재 사업 그룹 순위를 RRF로 합치고, 문서당 조각 수를 제한한다"""

    def __init__(self, chunks: list[Chunk], index: SearchIndex | None = None,
                 projects: dict[str, str] = DEMO_PROJECTS, diversity: bool = False, local_weight: float = LOCAL_WEIGHT,
                 assign: bool = True):
        self.chunks = [copy.copy(c) for c in chunks]   # 원본을 건드리지 않는다
        # assign=False: 이미 배정된 사업(Chunk.project)을 그대로 쓴다 (에이전트 작업 공간은 assign_group 도구로 배정)
        self.assignments = assign_projects(self.chunks, projects) if assign else {}
        self.index = SearchIndex(self.chunks)          # 색인 글에 '사업: …'이 들어간다
        self.diversity = diversity
        self.local_weight = local_weight

    def search(self, query: str, project: str | None = None, k: int = 10, pool: int = 30) -> list[Hit]:
        global_hits = self.index.search(query, k=pool)
        if project:
            # 공통 그룹(세칙 등)은 모든 사업에 적용되므로 사업 그룹 검색에 함께 넣는다
            local_hits = self.index.search(query, k=pool, where=lambda c: c.project in (project, COMMON))
        else:
            local_hits = []
        fused: dict[str, float] = defaultdict(float)
        hit_of: dict[str, Hit] = {}
        for weight, hits in ((1.0, global_hits), (self.local_weight, local_hits)):
            for r, h in enumerate(hits, start=1):
                fused[h.chunk.chunk_id] += weight / (RRF_K + r)
                hit_of.setdefault(h.chunk.chunk_id, h)
        ranked = sorted(fused, key=lambda cid: -fused[cid])
        out, per_doc = [], Counter()
        for cid in ranked:
            h = hit_of[cid]
            if self.diversity and per_doc[h.chunk.filename] >= PER_DOC_LIMIT:
                continue
            per_doc[h.chunk.filename] += 1
            h.score = fused[cid]
            out.append(h)
            if len(out) == k:
                break
        return out


# ── 업무 그룹: 국서 × 진행 단계 (국서별 업무 공간에서 묶는 기준) ──
STAGES = ["기획", "준비", "집행", "정산"]
_STAGE_RULES = [
    ("정산", re.compile(r"정산|결산|결과\s*보고|보고서 제출|반납|회수|후기|설문|사유서|영수증")),
    ("집행", re.compile(r"당일|운영|배부|리허설|설치|철거|진행|배치표|현장")),
    ("기획", re.compile(r"기획안|초안|기획|아이디어|구상|안건")),
]


def task_stage(title: str) -> str:
    """업무 제목으로 진행 단계를 정한다. 어느 규칙에도 안 걸리면 '준비'(구입·홍보·섭외 등 행사 전 일)"""
    for stage, pat in _STAGE_RULES:
        if pat.search(title):
            return stage
    return "준비"
