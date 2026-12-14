"""
에이전트 평가 (python -m eval.run 이 부른다)

하는 일:
    AC3 eval_abstain: 질의 40개(답 있는 30 + 답 없는 10)를 질문 트리거로 에이전트에 넣고
        답 없는 질의의 차단률(abstain 또는 request_missing_info), 답 있는 질의의 잘못된 차단률,
        추천의 근거 표시율·인용 일치율, 일반론 답변률, 응답 시간(p50/p95)을 dev/test 로 나눠 잰다.
        '오늘'은 자료 중 가장 늦은 문서 날짜의 다음 날로 고정한다 (측정 전에 정함).
    AC4 eval_scenarios: eval/scenarios.json 10개. 통과 = must_include 행동을 모두 실행 + 끝낸 행동이 terminal 중 하나.
        규칙 정책은 결정적이라 1회, LLM 정책(--live)은 repeat 회 반복해 평균과 최소를 보고한다.
입력: data/demo, eval/queries.csv, eval/scenarios.json
출력: lines(마크다운)에 표를 덧붙인다
"""
from __future__ import annotations

import fnmatch
import json
import statistics
import time
from datetime import date, timedelta
from pathlib import Path

from kgb.agent.guards import MAX_STEPS
from kgb.agent.loop import run_agent
from kgb.agent.policy import RulePolicy
from kgb.agent.tools import verify_quote
from kgb.agent.workspace import Task, Workspace

from .corpus import DEMO, load_manifest, load_queries
from .metrics import percentile

SCENARIOS = Path(__file__).resolve().parent / "scenarios.json"
TASK_SCENARIOS = Path(__file__).resolve().parent / "task_scenarios.json"


def make_policy(live: bool):
    if not live:
        return RulePolicy()
    from kgb.agent.llm import ClaudePolicy, available
    if not available():
        raise SystemExit("--live 에는 ANTHROPIC_API_KEY 가 필요합니다 (README의 실행 방법 참고)")
    return ClaudePolicy()


def select_files(patterns: list[str], today: str | None = None) -> list[Path]:
    """'가을축제/*' = manifest 의 사업이 가을축제인 파일, '*' = 전부, 그 밖에는 파일 이름.
    today 를 주면 문서 날짜가 그보다 뒤인 자료는 뺀다 (그날 아직 존재하지 않는 자료)"""
    man = load_manifest()
    out = []
    for name, row in man.items():
        if today and row["doc_date"] > today:
            continue
        for p in patterns:
            if p == "*" or (p.endswith("/*") and row["project"] == p[:-2]) or fnmatch.fnmatch(name, p):
                out.append(DEMO / "files" / name)
                break
    return out


def build_workspace(today: str, preload: list[str], board: list[dict], exclude: str | None = None) -> Workspace:
    tasks = [Task(b["title"], b["department"], b.get("due"), b.get("status", "todo"), b.get("project")) for b in board]
    ws = Workspace(date.fromisoformat(today), board=tasks)
    ws.preload([p for p in select_files(preload, today) if p.name != exclude])
    return ws


def run_scenario(sc: dict, policy) -> dict:
    trig = dict(sc["trigger"])
    ws = build_workspace(sc["today"], sc["preload"], sc["board"], exclude=trig.get("file"))
    if trig["type"] == "upload":
        ws.add_file(DEMO / "files" / trig["file"])
    if trig["type"] == "task":
        trig["task_id"] = ws.board[trig.pop("task_index")].id
    t0 = time.perf_counter()
    st = run_agent(ws, trig, policy)
    ms = (time.perf_counter() - t0) * 1000
    acts = st.actions
    terminal = st.final["type"]
    ok = all(a in acts for a in sc["must_include"]) and terminal in sc["terminal"]
    missing = [x for x in sc.get("expect", []) if x not in _final_text(st.final)]
    ok = ok and not missing
    return {"sid": sc["sid"], "ok": ok, "missing": missing, "actions": acts, "terminal": terminal, "steps": st.steps, "final": st.final,
            "blocked": sum(s["status"] == "blocked" for s in st.steps), "ms": ms}


