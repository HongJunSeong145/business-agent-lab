"""에이전트: 근거 충분성, 인용 검증, 차단 규칙, 정합성 점검, 보드 제안, 루프(규칙 정책·가짜 LLM), 개인정보 가리기"""
from __future__ import annotations

import json
from types import SimpleNamespace as NS
from pathlib import Path

import pytest

from eval.run_agent import build_workspace, eval_scenarios, run_scenario
from kgb.agent import evidence as E
from kgb.agent.guards import MAX_STEPS, check
from kgb.agent.llm import ClaudePolicy
from kgb.agent.loop import run_agent
from kgb.agent.policy import RulePolicy
from kgb.agent.privacy import mask
from kgb.agent.tools import RunState, search_references, update_task_board, verify_quote
from kgb.agent.workspace import Task


@pytest.fixture(scope="module")
def ws_all():
    return build_workspace("2026-12-08", ["*"], [])


def test_mask_hides_personal_data():
    s = "연락처 010-1234-5678, 메일 kim.min@korea.ac.kr, 학번 2024123456, 계좌 110-123-456789, 이름: 김민수"
    m = mask(s)
    for leaked in ("010-1234-5678", "kim.min@korea.ac.kr", "2024123456", "110-123-456789", "김민수"):
        assert leaked not in m
    assert "11월 20일" in mask("행사는 11월 20일") and "2,400,000" in mask("2,400,000원")   # 날짜·금액은 그대로


def test_quote_check_is_whitespace_insensitive_and_rejects_made_up_text(ws_all):
    c = next(c for c in ws_all.chunks if "가람사운드(220만원) 선정" in c.text)
    assert verify_quote(ws_all, c.chunk_id, "가람사운드 (220만원)  선정")
    assert not verify_quote(ws_all, c.chunk_id, "누리음향(260만원) 선정")


def test_gate_blocks_question_whose_key_noun_is_absent(ws_all):
    st = RunState({"type": "question", "text": "축제 무대 공연 라인업은 누구야?", "project": "가을축제"})
    search_references(ws_all, st, "축제 무대 공연 라인업은 누구야?", "가을축제")
    assert not st.sufficiency.ok and "라인업" in st.sufficiency.missing_terms


def test_gate_requires_the_asked_form_of_answer(ws_all):
    # 관련 기록(잔액 보고 업무 지시)은 있지만 금액이 없다 → 충분하지 않음, 미정 근거로 남긴다
    st = RunState({"type": "question", "text": "지금 학생회비 잔액이 얼마 남았어?", "project": ""})
    search_references(ws_all, st, "지금 학생회비 잔액이 얼마 남았어?", "")
    assert not st.sufficiency.ok and "금액" in st.sufficiency.reason
    assert st.sufficiency.pending


def test_guard_blocks_recommend_without_evidence_and_with_fabricated_quote(ws_all):
    st = RunState({"type": "question", "text": "견적은 몇 곳?", "project": ""})
    item = {"items": [{"text": "견적 3곳", "evidence": []}]}
    assert "근거 부족" in check("recommend", item, st, ws_all)
    search_references(ws_all, st, "100만원 넘는 외부 용역은 견적을 몇 곳 받아야 해?", "")
    assert st.sufficiency.ok
    assert "근거가 없음" in check("recommend", item, st, ws_all)
    cid = next(iter(st.seen))
    fake = {"items": [{"text": "x", "evidence": [{"chunk_id": cid, "quote": "자료에 없는 문장을 지어냄"}]}]}
    assert "원문에 없음" in check("recommend", fake, st, ws_all)
    unseen = next(c.chunk_id for c in ws_all.chunks if c.chunk_id not in st.seen)
    assert "확인한 자료가 아님" in check("recommend", {"items": [{"text": "x", "evidence": [{"chunk_id": unseen, "quote": "x"}]}]}, st, ws_all)


def test_guard_blocks_repeat_and_non_terminal_last_step(ws_all):
    st = RunState({"type": "question", "text": "q", "project": ""})
    st.steps.append({"action": "search_references", "args": {"query": "q", "project": ""}, "status": "ok"})
    assert "반복" in check("search_references", {"query": "q", "project": ""}, st, ws_all)
    st.steps = [{"action": "abstain", "args": {}, "status": "blocked"}] * (MAX_STEPS - 1)
    assert "마지막 스텝" in check("check_consistency", {"project": "가을축제"}, st, ws_all)
    assert check("abstain", {"message": "m"}, st, ws_all) is None


def test_board_changes_are_proposals_only(ws_all):
    ws = build_workspace("2026-11-07", ["가을축제/*"], [{"title": "배치도", "department": "집행국", "due": "2026-11-24", "project": "가을축제"}])
    before = [t.as_dict() for t in ws.board]
    st = RunState({"type": "upload", "file": "x"})
    t = ws.board[0]
    r = update_task_board(ws, st, [{"op": "update", "task_id": t.id, "title": t.title, "department": "집행국", "due": "2026-11-17", "source_chunk_id": ""},
                                   {"op": "add", "task_id": "", "title": "출처 없는 일", "department": "기획국", "due": "", "source_chunk_id": "없는조각#1"}])
    assert [x.as_dict() for x in ws.board] == before                 # 보드는 그대로
    assert len(r.data["proposed"]) == 1 and r.data["proposed"][0]["status"] == "pending_approval"
    assert len(r.data["rejected"]) == 1                              # 근거 없는 추가는 제안조차 안 됨


