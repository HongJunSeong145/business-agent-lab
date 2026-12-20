"""검색: 한국어 토큰화, 학생회 용어 사전, 하이브리드 검색"""
from eval.corpus import load_chunks
from kgb.retrieval.index import SearchIndex
from kgb.retrieval.korean import index_tokens, tokenize


def test_council_terms_are_not_split():
    toks = tokenize("단운위에서 집행국이 푸드트럭을 섭외했다")
    assert "단운위" in toks and "집행국" in toks and "푸드트럭" in toks


def test_abbreviation_expands_to_full_name_once():
    toks = tokenize("글비대 축제")
    assert "글비대" in toks and "글로벌비즈니스대학" in toks
    assert toks.count("글비대") == 1  # 서로를 가리키는 항목이 있어도 한 단계만 펼친다


def test_bigrams_cover_morpheme_errors():
    assert "#다과" in index_tokens("특강 다과비는 얼마")


def _index():
    return SearchIndex(load_chunks())


def test_missing_evidence_row_is_found():
    hits = _index().search("증빙 없는 지출이 있어?", k=10)
    assert any("영수증 분실" in h.chunk.text for h in hits)


def test_where_filter_limits_scope():
    hits = _index().search("예산", k=10, where=lambda c: c.doc_type == "plan")
    assert hits and all(h.chunk.doc_type == "plan" for h in hits)


def test_coverage_is_share_of_query_terms():
    h = _index().search("안전요원 몇 명", k=1)[0]
    assert "4명 × 4시간" in h.chunk.text and h.coverage == 1.0
