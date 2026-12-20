"""
웹 ↔ 에이전트 연결

하는 일:
    - DB 에 저장된 파일로 에이전트 작업 공간(Workspace)을 만든다 (파싱 결과는 메모리에 캐시)
    - 업로드·질문을 에이전트에 넣고, 결정 기록·최종 결과·보드 변경 제안을 DB 에 저장한다
    - 제안 승인/거절을 업무 보드에 반영한다 (보드는 여기서만 바뀐다)
    - 홈 화면 데이터(사업 진행, 이번 주 할 일, 최근 추천, 작업 기록)를 모은다
    - 국서별 업무 공간: 국서의 업무를 (사업, 진행 단계)로 묶고, 업무 화면에 출처 근거와 그 업무의 에이전트 실행을 붙인다
    - 달력: 한 달 칸에 업무 기한(확정), 승인 대기 제안(제안), 자료에서 읽은 행사일·정산 기한(근거 링크)을 모은다
입력: SQLAlchemy 세션, 트리거
출력: AgentRun, 화면용 dict
"""
from __future__ import annotations

import calendar
import copy
import hashlib
import os
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from kgb.agent.checks import SETTLE_DAYS, event_dates, rule_line, task_source
from kgb.agent.feedback import context_key
from kgb.agent.loop import run_agent
from kgb.agent.tools import evidence_card
from kgb.agent.policy import RulePolicy
from kgb.agent.workspace import Task, Workspace
from kgb.groups import ASSIGN_MIN, COMMON, STAGES, assign_projects, assign_text, task_group
from kgb.ingest.chunk import Chunk, chunk_document, detect_doc_date, detect_doc_type
from kgb.ingest.parse import ParsedDoc, UnsupportedFormat, parse_file

from . import collab
from . import deliverables as deliv
from .collab import log
from .db import AgentRun, AgentStep, Deliverable, DocVersion, Document, Feedback, Project, Proposal, TaskRow

READ = {".pdf", ".docx", ".xlsx", ".hwpx", ".txt", ".md"}            # 에이전트가 읽는 형식
STORE_ONLY = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pptx"}      # 보관만 (포스터·카드뉴스·발표 자료): 사업 폴더에서 보고 내려받기
ALLOWED = READ | STORE_ONLY
UNASSIGNED = "미배정"
# 사업 폴더에서 보여 줄 순서
DOC_ORDER = [("plan", "기획안"), ("budget", "예산서"), ("manual", "집행 매뉴얼"), ("promo", "홍보자료"), ("minutes", "회의록"),
             ("settlement", "정산·결산서"), ("report", "결과보고서"), ("rule", "세칙·규정"), ("other", "기타")]
DOC_TYPES = dict(DOC_ORDER)
MAX_BYTES = 10 * 1024 * 1024
_parsed: dict[str, tuple[ParsedDoc, list[Chunk]]] = {}


KST = ZoneInfo("Asia/Seoul")


def today() -> date:
    """오늘 = 한국 날짜 (서버가 UTC 여도 아침 9시 전에 '어제'가 되지 않게). KGB_TODAY 는 평가·테스트에서만 날짜 고정용"""
    v = os.environ.get("KGB_TODAY")
    return date.fromisoformat(v) if v else datetime.now(KST).date()


def readable(doc: Document) -> bool:
    return Path(doc.filename).suffix.lower() not in STORE_ONLY


def parse_document(doc: Document) -> tuple[ParsedDoc, list[Chunk]]:
    """DB 의 파일 → (원문 블록, 조각). 종류는 DB 에 저장된 것(사람이 고쳤으면 고친 것)을 따른다. 보관만 하는 형식은 빈 결과"""
    if not readable(doc):
        return ParsedDoc(doc.filename, "file"), []
    key = hashlib.sha1(doc.filename.encode() + doc.content + (doc.doc_type or "").encode()).hexdigest()
    if key not in _parsed:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / doc.filename
            p.write_bytes(doc.content)
            parsed = parse_file(p)
        _parsed[key] = (parsed, chunk_document(parsed, doc.doc_type or None))
    parsed, cs = _parsed[key]
    return parsed, [copy.copy(c) for c in cs]


def forget_parsed(filename: str) -> None:
    """영구 삭제한 자료의 읽은 결과를 메모리에서도 지운다"""
    for k in [k for k, (parsed, _) in _parsed.items() if parsed.filename == filename]:
        del _parsed[k]