def test_consistency_findings_on_festival(ws_all):
    from kgb.agent.checks import check_project
    found = {f.kind: f for f in check_project(ws_all.chunks, [], "가을축제", ws_all.today, ws_all.retriever.index, ws_all.projects)}
    assert "no_receipt" in found and "412,000" in found["no_receipt"].message
    over = [f for f in check_project(ws_all.chunks, [], "가을축제", ws_all.today) if f.kind == "overspend" and "무대" in f.message]
    assert over and "10% 이내" in over[0].message                     # 9.1%: 변경 품의 대상 아님 (세칙 제5조)
    assert "pumui_late" in found and "10/30" in found["pumui_late"].message   # 11/20 - 21일, 실제 송부 11/05
    assert "danunwi_ok" in found                                      # 공통으로 배정된 단운위 결과 보고도 찾는다
    for f in found.values():                                          # 모든 지적에 근거가 있고 인용이 원문과 맞다
        assert f.evidence and all(verify_quote(ws_all, c, q) for c, q in f.evidence if not c.startswith("board:"))


def test_after_event_rules_respect_post_event_work_and_today():
    """행사(11/20) 뒤 마감: 정산·결과보고는 원래 행사 뒤 일이라 지적하지 않고, 앞당길 기한은 오늘보다 앞일 수 없다"""
    from kgb.agent.checks import check_board
    board = [{"title": "푸드트럭·부스 배치도 확정", "department": "집행국", "due": "2026-11-24", "project": "가을축제"},
             {"title": "축제 정산서·결과보고서 제출", "department": "재정국", "due": "2026-12-04", "project": "가을축제"}]
    ws = build_workspace("2026-11-18", ["가을축제/*"], board)
    found = check_board(ws.chunks, ws.board, "가을축제", ws.today, ws.retriever.index)
    after = [f for f in found if f.kind == "after_event"]
    assert [f.board["title"] for f in after] == ["푸드트럭·부스 배치도 확정"]
    assert after[0].board["due"] >= "2026-11-18"                     # 11/17(이미 지남)로 제안하지 않음
    # 행사가 이미 끝났으면 '행사 뒤 마감' 지적 자체가 의미 없다
    ws2 = build_workspace("2026-11-22", ["가을축제/*"], board[:1])
    assert not [f for f in check_board(ws2.chunks, ws2.board, "가을축제", ws2.today) if f.kind == "after_event"]


def test_question_path_turns_board_fix_into_proposal():
    board = [{"title": "푸드트럭·부스 배치도 확정", "department": "집행국", "due": "2026-11-24", "project": "가을축제"}]
    ws = build_workspace("2026-11-18", ["가을축제/*"], board)
    st = run_agent(ws, {"type": "question", "project": "가을축제", "text": "이번 주에 뭐부터 해야 해?"}, RulePolicy())
    acts = [s["action"] for s in st.steps]
    assert "update_task_board" in acts and acts[-1] == "recommend"
    props = st.final["proposals"]
    assert props and props[0]["op"] == "update" and props[0]["due"] >= "2026-11-18"
    assert ws.board[0].due == "2026-11-24"                            # 승인 전에는 보드가 그대로


def test_quotes_are_original_text_not_rewritten_rows(ws_all):
    """표 행을 다시 쓴 조각('[업무 지시] …', '[집행내역] … 증빙: 없음')의 인용은 원문 행 그대로여야 한다"""
    rows = [c for c in ws_all.chunks if c.text != c.source and len(c.block_ids) == 1]
    assert rows
    for c in rows:
        assert not verify_quote(ws_all, c.chunk_id, c.text)          # 다시 쓴 글은 원문 인용으로 인정하지 않음
        assert E.quote_in_chunk(E.cite(c, c.text), c)                 # cite() 가 원문 행으로 바꿔 준다


def test_snack_settlement_within_budget():
    ws = build_workspace("2026-12-07", ["간식나눔/*"], [])
    from kgb.agent.checks import check_project
    from eval.corpus import DEMO
    ws.add_file(DEMO / "files" / "정산_꿀잠키트.xlsx")
    ws.assign_file("정산_꿀잠키트.xlsx")
    kinds = {f.kind: f for f in check_project(ws.chunks, [], "간식나눔", ws.today)}
    assert "total_ok" in kinds and "478,500" in kinds["total_ok"].message
    assert "total_over" not in kinds and "no_receipt" not in kinds


def test_rule_policy_scenarios_meet_ac4():
    lines: list[str] = []
    res = eval_scenarios(lines, live=False)
    assert min(res["scores"]) >= 8                                    # AC4: 10개 중 8개 이상


