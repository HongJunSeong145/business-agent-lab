"""
함께 일하기: 업무 만들기·고치기, 체크리스트(진행률), 활동 기록(소식·업무 스레드), '오늘 할 일' 묶기, 국서 현황

하는 일:
    - 누가 했는지: 공용 계정 하나를 쓰므로 각자 브라우저에 '이름·국서'를 적어 두고(쿠키), 기록에 그 이름을 남긴다.
      로그인(권한)이 아니라 표시용이다
    - 업무의 진행률 = 체크리스트 체크 비율. 체크리스트가 없으면 상태(할 일 0 · 진행 중 50 · 완료 100)
    - 모든 변화(업무 생성·수정·상태·체크·메모·제안 승인·에이전트 실행·업로드)를 활동으로 남긴다 → 국서끼리 같은 소식을 본다
    - 업무 스레드 = 그 업무의 활동. 사람의 메모와 에이전트 답(실행 결과)이 시간순 한 줄로
    - '오늘': 기한 지남 / 오늘·내일 / 이번 주 / 그 뒤 / 기한 없음 순으로 묶는다
입력: SQLAlchemy 세션, 폼 값, 쿠키
출력: DB 변경, 화면용 dict
"""
from __future__ import annotations

from datetime import date, datetime
from urllib.parse import quote, unquote

from sqlalchemy import select
from sqlalchemy.orm import Session

from kgb.groups import COMMON

from .db import Activity, AgentRun, ChecklistItem, Project, Proposal, TaskChange, TaskRow

DEPTS = ["기획국", "재정국", "사무국", "홍보국", "집행국"]
OTHER_TEAMS = ["회장단"]          # 국서는 아니지만 업무를 맡는 곳
TEAMS = DEPTS + OTHER_TEAMS
STATUS_KO = {"todo": "할 일", "doing": "진행 중", "done": "완료"}
ME_COOKIE = "kgb_me"


class FormError(ValueError):
    pass


# ── 누가 ─────────────────────────────────────────────────────────────────────
def projects(db: Session) -> dict[str, str]:
    """사업 목록 {짧은 이름: 자료에서 찾을 이름}. DB 의 사업표가 기준 (코드에 박힌 목록 없음)"""
    return {p.key: p.name for p in db.scalars(select(Project).order_by(Project.id))}


def active_projects(db: Session) -> dict[str, str]:
    """보관하지 않은 사업 — 선택 칸·홈의 사업 진행·폴더 목록에 쓴다.
    (에이전트·검증은 projects(): 늦게 올라온 결과보고서도 보관한 사업 폴더로 가야 하므로)"""
    return {p.key: p.name for p in db.scalars(select(Project).where(Project.archived_at.is_(None)).order_by(Project.id))}


def archived_projects(db: Session) -> dict[str, Project]:
    return {p.key: p for p in db.scalars(select(Project).where(Project.archived_at.is_not(None)).order_by(Project.archived_at.desc()))}


def read_me(raw: str | None) -> dict | None:
    if not raw:
        return None
    name, _, dept = unquote(raw).partition("|")
    name, dept = name.strip()[:20], dept.strip()
    return {"name": name, "dept": dept if dept in TEAMS else ""} if name else None


def me_cookie(name: str, dept: str) -> str:
    name = " ".join(name.split())[:20]
    if not name:
        raise FormError("이름을 적어 주세요.")
    return quote(f"{name}|{dept if dept in TEAMS else ''}")


def actor(me: dict | None, user: str) -> str:
    if not me:
        return user
    return f"{me['name']}({me['dept']})" if me.get("dept") else me["name"]


def log(db: Session, who: str, kind: str, text: str, department: str | None = None,
        task_id: int | None = None, run_id: int | None = None) -> Activity:
    a = Activity(actor=who, kind=kind, text=text, department=department, task_id=task_id, run_id=run_id)
    db.add(a)
    return a


# ── 업무 만들기·고치기 ────────────────────────────────────────────────────────
def _clean_task(form: dict, db: Session) -> dict:
    title = " ".join((form.get("title") or "").split())
    if not title:
        raise FormError("업무 이름을 적어 주세요.")
    if len(title) > 120:
        raise FormError("업무 이름은 120자까지입니다.")
    dept = form.get("department") or ""
    if dept not in TEAMS:
        raise FormError("담당 국서를 골라 주세요.")
    project = form.get("project") or None
    if project and project not in projects(db) and project != COMMON:
        raise FormError("없는 사업입니다.")
    due = (form.get("due") or "").strip() or None
    if due:
        try:
            date.fromisoformat(due)
        except ValueError:
            raise FormError("기한은 날짜로 적어 주세요.") from None
    assignee = " ".join((form.get("assignee") or "").split())[:40] or None
    return {"title": title, "department": dept, "project": project, "due": due, "assignee": assignee}


