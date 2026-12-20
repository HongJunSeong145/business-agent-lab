"""내용 단위 분할: 문서 유형별 구조를 따르는지, 메타데이터·원문 위치가 맞는지"""
import re

from kgb.ingest.chunk import chunk_document, detect_doc_type
from kgb.ingest.parse import parse_file


def _chunks(manifest, name_part):
    row = next(r for r in manifest if name_part in r["output"])
    return chunk_document(parse_file(row["path"]))


def test_doc_type_matches_ground_truth(manifest):
    for r in manifest:
        doc = parse_file(r["path"])
        assert detect_doc_type(doc.filename, doc.blocks) == r["doc_type"], r["output"]


def test_doc_date_matches_ground_truth_for_minutes(manifest):
    for r in manifest:
        if r["doc_type"] == "minutes":
            assert chunk_document(parse_file(r["path"]))[0].doc_date == r["doc_date"], r["output"]


def test_minutes_split_into_agenda_discussion_decision_and_tasks(manifest):
    cs = _chunks(manifest, "제12차")
    parts = [c.part for c in cs]
    assert parts[0] == "회의정보"
    assert parts.count("결정") == 3 and parts.count("업무지시") == 3
    vendor = [c for c in cs if "대행사 선정" in c.section]
    assert {c.part for c in vendor} == {"논의", "결정"}
    for c in vendor:  # 결정·논의 조각 모두 안건 제목으로 시작 → 조각만 봐도 무슨 안건인지 안다
        assert c.text.startswith("1. 축제 무대·음향 대행사 선정에 관한 건")


def test_decision_due_dates_only_from_until_phrases(manifest):
    cs = _chunks(manifest, "제15차")
    deci = [c for c in cs if c.part == "결정"]
    assert deci[0].due_dates == ["2026-12-08", "2026-12-01"]  # 안건 제목의 '1. 2027'을 기한으로 읽지 않는다
    assert deci[0].departments == ["기획국", "재정국"]
    tasks = [c for c in cs if c.part == "업무지시"]
    assert [t.due_dates for t in tasks] == [["2026-12-08"], ["2026-12-01"], ["2026-12-11"]]


def test_meeting_info_has_no_responsible_departments(manifest):
    info = _chunks(manifest, "제10차")[0]
    assert info.part == "회의정보" and info.departments == []


def test_plan_split_by_section_with_budget_table(manifest):
    cs = _chunks(manifest, "온새미로_v2")
    assert [c.part for c in cs] == ["문서정보", "개요", "목적", "일정", "예산", "역할", "위험 요소와 대응"]
    budget = next(c for c in cs if c.part == "예산")
    assert budget.page == 2 and budget.table[0] == ["항목", "재원", "금액(원)", "비고"]
    assert budget.stage == "기획"


def test_settlement_rows_sum_to_total_row(manifest):
    """정산 파일 자체의 합계가 맞는지: 행 금액 합 == 합계 행 (분할이 행을 빠뜨리지 않았다는 확인도 겸함)"""
    for r in manifest:
        if r["doc_type"] != "settlement":
            continue
        cs = chunk_document(parse_file(r["path"]))
        rows = [c.amount for c in cs if c.part == "집행내역"]
        total = next(c.amount for c in cs if c.part == "정산합계")
        assert sum(rows) == total, r["output"]


def test_settlement_row_keeps_sheet_row_location(manifest):
    cs = _chunks(manifest, "정산_가을축제")
    stage = next(c for c in cs if "무대·음향" in c.text)
    assert stage.sheet == "집행내역" and stage.rows == (2, 2) and stage.amount == 2_400_000
    assert stage.location_label().startswith("시트 '집행내역' 2행")


def test_every_chunk_points_to_real_blocks_and_quotes_exist(manifest):
    """원문 위치 보존: 조각의 block_ids 가 실제 블록이고, (서식 붙인 조각이 아니면) 본문이 그 블록들로 이뤄진다"""
    for r in manifest:
        doc = parse_file(r["path"])
        for c in chunk_document(doc):
            assert c.block_ids and all(0 <= i < len(doc.blocks) for i in c.block_ids)
            if not c.text.startswith("["):
                src = "\n".join(doc.blocks[i].text for i in c.block_ids)
                assert c.text == src, c.chunk_id
            if doc.fmt == "pdf":
                assert c.page is not None


def test_no_fixed_size_splitting(manifest):
    """조각 경계가 문장 중간이 아니다: 모든 조각이 블록 경계에서 끝난다 (글자 수 분할 금지)"""
    for r in manifest:
        doc = parse_file(r["path"])
        for c in chunk_document(doc):
            last = doc.blocks[c.block_ids[-1]].text
            if not c.text.startswith("["):
                assert c.text.endswith(last)


def test_term_detected_for_previous_council_report(manifest):
    cs = _chunks(manifest, "제8대")
    assert cs[0].term == 8 and cs[0].doc_type == "report"
    assert any(re.search(r"리허설", c.text) for c in cs)
