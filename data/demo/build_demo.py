"""
데모 자료 생성기

하는 일:
    data/demo/source/*.md (사람이 읽고 고치는 원본)를 manifest.csv 에 적힌 실제 파일 형식
    (docx, pdf, hwpx, xlsx, txt)으로 바꿔 data/demo/files/ 에 저장한다.
    에이전트는 이 '실제 형식' 파일을 업로드받아 파싱하므로, 파서·분할기가 형식별로 시험된다.
입력:
    source/*.md — 아주 작은 마크다운 부분집합
      '# 제목', '## 소제목', '| 표 |'(두 번째 줄 |---| 은 구분선), '<<<page>>>'(PDF 쪽 나눔),
      'sheet: 이름'(xlsx 시트 시작), 그 밖의 줄은 문단
    manifest.csv — 원본 → 출력 경로, 그리고 정답 메타데이터(사업, 문서 유형, 날짜, 기수)
출력:
    data/demo/files/* (저장소에 커밋한다: 작은 가상 자료이고, 영상 시연 때 바로 업로드하기 위함)

실행:
    python data/demo/build_demo.py
    PDF 생성에는 Chromium 이 필요하다 (CHROME_PATH 환경변수, 기본값은 이 개발 환경의 경로).
"""
from __future__ import annotations

import csv
import html
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path

from docx import Document
from openpyxl import Workbook

HERE = Path(__file__).resolve().parent
CHROME = os.environ.get("CHROME_PATH", "/opt/pw-browsers/chromium-1243/chrome-linux64/chrome")


# ── 원본 읽기: 블록 목록으로 ─────────────────────────────────────────────────
def parse_source(text: str) -> list[dict]:
    """줄을 블록으로 묶는다. 블록: {"kind": title|heading|para|table|page|sheet, ...}"""
    blocks: list[dict] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(set(c) <= {"-", ":"} for c in cells):  # 구분선 |---| 은 버린다
                    rows.append(cells)
                i += 1
            blocks.append({"kind": "table", "rows": rows})
            continue
        if line.startswith("# "):
            blocks.append({"kind": "title", "text": line[2:]})
        elif line.startswith("## "):
            blocks.append({"kind": "heading", "text": line[3:]})
        elif line == "<<<page>>>":
            blocks.append({"kind": "page"})
        elif line.startswith("sheet: "):
            blocks.append({"kind": "sheet", "name": line[7:]})
        else:
            blocks.append({"kind": "para", "text": line})
        i += 1
    return blocks


# ── 형식별 쓰기 ────────────────────────────────────────────────────────────
def write_docx(blocks, out: Path):
    doc = Document()
    for b in blocks:
        if b["kind"] == "title":
            doc.add_heading(b["text"], level=1)
        elif b["kind"] == "heading":
            doc.add_heading(b["text"], level=2)
        elif b["kind"] == "para":
            doc.add_paragraph(b["text"])
        elif b["kind"] == "page":
            doc.add_page_break()
        elif b["kind"] == "table":
            rows = b["rows"]
            t = doc.add_table(rows=len(rows), cols=len(rows[0]))
            t.style = "Table Grid"
            for r, row in enumerate(rows):
                for c, val in enumerate(row):
                    t.cell(r, c).text = val
    doc.save(out)


def write_pdf(blocks, out: Path):
    parts = []
    for b in blocks:
        if b["kind"] == "title":
            parts.append(f"<h1>{html.escape(b['text'])}</h1>")
        elif b["kind"] == "heading":
            parts.append(f"<h2>{html.escape(b['text'])}</h2>")
        elif b["kind"] == "para":
            parts.append(f"<p>{html.escape(b['text'])}</p>")
        elif b["kind"] == "page":
            parts.append('<div style="page-break-after: always"></div>')
        elif b["kind"] == "table":
            trs = "".join("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in row) + "</tr>" for row in b["rows"])
            parts.append(f"<table>{trs}</table>")
    page = f"""<!doctype html><html lang="ko"><meta charset="utf-8"><style>
      body {{ font-family: 'WenQuanYi Zen Hei', 'Noto Sans KR', sans-serif; font-size: 11pt; margin: 2cm; }}
      h1 {{ font-size: 15pt; }} h2 {{ font-size: 12.5pt; margin-top: 1.2em; }} p {{ margin: .25em 0; }}
      table {{ border-collapse: collapse; margin: .5em 0; }} td {{ border: 1px solid #444; padding: 3px 8px; }}
    </style><body>{''.join(parts)}</body></html>"""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "doc.html"
        src.write_text(page, encoding="utf-8")
        subprocess.run(
            [CHROME, "--headless", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer",
             f"--print-to-pdf={out}", src.as_uri()],
            check=True, capture_output=True,
        )


def _hwpx_para(text: str) -> str:
    return f'<hp:p><hp:run><hp:t>{html.escape(text)}</hp:t></hp:run></hp:p>'


def write_hwpx(blocks, out: Path):
    """한글(HWPX) 최소 구조: zip 안의 Contents/section0.xml 에 문단(hp:p)과 표(hp:tbl)"""
    body = []
    for b in blocks:
        if b["kind"] in ("title", "heading", "para"):
            body.append(_hwpx_para(b["text"]))
        elif b["kind"] == "table":
            trs = "".join(
                "<hp:tr>" + "".join(f"<hp:tc><hp:subList>{_hwpx_para(c)}</hp:subList></hp:tc>" for c in row) + "</hp:tr>"
                for row in b["rows"]
            )
            body.append(f"<hp:p><hp:run><hp:tbl>{trs}</hp:tbl></hp:run></hp:p>")
    section = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
               'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">' + "".join(body) + "</hs:sec>")
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/hwp+zip")  # 첫 항목, 무압축
        z.writestr("Contents/section0.xml", section, compress_type=zipfile.ZIP_DEFLATED)


def write_xlsx(blocks, out: Path):
    wb = Workbook()
    wb.remove(wb.active)
    ws = None
    for b in blocks:
        if b["kind"] == "sheet":
            ws = wb.create_sheet(b["name"])
        elif b["kind"] == "table":
            ws = ws or wb.create_sheet("Sheet1")
            for row in b["rows"]:
                ws.append([_cell_value(c) for c in row])
    wb.save(out)


def _cell_value(c: str):
    """'2,400,000' 같은 금액은 숫자 셀로 넣는다 (실제 정산 파일처럼)"""
    digits = c.replace(",", "")
    return int(digits) if digits.isdigit() and len(digits) >= 3 else c


def write_txt(blocks, out: Path):
    lines = []
    for b in blocks:
        if b["kind"] in ("title", "heading", "para"):
            lines.append(b["text"])
        elif b["kind"] == "table":
            lines += [" | ".join(r) for r in b["rows"]]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


WRITERS = {".docx": write_docx, ".pdf": write_pdf, ".hwpx": write_hwpx, ".xlsx": write_xlsx, ".txt": write_txt}


def main():
    (HERE / "files").mkdir(exist_ok=True)
    with open(HERE / "manifest.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            blocks = parse_source((HERE / "source" / row["source"]).read_text(encoding="utf-8"))
            out = HERE / row["output"]
            WRITERS[out.suffix](blocks, out)
            print(f"{row['source']:28} → {out.relative_to(HERE)}")


if __name__ == "__main__":
    main()
