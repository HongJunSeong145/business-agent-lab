"""
웹 서버 (FastAPI + Jinja2). 데스크톱과 휴대폰이 같은 주소·같은 DB 를 쓰고, 화면은 폭에 맞춰 바뀐다(반응형, PWA).

하는 일 (경로):
    /login /logout                 로그인
    /                              홈: 사업 진행, 이번 주 할 일, 최근 추천(근거 포함), 에이전트 작업 기록
    POST /upload                   자료 업로드 → 에이전트 실행(능동 진입점) → 실행 화면
    POST /ask                      질문 → 에이전트 실행 → 실행 화면
    /runs/{id}                     최종 결과·근거 카드·보드 변경 제안(승인/거절)·피드백·결정 기록 패널
    /docs, /docs/{id}              자료 목록(사업 그룹 수정), 원문 보기(근거 위치 강조)
    /board                         업무 보드
    /depts, /depts/{국서}, /tasks/{id}  국서별 업무 공간, 업무 화면("이 업무 도와줘")
    /calendar                      달력: 업무 기한(확정)·승인 대기 제안(점선)·자료에서 읽은 행사일·정산 기한
    POST /contacts...              인적사항·연락처 (홈 맨 아래, 사용자가 직접 입력·수정·삭제)
    /api/...                       같은 데이터를 JSON 으로
실행: uvicorn kgb.web.app:app --reload  (먼저 python -m kgb.web.seed 로 계정·데모 자료)
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from kgb.groups import COMMON, DEMO_PROJECTS
from kgb.ingest.parse import UnsupportedFormat

from . import contacts as contacts_svc
from . import service
from .auth import COOKIE, MAX_AGE, make_cookie, read_cookie, verify_password
from .db import AgentRun, Document, Feedback, Proposal, SessionLocal, TaskRow, User, init_db

HERE = Path(__file__).resolve().parent
TYPE_KO = {"minutes": "회의록", "plan": "기획안", "settlement": "정산서", "report": "결과보고서", "rule": "세칙", "other": "기타"}
ACTION_KO = {"search_references": "근거 찾기", "extract_tasks": "할 일 추출", "assign_group": "사업 배정",
             "check_consistency": "정합성 점검", "update_task_board": "보드 변경 제안", "recommend": "추천",
             "request_missing_info": "자료 요청", "abstain": "답하지 않음"}

@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title="KGB_Agent 2.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(TYPE_KO=TYPE_KO, ACTION_KO=ACTION_KO, PROJECTS=DEMO_PROJECTS, COMMON=COMMON,
                             CONTACT_CATEGORIES=contacts_svc.CATEGORIES)
templates.env.filters["masked"] = contacts_svc.masked



def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
def _login_redirect(request: Request, exc: LoginRequired):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "login required"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


def current_user(request: Request) -> str:
    u = read_cookie(request.cookies.get(COOKIE))
    if not u:
        raise LoginRequired()
    return u


def page(request: Request, name: str, **ctx):
    return templates.TemplateResponse(request, name, {"user": read_cookie(request.cookies.get(COOKIE)), **ctx})


# ── 로그인 ──
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, error: str = ""):
    return page(request, "login.html", error=error)


@app.post("/login")
def login(username: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    u = db.scalar(select(User).where(User.username == username))
    if not u or not verify_password(password, u.password_hash):
        return RedirectResponse("/login?error=1", status_code=303)
    r = RedirectResponse("/", status_code=303)
    r.set_cookie(COOKIE, make_cookie(u.username), max_age=MAX_AGE, httponly=True, samesite="lax",
                 secure=os.environ.get("KGB_SECURE_COOKIE") == "1")
    return r


@app.post("/logout")
def logout():
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(COOKIE)
    return r


# ── 홈 ──
@app.get("/", response_class=HTMLResponse)
def home(request: Request, cerr: str = "", user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "home.html", d=service.home_data(db), contacts=contacts_svc.grouped(db),
                cerr=contacts_svc.MESSAGES.get(cerr, ""))


# ── 인적사항·연락처 (사용자가 직접 입력) ──
def _contact_form(category: str, name: str, role: str, phone: str, email: str, memo: str) -> dict:
    return {"category": category, "name": name, "role": role, "phone": phone, "email": email, "memo": memo}


def _contact_saved(db: Session, form: dict, user: str, cid: int | None = None):
    try:
        contacts_svc.save(db, form, user, cid)
    except contacts_svc.ContactError as e:
        return RedirectResponse(f"/?cerr={e.code}#contacts", status_code=303)
    return RedirectResponse("/#contacts", status_code=303)


@app.post("/contacts")
def contact_add(category: str = Form(""), name: str = Form(""), role: str = Form(""), phone: str = Form(""),
                email: str = Form(""), memo: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    return _contact_saved(db, _contact_form(category, name, role, phone, email, memo), user)


@app.post("/contacts/{cid}")
def contact_edit(cid: int, category: str = Form(""), name: str = Form(""), role: str = Form(""), phone: str = Form(""),
                 email: str = Form(""), memo: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    return _contact_saved(db, _contact_form(category, name, role, phone, email, memo), user, cid)


@app.post("/contacts/{cid}/delete")
def contact_delete(cid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    contacts_svc.delete(db, cid)
    return RedirectResponse("/#contacts", status_code=303)


@app.post("/upload")
async def upload(request: Request, file: UploadFile = File(...), user: str = Depends(current_user), db: Session = Depends(get_db)):
    content = await file.read()
    try:
        doc = service.save_upload(db, file.filename or "upload", content, user)
    except UnsupportedFormat as e:
        return page(request, "error.html", message=str(e))
    run = service.run_and_save(db, {"type": "upload", "file": doc.filename}, user)
    return RedirectResponse(f"/runs/{run.id}", status_code=303)


@app.post("/ask")
def ask(text: str = Form(...), project: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    run = service.run_and_save(db, {"type": "question", "project": project, "text": text.strip()}, user)
    return RedirectResponse(f"/runs/{run.id}", status_code=303)


# ── 실행 결과 ──
def _doc_links(db: Session, final: dict) -> dict[str, int]:
    names = {e["file"] for it in final.get("items", []) for e in it["evidence"]} | {e["file"] for e in final.get("related", [])}
    return {d.filename: d.id for d in db.scalars(select(Document).where(Document.filename.in_(names)))}


@app.get("/runs/{rid}", response_class=HTMLResponse)
def run_view(rid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    run = db.get(AgentRun, rid) or _404()
    props = db.scalars(select(Proposal).where(Proposal.run_id == rid)).all()
    fb = {f.item_index: f.kind for f in db.scalars(select(Feedback).where(Feedback.run_id == rid, Feedback.user == user))}
    return page(request, "run.html", run=run, proposals=props, links=_doc_links(db, run.final), feedback=fb)


@app.get("/runs", response_class=HTMLResponse)
def runs_list(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    runs = db.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(50)).all()
    return page(request, "runs.html", runs=runs)


@app.post("/proposals/{pid}/{decision}")
def proposal_decide(pid: int, decision: str, user: str = Depends(current_user), db: Session = Depends(get_db)):
    if decision not in ("approve", "reject"):
        raise HTTPException(400)
    p = service.decide_proposal(db, pid, decision == "approve", user) or _404()
    return RedirectResponse(f"/runs/{p.run_id}#proposals", status_code=303)


@app.post("/feedback")
def feedback(run_id: int = Form(...), item_index: int = Form(...), kind: str = Form(...),
             user: str = Depends(current_user), db: Session = Depends(get_db)):
    if kind not in ("up", "down", "done", "irrelevant"):
        raise HTTPException(400)
    old = db.scalar(select(Feedback).where(Feedback.run_id == run_id, Feedback.item_index == item_index, Feedback.user == user))
    if old:
        old.kind = kind
    else:
        db.add(Feedback(run_id=run_id, item_index=item_index, kind=kind, user=user))
    db.commit()
    return JSONResponse({"ok": True, "kind": kind})


# ── 자료 ──
@app.get("/docs", response_class=HTMLResponse)
def docs_list(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    docs = db.scalars(select(Document).order_by(Document.project, Document.doc_date)).all()
    return page(request, "docs.html", docs=docs)


@app.post("/docs/{did}/project")
def doc_project(did: int, project: str = Form(...), user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    if project not in DEMO_PROJECTS and project != COMMON:
        raise HTTPException(400)
    d.project = project
    db.commit()
    return RedirectResponse("/docs", status_code=303)


@app.get("/docs/{did}", response_class=HTMLResponse)
def doc_view(did: int, request: Request, chunk: str = "", q: str = "", user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    parsed, marked, c = service.chunk_blocks(db, d, chunk or None)
    return page(request, "doc.html", doc=d, parsed=parsed, marked=set(marked), chunk=c, quote=q)


@app.get("/docs/{did}/raw")
def doc_raw(did: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    return Response(d.content, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(d.filename)}"},
                    media_type="application/octet-stream")


# ── 업무 보드 ──
@app.get("/board", response_class=HTMLResponse)
def board(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    tasks = db.scalars(select(TaskRow).order_by(TaskRow.due)).all()
    pending = db.scalars(select(Proposal).where(Proposal.status == "pending").order_by(Proposal.id.desc())).all()
    return page(request, "board.html", tasks=tasks, pending=pending, today=service.today())


def _local(path: str, default: str) -> str:
    """돌아갈 주소는 이 사이트 안의 경로만 (외부 주소로 보내는 리다이렉트 방지)"""
    return path if path.startswith("/") and not path.startswith("//") else default


@app.post("/tasks/{tid}/status")
def task_status(tid: int, status: str = Form(...), next: str = Form("/board"), user: str = Depends(current_user),
                db: Session = Depends(get_db)):
    t = db.get(TaskRow, tid) or _404()
    if status not in ("todo", "doing", "done"):
        raise HTTPException(400)
    t.status = status
    db.commit()
    return RedirectResponse(_local(next, "/board"), status_code=303)


# ── 달력 ──
@app.get("/calendar", response_class=HTMLResponse)
def calendar_view(request: Request, m: str = "", dept: str = "", user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "calendar.html", c=service.calendar_data(db, m or None, dept or None))


# ── 국서별 업무 공간 ──
@app.get("/depts", response_class=HTMLResponse)
def depts(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "depts.html", depts=service.dept_overview(db), today=service.today())


@app.get("/depts/{name}", response_class=HTMLResponse)
def dept(name: str, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "dept.html", d=service.dept_data(db, name), depts=[x["name"] for x in service.dept_overview(db)])


@app.get("/tasks/{tid}", response_class=HTMLResponse)
def task_view(tid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = service.task_data(db, tid) or _404()
    links = _doc_links(db, {"items": [{"evidence": [d["source"]]}]} if d["source"] else {})
    return page(request, "task.html", d=d, links=links)


@app.post("/tasks/{tid}/help")
def task_help(tid: int, text: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    """업무 안에서 에이전트 부르기: 요청 문구가 없으면 '이 업무에 필요한 근거·주의점·참고 자료'"""
    t = db.get(TaskRow, tid) or _404()
    trig = {"type": "task", "task_id": f"T{t.id}", "text": text.strip(), "title": t.title, "department": t.department}
    run = service.run_and_save(db, trig, user)
    return RedirectResponse(f"/runs/{run.id}", status_code=303)


# ── JSON API (같은 데이터) ──
@app.get("/api/home")
def api_home(user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = service.home_data(db)
    return {"today": d["today"].isoformat(), "projects": d["projects"],
            "week": [{"id": t.id, "title": t.title, "department": t.department, "due": t.due, "status": t.status} for t in d["week"]],
            "recent": [{"id": r.id, "trigger": r.trigger, "final": r.final} for r in d["recent"]]}


@app.get("/api/depts/{name}")
def api_dept(name: str, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = service.dept_data(db, name)
    return {"dept": name, "open": d["open"],
            "groups": {p: {s: [{"id": x["t"].id, "title": x["t"].title, "due": x["t"].due, "status": x["t"].status, "state": x["state"]}
                               for x in xs] for s, xs in g.items()} for p, g in d["groups"].items()}}


@app.get("/api/runs/{rid}")
def api_run(rid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    run = db.get(AgentRun, rid) or _404()
    return {"id": run.id, "policy": run.policy, "today": run.today, "trigger": run.trigger, "final": run.final,
            "steps": [{"step": s.step, "action": s.action, "args": s.args, "reason": s.reason, "result": s.result,
                       "status": s.status, "ms": s.ms} for s in run.steps]}


# ── PWA ──
@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(HERE / "static" / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def sw():
    return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript")


@app.get("/healthz")
def healthz():
    return {"ok": True}


def _404():
    raise HTTPException(404)


def _quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s)
