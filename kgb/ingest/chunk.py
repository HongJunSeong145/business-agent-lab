"""
내용 단위 분할: 파싱된 블록을 '의미 있는 조각(chunk)'으로 묶고 메타데이터를 붙인다.

하는 일:
    고정 글자 수로 자르지 않고 문서 유형별 구조를 따른다.
      회의록  : 회의 정보 / 안건마다 [논의] [결정] 조각 / 업무 지시 표의 행마다 [업무지시] 조각
      기획안  : 절(1. 개요, 2. 목적, 3. 예산 …)마다 한 조각, 표는 그 절에 포함 + 구조화된 표(table) 보존
      정산    : 집행 내역 행마다 한 조각(항목·재원·금액·증빙), 합계 행은 [정산 합계] 조각
      결과보고·세칙·기타 : 제목(절·조)마다 한 조각
    각 조각에 원문 위치(블록 번호, PDF 쪽, 시트·행)와 메타데이터(문서 유형, 작성일, 기수, 부서, 기한, 진행 단계)를 붙인다.
    사업명(project)은 여기서 정하지 않는다 → Group Partitioning(kgb/groups.py)이 배정한다.
입력:
    ParsedDoc (kgb/ingest/parse.py)
출력:
    list[Chunk]
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .parse import Block, ParsedDoc

DEPARTMENTS = ["기획국", "재정국", "사무국", "홍보국", "집행국", "회장", "부회장"]
_DEPT_RE = re.compile("|".join(sorted(DEPARTMENTS, key=len, reverse=True)))
_ROMAN = re.compile(r"^[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\.\s*")
_NUMBERED = re.compile(r"^\d+\.\s*\S")
_ARTICLE = re.compile(r"^제\s*\d+\s*조")
_TASK_TABLE = re.compile(r"(국서|부서)별\s*업무\s*지시|업무\s*분장|역할\s*분담|업무\s*배정|담당\s*업무|할\s*일\s*정리")
_SECTION = re.compile(r"^\[[^\]]*안건[^\]]*\]$|^(보고|논의|심의|기타)\s*(및\s*\S+\s*)?안건$")   # 로마 숫자 없이 '[논의 안건]'
_AGENDA = re.compile(r"^(안건\s*\d*\s*[:：.]|\d+\.\s*\S)")
_DEPT_COLS = ("단위", "부서", "국서", "담당")
_WHAT_COLS = ("업무", "할 일", "할일", "내용", "사항")
_DUE_COLS = ("기한", "마감", "까지", "일정")
_SPLIT_OVER = 700  # 한 절이 이보다 길면 블록 경계에서 나눈다 (글자 수로 자르지 않음)


@dataclass
class Chunk:
    chunk_id: str
    filename: str
    doc_type: str          # minutes | plan | settlement | report | rule | budget | manual | promo | other
    section: str           # 제목 경로, 예: "Ⅲ. 논의 및 심의 안건 > 1. 축제 … 에 관한 건"
    part: str              # 회의정보 | 보고 | 논의 | 결정 | 업무지시 | 기타 | 개요 | 예산 | 집행내역 | 정산합계 …
    text: str              # 검색 대상 본문 (표의 행은 '[업무 지시] 부서: …' 처럼 다시 쓴 글일 수 있다)
    block_ids: list[int]   # 원문 위치: 이 조각을 이루는 블록 번호 (근거 카드 하이라이트용)
    page: int | None = None
    sheet: str | None = None
    rows: tuple[int, int] | None = None
    doc_title: str = ""
    doc_date: str | None = None   # YYYY-MM-DD
    term: int | None = None       # 학생회 기수 (제9대 → 9)
    departments: list[str] = field(default_factory=list)
    due_dates: list[str] = field(default_factory=list)
    stage: str | None = None      # 기획 | 준비 | 집행 | 정산
    amount: int | None = None     # 정산 행의 금액
    table: list[list[str]] | None = None  # 표가 있으면 행 목록 (머리 행 포함)
    project: str | None = None    # groups.py 가 채운다
    source: str = ""              # 원문 그대로의 글 (블록 글을 이어 붙임). 인용문은 여기에 있어야 한다

    def location_label(self) -> str:
        """근거 카드에 보이는 위치 표시"""
        where = []
        if self.page:
            where.append(f"{self.page}쪽")
        if self.sheet:
            where.append(f"시트 '{self.sheet}'" + (f" {self.rows[0]}행" if self.rows else ""))
        label = self.section or self.part
        if not (self.sheet and label == f"시트 {self.sheet}"):   # 시트 이름을 두 번 쓰지 않는다
            where.append(label)
        return " · ".join(where)


# ── 문서 수준 메타데이터 ──────────────────────────────────────────────────────
def detect_doc_type(filename: str, blocks: list[Block]) -> str:
    keys = [("회의록", "minutes"), ("기획안", "plan"), ("기획서", "plan"), ("정산", "settlement"), ("결산", "settlement"),
            ("결과보고", "report"), ("세칙", "rule"), ("회칙", "rule"), ("규정", "rule"),
            ("예산", "budget"), ("매뉴얼", "manual"), ("메뉴얼", "manual"), ("운영 계획", "manual"), ("운영계획", "manual"),
            ("홍보", "promo"), ("포스터", "promo"), ("카드뉴스", "promo"), ("보도자료", "promo"), ("안내문", "promo")]
    head = " ".join(b.text for b in blocks[:3])
    for source in (filename, head):
        for word, t in keys:
            if word in source:
                return t
    if any(b.kind == "row" and b.header and any("금액" in h for h in b.header) for b in blocks):
        return "settlement"
    if re.search(r"(정기|임시|운영|집행부)?\s*회의", filename + " " + head):   # '16차 정기회의.docx', '12월 10일 임시회의'
        return "minutes"
    return "other"


def _ymd(y, m, d) -> str:
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def detect_doc_date(filename: str, blocks: list[Block]) -> str | None:
    for b in blocks[:8]:
        m = re.search(r"(20\d\d)\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일", b.text)
        if m:
            return _ymd(*m.groups())
    m = re.search(r"(20\d\d)(\d\d)(\d\d)", filename)
    return _ymd(*m.groups()) if m else None


def detect_term(blocks: list[Block]) -> int | None:
    for b in blocks[:5]:
        m = re.search(r"제\s*(\d+)\s*대", b.text)
        if m:
            return int(m.group(1))
    return None


_MD = r"(?<![\d/.])(\d{1,2})\s*(?:월\s*|\.\s*|/)(\d{1,2})(?![\d/])\s*일?"
_UNTIL_AFTER = r"\s*(?:\([월화수목금토일]\))?\s*(?:까지|마감)"


def find_due_dates(text: str, year: int | None, until_only: bool = False, after: str | None = None) -> list[str]:
    """'11월 3일', '11. 3(화)', '12/10', '10월 23일(금)까지', '(~12/16)' → ISO 날짜. 연도는 문서 연도를 쓴다
    (문서 날짜보다 석 달 넘게 앞서면 다음 해: 12월 회의의 '1/5'는 이듬해 1월).
    until_only=True 면 '…까지'·'…마감'이 붙거나 '~'가 앞선 날짜만 기한으로 본다 (행사일·안건 번호를 기한으로 오인하지 않게)."""
    if not year:
        return []
    out = []
    pattern = (r"(?:~\s*" + _MD + "|" + _MD + _UNTIL_AFTER + ")") if until_only else _MD
    for m in re.finditer(pattern, text):
        g = [x for x in m.groups() if x is not None]
        mo, d = int(g[0]), int(g[1])
        if 1 <= mo <= 12 and 1 <= d <= 31:
            y = year
            if after and (int(after[5:7]) - mo) > 3:   # 12월 문서의 1월 기한
                y += 1
            iso = _ymd(y, mo, d)
            if iso not in out:
                out.append(iso)
    return out


_STAGE_BY_TYPE = {"plan": "기획", "budget": "기획", "minutes": "준비", "promo": "준비", "manual": "집행", "settlement": "정산", "report": "정산"}


# ── 공통 도우미 ────────────────────────────────────────────────────────────
class _Builder:
    def __init__(self, doc: ParsedDoc, doc_type: str):
        self.doc, self.doc_type = doc, doc_type
        self.title = doc.blocks[0].text if doc.blocks else doc.filename
        self.date = detect_doc_date(doc.filename, doc.blocks)
        self.term = detect_term(doc.blocks)
        self.chunks: list[Chunk] = []

    def add(self, blocks: list[Block], section: str, part: str, text: str | None = None, **extra) -> Chunk | None:
        if not blocks:
            return None
        body = text if text is not None else "\n".join(b.text for b in blocks)
        pages = [b.page for b in blocks if b.page]
        rows = [b.row for b in blocks if b.row]
        year = int(self.date[:4]) if self.date else None
        due = find_due_dates(body, year, until_only=(part == "결정"), after=self.date) if part in ("결정", "업무지시") else []
        depts_text = "" if part in ("회의정보", "문서정보") else body  # 참석자·작성자 줄의 부서명은 담당이 아님
        c = Chunk(
            chunk_id=f"{self.doc.filename}#{len(self.chunks) + 1}",
            filename=self.doc.filename, doc_type=self.doc_type, section=section, part=part, text=body,
            block_ids=[b.index for b in blocks], page=pages[0] if pages else None,
            sheet=blocks[0].sheet, rows=(min(rows), max(rows)) if rows else None,
            doc_title=self.title, doc_date=self.date, term=self.term,
            departments=sorted(set(_DEPT_RE.findall(depts_text)), key=DEPARTMENTS.index),
            due_dates=due, stage=_STAGE_BY_TYPE.get(self.doc_type), source="\n".join(b.text for b in blocks), **extra,
        )
        self.chunks.append(c)
        return c


def _table_rows(blocks: list[Block]) -> list[list[str]] | None:
    rows = [b.cells for b in blocks if b.kind == "row" and b.cells]
    return rows or None


# ── 회의록 ──────────────────────────────────────────────────────────────────
def _chunk_minutes(doc: ParsedDoc, bld: _Builder) -> None:
    roman = ""          # 현재 큰 절 (Ⅲ. 논의 및 심의 안건)
    agenda: Block | None = None
    body: list[Block] = []
    info: list[Block] = []
    in_task_table = False

    def part_for(roman_title: str) -> str:
        if "보고" in roman_title:
            return "보고"
        if "기타" in roman_title:
            return "기타"
        return "논의"

    def flush():
        nonlocal body
        if agenda is None and not body:
            return
        section = " > ".join(x for x in (roman, agenda.text if agenda else "") if x)
        head = [agenda] if agenda else []
        disc = [b for b in body if not _is_decision(b.text)]
        deci = [b for b in body if _is_decision(b.text)]
        if disc or not deci:  # 결정만 있는 안건에는 빈 [논의] 조각을 만들지 않는다
            bld.add(head + disc, section, part_for(roman))
        if deci:
            bld.add(head + deci, section, "결정")
        body = []

    for i, b in enumerate(doc.blocks):
        t = b.text
        if i == 0:
            info.append(b)
            continue
        if _TASK_TABLE.search(t) and b.kind != "row":
            flush()
            agenda, in_task_table = None, True
            continue
        if b.kind == "row" and (in_task_table or _is_task_header(b.header)):
            if b.cells == b.header:
                continue
            dept, what, due = _task_cells(b)
            if dept:
                bld.add([b], "국서별 업무 지시 사항", "업무지시", text=f"[업무 지시] {dept}: {what} (기한 {due})")
                continue
        in_task_table = False
        if _ROMAN.match(t) or _SECTION.match(t):
            flush()
            roman, agenda = t, None
            continue
        if _AGENDA.match(t) and not t.startswith("->") and (roman or not _is_info(t)):
            flush()
            agenda = b
            continue
        if not roman and agenda is None:
            info.append(b)  # 일시·장소·참석·작성
            continue
        body.append(b)
    flush()
    bld.add(info, "회의 정보", "회의정보")
    # 회의 정보 조각을 맨 앞으로 (원문 순서 유지)
    bld.chunks.sort(key=lambda c: c.block_ids[0])


_LEAD = re.compile(r"^(?:->|→|=>|[-•*·▶>]|결정\s*(?:사항)?\s*[:：]?|의결\s*(?:사항)?\s*[:：]?|합의\s*[:：]?)\s*")
_DUE_MARK = re.compile(r"까지|마감|~\s*\d")


def strip_lead(text: str) -> str:
    """줄 앞의 표시('->', '- ', '결정:', '[홍보국]'의 괄호)를 떼어 '홍보국 …'으로"""
    prev = None
    while prev != text:
        prev, text = text, _LEAD.sub("", text.strip(), count=1)
    return re.sub(r"^\[([^\]]+)\]\s*", r"\1 ", text)


def task_line_dept(text: str) -> str | None:
    """'홍보국은 12월 4일까지 …', '[재정국] … (~12/12)', '사무국: … 12월 19일까지' 처럼 국서로 시작하고 기한이 붙은 줄의 국서"""
    s = strip_lead(text)
    m = _DEPT_RE.match(s)
    return m.group(0) if m and _DUE_MARK.search(s) else None


def _is_decision(text: str) -> bool:
    return (text.startswith("->") or text.startswith("→") or "의결" in text[:8] or bool(re.match(r"결정\s*(사항)?\s*[:：]", text))
            or task_line_dept(text) is not None)


def _is_info(text: str) -> bool:
    return bool(re.match(r"^(일시|장소|참석|불참|작성|사회|서기|기록)\s*[:：]", text))


def _col(cells: dict[str, str], names: tuple[str, ...]) -> str | None:
    for n in names:                      # 앞의 이름이 우선 ('담당자 | 부서' 이면 부서)
        for h, v in cells.items():
            if n in h:
                return v
    return None


def _is_task_header(header: list[str] | None) -> bool:
    """'부서 | 할 일 | 마감일' 처럼 담당 국서 칸과 기한 칸이 있는 표 = 업무 표 (제목이 무엇이든)"""
    h = header or []
    return any(any(n in x for n in _DEPT_COLS) for x in h) and any(any(n in x for n in _DUE_COLS) for x in h)


def _task_cells(b: Block) -> tuple[str, str, str]:
    cells = dict(zip(b.header or [], b.cells or []))
    dept = _col(cells, _DEPT_COLS) or (b.cells or [""])[0]
    what = _col(cells, _WHAT_COLS) or " ".join((b.cells or [])[1:-1])
    due = _col(cells, _DUE_COLS) or (b.cells or [""])[-1]
    m = _DEPT_RE.search(dept)
    return (m.group(0) if m else dept.strip()), what.strip(), due.strip()


# ── 정산 ────────────────────────────────────────────────────────────────────
def _amount(text: str) -> int | None:
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else None


def _chunk_settlement(doc: ParsedDoc, bld: _Builder) -> None:
    rows = [b for b in doc.blocks if b.kind == "row"]
    if bld.date is None:  # 정산 자료의 작성일 = 집행 일자 중 가장 늦은 날
        dates = [c for b in rows for c in (b.cells or []) if re.fullmatch(r"20\d\d-\d\d-\d\d", c)]
        bld.date = max(dates) if dates else None
    for b in rows:
        if b.cells == b.header:
            continue
        header = b.header or []
        cells = list(b.cells or []) + [""] * max(0, len(header) - len(b.cells or []))
        # 빈 증빙 칸은 '없음'으로 적는다: 증빙이 없다는 사실 자체가 정산 점검의 신호다
        is_total = any("합계" in (c or "") for c in cells[:3])
        pairs = [(h, v or ("없음" if "증빙" in h and not is_total else "")) for h, v in zip(header, cells)]
        pairs = [(h, v) for h, v in pairs if v]
        text = " | ".join(f"{h}: {v}" for h, v in pairs)
        amount_col = next((i for i, h in enumerate(header) if "금액" in h), None)
        amount = _amount(cells[amount_col]) if amount_col is not None else None
        part = "정산합계" if is_total else ("집행내역" if amount_col is not None else (b.sheet or "표"))
        bld.add([b], f"시트 {b.sheet}" if b.sheet else "정산", part, text=f"[{part}] {text}", amount=amount)
    # 표 밖의 글(제목·메모)이 있으면 한 조각으로
    others = [b for b in doc.blocks if b.kind != "row"]
    if others:
        bld.add(others, "메모", "메모")


# ── 기획안·결과보고·세칙·기타: 절 단위 ────────────────────────────────────────
def _is_section_heading(b: Block, doc_type: str) -> bool:
    t = b.text
    if b.kind == "heading" and b.index > 0:
        return True
    if b.kind == "row":
        return False
    if _ROMAN.match(t) or _ARTICLE.match(t):
        return True
    # "1. 개요" 처럼 짧고 콜론이 없는 번호 제목 ("1. 행사명: …" 같은 목록 항목은 제외)
    return bool(re.match(r"^\d+\.\s*[^:：]{1,20}$", t)) and doc_type != "minutes"


def _part_name(heading: str) -> str:
    name = re.sub(r"^(\d+\.|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\.|제\s*\d+\s*조)\s*", "", heading).strip()
    return re.sub(r"[()（）]", "", name)[:20] or heading[:20]


def _chunk_sections(doc: ParsedDoc, bld: _Builder) -> None:
    info: list[Block] = []
    heading: Block | None = None
    body: list[Block] = []

    def flush():
        if heading is None:
            return
        part = _part_name(heading.text)
        # 너무 긴 절은 블록 경계에서 나눈다 (제목은 각 조각에 반복)
        groups, cur, size = [], [], 0
        for b in body:
            if cur and size + len(b.text) > _SPLIT_OVER and b.kind != "row":
                groups.append(cur)
                cur, size = [], 0
            cur.append(b)
            size += len(b.text)
        groups.append(cur)
        for g in groups:
            bld.add([heading] + g, heading.text, part, table=_table_rows(g))

    for i, b in enumerate(doc.blocks):
        if i > 0 and _is_section_heading(b, bld.doc_type):
            flush()
            heading, body = b, []
        elif heading is None:
            info.append(b)
        else:
            body.append(b)
    flush()
    bld.add(info, "문서 정보", "문서정보")
    bld.chunks.sort(key=lambda c: c.block_ids[0])


def chunk_document(doc: ParsedDoc, doc_type: str | None = None) -> list[Chunk]:
    """문서 한 개 → 조각 목록. doc_type 을 주지 않으면 파일명·첫머리로 판단"""
    doc_type = doc_type or detect_doc_type(doc.filename, doc.blocks)
    bld = _Builder(doc, doc_type)
    if not doc.blocks:
        return []
    if doc_type == "minutes":
        _chunk_minutes(doc, bld)
    elif doc_type == "settlement":
        _chunk_settlement(doc, bld)
    else:
        _chunk_sections(doc, bld)
    for n, c in enumerate(bld.chunks, start=1):  # 정렬 후 번호를 다시 매긴다
        c.chunk_id = f"{doc.filename}#{n}"
    return bld.chunks
