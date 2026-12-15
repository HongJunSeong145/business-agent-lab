"""
브라우저 E2E (Playwright, Python): python -m pytest tests/e2e -q

하는 일: 임시 DB 로 실제 서버(uvicorn)를 띄우고 시연 흐름을 그대로 클릭한다.
    데스크톱(1440): 로그인 → 회의록 업로드 → 에이전트 작업 기록 → 추천 + 근거 카드 → 근거 클릭 시 원문 하이라이트 → 피드백
    국서별 업무 공간: 집행국 → 업무 → 도움 요청 → 기한 조정 제안 승인 → 업무 기한이 바뀜
    휴대폰(390): 같은 계정으로 로그인 → 데스크톱에서 올린 자료·추천이 보인다 (AC5), 국서 공간에서 업무에 질문
입력: data/demo/files 의 가상 자료
출력: tests/screenshots/*.png (1440·390)
"""
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[2]
SHOTS = ROOT / "tests" / "screenshots"
UPLOAD = ROOT / "data" / "demo" / "files" / "제14차_정기회의록_20261117.docx"
USER, PASSWORD = "council", "e2e-only-password"
CHROMIUM = os.environ.get("KGB_CHROMIUM") or next(
    (str(p) for p in sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))), None)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    port = free_port()
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{tmp_path_factory.mktemp('db') / 'e2e.sqlite3'}",
               KGB_TODAY="2026-11-18", KGB_POLICY="rule", KGB_ADMIN_USER=USER, KGB_ADMIN_PASSWORD=PASSWORD,
               KGB_SECRET_KEY=secrets.token_hex(16))   # 실행마다 새로 만든 임시 서명 키
    subprocess.run([sys.executable, "-m", "kgb.web.seed", "--demo"], cwd=ROOT, env=env, check=True, capture_output=True)
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "kgb.web.app:app", "--port", str(port)],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            break
        except OSError:
            time.sleep(0.2)
    else:
        proc.kill()
        pytest.fail("서버가 뜨지 않음")
    yield base
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
        yield b
        b.close()


def login(page, base):
    page.goto(base + "/login")
    page.get_by_test_id("username").fill(USER)
    page.get_by_test_id("password").fill(PASSWORD)
    page.get_by_test_id("login").click()
    page.wait_for_url(base + "/")


def shot(page, name, full=True):
    """데스크톱은 전체 페이지, 휴대폰은 화면 크기 그대로(고정된 아래 탭바가 페이지 중간에 찍히지 않게)"""
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SHOTS / name, full_page=full)


