"""
행동 차단 규칙 (정책이 무엇을 고르든 코드가 지킨다)

하는 일: 정책(규칙·LLM)이 고른 행동을 실행 전에 검사한다. 걸리면 실행하지 않고 이유를 돌려준다.
    1) 스텝 한도(MAX_STEPS)와 반복 금지: 같은 행동·같은 인자 반복 금지, 한 행동은 최대 2번
    2) 마지막 스텝에서는 끝내는 행동(recommend·request_missing_info·abstain)만
    4) write_draft: 업무 제작 요청에서만. 근거 1개 이상(본 조각 + 원문 인용), 본문의 숫자(금액·인원·날짜)는 근거에 있는 것만
    3) recommend: 근거 충분성 판정을 통과했거나 근거 있는 점검 결과·보드 제안이 있어야 함(sufficiency gate)
       각 항목에 근거가 1개 이상, 근거는 이번 작업에서 실제로 본 조각, 인용문은 그 원문에 실제로 있어야 함
입력: Decision, RunState, Workspace
출력: None(통과) 또는 차단 이유 문자열
"""
from __future__ import annotations

import json

from .tools import card_text, requested_kinds, structure_problem, DRAFT_KINDS, RUNNERS, SUMMARY_KINDS, TERMINAL, RunState, invented_numbers, is_make, source_numbers, verify_quote
from .workspace import Workspace

MAX_STEPS = 6
MAX_SAME_ACTION = 2


def args_key(action: str, args: dict) -> str:
    return action + json.dumps({k: v for k, v in args.items() if k != "reason"}, ensure_ascii=False, sort_keys=True)


def check(action: str, args: dict, state: RunState, ws: Workspace) -> str | None:
    if action not in RUNNERS:
        return f"알 수 없는 행동 '{action}'"
    step_no = len(state.steps) + 1
    if step_no >= state.max_steps and action not in TERMINAL:
        return f"마지막 스텝({state.max_steps})에서는 recommend·request_missing_info·abstain 중 하나만 고를 수 있음"
    done = [s for s in state.steps if s["status"] == "ok"]
    if any(args_key(s["action"], s["args"]) == args_key(action, args) for s in done):
        return "같은 행동을 같은 인자로 반복할 수 없음 — 이미 받은 결과를 쓰거나 다른 행동을 고를 것"
    if sum(s["action"] == action for s in done) >= MAX_SAME_ACTION:
        return f"'{action}'은 이미 {MAX_SAME_ACTION}번 했음"
    if action == "recommend":
        return _check_recommend(args, state, ws)
    if action == "write_draft":
        return _check_draft(args, state, ws)
    if action == "request_missing_info" and not args.get("missing"):
        return "무엇이 빠졌는지(missing)를 하나 이상 적어야 함"
    return None


def _check_recommend(args: dict, state: RunState, ws: Workspace) -> str | None:
    if not state.grounded:
        why = (state.sufficiency.reason if state.sufficiency else "아직 근거를 찾지 않음") if state.brain == "rule" else "아직 아무 자료도 보지 않음"
        return f"근거 부족으로 recommend 차단 ({why}). request_missing_info 또는 abstain 을 고를 것"
    items = args.get("items") or []
    if not items:
        return "추천 항목이 비어 있음"
    if all(state.feedback.reason(it) for it in items):
        return ("추천 항목이 모두 이전 피드백('이미 했음' 또는 이 맥락의 '관련 없음')으로 빠짐 — "
                "다른 근거를 찾거나, 새로 권할 것이 없다고 abstain 할 것")
    for i, s in enumerate(args.get("summary") or [], 1):           # 회의 요약도 원문에 있는 것만
        cid, quote = s.get("chunk_id", ""), s.get("quote", "")
        if s.get("kind") not in SUMMARY_KINDS:
            return f"요약 {i}번의 종류는 {'·'.join(SUMMARY_KINDS)} 중 하나"
        if cid not in state.seen:
            return f"요약 {i}번의 근거 '{cid}'는 이번 작업에서 확인한 자료가 아님"
        if not verify_quote(ws, cid, quote):
            return f"요약 {i}번의 인용문이 '{cid}' 원문에 없음: \"{quote[:40]}\" — 원문 그대로 옮길 것"
    for i, it in enumerate(items, 1):
        ev = it.get("evidence") or []
        if not ev:
            return f"{i}번 항목에 근거가 없음 — 근거 없는 추천은 낼 수 없음"
        for e in ev:
            cid, quote = e.get("chunk_id", ""), e.get("quote", "")
            if cid not in state.seen:
                return f"{i}번 항목의 근거 '{cid}'는 이번 작업에서 확인한 자료가 아님"
            if not verify_quote(ws, cid, quote):
                return f"{i}번 항목의 인용문이 '{cid}' 원문에 없음: \"{quote[:40]}\" — 원문 그대로 옮길 것"
    return None


def _check_draft(args: dict, state: RunState, ws: Workspace) -> str | None:
    if not is_make(state.trigger):
        return "write_draft 는 업무 화면의 제작 요청에서만 쓸 수 있음 — recommend 로 답할 것"
    if not (args.get("title") or "").strip() or not ((args.get("body") or "").strip() or args.get("cards")):
        return "초안 제목과 본문이 비어 있음"
    if args.get("kind") not in DRAFT_KINDS:
        return f"초안 종류는 {', '.join(DRAFT_KINDS)} 중 하나"
    ev = args.get("evidence") or []
    if not ev:
        return "초안이 기대는 원문 근거가 없음 — 업무가 나온 곳이나 찾은 자료를 인용할 것"
    for e in ev:
        cid, quote = e.get("chunk_id", ""), e.get("quote", "")
        if cid not in state.seen:
            return f"근거 '{cid}'는 이번 작업에서 확인한 자료가 아님"
        if not verify_quote(ws, cid, quote):
            return f"인용문이 '{cid}' 원문에 없음: \"{quote[:40]}\" — 원문 그대로 옮길 것"
    task = ws.task(state.trigger.get("task_id", "")) if state.trigger.get("task_id") else None
    want = requested_kinds(state.trigger, task.title if task else "")
    if want and args["kind"] not in want:
        return f"요청한 결과물은 {' 또는 '.join(want)} — kind 를 그것으로 하고 그 형식대로 만들 것 (지금 '{args['kind']}')"
    prob = structure_problem(args["kind"], args.get("body") or "", args.get("cards") or [])
    if prob:
        return prob
    bad = invented_numbers((args.get("body") or "") + "\n" + card_text(args.get("cards") or []), source_numbers(ws, state))
    if bad:
        return (f"초안의 숫자 {', '.join(bad[:5])} 가 본 원문 어디에도 없음 — 원문에 있는 값만 쓰고, "
                "모르는 금액·인원·날짜는 '[확인 필요: 무엇]'으로 비울 것")
    return None
