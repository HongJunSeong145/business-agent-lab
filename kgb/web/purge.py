"""삭제: 자료나 업무를 지우면 그것에서 나온 것까지 함께 정리한다. 휴지통(복구 가능)과 즉시 영구 삭제 두 가지.

하는 일
  자료 하나 →  지움: 그 자료에서 나온 업무(체크리스트·메모·업무 기록까지), 그 자료를 올릴 때의 에이전트 실행
              (단계·제안·피드백), 그 자료를 언급한 시스템 기록(올림·종류 변경 등).
              가림: 다른 에이전트 실행(질문 답·업무 도움·다른 자료 분석)은 남기고, 그 안의 이 자료 인용·파일 이름·
              근거 위치만 [삭제된 자료]로 바꾼다. 다른 업무 체크리스트의 '이 자료 근거'도 같은 방식.
              재검토: 이 자료를 근거로 한 승인 대기 제안은 남기고 '근거 자료 삭제됨 · 재검토 필요'로 표시.
              되돌림: 이 자료 때문에 승인된 기한 변경은 원래 기한으로.
  업무 하나 →  체크리스트·메모·그 업무의 기록·그 업무에 대한 승인 대기 제안을 지운다.
  방식
    trash : 지운 행의 사본과 '바뀐 값(전 → 후)'을 휴지통(kgb2_trash)에 보관. TRASH_DAYS 뒤 자동 영구 삭제, 그 전에 복구 가능.
            복구는 같은 id 로 다시 넣고, 바뀐 값은 그 뒤 사람이 손대지 않은 칸만 되돌린다.
    purge : 사본을 남기지 않는다(개인정보가 들어 있을 때). 기록에도 파일 이름을 남기지 않는다.
입력: DB 세션, Document 또는 TaskRow, 방식
출력: Plan — 지우기 전에 화면에서 미리 보여 주고, 지운 뒤 요약에 쓴다 / Trash 항목
"""
from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .collab import log, record_change
from .db import (Activity, AgentRun, AgentStep, ChecklistItem, Deliverable, DocVersion, Document, Feedback, Proposal, TaskChange,
                 TaskRow, Trash)

TRASH_DAYS = int(os.environ.get("KGB_TRASH_DAYS", "30"))
# 이만큼 지워지면 휴지통으로 옮길 때도 이름을 직접 입력한다. 기계가 만든 대기 제안은 세지 않고 사람이 만들거나 승인한 것을 센다
LARGE_TASKS, LARGE_RUNS, LARGE_ITEMS = 3, 3, 5
MODELS = [Document, DocVersion, TaskRow, AgentRun, AgentStep, Proposal, Feedback, ChecklistItem, Activity, TaskChange, Deliverable]   # 복구할 때 넣는 순서
BY_TABLE = {m.__tablename__: m for m in MODELS}


MASK = "[삭제된 자료]"
STALE = "근거 자료 삭제됨 · 재검토 필요"


class DeleteError(ValueError):
    pass


@dataclass
class Plan:
    tasks: list[TaskRow] = field(default_factory=list)          # 함께 지울 업무
    runs: list[AgentRun] = field(default_factory=list)          # 함께 지울 에이전트 실행
    proposals: list[Proposal] = field(default_factory=list)
    checks: list[ChecklistItem] = field(default_factory=list)   # 지울 체크리스트 항목
    activity: list[Activity] = field(default_factory=list)
    reverts: list[tuple[TaskRow, str | None, str | None]] = field(default_factory=list)   # (업무, 지금 기한, 되돌릴 기한)
    masked_runs: list[AgentRun] = field(default_factory=list)   # 남기고 인용만 가릴 실행
    stale: list[Proposal] = field(default_factory=list)         # 남기고 '재검토 필요'로 표시할 대기 제안
    masked_props: list[Proposal] = field(default_factory=list)  # 이미 결정된 제안 — 근거만 가림
    masked_checks: list[ChecklistItem] = field(default_factory=list)
    masked_activity: list[Activity] = field(default_factory=list)
    versions: list[DocVersion] = field(default_factory=list)    # 자료의 이전 버전 (함께)
    history: list[TaskChange] = field(default_factory=list)     # 지우는 업무의 변경 이력 (함께 휴지통으로)
    unknown_due: list[tuple[TaskRow, str | None]] = field(default_factory=list)   # 원래 기한을 몰라 되돌릴 수 없는 업무
    kept_due: list[tuple[TaskRow, str | None, str | None]] = field(default_factory=list)  # 그 뒤 사람이 바꿔 그대로 두는 업무

    @property
    def pending(self) -> int:
        return sum(p.status == "pending" for p in self.proposals)

    @property
    def size(self) -> int:
        return len(self.tasks) + len(self.runs) + len(self.checks) + len(self.proposals)

    @property
    def large(self) -> bool:
        return (len(self.tasks) >= LARGE_TASKS or len(self.runs) >= LARGE_RUNS
                or len(self.tasks) + len(self.checks) + len(self.reverts) >= LARGE_ITEMS)

    def summary(self) -> dict:
        return {"tasks": len(self.tasks), "runs": len(self.runs), "checks": len(self.checks),
                "pending": self.pending, "reverts": len(self.reverts), "masked": len(self.masked_runs),
                "stale": len(self.stale)}


