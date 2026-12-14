"""웹 API 테스트: 로그인 → 업로드 → 에이전트 실행 기록 → 근거 카드 → 원문 → 피드백 → 제안 승인. 임시 SQLite DB 사용."""
import re

import pytest
from fastapi.testclient import TestClient

ROOT_FILES = __import__("pathlib").Path(__file__).resolve().parents[2] / "data" / "demo" / "files"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'kgb.sqlite3'}")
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
    run = client.get(r.headers["location"].replace("/runs/", "/api/runs/")).json()
    assert run["trigger"]["type"] == "task" and run["final"]["type"] == "recommend"
    assert "update_task_board" in [s["action"] for s in run["steps"]]   # 행사 뒤 기한 → 기한 조정 제안
    assert "업무 전체 도움 요청" in client.get(f"/tasks/{tid}").text     # 업무 화면에 기록이 남음
    r = client.post(f"/tasks/{tid}/help", data={"text": "무대 공연 라인업은 누구야?"}, follow_redirects=False)
    assert client.get(r.headers["location"].replace("/runs/", "/api/runs/")).json()["final"]["type"] == "abstain"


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
