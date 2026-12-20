"""웹 API 테스트: 로그인 → 업로드 → 에이전트 실행 기록 → 근거 카드 → 원문 → 피드백 → 제안 승인. 임시 SQLite DB 사용."""
from sqlalchemy import select
import io
import os
import re

import pytest
from fastapi.testclient import TestClient

ROOT_FILES = __import__("pathlib").Path(__file__).resolve().parents[2] / "data" / "demo" / "files"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # 기본은 임시 SQLite. KGB_TEST_DATABASE_URL 을 주면 그 DB(예: 배포와 같은 PostgreSQL)를 비우고 같은 테스트를 돌린다
    pg = os.environ.get("KGB_TEST_DATABASE_URL")
    monkeypatch.setenv("DATABASE_URL", pg or f"sqlite:///{tmp_path / 'kgb.sqlite3'}")
    if pg:
        from kgb.web.db import Base, init_db
        Base.metadata.drop_all(init_db(pg))
    monkeypatch.setenv("KGB_TODAY", "2026-11-18")
    monkeypatch.setenv("KGB_POLICY", "rule")
    monkeypatch.setenv("KGB_ADMIN_PASSWORD", "pw-for-tests")
    from kgb.web import seed
    from kgb.web.app import app

    seed.main(["--user", "tester", "--demo"])
    with TestClient(app) as c:
        yield c


def login(c, pw="pw-for-tests"):
    return c.post("/login", data={"username": "tester", "password": pw}, follow_redirects=False)


def test_login_required_and_wrong_password(client):
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/api/home").status_code == 401
    assert login(client, "wrong").headers["location"] == "/login?error=1"
    assert client.get("/api/home").status_code == 401
    assert login(client).headers["location"] == "/"
    assert client.get("/api/home").status_code == 200