# ── 찾기 ─────────────────────────────────────────────────────────────────────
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


def _own_run(r: AgentRun, name: str) -> bool:
    return (r.trigger or {}).get("type") == "upload" and (r.trigger or {}).get("file") == name


def _cites(ev: dict, name: str) -> bool:
    return isinstance(ev, dict) and (ev.get("file") == name or _from_doc(ev.get("chunk_id"), name))


_UNKNOWN = object()


def _prev_from_history(db: Session, task_id: int, pid: int):
    """승인 때 이전 기한을 저장하기 전의 제안이면 변경 이력에서 찾는다. 이력에도 없으면 모름"""
    c = db.scalar(select(TaskChange).where(TaskChange.task_id == task_id, TaskChange.field == "due",
                                           TaskChange.note == f"제안 #{pid}"))
    return c.old if c else _UNKNOWN


def doc_plan(db: Session, doc: Document) -> Plan:
    name = doc.filename
    hit = _mentions(name)
    plan = Plan()
    plan.tasks = [t for t in db.scalars(select(TaskRow).order_by(TaskRow.due)) if _from_doc(t.source, name)]
    task_ids = {t.id for t in plan.tasks}
    for r in db.scalars(select(AgentRun).order_by(AgentRun.id)):
        if _own_run(r, name):
            plan.runs.append(r)                          # 이 자료를 올릴 때의 분석 → 지움
        elif hit(_run_text(r)):
            plan.masked_runs.append(r)                   # 다른 실행 → 남기고 인용만 가림
    run_ids = {r.id for r in plan.runs}
    for p in db.scalars(select(Proposal)):
        d = p.payload or {}
        if p.run_id in run_ids or (p.status == "pending" and _task_ref(p) in task_ids):
            plan.proposals.append(p)
        elif _from_doc(d.get("source_chunk_id"), name):
            (plan.stale if p.status == "pending" else plan.masked_props).append(p)
            # 이 자료 때문에 승인된 기한 변경 → 지금도 그 기한이면 원래 기한으로
            t = db.get(TaskRow, _task_ref(p)) if d.get("op") == "update" and p.status == "approved" else None
            if t is None or t.id in task_ids:
                continue
            if t.due != d.get("due"):
                plan.kept_due.append((t, d.get("due"), t.due))
                continue
            prev = d["prev_due"] if "prev_due" in d else _prev_from_history(db, t.id, p.id)
            if prev is _UNKNOWN:
                plan.unknown_due.append((t, t.due))
            else:
                plan.reverts.append((t, t.due, prev))
    for c in db.scalars(select(ChecklistItem)):
        if c.task_id in task_ids:
            plan.checks.append(c)
        elif c.run_id in run_ids or _cites(c.evidence or {}, name):
            plan.masked_checks.append(c)
    masked_ids = {r.id for r in plan.masked_runs}
    for a in db.scalars(select(Activity)):
        if a.task_id in task_ids or a.run_id in run_ids:
            plan.activity.append(a)
        elif a.kind != "comment" and hit(a.text):
            (plan.masked_activity if a.run_id in masked_ids else plan.activity).append(a)
    if task_ids:
        plan.history = list(db.scalars(select(TaskChange).where(TaskChange.task_id.in_(task_ids))))
    plan.versions = list(db.scalars(select(DocVersion).where(DocVersion.doc_id == doc.id)))
    return plan