def test_every_recommendation_is_grounded():
    import json as _j
    from eval.run_agent import SCENARIOS
    for sc in _j.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]:
        r = run_scenario(sc, RulePolicy())
        if r["terminal"] == "recommend":
            for it in r["final"]["items"]:
                assert it["evidence"] and all(e["file"] and e["location"] and e["quote"] for e in it["evidence"])


# ── 가짜 Anthropic 클라이언트로 LLM 정책 경로 확인 (키·네트워크 없이) ─────────────────────
class FakeClient:
    def __init__(self, script):
        self.script, self.sent = list(script), []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.sent.append(json.loads(json.dumps(kw["messages"], default=lambda o: getattr(o, "__dict__", str(o)))))
        name, args = self.script.pop(0)
        block = NS(type="tool_use", name=name, input=args, id=f"tu_{len(self.sent)}")
        return NS(content=[block], stop_reason="tool_use", usage=NS(input_tokens=1, output_tokens=1))


def test_llm_policy_loop_with_fake_client_masks_and_feeds_back_blocks(ws_all):
    ws_all.board = [Task("연락처 010-9999-8888 로 전화", "사무국", "2026-12-20", "todo", "가을축제")]
    client = FakeClient([
        ("recommend", {"items": [{"text": "x", "evidence": []}], "reason": "바로 추천"}),        # 차단돼야 함
        ("search_references", {"query": "축제 무대 공연 라인업은 누구야?", "project": "가을축제", "reason": "근거 찾기"}),
        ("abstain", {"message": "라인업 자료 없음", "reason": "근거 부족"}),
    ])
    pol = ClaudePolicy(client=client)
    st = run_agent(ws_all, {"type": "question", "project": "가을축제", "text": "축제 무대 공연 라인업은 누구야?"}, pol)
    ws_all.board = []
    assert [s["status"] for s in st.steps] == ["blocked", "ok", "ok"] and st.final["type"] == "abstain"
    sent = json.dumps(client.sent, ensure_ascii=False)
    assert "010-9999-8888" not in sent                               # 관찰에 든 전화번호는 가려서 보냈다
    second_turn = client.sent[1][-1]["content"]
    assert second_turn[0]["type"] == "tool_result" and second_turn[0]["is_error"] is True


# ── 업무 도움 요청 (국서별 업무 공간) ──
def _task_run(today, board, text="", idx=0):
    ws = build_workspace(today, ["*"], board)
    st = run_agent(ws, {"type": "task", "task_id": ws.board[idx].id, "text": text}, RulePolicy())
    return ws, st


def test_task_source_must_be_same_department():
    """'축제 정산서·결과보고서 제출'(재정국)의 출처가 '홍보국 | 축제 포스터 시안 제출'로 잡히던 문제"""
    ws, st = _task_run("2026-11-30", [{"title": "축제 정산서·결과보고서 제출", "department": "재정국", "due": "2026-12-04", "project": "가을축제"}])
    src = st.seen[st.task_source]
    assert "재정국" in src and "홍보국" not in src


def test_task_source_found_in_common_agenda():
    """사업 이름 없는 안건(제12차 '푸드트럭 섭외에 관한 건')은 공통으로 배정됨 → 출처 찾기는 공통도 본다"""
    ws, st = _task_run("2026-11-18", [{"title": "푸드트럭 전기 사용량 확인·발전기 대여 검토", "department": "집행국",
                                       "due": "2026-11-10", "project": "가을축제"}])
    assert st.task_source and st.task_source.startswith("제12차")
    assert any("3kW" in it["text"] for it in st.final["items"])     # 전 기수 결과보고서의 교훈을 참고로 찾음


def test_task_without_text_is_not_treated_as_question():
    """요청 없이 연 '학생회비 잔액 보고' 업무 → 담당자에게 그 보고 결과를 요구하지 않고 업무가 나온 결정을 보여 줌"""
    ws, st = _task_run("2026-11-25", [{"title": "학생회비 잔액 보고", "department": "재정국", "due": "2026-12-01", "project": None}])
    assert st.final["type"] == "recommend"
    assert any("12월 1일(화)까지 보고" in it["text"] for it in st.final["items"])
    for it in st.final["items"]:                                     # 모든 항목이 원문 인용으로 뒷받침됨
        assert all(verify_quote(ws, e["chunk_id"], e["quote"]) for e in it["evidence"])


def test_task_request_is_judged_on_the_request_not_the_title():
    """업무 출처가 있어도 요청 자체의 근거가 없으면 답하지 않는다 (제목을 섞으면 출처 조각이 늘 걸림)"""
    _, st = _task_run("2026-11-18", [{"title": "푸드트럭·부스 배치도 확정", "department": "집행국", "due": "2026-11-24", "project": "가을축제"}],
                      "무대 공연 라인업은 누구야?")
    assert st.final["type"] == "abstain" and "라인업" in st.final["message"]