def create_task(db: Session, form: dict, who: str) -> TaskRow:
    v = _clean_task(form, db)
    t = TaskRow(**v, status="todo", updated_at=datetime.now())
    db.add(t)
    db.flush()
    log(db, who, "create", f"업무를 만듦: {t.title}" + (f" · 기한 {t.due}" if t.due else ""), t.department, t.id)
    db.commit()
    return t


TRACKED = {"due": "기한", "assignee": "담당", "department": "국서"}
VIA_KO = {"edit": "직접 수정", "agent": "에이전트 제안 승인", "revert": "이력에서 되돌림", "delete": "근거 자료 삭제로 되돌림",
          "restore": "휴지통에서 복구"}


def record_change(db: Session, t: TaskRow, field: str, old, new, who: str | None, via: str, note: str | None = None) -> None:
    """기한·담당·국서가 바뀔 때마다 전 값 → 새 값을 남긴다 (값을 바꾸는 쪽에서 부른다)"""
    if field in TRACKED and (old or None) != (new or None):
        db.add(TaskChange(task_id=t.id, field=field, old=old or None, new=new or None, actor=who, via=via, note=note))


def task_changes(db: Session, task_id: int) -> list[TaskChange]:
    return list(db.scalars(select(TaskChange).where(TaskChange.task_id == task_id)
                           .order_by(TaskChange.created_at.desc(), TaskChange.id.desc())))


def revert_change(db: Session, t: TaskRow, c: TaskChange, who: str) -> None:
    """이력의 '전 값'으로 되돌린다. 국서는 있는 국서인지, 기한은 날짜인지 다시 확인"""
    if c.task_id != t.id or c.field not in TRACKED:
        raise FormError("이 업무의 이력이 아닙니다.")
    value = c.old
    if c.field == "department" and value not in TEAMS:
        raise FormError("없는 국서입니다.")
    if c.field == "due" and value:
        try:
            date.fromisoformat(value)
        except ValueError:
            raise FormError("기한 형식이 올바르지 않습니다.") from None
    cur = getattr(t, c.field)
    if (cur or None) == (value or None):
        return
    setattr(t, c.field, value)
    t.updated_at = datetime.now()
    record_change(db, t, c.field, cur, value, who, "revert", f"{c.created_at:%m/%d %H:%M} 변경 이전 값으로")
    log(db, who, "edit", f"{TRACKED[c.field]} {cur or '없음'} → {value or '없음'} (이력에서 되돌림)", t.department, t.id)
    db.commit()


def edit_task(db: Session, t: TaskRow, form: dict, who: str) -> TaskRow:
    v = _clean_task(form, db)
    names = {"title": "이름", "department": "국서", "project": "사업", "due": "기한", "assignee": "담당"}
    changes = [f"{names[k]} {getattr(t, k) or '없음'} → {x or '없음'}" for k, x in v.items() if (getattr(t, k) or None) != x]
    if changes:
        for k, x in v.items():
            record_change(db, t, k, getattr(t, k), x, who, "edit")
            setattr(t, k, x)
        t.updated_at = datetime.now()
        log(db, who, "edit", "; ".join(changes), t.department, t.id)
        db.commit()
    return t


def set_status(db: Session, t: TaskRow, status: str, who: str) -> None:
    if status not in STATUS_KO:
        raise FormError("없는 상태입니다.")
    if t.status != status:
        log(db, who, "status", f"{STATUS_KO[t.status]} → {STATUS_KO[status]}", t.department, t.id)
        t.status, t.updated_at = status, datetime.now()
    db.commit()


# ── 체크리스트·메모 ───────────────────────────────────────────────────────────
def add_check(db: Session, t: TaskRow, text: str, who: str, evidence: dict | None = None, run_id: int | None = None) -> ChecklistItem:
    text = " ".join((text or "").split())[:300]
    if not text:
        raise FormError("할 일을 적어 주세요.")
    c = ChecklistItem(task_id=t.id, text=text, evidence=evidence, run_id=run_id, created_by=who)
    db.add(c)
    log(db, who, "check", f"체크리스트에 추가: {text}" + (" (에이전트 추천에서)" if run_id else ""), t.department, t.id)
    t.updated_at = datetime.now()
    db.commit()
    return c