def save_upload(db: Session, filename: str, content: bytes, user: str | None, target: Document | None = None) -> Document:
    """파일을 검사·저장한다. 읽는 형식은 사업을 정하지 않는다 (에이전트의 assign_group 이 정함).
    보관만 하는 형식(이미지·PPTX)은 파일 이름으로 종류·사업을 짐작한다 (사람이 사업 폴더에서 바꿀 수 있음).
    같은 자료(같은 이름, 또는 자료 화면의 '새 버전 올리기' = target)면 지금 내용을 이전 버전으로 남기고 바꾼다.
    이때 종류·사업은 그대로 (같은 자료이므로). doc.new_version 에 버전 번호(새 자료면 None)"""
    if target is not None:
        if Path(filename).suffix.lower() != Path(target.filename).suffix.lower():
            raise UnsupportedFormat(f"새 버전은 같은 형식({Path(target.filename).suffix})으로 올려 주세요.")
        filename = target.filename
    name = Path(filename).name
    suffix = Path(name).suffix.lower()
    if suffix == ".hwp":
        raise UnsupportedFormat("HWP(구 형식)는 읽을 수 없습니다. 한글에서 '다른 이름으로 저장 → HWPX' 또는 PDF로 바꿔 올려 주세요.")
    if suffix not in ALLOWED:
        raise UnsupportedFormat(f"지원하지 않는 형식입니다({suffix}). 문서는 PDF, DOCX, XLSX, HWPX, TXT, "
                                "홍보물은 PNG, JPG, PPTX 를 올려 주세요.")
    if len(content) > MAX_BYTES:
        raise UnsupportedFormat("10MB 보다 큰 파일은 올릴 수 없습니다.")
    doc = db.scalar(select(Document).where(Document.filename == name))
    if doc is not None:
        doc.new_version = None
        if doc.content == content:
            return doc                                   # 같은 내용을 다시 올림 → 버전을 만들지 않음
        v = new_version(db, doc, content, user)
        if suffix not in STORE_ONLY:
            _, cs = parse_document(doc)
            doc.doc_date = (cs[0].doc_date if cs else None) or doc.doc_date
        db.commit()
        doc.new_version = v
        return doc
    doc = Document(filename=name)
    doc.new_version = None
    doc.content, doc.uploaded_by, doc.project, doc.doc_type = content, user, None, None
    if suffix in STORE_ONLY:
        t = detect_doc_type(name, [])
        doc.doc_type = t if t != "other" else "promo"
        doc.doc_date = detect_doc_date(name, [])
        stem = Path(name).stem.replace("_", " ")
        a = assign_text(stem, collab.projects(db)) if collab.projects(db) else None
        doc.project = a.project if a and a.score >= ASSIGN_MIN else None
    else:
        _, cs = parse_document(doc)          # 읽을 수 있는지 먼저 확인
        doc.doc_type = cs[0].doc_type if cs else "other"
        doc.doc_date = cs[0].doc_date if cs else None
    db.add(doc)
    db.commit()
    return doc


def versions(db: Session, doc: Document) -> list[DocVersion]:
    return list(db.scalars(select(DocVersion).where(DocVersion.doc_id == doc.id).order_by(DocVersion.version.desc())))


def current_version(db: Session, doc: Document) -> int:
    """지금 버전 번호. 문서에 적어 둔 번호, 없으면(옛 자료) 남은 이전 버전 중 가장 큰 번호 + 1"""
    if doc.version:
        return doc.version
    top = db.scalar(select(func.max(DocVersion.version)).where(DocVersion.doc_id == doc.id))
    return (top or 0) + 1


def new_version(db: Session, doc: Document, content: bytes, user: str | None) -> int:
    """지금 내용을 이전 버전(지금 번호)으로 남기고 새 내용으로 바꾼다. 반환: 새 지금 버전 번호"""
    cur = current_version(db, doc)
    db.add(DocVersion(doc_id=doc.id, version=cur, content=doc.content, uploaded_at=doc.uploaded_at, uploaded_by=doc.uploaded_by))
    forget_parsed(doc.filename)
    doc.content, doc.uploaded_at, doc.uploaded_by, doc.version = content, datetime.now(), user, cur + 1
    return cur + 1