def test_task_findings_are_filtered_to_the_task():
    from kgb.agent.checks import Finding, findings_for_task
    fs = [Finding("no_receipt", "warn", "증빙 없음", []), Finding("pumui_late", "warn", "품의 늦음", []),
          Finding("due_soon", "info", "'음향 리허설'(사무국) 이번 주 마감", [])]
    assert [f.kind for f in findings_for_task(fs, "축제 정산서·결과보고서 제출")] == ["no_receipt"]
    assert [f.kind for f in findings_for_task(fs, "교비 품의 공문 송부")] == ["pumui_late"]
    assert [f.kind for f in findings_for_task(fs, "음향 리허설")] == ["due_soon"]


def test_rule_policy_does_not_repeat_a_blocked_action(ws_all):
    """차단된 행동을 다시 고르면 같은 행동을 반복하지 않고 이유를 남기고 끝낸다 (6스텝 강제 종료까지 가지 않음)"""
    from kgb.agent.policy import Decision
    class Stubborn(RulePolicy):
        def _question(self, ws, state):
            return Decision("recommend", {"items": [{"text": "x", "evidence": []}]}, "고집")
    st = run_agent(ws_all, {"type": "question", "project": "", "text": "아무거나"}, Stubborn())
    assert [s["status"] for s in st.steps] == ["blocked", "ok"] and st.final["type"] == "abstain"


def test_tasks_come_out_of_minutes_written_in_other_layouts():
    """앞으로 올라올 회의록이 데모 양식이라는 보장이 없다: 로마 숫자 없는 안건, '업무 분장' 표(12/10), 글머리 '[홍보국] … (~12/16)'.
    고치기 전 0/10 → 10/10. 정답은 사람이 읽고 적은 tests/fixtures/minutes_variants/expected.json"""
    from datetime import date
    from pathlib import Path

    from kgb.agent.tools import extract_tasks
    from kgb.agent.workspace import Workspace
    d = Path(__file__).parents[1] / "fixtures" / "minutes_variants"
    for name, want in json.loads((d / "expected.json").read_text()).items():
        ws = Workspace(date(2026, 12, 1), {})
        ws.add_file(d / name)
        got = [(t["department"], t["due"], t["title"]) for t in extract_tasks(ws, RunState({"type": "upload", "file": name}), name).data["tasks"]]
        assert len(got) == len(want), (name, got)
        for dept, due, word in want:
            assert any(g[0] == dept and g[1] == due and word in g[2] for g in got), (name, dept, due, got)
        assert not any("까지" in g[2] or "~" in g[2] for g in got)          # 제목에 기한 표현을 남기지 않음


def test_due_dates_in_other_formats_and_new_year():
    from kgb.ingest.chunk import find_due_dates
    assert find_due_dates("(~12/16)", 2026, until_only=True) == ["2026-12-16"]
    assert find_due_dates("1/5까지 제출", 2026, until_only=True, after="2026-12-10") == ["2027-01-05"]   # 12월 회의의 1월 기한
    assert find_due_dates("12월 22일 행사", 2026, until_only=True) == []                                # 행사일은 기한 아님
    assert find_due_dates("2026/12/10 작성", 2026) == []                                                # 연도가 붙은 날짜를 12/10 으로 오인 안 함


# ── Claude 가 원문을 읽고 할 일·회의 요약 (가짜 클라이언트: 키·네트워크 없이 코드의 검사를 확인) ─────────
FREE = Path(__file__).parents[1] / "fixtures" / "minutes_freeform"
F3 = "자유서술3_혼합형_회의록_20261211.txt"


def _free_ws(name=F3, today="2026-12-12", board=()):
    from datetime import date
    from kgb.agent.workspace import Workspace
    ws = Workspace(date.fromisoformat(today), {})
    ws.add_file(FREE / name)
    ws.board = list(board)
    return ws, ws.file_chunks(name)[0].chunk_id


