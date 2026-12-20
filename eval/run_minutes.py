"""
회의록 할 일 추출 평가 (python -m eval.run --section minutes)

하는 일: tests/fixtures/minutes_freeform 의 자유 서술 회의록(정답은 정책을 돌리기 전에 고정)을 하나씩
    '파일 업로드' 트리거로 에이전트에 넣고, 에이전트가 보드에 제안한 새 업무(add)를 정답과 비교한다.
    맞음 = 국서가 같고, 제목에 핵심어가 있고, 기한이 정답 기한 중 하나(정답이 '기한 없음'이면 기한이 비어 있음).
    - 재현율: 정답 할 일 중 맞게 제안한 비율
    - 정밀도: 제안 중 정답에 맞은 비율 (optional 핵심어에 해당하는 제안은 빼고 셈)
    - 틀린 할 일: 미정·보류·취소·완료된 일(not_tasks)을 할 일로 제안한 수
    - 기한 틀림: 국서·핵심어는 맞는데 기한이 다른 제안 수
    규칙 정책은 1회, LLM 정책(--live)은 repeat 회 돌려 평균과 최소를 낸다.
입력: tests/fixtures/minutes_freeform/*, expected.json
출력: lines(마크다운)에 표를 덧붙이고, 수치 dict 를 돌려준다
"""
from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path

from kgb.agent.loop import run_agent
from kgb.agent.workspace import Workspace

from .run_agent import make_policy

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "minutes_freeform"


def load_expected() -> dict:
    data = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if not k.startswith("_")}


def score(proposals: list[dict], want: dict) -> dict:
    adds = [p for p in proposals if p.get("op") == "add"]
    hit, matched, wrong_due = set(), set(), 0
    for i, (dept, dues, word) in enumerate(want["tasks"]):
        for j, p in enumerate(adds):
            if j in matched or p.get("department") != dept or word not in p.get("title", ""):
                continue
            if (p.get("due") or "") in (dues or [""]):
                hit.add(i), matched.add(j)
                break
            wrong_due += 1
    optional = {j for j, p in enumerate(adds) if j not in matched and any(w in p.get("title", "") for w in want.get("optional", []))}
    counted = len(adds) - len(optional)
    bad = [p["title"] for p in adds if any(w in p.get("title", "") for w in want.get("not_tasks", []))]
    return {"expected": len(want["tasks"]), "hit": len(hit), "proposed": counted, "correct": len(matched),
            "not_tasks": len(bad), "wrong_due": wrong_due, "titles": [f"{p.get('department')}·{p.get('due') or '기한 없음'}·{p.get('title')}" for p in adds]}


def run_file(name: str, want: dict, policy) -> tuple[dict, dict]:
    ws = Workspace(date.fromisoformat(want["today"]), {})
    ws.add_file(FIXTURES / name)
    t0 = time.perf_counter()
    st = run_agent(ws, {"type": "upload", "file": name}, policy)
    s = score(st.proposals, want)
    s["ms"] = (time.perf_counter() - t0) * 1000
    s["actions"] = [x["action"] + ("(차단)" if x["status"] == "blocked" else "") for x in st.steps]
    s["final"] = st.final.get("type")
    s["summary"] = len(st.final.get("summary") or [])
    return s, getattr(policy, "usage", {})


def eval_minutes(lines: list[str], live: bool = False, repeat: int = 1) -> dict:
    want_all = load_expected()
    runs = repeat if live else 1
    rows, totals = [], []
    for r in range(runs):
        tot = {"expected": 0, "hit": 0, "proposed": 0, "correct": 0, "not_tasks": 0, "wrong_due": 0, "in": 0, "out": 0}
        for name, want in want_all.items():
            s, usage = run_file(name, want, make_policy(live))
            for k in ("expected", "hit", "proposed", "correct", "not_tasks", "wrong_due"):
                tot[k] += s[k]
            tot["in"] += usage.get("input_tokens", 0)
            tot["out"] += usage.get("output_tokens", 0)
            rows.append((r + 1, name, s))
        totals.append(tot)
    recall = [t["hit"] / t["expected"] for t in totals]
    precision = [t["correct"] / t["proposed"] if t["proposed"] else 0.0 for t in totals]
    label = "Claude (" + __import__("os").environ.get("KGB_LLM_MODEL", "claude-opus-5-5") + ")" if live else "규칙"
    lines.append(f"## 회의록 할 일 추출 — 자유 서술 회의록 {len(want_all)}개 · {label}\n")
    lines.append("정답은 정책을 돌리기 전에 고정(tests/fixtures/minutes_freeform/expected.json). 맞음 = 국서·핵심어·기한이 모두 맞는 보드 제안.\n")
    lines.append("| 정책 | 반복 | 재현율 | 정밀도 | 틀린 할 일(미정·취소·완료) | 기한 틀림 | 입력/출력 토큰(1회 평균) |")
    lines.append("|---|---|---|---|---|---|---|")
    avg = lambda xs: sum(xs) / len(xs)
    tok = f"{avg([t['in'] for t in totals]):.0f} / {avg([t['out'] for t in totals]):.0f}" if live else "—"
    lines.append(f"| {label} | {runs} | {avg(recall):.2f} (최소 {min(recall):.2f}) | {avg(precision):.2f} (최소 {min(precision):.2f}) | "
                 f"{avg([t['not_tasks'] for t in totals]):.1f} | {avg([t['wrong_due'] for t in totals]):.1f} | {tok} |")
    lines.append("\n<details><summary>파일별 제안</summary>\n")
    lines.append("| 반복 | 파일 | 맞음/정답 | 제안 | 행동 | 회의 요약 항목 | 제안 내용 |")
    lines.append("|---|---|---|---|---|---|---|")
    for r, name, s in rows:
        lines.append(f"| {r} | {name} | {s['hit']}/{s['expected']} | {s['proposed']} | {' → '.join(s['actions'])} | {s['summary']} | "
                     + "<br>".join(s["titles"]) + " |")
    lines.append("\n</details>\n")
    return {"recall": avg(recall), "precision": avg(precision), "totals": totals}


if __name__ == "__main__":
    import sys
    out: list[str] = []
    eval_minutes(out, live="--live" in sys.argv, repeat=3)
    print("\n".join(out))