def restore_version(db: Session, doc: Document, v: DocVersion, who: str | None) -> int:
    """이전 버전을 지금 내용으로. 지금 내용은 이전 버전으로 남고, 되살린 버전 줄은 지금이 되었으므로 지운다.
    번호는 계속 올라간다 (v1 을 되살리면 지금 v3 은 v3 으로 남고 되살린 내용이 v4)"""
    old_no, content = v.version, v.content
    db.delete(v)
    db.flush()
    n = new_version(db, doc, content, who)
    if Path(doc.filename).suffix.lower() not in STORE_ONLY:
        _, cs = parse_document(doc)
        doc.doc_date = (cs[0].doc_date if cs else None) or doc.doc_date
    log(db, who or "", "upload", f"자료를 이전 버전(v{old_no})으로 되돌림: {doc.filename} (지금 v{n})")
    db.commit()
    return n


def mark_outdated(db: Session, doc: Document, run: AgentRun, version: int) -> int:
    """새 버전을 읽은 뒤: 이전 버전을 읽을 때 나온 승인 대기 제안 중 새 버전에서는 나오지 않은 것을 '재검토 필요'로.
    (지우지 않는다 — 사람이 보고 거절하거나, 그래도 맞으면 승인) 새 버전에서도 나온 제안은 같은 제안으로 한 줄에 묶인다"""
    now = {proposal_key(p.payload) for p in db.scalars(select(Proposal).where(Proposal.run_id == run.id))}
    old_runs = [r.id for r in db.scalars(select(AgentRun).where(AgentRun.id != run.id))
                if (r.trigger or {}).get("type") == "upload" and (r.trigger or {}).get("file") == doc.filename]
    n = 0
    for p in db.scalars(select(Proposal).where(Proposal.status == "pending", Proposal.run_id.in_(old_runs))) if old_runs else []:
        if proposal_key(p.payload) not in now and not p.payload.get("stale"):
            p.payload = {**p.payload, "stale": f"이전 버전(v{version - 1})의 제안 · 새 버전에는 없음 · 재검토 필요"}
            n += 1
    return n


def delete_version(db: Session, doc: Document, v: DocVersion, who: str | None) -> None:
    """이전 버전 하나를 영구 삭제 (예: 개인정보가 든 v1 을 고친 v2 로 바꾼 뒤)"""
    n = v.version
    db.delete(v)
    log(db, who or "", "edit", f"자료의 이전 버전(v{n})을 영구 삭제함: {doc.filename}")
    db.commit()


def project_folders(db: Session) -> list[dict]:
    """사업별 폴더 요약: 사업마다 종류별 자료 수. '공통'(세칙 등 모든 사업)과 '미배정'은 자료가 있을 때만"""
    docs = db.scalars(select(Document)).all()
    out = []
    archived = collab.archived_projects(db)
    keys = list(collab.active_projects(db)) + [COMMON, UNASSIGNED] + list(archived)
    for k in keys:
        mine = [d for d in docs if (d.project or UNASSIGNED) == k]
        if k in (COMMON, UNASSIGNED) and not mine:
            continue
        kinds = Counter(d.doc_type for d in mine)
        out.append({"key": k, "total": len(mine), "kinds": [(DOC_TYPES.get(t, t), kinds[t]) for t, _ in DOC_ORDER if kinds.get(t)],
                    "last": max((d.uploaded_at for d in mine), default=None), "archived": archived.get(k)})
    return out


def project_folder(db: Session, key: str) -> dict | None:
    """한 사업의 폴더: 종류별(기획안·예산서·집행 매뉴얼·홍보자료·회의록·정산·결과보고…) 자료와 이 사업의 업무"""
    if key not in collab.projects(db) and key not in (COMMON, UNASSIGNED):
        return None
    cond = Document.project.is_(None) if key == UNASSIGNED else Document.project == key
    docs = db.scalars(select(Document).where(cond).order_by(Document.doc_date.desc(), Document.id.desc())).all()
    groups = [(t, label, [d for d in docs if d.doc_type == t]) for t, label in DOC_ORDER]
    extra = [d for d in docs if d.doc_type not in DOC_TYPES]
    if extra:
        groups[-1] = ("other", "기타", groups[-1][2] + extra)
    tcond = TaskRow.project.is_(None) if key == UNASSIGNED else TaskRow.project == key
    tasks = db.scalars(select(TaskRow).where(tcond).order_by(TaskRow.due)).all() if key != COMMON else []
    return {"key": key, "name": collab.projects(db).get(key, ""), "groups": groups, "count": len(docs), "tasks": tasks,
            "archived": collab.archived_projects(db).get(key),
            "open": sum(t.status != "done" for t in tasks), "today": today()}