def test_claude_reads_free_form_minutes_and_only_grounded_tasks_and_summary_get_through():
    ws, cid = _free_ws(board=[Task("송별회 포스터 게시", "홍보국", "2026-12-17", "todo", None)])
    add = lambda title, dept, due, quote: {"op": "add", "task_id": "", "title": title, "department": dept, "due": due,
                                           "source_chunk_id": cid, "quote": quote}
    client = FakeClient([
        ("read_document", {"filename": F3, "reason": "회의록이 올라옴 → 원문부터"}),
        ("update_task_board", {"changes": [
            add("라운지 대관 신청서 제출", "집행국", "2026-12-14", "집행국: 라운지 대관 신청서를 다음 주 월요일까지 학생지원팀에 제출."),
            add("진행 대본 작성", "기획국", "2026-12-16", "진행 대본은 기획국 [이름 가림] 국장이 12월 16일까지 쓰기로 함."),   # 가린 이름 그대로 인용
            add("가능 예산 확인", "재정국", "", "재정국이 쓸 수 있는 금액이 얼마인지만 미리 알아보기로 함"),             # 기한 없음
            add("무대 섭외", "집행국", "2026-12-15", "집행국이 무대를 섭외하기로 함"),                                   # 원문에 없음 → 거절
            add("포스터 올리기", "홍보국", "2026-12-17", "홍보 포스터는 홍보국이 12/17(목)까지 올리기로."),              # 보드에 있음 → 거절
            add("기념품 주문", "총무부", "2026-12-20", "사무국이 맡기로 했던 기념품 주문은"),                             # 없는 부서 → 거절
            add("명단 정리", "사무국", "12월 20일", "작성 사무국원(가상)"),                                             # 날짜 형식 → 거절
        ], "reason": "결정된 할 일을 보드에 제안"}),
        ("recommend", {"items": [{"text": "집행국은 월요일까지 대관 신청서 제출", "evidence": [
                           {"chunk_id": cid, "quote": "라운지 대관 신청서를 다음 주 월요일까지 학생지원팀에 제출"}]}],
                       "summary": [{"kind": "미정", "text": "기념품 주문은 예산이 정해진 뒤로", "chunk_id": cid, "quote": "기념품 주문은 예산이 정해진 뒤로 미룸"},
                                   {"kind": "결정", "text": "송별회 12/23 저녁", "chunk_id": cid, "quote": "송별회는 12월 23일(수) 저녁"}],
                       "reason": "정리"}),
    ])
    st = run_agent(ws, {"type": "upload", "file": F3}, ClaudePolicy(client=client))
    assert [s["action"] for s in st.steps] == ["read_document", "update_task_board", "recommend"]
    assert [(p["department"], p["due"]) for p in st.proposals] == [("집행국", "2026-12-14"), ("기획국", "2026-12-16"), ("재정국", "")]
    rejected = st.steps[1]["result"]
    assert "거절 4건" in rejected
    assert [s["kind"] for s in st.final["summary"]] == ["미정", "결정"] and st.final["summary"][0]["evidence"][0]["quote"]
    sent = json.dumps(client.sent, ensure_ascii=False)
    assert "김가온" not in sent and "[이름 가림]" in sent                 # 원문의 이름은 가려서 보냈다
    assert "2026-12-14(월)" in sent                                        # 상대 날짜를 계산할 달력을 줬다


def test_claude_summary_with_a_made_up_quote_is_blocked():
    ws, cid = _free_ws()
    client = FakeClient([
        ("read_document", {"filename": F3, "reason": "원문"}),
        ("recommend", {"items": [{"text": "대관", "evidence": [{"chunk_id": cid, "quote": "라운지 대관 신청서를 다음 주 월요일까지"}]}],
                       "summary": [{"kind": "결정", "text": "회비 인상", "chunk_id": cid, "quote": "학생회비를 2만 원으로 올리기로 함"}],
                       "reason": "정리"}),
        ("abstain", {"message": "요약 근거를 다시 확인해야 함", "reason": "차단됨"}),
    ])
    st = run_agent(ws, {"type": "upload", "file": F3}, ClaudePolicy(client=client))
    assert st.steps[1]["status"] == "blocked" and "요약 1번의 인용문" in st.steps[1]["result"]
    assert st.final["type"] == "abstain"


def test_rule_policy_still_finds_nothing_in_free_form_minutes():
    """기준선 기록: 규칙 정책은 양식 없는 회의록에서 할 일을 뽑지 못한다 (eval/run_minutes.py 의 규칙 0/11)"""
    for name, today in [(F3, "2026-12-12")]:
        ws, _ = _free_ws(name, today)
        st = run_agent(ws, {"type": "upload", "file": name}, RulePolicy())
        assert not st.proposals


def test_masking_keeps_dates_and_hides_names_next_to_titles():
    s = mask("오늘 2026-12-12(토), 기한 2026-12-04 · 계좌 1002-345-678901 · 기획국 김가온 국장이 대본 · 회장 박서준이 처리 · 홍보국 국장 회의")
    assert "2026-12-12" in s and "2026-12-04" in s                    # 날짜는 계좌가 아님 (가리면 기한 계산 불가)
    assert "1002-345-678901" not in s and "345-678" not in s
    assert "김가온" not in s and "박서준" not in s and "홍보국 국장" in s


# ── Claude 가 뇌: 근거 충분성·사업 배정·종류도 Claude 가 판단, 코드는 인용만 검사 ─────────────────────
def _question_ws():
    ws, cid = _free_ws()
    return ws, cid


def test_claude_judges_sufficiency_but_every_quote_is_still_checked():
    ws, cid = _question_ws()
    q = "졸업생 행사 장소 잡는 건 어떻게 됐어?"          # 말을 바꾼 질문: 낱말 겹침 판정은 '근거 없음'(0.06)인데 원문에 답이 있음
    ok = ("recommend", {"items": [{"text": "집행국이 12/14(월)까지 라운지 대관 신청서 제출",
                                   "evidence": [{"chunk_id": cid, "quote": "집행국: 라운지 대관 신청서를 다음 주 월요일까지 학생지원팀에 제출."}]}],
                        "summary": [], "reason": "원문에 답이 있음"})
    made_up = ("recommend", {"items": [{"text": "사무국이 대관", "evidence": [{"chunk_id": cid, "quote": "사무국이 대관 신청을 맡기로 함"}]}],
                             "summary": [], "reason": "x"})
    # 검색 전 추천 → 차단 / 지어낸 인용 → 차단 / 원문 인용 → 통과 (낱말 겹침 판정과 상관없이)
    client = FakeClient([ok, ("search_references", {"query": q, "project": "", "reason": "근거 찾기"}), made_up, ok])
    st = run_agent(ws, {"type": "question", "project": "", "text": q}, ClaudePolicy(client=client))
    assert [s["status"] for s in st.steps] == ["blocked", "ok", "blocked", "ok"] and st.final["type"] == "recommend"
    assert "아무 자료도 보지 않음" in st.steps[0]["result"] and "원문에 없음" in st.steps[2]["result"]
    assert not st.sufficiency.ok and "Claude 가 원문을 읽고" in st.final["judged"]   # 규칙 정책이면 막혔을 답 — 화면에 밝힘