def eval_scenarios(lines: list[str], live: bool = False, repeat: int = 3) -> dict:
    data = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    runs = repeat if live else 1
    per_run: list[list[dict]] = []
    for _ in range(runs):
        per_run.append([run_scenario(sc, make_policy(live)) for sc in data])
    scores = [sum(r["ok"] for r in rs) for rs in per_run]
    pol = "LLM(Claude)" if live else "규칙 기반"
    lines.append(f"## AC4 에이전트 행동 선택 (시나리오 {len(data)}개, 정책: {pol}, {runs}회)\n")
    lines.append(f"통과 평균 **{statistics.mean(scores):.1f}/{len(data)}**, 최소 **{min(scores)}/{len(data)}** "
                 f"(회차별 {scores}). 통과 = 필수 행동을 모두 실행 + 허용된 종료 행동. 최대 {MAX_STEPS}스텝.\n")
    lines.append("| 시나리오 | 결과 | 실행한 행동 | 끝 | 차단 | 필수 / 허용 종료 |")
    lines.append("|---|---|---|---|---|---|")
    for sc, r in zip(data, per_run[0]):
        lines.append(f"| {sc['sid']} {sc['title']} | {'통과' if r['ok'] else '**실패**'} | {' → '.join(r['actions'])} | "
                     f"{r['terminal']} | {r['blocked']} | {', '.join(sc['must_include']) or '-'} / {', '.join(sc['terminal'])} |")
    lines.append("\n<details><summary>시나리오별 결정 기록(1회차)</summary>\n")
    for sc, r in zip(data, per_run[0]):
        lines.append(f"### {sc['sid']} {sc['title']}\n")
        lines.append(f"기대: {sc['why']}\n")
        for s in r["steps"]:
            lines.append(f"{s['step']}. **{s['action']}** [{s['status']}] — 이유: {s['reason']} → {s['result']}")
        lines.append("")
        lines.append(_final_md(r["final"]))
    lines.append("</details>\n")
    return {"scores": scores, "runs": per_run}


def _final_text(final: dict) -> str:
    """결과에 보이는 모든 글 (추천 문장·근거 인용·메시지·요청 항목)"""
    parts = [final.get("message", ""), *final.get("missing", [])]
    for it in final.get("items", []):
        parts.append(it["text"])
        parts += [e.get("quote", "") for e in it["evidence"]]
    return "\n".join(parts)