def add_check_from_run(db: Session, t: TaskRow, run: AgentRun, index: int, who: str) -> ChecklistItem:
    """에이전트 추천 항목을 체크리스트로 옮긴다 (근거 카드도 함께) — 사람이 고른 것만 들어간다"""
    items = run.final.get("items", [])
    if not (0 <= index < len(items)):
        raise FormError("없는 추천 항목입니다.")
    it = items[index]
    if it.get("evidence") and all(e.get("deleted") for e in it["evidence"]):
        raise FormError("근거 자료가 삭제된 항목은 체크리스트에 넣을 수 없습니다.")
    ev = it["evidence"][0] if it.get("evidence") else None
    if ev:
        ev = {k: ev.get(k) for k in ("file", "location", "quote", "chunk_id")}
    return add_check(db, t, it["text"], who, ev, run.id)


def toggle_check(db: Session, c: ChecklistItem, t: TaskRow, who: str) -> None:
    c.done = not c.done
    log(db, who, "check", ("완료: " if c.done else "다시 열기: ") + c.text, t.department, t.id)
    items = db.scalars(select(ChecklistItem).where(ChecklistItem.task_id == t.id)).all()
    if c.done and t.status == "todo":                       # 하나라도 체크하면 '진행 중'
        t.status = "doing"
    if items and all(x.done for x in items) and t.status != "done":
        log(db, "자동", "status", f"{STATUS_KO[t.status]} → 완료 (체크리스트 모두 끝남)", t.department, t.id)
        t.status = "done"
    t.updated_at = datetime.now()
    db.commit()


def delete_check(db: Session, c: ChecklistItem, t: TaskRow, who: str) -> None:
    log(db, who, "check", f"체크리스트에서 지움: {c.text}", t.department, t.id)
    db.delete(c)
    db.commit()


def comment(db: Session, t: TaskRow, text: str, who: str) -> Activity:
    text = (text or "").strip()[:2000]
    if not text:
        raise FormError("메모를 적어 주세요.")
    a = log(db, who, "comment", text, t.department, t.id)
    t.updated_at = datetime.now()
    db.commit()
    return a


# ── 진행률 ───────────────────────────────────────────────────────────────────
def checklists(db: Session, task_ids: list[int] | None = None) -> dict[int, list[ChecklistItem]]:
    q = select(ChecklistItem).order_by(ChecklistItem.id)
    if task_ids is not None:
        q = q.where(ChecklistItem.task_id.in_(task_ids))
    out: dict[int, list[ChecklistItem]] = {}
    for c in db.scalars(q):
        out.setdefault(c.task_id, []).append(c)
    return out


def progress(t: TaskRow, items: list[ChecklistItem]) -> dict:
    if t.status == "done":
        pct = 100
    elif items:
        pct = round(100 * sum(c.done for c in items) / len(items))
    else:
        pct = 50 if t.status == "doing" else 0
    return {"pct": pct, "done": sum(c.done for c in items), "total": len(items)}


def due_label(due: str | None, t0: date) -> tuple[str, str]:
    """(묶음, 표시) — 묶음: overdue | near | week | later | none"""
    if not due:
        return "none", "기한 없음"
    d = date.fromisoformat(due)
    n = (d - t0).days
    if n < 0:
        return "overdue", f"{-n}일 지남"
    if n == 0:
        return "near", "오늘"
    if n == 1:
        return "near", "내일"
    return ("week" if n <= 7 else "later"), f"D-{n}"


GROUPS = [("overdue", "기한 지남"), ("near", "오늘·내일"), ("week", "이번 주"), ("later", "그 뒤"), ("none", "기한 없음")]


def last_activity(db: Session) -> dict[int, Activity]:
    out: dict[int, Activity] = {}
    for a in db.scalars(select(Activity).where(Activity.task_id.is_not(None)).order_by(Activity.id)):
        out[a.task_id] = a
    return out


def task_rows(db: Session, tasks: list[TaskRow], t0: date) -> list[dict]:
    cl = checklists(db, [t.id for t in tasks])
    last = last_activity(db)
    rows = []
    for t in tasks:
        g, label = due_label(t.due, t0)
        rows.append({"t": t, "group": "done" if t.status == "done" else g, "due_label": label,
                     "progress": progress(t, cl.get(t.id, [])), "last": last.get(t.id)})
    return rows


def today_view(db: Session, t0: date, dept: str | None = None) -> dict:
    """'무슨 일을 해야 하나': 내 국서(또는 전체)의 끝나지 않은 업무를 급한 순으로 묶는다"""
    q = select(TaskRow).where(TaskRow.status != "done").order_by(TaskRow.due)
    if dept:
        q = q.where(TaskRow.department == dept)
    rows = task_rows(db, list(db.scalars(q)), t0)
    groups = [(key, name, [r for r in rows if r["group"] == key]) for key, name in GROUPS]
    return {"groups": [g for g in groups if g[2]], "open": len(rows), "pending": pending_proposals(db, dept)}