# ── 가리기 ───────────────────────────────────────────────────────────────────
def _quotes(obj, name: str, out: set[str]) -> set[str]:
    """실행 기록 안에서 이 자료를 근거로 든 인용문을 모은다"""
    if isinstance(obj, dict):
        if _cites(obj, name) and isinstance(obj.get("quote"), str) and obj["quote"].strip():
            out.add(obj["quote"])
        for v in obj.values():
            _quotes(v, name, out)
    elif isinstance(obj, list):
        for v in obj:
            _quotes(v, name, out)
    return out


class _Scrub:
    """이 자료의 인용문·파일 이름·근거 위치를 [삭제된 자료]로 바꾼다. 다른 자료의 근거와 나머지 글은 그대로"""

    def __init__(self, name: str, quotes: set[str]):
        self.name = name
        self.chunk = re.compile(re.escape(name) + r"#\d+")
        self.file = re.compile(r"(?<![\w.\-])" + re.escape(name) + r"(?![\w.\-])")
        self.quotes = sorted((q for q in quotes if len(q) >= 4), key=len, reverse=True)   # 긴 것부터 (짧은 것이 긴 것을 깨지 않게)

    def text(self, s):
        if not isinstance(s, str):
            return s
        for q in self.quotes:
            s = s.replace(q, MASK)
        return self.file.sub(MASK, self.chunk.sub(MASK, s))

    def __call__(self, obj):
        if isinstance(obj, list):
            return [self(v) for v in obj]
        if isinstance(obj, dict):
            if _cites(obj, self.name) and ("quote" in obj or "file" in obj):
                ev = {k: self(v) for k, v in obj.items()}
                ev.update(file=MASK, chunk_id="", location="", quote=MASK, block_ids=[], page=None, deleted=True)
                return {k: v for k, v in ev.items() if k in obj or k in ("file", "quote", "deleted")}
            out = {k: self(v) for k, v in obj.items()}
            if _from_doc(obj.get("source_chunk_id"), self.name):
                out.update(source_chunk_id="", stale=STALE)
                if "quote" in obj:                      # Claude 가 붙인 제안의 원문 인용
                    out["quote"] = MASK
            if isinstance(obj.get("evidence"), list) and obj["evidence"] and all(_cites(e, self.name) for e in obj["evidence"]):
                if "body" in obj:                       # 그 자료만 근거인 초안: 본문이 그 자료 내용
                    out["body"] = f"{MASK}을 근거로 쓴 초안 — 근거 자료가 삭제되어 가렸습니다"
                else:
                    out["text"] = f"{MASK}의 내용 — 근거 자료가 삭제되어 가렸습니다"   # 그 자료만 근거인 항목은 글 전체가 인용
            return out
        return self.text(obj)


def _mask(plan: Plan, name: str, patches: "_Patches") -> None:
    quotes: set[str] = set()
    for r in plan.masked_runs:
        _quotes(r.final, name, quotes)
        for st in r.steps:
            _quotes(st.args, name, quotes)
    for c in plan.masked_checks:
        _quotes(c.evidence or {}, name, quotes)
    scrub = _Scrub(name, quotes)
    for r in plan.masked_runs:
        patches.set(r, trigger=scrub(r.trigger), final=scrub(r.final))
        for st in r.steps:
            patches.set(st, args=scrub(st.args), result=scrub.text(st.result), observation=scrub.text(st.observation))
    for p in plan.stale:
        patches.set(p, payload=scrub(p.payload))
    for p in plan.masked_props:
        patches.set(p, payload={k: v for k, v in scrub(p.payload).items() if k != "stale"})
    own = {r.id for r in plan.runs}
    for c in plan.masked_checks:
        patches.set(c, text=scrub.text(c.text), evidence=scrub(c.evidence) if c.evidence else c.evidence,
                    run_id=None if c.run_id in own else c.run_id)
    for a in plan.masked_activity:
        patches.set(a, text=scrub.text(a.text))


def task_plan(db: Session, t: TaskRow) -> Plan:
    plan = Plan(tasks=[t])
    plan.checks = list(db.scalars(select(ChecklistItem).where(ChecklistItem.task_id == t.id)))
    plan.activity = list(db.scalars(select(Activity).where(Activity.task_id == t.id)))
    plan.proposals = [p for p in db.scalars(select(Proposal).where(Proposal.status == "pending")) if _task_ref(p) == t.id]
    plan.history = list(db.scalars(select(TaskChange).where(TaskChange.task_id == t.id)))
    return plan