def set_doc_type(db: Session, doc: Document, doc_type: str, who: str | None) -> None:
    """자동 분류가 틀렸을 때 사람이 고친다. 읽는 형식이면 에이전트도 고친 종류로 다시 읽는다 (예: 기타 → 기획안이면 예산 점검 대상)"""
    if doc_type not in DOC_TYPES:
        raise ValueError(doc_type)
    old, doc.doc_type = doc.doc_type, doc_type
    log(db, who or "", "edit", f"자료 종류 변경: {doc.filename} — {DOC_TYPES.get(old, old)} → {DOC_TYPES[doc_type]}")
    db.commit()


def build_workspace(db: Session) -> Workspace:
    rows = db.scalars(select(TaskRow)).all()
    board = [Task(t.title, t.department, t.due, t.status, t.project, t.source, id=f"T{t.id}") for t in rows]
    ws = Workspace(today(), collab.projects(db), board)   # 사업 = DB 의 사업표 (사용자가 만든 것)
    docs = [d for d in db.scalars(select(Document).order_by(Document.id)) if readable(d)]   # 이미지·PPTX 는 보관만
    assigned = [d for d in docs if d.project]
    for d in assigned:
        ws.add_parsed(d.filename, parse_document(d)[1])
    if assigned:
        computed = assign_projects(ws.chunks, ws.projects)   # 회의록은 안건별로 배정된다
        for d in assigned:
            info = ws.files[d.filename]
            info.project, info.assign_reason = d.project, computed[d.filename].reason
            if d.doc_type != "minutes" or computed[d.filename].project != d.project:
                for c in ws.file_chunks(d.filename):   # 사용자가 바꾼 배정·회의록 외 문서는 DB 가 기준
                    c.project = d.project
    for d in docs:
        if not d.project:
            ws.add_parsed(d.filename, parse_document(d)[1])
    return ws


def make_policy():
    if os.environ.get("KGB_POLICY", "auto") != "rule":
        from kgb.agent.llm import ClaudePolicy, available
        if available():
            return ClaudePolicy()
    return RulePolicy()


class ProjectError(ValueError):
    pass


def create_project(db: Session, key: str, name: str, who: str | None) -> tuple[Project, list[str]]:
    """사업을 만든다. 아직 사업이 정해지지 않은(공통·미정) 자료 중 이 사업 이름이 충분히 나오는 것을 이 사업으로 옮긴다
    (세칙·규정은 모든 사업의 기준이라 옮기지 않음). 반환: (사업, 옮긴 파일 이름들)"""
    key = " ".join((key or "").split())
    name = " ".join((name or "").split()) or key
    if not key:
        raise ProjectError("사업 이름을 적어 주세요.")
    if "/" in key or "\\" in key:
        raise ProjectError("사업 이름에는 / 를 쓸 수 없습니다.")
    if len(key) > 40 or len(name) > 200:
        raise ProjectError("사업 이름이 너무 깁니다 (짧은 이름 40자, 찾을 이름 200자).")
    old = db.scalar(select(Project).where(Project.key == key))
    if old is not None and old.archived_at:
        raise ProjectError(f"'{key}' 사업은 보관되어 있습니다. 자료 → 보관한 사업에서 보관을 풀어 주세요.")
    if key in (COMMON, UNASSIGNED) or old is not None:
        raise ProjectError(f"'{key}' 사업이 이미 있습니다.")
    p = Project(key=key, name=name, created_by=who)
    db.add(p)
    moved = []
    for d in db.scalars(select(Document).where((Document.project.is_(None)) | (Document.project == COMMON))):
        if d.doc_type == "rule":
            continue
        _, cs = parse_document(d)            # 보관 형식이면 빈 목록 → 파일 이름으로만 판단
        text = d.filename.rsplit(".", 1)[0].replace("_", " ") + "\n" + " ".join(c.text for c in cs)
        if assign_text(text, {key: name}).score >= ASSIGN_MIN:
            d.project = key
            moved.append(d.filename)
    log(db, who or "", "edit", f"사업 '{key}'을 만듦" + (f" — 자료 {len(moved)}개를 이 사업으로" if moved else ""))
    db.commit()
    return p, moved


def archive_project(db: Session, key: str, who: str | None, on: bool = True) -> Project:
    """사업 보관/풀기. 지우는 것이 아니다 — 자료·업무·기록은 그대로, 목록(홈·선택 칸·폴더)에서만 내린다.
    남은 업무는 보드에 그대로 남는다 (할 일이 사라지면 안 되므로). 반환: 사업"""
    p = db.scalar(select(Project).where(Project.key == key))
    if p is None:
        raise ProjectError("없는 사업입니다.")
    if on and not p.archived_at:
        p.archived_at, p.archived_by = datetime.now(), who
        open_n = sum(t.status != "done" for t in db.scalars(select(TaskRow).where(TaskRow.project == key)))
        log(db, who or "", "edit", f"사업 '{key}'을 보관함" + (f" (남은 업무 {open_n}건은 보드에 그대로)" if open_n else ""))
    elif not on and p.archived_at:
        p.archived_at = p.archived_by = None
        log(db, who or "", "edit", f"사업 '{key}'의 보관을 풂")
    db.commit()
    return p