def test_rule_policy_keeps_the_sufficiency_gate():
    from kgb.agent.tools import RunState
    st = RunState({"type": "question", "text": "x"})
    st.seen["a#1"] = "q"
    assert st.brain == "rule" and not st.grounded                   # 규칙 정책은 낱말 겹침 판정을 그대로 지킨다
    st.brain = "llm"
    assert st.grounded


def test_claude_assigns_the_project_and_suggests_the_type_and_gets_more_steps():
    from datetime import date
    from kgb.agent.workspace import Workspace
    ws = Workspace(date(2026, 12, 12), {"송별회": "졸업생 송별회", "간식나눔": "간식 나눔"})
    ws.add_file(FREE / F3)
    client = FakeClient([
        ("assign_group", {"filename": F3, "project": "없는사업", "doc_type": "", "reason": "x"}),
        ("assign_group", {"filename": F3, "project": "간식나눔", "doc_type": "plan", "reason": "원문을 읽고 판단"}),
        ("read_document", {"filename": F3, "reason": "원문"}),
        ("abstain", {"message": "끝", "reason": "테스트"}),
    ])
    pol = ClaudePolicy(client=client)
    st = run_agent(ws, {"type": "upload", "file": F3}, pol)
    assert "없는 사업" in st.steps[0]["result"]
    assert ws.files[F3].project == "간식나눔" and "원문을 읽고 판단" in ws.files[F3].assign_reason
    assert all(c.project == "간식나눔" for c in ws.file_chunks(F3))   # 검색 범위도 따라감
    assert st.type_hint == {"filename": F3, "doc_type": "plan", "was": "minutes"}
    assert pol.max_steps == 8 and st.max_steps == 8 and "남은 스텝 8" in client.sent[0][0]["content"][0]["text"]


def test_a_tool_call_cut_off_at_the_token_limit_is_not_run(ws_all):
    class Cut(FakeClient):
        def _create(self, **kw):
            r = super()._create(**kw)
            if len(self.sent) == 1:
                r.stop_reason = "max_tokens"
            return r
    client = Cut([("update_task_board", {"changes": [{"op": "add"}], "reason": "잘림"}),
                  ("abstain", {"message": "다시", "reason": "짧게"})])
    st = run_agent(ws_all, {"type": "question", "project": "", "text": "x"}, ClaudePolicy(client=client))
    assert [s["action"] for s in st.steps] == ["abstain"]          # 잘린 호출은 실행하지 않고 다시 묻는다
    assert "잘렸습니다" in json.dumps(client.sent[1], ensure_ascii=False)


# ── 업무 제작 요청 (write_draft) ──
M14 = "제14차_정기회의록_20261117.docx"


def _make_ws():
    from kgb.agent.checks import task_source
    ws = build_workspace("2026-11-18", ["*"], [{"title": "간식 나눔 카드뉴스 게시", "department": "홍보국", "due": "2026-12-02", "project": "간식나눔"}])
    t = ws.board[0]
    src = task_source(ws.retriever.index, ws.chunks, t)
    day = next(c for c in ws.file_chunks(M14) if "12월 9일(수) 12:00" in c.text)
    return ws, t, src, day


CARDS = [{"title": "기말고사 간식 나눔 '꿀잠 키트'", "lines": ["시험 기간, 학생회가 간식을 준비했어요!"]},
         {"title": "언제·어디서", "lines": ["12월 9일(수) 12:00부터 소진 시까지", "데모관 1층 로비"]},
         {"title": "어떻게 받나요", "lines": ["120인분 · 1인 1개", "학생증 확인", "문의: [확인 필요: 문의 창구]"]}]


