"""
작업물: 업무에 올린 결과물을 노션 페이지처럼 다룬다.

하는 일:
    에이전트 초안 → 업무에 올리기, 직접 쓰기, 고치기(누가 언제 고쳤는지 스레드에 남김),
    다른 업무로 복사(참고해서 새로 만들기), 상태(작성 중 → 검토 요청 → 완료 확인). 완료 확인하면 업무도 '완료'.
입력: DB 세션, 업무(TaskRow), 사람 이름 / 출력: Deliverable 행
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from kgb.agent.tools import DRAFT_KINDS, card_text

from . import collab
from .db import AgentRun, Deliverable, TaskRow

STATUS = {"draft": "작성 중", "review": "검토 요청", "approved": "완료 확인"}
KINDS = DRAFT_KINDS


def _task_of_run(db: Session, run: AgentRun) -> TaskRow | None:
    tid = str(run.trigger.get("task_id") or "")
    return db.get(TaskRow, int(tid[1:])) if tid.startswith("T") and tid[1:].isdigit() else None


def parse_cards(text: str) -> list[dict]:
    """편집 칸의 카드뉴스 글 → 장 목록. '## 1장. 제목' 줄이 장의 시작, 그 아래 줄들이 본문"""
    cards: list[dict] = []
    for line in (text or "").splitlines():
        m = re.match(r"\s*#{1,3}\s*(?:\d+\s*장\.?\s*)?(.*)", line)
        if m and line.lstrip().startswith("#"):
            cards.append({"title": m.group(1).strip(), "lines": []})
        elif line.strip() and cards:
            cards[-1]["lines"].append(line.strip())
    return [c for c in cards if c["title"] or c["lines"]]


def _clean(title: str, kind: str, body: str) -> tuple[str, str, str]:
    title = " ".join((title or "").split())[:200]
    if not title:
        raise collab.FormError("작업물 제목을 적어 주세요.")
    if kind not in KINDS:
        raise collab.FormError("작업물 종류를 골라 주세요.")
    return title, kind, (body or "").replace("\r\n", "\n").strip()


def from_run(db: Session, run: AgentRun, who: str) -> Deliverable:
    """에이전트 초안을 그 업무의 작업물로 올린다 (이미 올렸으면 그것을 돌려준다)"""
    f = run.final or {}
    if f.get("type") != "draft":
        raise collab.FormError("초안이 아닌 실행은 작업물로 올릴 수 없습니다.")
    t = _task_of_run(db, run)
    if t is None:
        raise collab.FormError("이 초안의 업무를 찾을 수 없습니다(지워졌을 수 있음).")
    old = db.scalar(select(Deliverable).where(Deliverable.run_id == run.id))
    if old:
        return old
    d = Deliverable(task_id=t.id, title=f.get("title") or t.title, kind=f.get("kind") if f.get("kind") in KINDS else "기타",
                    body=f.get("body") or "", cards=f.get("cards") or None, run_id=run.id, created_by=who, updated_by=who)
    db.add(d)
    db.flush()
    collab.log(db, who, "edit", f"작업물 올림: {d.title} ({d.kind}, 에이전트 초안에서)", t.department, t.id, run.id)
    db.commit()
    return d


def create(db: Session, t: TaskRow, title: str, kind: str, body: str, who: str) -> Deliverable:
    """직접 쓰는 작업물"""
    title, kind, body = _clean(title, kind, body)
    cards = parse_cards(body) if kind == "카드뉴스" else []
    d = Deliverable(task_id=t.id, title=title, kind=kind, body="" if cards else body, cards=cards or None,   # 카드뉴스는 '## 장'으로 나눠 카드로
                    created_by=who, updated_by=who)
    db.add(d)
    db.flush()
    collab.log(db, who, "edit", f"작업물 작성: {d.title} ({d.kind})", t.department, t.id)
    db.commit()
    return d


def update(db: Session, d: Deliverable, title: str, kind: str, body: str, cards: str, who: str) -> None:
    """고치기. 카드뉴스는 장 편집 칸(cards)을 다시 장으로 나눈다. 완료 확인된 것을 고치면 '작성 중'으로 돌아간다"""
    title, kind, body = _clean(title, kind, body)
    t = db.get(TaskRow, d.task_id)
    d.title, d.kind, d.body = title, kind, body
    d.cards = (parse_cards(cards) or None) if kind == "카드뉴스" else None
    d.updated_by, d.updated_at = who, datetime.now()
    note = ""
    if d.status == "approved":
        d.status, d.approved_by, d.approved_at = "draft", None, None
        note = " — 완료 확인 후 고쳐서 다시 작성 중"
    collab.log(db, who, "edit", f"작업물 수정: {d.title}{note}", t.department if t else None, d.task_id)
    db.commit()


def set_status(db: Session, d: Deliverable, status: str, who: str) -> None:
    """작성 중 → 검토 요청 → 완료 확인. 완료 확인하면 업무 상태도 '완료'로 (기록은 업무 스레드에)"""
    if status not in STATUS:
        raise collab.FormError("없는 상태입니다.")
    t = db.get(TaskRow, d.task_id)
    if d.status == status:
        return
    collab.log(db, who, "status", f"작업물 '{d.title}': {STATUS[d.status]} → {STATUS[status]}", t.department if t else None, d.task_id)
    d.status = status
    if status == "approved":
        d.approved_by, d.approved_at = who, datetime.now()
        if t is not None:
            collab.set_status(db, t, "done", who)          # 커밋 포함
            return
    else:
        d.approved_by, d.approved_at = None, None
    db.commit()


def copy_to(db: Session, d: Deliverable, target: TaskRow, who: str) -> Deliverable:
    """이 작업물을 참고해 다른(또는 같은) 업무에 새 작업물로 — 작성 중 상태로 시작"""
    src = db.get(TaskRow, d.task_id)
    n = Deliverable(task_id=target.id, title=f"{d.title} (참고본)", kind=d.kind, body=d.body, cards=d.cards,
                    copied_from=d.id, created_by=who, updated_by=who)
    db.add(n)
    db.flush()
    where = f"T{src.id} {src.title}" if src else "지워진 업무"
    collab.log(db, who, "edit", f"작업물 복사해 옴: {n.title} ← {where}", target.department, target.id)
    db.commit()
    return n


def delete(db: Session, d: Deliverable, who: str) -> int:
    t = db.get(TaskRow, d.task_id)
    collab.log(db, who, "edit", f"작업물 삭제: {d.title}", t.department if t else None, d.task_id)
    tid = d.task_id
    db.delete(d)
    db.commit()
    return tid


def for_tasks(db: Session, task_ids: list[int]) -> dict[int, list[Deliverable]]:
    out: dict[int, list[Deliverable]] = {}
    if not task_ids:
        return out
    for d in db.scalars(select(Deliverable).where(Deliverable.task_id.in_(task_ids)).order_by(Deliverable.id)):
        out.setdefault(d.task_id, []).append(d)
    return out


def all_recent(db: Session, limit: int = 200) -> list[Deliverable]:
    return list(db.scalars(select(Deliverable).order_by(Deliverable.updated_at.desc()).limit(limit)))


def full_text(d: Deliverable) -> str:
    """복사·Word·에이전트 참고용 전체 글 (카드뉴스는 장별 문구 + 캡션)"""
    parts = [card_text(d.cards)] if d.cards else []
    if d.body:
        parts.append(d.body)
    return "\n\n".join(parts)


def reference(d: Deliverable) -> dict:
    """에이전트에게 '참고 작업물'로 넘길 내용 (외부로 갈 때는 관찰 전체가 가림 규칙을 거친다)"""
    return {"id": d.id, "title": d.title, "kind": d.kind, "body": full_text(d)[:6000]}


def as_final(d: Deliverable) -> dict:
    """Word 내려받기(service.draft_docx)에 넘길 모양"""
    return {"title": d.title, "kind": d.kind, "body": full_text(d), "missing": [], "evidence": [], "deliverable": True}