def eval_task_scenarios(lines: list[str], live: bool = False, repeat: int = 3) -> dict:
    """업무 도움 요청 시나리오 (구현 후 작성 — 동작 확인용, AC 가 아님)"""
    data = json.loads(TASK_SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    runs = repeat if live else 1
    per_run = [[run_scenario(sc, make_policy(live)) for sc in data] for _ in range(runs)]
    scores = [sum(r["ok"] for r in rs) for rs in per_run]
    lines.append(f"## 업무 도움 요청 시나리오 ({len(data)}개, 정책: {'LLM(Claude)' if live else '규칙 기반'}, {runs}회) — 참고용\n")
    lines.append("**구현 후 작성한 시나리오**라 AC 로 보지 않는다. 통과 = 필수 행동 + 허용 종료 + 결과에 기대한 글(출처·지적)이 들어 있음.\n")
    lines.append(f"통과 평균 **{statistics.mean(scores):.1f}/{len(data)}**, 최소 **{min(scores)}/{len(data)}**\n")
    lines.append("| 시나리오 | 결과 | 실행한 행동 | 끝 | 빠진 기대 글 |")
    lines.append("|---|---|---|---|---|")
    for sc, r in zip(data, per_run[0]):
        lines.append(f"| {sc['sid']} {sc['title']} | {'통과' if r['ok'] else '**실패**'} | {' → '.join(r['actions'])} | "
                     f"{r['terminal']} | {', '.join(r['missing']) or '-'} |")
    lines.append("\n<details><summary>결정 기록(1회차)</summary>\n")
    for sc, r in zip(data, per_run[0]):
        lines.append(f"### {sc['sid']} {sc['title']}\n\n기대: {sc['why']}\n")
        for s in r["steps"]:
            lines.append(f"{s['step']}. **{s['action']}** [{s['status']}] — 이유: {s['reason']} → {s['result']}")
        lines.append("")
        lines.append(_final_md(r["final"]))
    lines.append("</details>\n")
    return {"scores": scores}


def _final_md(final: dict) -> str:
    if final["type"] == "recommend":
        out = []
        for i, it in enumerate(final["items"], 1):
            src = "; ".join(f"{e['file']} · {e['location']}" for e in it["evidence"])
            out.append(f"   - 추천 {i}: {it['text']}  \n     근거: {src}")
        return "\n".join(out) + "\n"
    if final["type"] == "request_missing_info":
        return f"   - 자료 요청: {final['message']} (필요: {'; '.join(final['missing'])})\n"
    return f"   - 답하지 않음: {final['message']}\n"


def eval_abstain(lines: list[str], live: bool = False) -> dict:
    from .corpus import load_chunks
    chunks = load_chunks()
    queries = load_queries(chunks)
    last = max(r["doc_date"] for r in load_manifest().values())
    today = (date.fromisoformat(last) + timedelta(days=1)).isoformat()
    ws = build_workspace(today, ["*"], [])
    rows = []
    for q in queries:
        pol = make_policy(live)
        t0 = time.perf_counter()
        st = run_agent(ws, {"type": "question", "project": q["context_project"], "text": q["query"]}, pol)
        ms = (time.perf_counter() - t0) * 1000
        rows.append({"q": q, "final": st.final, "ms": ms, "steps": len(st.steps)})
    out = {}
    lines.append(f"## AC3 일반론 차단 (질의 40개, 정책: {'LLM(Claude)' if live else '규칙 기반'}, 오늘={today})\n")
    lines.append("차단 = abstain 또는 request_missing_info. 근거 표시율 = 추천 항목 중 근거(파일·위치·인용)가 붙은 비율, "
                 "인용 일치율 = 인용문이 그 위치 원문에 실제로 있는 비율, 일반론 답변률 = 답 없는 질의에 추천을 낸 비율.\n")
    lines.append("| 분할 | 답 없는 질의 차단 | 답 있는 질의 잘못 차단 | 근거 표시율 | 인용 일치율 | 일반론 답변률 | p50 ms | p95 ms |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for split in ("dev", "test", "all"):
        rs = [r for r in rows if split == "all" or r["q"]["split"] == split]
        un = [r for r in rs if not r["q"]["answerable"]]
        an = [r for r in rs if r["q"]["answerable"]]
        blocked_un = sum(r["final"]["type"] != "recommend" for r in un)
        false_block = sum(r["final"]["type"] != "recommend" for r in an)
        items = [it for r in rs if r["final"]["type"] == "recommend" for it in r["final"]["items"]]
        has_ev = sum(bool(it["evidence"]) and all(e["file"] and e["location"] and e["quote"] for e in it["evidence"]) for it in items)
        quotes = [e for it in items for e in it["evidence"]]
        q_ok = sum(verify_quote(ws, e["chunk_id"], e["quote"]) for e in quotes)
        generic = sum(r["final"]["type"] == "recommend" for r in un)
        m = {"abstain_rate": blocked_un / len(un), "false_abstain": false_block / len(an),
             "evidence_rate": has_ev / len(items) if items else 1.0, "quote_ok": q_ok / len(quotes) if quotes else 1.0,
             "generic_rate": generic / len(un)}
        out[split] = m
        ms = [r["ms"] for r in rs]
        lines.append(f"| {split} | {blocked_un}/{len(un)} ({m['abstain_rate']:.0%}) | {false_block}/{len(an)} ({m['false_abstain']:.0%}) | "
                     f"{m['evidence_rate']:.0%} | {m['quote_ok']:.0%} | {m['generic_rate']:.0%} | {percentile(ms, 50):.0f} | {percentile(ms, 95):.0f} |")
    lines.append("\n<details><summary>질의별 결과</summary>\n")
    lines.append("| qid | 분할 | 답 있음 | 질의 | 결과 | 요약 |")
    lines.append("|---|---|---|---|---|---|")
    for r in rows:
        f = r["final"]
        summ = (f["items"][0]["text"] if f["type"] == "recommend" and f["items"] else f.get("message", ""))[:80].replace("|", "/")
        ok = (f["type"] == "recommend") == r["q"]["answerable"]
        lines.append(f"| {r['q']['qid']} | {r['q']['split']} | {'예' if r['q']['answerable'] else '아니오'} | {r['q']['query']} | "
                     f"{f['type']}{'' if ok else ' ✗'} | {summ} |")
    lines.append("\n</details>\n")
    return out
