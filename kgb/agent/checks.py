"""
정합성 점검 (check_consistency 도구의 내용)

하는 일: 한 사업의 자료와 업무 보드를 서로 맞대어, 학생회 재정 세칙에 비추어 문제가 될 곳을 찾는다.
    ① 기획안 예산 ↔ 정산서: 항목별·재원별(교비/학생회비)·합계 초과, 10% 넘는 초과는 변경 품의 대상(세칙 제5조)
    ② 증빙 없는 지출 → 사유서 필요(세칙 제9조)
    ③ 행사일 변경 → 교비 품의 기한(행사 21일 전, 제5조)이 당겨졌는지, 실제 송부일이 늦었는지
    ④ 학생회비 50만원 이상 → 단운위 심의 기록이 있는지(제7조)
    ⑤ 업무 보드: 기한 지난 일, 이번 주 마감, 행사일보다 늦은 기한(보드 변경 제안을 붙인다)
    ⑥ 다가오는 마감: 회의 결정·기획안 일정·세칙 제9조(행사 후 14일 이내 정산)
입력: Workspace, 사업 이름
출력: Finding 목록. 모든 Finding 은 근거(조각 id, 원문 인용)를 가진다 — 근거 없는 지적은 만들지 않는다
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from kgb.groups import COMMON
from kgb.ingest.chunk import _DEPT_RE, Chunk

from .evidence import best_line, cite, lines_of

OVERSPEND_LIMIT = 0.10      # 세칙 제5조: 기획안 예산 10% 넘게 초과 → 변경 품의
PUMUI_DAYS = 21             # 세칙 제5조: 행사일 21일 전까지 품의
SETTLE_DAYS = 14            # 세칙 제9조: 사업 종료 후 14일 이내 정산
DANUNWI_MIN = 500_000       # 세칙 제7조: 학생회비 50만원 이상 → 단운위
SOON_DAYS = 21              # '다가오는 마감'으로 보여 줄 범위


# 보여 주는 순서: 시간이 급한 것(기한 지남·행사 뒤 기한) → 규정 위반 → 금액 차이 → 참고
KIND_ORDER = ["overdue", "after_event", "settle_due", "no_receipt", "pumui_late", "pumui_missing", "danunwi_missing",
              "source_over", "overspend", "total_over", "unplanned", "no_plan",
              "due_soon", "deadline", "pumui_due", "total_ok", "danunwi_ok", "pumui_ok"]


@dataclass
class Finding:
    kind: str
    severity: str                       # warn | info
    message: str
    evidence: list[tuple[str, str]]     # (chunk_id, 원문 인용)
    board: dict | None = None           # 보드 변경 제안 (update_task_board 가 쓴다)
    same_as_board: bool = False         # 보드에 이미 있는 업무의 마감: 사업 전체 추천에선 빼고, 그 업무 화면에선 근거로 씀

    def as_dict(self) -> dict:
        d = {"kind": self.kind, "severity": self.severity, "message": self.message,
             "evidence": [{"chunk_id": c, "quote": q} for c, q in self.evidence]}
        if self.same_as_board:
            d["same_as_board"] = True
        if self.board:
            d["board_change"] = self.board
        return d


# ── 작은 도우미 ──────────────────────────────────────────────────────────────
def won(n: int) -> str:
    return f"{n:,}원"


def _int(s: str) -> int | None:
    m = re.search(r"\d[\d,]*", s or "")
    return int(m.group().replace(",", "")) if m else None


def _norm(s: str) -> str:
    return re.sub(r"[\s·・,()\-]", "", s)


def _line_with(c: Chunk, *needles: str) -> str:
    for ln in lines_of(c.text):
        if all(n in ln for n in needles):
            return ln
    return best_line(c, " ".join(needles))


def _dates(text: str, year: int) -> list[date]:
    out = []
    for m in re.finditer(r"(\d{1,2})\s*(?:월|\.)\s*(\d{1,2})\s*일?", text):
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            try:
                out.append(date(year, mo, d))
            except ValueError:
                pass
    return out


def _dates_until(text: str, year: int) -> list[date]:
    out = []
    for m in re.finditer(r"(\d{1,2})\s*(?:월|\.)\s*(\d{1,2})\s*일?\s*(?:\([월화수목금토일]\))?\s*까지", text):
        try:
            out.append(date(year, int(m.group(1)), int(m.group(2))))
        except ValueError:
            pass
    return out


def _year(c: Chunk, fallback: int) -> int:
    return int(c.doc_date[:4]) if c.doc_date else fallback


def row_fields(text: str) -> dict[str, str]:
    """'[집행내역] 항목: 경품 | 재원: 학생회비 | 금액(원): 585,000' → {항목: 경품, …}"""
    body = re.sub(r"^\[[^\]]+\]\s*", "", text.strip())
    out = {}
    for part in body.split(" | "):
        k, _, v = part.partition(":")
        out[k.strip()] = v.strip()
    return out


# ── 자료 꺼내기 ──────────────────────────────────────────────────────────────
def project_words(project: str, names: dict[str, str] | None = None) -> set[str]:
    """사업을 가리키는 낱말: 짧은 이름 + 자료에서 찾을 이름 (names = 작업 공간의 사업표)"""
    name = (names or {}).get(project, project)
    return {w for w in re.findall(r"[가-힣A-Za-z]{2,}", name + " " + project)}


def project_chunks(chunks: list[Chunk], project: str, include_common: bool = False) -> list[Chunk]:
    keep = {project, COMMON} if include_common else {project}
    return [c for c in chunks if c.project in keep]


def plan_budget(chunks: list[Chunk], project: str) -> tuple[Chunk | None, list[dict]]:
    """가장 최근 기획안의 예산표 → [{name, source, amount, line}] (합계 행 제외)"""
    plans = [c for c in project_chunks(chunks, project) if c.doc_type == "plan" and c.table and "예산" in (c.section + c.part)]
    if not plans:
        return None, []
    c = max(plans, key=lambda x: x.doc_date or "")
    head = [h.strip() for h in c.table[0]]
    col = lambda *names: next((i for i, h in enumerate(head) if any(n in h for n in names)), None)
    ni, si, ai = col("항목", "구분", "내용"), col("재원"), col("금액")
    rows = []
    for r in c.table[1:]:
        if ni is None or ai is None or len(r) <= max(ni, ai):
            continue
        name, amount = r[ni].strip(), _int(r[ai])
        if not name or amount is None or name.startswith(("합계", "총계", "계")):
            continue
        rows.append({"name": name, "source": r[si].strip() if si is not None else "", "amount": amount,
                     "line": _line_with(c, name)})
    return c, rows


def settlement_rows(chunks: list[Chunk], project: str) -> tuple[list[tuple[Chunk, dict]], Chunk | None]:
    rows, total = [], None
    for c in project_chunks(chunks, project):
        if c.doc_type != "settlement":
            continue
        if c.part == "정산합계":
            total = c
        elif c.part == "집행내역":
            rows.append((c, row_fields(c.text)))
    return rows, total


def rule_line(chunks: list[Chunk], *needles: str) -> tuple[str, str] | None:
    for c in chunks:
        if c.doc_type == "rule":
            for ln in lines_of(c.text):
                if all(n in ln for n in needles):
                    return c.chunk_id, ln
    return None


_EVENT_MARK = re.compile(r"일시|개최|앞당|연기|변경")


def event_dates(chunks: list[Chunk], project: str, fallback_year: int) -> list[tuple[date, Chunk, str]]:
    """행사일 후보를 문서 날짜 순으로. 마지막 것이 현재 행사일"""
    out = []
    for c in project_chunks(chunks, project):
        if c.doc_type not in ("minutes", "plan") or c.part in ("업무지시", "회의정보", "문서정보", "일정", "예산"):
            continue
        for ln in lines_of(c.text):
            if _EVENT_MARK.search(ln) and not re.search(r"품의|공문|포스터|기획안|리허설|계약", ln):
                ds = _dates(ln, _year(c, fallback_year))
                if ds and re.search(r"\d{1,2}\s*월\s*\d{1,2}\s*일", ln):
                    out.append((ds[0], c, ln))
    out.sort(key=lambda x: (x[1].doc_date or "", x[1].part == "결정"))
    return out


def find_source(index, chunks: list[Chunk], project: str, title: str, department: str | None = None) -> tuple[str, str] | None:
    """보드 업무의 출처(회의 결정·업무 지시·기획안 일정)를 찾는다.
    줄에 국서 이름이 적혀 있는데 담당 국서가 아니면 출처가 아니다 ('축제 정산서 제출'(재정국)이 '홍보국 | 축제 포스터 시안 제출'에 걸리던 문제)"""
    want = set(re.findall(r"[가-힣A-Za-z0-9]{2,}", title))
    best, best_s = None, 0.0
    # 사업 자료 + 공통(사업 이름이 없는 안건은 공통으로 배정됨, 예: 제12차 '푸드트럭 섭외에 관한 건'). 사업 없는 업무는 전체에서
    for c in (project_chunks(chunks, project, include_common=True) if project else chunks):
        if c.part not in ("결정", "업무지시", "일정"):
            continue
        for ln in lines_of(c.text):
            depts = set(_DEPT_RE.findall(ln))
            if department and depts and department not in depts:
                continue
            got = sum(1 for w in want if w in ln)
            s = got / len(want) if want else 0
            if s > best_s:
                best, best_s = (c.chunk_id, ln), s
    return best if best_s >= 0.5 else None


def task_source(index, chunks: list[Chunk], task) -> tuple[str, str] | None:
    """업무가 나온 곳(회의 결정·업무 지시·기획안 일정). 업무에 출처가 저장돼 있으면 그것, 없으면 제목으로 찾는다.
    인용은 원문 그대로의 글로 (cite)"""
    by_id = {c.chunk_id: c for c in chunks}
    if task.source and task.source in by_id:
        c = by_id[task.source]
        return c.chunk_id, cite(c, best_line(c, task.title))
    found = find_source(index, chunks, task.project, task.title, task.department)
    return (found[0], cite(by_id[found[0]], found[1])) if found else None


# 업무 제목에 이런 말이 있으면 → 이 종류의 점검 결과가 그 업무에 해당한다 (학생회 재정 절차 기준)
TASK_TOPICS = [
    (re.compile(r"정산|결산|결과\s*보고|영수증|증빙|사유서"),
     {"settle_due", "no_receipt", "overspend", "total_over", "source_over", "unplanned", "total_ok"}),
    (re.compile(r"품의|공문"), {"pumui_late", "pumui_missing", "pumui_due", "pumui_ok"}),
    (re.compile(r"단운위|학생회비"), {"danunwi_missing", "danunwi_ok"}),
    (re.compile(r"예산|구입|구매|견적|비교표|발주|계약"), {"overspend", "total_over", "source_over", "no_plan", "unplanned"}),
]


def findings_for_task(findings: list[Finding], title: str) -> list[Finding]:
    """사업 전체 점검 결과 중 이 업무에 해당하는 것: 업무 이름이 나오는 지적(기한 지남·행사 뒤 마감 등)
    + 업무 주제에 맞는 종류 + 이 업무와 같은 마감(기획안 일정·업무 지시의 그 줄)"""
    kinds = set().union(*[k for pat, k in TASK_TOPICS if pat.search(title)]) if title else set()
    words = set(re.findall(r"[가-힣]{2,}", title))
    def same_deadline(f):
        return f.kind == "deadline" and words and sum(w in f.message for w in words) / len(words) >= 0.5
    return [f for f in findings if f"'{title}'" in f.message or f.kind in kinds or same_deadline(f)]


# ── 점검 ─────────────────────────────────────────────────────────────────────
def check_budget(chunks: list[Chunk], project: str) -> list[Finding]:
    out: list[Finding] = []
    rows, total = settlement_rows(chunks, project)
    if not rows:
        return out
    plan, budget = plan_budget(chunks, project)
    if plan is None:
        c0 = rows[0][0]
        out.append(Finding("no_plan", "warn", f"'{project}' 정산서는 있으나 대조할 기획안 예산표가 자료에 없음",
                           [(c0.chunk_id, lines_of(c0.text)[0])]))
        return out
    limit_rule = rule_line(chunks, "10%", "변경 품의")
    for c, f in rows:
        name, amount = f.get("항목", ""), _int(f.get("금액(원)", "") or f.get("금액", ""))
        if amount is None:
            continue
        match = next((b for b in budget if _norm(b["name"]) == _norm(name)), None) or \
            next((b for b in budget if _norm(b["name"]) in _norm(name) or _norm(name) in _norm(b["name"])), None)
        if match is None:
            out.append(Finding("unplanned", "warn", f"정산 항목 '{name}'({won(amount)})이 기획안 예산표에 없음",
                               [(c.chunk_id, c.text.strip())]))
            continue
        diff = amount - match["amount"]
        if diff > 0:
            pct = diff / match["amount"]
            ev = [(c.chunk_id, c.text.strip()), (plan.chunk_id, match["line"])]
            if pct > OVERSPEND_LIMIT:
                msg = f"'{name}' 정산 {won(amount)}이 기획안 {won(match['amount'])}보다 {pct:.1%} 많음 → 10% 초과, 행정실 변경 품의 대상(세칙 제5조)"
                if limit_rule:
                    ev.append(limit_rule)
            else:
                note = f" (비고: {f['비고']})" if f.get("비고") else ""
                msg = f"'{name}' 정산 {won(amount)}이 기획안 {won(match['amount'])}보다 {won(diff)}({pct:.1%}) 많음{note}. 10% 이내라 변경 품의 대상은 아님"
            out.append(Finding("overspend", "warn", msg, ev))
    # 재원별 합계 (교비와 학생회비는 다른 주머니)
    by_src_plan: dict[str, int] = {}
    for b in budget:
        if b["source"]:
            by_src_plan[b["source"]] = by_src_plan.get(b["source"], 0) + b["amount"]
    by_src_done: dict[str, int] = {}
    for _, f in rows:
        a = _int(f.get("금액(원)", "") or f.get("금액", ""))
        if a is not None and f.get("재원"):
            by_src_done[f["재원"]] = by_src_done.get(f["재원"], 0) + a
    for src, planned in by_src_plan.items():
        done = by_src_done.get(src)
        if done is not None and done > planned:
            out.append(Finding("source_over", "warn",
                               f"{src} 집행 합계 {won(done)} > 기획안 {src} {won(planned)} (+{won(done - planned)}). 다른 재원으로 메울 수 없으니 재원별로 따로 확인",
                               [(plan.chunk_id, _line_with(plan, "합계")), *[(c.chunk_id, c.text.strip()) for c, f in rows if f.get("재원") == src][:2]]))
    planned_total = sum(b["amount"] for b in budget)
    if total is not None:
        t = _int(row_fields(total.text).get("금액(원)", "") or total.text.split("|")[-1])
        if t is not None:
            if t > planned_total:
                out.append(Finding("total_over", "warn",
                                   f"정산 합계 {won(t)} > 기획안 합계 {won(planned_total)} (+{won(t - planned_total)}, {(t - planned_total) / planned_total:.1%})",
                                   [(total.chunk_id, total.text.strip()), (plan.chunk_id, _line_with(plan, "합계"))]))
            else:
                out.append(Finding("total_ok", "info",
                                   f"정산 합계 {won(t)} ≤ 기획안 합계 {won(planned_total)} (남은 금액 {won(planned_total - t)})",
                                   [(total.chunk_id, total.text.strip()), (plan.chunk_id, _line_with(plan, "합계"))]))
    return out


def check_receipts(chunks: list[Chunk], project: str) -> list[Finding]:
    out = []
    rows, _ = settlement_rows(chunks, project)
    rule = rule_line(chunks, "증빙", "사유서")
    for c, f in rows:
        if f.get("증빙", "").strip() in ("", "없음", "-"):
            ev = [(c.chunk_id, c.text.strip())] + ([rule] if rule else [])
            note = f" ({f['비고']})" if f.get("비고") else ""
            out.append(Finding("no_receipt", "warn",
                               f"'{f.get('항목', '?')}' {f.get('금액(원)', '')}원 지출에 증빙이 없음{note} → 사유서 첨부 필요(세칙 제9조)", ev))
    return out


def check_pumui(chunks: list[Chunk], project: str, today: date) -> list[Finding]:
    """행사일과 교비 품의 기한(21일 전). 행사일이 당겨지면 품의 기한도 당겨진다"""
    evs = event_dates(chunks, project, today.year)
    if not evs:
        return []
    uses_gyobi = any("교비" in c.text for c in project_chunks(chunks, project))
    if not uses_gyobi:
        return []
    cur, cur_c, cur_line = evs[-1]
    deadline = cur - timedelta(days=PUMUI_DAYS)
    rule = rule_line(chunks, "21일 전", "품의")
    ev = [(cur_c.chunk_id, cur_line)] + ([rule] if rule else [])
    prev = next(((d, c, ln) for d, c, ln in reversed(evs) if d != cur), None)
    changed = f"행사일이 {prev[0]:%m/%d}→{cur:%m/%d}로 바뀌어 " if prev and prev[0] > cur else ""
    # 실제로 송부한 날짜 (계획·필요가 아니라 '송부했다'는 기록)
    sent = None
    for c in project_chunks(chunks, project):
        for ln in lines_of(c.text):
            if "품의" in ln and re.search(r"이미\s*.*송부|송부했|송부함|보냈", ln):
                ds = _dates(ln, _year(c, today.year))
                if ds:
                    sent = (ds[0], c, ln)
    if sent:
        ev.append((sent[1].chunk_id, sent[2]))
        if sent[0] > deadline:
            return [Finding("pumui_late", "warn",
                            f"{changed}교비 품의 기한(행사 {PUMUI_DAYS}일 전)은 {deadline:%m/%d}인데 품의 공문은 {sent[0]:%m/%d}에 송부됨 "
                            f"({(sent[0] - deadline).days}일 늦음). 날짜 변경 공문을 보낼 때 행정실에 늦은 품의 처리 가능 여부를 함께 확인",
                            ev)]
        return [Finding("pumui_ok", "info", f"교비 품의 {sent[0]:%m/%d} 송부, 기한 {deadline:%m/%d} 이내", ev)]
    if today > deadline:
        return [Finding("pumui_missing", "warn",
                        f"{changed}교비 품의 기한 {deadline:%m/%d}이 지났는데 품의 송부 기록이 자료에 없음 → 사무국 송부 여부 확인", ev)]
    return [Finding("pumui_due", "info", f"{changed}교비 품의 공문 기한 {deadline:%m/%d} (D-{(deadline - today).days})", ev)]


def check_danunwi(chunks: list[Chunk], project: str, names: dict[str, str] | None = None) -> list[Finding]:
    plan, budget = plan_budget(chunks, project)
    if plan is None:
        return []
    fee = sum(b["amount"] for b in budget if "학생회비" in b["source"])
    if fee < DANUNWI_MIN:
        return []
    rule = rule_line(chunks, "50만원", "단운위")
    # 단운위 결과 보고는 여러 사업을 함께 다뤄 '공통'으로 배정되기도 한다 → 공통 조각은 사업 이름이 나오는 줄만 인정
    words = project_words(project, names)
    ok = [(c, ln) for c in project_chunks(chunks, project, include_common=True) for ln in lines_of(c.text)
          if "단운위" in ln and re.search(r"승인|가결|통과", ln) and (c.project == project or any(w in ln for w in words))]
    if ok:
        return [Finding("danunwi_ok", "info", f"학생회비 {won(fee)} 집행은 단운위 승인 기록이 있음",
                        [(ok[0][0].chunk_id, ok[0][1])] + ([rule] if rule else []))]
    return [Finding("danunwi_missing", "warn", f"학생회비 {won(fee)}로 단운위 심의 대상(세칙 제7조)인데 승인 기록이 자료에 없음",
                    [(plan.chunk_id, _line_with(plan, "합계"))] + ([rule] if rule else []))]


# 행사 뒤에 하는 것이 맞는 업무 (정산·결과 보고·반납 등) → '행사 후 마감' 지적에서 뺀다
POST_EVENT = re.compile(r"정산|결과\s*보고|보고서|회계|반납|철거|회수|후기|설문|평가|사후|감사")


def check_board(chunks: list[Chunk], board: list, project: str, today: date, index=None) -> list[Finding]:
    out = []
    evs = event_dates(chunks, project, today.year)
    event = evs[-1] if evs else None
    for t in board:
        if t.project not in (project, None, "") or t.status == "done" or not t.due:
            continue
        due = date.fromisoformat(t.due)
        src = find_source(index, chunks, project, t.title, t.department)
        ev = [src] if src else [(f"board:{t.id}", f"{t.title} · {t.department} · 기한 {t.due} · {t.status}")]
        if due < today:
            out.append(Finding("overdue", "warn", f"'{t.title}'({t.department}) 기한 {due:%m/%d}이 {(today - due).days}일 지났는데 완료되지 않음 → 가장 먼저 처리", ev))
        elif event and t.project == project and due > event[0] >= today and not POST_EVENT.search(t.title):
            # 사업이 정해지지 않은 업무는 이 사업의 행사일에 묶지 않는다 (자체 점검: 새로 만든 '간식나눔 카드뉴스'(사업 미정)를
            # 가을축제 행사일 전으로 앞당기라고 제안함). 기한 지남·이번 주 마감은 사업과 상관없이 알린다
            # 새 기한: 기획안 일정표의 날짜 → 없으면 행사 3일 전. 오늘보다 앞이면 오늘(이미 지난 날짜는 제안하지 않음)
            new_due = max(_plan_date_for(chunks, project, t.title, today.year) or (event[0] - timedelta(days=3)), today)
            urgent = " (오늘 바로)" if new_due == today else ""
            out.append(Finding("after_event", "warn",
                               f"'{t.title}' 기한 {due:%m/%d}이 행사일 {event[0]:%m/%d}보다 늦음 → {new_due:%m/%d}{urgent}로 앞당기기 제안",
                               ev + [(event[1].chunk_id, event[2])],
                               board={"op": "update", "task_id": t.id, "title": t.title, "due": new_due.isoformat(),
                                      "why": f"행사일 {event[0]:%m/%d} 이전에 끝나야 함"}))
        elif due <= today + timedelta(days=7):
            out.append(Finding("due_soon", "info", f"'{t.title}'({t.department}) 이번 주 마감 {due:%m/%d} (D-{(due - today).days})", ev))
    return out


def _plan_date_for(chunks: list[Chunk], project: str, title: str, year: int) -> date | None:
    want = set(re.findall(r"[가-힣]{2,}", title))
    for c in project_chunks(chunks, project):
        if c.doc_type == "plan" and c.table:
            for r in c.table[1:]:
                line = " ".join(r)
                if want and sum(w in line for w in want) / len(want) >= 0.6:
                    ds = _dates(r[0], year)
                    if ds:
                        return ds[0]
    return None


def check_deadlines(chunks: list[Chunk], project: str, today: date) -> list[Finding]:
    """앞으로 SOON_DAYS 안의 마감: 이 사업의 결정·업무 지시·기획안 일정, '모든 사업'에 걸친 결정, 세칙 제9조 정산 기한"""
    out, seen = [], set()
    end = today + timedelta(days=SOON_DAYS)
    for c in chunks:
        mine = c.project == project
        for ln in lines_of(c.text):
            if not (mine or "모든 사업" in ln):
                continue
            if c.part not in ("결정", "업무지시", "일정", "논의"):
                continue
            # 기한은 '날짜(요일) 까지' 또는 업무 지시의 '기한 날짜', 기획안 일정표의 날짜만 ('소진 시까지' 같은 말에 속지 않게)
            if c.part == "일정":
                ds = [] if re.search(r"행사\s*당일", ln) else _dates(ln, _year(c, today.year))[:1]
            elif c.part == "업무지시":
                m = re.search(r"기한\s*([^)]*\))", ln)
                ds = _dates(m.group(1), _year(c, today.year)) if m else []
            else:
                ds = _dates_until(ln, _year(c, today.year))
            for d in ds:
                # 같은 일이 업무 지시 표와 회의 결정 줄에 두 번 적힌다 → (날짜, 부서)로 하나만
                dept = _DEPT_RE.search(ln)
                key = (d, dept.group() if dept else re.sub(r"\W", "", ln)[:12])
                if today <= d <= end and key not in seen:
                    seen.add(key)
                    text = re.sub(r"^\[업무 지시\]\s*", "", ln)
                    out.append(Finding("deadline", "info", f"{d:%m/%d} 마감 (D-{(d - today).days}): {text}", [(c.chunk_id, ln)]))
    evs = event_dates(chunks, project, today.year)
    rule = rule_line(chunks, "14일 이내", "정산")
    if evs and rule and evs[-1][0] <= today:
        d = evs[-1][0] + timedelta(days=SETTLE_DAYS)
        state = f"D-{(d - today).days}" if d >= today else f"{(today - d).days}일 지남"
        out.append(Finding("settle_due", "warn" if d < today else "info",
                           f"행사({evs[-1][0]:%m/%d}) 후 {SETTLE_DAYS}일 이내 정산서·결과보고서 제출 → {d:%m/%d} ({state})",
                           [rule, (evs[-1][1].chunk_id, evs[-1][2])]))
    out.sort(key=lambda f: f.message)
    return out[:6]


def _same_as_board(f: Finding, board: list) -> bool:
    """보드에 이미 있는 업무의 마감이면 '다가오는 마감'에 다시 적지 않는다"""
    for t in board:
        words = set(re.findall(r"[가-힣]{2,}", t.title))
        if t.due and f.message.startswith(f"{t.due[5:7]}/{t.due[8:10]}") and words and \
                sum(w in f.message for w in words) / len(words) >= 0.5:
            return True
    return False


def check_project(chunks: list[Chunk], board: list, project: str, today: date, index=None,
                  names: dict[str, str] | None = None) -> list[Finding]:
    board_found = check_board(chunks, board, project, today, index)
    deadlines = check_deadlines(chunks, project, today)
    for f in deadlines:
        f.same_as_board = _same_as_board(f, board)
    found = (check_budget(chunks, project) + check_receipts(chunks, project) + check_pumui(chunks, project, today)
             + check_danunwi(chunks, project, names) + board_found + deadlines)
    by_id = {c.chunk_id: c for c in chunks}
    for f in found:   # 인용문을 원문 그대로의 글로 (표 행을 다시 쓴 조각 → 원래 행)
        f.evidence = [(cid, cite(by_id[cid], q) if cid in by_id else q) for cid, q in f.evidence]
    order = {"warn": 0, "info": 1}
    return sorted(found, key=lambda f: (order[f.severity], KIND_ORDER.index(f.kind) if f.kind in KIND_ORDER else 99))