def upload(c, name):
    r = c.post("/upload", files={"file": (name, (ROOT_FILES / name).read_bytes())}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return c.get(r.headers["location"])


def test_upload_runs_agent_and_evidence_opens_source(client):
    login(client)
    page = upload(client, "제14차_정기회의록_20261117.docx")
    assert "에이전트 작업 기록" in page.text
    run_id = int(re.search(r"/runs/(\d+)", str(page.url)).group(1))
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["final"]["type"] == "recommend"
    assert 2 <= len(run["steps"]) <= 6
    assert all(s["reason"] for s in run["steps"])            # 단계마다 선택 이유
    # AC1: 모든 추천 항목에 근거가 있고, 인용문이 원문에 그대로 있다
    items = run["final"]["items"]
    assert items and all(it["evidence"] for it in items)
    links = re.findall(r'data-testid="evidence-link"[^>]*href="([^"]+)"|href="([^"]+)"[^>]*data-testid="evidence-link"', page.text)
    hrefs = [a or b for a, b in links]
    assert hrefs
    for href in hrefs:
        doc = client.get(href.replace("&amp;", "&"))
        assert doc.status_code == 200
        assert 'data-testid="highlight"' in doc.text
    # 피드백
    assert client.post("/feedback", data={"run_id": run_id, "item_index": 0, "kind": "up"}).json()["ok"]


def test_proposal_needs_approval(client):
    from sqlalchemy import select
    from kgb.web.db import SessionLocal, TaskRow

    def titles():
        with SessionLocal() as db:
            return set(db.scalars(select(TaskRow.title)))

    login(client)
    before = titles()
    page = upload(client, "제14차_정기회의록_20261117.docx")
    pids = re.findall(r"/proposals/(\d+)/approve", page.text)
    assert len(pids) >= 2
    assert titles() == before                                # 제안만으로는 보드가 바뀌지 않는다
    client.post(f"/proposals/{pids[0]}/approve")
    client.post(f"/proposals/{pids[1]}/reject")
    added = titles() - before
    assert len(added) == 1                                   # 승인한 것만 추가, 거절한 것은 빠짐


def test_question_abstains_without_evidence(client):
    login(client)
    r = client.post("/ask", data={"text": "축제 무대 공연 라인업은 누구야?", "project": "가을축제"})
    assert "답하지 않음" in r.text
    assert 'data-testid="recommendation"' not in r.text


def test_hwp_rejected_with_guidance(client):
    login(client)
    r = client.post("/upload", files={"file": ("a.hwp", b"x")})
    assert "HWPX" in r.text


def test_api_home_shows_week_and_runs(client):
    login(client)
    upload(client, "제14차_정기회의록_20261117.docx")
    home = client.get("/api/home").json()
    assert home["recent"] and home["projects"]


def _last_run():
    from sqlalchemy import func, select
    from kgb.web.db import AgentRun, SessionLocal
    with SessionLocal() as db:
        return db.scalar(select(func.max(AgentRun.id)))


def _task_id(title):
    from sqlalchemy import select
    from kgb.web.db import SessionLocal, TaskRow
    with SessionLocal() as db:
        return db.scalar(select(TaskRow.id).where(TaskRow.title == title))


def test_department_workspace_groups_tasks_by_project_and_stage(client):
    login(client)
    page = client.get("/depts")
    assert all(f'data-testid="dept-{d}"' in page.text for d in ("기획국", "재정국", "사무국", "홍보국", "집행국"))
    g = client.get("/api/depts/재정국").json()["groups"]
    assert [t["title"] for t in g["가을축제"]["정산"]] == ["정산 완료 및 결과보고서 제출"]
    g = client.get("/api/depts/집행국").json()["groups"]["가을축제"]
    assert any(t["state"] == "overdue" for t in g["준비"])              # 전기 사용량 확인(11/10) 기한 지남


def test_task_page_shows_source_and_help_runs_agent_on_that_task(client):
    login(client)
    tid = _task_id("푸드트럭·부스 배치도 확정")
    page = client.get(f"/tasks/{tid}")
    assert 'data-testid="task-source"' in page.text and "11. 17 | 푸드트럭·부스 배치도 확정" in page.text
    r = client.post(f"/tasks/{tid}/help", data={"text": ""}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/tasks/{tid}#a")          # 답은 업무 스레드로 돌아옴
    run = client.get(f"/api/runs/{_last_run()}").json()
    assert run["trigger"]["type"] == "task" and run["final"]["type"] == "recommend"
    assert "update_task_board" in [s["action"] for s in run["steps"]]   # 행사 뒤 기한 → 기한 조정 제안
    page = client.get(f"/tasks/{tid}").text
    assert "업무 전체 도움 요청" in page and 'data-testid="agent-reply"' in page
    client.post(f"/tasks/{tid}/help", data={"text": "무대 공연 라인업은 누구야?"})
    assert client.get(f"/api/runs/{_last_run()}").json()["final"]["type"] == "abstain"


def test_status_change_redirect_stays_on_site(client):
    login(client)
    tid = _task_id("음향 리허설")
    r = client.post(f"/tasks/{tid}/status", data={"status": "doing", "next": "https://evil.example/x"}, follow_redirects=False)
    assert r.headers["location"] == "/board"
    r = client.post(f"/tasks/{tid}/status", data={"status": "done", "next": f"/tasks/{tid}"}, follow_redirects=False)
    assert r.headers["location"] == f"/tasks/{tid}"


def _cell(html, day):
    m = re.search(rf'data-date="{day}">(.*?)</td>', html, re.S)
    return m.group(1) if m else ""


def test_calendar_shows_board_tasks_proposals_and_dates_read_from_documents(client):
    login(client)
    page = client.get("/calendar?m=2026-11").text
    assert "배치도 확정" in _cell(page, "2026-11-24") and "k-task" in _cell(page, "2026-11-24")
    assert "overdue" in _cell(page, "2026-11-10")                       # 전기 사용량 확인 기한 지남
    ev = _cell(page, "2026-11-20")                                       # 행사일은 보드가 아니라 회의록·기획안에서 읽음
    assert "k-event" in ev and "가을축제" in ev and "/docs/" in ev and "#hl" in ev
    assert "k-settle" in _cell(client.get("/calendar?m=2026-12").text, "2026-12-04")   # 행사 + 14일 (세칙 제9조)
    # 에이전트가 기한 변경을 제안하면 '제안'(점선)으로, 승인하면 보드 업무로 옮겨 간다
    tid = _task_id("푸드트럭·부스 배치도 확정")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    client.post("/ask", data={"text": "이번 주에 뭐부터 해야 해?", "project": "가을축제"})   # 같은 기한 조정을 또 제안
    page = client.get("/calendar?m=2026-11").text
    assert _cell(page, "2026-11-18").count("k-proposal") == 1 and "제안 ×2" in _cell(page, "2026-11-18")
    assert "배치도 확정" in _cell(page, "2026-11-24")
    from sqlalchemy import select
    from kgb.web.db import Proposal, SessionLocal
    with SessionLocal() as db:
        pid = db.scalar(select(Proposal.id).where(Proposal.status == "pending"))
    client.post(f"/proposals/{pid}/approve")
    with SessionLocal() as db:                                          # 같은 제안은 함께 승인 → 남은 대기 없음
        assert db.scalar(select(Proposal.id).where(Proposal.status == "pending")) is None
    page = client.get("/calendar?m=2026-11").text
    assert "k-task" in _cell(page, "2026-11-18") and "k-proposal" not in _cell(page, "2026-11-18")
    assert "배치도 확정" not in _cell(page, "2026-11-24")


def test_calendar_department_filter_and_bad_month(client):
    login(client)
    page = client.get("/calendar?m=2026-11&dept=재정국").text
    assert "배치도 확정" not in page and "가을축제" in _cell(page, "2026-11-20")   # 행사일은 국서와 상관없이 보임
    assert "2026년 11월" in client.get("/calendar?m=abc").text                    # 잘못된 달 → 오늘이 있는 달


def _contact(c, **kw):
    data = {"category": "외부·제휴업체", "name": "", "role": "", "phone": "", "email": "", "memo": ""} | kw
    return c.post("/contacts", data=data, follow_redirects=False)


def test_contacts_are_entered_by_users_and_phone_is_masked(client):
    login(client)
    assert 'data-testid="contact-row"' not in client.get("/").text          # 미리 넣는 연락처 없음
    assert _contact(client, name="가상음향 담당", role="무대 음향 대행", phone="010-1234-5678").headers["location"] == "/#contacts"
    home = client.get("/").text
    assert home.count('data-testid="contact-row"') == 1
    assert "010-****-5678" in home and 'data-phone="010-1234-5678"' in home
    r = _contact(client, name="형식 오류", email="not-an-email")
    assert r.headers["location"].startswith("/?cerr=")
    assert "이메일 형식" in client.get(r.headers["location"]).text
    assert "아무 문장" not in client.get("/?cerr=아무 문장").text           # 주소로 임의 문장을 띄울 수 없음
    assert _contact(client, category="없는 구분", name="x").headers["location"].startswith("/?cerr=")
    assert client.get("/").text.count('data-testid="contact-row"') == 1
    from sqlalchemy import select
    from kgb.web.db import Contact, SessionLocal
    with SessionLocal() as db:
        cid = db.scalar(select(Contact.id))
    client.post(f"/contacts/{cid}", data={"category": "학교", "name": "가상음향 담당", "role": "학생지원팀", "phone": "", "email": "", "memo": ""})
    with SessionLocal() as db:
        c = db.get(Contact, cid)
        assert (c.category, c.role, c.updated_by) == ("학교", "학생지원팀", "tester")
    client.post(f"/contacts/{cid}/delete")
    assert 'data-testid="contact-row"' not in client.get("/").text


def test_contacts_never_reach_the_agent_and_survive_demo_reset(client):
    login(client)
    _contact(client, category="학생회 내부", name="가상학생연락처", phone="010-9876-5432", email="fake@example.com")
    from kgb.web import seed, service
    from kgb.web.db import SessionLocal
    with SessionLocal() as db:
        ws = service.build_workspace(db)
        assert not any("9876" in c.text or "가상학생연락처" in c.text for c in ws.chunks)
    r = client.post("/ask", data={"text": "이번 주에 뭐부터 해야 해?", "project": "가을축제"}, follow_redirects=False)
    run = client.get(r.headers["location"].replace("/runs/", "/api/runs/")).text
    assert "9876" not in run and "가상학생연락처" not in run
    seed.main(["--user", "tester", "--demo", "--reset"])               # 데모 초기화는 사용자가 넣은 연락처를 지우지 않음
    assert "가상학생연락처" in client.get("/").text


def _db():
    from kgb.web.db import SessionLocal
    return SessionLocal()


def test_people_create_tasks_and_every_change_is_shared_as_news(client):
    login(client)
    client.post("/me", data={"name": "가상국원", "dept": "홍보국"})
    home = client.get("/").text
    todo = home.split('data-testid="home-calendar"')[0] + home.split('data-testid="week-tasks"')[1].split('data-testid="dept-status"')[0]
    assert "가상국원 · 홍보국" in home and "축제 포스터" not in todo     # 할 일 목록엔 끝나지 않은 일만 → 홍보국은 모두 완료
    assert 'k-task done' in home and "축제 포스터" in home              # 달력에는 끝난 일도 그 날짜에 흐리게 남는다
    assert "음향 리허설" in client.get("/?scope=all").text
    r = client.post("/tasks", data={"title": "간식 나눔 카드뉴스 초안", "department": "홍보국", "project": "간식나눔",
                                    "due": "2026-11-20", "assignee": "가상국원"}, follow_redirects=False)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    home = client.get("/").text
    assert "간식 나눔 카드뉴스 초안" in home and "D-2" in home              # 이번 주 묶음
    assert client.post("/tasks", data={"title": "", "department": "홍보국"}).status_code == 400   # 오류 화면
    client.post(f"/tasks/{tid}/edit", data={"title": "간식 나눔 카드뉴스 초안", "department": "홍보국", "project": "간식나눔",
                                           "due": "2026-11-21", "assignee": "가상국원"})
    client.post(f"/tasks/{tid}/comment", data={"text": "시안 2개 중 고르는 중"})
    feed = client.get("/depts/홍보국").text
    for news in ("업무를 만듦", "기한 2026-11-20 → 2026-11-21", "시안 2개 중 고르는 중", "가상국원(홍보국)"):
        assert news in feed, news
    assert "가상국원(홍보국)" in client.get("/").text                       # 다른 국서도 같은 소식을 봄


def test_checklist_drives_progress_and_completion(client):
    login(client)
    tid = _task_id("음향 리허설")
    for text in ("마이크 4개 점검", "리허설 시간표 공유"):
        client.post(f"/tasks/{tid}/checklist", data={"text": text})
    from sqlalchemy import select
    from kgb.web.db import ChecklistItem, TaskRow
    with _db() as db:
        ids = list(db.scalars(select(ChecklistItem.id).where(ChecklistItem.task_id == tid)))
    client.post(f"/checklist/{ids[0]}/toggle")
    page = client.get(f"/tasks/{tid}").text
    assert "체크리스트 1/2" in page and "50%" in page
    with _db() as db:
        assert db.get(TaskRow, tid).status == "doing"                    # 하나 체크하면 진행 중
    client.post(f"/checklist/{ids[1]}/toggle")
    with _db() as db:
        assert db.get(TaskRow, tid).status == "done"                     # 모두 체크하면 완료
    assert "체크리스트 모두 끝남" in client.get(f"/tasks/{tid}").text


def test_agent_sees_task_progress_and_its_items_become_checklist_with_evidence(client):
    login(client)
    client.post("/me", data={"name": "가상재정", "dept": "재정국"})
    tid = _task_id("정산 완료 및 결과보고서 제출")
    client.post(f"/tasks/{tid}/checklist", data={"text": "영수증 모으기"})
    client.post(f"/tasks/{tid}/comment", data={"text": "꿀잠키트 영수증 2장 아직 없음"})
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    run = client.get(f"/api/runs/{_last_run()}").json()
    assert run["trigger"]["context"]["checklist"] == [{"text": "영수증 모으기", "done": False}]
    obs = run["steps"][0]["observation"] if "observation" in run["steps"][0] else ""
    from kgb.web.db import AgentStep
    from sqlalchemy import select
    with _db() as db:
        obs = db.scalar(select(AgentStep.observation).where(AgentStep.run_id == run["id"], AgentStep.step == 1))
    assert "남은 것: 영수증 모으기" in obs and "꿀잠키트 영수증 2장 아직 없음" in obs
    assert run["final"]["type"] == "recommend"
    client.post(f"/tasks/{tid}/checklist", data={"run_id": run["id"], "item": 0})
    from kgb.web.db import ChecklistItem
    with _db() as db:
        c = db.scalar(select(ChecklistItem).where(ChecklistItem.run_id == run["id"]))
        assert c.text == run["final"]["items"][0]["text"] and c.evidence["quote"]   # 근거(원문 인용)도 함께
    page = client.get(f"/tasks/{tid}").text
    assert "체크리스트에 있음" in page and "에이전트 추천에서" in page


def test_proposal_decision_from_task_thread_returns_there_and_is_logged(client):
    login(client)
    tid = _task_id("푸드트럭·부스 배치도 확정")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    from sqlalchemy import select
    from kgb.web.db import Proposal, TaskRow
    with _db() as db:
        pid = db.scalar(select(Proposal.id).where(Proposal.status == "pending"))
    r = client.post(f"/proposals/{pid}/approve", data={"next": f"/tasks/{tid}#thread"}, follow_redirects=False)
    assert r.headers["location"] == f"/tasks/{tid}#thread"
    r = client.post(f"/proposals/{pid}/approve", data={"next": "https://evil.example"}, follow_redirects=False)
    assert not r.headers["location"].startswith("http")
    with _db() as db:
        assert db.get(TaskRow, tid).due == "2026-11-18"
    assert "에이전트 제안 승인" in client.get(f"/tasks/{tid}").text


def test_old_database_gets_new_columns(tmp_path):
    import sqlite3
    from kgb.web.db import TaskRow, init_db, SessionLocal
    p = tmp_path / "old.sqlite3"
    c = sqlite3.connect(p)
    c.execute("create table kgb2_tasks (id integer primary key, title varchar(255), department varchar(32), due varchar(10),"
              " status varchar(16), project varchar(64), source varchar(255))")
    c.execute("insert into kgb2_tasks values (1, 'a', '기획국', null, 'todo', null, null)")
    c.commit()
    c.close()
    init_db(f"sqlite:///{p}")
    with SessionLocal() as db:
        assert db.get(TaskRow, 1).assignee is None


def test_agent_does_not_repeat_items_already_done_in_checklist(client):
    login(client)
    tid = _task_id("정산 완료 및 결과보고서 제출")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    first = client.get(f"/api/runs/{_last_run()}").json()["final"]["items"]
    client.post(f"/tasks/{tid}/checklist", data={"run_id": _last_run(), "item": 0})
    from sqlalchemy import select
    from kgb.web.db import ChecklistItem
    with _db() as db:
        cid = db.scalar(select(ChecklistItem.id).where(ChecklistItem.task_id == tid))
    client.post(f"/checklist/{cid}/toggle")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    again = [it["text"] for it in client.get(f"/api/runs/{_last_run()}").json()["final"]["items"]]
    assert first[0]["text"] not in again and again


# ── 피드백 → 다음 실행 ──
def _fb(client, run_id, idx, kind):
    assert client.post("/feedback", data={"run_id": run_id, "item_index": idx, "kind": kind}).json()["ok"]


def test_feedback_is_read_by_the_agent_and_marked_items_are_not_repeated(client):
    login(client)
    tid = _task_id("정산 완료 및 결과보고서 제출")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    r1 = _last_run()
    first = client.get(f"/api/runs/{r1}").json()["final"]["items"]
    assert len(first) >= 2
    _fb(client, r1, 0, "irrelevant")
    _fb(client, r1, 1, "down")                      # 👎 하나로 근거 있는 항목을 숨기지 않는다
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    run = client.get(f"/api/runs/{_last_run()}").json()
    again = [it["text"] for it in run["final"]["items"]]
    assert first[0]["text"] not in again and first[1]["text"] in again
    assert run["final"]["dropped_by_feedback"] == 1
    assert "이전 피드백(이 맥락): 관련 없음 1 · 아님 1" in run["steps"][0]["observation"]
    assert "이전 피드백으로 뺀 항목 1개" in run["steps"][-1]["result"]
    page = client.get(f"/tasks/{tid}").text
    assert 'data-testid="dropped-note"' in page and 'class="chip on" data-kind="irrelevant"' in page


def test_irrelevant_stays_in_its_task_but_done_applies_everywhere():
    from kgb.agent.feedback import view
    item = {"text": "정산서 제출 기한: 12/04", "evidence": [{"chunk_id": "a.docx#3", "quote": "행사 후 14일 이내"}]}
    rec = {"text": item["text"], "evidence": [["a.docx#3", "행사 후 14일 이내"]], "context": "task:T3"}
    same, other = {"type": "task", "task_id": "T3"}, {"type": "task", "task_id": "T9"}
    assert view([{**rec, "kind": "irrelevant"}], same).keep([item]) == []
    assert view([{**rec, "kind": "irrelevant"}], other).keep([item]) == [item]
    assert view([{**rec, "kind": "done"}], other).keep([item]) == []
    reworded = {"text": "결과보고서·정산서는 12월 4일까지", "evidence": item["evidence"]}   # LLM 이 문장을 바꿔 써도 같은 근거면 같은 항목
    assert view([{**rec, "kind": "done"}], same).keep([reworded]) == []
    assert view([{**rec, "kind": "up"}], same).keep([item]) == [item]


def test_when_every_found_item_was_marked_the_agent_says_so_instead_of_repeating(client):
    login(client)
    tid = _task_id("정산 완료 및 결과보고서 제출")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    seen = set()
    for _ in range(4):                               # 다시 부를 때마다 새로 나온 항목을 모두 '이미 했음'으로
        run = client.get(f"/api/runs/{_last_run()}").json()
        if run["final"]["type"] != "recommend":
            break
        for i, it in enumerate(run["final"]["items"]):
            seen.add(it["text"])
            _fb(client, run["id"], i, "done")
        client.post(f"/tasks/{tid}/help", data={"text": ""})
    run = client.get(f"/api/runs/{_last_run()}").json()
    assert run["final"]["type"] == "abstain" and "새로 권할 것이 없습니다" in run["final"]["message"]
    assert run["steps"][-1]["status"] == "ok"        # 차단으로 끝난 것이 아니라 정책이 이유를 남기고 끝냄


def test_docs_page_is_the_document_list_and_missing_pages_explain_themselves(client):
    login(client)
    docs = client.get("/docs")
    assert "Swagger" not in docs.text and "자료" in docs.text                 # FastAPI 기본 API 문서가 '자료' 화면을 가로채던 문제
    assert client.get("/openapi.json").status_code == 404
    for url in ("/tasks/9999", "/runs/9999", "/depts/없는국", "/docs/9999"):
        r = client.get(url)
        assert r.status_code == 404 and 'data-testid="error"' in r.text, url
    assert client.get("/api/runs/9999").json() == {"error": "Not Found"}


def test_how_to_question_inside_a_task_is_answered_from_the_finance_rule(client):
    # 자체 사용 점검에서 찾은 잘못 차단: '처리'·'방법'(묻는 말)이 내용어로 세어져 세칙 근거가 있는데 막혔다
    login(client)
    tid = _task_id("정산 완료 및 결과보고서 제출")
    client.post(f"/tasks/{tid}/help", data={"text": "정산할 때 영수증은 어떻게 처리해야 해?"})
    final = client.get(f"/api/runs/{_last_run()}").json()["final"]
    assert final["type"] == "recommend"
    assert any("영수증" in e["quote"] and e["file"] == "재정운영세칙_발췌.docx" for it in final["items"] for e in it["evidence"])


def test_task_without_project_is_not_pulled_to_another_projects_event_day(client):
    login(client)
    client.post("/tasks", data={"title": "간식나눔 카드뉴스", "department": "홍보국", "project": "", "due": "2026-11-25"})
    client.post("/ask", data={"text": "축제 정산 마무리하려면 뭐가 남았어?", "project": "가을축제"})
    from sqlalchemy import select
    from kgb.web.db import Proposal
    with _db() as db:
        titles = [p.payload["title"] for p in db.scalars(select(Proposal))]
    assert "푸드트럭·부스 배치도 확정" in titles and "간식나눔 카드뉴스" not in titles


def test_same_proposal_from_repeated_questions_shows_once_and_one_decision_settles_all(client):
    login(client)
    for _ in range(3):
        client.post("/ask", data={"text": "축제 정산 마무리하려면 뭐가 남았어?", "project": "가을축제"})
    board = client.get("/board").text
    assert board.count("[집행국] 푸드트럭·부스 배치도 확정 · 2026-11-18") == 1 and "×3" in board
    from sqlalchemy import select
    from kgb.web.db import Proposal
    with _db() as db:
        pid = db.scalar(select(Proposal.id).where(Proposal.status == "pending"))
    client.post(f"/proposals/{pid}/approve", data={"next": "/board"})
    with _db() as db:
        assert db.scalar(select(Proposal.id).where(Proposal.status == "pending")) is None


# ── 실제 사용: 데모 자료 없이 시작 ──
@pytest.fixture()
def empty(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'kgb.sqlite3'}")
    monkeypatch.setenv("KGB_TODAY", "2026-11-18")
    monkeypatch.setenv("KGB_POLICY", "rule")
    monkeypatch.setenv("KGB_ADMIN_PASSWORD", "pw-for-tests")
    from kgb.web import seed
    from kgb.web.app import app

    seed.main(["--user", "tester"])            # 배포와 같은 시작: 계정만, 데모 자료·데모 사업 없음
    with TestClient(app) as c:
        yield c


def test_fresh_start_has_no_documents_or_projects_until_people_upload(empty):
    login(empty)
    from sqlalchemy import func, select
    from kgb.web.db import Document, Project, TaskRow
    with _db() as db:
        assert db.scalar(select(func.count(Document.id))) == 0
        assert db.scalar(select(func.count(Project.id))) == 0
        assert db.scalar(select(func.count(TaskRow.id))) == 0
    assert 'data-testid="docs-empty"' in empty.get("/docs").text
    run = upload(empty, "제14차_정기회의록_20261117.docx")       # 사용자가 올린 회의록 하나만으로
    assert "보드 추가 제안" in run.text
    with _db() as db:
        assert [d.filename for d in db.scalars(select(Document))] == ["제14차_정기회의록_20261117.docx"]
    final = empty.get(f"/api/runs/{_last_run()}").json()["final"]
    files = {e["file"] for it in final["items"] for e in it["evidence"]}
    assert files == {"제14차_정기회의록_20261117.docx"}               # 근거도 올린 회의록에서만


def test_creating_a_project_groups_matching_uploads_and_unlocks_project_tasks(empty):
    login(empty)
    upload(empty, "제14차_정기회의록_20261117.docx")
    r = empty.post("/projects", data={"key": "간식나눔", "name": "기말고사 간식 나눔 꿀잠 키트", "next": "/docs"},
                   follow_redirects=False)
    assert r.headers["location"] == "/docs?moved=1"
    assert 'data-testid="project-moved"' in empty.get(r.headers["location"]).text
    from sqlalchemy import select
    from kgb.web.db import Document
    with _db() as db:
        assert db.scalar(select(Document.project)) == "간식나눔"
    assert empty.post("/projects", data={"key": "간식나눔"}).status_code == 400      # 같은 이름 두 번 안 됨
    assert empty.post("/tasks", data={"title": "x", "department": "홍보국", "project": "없는사업"}).status_code == 400
    assert empty.post("/tasks", data={"title": "카드뉴스", "department": "홍보국", "project": "간식나눔"},
                      follow_redirects=False).status_code == 303


def test_reset_once_clears_demo_data_only_once_and_keeps_contacts(client):
    login(client)
    client.post("/contacts", data={"category": "학교", "name": "가상 행정실", "phone": "044-000-0000"})
    from sqlalchemy import func, select
    from kgb.web import seed
    from kgb.web.db import Contact, Document, Project
    seed.main(["--user", "tester", "--reset-once", "t1"])
    with _db() as db:
        assert db.scalar(select(func.count(Document.id))) == 0 and db.scalar(select(func.count(Project.id))) == 0
        assert db.scalar(select(func.count(Contact.id))) == 1
    upload(client, "제14차_정기회의록_20261117.docx")
    seed.main(["--user", "tester", "--reset-once", "t1"])          # 재시작: 같은 표시면 지우지 않음
    with _db() as db:
        assert db.scalar(select(func.count(Document.id))) == 1


def test_home_calendar_shows_work_on_its_due_date_and_months_move(client):
    """홈 첫 화면 = 이 달 달력. 기한이 있는 일은 그 날짜 칸에, 승인 전 제안은 점선(k-proposal), 지난 기한은 overdue"""
    login(client)
    client.post("/tasks", data={"title": "달력 확인용 업무", "department": "사무국", "project": "간식나눔", "due": "2026-11-27"})
    home = client.get("/?scope=all").text
    cal = home.split('data-testid="home-calendar"')[1].split("</section>")[0]
    cell = cal.split('data-date="2026-11-27"')[1].split("</td>")[0]
    assert "달력 확인용 업무" in cell and "dept-사무국" in cell
    assert "2026년 11월" in cal and "today" in cal.split('data-date="2026-11-18"')[0].rsplit("<td", 1)[1]   # 오늘 칸 표시
    nxt = client.get("/?m=2026-12&scope=all").text
    assert "2026년 12월" in nxt and "달력 확인용 업무" not in nxt.split('data-testid="home-calendar"')[1].split("</section>")[0]
    assert 'href="/?m=2026-11&amp;scope=all"' in nxt                       # 이전 달로 돌아가도 '모두 보기' 가 유지


def test_home_calendar_is_empty_until_minutes_bring_dates(empty):
    login(empty)
    home = empty.get("/").text
    assert 'data-testid="home-calendar"' in home and 'data-testid="hc-empty"' in home and 'data-testid="hc-item"' not in home


def test_uploading_minutes_in_another_layout_fills_the_calendar(empty):
    """빈 상태에서 데모와 다른 양식의 회의록 하나 → 할 일 4건이 승인 전 제안으로 달력에 → 승인하면 업무로"""
    from pathlib import Path
    login(empty)
    f = Path(__file__).parents[1] / "fixtures" / "minutes_variants" / "v3_글머리_회의록_20261210.txt"
    r = empty.post("/upload", files={"file": (f.name, f.read_bytes())}, follow_redirects=False)
    run = r.headers["location"]
    page = empty.get(run).text
    assert page.count("/approve") == 4 and "카드뉴스 제작" in page
    cal = empty.get("/?m=2026-12&scope=all").text.split('data-testid="home-calendar"')[1].split("</section>")[0]
    assert cal.count("k-proposal") >= 4 and "카드뉴스 제작" in cal.split('data-date="2026-12-16"')[1].split("</td>")[0]


def test_detects_budget_manual_promo_and_closing_reports_by_name():
    from kgb.ingest.chunk import detect_doc_type
    assert detect_doc_type("예산서_신입생OT.xlsx", []) == "budget"
    assert detect_doc_type("집행매뉴얼_축제_당일.docx", []) == "manual"
    assert detect_doc_type("홍보_카드뉴스_1차.png", []) == "promo"
    assert detect_doc_type("2학기_결산서.xlsx", []) == "settlement"
    assert detect_doc_type("기획안_축제_예산포함.pdf", []) == "plan"            # 기획안이 먼저
    assert detect_doc_type("재정운영세칙_예산편.docx", []) == "rule"            # 세칙이 예산보다 먼저


def test_project_folder_groups_documents_by_kind_and_keeps_posters(empty):
    """사업 폴더: 그 사업의 기획안·예산서·집행 매뉴얼·홍보자료가 종류별로. 포스터(PNG)는 보관만 하고 화면에서 바로 보인다"""
    login(empty)
    empty.post("/projects", data={"key": "신입생 OT", "name": "신입생 OT 새내기"})
    budget = "신입생 OT 예산서\n| 항목 | 금액 |\n|---|---|\n| 대관 | 300,000원 |\n".encode()
    r = empty.post("/upload", data={"project": "신입생 OT"}, files={"file": ("예산서_신입생OT.txt", budget)}, follow_redirects=False)
    assert r.headers["location"].startswith("/runs/")                         # 읽는 형식은 에이전트가 읽음
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    r = empty.post("/upload", data={"project": "신입생 OT"}, files={"file": ("포스터_신입생OT.png", png)}, follow_redirects=False)
    assert r.headers["location"].startswith("/projects/")                     # 이미지는 에이전트를 부르지 않고 폴더로
    page = empty.get("/projects/신입생 OT").text
    budget_sec = page.split('data-testid="folder-budget"')[1].split("</section>")[0]
    promo_sec = page.split('data-testid="folder-promo"')[1].split("</section>")[0]
    assert "예산서_신입생OT.txt" in budget_sec and "포스터_신입생OT.png" in promo_sec
    from kgb.web.db import Document
    with _db() as db:
        did = db.query(Document).filter_by(filename="포스터_신입생OT.png").one().id
    img = empty.get(f"/docs/{did}/raw?inline=1")
    assert img.headers["content-type"] == "image/png" and img.headers["x-content-type-options"] == "nosniff"
    assert 'data-testid="stored-file"' in empty.get(f"/docs/{did}").text
    assert "신입생 OT" in empty.get("/docs").text.split('data-testid="project-folders"')[1].split("</section>")[0]
    assert empty.get("/projects/없는사업").status_code == 404


def test_fixing_a_document_kind_changes_how_the_agent_reads_it(empty):
    """자동 분류가 '기타'여도 사람이 '기획안'으로 고치면 에이전트도 기획안으로 읽는다"""
    login(empty)
    text = "신입생 OT 계획\n1. 개요\n- 2027년 2월 신입생 OT\n".encode()
    empty.post("/upload", files={"file": ("OT_계획_초안.txt", text)})
    from kgb.web import service
    from kgb.web.db import Document
    with _db() as db:
        d = db.query(Document).filter_by(filename="OT_계획_초안.txt").one()
        assert d.doc_type == "other"
        did = d.id
    assert empty.post(f"/docs/{did}/type", data={"doc_type": "plan"}, follow_redirects=False).status_code == 303
    assert empty.post(f"/docs/{did}/type", data={"doc_type": "nonsense"}).status_code == 400
    with _db() as db:
        ws = service.build_workspace(db)
        assert ws.files["OT_계획_초안.txt"].doc_type == "plan"


# ── 삭제·휴지통 ──────────────────────────────────────────────────────────────
def _db():
    from kgb.web.db import SessionLocal
    return SessionLocal()


def _doc_id(name):
    from sqlalchemy import select
    from kgb.web.db import Document
    with _db() as db:
        return db.scalar(select(Document.id).where(Document.filename == name))


def _state():
    """본 표 전체의 (표 → id 집합) — 지웠다가 복구하면 그대로 돌아와야 한다"""
    from sqlalchemy import select
    from kgb.web.db import Activity, AgentRun, AgentStep, ChecklistItem, Document, Feedback, Proposal, TaskRow
    with _db() as db:
        return {m.__tablename__: {x.id for x in db.scalars(select(m))}
                for m in (Document, TaskRow, AgentRun, AgentStep, Proposal, Feedback, ChecklistItem, Activity)}


MINUTES = "제14차_정기회의록_20261117.docx"


def _minutes_with_work(client):
    """회의록 업로드 → 제안 2건 승인 → 체크리스트·메모, 다른 업무에 '이 자료 근거' 체크리스트"""
    from sqlalchemy import select
    from kgb.web.db import ChecklistItem, TaskRow
    with _db() as db:
        before = {t.id for t in db.scalars(select(TaskRow))}
    page = upload(client, MINUTES)
    run_id = int(re.search(r"/runs/(\d+)", str(page.url)).group(1))
    for pid in re.findall(r"/proposals/(\d+)/approve", page.text)[:2]:
        client.post(f"/proposals/{pid}/approve")
    with _db() as db:
        made = [t for t in db.scalars(select(TaskRow)) if t.id not in before]
        other = db.scalar(select(TaskRow).where(TaskRow.title == "음향 리허설"))
        db.add(ChecklistItem(task_id=other.id, text="회의록 근거 항목", evidence={"file": MINUTES, "chunk_id": f"{MINUTES}#7"}))
        db.commit()
        made_ids, titles, other_id = [t.id for t in made], [t.title for t in made], other.id
    client.post(f"/tasks/{made_ids[0]}/checklist", data={"text": "견적 3곳 받기"})
    client.post(f"/tasks/{made_ids[0]}/comment", data={"text": "내일까지 할게요"})
    client.post(f"/tasks/{other_id}/checklist", data={"text": "직접 적은 항목"})
    client.post(f"/docs/{_doc_id(MINUTES)}/type", data={"doc_type": "minutes"})   # 실행과 무관한 기록도 하나
    return run_id, made_ids, titles, other_id, before


def test_trash_removes_everything_from_the_minutes_and_restore_brings_it_back(client):
    from sqlalchemy import select
    from kgb.web.db import Activity, ChecklistItem, Document, TaskRow, Trash
    login(client)
    run_id, made_ids, titles, other_id, before = _minutes_with_work(client)
    did = _doc_id(MINUTES)
    with _db() as db:
        content = db.get(Document, did).content
    full = _state()

    plan = client.get(f"/docs/{did}/delete").text
    assert "업무 2건" in plan and all(t in plan for t in titles) and "승인 대기 제안 2건" in plan
    r = client.post(f"/docs/{did}/delete", data={"mode": "trash"}, follow_redirects=False)
    assert r.status_code == 303 and "trashed=" in r.headers["location"]
    page = client.get(r.headers["location"]).text
    assert 'data-testid="trashed-notice"' in page and 'data-testid="undo"' in page
    with _db() as db:
        assert db.scalar(select(Document).where(Document.filename == MINUTES)) is None
        assert {t.id for t in db.scalars(select(TaskRow))} == before                 # 원래 업무는 그대로
        items = {c.text: c.evidence for c in db.scalars(select(ChecklistItem).where(ChecklistItem.task_id == other_id))}
        assert set(items) == {"회의록 근거 항목", "직접 적은 항목"}                 # 다른 업무의 항목은 남고
        assert items["회의록 근거 항목"]["file"] == "[삭제된 자료]" and MINUTES not in str(items)   # 근거만 가림
        logs = [a.text for a in db.scalars(select(Activity)) if MINUTES in a.text]
        assert len(logs) == 1 and logs[0].startswith("자료를 휴지통으로 옮김")
        assert db.scalar(select(Trash)).label == MINUTES
    assert client.get(f"/api/runs/{run_id}").status_code == 404
    assert all(t not in client.get("/").text for t in titles)
    assert MINUTES in client.get("/trash").text

    tid = int(re.search(r"trashed=(\d+)", r.headers["location"]).group(1))
    r = client.post(f"/trash/{tid}/restore", follow_redirects=False)
    assert r.status_code == 303 and "restored=" in r.headers["location"]
    after = _state()
    for table, ids in full.items():                     # 기록 표는 '휴지통으로 옮김·복구함' 두 줄만 늘어남
        assert ids <= after[table], table
        assert len(after[table] - ids) == (2 if table == "kgb2_activity" else 0), table
    with _db() as db:
        assert db.get(Document, did).content == content and db.scalar(select(Trash)) is None
        ev = db.scalar(select(ChecklistItem).where(ChecklistItem.text == "회의록 근거 항목")).evidence
        assert ev == {"file": MINUTES, "chunk_id": f"{MINUTES}#7"}                       # 가린 근거도 원래대로
    assert client.get(f"/api/runs/{run_id}").status_code == 200
    assert client.get(f"/docs/{did}").status_code == 200


def test_personal_data_delete_is_immediate_needs_the_name_and_keeps_no_copy(client):
    from sqlalchemy import select
    from kgb.web.db import Activity, Document, Trash
    login(client)
    _minutes_with_work(client)
    did = _doc_id(MINUTES)
    r = client.post(f"/docs/{did}/delete", data={"mode": "purge"})
    assert r.status_code == 400 and 'data-testid="delete-error"' in r.text
    r = client.post(f"/docs/{did}/delete", data={"mode": "purge", "confirm_name": "다른이름.docx"})
    assert r.status_code == 400 and _doc_id(MINUTES) == did
    r = client.post(f"/docs/{did}/delete", data={"mode": "purge", "confirm_name": MINUTES, "password": "pw-for-tests"}, follow_redirects=False)
    assert r.status_code == 303 and "purged=1" in r.headers["location"]
    with _db() as db:
        assert db.get(Document, did) is None and db.scalar(select(Trash)) is None
        assert not [a for a in db.scalars(select(Activity)) if MINUTES in a.text]      # 기록에도 파일 이름 없음
        assert any(a.text.startswith("개인정보가 든 자료 1개를 즉시 영구 삭제함") for a in db.scalars(select(Activity)))


def test_large_deletes_need_the_name_even_for_the_trash(client):
    from kgb.web import purge
    login(client)
    _minutes_with_work(client)                         # 업무 2 + 체크리스트 2 = 4 → 아직 작음
    did = _doc_id(MINUTES)
    page = client.get(f"/docs/{did}/delete").text
    assert 'del-form large' not in page
    pid = re.findall(r"/proposals/(\d+)/approve", client.get("/").text)[0]
    client.post(f"/proposals/{pid}/approve")            # 업무 3건 → 큼
    assert 'del-form large' in client.get(f"/docs/{did}/delete").text
    assert client.post(f"/docs/{did}/delete", data={"mode": "trash"}).status_code == 400
    assert client.post(f"/docs/{did}/delete", data={"mode": "trash", "confirm_name": MINUTES}, follow_redirects=False).status_code == 303
    small = purge.Plan(tasks=[object()])
    assert not small.large                              # 작은 삭제는 이름 없이 휴지통으로
    purge.check_confirm(small, "trash", "x", "")


def test_trash_expires_and_restore_refuses_a_name_clash(client):
    from datetime import datetime, timedelta
    from sqlalchemy import select
    from kgb.web.db import Trash
    login(client)
    upload(client, MINUTES)
    did = _doc_id(MINUTES)
    client.post(f"/docs/{did}/delete", data={"mode": "trash", "confirm_name": MINUTES})
    upload(client, MINUTES)                             # 같은 이름으로 다시 올림
    with _db() as db:
        tid = db.scalar(select(Trash.id))
    r = client.post(f"/trash/{tid}/restore")
    assert r.status_code == 409 and "같은 이름의 자료" in r.text
    with _db() as db:
        db.get(Trash, tid).purge_after = datetime.now() - timedelta(minutes=1)
        db.commit()
    assert 'data-testid="trash-empty"' in client.get("/trash").text   # 기간 지난 항목은 자동 영구 삭제
    with _db() as db:
        assert db.get(Trash, tid) is None
    r = client.post(f"/trash/{tid}/restore", follow_redirects=False)
    assert r.headers["location"] == "/trash?error=gone"


def test_deleting_the_plan_puts_back_due_dates_it_moved_and_restore_reapplies_them(client):
    from sqlalchemy import select
    from kgb.web.db import Proposal, TaskRow, Trash
    login(client)
    tid = _task_id("푸드트럭·부스 배치도 확정")
    with _db() as db:
        old_due = db.get(TaskRow, tid).due
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    with _db() as db:
        p = next(p for p in db.scalars(select(Proposal).where(Proposal.status == "pending"))
                 if p.payload["op"] == "update" and p.payload["task_id"] == f"T{tid}")
        pid, new_due, src = p.id, p.payload["due"], p.payload["source_chunk_id"].rsplit("#", 1)[0]
    client.post(f"/proposals/{pid}/approve")
    with _db() as db:
        assert db.get(TaskRow, tid).due == new_due != old_due
    did = _doc_id(src)
    assert 'data-testid="plan-reverts"' in client.get(f"/docs/{did}/delete").text
    client.post(f"/docs/{did}/delete", data={"mode": "trash", "confirm_name": src})
    with _db() as db:
        assert db.get(TaskRow, tid).due == old_due                               # 업무는 남고 기한만 원래대로
        trash_id = db.scalar(select(Trash.id))
    client.post(f"/trash/{trash_id}/restore")
    with _db() as db:
        assert db.get(TaskRow, tid).due == new_due                               # 복구하면 바뀐 기한도 다시


def test_restore_does_not_overwrite_what_people_changed_after_the_delete(client):
    from sqlalchemy import select
    from kgb.web.db import Proposal, TaskRow, Trash
    login(client)
    tid = _task_id("푸드트럭·부스 배치도 확정")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    with _db() as db:
        p = next(p for p in db.scalars(select(Proposal).where(Proposal.status == "pending"))
                 if p.payload["op"] == "update" and p.payload["task_id"] == f"T{tid}")
        pid, src = p.id, p.payload["source_chunk_id"].rsplit("#", 1)[0]
    client.post(f"/proposals/{pid}/approve")
    client.post(f"/docs/{_doc_id(src)}/delete", data={"mode": "trash", "confirm_name": src})
    with _db() as db:
        t = db.get(TaskRow, tid)
        client.post(f"/tasks/{tid}/edit", data={"title": t.title, "department": t.department, "project": t.project or "",
                                                "due": "2026-11-30", "assignee": ""})
        trash_id = db.scalar(select(Trash.id))
    client.post(f"/trash/{trash_id}/restore")
    with _db() as db:
        assert db.get(TaskRow, tid).due == "2026-11-30"                         # 사람이 고친 값은 그대로


def test_deleting_a_task_goes_to_the_trash_with_its_notes_and_comes_back(client):
    from sqlalchemy import select
    from kgb.web.db import Activity, ChecklistItem, Proposal, TaskRow
    login(client)
    tid = _task_id("푸드트럭·부스 배치도 확정")
    client.post(f"/tasks/{tid}/help", data={"text": ""})                     # 이 업무에 대한 기한 조정 제안(대기)
    client.post(f"/tasks/{tid}/checklist", data={"text": "업체 연락"})
    client.post(f"/tasks/{tid}/comment", data={"text": "메모"})
    full = _state()
    r = client.post(f"/tasks/{tid}/delete", follow_redirects=False)
    assert r.status_code == 303 and "trashed=" in r.headers["location"]
    with _db() as db:
        assert db.get(TaskRow, tid) is None
        assert not db.scalars(select(ChecklistItem).where(ChecklistItem.task_id == tid)).all()
        assert not db.scalars(select(Activity).where(Activity.task_id == tid)).all()
        assert not [p for p in db.scalars(select(Proposal).where(Proposal.status == "pending"))
                    if p.payload.get("task_id") == f"T{tid}"]
    trash_id = int(re.search(r"trashed=(\d+)", r.headers["location"]).group(1))
    client.post(f"/trash/{trash_id}/restore")
    after = _state()
    assert all(ids <= after[t] for t, ids in full.items())
    assert "업체 연락" in client.get(f"/tasks/{tid}").text



# ── 삭제 개선 2: 다른 기록은 남기고 인용만 가림 ───────────────────────────────
RULE = "재정운영세칙_발췌.docx"
RULE_QUOTE = "모든 지출에는 영수증"


def _runs_json():
    import json
    from sqlalchemy import select
    from kgb.web.db import AgentRun
    with _db() as db:
        return {r.id: json.dumps([r.trigger, r.final, [(s.args, s.result, s.observation) for s in r.steps]], ensure_ascii=False)
                for r in db.scalars(select(AgentRun))}


def test_other_agent_records_stay_and_only_the_deleted_files_quotes_are_masked(client):
    from sqlalchemy import select
    from kgb.web.db import AgentRun, Trash
    login(client)
    upload(client, MINUTES)                                          # 다른 자료의 분석 (관찰에 모든 파일 이름이 나옴)
    client.post("/ask", data={"text": "영수증 증빙은 어떻게 처리해야 해?", "project": ""})
    before = _runs_json()
    qid = max(before)
    assert RULE in before[qid] and RULE_QUOTE in before[qid] and "정산_취업특강.xlsx" in before[qid]
    items = client.get(f"/api/runs/{qid}").json()["final"]["items"]
    k = next(i for i, it in enumerate(items) if RULE in it["text"])
    other = _task_id("음향 리허설")
    client.post(f"/tasks/{other}/checklist", data={"run_id": qid, "item": k})   # 추천을 체크리스트로 (글에 인용이 그대로 들어감)
    from kgb.web.db import ChecklistItem
    with _db() as db:
        c = db.scalar(select(ChecklistItem).where(ChecklistItem.task_id == other, ChecklistItem.run_id == qid))
        cid, ctext = c.id, c.text
    assert RULE_QUOTE in ctext
    did = _doc_id(RULE)
    page = client.get(f"/docs/{did}/delete").text
    assert 'data-testid="plan-masked"' in page and "다른 에이전트 기록 2건" in page
    client.post(f"/docs/{did}/delete", data={"mode": "trash"})
    after = _runs_json()
    assert set(after) == set(before)                                 # 실행은 하나도 지우지 않음
    for rid, text in after.items():
        assert RULE not in text and RULE_QUOTE not in text, rid      # 이 자료의 이름·인용은 어디에도 없음
    assert "정산_취업특강.xlsx" in after[qid] and "[삭제된 자료]" in after[qid]   # 다른 자료의 근거는 그대로
    run = client.get(f"/api/runs/{qid}").json()
    masked = [it for it in run["final"]["items"] if all(e.get("deleted") for e in it["evidence"])]
    assert masked and all(it["text"].startswith("[삭제된 자료]의 내용") for it in masked)
    page = client.get(f"/runs/{qid}").text
    assert RULE_QUOTE not in page and "evidence deleted" in page
    with _db() as db:
        c = db.get(ChecklistItem, cid)
        assert c is not None and RULE_QUOTE not in c.text and "[삭제된 자료]" in c.text     # 항목은 남고 인용만 가림
    assert RULE_QUOTE not in client.get(f"/tasks/{other}").text
    with _db() as db:
        tid = db.scalar(select(Trash.id))
    client.post(f"/trash/{tid}/restore")
    assert _runs_json() == before                                    # 복구하면 글자 하나까지 원래대로
    with _db() as db:
        assert db.get(ChecklistItem, cid).text == ctext


def test_pending_proposal_on_a_deleted_basis_stays_marked_for_review(client):
    from sqlalchemy import select
    from kgb.web.db import Proposal, TaskRow, Trash
    login(client)
    tid = _task_id("푸드트럭·부스 배치도 확정")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    with _db() as db:
        p = next(p for p in db.scalars(select(Proposal).where(Proposal.status == "pending"))
                 if p.payload["op"] == "update" and p.payload["task_id"] == f"T{tid}")
        pid, due, src = p.id, p.payload["due"], p.payload["source_chunk_id"].rsplit("#", 1)[0]
    page = client.get(f"/docs/{_doc_id(src)}/delete").text
    assert 'data-testid="plan-stale"' in page
    client.post(f"/docs/{_doc_id(src)}/delete", data={"mode": "trash", "confirm_name": src})
    with _db() as db:
        p = db.get(Proposal, pid)
        assert p.status == "pending" and p.payload["stale"] == "근거 자료 삭제됨 · 재검토 필요"
        assert p.payload["source_chunk_id"] == ""
    page = client.get(f"/tasks/{tid}").text
    assert 'data-testid="stale"' in page and 'data-testid="masked-rec"' in page     # 가린 추천은 체크리스트로 못 넣음
    with _db() as db:
        trash_id = db.scalar(select(Trash.id))
    client.post(f"/trash/{trash_id}/restore")
    with _db() as db:
        assert "stale" not in db.get(Proposal, pid).payload                     # 복구하면 표시도 사라짐
    client.post(f"/docs/{_doc_id(src)}/delete", data={"mode": "trash", "confirm_name": src})
    client.post(f"/proposals/{pid}/approve")                                   # 재검토 후 승인은 그대로 가능
    with _db() as db:
        assert db.get(TaskRow, tid).due == due


def test_personal_data_delete_masks_other_records_permanently(client):
    from sqlalchemy import select
    from kgb.web.db import Trash
    login(client)
    client.post("/ask", data={"text": "영수증 증빙은 어떻게 처리해야 해?", "project": ""})
    qid = max(_runs_json())
    client.post(f"/docs/{_doc_id(RULE)}/delete", data={"mode": "purge", "confirm_name": RULE, "password": "pw-for-tests"})
    text = _runs_json()[qid]
    assert RULE not in text and RULE_QUOTE not in text
    with _db() as db:
        assert db.scalar(select(Trash)) is None                                  # 원래 인용이 어디에도 남지 않음


# ── 삭제 개선 3: 변경 이력과 되돌리기 ─────────────────────────────────────────
def _changes(tid):
    from sqlalchemy import select
    from kgb.web.db import TaskChange
    with _db() as db:
        return [(c.field, c.old, c.new, c.via) for c in db.scalars(select(TaskChange).where(TaskChange.task_id == tid).order_by(TaskChange.id))]


def _edit(client, tid, **kw):
    from kgb.web.db import TaskRow
    with _db() as db:
        t = db.get(TaskRow, tid)
        form = {"title": t.title, "department": t.department, "project": t.project or "", "due": t.due or "", "assignee": t.assignee or ""}
    form.update(kw)
    return client.post(f"/tasks/{tid}/edit", data=form, follow_redirects=False)


def test_due_owner_and_department_changes_are_kept_and_can_be_reverted(client):
    from sqlalchemy import select
    from kgb.web.db import TaskChange, TaskRow
    login(client)
    tid = _task_id("음향 리허설")
    with _db() as db:
        t = db.get(TaskRow, tid)
        due0, dept0 = t.due, t.department
    _edit(client, tid, due="2026-11-25", assignee="김하늘", department="집행국")
    _edit(client, tid, title="음향 리허설 (본무대)")                        # 이름만 바꾸면 이력 없음
    assert sorted(_changes(tid)) == sorted([("due", due0, "2026-11-25", "edit"), ("assignee", None, "김하늘", "edit"),
                                            ("department", dept0, "집행국", "edit")])
    page = client.get(f"/tasks/{tid}").text
    assert page.count('data-testid="history-item"') == 3 and page.count('data-testid="history-revert"') == 3
    with _db() as db:
        cid = db.scalar(select(TaskChange.id).where(TaskChange.task_id == tid, TaskChange.field == "due"))
    r = client.post(f"/tasks/{tid}/changes/{cid}/revert", follow_redirects=False)
    assert r.headers["location"] == f"/tasks/{tid}#history"
    with _db() as db:
        assert db.get(TaskRow, tid).due == due0
    assert _changes(tid)[-1] == ("due", "2026-11-25", due0, "revert")            # 되돌린 것도 이력에
    page = client.get(f"/tasks/{tid}").text
    assert page.count('data-testid="history-revert"') == 3                         # 되돌린 줄은 '지금 값', 새 줄에 단추
    with _db() as db:                                                              # 없는 국서로는 되돌리지 않음
        bad = TaskChange(task_id=tid, field="department", old="없는국", new="집행국", via="edit")
        db.add(bad); db.commit(); bad_id = bad.id
    assert client.post(f"/tasks/{tid}/changes/{bad_id}/revert").status_code == 400
    with _db() as db:
        assert db.get(TaskRow, tid).department == "집행국"
    other = _task_id("푸드트럭·부스 배치도 확정")
    assert client.post(f"/tasks/{other}/changes/{cid}/revert").status_code == 400   # 다른 업무의 이력은 안 됨


def _approve_due_change(client):
    from sqlalchemy import select
    from kgb.web.db import Proposal
    tid = _task_id("푸드트럭·부스 배치도 확정")
    client.post(f"/tasks/{tid}/help", data={"text": ""})
    with _db() as db:
        p = next(p for p in db.scalars(select(Proposal).where(Proposal.status == "pending"))
                 if p.payload["op"] == "update" and p.payload["task_id"] == f"T{tid}")
        pid, src = p.id, p.payload["source_chunk_id"].rsplit("#", 1)[0]
    client.post(f"/proposals/{pid}/approve")
    return tid, pid, src


def test_agent_changes_and_delete_reverts_show_in_the_history(client):
    from sqlalchemy import select
    from kgb.web.db import TaskChange, TaskRow, Trash
    login(client)
    with _db() as db:
        due0 = db.get(TaskRow, _task_id("푸드트럭·부스 배치도 확정")).due
    tid, pid, src = _approve_due_change(client)
    with _db() as db:
        new = db.get(TaskRow, tid).due
        assert db.scalar(select(TaskChange.note).where(TaskChange.task_id == tid)) == f"제안 #{pid}"
    client.post(f"/docs/{_doc_id(src)}/delete", data={"mode": "trash", "confirm_name": src})
    with _db() as db:
        trash_id = db.scalar(select(Trash.id))
    client.post(f"/trash/{trash_id}/restore")
    assert _changes(tid) == [("due", due0, new, "agent"), ("due", new, due0, "delete"), ("due", due0, new, "restore")]


def test_confirm_screen_lists_tasks_whose_original_due_is_unknown_or_was_changed_by_hand(client):
    from sqlalchemy import delete, select
    from kgb.web.db import Proposal, TaskChange, TaskRow
    login(client)
    tid, pid, src = _approve_due_change(client)
    with _db() as db:                                     # 이 기능 전에 승인된 제안처럼: 이전 기한 기록이 없음
        p = db.get(Proposal, pid)
        p.payload = {k: v for k, v in p.payload.items() if k != "prev_due"}
        db.execute(delete(TaskChange).where(TaskChange.task_id == tid))
        db.commit()
        due = db.get(TaskRow, tid).due
    page = client.get(f"/docs/{_doc_id(src)}/delete").text
    assert 'data-testid="plan-unknown"' in page and 'data-testid="plan-reverts"' not in page
    client.post(f"/docs/{_doc_id(src)}/delete", data={"mode": "trash", "confirm_name": src})
    with _db() as db:
        assert db.get(TaskRow, tid).due == due                                   # 모르면 건드리지 않음


def test_due_changed_by_hand_after_the_proposal_is_left_alone(client):
    from kgb.web.db import TaskRow
    login(client)
    tid, pid, src = _approve_due_change(client)
    _edit(client, tid, due="2026-11-19")
    page = client.get(f"/docs/{_doc_id(src)}/delete").text
    assert 'data-testid="plan-kept"' in page and 'data-testid="plan-reverts"' not in page
    client.post(f"/docs/{_doc_id(src)}/delete", data={"mode": "trash", "confirm_name": src})
    with _db() as db:
        assert db.get(TaskRow, tid).due == "2026-11-19"


def test_task_history_goes_to_the_trash_with_the_task(client):
    from sqlalchemy import select
    from kgb.web.db import TaskChange
    login(client)
    tid = _task_id("음향 리허설")
    _edit(client, tid, due="2026-11-25")
    r = client.post(f"/tasks/{tid}/delete", follow_redirects=False)
    with _db() as db:
        assert not db.scalars(select(TaskChange).where(TaskChange.task_id == tid)).all()
    client.post(f"/trash/{re.search(r'trashed=(\d+)', r.headers['location']).group(1)}/restore")
    assert _changes(tid)[0][:3] == ("due", _changes(tid)[0][1], "2026-11-25")
    assert 'data-testid="history-item"' in client.get(f"/tasks/{tid}").text



# ── 삭제 개선 4: 영구 삭제 권한 ───────────────────────────────────────────────
def test_permanent_delete_asks_for_the_password_again(client, monkeypatch):
    from sqlalchemy import select
    from kgb.web.db import Trash
    login(client)
    did = _doc_id(RULE)
    r = client.post(f"/docs/{did}/delete", data={"mode": "purge", "confirm_name": RULE})
    assert r.status_code == 400 and "비밀번호가 맞지 않습니다" in r.text and _doc_id(RULE) == did
    r = client.post(f"/docs/{did}/delete", data={"mode": "purge", "confirm_name": RULE, "password": "틀림"})
    assert r.status_code == 400 and _doc_id(RULE) == did
    client.post(f"/docs/{did}/delete", data={"mode": "trash"})            # 휴지통은 비밀번호 없이
    with _db() as db:
        tid = db.scalar(select(Trash.id))
    assert client.post(f"/trash/{tid}/purge", data={"password": "틀림"}).status_code == 403
    monkeypatch.setenv("KGB_PURGE_PASSWORD", "임원만-아는-비밀번호")                # 임원용 비밀번호를 정하면
    assert client.post(f"/trash/{tid}/purge", data={"password": "pw-for-tests"}).status_code == 403   # 로그인 비밀번호로는 안 됨
    with _db() as db:
        assert db.get(Trash, tid) is not None
    r = client.post(f"/trash/{tid}/purge", data={"password": "임원만-아는-비밀번호"}, follow_redirects=False)
    assert r.status_code == 303
    with _db() as db:
        assert db.get(Trash, tid) is None


# ── 삭제 개선 4: 자료 새 버전 ────────────────────────────────────────────────
TXT = "제15차_정기회의록_20261124.txt"
NEW_LINE = "\n-> 홍보국은 12월 4일(금)까지 사전 설명회 홍보물 제작\n"


def _versions(did):
    from sqlalchemy import select
    from kgb.web.db import DocVersion
    with _db() as db:
        return {v.version: v.content for v in db.scalars(select(DocVersion).where(DocVersion.doc_id == did))}


def _txt(client):
    upload(client, TXT)
    return _doc_id(TXT), (ROOT_FILES / TXT).read_bytes()


def _content(did):
    from kgb.web.db import Document
    with _db() as db:
        return db.get(Document, did).content


def test_new_version_keeps_the_old_one_and_the_agent_reads_the_new_content(client):
    from sqlalchemy import select
    from kgb.web.db import Activity
    login(client)
    did, v1 = _txt(client)
    r = client.post("/upload", files={"file": (TXT, v1)}, follow_redirects=False)      # 같은 내용 → 버전 없음
    assert r.status_code == 303 and _versions(did) == {}
    v2 = v1 + NEW_LINE.encode()
    r = client.post("/upload", files={"file": (TXT, v2)}, follow_redirects=False)      # 같은 이름 다른 내용 → v1 보관
    assert _versions(did) == {1: v1} and _content(did) == v2 and _doc_id(TXT) == did
    run = client.get(r.headers["location"])
    assert "사전 설명회 홍보물 제작" in run.text                                        # 새 내용을 읽고 제안
    with _db() as db:
        assert any(a.text.startswith(f"새 버전(v2)을 올림: {TXT}") for a in db.scalars(select(Activity)))
    page = client.get(f"/docs/{did}").text
    assert "지금 v2" in page and page.count('data-testid="version-item"') == 1 and "사전 설명회 홍보물 제작" in page
    raw = client.get(f"/docs/{did}/versions/{_vid(did, 1)}/raw")
    assert raw.content == v1 and "_v1.txt" in raw.headers["content-disposition"]

    r = client.post(f"/docs/{did}/version", files={"file": ("다른형식.docx", b"x")})          # 형식이 다르면 거절
    assert "같은 형식(.txt)" in r.text and _versions(did) == {1: v1}
    v3 = v2 + b"\n- v3 \xec\x88\x98\xec\xa0\x95\n"
    client.post(f"/docs/{did}/version", files={"file": ("아무이름.txt", v3)})              # 자료 화면에서 → 이름은 그대로
    assert _versions(did) == {1: v1, 2: v2} and _content(did) == v3 and _doc_id(TXT) == did

    r = client.post(f"/docs/{did}/versions/{_vid(did, 2)}/restore", follow_redirects=False)    # v2 로 되돌리기
    assert r.status_code == 303
    assert _versions(did) == {1: v1, 3: v3} and _content(did) == v2                      # 지금이던 v3 이 v3 번호로 남음
    assert "지금 v4" in client.get(f"/docs/{did}").text
    client.post(f"/docs/{did}/versions/{_vid(did, 1)}/restore")
    assert _versions(did) == {3: v3, 4: v2} and _content(did) == v1


def _vid(did, n):
    from sqlalchemy import select
    from kgb.web.db import DocVersion
    with _db() as db:
        return db.scalar(select(DocVersion.id).where(DocVersion.doc_id == did, DocVersion.version == n))


def test_deleting_an_old_version_needs_the_password_and_numbers_never_repeat(client):
    login(client)
    did, v1 = _txt(client)
    client.post(f"/docs/{did}/version", files={"file": (TXT, v1 + b"\n- 2")})
    client.post(f"/docs/{did}/version", files={"file": (TXT, v1 + b"\n- 3")})
    assert set(_versions(did)) == {1, 2}
    r = client.post(f"/docs/{did}/versions/{_vid(did, 1)}/delete", data={"password": "틀림"}, follow_redirects=False)
    assert "verr=1" in r.headers["location"] and set(_versions(did)) == {1, 2}
    assert "비밀번호가 맞지 않습니다" in client.get(r.headers["location"]).text
    client.post(f"/docs/{did}/versions/{_vid(did, 2)}/delete", data={"password": "pw-for-tests"})
    assert set(_versions(did)) == {1}
    client.post(f"/docs/{did}/version", files={"file": (TXT, v1 + b"\n- 4")})
    assert set(_versions(did)) == {1, 3}                                            # 지운 v2 번호를 다시 쓰지 않음
    other = _doc_id(RULE)
    assert client.post(f"/docs/{other}/versions/{_vid(did, 1)}/restore").status_code == 404   # 다른 자료의 버전은 못 건드림


def test_old_versions_go_to_the_trash_with_the_document_and_purge_removes_them(client):
    from sqlalchemy import select
    from kgb.web.db import DocVersion, Trash
    login(client)
    did, v1 = _txt(client)
    client.post(f"/docs/{did}/version", files={"file": (TXT, v1 + NEW_LINE.encode())})
    assert "이전 버전 1개" in client.get(f"/docs/{did}/delete").text
    client.post(f"/docs/{did}/delete", data={"mode": "trash", "confirm_name": TXT})
    with _db() as db:
        assert not db.scalars(select(DocVersion)).all()
        tid = db.scalar(select(Trash.id))
    client.post(f"/trash/{tid}/restore")
    assert _versions(did) == {1: v1} and _content(did) == v1 + NEW_LINE.encode()      # 원본 바이트 그대로 복구
    client.post(f"/docs/{did}/delete", data={"mode": "purge", "confirm_name": TXT, "password": "pw-for-tests"})
    with _db() as db:
        assert not db.scalars(select(DocVersion)).all() and not db.scalars(select(Trash)).all()


def test_pending_proposals_the_new_version_no_longer_supports_are_marked_for_review(client):
    from sqlalchemy import select
    from kgb.web.db import Proposal
    login(client)
    did, v1 = _txt(client)
    v2 = "\n".join(l for l in v1.decode().split("\n") if "학생회비" not in l).encode()   # v2 에서 이 업무 지시를 뺌
    client.post(f"/docs/{did}/version", files={"file": (TXT, v2)})
    with _db() as db:
        old = {p.payload["title"]: p.payload.get("stale") for p in db.scalars(select(Proposal).where(Proposal.run_id == 1))}
        new = {p.payload["title"] for p in db.scalars(select(Proposal).where(Proposal.run_id == 2))}
    assert "학생회비 잔액 보고" not in new and "사전 설명회 기획안 초안" in new
    assert old["학생회비 잔액 보고"].startswith("이전 버전(v1)의 제안 · 새 버전에는 없음")
    assert old["사전 설명회 기획안 초안"] is None                                    # 새 버전에도 있는 제안은 그대로
    assert "새 버전에는 없음" in client.get("/").text and "새 버전에는 없음" in client.get("/runs/1").text


# ── 삭제 개선 4: 사업 보관 ─────────────────────────────────────────────────
FEST = "가을축제"
QFEST = __import__("urllib.parse").parse.quote(FEST)


def test_archiving_a_project_takes_it_off_the_lists_but_keeps_its_documents_and_tasks(client):
    from sqlalchemy import select
    from kgb.web.db import Activity, Document, TaskRow
    login(client)
    with _db() as db:
        docs = {d.id for d in db.scalars(select(Document).where(Document.project == FEST))}
        tasks = {t.id for t in db.scalars(select(TaskRow).where(TaskRow.project == FEST))}
    assert docs and tasks and f'/projects/{QFEST}"' in client.get("/").text and f">{FEST}</option>" in client.get("/").text
    page = client.get(f"/projects/{FEST}").text
    assert 'data-testid="archive-box"' in page and "보드에 그대로 남습니다" in page        # 남은 업무를 알려 줌
    r = client.post(f"/projects/{FEST}/archive", data={"on": 1}, follow_redirects=False)
    assert r.status_code == 303
    home = client.get("/").text
    assert f'/projects/{QFEST}"' not in home and f">{FEST}</option>" not in home          # 홈 사업 진행·선택 칸에서 내려감
    assert "음향 리허설" in client.get("/board").text                                     # 남은 업무는 보드에 그대로
    lst = client.get(r.headers["location"]).text
    assert 'data-testid="archived-notice"' in lst and 'data-testid="archived-folder"' in lst
    live = lst.split('data-testid="archived-folders"')[0]
    assert f'href="/projects/{QFEST}"' not in live.split('data-testid="archived-notice"')[-1]
    with _db() as db:
        assert {d.id for d in db.scalars(select(Document).where(Document.project == FEST))} == docs
        assert {t.id for t in db.scalars(select(TaskRow).where(TaskRow.project == FEST))} == tasks
        assert any(a.text.startswith(f"사업 '{FEST}'을 보관함 (남은 업무") for a in db.scalars(select(Activity)))
    folder = client.get(f"/projects/{FEST}").text
    assert 'data-testid="archived-banner"' in folder and 'data-testid="folder-upload"' not in folder
    tid = _task_id("음향 리허설")
    assert f'<option value="{FEST}" selected>{FEST} (보관)</option>' in client.get(f"/tasks/{tid}").text
    _edit(client, tid, assignee="김OO")                                                  # 업무를 고쳐도 사업이 바뀌지 않음
    with _db() as db:
        assert db.get(TaskRow, tid).project == FEST
    r = client.post("/projects", data={"key": FEST, "name": "", "next": "/docs"})
    assert "보관되어 있습니다" in r.text                                                  # 같은 이름으로 새로 만들지 않게

    client.post(f"/projects/{FEST}/archive", data={"on": 0})
    assert f'/projects/{QFEST}"' in client.get("/").text and 'data-testid="folder-upload"' in client.get(f"/projects/{FEST}").text
    assert client.post("/projects/없는사업/archive", data={"on": 1}).status_code == 404


def test_documents_for_an_archived_project_still_land_in_its_folder(client):
    from sqlalchemy import select
    from kgb.web.db import Document
    login(client)
    assert client.post("/projects/간식나눔/archive", data={"on": 1}, follow_redirects=False).status_code == 303
    assert 'data-testid="archived-banner"' in client.get("/projects/간식나눔").text
    upload(client, MINUTES)                                     # 늦게 올라온 이 사업의 회의록
    with _db() as db:
        assert db.scalar(select(Document.project).where(Document.filename == MINUTES)) == "간식나눔"
    assert MINUTES in client.get("/projects/간식나눔").text


# ── Claude 정책: 회의 요약 화면, 연결 오류 시 규칙으로 대체 ─────────────────────────────
FREE3 = "자유서술3_혼합형_회의록_20261211.txt"
FREE_DIR = ROOT_FILES.parents[2] / "tests" / "fixtures" / "minutes_freeform"


def test_claude_upload_shows_meeting_summary_and_grounded_proposals(client, monkeypatch):
    from tests.py.test_agent import FakeClient
    from kgb.agent.llm import ClaudePolicy
    from kgb.web import service
    cid = f"{FREE3}#1"
    script = [
        ("read_document", {"filename": FREE3, "reason": "원문부터"}),
        ("update_task_board", {"changes": [{"op": "add", "task_id": "", "title": "라운지 대관 신청서 제출", "department": "집행국",
                                            "due": "2026-12-14", "source_chunk_id": cid,
                                            "quote": "라운지 대관 신청서를 다음 주 월요일까지 학생지원팀에 제출"}], "reason": "할 일"}),
        ("recommend", {"items": [{"text": "집행국: 월요일까지 대관 신청서", "evidence": [{"chunk_id": cid, "quote": "라운지 대관 신청서를 다음 주 월요일까지"}]}],
                       "summary": [{"kind": "미정", "text": "기념품 주문은 예산이 정해진 뒤로 미룸", "chunk_id": cid, "quote": "기념품 주문은 예산이 정해진 뒤로 미룸"}],
                       "reason": "정리"}),
    ]
    monkeypatch.setattr(service, "make_policy", lambda: ClaudePolicy(client=FakeClient(script)))
    login(client)
    r = client.post("/upload", files={"file": (FREE3, (FREE_DIR / FREE3).read_bytes())}, follow_redirects=False)
    page = client.get(r.headers["location"]).text
    assert "정책 Claude" in page and 'data-testid="meeting-summary"' in page and "기념품 주문은 예산이 정해진 뒤로 미룸" in page
    assert page.count('data-testid="proposal"') == 1 and "라운지 대관 신청서 제출" in page


def test_claude_connection_error_falls_back_to_the_rule_policy(client, monkeypatch):
    from kgb.web import service

    class Broken:
        name = "llm"

        def decide(self, *a):
            raise ConnectionError("network down")

        def feedback(self, *a):
            pass

    monkeypatch.setattr(service, "make_policy", lambda: Broken())
    login(client)
    page = upload(client, MINUTES)
    assert 'data-testid="llm-fallback"' in page.text and "ConnectionError" in page.text and "정책 규칙 기반" in page.text
    assert 'data-testid="proposal"' in page.text                     # 규칙 정책이 할 일을 뽑음


def test_agent_type_suggestion_is_applied_by_a_person_with_one_click(client, monkeypatch):
    from tests.py.test_agent import FakeClient
    from kgb.agent.llm import ClaudePolicy
    from kgb.web import service
    script = [("assign_group", {"filename": FREE3, "project": "", "doc_type": "plan", "reason": "기획 내용"}),
              ("abstain", {"message": "끝", "reason": "테스트"})]
    monkeypatch.setattr(service, "make_policy", lambda: ClaudePolicy(client=FakeClient(script)))
    login(client)
    r = client.post("/upload", files={"file": (FREE3, (FREE_DIR / FREE3).read_bytes())}, follow_redirects=False)
    run_url = r.headers["location"]
    page = client.get(run_url).text
    assert 'data-testid="type-hint"' in page and "기획안" in page
    did = _doc_id(FREE3)
    with _db() as db:
        from kgb.web.db import Document
        assert db.get(Document, did).doc_type == "minutes"            # 바로 바꾸지 않음
    client.post(f"/docs/{did}/type", data={"doc_type": "plan"}, headers={"referer": "http://testserver" + run_url})
    with _db() as db:
        assert db.get(Document, did).doc_type == "plan"
    assert 'data-testid="type-hint"' not in client.get(run_url).text   # 적용하면 알림이 내려감


@pytest.mark.parametrize("route", ["upload", "version"])
def test_slow_agent_does_not_freeze_the_server_while_analysing(client, monkeypatch, route):
    """Claude 분석은 1~3분 걸린다. 그동안에도 서버가 다른 요청에 답해야 한다.
    2026-12-20 배포: 업로드 처리가 이벤트 루프를 막아 Render 상태 확인(/healthz, 5초 제한)이 실패 → 502"""
    import time
    import anyio
    import httpx
    from sqlalchemy import select
    from kgb.web import service
    from kgb.web.app import app
    from kgb.web.db import Document, SessionLocal

    name = "제99차_정기회의록_20261201.txt"
    body = lambda s: f"제99차 정기회의록\n일시 : 2026년 12월 1일(화)\n-> 홍보국은 12월 {s}일까지 포스터 게시\n".encode()
    url = "/upload"
    if route == "version":
        login(client)
        assert client.post("/upload", files={"file": (name, body(9))}, follow_redirects=False).status_code == 303
        with SessionLocal() as db:
            url = f"/docs/{db.scalar(select(Document.id).where(Document.filename == name))}/version"

    real = service.run_and_save
    def slow(*a, **k):                               # 느린 Claude 호출 흉내 (스레드를 막는 동기 호출)
        time.sleep(1.5)
        return real(*a, **k)
    monkeypatch.setattr(service, "run_and_save", slow)

    async def main():
        out = {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            await c.post("/login", data={"username": "tester", "password": "pw-for-tests"})

            async def up():
                out["upload"] = (await c.post(url, files={"file": (name, body(11))})).status_code

            async def health():                      # 업로드가 도는 중에 상태 확인. 루프가 막히면 출발부터 늦어지므로 시작 시점부터 잰다
                t = time.perf_counter()
                await anyio.sleep(0.3)
                out["health"] = ((await c.get("/healthz")).status_code, time.perf_counter() - t - 0.3)

            async with anyio.create_task_group() as tg:
                tg.start_soon(up)
                tg.start_soon(health)
        return out

    out = anyio.run(main)
    assert out["upload"] == 303
    assert out["health"][0] == 200 and out["health"][1] < 0.5, out


def test_dept_page_adds_and_deletes_tasks_directly(client):
    from sqlalchemy import select
    from kgb.web.db import SessionLocal, TaskRow
    login(client)
    page = client.get("/depts/홍보국").text
    assert '<details class="card new-task" open>' in page and "+ 홍보국 업무 직접 추가" in page
    r = client.post("/tasks", data={"title": "설문 홍보 포스터 제작", "department": "홍보국", "due": "2026-12-23"}, follow_redirects=False)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    page = client.get("/depts/홍보국").text
    assert "설문 홍보 포스터 제작" in page and f'action="/tasks/{tid}/delete"' in page
    assert 'data-testid="task-delete"' in client.get(f"/tasks/{tid}").text            # 업무 화면에서도 펼치지 않고 보임
    r = client.post(f"/tasks/{tid}/delete", follow_redirects=False)
    assert r.headers["location"].startswith("/depts/")
    with SessionLocal() as db:
        assert db.get(TaskRow, tid) is None
    assert "설문 홍보 포스터 제작" in client.get("/trash").text                        # 휴지통에서 되살릴 수 있음


def test_agent_makes_a_draft_for_a_task_and_it_downloads_as_word(client, monkeypatch):
    import io
    from docx import Document as Docx
    from tests.py.test_agent import FakeClient
    from kgb.agent.llm import ClaudePolicy
    from kgb.web import service
    from kgb.web.db import SessionLocal
    login(client)
    upload(client, MINUTES)
    r = client.post("/tasks", data={"title": "간식 나눔 카드뉴스 게시", "department": "홍보국", "project": "", "due": "2026-12-02"},
                    follow_redirects=False)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    with SessionLocal() as db:
        ws = service.build_workspace(db)
    day = next(c for c in ws.file_chunks(MINUTES) if "12월 9일(수) 12:00" in c.text)
    body = "# 꿀잠 키트\n- 일시: 12월 9일(수) 12:00부터\n- 수량: 120인분\n\n| 항목 | 내용 |\n|---|---|\n| 장소 | 데모관 1층 로비 |\n- 문의: [확인 필요: 문의 창구]"
    script = [("read_document", {"filename": MINUTES, "reason": "출처 회의록"}),
              ("write_draft", {"title": "꿀잠 키트 안내", "kind": "공지문", "body": body, "missing": ["문의 창구"], "cards": [],
                               "evidence": [{"chunk_id": day.chunk_id, "quote": "12월 9일(수) 12:00부터 소진 시까지"}], "reason": "초안"})]
    monkeypatch.setattr(service, "make_policy", lambda: ClaudePolicy(client=FakeClient(script)))
    r = client.post(f"/tasks/{tid}/help", data={"text": "공지문 만들어 줘", "mode": "make"}, follow_redirects=False)
    page = client.get(r.headers["location"].split("#")[0]).text
    assert 'data-testid="draft"' in page and "120인분" in page and "문의 창구" in page and "@에이전트 만들어 줘: 공지문 만들어 줘" in page
    rid = int(re.search(r'/runs/(\d+)/draft\.docx', page).group(1))
    d = client.get(f"/runs/{rid}/draft.docx")
    assert d.status_code == 200 and "wordprocessingml" in d.headers["content-type"]
    doc = Docx(io.BytesIO(d.content))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "꿀잠 키트 안내" in text and "120인분" in text and "확인 필요" in text and "원문" in text
    assert doc.tables and doc.tables[0].cell(1, 1).text == "데모관 1층 로비"                 # 마크다운 표 → Word 표
    assert 'data-testid="draft"' in client.get(f"/runs/{rid}").text
    assert client.get(f"/runs/{rid - 1}/draft.docx").status_code == 404                      # 초안이 아닌 실행은 내려받기 없음


def test_make_without_claude_says_so_instead_of_inventing(client):
    login(client)
    r = client.post("/tasks", data={"title": "설문 홍보 포스터 제작", "department": "홍보국"}, follow_redirects=False)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    r = client.post(f"/tasks/{tid}/help", data={"text": "", "mode": "make"}, follow_redirects=False)
    page = client.get(r.headers["location"].split("#")[0]).text
    assert "Claude 연결" in page and 'data-testid="draft"' not in page


def test_a_written_make_request_is_a_make_request_even_from_the_ask_button(client):
    """12-20 라이브: 캐시된 옛 app.js 가 버튼 값(mode=make)을 빼먹어 '직접 만들어주세요'가 일반 질문으로 처리됐다.
    문구가 '만들어 줘'류면 어느 버튼으로 보내도 제작 요청이어야 한다. 묻는 말은 그대로 질문이다"""
    login(client)
    r = client.post("/tasks", data={"title": "설문 홍보 포스터 제작", "department": "홍보국"}, follow_redirects=False)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    r = client.post(f"/tasks/{tid}/help", data={"text": "지금 홍보국에서 해야하는 작업물, 직접 만들어주세요"},
                    follow_redirects=False)
    page = client.get(r.headers["location"].split("#")[0]).text
    assert "만들어 줘: 지금 홍보국에서" in page and "Claude 연결" in page
    r = client.post(f"/tasks/{tid}/help", data={"text": "포스터는 어떻게 만들어야 해?"}, follow_redirects=False)
    page = client.get(r.headers["location"].split("#")[0]).text
    assert "만들어 줘: 포스터는" not in page


def test_css_and_js_addresses_change_with_their_content(client):
    """옛 CSS·JS 가 캐시에 남지 않게: 주소에 내용 해시를 붙이고, 서비스 워커는 네트워크를 먼저 쓴다"""
    from kgb.web.app import ASSET_V
    login(client)
    page = client.get("/").text
    assert f"/static/app.js?v={ASSET_V}" in page and f"/static/style.css?v={ASSET_V}" in page
    sw = client.get("/sw.js").text
    assert "fetch(e.request).then" in sw and "caches.match(e.request).then((r) => r || fetch" not in sw


# ── 작업물: 초안 → 업무에 올리기 → 고치기 → 검토 요청 → 완료 확인(업무 완료) → 다른 업무로 참고본 ──
def _new_task(client, title, dept, due=""):
    r = client.post("/tasks", data={"title": title, "department": dept, "project": "", "due": due}, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_card_news_comes_out_as_cards_and_goes_up_as_a_deliverable_through_to_done(client, monkeypatch):
    from docx import Document as Docx
    from tests.py.test_agent import FakeClient
    from kgb.agent.llm import ClaudePolicy
    from kgb.web import service
    from kgb.web.db import Activity, Deliverable, SessionLocal, TaskRow
    login(client)
    upload(client, MINUTES)
    tid = _new_task(client, "간식 나눔 카드뉴스 게시", "홍보국", "2026-12-02")
    with SessionLocal() as db:
        ws = service.build_workspace(db)
    day = next(c for c in ws.file_chunks(MINUTES) if "12월 9일(수) 12:00" in c.text)
    cards = [{"title": "꿀잠 키트 나눔", "lines": ["시험 기간 간식을 준비했어요"]},
             {"title": "언제·어디서", "lines": ["12월 9일(수) 12:00부터", "데모관 1층 로비"]},
             {"title": "받는 법", "lines": ["학생증 확인", "1인 1개"]}]
    script = [("read_document", {"filename": MINUTES, "reason": "출처"}),
              ("write_draft", {"title": "꿀잠 키트 카드뉴스", "kind": "카드뉴스", "body": "시험 기간 간식 나눔!", "cards": cards,
                               "missing": [], "evidence": [{"chunk_id": day.chunk_id, "quote": "12월 9일(수) 12:00부터 소진 시까지"}],
                               "reason": "카드뉴스"})]
    monkeypatch.setattr(service, "make_policy", lambda: ClaudePolicy(client=FakeClient(script)))
    r = client.post(f"/tasks/{tid}/help", data={"text": "", "mode": "make"}, follow_redirects=False)
    page = client.get(f"/tasks/{tid}").text
    assert page.count('data-testid="cn-card"') == 3 and 'data-testid="cn-png"' in page          # 카드로 보이고 이미지로 받기
    rid = int(re.search(r'/runs/(\d+)/deliver', page).group(1))

    r = client.post(f"/runs/{rid}/deliver", follow_redirects=False)                            # 업무에 올리기
    did = int(r.headers["location"].rsplit("/", 1)[1])
    assert client.post(f"/runs/{rid}/deliver", follow_redirects=False).headers["location"] == f"/deliverables/{did}"   # 두 번 올려도 하나
    dp = client.get(f"/deliverables/{did}").text
    assert dp.count('data-testid="cn-card"') == 3 and "작성 중" in dp and f"에이전트 초안 #{rid}" in dp
    assert 'data-testid="draft-delivered"' in client.get(f"/tasks/{tid}").text

    client.post(f"/deliverables/{did}/edit", data={"title": "꿀잠 키트 카드뉴스(최종)", "kind": "카드뉴스", "body": "많이 와 주세요!",
                                                    "cards": "## 1장. 꿀잠 키트 나눔\n시험 기간 간식\n## 2장. 언제\n12월 9일(수)\n## 3장. 어디서\n데모관 1층 로비\n## 4장. 문의\n학생회 SNS"})
    client.post(f"/deliverables/{did}/status", data={"status": "review"})
    with SessionLocal() as db:
        d = db.get(Deliverable, did)
        assert d.title.endswith("(최종)") and len(d.cards) == 4 and d.cards[3] == {"title": "문의", "lines": ["학생회 SNS"]}
        assert d.status == "review" and db.get(TaskRow, tid).status == "todo"
    client.post(f"/deliverables/{did}/status", data={"status": "approved"})                    # 완료 확인 → 업무도 완료
    with SessionLocal() as db:
        d = db.get(Deliverable, did)
        assert d.status == "approved" and d.approved_by and db.get(TaskRow, tid).status == "done"
        logs = [a.text for a in db.scalars(select(Activity).where(Activity.task_id == tid))]
    assert any("작업물 올림" in x for x in logs) and any("작업물 수정" in x for x in logs)
    assert any("검토 요청 → 완료 확인" in x for x in logs) and any("→ 완료" in x for x in logs)
    assert "완료 확인 1" in client.get("/depts/홍보국").text                                 # 국서 화면 카드에 표시

    w = Docx(io.BytesIO(client.get(f"/deliverables/{did}/file.docx").content))
    text = "\n".join(p.text for p in w.paragraphs)
    assert "4장. 문의" in text and "많이 와 주세요!" in text

    other = _new_task(client, "기말 간식 나눔 결과 공지", "기획국")                           # 참고해서 다른 국서 업무에서 만들기
    r = client.post(f"/deliverables/{did}/copy", data={"task_id": other}, follow_redirects=False)
    nid = int(r.headers["location"].rsplit("/", 1)[1])
    with SessionLocal() as db:
        n = db.get(Deliverable, nid)
        assert n.task_id == other and n.copied_from == did and n.status == "draft" and len(n.cards) == 4
    assert "참고본" in client.get(f"/tasks/{other}").text and "‘꿀잠 키트 카드뉴스(최종)’ 참고" in client.get(f"/deliverables/{nid}").text

    client.post(f"/deliverables/{did}/edit", data={"title": "꿀잠 키트 카드뉴스(최종)", "kind": "카드뉴스", "body": "고침",
                                                    "cards": "## 1장. a\nb\n## 2장. c\nd\n## 3장. e\nf"})
    with SessionLocal() as db:
        assert db.get(Deliverable, did).status == "draft"                       # 완료 확인 뒤 고치면 다시 작성 중
    client.post(f"/deliverables/{nid}/delete")
    with SessionLocal() as db:
        assert db.get(Deliverable, nid) is None


def test_a_hand_written_deliverable_renders_tables_and_never_runs_tags(client):
    login(client)
    tid = _new_task(client, "사물함 정리 집행", "집행국")
    body = "## 사전 준비\n- 공지 게시\n## 당일 진행 순서\n| 시간 | 할 일 |\n|---|---|\n| 10:00 | **개방** |\n<script>alert(1)</script>"
    r = client.post(f"/tasks/{tid}/deliverables", data={"title": "사물함 정리 집행 매뉴얼", "kind": "집행 매뉴얼", "body": body},
                    follow_redirects=False)
    page = client.get(r.headers["location"]).text
    assert "<h3>사전 준비</h3>" in page and "<th>시간</th>" in page and "<td><b>개방</b></td>" in page
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert client.post(f"/tasks/{tid}/deliverables", data={"title": "", "kind": "기획안", "body": "x"}).status_code == 400
    assert "사물함 정리 집행 매뉴얼" in client.get("/deliverables").text and "사물함 정리 집행 매뉴얼" in client.get(f"/tasks/{tid}").text


def test_deliverables_go_to_the_trash_with_their_task_and_come_back(client):
    from kgb.web.db import Deliverable, SessionLocal
    login(client)
    tid = _new_task(client, "3분기 결과보고서", "재정국")
    client.post(f"/tasks/{tid}/deliverables", data={"title": "3분기 결과보고서", "kind": "결과보고서", "body": "## 개요\n가"})
    r = client.post(f"/tasks/{tid}/delete", follow_redirects=False)
    with SessionLocal() as db:
        assert db.scalar(select(Deliverable)) is None
    trash_id = re.search(r"trashed=(\d+)", r.headers["location"]).group(1)
    client.post(f"/trash/{trash_id}/restore")
    with SessionLocal() as db:
        assert db.scalar(select(Deliverable)).task_id == tid


def test_make_request_can_take_a_deliverable_as_reference(client, monkeypatch):
    from tests.py.test_agent import FakeClient
    from kgb.agent.llm import ClaudePolicy
    from kgb.web import service
    from kgb.web.db import AgentRun, SessionLocal
    login(client)
    a = _new_task(client, "2학기 간식 나눔 기획", "기획국")
    client.post(f"/tasks/{a}/deliverables", data={"title": "2학기 간식 나눔 기획안", "kind": "기획안",
                                                  "body": "## 목적\n간식\n## 예산\n| 간식 | 350,000 |"})
    b = _new_task(client, "기말 간식 나눔 기획", "기획국")
    fake = FakeClient([("abstain", {"message": "확인", "reason": "테스트"})])
    monkeypatch.setattr(service, "make_policy", lambda: ClaudePolicy(client=fake))
    with SessionLocal() as db:
        from kgb.web.db import Deliverable
        ref = db.scalar(select(Deliverable)).id
    client.post(f"/tasks/{b}/help", data={"text": "기획안 만들어 줘", "mode": "make", "ref": str(ref)})
    obs = fake.sent[0][0]["content"][0]["text"]
    assert "참고 작업물 '2학기 간식 나눔 기획안'" in obs and "350,000" in obs and "만들 것: 기획안" in obs
    with SessionLocal() as db:
        run = db.scalars(select(AgentRun).order_by(AgentRun.id.desc())).first()
        assert run.trigger["reference"]["id"] == ref