def test_desktop_then_phone(server, browser):
    expect = pw.expect
    # ── 데스크톱 1440 ──
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = ctx.new_page()
    login(page, server)
    shot(page, "1440_home_before.png")
    page.get_by_test_id("upload-input").set_input_files(UPLOAD)
    page.get_by_test_id("upload-submit").click()
    page.wait_for_url("**/runs/*")
    run_url = page.url

    log = page.get_by_test_id("agent-log")
    expect(log).to_be_visible()
    expect(log).to_contain_text("할 일 추출")
    recs = page.get_by_test_id("recommendation")
    expect(recs.first).to_be_visible()
    n = recs.count()
    assert n >= 1
    # AC1: 모든 추천 항목에 근거 카드가 있다
    for i in range(n):
        assert recs.nth(i).get_by_test_id("evidence-link").count() >= 1, f"추천 {i} 근거 없음"
    expect(page.get_by_test_id("proposal").first).to_be_visible()
    shot(page, "1440_run.png")

    # 근거 클릭 → 원문 위치 하이라이트
    link = recs.first.get_by_test_id("evidence-link").first
    link.click()
    page.wait_for_url("**/docs/*")
    hl = page.get_by_test_id("highlight")          # 조각이 여러 블록(표 여러 행)이면 여러 개
    expect(hl.first).to_be_visible()
    expect(page.locator("h1")).to_contain_text("제14차")
    # 카드의 인용문이 하이라이트된 원문 안에 그대로 있다 (공백 무시)
    loc = page.get_by_test_id("source-location").inner_text()
    quote = loc.split("“", 1)[1].rsplit("”", 1)[0]
    squash = lambda t: "".join(t.split())
    marked = " ".join(hl.all_inner_texts())
    assert squash(quote) in squash(marked), (quote, marked)
    shot(page, "1440_source.png", full=False)

    # 피드백
    page.goto(run_url)
    btn = page.get_by_test_id("recommendation").first.get_by_test_id("fb-up")
    with page.expect_response("**/feedback") as r:
        btn.click()
    assert r.value.ok
    expect(btn).to_have_class(__import__("re").compile(r"\bon\b"))

    # 질문 → 보드와 일정의 충돌을 먼저 짚고, 기한 조정은 승인해야 반영
    page.goto(server + "/")
    page.locator("select[name=project]").select_option("가을축제")
    page.get_by_test_id("ask-input").fill("이번 주에 뭐부터 해야 해?")
    page.get_by_test_id("ask-input").press("Enter")
    page.wait_for_url("**/runs/*")
    expect(page.get_by_test_id("recommendation").first).to_contain_text("푸드트럭")
    expect(page.get_by_test_id("agent-log")).to_contain_text("정합성 점검")
    shot(page, "1440_question.png")

    # 이 브라우저를 쓰는 사람(표시용 이름·국서) → '오늘'이 내 국서 할 일로
    page.goto(server + "/")
    page.get_by_test_id("me-form").locator("input[name=name]").fill("시연국원")
    page.get_by_test_id("me-form").locator("select").select_option("집행국")
    page.get_by_test_id("me-form").locator("button").click()
    expect(page.get_by_test_id("week-tasks")).to_contain_text("전기 사용량")
    expect(page.get_by_test_id("week-tasks")).not_to_contain_text("음향 리허설")          # 사무국 일은 '전체'에서

    # 국서별 업무 공간 → 업무 → 에이전트에게 도움 요청 → 기한 조정은 승인해야 반영
    page.goto(server + "/depts")
    page.get_by_test_id("dept-집행국").click()
    page.wait_for_url("**/depts/*")
    expect(page.get_by_test_id("dept-project").first).to_contain_text("기한 지남")      # 전기 사용량 확인(11/10)
    shot(page, "1440_dept.png")
    page.get_by_test_id("task-link").filter(has_text="배치도").click()
    page.wait_for_url("**/tasks/*")
    task_url = page.url.split("#")[0]
    expect(page.get_by_test_id("task-source")).to_contain_text("11. 17 | 푸드트럭·부스 배치도 확정")
    # 업무 스레드: 진행 메모 → 에이전트에게 묻기(비워 두면 업무 전체) → 답이 스레드에 붙음
    page.get_by_test_id("task-help-input").fill("배치도 초안은 만들었고 푸드트럭 업체 확정 대기 중")
    page.get_by_test_id("task-comment-submit").click()
    expect(page.get_by_test_id("thread")).to_contain_text("푸드트럭 업체 확정 대기 중")
    page.get_by_test_id("task-help-submit").click()
    page.wait_for_url("**/tasks/*")
    reply = page.get_by_test_id("agent-reply").last
    expect(reply.get_by_test_id("recommendation").first).to_contain_text("행사일 11/20보다 늦음")
    expect(reply.get_by_test_id("proposal")).to_contain_text("2026-11-18")
    # 에이전트 추천 → 체크리스트(근거와 함께) → 체크하면 진행률
    reply.get_by_test_id("to-checklist").first.click()
    expect(page.get_by_test_id("checklist")).to_contain_text("근거:")
    page.get_by_test_id("check-add").locator("input").fill("푸드트럭 업체에 배치도 공유")
    page.get_by_test_id("check-add").locator("button").click()
    page.get_by_test_id("check-toggle").first.click()
    expect(page.get_by_test_id("task-progress")).to_contain_text("50%")
    page.evaluate("window.scrollTo(0, 0)")           # 앵커로 내려간 채 전체 페이지를 찍으면 고정 상단바가 중간에 찍힘
    shot(page, "1440_task_help.png")
    help_url = task_url
    page.goto(task_url)
    expect(page.get_by_test_id("task-props")).to_contain_text("2026-11-24")                     # 승인 전: 그대로
    # 달력: 승인 전 제안은 점선 '제안'으로, 행사일은 회의록·기획안에서 읽어 원문으로 이어짐
    page.goto(server + "/calendar?m=2026-11")
    day = lambda d: page.locator(f'td[data-date="{d}"]')                                # noqa: E731
    expect(day("2026-11-18").locator(".k-proposal")).to_contain_text("배치도")
    expect(day("2026-11-24").locator(".k-task")).to_contain_text("배치도")
    expect(day("2026-11-10").locator(".overdue")).to_contain_text("전기")
    shot(page, "1440_calendar.png")
    day("2026-11-20").locator(".k-event").click()
    page.wait_for_url("**/docs/*")
    expect(page.get_by_test_id("highlight").first).to_be_visible()
    assert "11월 20일" in " ".join(page.get_by_test_id("highlight").all_inner_texts())   # 조각이 여러 블록이면 여러 개
    page.goto(help_url)
    page.get_by_test_id("approve").first.click()
    page.wait_for_url("**/tasks/*")                                                       # 스레드에서 승인 → 그 자리로
    expect(page.get_by_test_id("task-props")).to_contain_text("2026-11-18")         # 승인 후: 오늘로 앞당김
    expect(page.get_by_test_id("task-runs")).to_contain_text("업무 전체 도움 요청")
    page.goto(server + "/calendar?m=2026-11")
    expect(day("2026-11-18").locator(".k-task")).to_contain_text("배치도")              # 승인 → 보드 업무로
    expect(day("2026-11-24")).not_to_contain_text("배치도")

    # 인적사항·연락처: 미리 넣은 것 없음 → 사용자가 직접 추가, 전화번호는 눌러야 보임
    page.goto(server + "/")
    box = page.get_by_test_id("contacts")
    expect(box.get_by_test_id("contact-row")).to_have_count(0)
    box.locator("summary", has_text="연락처 추가").click()
    form = page.get_by_test_id("contact-add")
    form.locator("select[name=category]").select_option("외부·제휴업체")
    form.locator("input[name=name]").fill("가상음향 담당자")
    form.locator("input[name=role]").fill("무대·음향 대행 (시연용 가상 연락처)")
    form.locator("input[name=phone]").fill("010-1234-5678")
    form.locator("input[name=email]").fill("sound@example.com")
    form.locator("button").click()
    page.wait_for_url("**/#contacts")
    row = page.get_by_test_id("contact-row")
    expect(row).to_contain_text("010-****-5678")
    expect(row).not_to_contain_text("010-1234-5678")
    row.locator("button.reveal").click()
    expect(row.locator('a[href="tel:01012345678"]')).to_have_text("010-1234-5678")
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.get_by_test_id("contacts").screenshot(path=SHOTS / "1440_contacts.png")
    page.goto(server + "/")
    expect(page.get_by_test_id("feed")).to_contain_text("시연국원(집행국)")               # 모든 국서가 같은 소식
    expect(page.get_by_test_id("status-집행국")).to_contain_text("%")
    shot(page, "1440_today.png")
    ctx.close()

    # ── 휴대폰 390, 같은 계정 (AC5) ──
    phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                is_mobile=True, has_touch=True)
    m = phone.new_page()
    login(m, server)
    runs = m.get_by_test_id("home-runs")
    expect(runs).to_contain_text("제14차")
    expect(m.get_by_test_id("week-tasks")).to_contain_text("음향 리허설")
    assert m.evaluate("document.documentElement.scrollWidth") <= 390, "가로 스크롤 생김"
    shot(m, "390_home.png", full=False)
    runs.scroll_into_view_if_needed()
    shot(m, "390_home_runs.png", full=False)
    runs.get_by_role("link", name="제14차").first.click()      # 데스크톱에서 올린 그 실행
    m.wait_for_url("**/runs/*")
    expect(m.get_by_test_id("recommendation").first).to_be_visible()
    expect(m.get_by_test_id("agent-log")).to_be_visible()
    assert m.evaluate("document.documentElement.scrollWidth") <= 390, "가로 스크롤 생김"
    shot(m, "390_run.png", full=False)
    m.get_by_test_id("agent-log").scroll_into_view_if_needed()
    shot(m, "390_agent_log.png", full=False)
    m.get_by_test_id("recommendation").first.get_by_test_id("evidence-link").first.click()
    expect(m.get_by_test_id("highlight").first).to_be_visible()
    shot(m, "390_source.png", full=False)

    # 휴대폰에서도 국서 공간 → 업무 → 도움 요청 (요청 문구 있음)
    m.goto(server + "/depts")
    m.get_by_test_id("dept-재정국").click()
    m.wait_for_url("**/depts/*")
    assert m.evaluate("document.documentElement.scrollWidth") <= 390, "가로 스크롤 생김"
    shot(m, "390_dept.png", full=False)
    m.get_by_test_id("task-link").filter(has_text="정산").click()
    m.wait_for_url("**/tasks/*")
    m.get_by_test_id("task-help-input").fill("정산서는 언제까지 내야 해?")
    m.get_by_test_id("task-help-submit").click()
    m.wait_for_url("**/tasks/*")
    expect(m.get_by_test_id("agent-reply").last.get_by_test_id("recommendation").first).to_contain_text("12/04")
    m.get_by_test_id("agent-reply").last.scroll_into_view_if_needed()
    assert m.evaluate("document.documentElement.scrollWidth") <= 390, "가로 스크롤 생김"
    shot(m, "390_task_help.png", full=False)

    # 휴대폰 달력은 날짜별 목록, 연락처는 데스크톱에서 넣은 것이 그대로
    m.goto(server + "/calendar?m=2026-11")
    agenda = m.get_by_test_id("agenda")
    expect(agenda).to_be_visible()
    expect(m.get_by_test_id("calendar")).to_be_hidden()
    expect(agenda).to_contain_text("가을축제")
    assert m.evaluate("document.documentElement.scrollWidth") <= 390, "가로 스크롤 생김"
    shot(m, "390_calendar.png", full=False)
    m.goto(server + "/")
    m.get_by_test_id("contacts").scroll_into_view_if_needed()
    expect(m.get_by_test_id("contact-row")).to_contain_text("가상음향 담당자")
    assert m.evaluate("document.documentElement.scrollWidth") <= 390, "가로 스크롤 생김"
    shot(m, "390_contacts.png", full=False)
    phone.close()