def feedback_records(db: Session) -> list[dict]:
    """이전 추천 항목에 남긴 피드백 → 에이전트가 읽는 형식 (항목 문장·근거·맥락). 항목이 없어진 기록은 버린다"""
    out = []
    for f, run in db.execute(select(Feedback, AgentRun).join(AgentRun, Feedback.run_id == AgentRun.id).order_by(Feedback.id)):
        items = (run.final or {}).get("items") or []
        if (run.final or {}).get("type") != "recommend" or not 0 <= f.item_index < len(items):
            continue
        it = items[f.item_index]
        out.append({"kind": f.kind, "text": it["text"], "context": context_key(run.trigger),
                    "evidence": [[e["chunk_id"], e["quote"]] for e in it.get("evidence", [])]})
    return out


def feedback_for(db: Session, run_ids: list[int]) -> dict[tuple[int, int], str]:
    """화면에서 버튼 상태를 보여 주기 위한 (실행 id, 항목 번호) → 피드백 종류"""
    if not run_ids:
        return {}
    return {(f.run_id, f.item_index): f.kind for f in db.scalars(select(Feedback).where(Feedback.run_id.in_(run_ids)))}


def run_and_save(db: Session, trigger: dict, user: str | None, policy=None) -> AgentRun:
    ws = build_workspace(db)
    ws.feedback = feedback_records(db)
    policy = policy or make_policy()
    try:
        st = run_agent(ws, trigger, policy)
    except Exception as e:              # Claude 연결 오류(키·네트워크·한도) → 같은 일을 규칙 정책으로. 서비스는 멈추지 않는다
        if policy.name != "llm":
            raise
        ws = build_workspace(db)
        ws.feedback = feedback_records(db)
        policy = RulePolicy()
        st = run_agent(ws, trigger, policy)
        st.final["llm_error"] = f"Claude 연결 오류({type(e).__name__})로 규칙 기반으로 처리했습니다."
        st.final["llm_error_detail"] = str(e)[:300]          # API 가 준 이유 (키 값은 들어 있지 않음) — 원인 확인용
    if getattr(policy, "strict_error", ""):
        st.final["llm_note"] = "도구 스키마 엄격 모드를 끄고 처리함: " + policy.strict_error
    if trigger["type"] == "upload":
        f = ws.files.get(trigger["file"])
        doc = db.scalar(select(Document).where(Document.filename == trigger["file"]))
        if doc and f and f.project and not doc.project:
            doc.project = f.project
        if doc and st.type_hint and st.type_hint.get("doc_type") != doc.doc_type:   # 종류 판단은 사람이 적용
            st.final["type_hint"] = {**st.type_hint, "doc_id": doc.id}
    run = AgentRun(user=user, policy=policy.name, today=ws.today.isoformat(), trigger=trigger, final=st.final)
    for s in st.steps:
        run.steps.append(AgentStep(step=s["step"], observation=s.get("observation", ""), action=s["action"],
                                   args=s["args"], reason=s["reason"], result=str(s["result"]), status=s["status"],
                                   ms=s.get("ms", 0.0)))
    db.add(run)
    db.flush()
    for p in st.proposals:
        src = ws.chunk(p.get("source_chunk_id", ""))
        task = ws.task(p.get("task_id", ""))
        project = task.project if task else (src.project if src else None)
        db.add(Proposal(run_id=run.id, payload={**p, "project": project}))
    db.commit()
    return run


proposal_key = collab.proposal_key


