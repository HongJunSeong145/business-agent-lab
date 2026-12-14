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