def test_claude_writes_a_grounded_draft_and_a_made_up_number_is_blocked():
    ws, t, src, day = _make_ws()
    ev = [{"chunk_id": src[0], "quote": src[1]}, {"chunk_id": day.chunk_id, "quote": "12월 9일(수) 12:00부터 소진 시까지 데모관 1층 로비에서 간식 키트 배부"}]
    bad_cards = [dict(c) for c in CARDS]
    bad_cards[2] = {"title": "어떻게 받나요", "lines": ["150인분, 1인 3,000원 상당"]}
    client = FakeClient([
        ("read_document", {"filename": M14, "reason": "업무가 나온 회의록을 먼저 읽음"}),
        ("write_draft", {"title": "꿀잠 키트 안내", "kind": "공지문", "body": "간식 나눔 안내", "cards": [],
                         "evidence": ev, "missing": [], "reason": "공지로"}),                         # 카드뉴스를 달랬는데 공지문 → 차단
        ("write_draft", {"title": "꿀잠 키트 카드뉴스", "kind": "카드뉴스", "body": "캡션", "cards": bad_cards,
                         "evidence": ev, "missing": [], "reason": "초안"}),                            # 원문에 없는 숫자 → 차단
        ("write_draft", {"title": "꿀잠 키트 카드뉴스", "kind": "카드뉴스", "body": "시험 기간 간식 나눔! 자세한 건 카드에서", "cards": CARDS,
                         "evidence": ev, "missing": ["문의 창구"], "reason": "숫자를 원문 값으로 고침"}),
    ])
    st = run_agent(ws, {"type": "task", "task_id": t.id, "text": "카드뉴스 만들어 줘", "mode": "make"}, ClaudePolicy(client=client))
    assert [s["status"] for s in st.steps] == ["ok", "blocked", "blocked", "ok"]
    assert "카드뉴스" in st.steps[1]["result"]
    assert "150" in st.steps[2]["result"] and "3,000" in st.steps[2]["result"] and "[확인 필요" in st.steps[2]["result"]
    f = st.final
    assert f["type"] == "draft" and f["kind"] == "카드뉴스" and len(f["cards"]) == 3 and f["missing"] == ["문의 창구"]
    assert f["cards"][2]["lines"][0] == "120인분 · 1인 1개"
    assert {e["file"] for e in f["evidence"]} == {M14}
    obs = client.sent[0][0]["content"][0]["text"]
    assert "제작 요청" in obs and "만들 것: 카드뉴스" in obs          # 관찰에 제작 요청과 만들 종류를 알렸다


def test_draft_needs_a_make_request_and_real_quotes():
    ws, t, src, day = _make_ws()
    st = RunState({"type": "task", "task_id": t.id, "text": "공지문 만들어 줘", "mode": "make"}, brain="llm")
    st.seen[src[0]] = src[1]
    args = {"title": "x", "kind": "공지문", "body": "간식 나눔", "cards": [], "missing": []}
    assert check("write_draft", {**args, "evidence": []}, st, ws).startswith("초안이 기대는 원문 근거가 없음")
    assert "원문에 없음" in check("write_draft", {**args, "evidence": [{"chunk_id": src[0], "quote": "학생회비 2만 원 인상"}]}, st, ws)
    assert "확인한 자료가 아님" in check("write_draft", {**args, "evidence": [{"chunk_id": day.chunk_id, "quote": "간식 키트 배부"}]}, st, ws)
    assert check("write_draft", {**args, "evidence": [{"chunk_id": src[0], "quote": src[1]}]}, st, ws) is None
    ok_ev = [{"chunk_id": src[0], "quote": src[1]}]
    st.trigger = {"type": "task", "task_id": t.id, "text": "기획안 써 줘", "mode": "make"}            # 기획안을 달라면 기획안 항목까지
    assert "요청한 결과물은 기획안" in check("write_draft", {**args, "evidence": ok_ev}, st, ws)
    assert "필요한 항목" in check("write_draft", {**args, "kind": "기획안", "evidence": ok_ev}, st, ws)
    st.trigger = {"type": "task", "task_id": t.id, "text": "근거 알려 줘"}                     # 제작 요청이 아니면 초안 금지
    assert "제작 요청에서만" in check("write_draft", {**args, "evidence": [{"chunk_id": src[0], "quote": src[1]}]}, st, ws)


def test_each_kind_must_come_out_in_its_own_form():
    """카드뉴스는 카드뉴스로, 기획안은 기획안 항목으로, 예결산안·증빙은 표로 — 요청한 종류·형식이 아니면 거절"""
    from kgb.agent.tools import requested_kinds, structure_problem
    assert requested_kinds({"text": "기획안 만들어 줘"}) == ["기획안"]
    assert requested_kinds({"text": "집행 메뉴얼 써 줘"}) == ["집행 매뉴얼"]
    assert requested_kinds({"text": "3분기 예결산안 작성해 주세요"}) == ["예결산안"]
    assert requested_kinds({"text": "영수증 증빙 정리해 줘"}) == ["증빙 정리표"]
    assert requested_kinds({"text": "결과보고서 만들어 줘"}) == ["결과보고서"]
    assert requested_kinds({"text": "만들어 줘"}, "수요 조사 홍보 포스터·카드뉴스 제작") == ["카드뉴스"]   # 문구가 없으면 업무 제목
    assert requested_kinds({"text": "만들어 줘"}, "견적 받기") == []
    assert "3~10장" in structure_problem("카드뉴스", "", CARDS[:2])
    assert structure_problem("카드뉴스", "", CARDS) is None
    plan = "## 목적\n가\n## 일시·장소\n나\n## 예산\n| 항목 | 금액 |\n## 역할 분담\n라"
    assert structure_problem("기획안", plan, []) is None
    assert "예산" in structure_problem("기획안", plan.replace("## 예산", "## 비용"), [])
    manual = "## 사전 준비\n- 공지\n## 당일 진행 순서\n1. 개방\n## 역할 분담\n집행국\n## 비상 상황\n열쇠 분실"
    assert structure_problem("집행 매뉴얼", manual, []) is None
    assert "표" in structure_problem("예결산안", "## 수입\n없음\n## 지출\n없음\n## 합계\n0", [])
    report = "## 개요\n가\n## 진행 결과\n나\n## 예산 집행\n| a | b |\n## 평가·개선점\n다"
    assert structure_problem("결과보고서", report, []) is None