def decide_proposal(db: Session, pid: int, approve: bool, user: str | None, who: str | None = None) -> Proposal:
    p = db.get(Proposal, pid)
    if p is None or p.status != "pending":
        return p
    p.status, p.decided_by = ("approved" if approve else "rejected"), who or user
    for q in db.scalars(select(Proposal).where(Proposal.status == "pending", Proposal.id != p.id)):
        if proposal_key(q.payload) == proposal_key(p.payload):     # 같은 제안은 함께 처리 (보드에 두 번 들어가지 않게)
            q.status, q.decided_by = p.status, who or user
    d = p.payload
    task_id = int(d["task_id"].lstrip("T")) if d.get("task_id") else None
    if approve:
        if d["op"] == "add":
            t = TaskRow(title=d["title"], department=d["department"], due=d.get("due") or None,
                        project=d.get("project"), source=d.get("source_chunk_id"))
            db.add(t)
            db.flush()
            task_id = t.id
        elif d["op"] == "update":
            t = db.get(TaskRow, task_id)
            if t:
                p.payload = {**d, "prev_due": t.due}      # 근거 자료를 지우면 이 기한으로 되돌린다
                collab.record_change(db, t, "due", t.due, d["due"] or t.due, who or user, "agent", f"제안 #{p.id}")
                t.due = d["due"] or t.due
    what = f"새 업무 '{d['title']}'" if d["op"] == "add" else f"'{d['title']}' 기한 → {d.get('due')}"
    log(db, who or user or "", "decide", f"에이전트 제안 {'승인' if approve else '거절'}: {what}",
        d.get("department"), task_id, p.run_id)
    db.commit()
    return p


# ── 화면 데이터 ───────────────────────────────────────────────────────────────
STAGE_OF = {"plan": "준비", "minutes": "기획", "settlement": "정산", "report": "정산"}


def home_data(db: Session) -> dict:
    t0 = today()
    docs = db.scalars(select(Document)).all()
    tasks = db.scalars(select(TaskRow)).all()
    projects = []
    for key, name in collab.active_projects(db).items():       # 보관한 사업은 홈에서 내림
        kinds = Counter(d.doc_type for d in docs if d.project == key)
        mine = [t for t in tasks if t.project == key]
        stage = ("정산" if kinds.get("settlement") or kinds.get("report") else "집행" if kinds.get("manual")
                 else "준비" if kinds.get("plan") or kinds.get("budget") or kinds.get("promo") else "기획" if kinds else "시작 전")
        done = sum(t.status == "done" for t in mine)
        projects.append({"key": key, "name": name, "stage": stage, "docs": dict(kinds), "done": done, "total": len(mine),
                         "pct": round(100 * done / len(mine)) if mine else 0})
    week = sorted([t for t in tasks if t.status != "done" and t.due and date.fromisoformat(t.due) <= t0 + timedelta(days=7)],
                  key=lambda t: t.due)
    runs = db.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(20)).all()
    recs = [r for r in runs if r.final.get("type") == "recommend"][:4]
    pending = collab.pending_proposals(db)
    return {"today": t0, "projects": projects, "week": week, "recent": recs, "runs": runs[:8], "pending": len(pending),
            "common_docs": sum(1 for d in docs if d.project == COMMON), "unassigned": sum(1 for d in docs if not d.project)}


# ── 국서별 업무 공간 ──────────────────────────────────────────────────────────
DEPTS = ["기획국", "재정국", "사무국", "홍보국", "집행국"]


def _due_state(t: TaskRow, t0: date) -> str:
    if t.status == "done" or not t.due:
        return ""
    d = date.fromisoformat(t.due)
    return "overdue" if d < t0 else "soon" if d <= t0 + timedelta(days=7) else ""


def dept_overview(db: Session) -> list[dict]:
    t0, tasks = today(), db.scalars(select(TaskRow)).all()
    names = DEPTS + sorted({t.department for t in tasks} - set(DEPTS))   # 회장단 등 다른 담당도 업무가 있으면 보인다
    out = []
    for name in names:
        mine = [t for t in tasks if t.department == name]
        states = Counter(_due_state(t, t0) for t in mine)
        out.append({"name": name, "open": sum(t.status != "done" for t in mine), "done": sum(t.status == "done" for t in mine),
                    "overdue": states["overdue"], "soon": states["soon"]})
    return out


def dept_data(db: Session, dept: str) -> dict:
    """국서의 업무를 사업 → 진행 단계(업무 그룹 = 국서 × 단계, kgb/groups.py task_group)로 묶는다"""
    t0 = today()
    tasks = db.scalars(select(TaskRow).where(TaskRow.department == dept).order_by(TaskRow.due)).all()
    groups: dict[str, dict[str, list]] = {}
    cl = collab.checklists(db, [t.id for t in tasks])
    for t in tasks:
        _, stage = task_group(t.department, t.title)
        groups.setdefault(t.project or "공통·사업 미정", {s: [] for s in STAGES})[stage].append(
            {"t": t, "state": _due_state(t, t0), "progress": collab.progress(t, cl.get(t.id, []))})
    ids = {f"T{t.id}" for t in tasks}
    runs = [r for r in db.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(200))
            if r.trigger.get("type") == "task" and r.trigger.get("task_id") in ids][:6]
    pending = collab.pending_proposals(db, dept)
    return {"dept": dept, "today": t0, "groups": groups, "stages": STAGES, "runs": runs, "pending": pending,
            "open": sum(t.status != "done" for t in tasks), "deliverables": deliv.for_tasks(db, [t.id for t in tasks])}


