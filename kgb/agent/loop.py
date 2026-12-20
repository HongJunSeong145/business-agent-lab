"""
에이전트 루프: 관찰 → 선택(이유) → 차단 규칙 검사 → 실행 → 관찰 … → recommend / request_missing_info / abstain

하는 일: 트리거(파일 업로드, 질문, 업무 도움 요청) 하나를 받아 최대 MAX_STEPS 스텝 동안 정책이 행동을 고르게 한다.
    모든 스텝을 결정 기록(trace)으로 남긴다: 관찰 요약, 행동, 인자, 이유, 결과, 차단 여부, 걸린 시간.
    한도 안에 끝내지 못하면 abstain 으로 끝낸다(근거 없는 결론을 내지 않음).
입력: Workspace, 트리거 dict, 정책(RulePolicy 또는 ClaudePolicy)
출력: RunState (steps=결정 기록, final=최종 결과, proposals=보드 변경 제안)
"""
from __future__ import annotations

import time
from datetime import date, timedelta

from . import feedback as fb
from . import guards
from .checks import task_source
from .tools import RUNNERS, TERMINAL, RunState, requested_kinds
from .workspace import Workspace

_TYPE_KO = {"minutes": "회의록", "plan": "기획안", "settlement": "정산서", "report": "결과보고서", "rule": "세칙", "budget": "예산서",
            "manual": "집행 매뉴얼", "promo": "홍보자료", "other": "기타"}


def _with_weekday(iso: str | None) -> str:
    try:
        return f"{iso}({'월화수목금토일'[date.fromisoformat(iso).weekday()]})"
    except (TypeError, ValueError):
        return str(iso)


def observe(ws: Workspace, state: RunState) -> str:
    """정책에게 보여 줄 관찰. LLM 정책은 이 글을 그대로(개인정보를 가린 뒤) 받는다"""
    t = state.trigger
    left = state.max_steps - len(state.steps)
    lines = [f"[관찰] 오늘 {_with_weekday(ws.today.isoformat())} · 남은 스텝 {left}" + (" (이번이 마지막: 끝내는 행동만 가능)" if left == 1 else "")]
    if t["type"] == "upload":
        f = ws.files[t["file"]]
        lines.append(f"트리거: 파일 업로드 '{f.filename}' — {_TYPE_KO.get(f.doc_type, f.doc_type)}, 문서 날짜 {_with_weekday(f.doc_date)}, "
                     f"조각 {f.n_chunks}개, 사업: {f.project or '미배정'}")
        project = f.project
    elif t["type"] == "task":
        task = ws.task(t["task_id"])
        project = task.project if task else ""
        text = (t.get("text") or "").strip()
        lines.append(f"트리거: 업무 도움 요청 — {t['task_id']} " + (
            f"[{task.project}] {task.title} · {task.department} · 기한 {task.due} · {task.status}" if task else "(보드에 없는 업무)")
            + (" · 제작 요청: " + (f"\"{text}\"" if text else "이 업무의 결과물") + " — 근거를 읽고 write_draft 로 초안을 낸다"
               + (f" · 만들 것: {' 또는 '.join(want)}" if (want := requested_kinds(t, task.title if task else "")) else "")
               if t.get("mode") == "make" else
               f" · 요청: \"{text}\"" if text else " · 요청 문구 없음: 이 업무를 하는 데 필요한 근거·주의점·참고 자료"))
        src = next(((cid, q) for cid, q in state.seen.items() if state.task_source == cid), None)
        lines.append(f"이 업무가 나온 곳: {src[0]} \"{src[1]}\"" if src else "이 업무가 나온 곳: 찾지 못함")
        ctx = t.get("context") or {}
        if ctx.get("checklist"):
            left_items = [c["text"] for c in ctx["checklist"] if not c["done"]]
            lines.append(f"진행 상황: 체크리스트 {len(ctx['checklist']) - len(left_items)}/{len(ctx['checklist'])} 완료"
                         + (" — 남은 것: " + "; ".join(left_items[:6]) if left_items else ""))
        if ctx.get("notes"):
            lines.append("최근 메모: " + " / ".join(f'"{n}"' for n in ctx["notes"]))
        if ctx.get("deliverables"):
            lines.append("이 업무의 작업물: " + " / ".join(f"{d['title']}({d['kind']}, {d['status']})" for d in ctx["deliverables"]))
        ref = t.get("reference")
        if ref:
            lines.append(f"참고 작업물 '{ref['title']}'({ref['kind']}) — 구성·말투를 참고하고, 이 안의 값은 써도 된다:\n{ref['body'][:3000]}")
    else:
        project = t.get("project") or ""
        lines.append(f"트리거: 질문 (현재 사업: {project or '지정 안 됨'}) \"{t['text']}\"")
    if project:
        docs = ws.project_docs(project)
        lines.append(f"사업 '{project}' 자료: " + (", ".join(f"{_TYPE_KO.get(k, k)} {v}" for k, v in docs.items()) or "없음")
                     + ("" if docs.get("plan") else " (기획안 없음)"))
    if state.feedback.summary():
        lines.append(state.feedback.summary())
    lines.append(f"전체 자료 {len(ws.files)}개: " + ", ".join(f"{n}[{f.project or '미배정'}]" for n, f in ws.files.items()))
    open_tasks = [x for x in ws.board if x.status != "done"]
    overdue = [x for x in open_tasks if x.due and date.fromisoformat(x.due) < ws.today]
    soon = [x for x in open_tasks if x.due and ws.today <= date.fromisoformat(x.due) <= ws.today + timedelta(days=7)]
    lines.append(f"업무 보드: {len(ws.board)}건 (미완료 {len(open_tasks)}, 기한 지남 {len(overdue)}, 7일 안 마감 {len(soon)})")
    for x in ws.board:
        lines.append(f"  - {x.id} [{x.project}] {x.title} · {x.department} · 기한 {x.due} · {x.status}")
    if state.steps:
        s = state.sufficiency
        lines.append("지금까지: " + ", ".join(f"{st['action']}({st['status']})" for st in state.steps))
        lines.append(f"근거 판정: {('충분' if s.ok else '부족') + ' — ' + s.reason if s else '아직 검색 안 함'} · "
                     f"점검 지적 {len(state.findings)}건 · 추출 할 일 {len(state.extracted)}건 · 보드 제안 {len(state.proposals)}건")
    return "\n".join(lines)


