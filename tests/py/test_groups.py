"""Group Partitioning: 사업 배정 정확도, 공통 그룹, 안건 단위 배정"""
from eval.corpus import load_chunks, load_manifest
from kgb.groups import COMMON, GroupedRetriever, assign_projects, material_group


def test_document_assignment_matches_ground_truth():
    chunks, manifest = load_chunks(), load_manifest()
    assigned = assign_projects(chunks)
    wrong = {f: a.project for f, a in assigned.items() if a.project != manifest[f]["project"]}
    assert wrong == {}


def test_rules_are_common():
    chunks = load_chunks()
    assign_projects(chunks)
    assert {c.project for c in chunks if c.doc_type == "rule"} == {COMMON}


def test_minutes_agendas_are_assigned_separately():
    chunks = load_chunks()
    assign_projects(chunks)
    m14 = [c for c in chunks if c.filename.startswith("제14차") and c.part == "결정"]
    snack = next(c for c in m14 if "기말고사 간식" in c.section)
    supplies = next(c for c in m14 if "비품 정리" in c.section)
    assert snack.project == "간식나눔" and supplies.project == COMMON


def test_settlement_without_title_joins_its_project_group():
    chunks = load_chunks()
    assign_projects(chunks)
    row = next(c for c in chunks if "부스 물품" in c.text and c.doc_type == "settlement")
    assert material_group(row) == ("가을축제", "settlement")


def test_group_search_keeps_common_rules_reachable():
    g = GroupedRetriever(load_chunks())
    hits = g.search("예산보다 돈을 더 쓰면 어떤 절차가 필요해?", project="가을축제", k=10)
    assert any(h.chunk.doc_type == "rule" for h in hits)


def test_task_stage_groups_department_work():
    from kgb.groups import task_group
    assert task_group("재정국", "축제 정산서·결과보고서 제출") == ("재정국", "정산")
    assert task_group("사무국", "음향 리허설") == ("사무국", "집행")
    assert task_group("기획국", "사전 설명회 기획안 초안") == ("기획국", "기획")
    assert task_group("재정국", "간식 구입 리스트·최저가 비교표") == ("재정국", "준비")