def task_data(db: Session, tid: int) -> dict | None:
    """업무 화면: 업무, 진행 단계, 이 업무가 나온 곳(원문 근거 카드), 이 업무로 부른 에이전트 실행"""
    t = db.get(TaskRow, tid)
    if t is None:
        return None
    ws = build_workspace(db)
    wt = ws.task(f"T{t.id}")
    src = task_source(ws.retriever.index, ws.chunks, wt) if wt else None
    runs = [r for r in db.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(200))
            if r.trigger.get("type") == "task" and r.trigger.get("task_id") == f"T{t.id}"]
    items = collab.checklists(db, [t.id]).get(t.id, [])
    thread = collab.thread(db, t.id)
    return {"t": t, "stage": task_group(t.department, t.title)[1], "state": _due_state(t, today()),
            "due_label": collab.due_label(t.due, today())[1], "source": evidence_card(ws, *src) if src else None,
            "runs": runs, "checklist": items, "progress": collab.progress(t, items), "thread": thread,
            "in_checklist": {(c.run_id, c.text) for c in items},
            "feedback": feedback_for(db, [x["run"].id for x in thread if x["run"]]),
            "deliverables": deliv.for_tasks(db, [t.id]).get(t.id, []),
            "delivered_runs": {d.run_id: d.id for d in db.scalars(select(Deliverable).where(Deliverable.run_id.isnot(None)))},
            "all_deliverables": deliv.all_recent(db, 100)}


def doc_for_chunk(db: Session, chunk_id: str) -> Document | None:
    name = chunk_id.rsplit("#", 1)[0]
    return db.scalar(select(Document).where(Document.filename == name))


def chunk_blocks(db: Session, doc: Document, chunk_id: str | None) -> tuple[ParsedDoc, list[int], Chunk | None]:
    parsed, cs = parse_document(doc)
    c = next((x for x in cs if x.chunk_id == chunk_id), None)
    return parsed, (c.block_ids if c else []), c


# ── 달력 ──────────────────────────────────────────────────────────────────────
def _month(m: str | None, t0: date) -> date:
    try:
        y, mo = (int(x) for x in (m or "").split("-"))
        return date(y, mo, 1)
    except ValueError:
        return t0.replace(day=1)


def _shift(first: date, n: int) -> date:
    y, mo = divmod(first.year * 12 + first.month - 1 + n, 12)
    return date(y, mo + 1, 1)


def doc_events(db: Session, ws: Workspace | None = None) -> list[dict]:
    """자료에서 읽은 날짜: 사업별 현재 행사일(가장 늦은 문서의 것)과 세칙 제9조 정산 기한. 모두 근거(조각·원문 인용)를 가진다"""
    ws = ws or build_workspace(db)
    rule = rule_line(ws.chunks, "14일 이내", "정산")
    out = []
    for key in ws.projects:
        evs = event_dates(ws.chunks, key, ws.today.year)
        if not evs:
            continue
        d, c, ln = evs[-1]
        out.append({"date": d, "kind": "event", "title": f"{key} 행사", "project": key,
                    "evidence": evidence_card(ws, c.chunk_id, ln)})
        if rule:
            out.append({"date": d + timedelta(days=SETTLE_DAYS), "kind": "settle", "project": key,
                        "title": f"{key} 정산서·결과보고서 기한", "note": f"행사 {d:%m/%d} + {SETTLE_DAYS}일 (세칙)",
                        "evidence": evidence_card(ws, *rule)})
    return out