def run_agent(ws: Workspace, trigger: dict, policy, max_steps: int | None = None) -> RunState:
    state = RunState(trigger, brain=getattr(policy, "name", "rule"))
    max_steps = state.max_steps = max_steps or getattr(policy, "max_steps", guards.MAX_STEPS)
    state.feedback = fb.view(ws.feedback, trigger)   # 이전 추천에 남긴 '이미 했음'·'관련 없음'은 다시 권하지 않는다
    if trigger["type"] == "task":   # 업무의 출처는 트리거와 함께 관찰한 근거로 본다 (추천에서 인용 가능)
        task = ws.task(trigger["task_id"])
        src = task_source(ws.retriever.index, ws.chunks, task) if task else None
        if src:
            state.seen[src[0]] = src[1]
            state.task_source = src[0]
    for _ in range(max_steps):
        obs = observe(ws, state)
        d = policy.decide(ws, state, obs)
        step = {"step": len(state.steps) + 1, "observation": obs, "action": d.action, "args": d.args, "reason": d.reason,
                "policy": policy.name}
        err = guards.check(d.action, d.args, state, ws)
        if err:
            step.update(status="blocked", result=err, ms=0.0)
            state.steps.append(step)
            policy.feedback(d, {"blocked": err}, True)
            continue
        t0 = time.perf_counter()
        try:
            res = RUNNERS[d.action](ws, state, d.args)
        except (KeyError, TypeError, AttributeError) as e:     # 인자가 빠지거나 모양이 틀림 (엄격 모드가 꺼졌을 때) → 실행하지 않고 다시 묻는다
            err = f"도구 인자가 스키마와 다름({type(e).__name__}: {e}) — 필요한 인자를 모두 채워 다시 호출할 것"
            step.update(status="blocked", result=err, ms=0.0)
            state.steps.append(step)
            policy.feedback(d, {"blocked": err}, True)
            continue
        step.update(status="ok", result=res.summary, ms=round((time.perf_counter() - t0) * 1000, 1))
        state.steps.append(step)
        policy.feedback(d, res.data, False)
        if d.action in TERMINAL:
            break
    if state.final is None:
        msg = f"{max_steps}스텝 안에 근거 있는 결론을 내지 못해 답하지 않습니다."
        state.final = {"type": "abstain", "message": msg, "forced": True}
        state.steps.append({"step": len(state.steps) + 1, "observation": "", "action": "abstain", "args": {"message": msg},
                            "reason": "스텝 한도 도달 (코드가 종료)", "status": "forced", "result": msg, "ms": 0.0,
                            "policy": "guard"})
    return state