def proposal_key(x: dict) -> tuple:
    """같은 내용의 제안인지: 여러 실행(질문·업무 도움)이 같은 기한 조정을 각각 제안할 수 있다"""
    who = x.get("task_id") if x.get("op") == "update" else (x.get("title"), x.get("department"))
    return x.get("op"), who, x.get("due")


def pending_proposals(db: Session, dept: str | None = None) -> list[Proposal]:
    """승인 대기 제안. 같은 제안은 한 줄로 (가장 최근 것, .same = 몇 번 나왔는지) — 하나를 승인하면 모두 처리된다"""
    out: dict[tuple, Proposal] = {}
    for p in db.scalars(select(Proposal).where(Proposal.status == "pending").order_by(Proposal.id.desc())):
        if dept and p.payload.get("department") != dept:
            continue
        k = proposal_key(p.payload)
        if k in out:
            out[k].same += 1
        else:
            p.same = 1
            out[k] = p
    return list(out.values())


def dept_status(db: Session, t0: date) -> list[dict]:
    """'얼마나 진행 중인가': 국서별 진행률·지연·마지막 소식 — 모든 국서가 같은 화면을 본다"""
    tasks = list(db.scalars(select(TaskRow)))
    rows = task_rows(db, tasks, t0)
    feed = list(db.scalars(select(Activity).order_by(Activity.id.desc()).limit(300)))
    out = []
    for name in TEAMS:
        mine = [r for r in rows if r["t"].department == name]
        if not mine and name in OTHER_TEAMS:
            continue
        open_ = [r for r in mine if r["t"].status != "done"]
        out.append({"name": name, "total": len(mine), "done": len(mine) - len(open_), "open": len(open_),
                    "doing": sum(r["t"].status == "doing" for r in mine),
                    "overdue": sum(r["group"] == "overdue" for r in open_),
                    "pct": round(sum(r["progress"]["pct"] for r in mine) / len(mine)) if mine else 0,
                    "last": next((a for a in feed if a.department == name), None)})
    return out


def feed(db: Session, department: str | None = None, limit: int = 15) -> list[Activity]:
    q = select(Activity).order_by(Activity.id.desc())
    if department:
        q = q.where(Activity.department == department)
    return list(db.scalars(q.limit(limit)))


def thread(db: Session, task_id: int) -> list[dict]:
    """업무 스레드: 사람의 메모·변경과 에이전트 실행(결과 카드)을 시간순으로"""
    acts = list(db.scalars(select(Activity).where(Activity.task_id == task_id).order_by(Activity.id)))
    runs = {r.id: r for r in db.scalars(select(AgentRun).where(AgentRun.id.in_([a.run_id for a in acts if a.run_id])))}
    props: dict[int, list[Proposal]] = {}
    for p in db.scalars(select(Proposal).where(Proposal.run_id.in_(list(runs)))):
        props.setdefault(p.run_id, []).append(p)
    answer = {a.run_id: a.id for a in acts if a.kind == "agent" and a.run_id}   # 승인·거절 기록 → 그 제안을 낸 에이전트 답으로
    return [{"a": a, "run": runs.get(a.run_id), "proposals": props.get(a.run_id, []), "run_act": answer.get(a.run_id)}
            for a in acts]


def agent_context(db: Session, t: TaskRow) -> dict:
    """에이전트에게 넘기는 이 업무의 진행 상황: 체크리스트와 최근 메모 3개 (외부 LLM 으로 갈 때는 가림 규칙을 거친다)"""
    items = checklists(db, [t.id]).get(t.id, [])
    notes = list(db.scalars(select(Activity).where(Activity.task_id == t.id, Activity.kind == "comment")
                            .order_by(Activity.id.desc()).limit(3)))
    from .db import Deliverable
    ds = db.scalars(select(Deliverable).where(Deliverable.task_id == t.id).order_by(Deliverable.id)).all()
    labels = {"draft": "작성 중", "review": "검토 요청", "approved": "완료 확인"}
    return {"checklist": [{"text": c.text, "done": c.done} for c in items[:15]],
            "notes": [a.text[:200] for a in reversed(notes)], "assignee": t.assignee or "",
            "deliverables": [{"title": d.title, "kind": d.kind, "status": labels.get(d.status, d.status)} for d in ds[:8]]}


def ago(dt: datetime | None, now: datetime | None = None) -> str:
    if not dt:
        return ""
    s = int(((now or datetime.now()) - dt).total_seconds())
    if s < 60:
        return "방금"
    if s < 3600:
        return f"{s // 60}분 전"
    if s < 86400:
        return f"{s // 3600}시간 전"
    return f"{s // 86400}일 전" if s < 86400 * 7 else dt.strftime("%m/%d")


