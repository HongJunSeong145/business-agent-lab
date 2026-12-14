"""파싱: 형식별로 글자와 원문 위치가 보존되는지, 읽지 못한 부분을 알려 주는지"""
import zipfile

import pytest

from kgb.ingest.parse import UnsupportedFormat, parse_file


def test_all_demo_files_parse_without_warnings(manifest):
    for row in manifest:
        doc = parse_file(row["path"])
        assert doc.blocks, row["output"]
        assert doc.warnings == [], (row["output"], doc.warnings)


def test_pdf_keeps_page_numbers(manifest):
    doc = parse_file(next(r["path"] for r in manifest if r["output"].endswith("온새미로_v2.pdf")))
    budget_rows = [b for b in doc.blocks if b.kind == "row" and "무대·음향 대행" in b.text]
    assert budget_rows and budget_rows[0].page == 2  # 예산 표는 2쪽
    assert budget_rows[0].header[:3] == ["항목", "재원", "금액(원)"]


def test_pdf_rejoins_lines_wrapped_at_page_width(manifest):
    doc = parse_file(next(r["path"] for r in manifest if r["output"].startswith("files/제12차")))
    texts = [b.text for b in doc.blocks]
    assert any(t.endswith("발전기 대여 필요 여부를 11월 10일까지 보고") for t in texts)
    assert "고" not in texts
    assert texts[0].endswith("정기회의록")  # 큰 글씨 제목은 다음 줄과 붙이지 않는다


def test_xlsx_keeps_sheet_and_row(manifest):
    doc = parse_file(next(r["path"] for r in manifest if r["output"] == "files/정산_꿀잠키트.xlsx"))
    assert {b.sheet for b in doc.blocks} == {"집행내역", "수혜자"}
    kit = next(b for b in doc.blocks if "간식 키트" in b.text)
    assert kit.row == 2 and "432,000" in kit.cells


def test_hwpx_reads_paragraphs_and_tables(manifest):
    doc = parse_file(next(r["path"] for r in manifest if r["output"].endswith("취업특강.hwpx")))
    assert any(b.kind == "row" and "강사료" in b.text for b in doc.blocks)
    assert any(b.kind == "para" and "데모관 대강당" in b.text for b in doc.blocks)


def test_hwp_binary_is_refused_with_guidance(tmp_path):
    p = tmp_path / "회의록.hwp"
    p.write_bytes(b"\xd0\xcf\x11\xe0")
    with pytest.raises(UnsupportedFormat, match="PDF 또는 HWPX"):
        parse_file(p)


def test_broken_hwpx_is_reported_not_crashed(tmp_path):
    p = tmp_path / "깨진.hwpx"
    p.write_bytes(b"not a zip")
    doc = parse_file(p)
    assert doc.blocks == [] and any("손상" in w for w in doc.warnings)


def test_empty_pdf_page_is_reported(tmp_path):
    import pdfplumber  # noqa: F401  (pdfplumber 가 쓰는 pypdfium/pdfminer 로 빈 PDF 생성은 번거로워 최소 PDF 직접 작성)
    pdf = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
           b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF")
    p = tmp_path / "스캔.pdf"
    p.write_bytes(pdf)
    doc = parse_file(p)
    assert any("1쪽" in w for w in doc.warnings)


def test_cp949_text_file(tmp_path):
    p = tmp_path / "회의록.txt"
    p.write_bytes("제1차 회의록\n-> 기획국은 기획안 작성".encode("cp949"))
    assert [b.text for b in parse_file(p).blocks] == ["제1차 회의록", "-> 기획국은 기획안 작성"]