# ── 사본 (휴지통) ─────────────────────────────────────────────────────────────
def _enc(v):
    if isinstance(v, datetime):
        return {"$dt": v.isoformat()}
    if isinstance(v, (bytes, bytearray)):
        return {"$b64": base64.b64encode(v).decode()}   # 이전 버전 원본
    return v


def _dec(v):
    if isinstance(v, dict) and set(v) == {"$dt"}:
        return datetime.fromisoformat(v["$dt"])
    if isinstance(v, dict) and set(v) == {"$b64"}:
        return base64.b64decode(v["$b64"])
    return v


def _snap(obj) -> dict:
    """행의 사본. 자료 원본(Document.content)은 크므로 Trash.content 칸에 따로 둔다"""
    cols = {c.key: _enc(getattr(obj, c.key)) for c in obj.__table__.columns if not (obj.__tablename__ == Document.__tablename__ and c.key == "content")}
    return {"t": obj.__tablename__, "v": cols}


class _Patches:
    """본 표에 남는 행의 값을 바꿀 때 '전 → 후'를 적어 둔다 (휴지통에서 복구할 때 되돌리려고)"""

    def __init__(self):
        self.items: list[dict] = []

    def set(self, obj, **values) -> None:
        before = {k: _enc(getattr(obj, k)) for k in values}
        for k, v in values.items():
            setattr(obj, k, v)
        self.items.append({"t": obj.__tablename__, "id": obj.id, "before": before,
                           "after": {k: _enc(v) for k, v in values.items()}})


def _remove(db: Session, plan: Plan, extra: list | None = None) -> list[dict]:
    """plan 의 행을 본 표에서 지우고 사본을 돌려준다. 가리키는 쪽(제안·피드백·단계·체크리스트)부터"""
    runs = plan.runs
    feedback = list(db.scalars(select(Feedback).where(Feedback.run_id.in_([r.id for r in runs])))) if runs else []
    steps = [s for r in runs for s in r.steps]
    tids = [t.id for t in plan.tasks]
    delivs = list(db.scalars(select(Deliverable).where(Deliverable.task_id.in_(tids)))) if tids else []   # 업무의 작업물도 함께 휴지통으로
    rows = [*(extra or []), *plan.versions, *plan.tasks, *runs, *steps, *plan.proposals, *feedback, *plan.checks, *plan.activity,
            *plan.history, *delivs]
    snaps = [_snap(x) for x in rows]
    for group in (plan.proposals + feedback + plan.checks + plan.activity + plan.history + plan.versions + delivs, runs, plan.tasks,
                  extra or []):   # 단계는 실행과 함께(cascade)
        for x in group:
            db.delete(x)
        db.flush()
    return snaps


def _keep(db: Session, kind: str, label: str, who: str, plan: Plan, snaps: list[dict], patches: _Patches,
          content: bytes | None = None) -> Trash:
    tr = Trash(kind=kind, label=label, deleted_by=who, purge_after=datetime.now() + timedelta(days=TRASH_DAYS),
               summary=plan.summary(), payload={"rows": snaps, "patches": patches.items}, content=content)
    db.add(tr)
    db.flush()
    return tr


# ── 지우기 ───────────────────────────────────────────────────────────────────
def check_confirm(plan: Plan, mode: str, label: str, typed: str) -> None:
    """영구 삭제이거나 지워지는 양이 많으면 이름을 그대로 입력해야 한다 (실수로 누르지 않게)"""
    if mode not in ("trash", "purge"):
        raise DeleteError("삭제 방식을 고르세요.")
    if (mode == "purge" or plan.large) and (typed or "").strip() != label:
        raise DeleteError("확인을 위해 이름을 그대로 입력하세요." if not typed else "입력한 이름이 다릅니다. 그대로 입력하세요.")