def test_totals_of_source_amounts_are_not_invented_but_other_numbers_are():
    from kgb.agent.tools import invented_numbers
    allowed = {"350000", "120000", "80000", "12", "24", "2026"}
    body = "| 간식 | 350,000 |\n| 현수막 | 120,000 |\n| 합계 | 470,000 |\n| 잔액 | 230,000 |"
    assert invented_numbers(body, allowed) == []                                 # 합계·차는 계산값
    assert invented_numbers(body + "\n| 기타 | 55,000 |", allowed) == ["55,000"]
    assert invented_numbers("참가 150명", allowed) == ["150"]                    # 작은 수는 합으로 맞추지 않는다(12+24+… 금지)


def test_cards_can_arrive_as_one_string_per_slide():
    from kgb.agent.tools import norm_cards, structure_problem
    raw = ["1장. 꿀잠 키트\n시험 기간 간식", "언제\n12월 9일(수)", "어디서\n데모관 1층 로비"]
    assert norm_cards(raw)[0] == {"title": "꿀잠 키트", "lines": ["시험 기간 간식"]}
    assert structure_problem("카드뉴스", "", raw) is None and "3~10장" in structure_problem("카드뉴스", "", raw[:2])


def test_a_rejected_tool_schema_retries_without_strict_and_bad_args_are_not_run():
    """12-20 라이브: 스키마를 바꾼 뒤 API 가 400(BadRequest) → 규칙 정책으로 떨어져 '키가 필요하다'는 답이 나갔다.
    이제 한 번은 엄격 모드 없이 다시 묻고, 그때 인자가 빠진 호출은 실행하지 않고 되묻는다"""
    ws, t, src, day = _make_ws()

    class BadRequestError(Exception):
        pass

    class Picky(FakeClient):
        def __init__(self, script):
            super().__init__(script)
            self.strict_seen = []

        def _create(self, **kw):
            strict = any(x.get("strict") for x in kw["tools"])
            self.strict_seen.append(strict)
            if strict:
                raise BadRequestError("tools.7.custom: schema too complex")
            return super()._create(**kw)

    ev = [{"chunk_id": src[0], "quote": src[1]}]
    client = Picky([("write_draft", {"title": "꿀잠 키트", "reason": "인자 빠짐"}),
                    ("write_draft", {"title": "꿀잠 키트 카드뉴스", "kind": "카드뉴스", "body": "", "missing": [], "evidence": ev,
                                     "cards": ["꿀잠 키트\n시험 기간 간식", "언제\n12월 9일(수)", "받는 법\n학생증 확인"], "reason": "다시"})])
    pol = ClaudePolicy(client=client)
    st = run_agent(ws, {"type": "task", "task_id": t.id, "text": "카드뉴스 만들어 줘", "mode": "make"}, pol)
    assert client.strict_seen[:2] == [True, False] and "schema too complex" in pol.strict_error
    assert [s["status"] for s in st.steps] == ["blocked", "ok"]
    assert st.final["kind"] == "카드뉴스" and st.final["cards"][2] == {"title": "받는 법", "lines": ["학생증 확인"]}


def test_rule_policy_says_plainly_it_cannot_write_a_draft():
    ws, t, _, _ = _make_ws()
    st = run_agent(ws, {"type": "task", "task_id": t.id, "text": "", "mode": "make"}, RulePolicy())
    assert st.final["type"] == "abstain" and "Claude 연결" in st.final["message"] and len(st.steps) == 1


def test_make_requests_are_told_apart_from_questions():
    from kgb.agent.tools import wants_draft
    for t in ["지금 홍보국에서 해야하는 작업물, 직접 만들어주세요", "카드뉴스 문구 만들어 줘", "설문 선택지 짜 줘",
              "공지문 작성해 주세요", "메일 써 줘", "포스터 제작해 주십시오"]:
        assert wants_draft(t), t
    for t in ["견적은 몇 곳 받아야 해?", "포스터는 어떻게 만들어야 해?", "누가 작성했어?", ""]:
        assert not wants_draft(t), t


def test_list_numbers_are_not_treated_as_invented_values():
    from kgb.agent.tools import invented_numbers
    body = "1. 개강총회\n10. 기타(직접 입력)\n문항 11) 자유 의견\n참가비 15,000원\n[확인 필요: 상금 25만원]"
    assert invented_numbers(body, {"1"}) == ["15,000"]
