"""
에이전트 도구 9개와 그 정의(Anthropic tool calling 형식)

하는 일: 정책(규칙 또는 LLM)이 고른 행동을 실제로 실행하고, 결과를 RunState 에 남긴다.
    - 관찰을 늘리는 도구: read_document(원문 전체 — LLM 이 양식 없는 회의록을 직접 읽음), search_references, extract_tasks,
      assign_group, check_consistency
    - 제안만 하는 도구: update_task_board (보드는 사용자가 승인해야 바뀐다)
    - 끝내는 도구: recommend, request_missing_info, abstain
입력: Workspace, RunState, 도구 이름과 인자
출력: ToolResult(요약 한 줄, LLM 에 돌려줄 데이터)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from kgb.groups import COMMON
from kgb.ingest.chunk import strip_lead, task_line_dept

from .checks import Finding, check_project
from .feedback import FeedbackView
from .evidence import SUFFICIENT_MIN, TOP_K, Evidence, Sufficiency, cite, judge, lines_of, quote_in_chunk, score_hits
from .workspace import Task, Workspace

TERMINAL = ("recommend", "write_draft", "request_missing_info", "abstain")


@dataclass
class RunState:
    trigger: dict
    steps: list[dict] = field(default_factory=list)
    seen: dict[str, str] = field(default_factory=dict)          # 에이전트가 본 근거: 조각 id → 대표 인용
    brain: str = "rule"                                           # 판단하는 쪽: rule(규칙 정책) | llm(Claude)
    max_steps: int = 6
    type_hint: dict | None = None                                 # LLM 이 본 자료 종류 판단 (사람이 화면에서 적용)
    sufficiency: Sufficiency | None = None
    findings: list[Finding] = field(default_factory=list)
    extracted: list[Task] = field(default_factory=list)
    proposals: list[dict] = field(default_factory=list)
    final: dict | None = None
    task_source: str | None = None                                # 업무 도움 요청일 때, 그 업무가 나온 조각 id
    feedback: FeedbackView = field(default_factory=lambda: FeedbackView(""))   # 이전 피드백 (다시 권하지 않을 항목)
    read: set[str] = field(default_factory=set)                   # read_document 로 원문을 읽은 파일

    @property
    def actions(self) -> list[str]:
        return [s["action"] for s in self.steps if s["status"] == "ok"]

    @property
    def grounded(self) -> bool:
        """recommend 를 허용할 근거가 있는가: 검색 근거가 충분하거나, 점검에서 근거 있는 지적이 나왔거나, 근거 있는 보드 제안이 있음.
        요청 문구 없는 업무 도움 요청이면 그 업무가 나온 조각(원문 확인됨)도 근거다. 요청 문구가 있으면 그 요청에 대한 근거가 있어야 한다"""
        task_only = (self.trigger.get("type") == "task" and not (self.trigger.get("text") or "").strip()
                     and (self.task_source or (self.sufficiency and self.sufficiency.best >= SUFFICIENT_MIN)))
        read_upload = self.trigger.get("type") == "upload" and self.trigger.get("file") in self.read   # 올라온 자료를 직접 읽음
        if self.brain == "llm":
            # Claude 가 뇌: 찾은 근거가 질문에 답하는지는 Claude 가 판단한다(낱말 겹침 판정은 참고로만 준다).
            # 코드는 '근거를 하나라도 실제로 봤는가'와, 추천의 모든 인용이 그 원문에 그대로 있는가(guards)만 지킨다
            return bool(self.seen or self.findings or self.proposals)
        return bool((self.sufficiency and self.sufficiency.ok) or self.findings or self.proposals or task_only or read_upload)


@dataclass
class ToolResult:
    summary: str
    data: dict


def _remember(state: RunState, chunk_id: str, quote: str) -> None:
    state.seen.setdefault(chunk_id, quote)


# ── 관찰을 늘리는 도구 ────────────────────────────────────────────────────────
def search_references(ws: Workspace, state: RunState, query: str, project: str = "") -> ToolResult:
    r = ws.retriever
    hits = r.search(query, project=project or None, k=TOP_K)
    ev: list[Evidence] = score_hits(r.index, query, hits)
    suff = judge(query, ev)
    # 같은 질문을 다시 찾아도 이전의 '충분' 판정을 지우지 않는다
    if not (state.sufficiency and state.sufficiency.ok) or suff.ok:
        state.sufficiency = suff
    for e in ev:
        _remember(state, e.chunk.chunk_id, e.quote)
    data = {"sufficient": suff.ok, "judgement": suff.reason, "missing_terms": suff.missing_terms,
            "evidence": [e.card() for e in ev],
            "undecided_or_pending": [e.card() for e in suff.pending]}
    return ToolResult(f"근거 {len(ev)}건, {'충분' if suff.ok else '부족'}: {suff.reason}", data)


_DEPTS = ("기획국", "재정국", "사무국", "홍보국", "집행국", "회장", "부회장")
ASSIGNABLE = ("기획국", "재정국", "사무국", "홍보국", "집행국", "회장단", "회장", "부회장")   # 보드 업무를 맡을 수 있는 곳
MAX_READ_CHARS = 14000          # 한 번에 읽는 원문 길이 (회의록 한 건은 보통 2~6천 자)
_WD = "월화수목금토일"


def _calendar(start: str | None, days: int = 28) -> str:
    """'12-03(목) 12-04(금) …' — '다음 주 수요일', '행사 전날' 같은 상대 날짜를 YYYY-MM-DD 로 바꿀 때 참고"""
    try:
        d0 = date.fromisoformat(start or "")
    except ValueError:
        return ""
    return " ".join(f"{(d0 + timedelta(i)).isoformat()}({_WD[(d0 + timedelta(i)).weekday()]})" for i in range(days))


def read_document(ws: Workspace, state: RunState, filename: str) -> ToolResult:
    """파일 원문을 조각 id 와 함께 돌려준다. LLM 이 양식이 정해지지 않은 회의록(발언 기록·서술형·글머리)을 직접 읽고
    할 일을 판단하게 한다. 할 일 제안·요약에는 여기서 받은 조각 id 와 원문 인용이 필요하다 (코드가 원문과 대조)"""
    cs = ws.file_chunks(filename)
    if not cs:
        return ToolResult(f"'{filename}' 없음", {"error": f"파일 '{filename}'이 작업 공간에 없음", "files": list(ws.files)})
    out, used, cut = [], 0, False
    for c in cs:
        text = (c.source or c.text).strip()
        if used + len(text) > MAX_READ_CHARS:
            cut = True
            break
        used += len(text)
        out.append({"chunk_id": c.chunk_id, "where": c.location_label(), "text": text})
        _remember(state, c.chunk_id, text.split("\n")[0][:120])
    state.read.add(filename)
    f = ws.files[filename]
    data = {"filename": filename, "doc_type": f.doc_type, "doc_date": f.doc_date, "project": f.project, "chunks": out,
            "truncated": cut, "calendar_from_doc_date": _calendar(f.doc_date)}
    return ToolResult(f"원문 {len(out)}조각 읽음" + (" (길어서 앞부분만)" if cut else ""), data)


def extract_tasks(ws: Workspace, state: RunState, filename: str) -> ToolResult:
    cs = ws.file_chunks(filename)
    if not cs:
        return ToolResult(f"'{filename}' 없음", {"error": f"파일 '{filename}'이 작업 공간에 없음", "files": list(ws.files)})
    tasks: list[Task] = []
    covered: set[tuple[str, str | None]] = set()
    for c in cs:
        if c.part != "업무지시":
            continue
        m = re.match(r"\[업무 지시\]\s*([^:]+):\s*(.+?)(?:\s*\(기한[^)]*\)\)?)?$", c.text.strip())
        if not m:
            continue
        dept, what = m.group(1).strip(), m.group(2).strip()
        due = c.due_dates[0] if c.due_dates else None
        tasks.append(Task(what, dept, due, "todo", c.project, c.chunk_id))
        covered.add((dept, due))
        _remember(state, c.chunk_id, cite(c, c.text.strip()))
    # 표에 없는 회의 결정('-> 홍보국은 … 까지', '- [재정국] … (~12/12)', '사무국: … 12월 19일까지')도 할 일로
    for c in cs:
        if c.part != "결정":
            continue
        for ln in lines_of(c.text):
            dept = task_line_dept(ln)
            dues = [d for d in c.due_dates if _mentions_date(ln, d)]
            if dept and dues and (dept, dues[0]) not in covered:
                tasks.append(Task(task_title(ln, dept), dept, dues[0], "todo", c.project, c.chunk_id))
                covered.add((dept, dues[0]))
                _remember(state, c.chunk_id, ln)
    state.extracted = tasks
    data = {"filename": filename, "tasks": [{**t.as_dict(), "quote": state.seen.get(t.source, "")} for t in tasks]}
    return ToolResult(f"할 일 {len(tasks)}건 추출", data)


def _mentions_date(line: str, iso: str) -> bool:
    mo, d = int(iso[5:7]), int(iso[8:10])
    return bool(re.search(rf"(?<![\d/.]){mo}\s*(?:월\s*|\.\s*|/){d}(?![\d/])", line))


def task_title(line: str, dept: str) -> str:
    """할 일 줄에서 국서·기한 표현을 떼고 할 일만: '-> 홍보국은 12월 4일(금)까지 간식 설문 게시' → '간식 설문 게시'"""
    s = strip_lead(line)
    s = re.sub("^" + dept + r"(?:은|는|이|가|에서)?\s*[:：,]?\s*", "", s)
    s = re.sub(r"\(?\s*~\s*\d{1,2}\s*(?:월\s*|\.\s*|/)\d{1,2}\s*일?\s*(?:\([월화수목금토일]\))?\s*\)?", " ", s)
    s = re.sub(r"\d{1,2}\s*(?:월\s*|\.\s*|/)\d{1,2}\s*일?\s*(?:\([월화수목금토일]\))?\s*(?:까지|마감)", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,.")
    return s or strip_lead(line)


DOC_KINDS = ("minutes", "plan", "budget", "manual", "promo", "settlement", "report", "rule", "other")


def assign_group(ws: Workspace, state: RunState, filename: str, project: str = "", doc_type: str = "") -> ToolResult:
    """사업 배정. 코드가 사업 이름 겹침으로 먼저 제안하고, project 를 주면(LLM 이 원문을 읽고 판단) 그 사업으로 정한다.
    doc_type 은 자료 종류 판단 — 바로 바꾸지 않고(종류가 바뀌면 조각이 다시 나뉘어 인용 위치가 달라짐) 화면에서 사람이 적용"""
    if filename not in ws.files:
        return ToolResult(f"'{filename}' 없음", {"error": f"파일 '{filename}'이 작업 공간에 없음", "files": list(ws.files)})
    if project and project not in ws.projects and project != COMMON:
        return ToolResult(f"없는 사업 '{project}'", {"error": f"사업 '{project}'은 없음", "projects": list(ws.projects) + [COMMON]})
    if doc_type and doc_type not in DOC_KINDS:
        return ToolResult(f"없는 종류 '{doc_type}'", {"error": f"종류는 {', '.join(DOC_KINDS)} 중 하나"})
    a = ws.assign_file(filename)
    if project and project != a.project:
        ws.set_project(filename, project, f"원문을 읽고 판단 (이름 겹침 제안은 {a.project})")
        a = type(a)(project, a.score, ws.files[filename].assign_reason)
    if doc_type and doc_type != ws.files[filename].doc_type:
        state.type_hint = {"filename": filename, "doc_type": doc_type, "was": ws.files[filename].doc_type}
    parts = sorted({c.project for c in ws.file_chunks(filename) if c.project})
    data = {"filename": filename, "project": a.project, "reason": a.reason, "projects_in_file": parts}
    return ToolResult(f"'{filename}' → {a.project} ({a.reason})", data)


def check_consistency(ws: Workspace, state: RunState, project: str) -> ToolResult:
    if not project or project == COMMON:
        return ToolResult("사업 미지정", {"error": "점검할 사업 이름이 필요함", "projects": list(ws.projects)})
    found = check_project(ws.chunks, ws.board, project, ws.today, ws.retriever.index, ws.projects)
    for f in found:
        for cid, q in f.evidence:
            _remember(state, cid, q)
    state.findings = state.findings + [f for f in found if f not in state.findings]
    unassigned = [n for n, f in ws.files.items() if f.project is None]
    warn = sum(f.severity == "warn" for f in found)
    data = {"project": project, "today": ws.today.isoformat(), "findings": [f.as_dict() for f in found],
            "unassigned_files": unassigned}
    return ToolResult(f"{project}: 지적 {warn}건, 참고 {len(found) - warn}건", data)


# ── 제안 ─────────────────────────────────────────────────────────────────────
def update_task_board(ws: Workspace, state: RunState, changes: list[dict]) -> ToolResult:
    """보드 변경 '제안'을 만든다. 보드 자체는 바꾸지 않는다 (사용자 승인 후 적용: web 의 승인 API)"""
    made, rejected = [], []
    for ch in changes:
        op = ch.get("op")
        why = _bad_due(ch.get("due") or "")
        if op == "add":
            src = ch.get("source_chunk_id", "")
            quote = (ch.get("quote") or "").strip() or state.seen.get(src, "")
            title = (ch.get("title") or "").strip()
            dup = next((b for b in ws.board if b.department == ch.get("department") and title and _same_task(b, title, ch.get("due") or "")), None)
            same = next((m for m in made if m["op"] == "add" and m["department"] == ch.get("department") and m["title"] == title), None)
            if src not in state.seen:
                why = "출처 조각이 이번 작업에서 확인한 근거가 아님"
            elif not verify_quote(ws, src, quote):
                why = "인용문이 출처 조각 원문에 없음 — 원문 그대로 옮길 것"     # 원문에 없는 업무를 지어내지 못하게
            elif ch.get("department") not in ASSIGNABLE:
                why = "담당은 " + "·".join(ASSIGNABLE[:6]) + " 중 하나"
            elif not title:
                why = "제목이 비어 있음"
            elif dup or same:
                why = f"보드에 이미 있음: {dup.id} {dup.title}" if dup else "같은 제안을 두 번 함"
            if why:
                rejected.append({**ch, "why": why})
                continue
            ch = {**ch, "title": title, "quote": quote}
        elif op == "update":
            if not ws.task(ch.get("task_id", "")):
                why = "보드에 없는 업무"
            if why:
                rejected.append({**ch, "why": why})
                continue
        else:
            rejected.append({**ch, "why": "op 는 add 또는 update"})
            continue
        p = {**ch, "status": "pending_approval"}
        made.append(p)
    state.proposals = state.proposals + made
    ws.proposals.extend(made)
    return ToolResult(f"보드 변경 제안 {len(made)}건 (승인 대기)" + (f", 거절 {len(rejected)}건" if rejected else ""),
                      {"proposed": made, "rejected": rejected, "note": "보드는 사용자가 승인해야 바뀝니다"})


def _words(title: str) -> set[str]:
    return {w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", title)}


def _same_task(b: Task, title: str, due: str) -> bool:
    """보드에 이미 있는 업무인가: 제목이 서로 포함되거나, 기한이 같고 핵심 낱말(2자 이상)을 함께 씀
    ('송별회 포스터 게시' ↔ '포스터 올리기', 둘 다 12-17)"""
    if b.title in title or title in b.title:
        return True
    return bool(due) and b.due == due and bool(_words(b.title) & _words(title))


def _bad_due(due: str) -> str | None:
    if not due:
        return None
    try:
        date.fromisoformat(due)
    except ValueError:
        return f"기한 '{due}'은 YYYY-MM-DD 형식이어야 함 (정해지지 않았으면 빈 문자열)"
    return None


# ── 끝내는 도구 ───────────────────────────────────────────────────────────────
def evidence_card(ws: Workspace, chunk_id: str, quote: str) -> dict:
    if chunk_id.startswith("board:"):
        t = ws.task(chunk_id[6:])
        return {"chunk_id": chunk_id, "file": "업무 보드", "location": t.title if t else chunk_id, "quote": quote, "project": t.project if t else None}
    c = ws.chunk(chunk_id)
    return {"chunk_id": chunk_id, "file": c.filename, "location": c.location_label(), "quote": quote,
            "project": c.project, "block_ids": c.block_ids, "page": c.page}


def verify_quote(ws: Workspace, chunk_id: str, quote: str) -> bool:
    if chunk_id.startswith("board:"):
        t = ws.task(chunk_id[6:])
        return bool(t) and t.title in quote
    c = ws.chunk(chunk_id)
    return bool(c) and quote_in_chunk(quote, c)


SUMMARY_KINDS = ("결정", "미정", "다음 회의", "보고")


def recommend(ws: Workspace, state: RunState, items: list[dict], summary: list[dict] | None = None) -> ToolResult:
    """다음 할 일(items)과, 자료를 읽었으면 그 요약(summary: 결정·미정·다음 회의·보고 — 항목마다 원문 인용)"""
    summ = [{"kind": s["kind"], "text": s["text"], "evidence": [evidence_card(ws, s["chunk_id"], s["quote"])]} for s in summary or []]
    out = []
    for it in state.feedback.keep(items):     # '이미 했음'·같은 맥락의 '관련 없음'은 다시 권하지 않는다
        cards = [evidence_card(ws, e["chunk_id"], e["quote"]) for e in it["evidence"]]
        out.append({"text": it["text"], "evidence": cards})
    n = len(state.feedback.dropped)
    state.final = {"type": "recommend", "items": out, "proposals": state.proposals, "dropped_by_feedback": n}
    if summ:
        state.final["summary"] = summ
    if state.brain == "llm" and state.sufficiency and not state.sufficiency.ok:
        # 검색 점수(낱말 겹침)로는 근거가 약했는데 Claude 가 원문을 읽고 답이 있다고 판단함 → 화면에 밝혀 사람이 근거를 확인하게
        state.final["judged"] = "검색 점수로는 근거가 약했지만, Claude 가 원문을 읽고 답이 있다고 판단했습니다. 아래 원문 근거를 확인하세요."
    return ToolResult(f"추천 {len(out)}건" + (f" (이전 피드백으로 뺀 항목 {n}개)" if n else ""), {"items": out, "dropped_by_feedback": n})


DRAFT_KINDS = ("카드뉴스", "공지문", "기획안", "집행 매뉴얼", "예결산안", "증빙 정리표", "결과보고서", "설문 문항", "메일",
               "진행표·명단 양식", "기타")
TODO_MARK = "[확인 필요"                                          # 원문에 없는 값은 지어내지 않고 이 표시로 비운다

# 요청·업무 제목의 낱말 → 만들어야 하는 종류 (요청한 것과 다른 종류를 내면 거절)
KIND_WORDS = (("카드뉴스", "카드뉴스"), ("카드 뉴스", "카드뉴스"), ("기획안", "기획안"), ("기획서", "기획안"),
              ("매뉴얼", "집행 매뉴얼"), ("메뉴얼", "집행 매뉴얼"), ("예결산", "예결산안"), ("예산안", "예결산안"),
              ("결산", "예결산안"), ("예산서", "예결산안"), ("증빙", "증빙 정리표"), ("결과보고", "결과보고서"),
              ("결과 보고", "결과보고서"), ("공지", "공지문"), ("설문", "설문 문항"), ("메일", "메일"), ("명단", "진행표·명단 양식"))

# 종류별로 반드시 있어야 하는 항목(제목 줄 '#'). 하나의 칸은 '이 중 하나' — 모르는 내용은 칸을 두고 [확인 필요]로 채운다
KIND_SECTIONS = {
    "기획안": (("목적", "개요", "배경"), ("일정", "기간", "일시"), ("예산",), ("역할", "담당", "인력")),
    "집행 매뉴얼": (("준비", "사전"), ("진행", "당일", "순서", "절차"), ("역할", "담당"), ("비상", "주의", "안전", "문제")),
    "예결산안": (("수입",), ("지출",), ("합계", "잔액", "총")),
    "증빙 정리표": (("증빙",), ("금액", "지출")),
    "결과보고서": (("개요",), ("결과", "성과", "진행 내용"), ("예산", "집행", "결산"), ("평가", "개선", "제언")),
}
TABLE_KINDS = ("예결산안", "증빙 정리표")                       # 표(| 줄)가 있어야 하는 종류


def requested_kinds(trigger: dict, task_title: str = "") -> list[str]:
    """요청 문구(없으면 업무 제목)가 말하는 결과물 종류. 문구가 종류를 말하면 그것을 따른다"""
    for text in ((trigger.get("text") or ""), task_title or trigger.get("title") or ""):
        found = [k for w, k in KIND_WORDS if w in text.replace(" ", "") or w in text]
        if found:
            return list(dict.fromkeys(found))
    return []


def structure_problem(kind: str, body: str, cards: list[dict]) -> str | None:
    """종류에 맞는 형식인지: 카드뉴스는 3~10장, 문서는 필수 항목(제목 줄), 표 종류는 표. 문제 없으면 None"""
    if kind == "카드뉴스":
        cards = norm_cards(cards)
        if not 3 <= len(cards) <= 10:
            return f"카드뉴스는 cards 에 3~10장을 장별로 나눠 담을 것 (지금 {len(cards)}장) — 장마다 제목과 2~5줄"
        if any(not (c.get("title") or "").strip() or not [l for l in c.get("lines") or [] if l.strip()] for c in cards):
            return "카드뉴스의 각 장에 제목과 본문 줄이 있어야 함"
        return None
    heads = " ".join(l for l in body.splitlines() if l.lstrip().startswith("#"))
    lack = [alts[0] for alts in KIND_SECTIONS.get(kind, ()) if not any(a in heads for a in alts)]
    if lack:
        return f"{kind} 형식에 필요한 항목(제목 줄 '## …')이 없음: {', '.join(lack)} — 모르는 내용도 항목은 두고 [확인 필요]로 채울 것"
    if kind in TABLE_KINDS and not any(l.strip().startswith("|") for l in body.splitlines()):
        return f"{kind}은(는) 표('| 항목 | 금액 | …' 줄)로 정리할 것"
    return None


def norm_cards(raw) -> list[dict]:
    """카드뉴스 장 → [{title, lines}]. 모델은 장마다 한 문자열('제목\\n줄\\n줄')로 보내고, 저장된 것은 이미 dict 다"""
    out = []
    for c in raw or []:
        if isinstance(c, dict):
            title, lines = (c.get("title") or "").strip(), [l.strip() for l in c.get("lines") or [] if l.strip()]
        else:
            parts = [l.strip() for l in str(c).splitlines() if l.strip()]
            title, lines = (parts[0] if parts else ""), parts[1:]
        title = re.sub(r"^#*\s*(?:\d+\s*장[.:)]?\s*)?", "", title).strip()
        if title or lines:
            out.append({"title": title, "lines": lines})
    return out


def card_text(cards: list[dict]) -> str:
    """카드뉴스 장들을 한 덩어리 글로 (숫자 검사·Word·복사용)"""
    return "\n\n".join(f"## {i}장. {c['title']}\n" + "\n".join(c["lines"]) for i, c in enumerate(norm_cards(cards), 1))


def is_make(trigger: dict) -> bool:
    """업무 화면에서 '만들어 달라'고 한 요청인가 (그때만 초안을 쓴다)"""
    return trigger.get("type") == "task" and trigger.get("mode") == "make"


_MAKE_RE = re.compile(r"(만들어|작성해|써|짜|제작해)\s*(줘|주세요|주십시오|주실|줄래|달라|봐\s*줘)")


def wants_draft(text: str) -> bool:
    """요청 문구가 '만들어 줘'류인가 — '근거 묻기'를 눌렀어도 제작 요청으로 받는다.
    입력: 사람이 쓴 요청 문구 / 출력: True 면 제작 요청.
    '어떻게 만들어야 해?' 같은 질문은 제작 요청이 아니다(줘·주세요·달라 같은 부탁 말이 붙어야 함)"""
    return bool(_MAKE_RE.search(text or ""))


def source_numbers(ws: Workspace, state: RunState) -> set[str]:
    """초안에 써도 되는 숫자: 이번 작업에서 본 원문, 업무(제목·기한), 요청 문구, 오늘 날짜에 나온 숫자"""
    texts = [ws.chunk(cid).text for cid in state.seen if not cid.startswith("board:") and ws.chunk(cid)]
    t = state.trigger
    task = ws.task(t.get("task_id", "")) if t.get("task_id") else None
    texts += [t.get("text") or "", t.get("title") or "", ws.today.isoformat(), ((t.get("reference") or {}).get("body") or "")]
    if task:
        texts += [task.title, task.due or ""]
    return {n.replace(",", "").lstrip("0") or "0" for n in re.findall(r"\d[\d,]*", " ".join(texts))}


def _derived(values: list[int], limit: int = 18) -> set[int]:
    """원문 숫자로 계산해 나올 수 있는 값: 몇 개를 더한 합계, 두 값의 차(잔액). 예결산 표의 합계·잔액을 지어낸 것으로 보지 않기 위해"""
    vals = sorted(set(v for v in values if v >= 1000 and not 1990 <= v <= 2100))[:limit]   # 금액만 (날짜·연도·작은 수는 빼야 아무 값이나 합으로 맞춰지지 않음)
    sums = {0}
    for v in vals:
        sums |= {x + v for x in sums}
    return {x for x in sums | {a - b for a in vals for b in vals if a > b} if x >= 1000}


def invented_numbers(body: str, allowed: set[str]) -> list[str]:
    """초안 본문의 두 자리 이상 숫자 중 근거 어디에도 없는 것 (금액·인원·날짜를 지어냈는지). [확인 필요 …] 안은 보지 않는다.
    본문에 쓴 원문 숫자들의 합계·차(예결산 합계·잔액)는 계산값으로 인정한다"""
    plain = re.sub(r"\[확인 필요[^\]]*\]", " ", body)
    plain = re.sub(r"(?m)^\s*(?:#+\s*)?(?:문항\s*)?\d{1,2}(?:[.)]|장\.?)\s", " ", plain)  # 목록 번호(1. 2) 10.)·'3장'은 값이 아님
    nums = [(n, n.replace(",", "").lstrip("0") or "0") for n in re.findall(r"\d[\d,]*", plain)]
    derived = _derived([int(k) for _, k in nums if k in allowed and len(k) <= 12])
    out = []
    for n, k in nums:
        if len(k) >= 2 and k not in allowed and int(k) not in derived and n not in out:
            out.append(n)
    return out


def write_draft(ws: Workspace, state: RunState, title: str, kind: str, body: str, evidence: list[dict],
                missing: list[str], slides: list[dict] | None = None) -> ToolResult:
    """업무에 필요한 결과물(카드뉴스·기획안·집행 매뉴얼·예결산안·결과보고서 등)의 초안. 사람이 검토해 쓴다.
    카드뉴스는 slides(장별 제목·줄)로 받아 화면에서 카드로 보이고 이미지로 받는다"""
    cards = [evidence_card(ws, e["chunk_id"], e["quote"]) for e in evidence]
    slides = norm_cards(slides)
    if kind == "카드뉴스" and not body.strip():
        body = card_text(slides)
    state.final = {"type": "draft", "title": title.strip(), "kind": kind, "body": body.strip(), "evidence": cards,
                   "missing": [m for m in missing if m.strip()], "proposals": state.proposals}
    if kind == "카드뉴스":
        state.final["cards"] = slides
    return ToolResult(f"초안 작성: {kind} '{title.strip()}' (근거 {len(cards)}건, 확인 필요 {len(state.final['missing'])}건)",
                      {"title": title, "kind": kind, "chars": len(body)})


def request_missing_info(ws: Workspace, state: RunState, missing: list[str], message: str) -> ToolResult:
    related = [evidence_card(ws, e.chunk.chunk_id, e.quote) for e in (state.sufficiency.pending if state.sufficiency else [])]
    state.final = {"type": "request_missing_info", "missing": missing, "message": message, "related": related}
    return ToolResult(f"자료 요청: {', '.join(missing)}", state.final)


def abstain(ws: Workspace, state: RunState, message: str) -> ToolResult:
    state.final = {"type": "abstain", "message": message}
    return ToolResult("답하지 않음: " + message, state.final)


RUNNERS = {
    "read_document": lambda ws, st, a: read_document(ws, st, a["filename"]),
    "search_references": lambda ws, st, a: search_references(ws, st, a["query"], a.get("project", "")),
    "extract_tasks": lambda ws, st, a: extract_tasks(ws, st, a["filename"]),
    "assign_group": lambda ws, st, a: assign_group(ws, st, a["filename"], a.get("project", ""), a.get("doc_type", "")),
    "check_consistency": lambda ws, st, a: check_consistency(ws, st, a["project"]),
    "update_task_board": lambda ws, st, a: update_task_board(ws, st, a["changes"]),
    "recommend": lambda ws, st, a: recommend(ws, st, a["items"], a.get("summary") or []),
    "write_draft": lambda ws, st, a: write_draft(ws, st, a["title"], a["kind"], a["body"], a["evidence"], a.get("missing") or [],
                                                 a.get("cards") or []),
    "request_missing_info": lambda ws, st, a: request_missing_info(ws, st, a["missing"], a["message"]),
    "abstain": lambda ws, st, a: abstain(ws, st, a["message"]),
}


# ── Anthropic tool 정의 (strict: 인자가 스키마와 정확히 맞게) ────────────────────────────
def _tool(name: str, desc: str, props: dict) -> dict:
    props = {**props, "reason": {"type": "string", "description": "이 행동을 고른 이유 (관찰에 근거해 한두 문장)"}}
    return {"name": name, "description": desc, "strict": True,
            "input_schema": {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}}


_EVID = {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["chunk_id", "quote"],
                                     "properties": {"chunk_id": {"type": "string"},
                                                    "quote": {"type": "string", "description": "그 조각 원문에서 그대로 옮긴 문장"}}}}

TOOL_DEFS = [
    _tool("read_document", "자료 한 건의 원문 전체를 조각 id 와 함께 읽는다(문서 날짜 기준 달력 포함). 회의록이 올라오면 먼저 읽고, "
          "양식이 없어도(발언·서술·글머리) 결정된 할 일·미정 사항을 직접 판단한다.", {"filename": {"type": "string"}}),
    _tool("search_references", "올라온 자료 전체에서 근거 조각을 찾는다(하이브리드 검색). 결과의 sufficient·missing_terms 는 낱말 겹침으로 낸 참고 판정이다 — "
          "찾은 조각이 질문에 실제로 답하는지는 직접 판단한다. 다른 낱말로 다시 찾을 수 있다.",
          {"query": {"type": "string"}, "project": {"type": "string", "description": "사업 이름, 모르면 빈 문자열"}}),
    _tool("extract_tasks", "회의록 파일에서 부서별 할 일(업무 지시, '~까지' 결정)을 뽑는다.", {"filename": {"type": "string"}}),
    _tool("assign_group", "파일의 사업을 정한다. project 를 비우면 코드가 사업 이름 겹침으로 정하고, 원문을 읽고 판단했으면 그 사업 이름을 준다. "
          "doc_type 은 자료 종류 판단(지금 종류가 맞으면 빈 문자열) — 사람이 화면에서 적용한다.",
          {"filename": {"type": "string"}, "project": {"type": "string", "description": "사업 이름, 모르면 빈 문자열"},
           "doc_type": {"type": "string", "enum": ["", *DOC_KINDS]}}),
    _tool("check_consistency", "한 사업의 기획안 예산↔정산, 증빙, 품의 기한, 단운위, 업무 보드 기한, 다가오는 마감을 재정 세칙에 비추어 점검한다.",
          {"project": {"type": "string"}}),
    _tool("update_task_board", "업무 보드 변경을 '제안'한다(사용자 승인 후 적용). add 는 extract_tasks 가 준 출처 조각 id 가 필요하다.",
          {"changes": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                   "required": ["op", "task_id", "title", "department", "due", "source_chunk_id", "quote"],
                                                   "properties": {"op": {"type": "string", "enum": ["add", "update"]},
                                                                  "task_id": {"type": "string", "description": "update 일 때 보드 업무 id, add 면 빈 문자열"},
                                                                  "title": {"type": "string"}, "department": {"type": "string"},
                                                                  "due": {"type": "string", "description": "YYYY-MM-DD"},
                                                                  "source_chunk_id": {"type": "string"},
                                                                  "quote": {"type": "string", "description": "출처 조각 원문에서 이 할 일이 나온 문장을 그대로 옮김"}}}}}),
    _tool("recommend", "근거가 충분할 때만: 다음 할 일·답을 항목별로, 각 항목에 근거(조각 id + 원문 인용)를 붙여 낸다. "
          "올라온 자료를 읽었으면 summary 에 그 요약(결정·미정·다음 회의·보고)을 항목마다 원문 인용과 함께, 아니면 빈 목록. 작업을 끝낸다.",
          {"items": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["text", "evidence"],
                                                "properties": {"text": {"type": "string"}, "evidence": _EVID}}},
           "summary": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                  "required": ["kind", "text", "chunk_id", "quote"],
                                                  "properties": {"kind": {"type": "string", "enum": list(SUMMARY_KINDS)},
                                                                 "text": {"type": "string", "description": "한 문장 요약"},
                                                                 "chunk_id": {"type": "string"},
                                                                 "quote": {"type": "string", "description": "그 조각 원문에서 그대로 옮긴 문장"}}}}}),
    _tool("write_draft", "업무 제작 요청일 때만: 그 업무의 결과물을 요청한 종류 그대로 바로 쓸 수 있게 완성해 낸다. "
          "카드뉴스는 cards 에 장별로(3~10장, 장마다 제목과 2~5줄, 1장은 표지), 기획안·집행 매뉴얼·예결산안·증빙 정리표·결과보고서는 "
          "그 문서의 필수 항목을 '## 제목' 줄로 갖춰 body 에 쓴다(예결산·증빙은 표). 금액·날짜·인원·장소·이름은 원문에 있는 것만 쓰고, "
          "없으면 '[확인 필요: 무엇]'으로 비운다. evidence 에 초안이 기대는 원문을, missing 에 사람이 채워야 할 것을 적는다. 작업을 끝낸다.",
          {"title": {"type": "string", "description": "결과물 제목"},
           "kind": {"type": "string", "enum": list(DRAFT_KINDS)},
           "body": {"type": "string", "description": "결과물 본문 전체 (마크다운, 항목은 ## 제목, 표는 | 로). 카드뉴스면 게시글 본문(캡션)"},
           "cards": {"type": "array", "items": {"type": "string"},
                     "description": "카드뉴스일 때만: 장마다 문자열 하나, 첫 줄이 그 장의 제목이고 다음 줄들이 본문. 다른 종류는 빈 목록"},
           "evidence": _EVID,
           "missing": {"type": "array", "items": {"type": "string"}, "description": "원문에 없어 [확인 필요]로 비운 것"}}),
    _tool("request_missing_info", "자료에 아직 없거나 정해지지 않아 답할 수 없을 때, 무엇이 필요한지 구체적으로 요청한다. 작업을 끝낸다.",
          {"missing": {"type": "array", "items": {"type": "string"}}, "message": {"type": "string"}}),
    _tool("abstain", "자료에 근거가 없어 답하지 않는다(일반론으로 채우지 않음). 작업을 끝낸다.", {"message": {"type": "string"}}),
]
