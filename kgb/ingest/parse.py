"""
파일 파싱: 형식이 다른 파일을 '위치가 붙은 블록 목록' 하나로 바꾼다.

하는 일:
    PDF, DOCX, HWPX, XLSX, TXT/MD 를 읽어 문단·제목·표의 행을 원래 순서대로 꺼낸다.
    각 블록에는 원문 위치(PDF 쪽, 엑셀 시트·행, 문서 안 순번)를 붙인다.
    → 나중에 근거 카드가 "어느 파일의 어느 부분"을 정확히 가리킬 수 있게 하기 위함.
    읽지 못한 부분은 예외로 멈추지 않고 warnings 에 "어느 파일의 어디가 안 읽혔는지" 남긴다.
입력:
    파일 경로 (확장자로 형식 판단)
출력:
    ParsedDoc(filename, fmt, blocks=[Block...], warnings=[str...])

HWP(바이너리)는 이번 범위에서 직접 읽지 않는다 → PDF/HWPX 로 저장해 올리도록 안내 (계획서 범위 제외 항목).
"""
from __future__ import annotations

import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
from docx import Document
from docx.table import Table
from openpyxl import load_workbook


@dataclass
class Block:
    kind: str                      # "heading" | "para" | "row"(표의 한 행)
    text: str                      # 사람이 읽는 원문 (표의 행은 셀을 " | "로 이음)
    index: int = 0                 # 문서 안 순번 (0부터) — 원문 위치의 기본 단위
    page: int | None = None        # PDF 쪽 (1부터)
    sheet: str | None = None       # XLSX 시트 이름
    row: int | None = None         # XLSX 행 번호 (엑셀에 보이는 번호)
    cells: list[str] | None = None  # 표의 행이면 셀 값
    header: list[str] | None = None  # 그 행이 속한 표의 머리 행
    table: int | None = None       # 같은 표에 속한 행끼리 같은 번호


@dataclass
class ParsedDoc:
    filename: str
    fmt: str
    blocks: list[Block] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, block: Block) -> None:
        block.index = len(self.blocks)
        self.blocks.append(block)


class UnsupportedFormat(Exception):
    pass


def parse_file(path: str | Path) -> ParsedDoc:
    path = Path(path)
    ext = path.suffix.lower()
    parsers = {".pdf": _parse_pdf, ".docx": _parse_docx, ".hwpx": _parse_hwpx,
               ".xlsx": _parse_xlsx, ".txt": _parse_text, ".md": _parse_text}
    if ext == ".hwp":
        raise UnsupportedFormat("HWP 파일은 직접 읽지 않습니다. 한글에서 PDF 또는 HWPX로 저장해 올려 주세요.")
    if ext not in parsers:
        raise UnsupportedFormat(f"지원하지 않는 형식입니다: {ext}")
    doc = ParsedDoc(filename=path.name, fmt=ext[1:])
    parsers[ext](path, doc)
    if not doc.blocks:
        doc.warnings.append(f"{path.name}: 읽을 수 있는 글자가 없습니다 (스캔 이미지이거나 빈 파일일 수 있음).")
    return doc


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def _add_table(doc: ParsedDoc, rows: list[list[str]], table_no: int, **loc) -> None:
    """표: 첫 행을 머리 행으로 보고, 나머지 행마다 블록 하나"""
    rows = [[_clean(c) for c in r] for r in rows if any(_clean(c) for c in r)]
    if not rows:
        return
    header = rows[0]
    for r in rows:
        doc.add(Block(kind="row", text=" | ".join(r), cells=r, header=header, table=table_no, **loc))


# ── PDF ─────────────────────────────────────────────────────────────────────
# 새 줄의 시작으로 보는 기호: "- ", "->", "1.", "Ⅲ.", "제5조", "※", "[", "#" 등
_LIST_START = re.compile(r"^(-|->|•|※|\[|#|\d+\.|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+\.|제\s*\d+\s*조|[가-하]\.)")


def _size(line: dict) -> float:
    chars = line.get("chars") or [{"size": 0}]
    return round(sum(c["size"] for c in chars) / len(chars), 1)