def calendar_data(db: Session, month: str | None = None, dept: str | None = None) -> dict:
    """한 달 달력. 업무 = 보드에 들어간 것(확정), 제안 = 승인 전(보드에 없음), 행사·정산 = 자료에서 읽은 날짜.
    국서를 고르면 업무·제안만 그 국서 것으로 좁힌다 (행사일은 모두에게 필요하므로 그대로)"""
    t0 = today()
    first = _month(month, t0)
    last = _shift(first, 1) - timedelta(days=1)
    within = lambda d: d and first <= d <= last   # noqa: E731
    items: list[dict] = []
    for t in db.scalars(select(TaskRow).order_by(TaskRow.due)):
        if not t.due or (dept and t.department != dept):
            continue
        d = date.fromisoformat(t.due)
        if within(d):
            items.append({"date": d, "kind": "task", "title": t.title, "dept": t.department, "project": t.project,
                          "state": "done" if t.status == "done" else _due_state(t, t0), "href": f"/tasks/{t.id}"})
    same: dict[tuple, dict] = {}
    for p in db.scalars(select(Proposal).where(Proposal.status == "pending").order_by(Proposal.id.desc())):
        x = p.payload
        if not x.get("due") or (dept and x.get("department") != dept):
            continue
        d = date.fromisoformat(x["due"])
        if not within(d):
            continue
        if proposal_key(x) in same:                  # 같은 제안이 여러 실행에서 나왔으면 한 번만, 건수 표시
            same[proposal_key(x)]["count"] += 1
            continue
        label = "새 업무 제안" if x.get("op") == "add" else "기한 변경 제안"
        same[proposal_key(x)] = it = {"date": d, "kind": "proposal", "title": x.get("title", ""), "dept": x.get("department"),
                                      "project": x.get("project"), "label": label, "count": 1,
                                      "href": f"/runs/{p.run_id}#proposals"}
        items.append(it)
    docs = {d.filename: d.id for d in db.scalars(select(Document))}
    for e in doc_events(db):
        if within(e["date"]):
            ev = e["evidence"]
            did = docs.get(ev["file"])
            e["href"] = f"/docs/{did}?chunk={quote(ev['chunk_id'])}&q={quote(ev['quote'])}#hl" if did else None
            items.append(e)
    order = {"event": 0, "settle": 1, "task": 2, "proposal": 3}
    items.sort(key=lambda i: (i["date"], order[i["kind"]]))
    by_day: dict[date, list[dict]] = {}
    for i in items:
        by_day.setdefault(i["date"], []).append(i)
    weeks = [[(d if d.month == first.month else None) for d in wk]
             for wk in calendar.Calendar(firstweekday=0).monthdatescalendar(first.year, first.month)]
    return {"today": t0, "first": first, "prev": _shift(first, -1), "next": _shift(first, 1), "weeks": weeks,
            "by_day": by_day, "days": sorted(by_day.items()), "dept": dept, "depts": DEPTS}


def draft_docx(final: dict) -> bytes:
    """에이전트 초안(final type=draft)을 Word 로: # 제목, - 글머리, | 표 | 를 살리고 끝에 근거·확인 필요를 붙인다"""
    import io
    import re as _re
    from docx import Document as Docx
    d = Docx()
    d.add_heading(final.get("title") or "초안", level=1)
    rows: list[list[str]] = []

    def flush():
        body = [r for r in rows if not all(_re.fullmatch(r":?-{2,}:?", c.strip()) for c in r)]
        if body:
            t = d.add_table(rows=len(body), cols=max(len(r) for r in body))
            t.style = "Table Grid"
            for i, r in enumerate(body):
                for j, c in enumerate(r):
                    t.cell(i, j).text = c.strip()
        rows.clear()

    body = final.get("body") or ""
    if final.get("cards"):                                   # 카드뉴스: 장별 문구 + 게시글(캡션)
        from kgb.agent.tools import card_text
        body = card_text(final["cards"]) + ("\n\n## 게시글\n" + body if body else "")
    for line in body.splitlines():
        s = line.rstrip()
        if s.strip().startswith("|"):
            rows.append(s.strip().strip("|").split("|"))
            continue
        flush()
        m = _re.match(r"(#{1,3})\s+(.*)", s)
        if m:
            d.add_heading(m.group(2), level=min(len(m.group(1)) + 1, 3))
        elif _re.match(r"\s*[-*•]\s+", s):
            d.add_paragraph(_re.sub(r"^\s*[-*•]\s+", "", s), style="List Bullet")
        elif s:
            d.add_paragraph(s.replace("**", ""))
    flush()
    if final.get("missing"):
        d.add_heading("확인 필요", level=2)
        for m in final["missing"]:
            d.add_paragraph(m, style="List Bullet")
    if final.get("evidence"):
        d.add_heading("근거 (원문)", level=2)
        for e in final["evidence"]:
            d.add_paragraph(f"{e.get('file')} · {e.get('location')}: \u201c{e.get('quote')}\u201d", style="List Bullet")
    d.add_paragraph("KGB_Agent 에이전트 초안 — 사람이 검토한 뒤 사용하세요.")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()
