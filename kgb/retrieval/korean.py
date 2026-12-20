"""
한국어 토큰화 (검색용)

하는 일:
    kiwipiepy 형태소 분석으로 문장을 '뜻을 가진 말' 목록으로 바꾼다 (조사·어미 제거).
    학생회 용어 사전(council_terms.txt)을 등록해 '단운위'가 '단/운/위'로 쪼개지지 않게 하고,
    사전에 적힌 같은 뜻의 말(글비대 ↔ 글로벌비즈니스대학)을 함께 넣는다.
입력: 문자열
출력: 토큰 목록 (소문자, 원형)
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from kiwipiepy import Kiwi

_TERMS_FILE = Path(__file__).with_name("council_terms.txt")
# 뜻을 가진 품사: 일반·고유명사, 동사·형용사 어간, 어근, 외국어, 숫자
_KEEP = ("NNG", "NNP", "VV", "VA", "XR", "SL", "SN", "SH")


def load_terms() -> dict[str, list[str]]:
    terms: dict[str, list[str]] = {}
    for line in _TERMS_FILE.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        word, _, syn = line.partition("\t")
        terms[word.strip()] = [s.strip() for s in syn.split(",") if s.strip()]
    return terms


@lru_cache(maxsize=1)
def _kiwi() -> tuple[Kiwi, dict[str, list[str]]]:
    # 여러 낱말 사전(multi.dict)은 끔: 메모리 약 180MB(무료 배포 인스턴스 512MB 에서 시작하다 멈춤).
    # 끄기 전후로 평가 지표가 같은지 확인함 (docs/decisions.md 12-16)
    kiwi = Kiwi(load_multi_dict=False)
    terms = load_terms()
    for w in terms:
        kiwi.add_user_word(w, "NNP", 0)
    return kiwi, terms


@lru_cache(maxsize=4096)
def tokenize(text: str, expand: bool = True) -> tuple[str, ...]:
    """expand=True 면 사전의 같은 뜻 말을 덧붙인다 (한 단계만: 서로를 가리키는 항목이 있어도 끝나도록)"""
    kiwi, terms = _kiwi()
    out: list[str] = []
    for t in kiwi.tokenize(text):
        if t.tag.startswith(_KEEP) or t.tag in _KEEP:
            form = t.form.lower()
            if len(form) == 1 and t.tag in ("VV", "VA"):  # '하', '되' 같은 한 글자 어간은 뜻이 약하다
                continue
            out.append(form)
            if expand:
                for syn in terms.get(t.form, []):
                    out.extend(tokenize(syn, expand=False))
    return tuple(out)


def index_tokens(text: str) -> tuple[str, ...]:
    """검색 색인용 토큰 = 형태소 + 어절별 글자 2-gram.
    2-gram 을 덧붙이는 이유: 형태소 분석이 틀려도('다과비' → 다/과/비, '정산' → 정) 글자 조각으로는 맞출 수 있다.
    2-gram 토큰은 '#'으로 시작해 형태소와 섞이지 않게 한다."""
    grams = []
    for word in text.split():
        w = "".join(ch for ch in word if "가" <= ch <= "힣")
        grams += [f"#{w[i:i + 2]}" for i in range(len(w) - 1)]
    return tokenize(text) + tuple(grams)