def _parse_pdf(path: Path, doc: ParsedDoc) -> None:
    table_no = 0
    with pdfplumber.open(path) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            tables = page.find_tables()
            boxes = [t.bbox for t in tables]

            def outside(obj, boxes=boxes):
                cx, cy = (obj["x0"] + obj["x1"]) / 2, (obj["top"] + obj["bottom"]) / 2
                return not any(x0 <= cx <= x1 and top <= cy <= bottom for x0, top, x1, bottom in boxes)

            # 표 밖의 글줄과 표를 위에서 아래 순서로 섞는다
            items: list[tuple[float, str, object]] = []
            lines = [ln for ln in page.filter(outside).extract_text_lines() if _clean(ln["text"])]
            right_edge = max((ln["x1"] for ln in lines), default=0)
            prev = None
            for line in lines:
                text = _clean(line["text"])
                # 쪽 폭에서 접힌 줄 이어 붙이기: 앞 줄이 오른쪽 끝까지 찼고, 이 줄이 목록 기호로 시작하지 않을 때
                if (prev is not None and prev["x1"] >= right_edge - 15 and not _LIST_START.match(text)
                        and abs(_size(prev) - _size(line)) < 0.5):  # 제목(큰 글씨)과 본문은 잇지 않는다
                    top, _, before = items[-1]
                    items[-1] = (top, "line", before + text)  # 한국어는 음절 사이에서도 접히므로 공백 없이 잇는다
                else:
                    items.append((line["top"], "line", text))
                prev = line
            for t in tables:
                items.append((t.bbox[1], "table", t.extract()))
            if not items and page.chars == []:
                doc.warnings.append(f"{path.name} {pno}쪽: 글자를 읽지 못했습니다 (스캔 이미지일 수 있음).")
            for _, kind, val in sorted(items, key=lambda x: x[0]):
                if kind == "line":
                    doc.add(Block(kind="para", text=val, page=pno))
                else:
                    table_no += 1
                    _add_table(doc, val, table_no, page=pno)


# ── DOCX ────────────────────────────────────────────────────────────────────
def _parse_docx(path: Path, doc: ParsedDoc) -> None:
    d = Document(path)
    table_no = 0
    for item in d.iter_inner_content():  # 문단과 표를 문서 순서대로
        if isinstance(item, Table):
            table_no += 1
            _add_table(doc, [[c.text for c in row.cells] for row in item.rows], table_no)
            continue
        text = _clean(item.text)
        if not text:
            continue
        style = (item.style.name if item.style is not None else "") or ""
        kind = "heading" if style.startswith(("Heading", "Title")) else "para"
        doc.add(Block(kind=kind, text=text))


# ── HWPX (한글 XML) ─────────────────────────────────────────────────────────
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _hwpx_text(el: ET.Element) -> str:
    return _clean("".join(t.text or "" for t in el.iter() if _local(t.tag) == "t"))


def _parse_hwpx(path: Path, doc: ParsedDoc) -> None:
    try:
        z = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        doc.warnings.append(f"{path.name}: HWPX 파일 구조가 손상되어 읽지 못했습니다.")
        return
    sections = sorted(n for n in z.namelist() if re.match(r"Contents/section\d+\.xml$", n))
    table_no = 0
    for name in sections:
        try:
            root = ET.fromstring(z.read(name))
        except ET.ParseError:
            doc.warnings.append(f"{path.name} {name}: 본문 XML을 읽지 못했습니다.")
            continue
        for p in (c for c in root if _local(c.tag) == "p"):  # 본문 문단 (표 안 문단은 표에서 처리)
            tbls = [e for e in p.iter() if _local(e.tag) == "tbl"]
            if tbls:
                for tbl in tbls:
                    table_no += 1
                    rows = [[_hwpx_text(tc) for tc in tr if _local(tc.tag) == "tc"] for tr in tbl if _local(tr.tag) == "tr"]
                    _add_table(doc, rows, table_no)
            else:
                text = _hwpx_text(p)
                if text:
                    doc.add(Block(kind="para", text=text))


# ── XLSX (정산 자료) ─────────────────────────────────────────────────────────
def _fmt_cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{v:,.0f}" if float(v).is_integer() else f"{v:,}"
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    return str(v)


def _parse_xlsx(path: Path, doc: ParsedDoc) -> None:
    wb = load_workbook(path, data_only=True, read_only=True)
    for table_no, ws in enumerate(wb.worksheets, start=1):
        header: list[str] | None = None
        for rno, values in enumerate(ws.iter_rows(values_only=True), start=1):
            cells = [_clean(_fmt_cell(v)) for v in values]
            while cells and not cells[-1]:
                cells.pop()
            if not any(cells):
                continue
            header = header or cells
            doc.add(Block(kind="row", text=" | ".join(cells), cells=cells, header=header,
                          sheet=ws.title, row=rno, table=table_no))
        if header is None:
            doc.warnings.append(f"{path.name} 시트 '{ws.title}': 빈 시트입니다.")


# ── TXT / MD ────────────────────────────────────────────────────────────────
def _parse_text(path: Path, doc: ParsedDoc) -> None:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        doc.warnings.append(f"{path.name}: 글자 인코딩을 알 수 없어 읽지 못했습니다.")
        return
    table: list[list[str]] = []
    table_no = 0

    def flush():
        nonlocal table, table_no
        if table:
            table_no += 1
            _add_table(doc, table, table_no)
            table = []

    for line in text.splitlines():
        s = line.strip()
        if "|" in s and s.count("|") >= 2:  # "단위 | 업무 | 기한" 같은 표 행
            cells = [c.strip() for c in s.strip("|").split("|")]
            if not all(set(c) <= set("-: ") for c in cells):
                table.append(cells)
            continue
        flush()
        if s:
            kind = "heading" if s.startswith("#") else "para"
            doc.add(Block(kind=kind, text=_clean(s.lstrip("#"))))
    flush()