def delete_document(db: Session, doc: Document, who: str, mode: str = "trash") -> tuple[Plan, Trash | None]:
    plan = doc_plan(db, doc)
    name, content = doc.filename, doc.content
    patches = _Patches()
    for t, cur, old in plan.reverts:
        patches.set(t, due=old)
        record_change(db, t, "due", cur, old, who, "delete")
    _mask(plan, name, patches)
    db.flush()
    snaps = _remove(db, plan, extra=[doc])
    from . import service              # 순환 import 피함
    service.forget_parsed(name)
    s = plan.summary()
    counts = f"업무 {s['tasks']}건 · 에이전트 기록 {s['runs']}건 · 기한 되돌림 {s['reverts']}건"
    if s["masked"]:
        counts += f" · 다른 기록 {s['masked']}건은 인용만 가림"
    tr = None
    if mode == "trash":
        tr = _keep(db, "doc", name, who, plan, snaps, patches, content)
        log(db, who, "edit", f"자료를 휴지통으로 옮김: {name} ({counts} 함께, {TRASH_DAYS}일 뒤 자동 영구 삭제)")
    else:
        log(db, who, "edit", f"개인정보가 든 자료 1개를 즉시 영구 삭제함 ({counts} 함께)")
    db.commit()
    return plan, tr


def delete_task(db: Session, t: TaskRow, who: str, mode: str = "trash") -> tuple[Plan, Trash | None]:
    plan = task_plan(db, t)
    title, dept = t.title, t.department
    snaps = _remove(db, plan)
    counts = f"체크리스트 {len(plan.checks)}개 · 메모·기록 {len(plan.activity)}건"
    tr = None
    if mode == "trash":
        tr = _keep(db, "task", title, who, plan, snaps, _Patches())
        log(db, who, "edit", f"업무를 휴지통으로 옮김: {title} ({counts} 함께)", dept, None)
    else:
        log(db, who, "edit", f"업무를 즉시 영구 삭제함 ({counts} 함께)", dept, None)
    db.commit()
    return plan, tr


# ── 휴지통 ───────────────────────────────────────────────────────────────────
def purge_expired(db: Session) -> int:
    """기간이 지난 휴지통 항목을 영구 삭제 (따로 예약 작업이 없어 화면을 열 때마다 확인)"""
    n = db.execute(delete(Trash).where(Trash.purge_after < datetime.now())).rowcount or 0
    if n:
        db.commit()
    return n


def trash_items(db: Session) -> list[Trash]:
    purge_expired(db)
    return list(db.scalars(select(Trash).order_by(Trash.created_at.desc())))


def restore(db: Session, tr: Trash, who: str) -> str:
    """휴지통 → 본 표. 같은 이름의 자료가 새로 올라와 있으면 막는다(자료 이름은 하나만)"""
    rows = tr.payload.get("rows", [])
    doc_row = next((r for r in rows if r["t"] == Document.__tablename__), None)
    if doc_row and db.scalar(select(Document).where(Document.filename == doc_row["v"]["filename"])):
        raise DeleteError(f"같은 이름의 자료({doc_row['v']['filename']})가 이미 있어 복구할 수 없습니다. 그 자료의 이름을 바꾸거나 지운 뒤 다시 하세요.")
    for model in MODELS:
        for r in (r for r in rows if r["t"] == model.__tablename__):
            vals = {k: _dec(v) for k, v in r["v"].items()}
            if model is Document:
                vals["content"] = tr.content or b""
            if db.get(model, vals["id"]) is not None:     # 번호를 다시 쓰지 않으므로 생기면 안 됨 — 조용히 빠뜨리지 않고 멈춘다
                raise DeleteError("복구할 행의 번호가 이미 쓰이고 있어 복구할 수 없습니다. 관리자에게 알려 주세요.")
            db.add(model(**vals))
        db.flush()
    for p in tr.payload.get("patches", []):
        obj = db.get(BY_TABLE[p["t"]], p["id"])
        if obj is None:
            continue
        for k, before in p["before"].items():
            if _enc(getattr(obj, k)) == p["after"][k]:      # 그 뒤 사람이 바꾸지 않은 칸만
                if isinstance(obj, TaskRow):
                    record_change(db, obj, k, getattr(obj, k), _dec(before), who, "restore")
                setattr(obj, k, _dec(before))
    label = tr.label
    log(db, who, "edit", f"휴지통에서 복구함: {label}")
    db.delete(tr)
    db.commit()
    return label


def purge_now(db: Session, tr: Trash, who: str) -> None:
    kind = "자료" if tr.kind == "doc" else "업무"
    db.delete(tr)
    log(db, who, "edit", f"휴지통의 {kind} 1개를 영구 삭제함")
    db.commit()
