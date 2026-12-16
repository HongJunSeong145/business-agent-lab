"""영구 삭제: 자료나 업무를 지우면, 그것에서 나온 모든 것을 DB 에서 함께 지운다.

하는 일
  자료 하나 →  그 자료에서 나온 업무(체크리스트·메모·업무 기록까지),
              그 자료를 근거로 쓴 에이전트 실행(단계·제안·피드백·실행 기록),
              다른 업무에 들어간 '그 자료 근거' 체크리스트 항목,
              그 자료를 언급한 시스템 기록(올림·종류 변경 등)을 지우고,
              그 자료 때문에 승인된 기한 변경은 원래 기한으로 되돌린다.
  업무 하나 →  체크리스트·메모·그 업무의 기록·그 업무에 대한 승인 대기 제안을 지운다.
  삭제 사실은 '작업 기록'에 한 줄 남는다 (무엇을 지웠는지만, 내용은 남기지 않음).
입력: DB 세션, Document 또는 TaskRow
출력: Plan — 지우기 전에 화면에서 미리 보여 주고, 지운 뒤 요약에 쓴다
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from .collab import log
from .db import Activity, AgentRun, ChecklistItem, Document, Feedback, Proposal, TaskRow


@dataclass
class Plan:
    tasks: list[TaskRow] = field(default_factory=list)          # 함께 지울 업무
    runs: list[AgentRun] = field(default_factory=list)          # 함께 지울 에이전트 실행
    proposals: list[Proposal] = field(default_factory=list)
    checks: list[ChecklistItem] = field(default_factory=list)   # 남는 업무에서 지울 체크리스트 항목
    activity: list[Activity] = field(default_factory=list)
    reverts: list[tuple[TaskRow, str | None, str | None]] = field(default_factory=list)   # (업무, 지금 기한, 되돌릴 기한)

    @property
    def pending(self) -> int:
        return sum(p.status == "pending" for p in self.proposals)


def _mentions(name: str):
    """파일 이름이 글 안에 '그 이름 그대로' 있는지. '회의록.txt' 가 '제2회의록.txt' 에 걸리지 않게 앞뒤 경계를 본다"""
    pat = re.compile(r"(?<![\w.\-])" + re.escape(name) + r"(?![\w.\-])")
    return lambda text: bool(text) and bool(pat.search(text))


def _run_text(r: AgentRun) -> str:
    parts = [json.dumps(r.trigger, ensure_ascii=False), json.dumps(r.final, ensure_ascii=False)]
    for s in r.steps:
        parts += [json.dumps(s.args, ensure_ascii=False), s.result or "", s.observation or ""]
    return "\n".join(parts)


def _from_doc(source: str | None, name: str) -> bool:
    return bool(source) and (source == name or source.startswith(name + "#"))


def _task_ref(p: Proposal) -> int | None:
    tid = (p.payload or {}).get("task_id") or ""
    return int(tid.lstrip("T")) if tid.lstrip("T").isdigit() else None


def doc_plan(db: Session, doc: Document) -> Plan:
    name = doc.filename
    hit = _mentions(name)
    plan = Plan()
    plan.tasks = [t for t in db.scalars(select(TaskRow).order_by(TaskRow.due)) if _from_doc(t.source, name)]
    task_ids = {t.id for t in plan.tasks}
    plan.runs = [r for r in db.scalars(select(AgentRun).order_by(AgentRun.id)) if hit(_run_text(r))]
    run_ids = {r.id for r in plan.runs}
    for p in db.scalars(select(Proposal)):
        d = p.payload or {}
        if p.run_id in run_ids or _from_doc(d.get("source_chunk_id"), name) or (p.status == "pending" and _task_ref(p) in task_ids):
            plan.proposals.append(p)
            # 이 자료 때문에 승인된 기한 변경 → 지금도 그 기한이면 원래 기한으로
            t = db.get(TaskRow, _task_ref(p)) if d.get("op") == "update" and p.status == "approved" else None
            if t and t.id not in task_ids and "prev_due" in d and t.due == d.get("due") and _from_doc(d.get("source_chunk_id"), name):
                plan.reverts.append((t, t.due, d["prev_due"]))
    for c in db.scalars(select(ChecklistItem)):
        ev = c.evidence or {}
        if c.task_id in task_ids or c.run_id in run_ids or ev.get("file") == name or _from_doc(ev.get("chunk_id"), name):
            plan.checks.append(c)
    for a in db.scalars(select(Activity)):
        if a.task_id in task_ids or a.run_id in run_ids or (a.kind != "comment" and hit(a.text)):
            plan.activity.append(a)
    return plan


def _drop_runs(db: Session, run_ids: set[int]) -> None:
    if not run_ids:
        return
    for f in db.scalars(select(Feedback).where(Feedback.run_id.in_(run_ids))):
        db.delete(f)
    db.flush()
    for r in db.scalars(select(AgentRun).where(AgentRun.id.in_(run_ids))):
        db.delete(r)                   # 단계는 relationship cascade 로 함께


def delete_document(db: Session, doc: Document, who: str) -> Plan:
    plan = doc_plan(db, doc)
    name = doc.filename
    for t, _, old in plan.reverts:
        t.due = old
    for x in plan.proposals + plan.checks + plan.activity:
        db.delete(x)
    db.flush()                         # 제안·피드백이 실행을 가리키므로 실행보다 먼저
    _drop_runs(db, {r.id for r in plan.runs})
    for t in plan.tasks:
        db.delete(t)
    db.delete(doc)
    from . import service              # 순환 import 피함
    service.forget_parsed(name)
    log(db, who, "edit", f"자료를 영구 삭제함: {name} (업무 {len(plan.tasks)}건 · 에이전트 기록 {len(plan.runs)}건 · "
                         f"기한 되돌림 {len(plan.reverts)}건 함께)")
    db.commit()
    return plan


def task_plan(db: Session, t: TaskRow) -> Plan:
    plan = Plan(tasks=[t])
    plan.checks = list(db.scalars(select(ChecklistItem).where(ChecklistItem.task_id == t.id)))
    plan.activity = list(db.scalars(select(Activity).where(Activity.task_id == t.id)))
    plan.proposals = [p for p in db.scalars(select(Proposal).where(Proposal.status == "pending")) if _task_ref(p) == t.id]
    return plan


def delete_task(db: Session, t: TaskRow, who: str) -> Plan:
    plan = task_plan(db, t)
    title, dept = t.title, t.department
    for x in plan.checks + plan.activity + plan.proposals:
        db.delete(x)
    db.delete(t)
    log(db, who, "edit", f"업무를 영구 삭제함: {title} (체크리스트 {len(plan.checks)}개 · 메모·기록 {len(plan.activity)}건 함께)", dept, None)
    db.commit()
    return plan
