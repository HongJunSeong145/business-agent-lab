"""
웹 서버 (FastAPI + Jinja2). 데스크톱과 휴대폰이 같은 주소·같은 DB 를 쓰고, 화면은 폭에 맞춰 바뀐다(반응형, PWA).

하는 일 (경로):
    /login /logout                 로그인
    /                              오늘: 내 국서의 할 일(급한 순), 승인 대기 제안, 국서 현황(진행률·지연), 소식, 연락처
    POST /me                       이 브라우저를 쓰는 사람 '이름·국서' (기록에 남는 이름, 권한 아님)
    POST /upload                   자료 업로드 → 에이전트 실행(능동 진입점) → 실행 화면
    POST /ask                      질문 → 에이전트 실행 → 실행 화면
    /runs/{id}                     최종 결과·근거 카드·보드 변경 제안(승인/거절)·피드백·결정 기록 패널
    /docs, /docs/{id}              자료 목록(사업 그룹 수정), 원문 보기(근거 위치 강조)
    /board                         업무 보드
    /depts, /depts/{국서}           국서별 업무 공간(진행률·새 업무·국서 소식)
    /tasks/{id}                    업무 페이지: 속성(담당·기한·상태), 체크리스트(진행률), 스레드(메모 + 에이전트 답)
    POST /tasks, /tasks/{id}/...   업무 만들기·고치기·지우기, 체크리스트, 메모, 에이전트 도움(help)
    /calendar                      달력: 업무 기한(확정)·승인 대기 제안(점선)·자료에서 읽은 행사일·정산 기한
    POST /contacts...              인적사항·연락처 (홈 맨 아래, 사용자가 직접 입력·수정·삭제)
    /api/...                       같은 데이터를 JSON 으로
실행: uvicorn kgb.web.app:app --reload  (먼저 python -m kgb.web.seed 로 계정·데모 자료)
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from kgb.agent.tools import wants_draft
from kgb.groups import COMMON
from kgb.ingest.parse import UnsupportedFormat

from . import collab
from . import deliverables as deliv
from . import purge
from . import contacts as contacts_svc
from . import service
from .auth import COOKIE, MAX_AGE, make_cookie, read_cookie, verify_password
from .db import AgentRun, ChecklistItem, Deliverable, DocVersion, Document, Feedback, Proposal, SessionLocal, TaskChange, TaskRow, Trash, User, init_db

HERE = Path(__file__).resolve().parent
TYPE_KO = service.DOC_TYPES
ACTION_KO = {"search_references": "근거 찾기", "extract_tasks": "할 일 추출", "assign_group": "사업 배정",
             "check_consistency": "정합성 점검", "update_task_board": "보드 변경 제안", "recommend": "추천",
             "request_missing_info": "자료 요청", "abstain": "답하지 않음", "read_document": "원문 읽기",
             "write_draft": "초안 작성", "draft": "초안"}

@asynccontextmanager
async def lifespan(_app):
    init_db()
    with SessionLocal() as s:
        purge.purge_expired(s)           # 기간 지난 휴지통 항목 (화면을 열 때도 확인)
    yield


app = FastAPI(title="KGB_Agent 2.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)   # /docs 는 '자료' 화면이다 (FastAPI 기본 API 문서가 가로채지 않게)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals.update(TYPE_KO=TYPE_KO, ACTION_KO=ACTION_KO, COMMON=COMMON, UNASSIGNED=service.UNASSIGNED,
                             ACCEPT=",".join(sorted(service.ALLOWED)),
                             CONTACT_CATEGORIES=contacts_svc.CATEGORIES)
# 화면 껍데기 파일(CSS·JS)의 내용 해시. 주소에 붙여(?v=…) 배포가 바뀌면 브라우저·서비스 워커가 옛 파일을 쓰지 않게 한다
# (12-20: 캐시에 남은 옛 app.js 가 '만들어 달라기' 버튼 값을 빼먹어 제작 요청이 일반 질문으로 처리된 일이 있었다)
ASSET_V = hashlib.sha1(b"".join((HERE / "static" / n).read_bytes() for n in ("app.js", "style.css"))).hexdigest()[:10]
templates.env.globals["ASSET_V"] = ASSET_V
templates.env.filters["masked"] = contacts_svc.masked
templates.env.filters["ago"] = collab.ago
templates.env.filters["norm"] = lambda x: " ".join((x or "").split())[:300]


def rec_label(text: str, evidence: list[dict]) -> str:
    """추천 문장이 바로 아래 근거 카드의 인용을 그대로 되풀이하면 앞의 이름표만 보인다
    ('참고: <인용> — 파일 · 위치' → '참고', '12/04 마감 (D-16): <인용>' → '12/04 마감 (D-16)'). 인용이 없으면 문장 그대로"""
    q = (evidence[0].get("quote") or "").strip() if evidence else ""
    if q and q in text:
        head = text.split(q, 1)[0].strip().rstrip(":").strip()
        if head:
            return "참고 자료" if head == "참고" else head
    return text


templates.env.filters["rec_label"] = rec_label
templates.env.globals.update(TEAMS=collab.TEAMS, STATUS_KO=collab.STATUS_KO)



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


def purge_allowed(db: Session, user: str, password: str) -> bool:
    """영구 삭제 권한: KGB_PURGE_PASSWORD 가 있으면 그 비밀번호(임원만 아는), 없으면 로그인 비밀번호를 다시 입력.
    학생회가 계정 하나를 함께 쓰므로, 영구 삭제만 따로 막으려면 별도 비밀번호가 필요하다"""
    import hmac
    special = os.environ.get("KGB_PURGE_PASSWORD")
    if special:
        return hmac.compare_digest(password.encode(), special.encode())
    u = db.scalar(select(User).where(User.username == user))
    return bool(u and password and verify_password(password, u.password_hash))


def purge_label() -> str:
    return "영구 삭제 비밀번호 (임원에게 받은 것)" if os.environ.get("KGB_PURGE_PASSWORD") else "로그인 비밀번호를 다시 입력"


templates.env.globals["purge_label"] = purge_label
templates.env.globals.update(DELIV_STATUS=deliv.STATUS, DELIV_KINDS=deliv.KINDS)


def md(text: str | None) -> Markup:
    """작업물 본문(마크다운 일부)을 화면용 HTML 로: # 제목, - 글머리, 1. 번호, | 표 |, > 인용, **굵게**, ---.
    먼저 전부 이스케이프하므로 사람이 쓴 글에 태그가 있어도 실행되지 않는다"""
    import re as _re
    out: list[str] = []
    rows: list[list[str]] = []
    lst: list[str] = []

    def inline(x: str) -> str:
        return _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", str(escape(x)))

    def flush():
        if rows:
            body = [r for r in rows if not all(_re.fullmatch(r"\s*:?-{2,}:?\s*", c) for c in r)]
            if body:
                head, rest = body[0], body[1:]
                out.append("<div class='md-table'><table><thead><tr>" + "".join(f"<th>{inline(c.strip())}</th>" for c in head)
                           + "</tr></thead><tbody>" + "".join("<tr>" + "".join(f"<td>{inline(c.strip())}</td>" for c in r) + "</tr>"
                                                              for r in rest) + "</tbody></table></div>")
            rows.clear()
        if lst:
            out.append("<ul>" + "".join(f"<li>{x}</li>" for x in lst) + "</ul>")
            lst.clear()

    for line in (text or "").splitlines():
        s2 = line.rstrip()
        if s2.strip().startswith("|"):
            if lst:
                out.append("<ul>" + "".join(f"<li>{x}</li>" for x in lst) + "</ul>"); lst.clear()
            rows.append(s2.strip().strip("|").split("|"))
            continue
        m_li = _re.match(r"\s*(?:[-*•]|\d{1,2}[.)])\s+(.*)", s2)
        if m_li:
            if rows:
                flush()
            lst.append(inline(m_li.group(1)))
            continue
        flush()
        m = _re.match(r"(#{1,4})\s+(.*)", s2)
        if m:
            lv = min(len(m.group(1)) + 1, 4)
            out.append(f"<h{lv}>{inline(m.group(2))}</h{lv}>")
        elif _re.fullmatch(r"\s*-{3,}\s*", s2):
            out.append("<hr>")
        elif s2.lstrip().startswith(">"):
            out.append(f"<blockquote>{inline(s2.lstrip()[1:].strip())}</blockquote>")
        elif s2.strip():
            out.append(f"<p>{inline(s2)}</p>")
    flush()
    return Markup("\n".join(out))


templates.env.filters["md"] = md


def page(request: Request, name: str, status_code: int = 200, **ctx):
    with SessionLocal() as s:            # 사업 목록은 DB 가 기준 (선택 칸·홈의 사업 진행에 쓰임)
        ctx.setdefault("PROJECTS", collab.active_projects(s))       # 선택 칸에는 보관하지 않은 사업만
        ctx.setdefault("ARCHIVED", set(collab.archived_projects(s)))
    return templates.TemplateResponse(request, name, {"user": read_cookie(request.cookies.get(COOKIE)),
                                                      "me": collab.read_me(request.cookies.get(collab.ME_COOKIE)), **ctx},
                                      status_code=status_code)


def who(request: Request, user: str) -> str:
    """기록에 남길 이름: 이 브라우저에 적어 둔 '이름(국서)', 없으면 로그인 계정"""
    return collab.actor(collab.read_me(request.cookies.get(collab.ME_COOKIE)), user)


@app.exception_handler(collab.FormError)
def _form_error(request: Request, exc: collab.FormError):
    return page(request, "error.html", status_code=400, message=str(exc))


_HTTP_KO = {404: "찾는 화면이 없습니다. 지워졌거나 주소가 바뀌었을 수 있습니다.", 400: "요청을 처리할 수 없습니다."}


@app.exception_handler(StarletteHTTPException)
def _http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith(("/api/", "/feedback")):   # 화면 밖(fetch) 요청만 JSON
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    return page(request, "error.html", status_code=exc.status_code,
                message=_HTTP_KO.get(exc.status_code, f"오류가 났습니다 ({exc.status_code})."))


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
def home(request: Request, cerr: str = "", scope: str = "", m: str = "", user: str = Depends(current_user),
         db: Session = Depends(get_db)):
    me = collab.read_me(request.cookies.get(collab.ME_COOKIE))
    dept = None if scope == "all" or not me else (me.get("dept") or None)
    t0 = service.today()
    purge.purge_expired(db)
    return page(request, "home.html", d=service.home_data(db), contacts=contacts_svc.grouped(db),
                cal=service.calendar_data(db, m or None, dept), cal_extra="&scope=all" if scope == "all" else "",
                cerr=contacts_svc.MESSAGES.get(cerr, ""), today=collab.today_view(db, t0, dept), scope_dept=dept,
                status=collab.dept_status(db, t0), feed=collab.feed(db, limit=12))


@app.post("/me")
def set_me(name: str = Form(""), dept: str = Form(""), next: str = Form("/"), user: str = Depends(current_user)):
    r = RedirectResponse(_local(next, "/"), status_code=303)
    r.set_cookie(collab.ME_COOKIE, collab.me_cookie(name, dept), max_age=MAX_AGE, httponly=True, samesite="lax",
                 secure=os.environ.get("KGB_SECURE_COOKIE") == "1")
    return r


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


# 업로드 두 경로는 async 가 아닌 일반 함수로 둔다 → FastAPI 가 별도 스레드에서 돌린다.
# Claude 분석(1~3분)이 이벤트 루프를 막으면 그동안 서버 전체가 멈추고 Render 상태 확인(/healthz, 5초)이 실패해 502 가 난다 (2026-12-20)
@app.post("/upload")
def upload(request: Request, file: UploadFile = File(...), project: str = Form(""), user: str = Depends(current_user),
           db: Session = Depends(get_db)):
    content = file.file.read()
    try:
        doc = service.save_upload(db, file.filename or "upload", content, user)
    except UnsupportedFormat as e:
        return page(request, "error.html", message=str(e))
    chosen = project if project in collab.active_projects(db) or project == COMMON else None   # 사업 폴더에서 올리면 그 사업
    if not service.readable(doc):                    # 이미지·PPTX: 보관만 (에이전트는 읽지 않음)
        doc.project = chosen or doc.project
        collab.log(db, who(request, user), "upload", f"자료를 보관함: {doc.filename} ({TYPE_KO.get(doc.doc_type, doc.doc_type)})")
        db.commit()
        return RedirectResponse(f"/projects/{_quote(doc.project or service.UNASSIGNED)}?added={doc.id}", status_code=303)
    return _analyse(request, db, doc, user, chosen)


def _analyse(request: Request, db: Session, doc: Document, user: str, chosen: str | None = None):
    """읽는 형식: 에이전트가 읽고 업무를 제안 (새 버전이면 새 내용으로 다시 — 이미 보드에 있는 업무는 다시 제안하지 않음)"""
    run = service.run_and_save(db, {"type": "upload", "file": doc.filename}, user)
    if chosen and doc.project != chosen:
        doc.project = chosen
    what, more = "자료를 올림", ""
    if getattr(doc, "new_version", None):
        what = f"새 버전(v{doc.new_version})을 올림"
        n = service.mark_outdated(db, doc, run, doc.new_version)
        more = f" · 이전 버전의 대기 제안 {n}건 재검토 필요" if n else ""
    collab.log(db, who(request, user), "upload", f"{what}: {doc.filename} → 에이전트 {_result_ko(run)}{more}", run_id=run.id)
    db.commit()
    return RedirectResponse(f"/runs/{run.id}", status_code=303)


@app.post("/docs/{did}/version")
def doc_new_version(did: int, request: Request, file: UploadFile = File(...), user: str = Depends(current_user),
                    db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    content = file.file.read()
    try:
        d = service.save_upload(db, file.filename or d.filename, content, user, target=d)
    except UnsupportedFormat as e:
        return page(request, "error.html", message=str(e))
    if d.new_version is None:
        return RedirectResponse(f"/docs/{did}?same=1", status_code=303)
    if not service.readable(d):
        collab.log(db, who(request, user), "upload", f"새 버전(v{d.new_version})을 보관함: {d.filename}")
        db.commit()
        return RedirectResponse(f"/docs/{did}#versions", status_code=303)
    return _analyse(request, db, d, user)


def _version(db: Session, did: int, vid: int):
    d = db.get(Document, did) or _404()
    v = db.get(DocVersion, vid)
    if v is None or v.doc_id != d.id:
        _404()
    return d, v


@app.get("/docs/{did}/versions/{vid}/raw")
def doc_version_raw(did: int, vid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d, v = _version(db, did, vid)
    stem, dot, ext = d.filename.rpartition(".")
    name = f"{stem}_v{v.version}.{ext}" if dot else f"{d.filename}_v{v.version}"
    return Response(v.content, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(name)}"},
                    media_type="application/octet-stream")


@app.post("/docs/{did}/versions/{vid}/restore")
def doc_version_restore(did: int, vid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d, v = _version(db, did, vid)
    service.restore_version(db, d, v, who(request, user))
    return RedirectResponse(f"/docs/{did}#versions", status_code=303)


@app.post("/docs/{did}/versions/{vid}/delete")
def doc_version_delete(did: int, vid: int, request: Request, password: str = Form(""), user: str = Depends(current_user),
                       db: Session = Depends(get_db)):
    d, v = _version(db, did, vid)
    if not purge_allowed(db, user, password):
        return RedirectResponse(f"/docs/{did}?verr=1#versions", status_code=303)
    service.delete_version(db, d, v, who(request, user))
    return RedirectResponse(f"/docs/{did}#versions", status_code=303)


@app.post("/ask")
def ask(request: Request, text: str = Form(...), project: str = Form(""), user: str = Depends(current_user),
        db: Session = Depends(get_db)):
    run = service.run_and_save(db, {"type": "question", "project": project, "text": text.strip()}, user)
    collab.log(db, who(request, user), "ask", f"질문: “{text.strip()[:80]}” → 에이전트 {_result_ko(run)}", run_id=run.id)
    db.commit()
    return RedirectResponse(f"/runs/{run.id}", status_code=303)


def _result_ko(run) -> str:
    f = run.final
    n = len(f.get("items", []))
    props = len(f.get("proposals", []))
    return {"recommend": f"추천 {n}건", "request_missing_info": "자료 요청", "abstain": "답하지 않음(근거 없음)",
            "draft": f"초안: {f.get('title', '')}"}.get(
        f.get("type"), f.get("type", "")) + (f" · 보드 제안 {props}건" if props else "")


# ── 실행 결과 ──
def _doc_links(db: Session, final: dict) -> dict[str, int]:
    names = ({e["file"] for it in final.get("items", []) for e in it["evidence"]} | {e["file"] for e in final.get("related", [])}
             | {e["file"] for e in final.get("evidence", [])})
    return {d.filename: d.id for d in db.scalars(select(Document).where(Document.filename.in_(names)))}


@app.get("/runs/{rid}", response_class=HTMLResponse)
def run_view(rid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    run = db.get(AgentRun, rid) or _404()
    props = db.scalars(select(Proposal).where(Proposal.run_id == rid)).all()
    fb = {f.item_index: f.kind for f in db.scalars(select(Feedback).where(Feedback.run_id == rid, Feedback.user == user))}
    hint = (run.final or {}).get("type_hint")
    if hint:                                            # 이미 그 종류로 바꿨으면 알림을 내린다
        d = db.get(Document, hint.get("doc_id") or 0)
        hint = hint if d and d.doc_type != hint["doc_type"] else None
    delivered = db.scalar(select(Deliverable.id).where(Deliverable.run_id == rid))
    return page(request, "run.html", run=run, proposals=props, links=_doc_links(db, run.final), feedback=fb, type_hint=hint,
                delivered=delivered)


@app.get("/runs/{rid}/draft.docx")
def run_draft_docx(rid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """에이전트 초안을 Word 파일로 (바로 고쳐 쓰도록)"""
    run = db.get(AgentRun, rid) or _404()
    f = run.final or {}
    if f.get("type") != "draft":
        _404()
    from urllib.parse import quote
    data = service.draft_docx(f)
    name = f"{(f.get('title') or '초안')[:60]}.docx"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


# ── 작업물 (업무에 올린 결과물, 노션 페이지처럼) ──
@app.post("/runs/{rid}/deliver")
def run_deliver(rid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """에이전트 초안을 그 업무의 작업물로 올린다"""
    run = db.get(AgentRun, rid) or _404()
    d = deliv.from_run(db, run, who(request, user))
    return RedirectResponse(f"/deliverables/{d.id}", status_code=303)


@app.post("/tasks/{tid}/deliverables")
def deliverable_new(tid: int, request: Request, title: str = Form(""), kind: str = Form("기타"), body: str = Form(""),
                    user: str = Depends(current_user), db: Session = Depends(get_db)):
    t = db.get(TaskRow, tid) or _404()
    d = deliv.create(db, t, title, kind, body, who(request, user))
    return RedirectResponse(f"/deliverables/{d.id}", status_code=303)


@app.get("/deliverables", response_class=HTMLResponse)
def deliverable_list(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    items = deliv.all_recent(db)
    tasks = {t.id: t for t in db.scalars(select(TaskRow).where(TaskRow.id.in_([x.task_id for x in items])))}
    return page(request, "deliverables.html", items=items, tasks=tasks)


@app.get("/deliverables/{did}", response_class=HTMLResponse)
def deliverable_view(did: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Deliverable, did) or _404()
    t = db.get(TaskRow, d.task_id)
    all_tasks = db.scalars(select(TaskRow).order_by(TaskRow.department, TaskRow.due)).all()
    src = db.get(Deliverable, d.copied_from) if d.copied_from else None
    run = db.get(AgentRun, d.run_id) if d.run_id else None
    from kgb.agent.tools import card_text
    return page(request, "deliverable.html", d=d, t=t, all_tasks=all_tasks, src=src, run=run, full=deliv.full_text(d),
                cards_src=card_text(d.cards) if d.cards else "")


@app.post("/deliverables/{did}/edit")
def deliverable_edit(did: int, request: Request, title: str = Form(""), kind: str = Form("기타"), body: str = Form(""),
                     cards: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Deliverable, did) or _404()
    deliv.update(db, d, title, kind, body, cards, who(request, user))
    return RedirectResponse(f"/deliverables/{did}", status_code=303)


@app.post("/deliverables/{did}/status")
def deliverable_status(did: int, request: Request, status: str = Form(...), user: str = Depends(current_user),
                       db: Session = Depends(get_db)):
    d = db.get(Deliverable, did) or _404()
    deliv.set_status(db, d, status, who(request, user))
    return RedirectResponse(f"/deliverables/{did}", status_code=303)


@app.post("/deliverables/{did}/copy")
def deliverable_copy(did: int, request: Request, task_id: int = Form(...), user: str = Depends(current_user),
                     db: Session = Depends(get_db)):
    d = db.get(Deliverable, did) or _404()
    target = db.get(TaskRow, task_id) or _404()
    n = deliv.copy_to(db, d, target, who(request, user))
    return RedirectResponse(f"/deliverables/{n.id}", status_code=303)


@app.post("/deliverables/{did}/delete")
def deliverable_delete(did: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Deliverable, did) or _404()
    tid = deliv.delete(db, d, who(request, user))
    return RedirectResponse(f"/tasks/{tid}" if db.get(TaskRow, tid) else "/deliverables", status_code=303)


@app.get("/deliverables/{did}/file.docx")
def deliverable_docx(did: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Deliverable, did) or _404()
    from urllib.parse import quote
    name = f"{d.title[:60]}.docx"
    return Response(service.draft_docx(deliv.as_final(d)),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@app.get("/runs", response_class=HTMLResponse)
def runs_list(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    runs = db.scalars(select(AgentRun).order_by(AgentRun.id.desc()).limit(50)).all()
    return page(request, "runs.html", runs=runs)


@app.post("/proposals/{pid}/{decision}")
def proposal_decide(request: Request, pid: int, decision: str, next: str = Form(""), user: str = Depends(current_user),
                    db: Session = Depends(get_db)):
    if decision not in ("approve", "reject"):
        raise HTTPException(400)
    p = service.decide_proposal(db, pid, decision == "approve", user, who(request, user)) or _404()
    return RedirectResponse(_local(next, f"/runs/{p.run_id}#proposals") if next else f"/runs/{p.run_id}#proposals",
                            status_code=303)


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
    moved = request.query_params.get("moved")
    return page(request, "docs.html", docs=docs, moved=int(moved) if moved and moved.isdigit() else None,
                archived_now=request.query_params.get("archived"),
                folders=service.project_folders(db), trash_n=len(purge.trash_items(db)))


@app.post("/projects")
def project_create(request: Request, key: str = Form(""), name: str = Form(""), next: str = Form("/docs"),
                   user: str = Depends(current_user), db: Session = Depends(get_db)):
    try:
        _, moved = service.create_project(db, key, name, who(request, user))
    except service.ProjectError as e:
        raise collab.FormError(str(e)) from None
    dest = _local(next, "/docs")
    return RedirectResponse(dest + ("&" if "?" in dest else "?") + f"moved={len(moved)}", status_code=303)


@app.post("/projects/{key}/archive")
def project_archive(key: str, request: Request, on: int = Form(1), user: str = Depends(current_user), db: Session = Depends(get_db)):
    try:
        service.archive_project(db, key, who(request, user), bool(on))
    except service.ProjectError:
        _404()
    return RedirectResponse(f"/projects/{_quote(key)}" if not on else f"/docs?archived={_quote(key)}", status_code=303)


@app.get("/projects/{key}", response_class=HTMLResponse)
def project_view(key: str, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    f = service.project_folder(db, key) or _404()
    added = request.query_params.get("added")
    return page(request, "project.html", f=f, added=int(added) if added and added.isdigit() else None)


def _back(request: Request, default: str) -> str:
    ref = request.headers.get("referer") or ""
    path = ref.split(str(request.base_url).rstrip("/"), 1)[-1] if ref.startswith(str(request.base_url)) else ""
    return _local(path, default)


@app.post("/docs/{did}/project")
def doc_project(did: int, request: Request, project: str = Form(...), user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    if project not in collab.projects(db) and project != COMMON:
        raise HTTPException(400)
    d.project = project
    db.commit()
    return RedirectResponse(_back(request, "/docs"), status_code=303)


@app.post("/docs/{did}/type")
def doc_type(did: int, request: Request, doc_type: str = Form(...), user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    try:
        service.set_doc_type(db, d, doc_type, who(request, user))
    except ValueError:
        raise HTTPException(400) from None
    return RedirectResponse(_back(request, "/docs"), status_code=303)


@app.get("/docs/{did}", response_class=HTMLResponse)
def doc_view(did: int, request: Request, chunk: str = "", q: str = "", user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    parsed, marked, c = service.chunk_blocks(db, d, chunk or None)
    return page(request, "doc.html", doc=d, parsed=parsed, marked=set(marked), chunk=c, quote=q,
                image=Path(d.filename).suffix.lower() in IMAGE_TYPES, readable=service.readable(d),
                versions=service.versions(db, d), current=service.current_version(db, d), same=request.query_params.get("same"),
                verr=request.query_params.get("verr"))


@app.get("/docs/{did}/delete", response_class=HTMLResponse)
def doc_delete_confirm(did: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """지우기 전에 함께 지워질 것을 모두 보여 주고 방식(휴지통 / 즉시 영구 삭제)을 고르게 한다"""
    d = db.get(Document, did) or _404()
    return page(request, "delete_doc.html", doc=d, plan=purge.doc_plan(db, d), days=purge.TRASH_DAYS)


@app.post("/docs/{did}/delete")
def doc_delete(did: int, request: Request, mode: str = Form(""), confirm_name: str = Form(""), password: str = Form(""),
               user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    plan = purge.doc_plan(db, d)
    try:
        purge.check_confirm(plan, mode, d.filename, confirm_name)
        if mode == "purge" and not purge_allowed(db, user, password):
            raise purge.DeleteError("영구 삭제 비밀번호가 맞지 않습니다.")
    except purge.DeleteError as e:
        return page(request, "delete_doc.html", status_code=400, doc=d, plan=plan, days=purge.TRASH_DAYS,
                    error=str(e), mode=mode)
    folder = d.project or service.UNASSIGNED
    _, tr = purge.delete_document(db, d, who(request, user), mode)
    dest = f"/projects/{_quote(folder)}" if service.project_folder(db, folder) else "/docs"
    return RedirectResponse(f"{dest}?trashed={tr.id}" if tr else f"{dest}?purged=1", status_code=303)


# ── 휴지통 ──
@app.get("/trash", response_class=HTMLResponse)
def trash_list(request: Request, error: str = "", user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "trash.html", items=purge.trash_items(db), days=purge.TRASH_DAYS, now=datetime.now(),
                error=error)


@app.post("/trash/{tid}/restore")
def trash_restore(tid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    tr = db.get(Trash, tid)
    if tr is None:                           # 이미 복구했거나 기간이 지나 영구 삭제됨
        return RedirectResponse("/trash?error=gone", status_code=303)
    try:
        label = purge.restore(db, tr, who(request, user))
    except purge.DeleteError as e:
        db.rollback()
        return page(request, "trash.html", status_code=409, items=purge.trash_items(db), days=purge.TRASH_DAYS,
                    now=datetime.now(), error=str(e))
    return RedirectResponse(f"/trash?restored={_quote(label)}", status_code=303)


@app.post("/trash/{tid}/purge")
def trash_purge(tid: int, request: Request, password: str = Form(""), user: str = Depends(current_user),
                db: Session = Depends(get_db)):
    tr = db.get(Trash, tid)
    if tr is not None and not purge_allowed(db, user, password):
        return page(request, "trash.html", status_code=403, items=purge.trash_items(db), days=purge.TRASH_DAYS,
                    now=datetime.now(), error="영구 삭제 비밀번호가 맞지 않습니다.")
    if tr is not None:
        purge.purge_now(db, tr, who(request, user))
    return RedirectResponse("/trash?purged=1", status_code=303)


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


@app.get("/docs/{did}/raw")
def doc_raw(did: int, inline: int = 0, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = db.get(Document, did) or _404()
    kind = IMAGE_TYPES.get(Path(d.filename).suffix.lower())
    if inline and kind:                  # 이미지 미리보기 (SVG·HTML 은 받지 않으므로 화면에 바로 띄워도 스크립트가 돌지 않음)
        return Response(d.content, media_type=kind, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=300"})
    return Response(d.content, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(d.filename)}"},
                    media_type="application/octet-stream")


# ── 업무 보드 ──
@app.get("/board", response_class=HTMLResponse)
def board(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    tasks = db.scalars(select(TaskRow).order_by(TaskRow.due)).all()
    pending = collab.pending_proposals(db)
    return page(request, "board.html", tasks=tasks, pending=pending, today=service.today())


def _local(path: str, default: str) -> str:
    """돌아갈 주소는 이 사이트 안의 경로만 (외부 주소로 보내는 리다이렉트 방지)"""
    return path if path.startswith("/") and not path.startswith("//") else default


@app.post("/tasks/{tid}/status")
def task_status(request: Request, tid: int, status: str = Form(...), next: str = Form("/board"),
                user: str = Depends(current_user), db: Session = Depends(get_db)):
    t = db.get(TaskRow, tid) or _404()
    if status not in collab.STATUS_KO:
        raise HTTPException(400)
    collab.set_status(db, t, status, who(request, user))
    return RedirectResponse(_local(next, "/board"), status_code=303)


# ── 업무 만들기·고치기, 체크리스트, 메모 ──
def _task_form(title, department, project, due, assignee) -> dict:
    return {"title": title, "department": department, "project": project, "due": due, "assignee": assignee}


@app.post("/tasks")
def task_create(request: Request, title: str = Form(""), department: str = Form(""), project: str = Form(""),
                due: str = Form(""), assignee: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    t = collab.create_task(db, _task_form(title, department, project, due, assignee), who(request, user))
    return RedirectResponse(f"/tasks/{t.id}", status_code=303)


@app.post("/tasks/{tid}/edit")
def task_edit(request: Request, tid: int, title: str = Form(""), department: str = Form(""), project: str = Form(""),
              due: str = Form(""), assignee: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    t = db.get(TaskRow, tid) or _404()
    collab.edit_task(db, t, _task_form(title, department, project, due, assignee), who(request, user))
    return RedirectResponse(f"/tasks/{tid}", status_code=303)


@app.post("/tasks/{tid}/delete")
def task_delete(request: Request, tid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    t = db.get(TaskRow, tid) or _404()
    dept = t.department
    _, tr = purge.delete_task(db, t, who(request, user), "trash")
    return RedirectResponse(f"/depts/{_quote(dept)}?trashed={tr.id}", status_code=303)


@app.post("/tasks/{tid}/checklist")
def check_add(request: Request, tid: int, text: str = Form(""), run_id: int = Form(0), item: int = Form(-1),
              user: str = Depends(current_user), db: Session = Depends(get_db)):
    """직접 적은 할 일, 또는 에이전트 추천 항목(run_id + item)을 근거와 함께 체크리스트로"""
    t = db.get(TaskRow, tid) or _404()
    if run_id:
        run = db.get(AgentRun, run_id) or _404()
        collab.add_check_from_run(db, t, run, item, who(request, user))
    else:
        collab.add_check(db, t, text, who(request, user))
    return RedirectResponse(f"/tasks/{tid}#checklist", status_code=303)


def _check(db: Session, cid: int):
    c = db.get(ChecklistItem, cid) or _404()
    return c, db.get(TaskRow, c.task_id) or _404()


@app.post("/checklist/{cid}/toggle")
def check_toggle(request: Request, cid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    c, t = _check(db, cid)
    collab.toggle_check(db, c, t, who(request, user))
    return RedirectResponse(f"/tasks/{t.id}#checklist", status_code=303)


@app.post("/checklist/{cid}/delete")
def check_delete(request: Request, cid: int, user: str = Depends(current_user), db: Session = Depends(get_db)):
    c, t = _check(db, cid)
    collab.delete_check(db, c, t, who(request, user))
    return RedirectResponse(f"/tasks/{t.id}#checklist", status_code=303)


@app.post("/tasks/{tid}/comment")
def task_comment(request: Request, tid: int, text: str = Form(""), user: str = Depends(current_user), db: Session = Depends(get_db)):
    t = db.get(TaskRow, tid) or _404()
    a = collab.comment(db, t, text, who(request, user))
    return RedirectResponse(f"/tasks/{tid}#a{a.id}", status_code=303)


# ── 달력 ──
@app.get("/calendar", response_class=HTMLResponse)
def calendar_view(request: Request, m: str = "", dept: str = "", user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "calendar.html", c=service.calendar_data(db, m or None, dept or None))


# ── 국서별 업무 공간 ──
@app.get("/depts", response_class=HTMLResponse)
def depts(request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    return page(request, "depts.html", depts=service.dept_overview(db), today=service.today(),
                status={s["name"]: s for s in collab.dept_status(db, service.today())})


@app.get("/depts/{name}", response_class=HTMLResponse)
def dept(name: str, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    if name not in collab.TEAMS:
        _404()
    st = next((x for x in collab.dept_status(db, service.today()) if x["name"] == name), None)
    return page(request, "dept.html", d=service.dept_data(db, name), depts=[x["name"] for x in service.dept_overview(db)],
                status=st, feed=collab.feed(db, name, limit=10))


@app.get("/tasks/{tid}", response_class=HTMLResponse)
def task_view(tid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    d = service.task_data(db, tid) or _404()
    ev = [d["source"]] if d["source"] else []
    for x in d["thread"]:
        if x["run"]:
            ev += ([e for it in x["run"].final.get("items", []) for e in it["evidence"]] + x["run"].final.get("related", [])
                   + x["run"].final.get("evidence", []))
    ev += [c.evidence for c in d["checklist"] if c.evidence]
    links = _doc_links(db, {"items": [{"evidence": ev}]})
    return page(request, "task.html", d=d, links=links, changes=collab.task_changes(db, tid),
                TRACKED=collab.TRACKED, VIA_KO=collab.VIA_KO)


@app.post("/tasks/{tid}/changes/{cid}/revert")
def task_change_revert(tid: int, cid: int, request: Request, user: str = Depends(current_user), db: Session = Depends(get_db)):
    """변경 이력의 '전 값'으로 되돌린다 (되돌린 것도 이력에 남음)"""
    t = db.get(TaskRow, tid) or _404()
    c = db.get(TaskChange, cid) or _404()
    collab.revert_change(db, t, c, who(request, user))
    return RedirectResponse(f"/tasks/{tid}#history", status_code=303)


@app.post("/tasks/{tid}/help")
def task_help(request: Request, tid: int, text: str = Form(""), mode: str = Form(""), ref: str = Form(""),
              user: str = Depends(current_user), db: Session = Depends(get_db)):
    """업무 안에서 에이전트 부르기: 요청 문구가 없으면 '이 업무에 필요한 근거·주의점·참고 자료'.
    mode=make 면 '만들어 줘' — 에이전트가 근거를 읽고 이 업무의 결과물 초안(공지문·카드뉴스 문구·설문 문항 등)을 쓴다.
    에이전트는 이 업무의 진행 상황(체크리스트·최근 메모)도 관찰로 받는다. 답은 업무 스레드에 붙는다"""
    t = db.get(TaskRow, tid) or _404()
    text = text.strip()
    me = who(request, user)
    make = mode == "make" or wants_draft(text)
    rd = db.get(Deliverable, int(ref)) if make and ref.isdigit() else None   # '참고할 작업물' — 구성·말투·값을 참고해 새로 만든다
    if text or make:
        collab.log(db, me, "comment", f"@에이전트 {'만들어 줘: ' if make else ''}{text or t.title}"
                   + (f" (참고: {rd.title})" if rd else ""), t.department, t.id)
    trig = {"type": "task", "task_id": f"T{t.id}", "text": text, "title": t.title, "department": t.department,
            "context": collab.agent_context(db, t)}
    if make:
        trig["mode"] = "make"
        if rd:
            trig["reference"] = deliv.reference(rd)
    run = service.run_and_save(db, trig, user)
    a = collab.log(db, "에이전트", "agent", _result_ko(run), t.department, t.id, run.id)
    db.commit()
    return RedirectResponse(f"/tasks/{tid}#a{a.id}", status_code=303)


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
            "steps": [{"step": s.step, "observation": s.observation, "action": s.action, "args": s.args, "reason": s.reason, "result": s.result,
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
