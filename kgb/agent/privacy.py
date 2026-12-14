"""
개인정보 가리기 (외부 LLM 으로 보내기 전에 반드시 거친다)

하는 일: 전화번호·이메일·학번·주민등록번호·계좌번호, '이름: 홍길동'처럼 표시된 이름을 [가림] 표시로 바꾼다.
    정규식 방식이라 문장 속에 그냥 적힌 이름(예: '김민수 학우가')은 잡지 못한다 — 한계로 기록 (docs/decisions.md).
입력: 문자열
출력: 가린 문자열
"""
from __future__ import annotations

import re

_PATTERNS = [
    (re.compile(r"\d{6}\s*-\s*[1-4]\d{6}"), "[주민번호 가림]"),
    (re.compile(r"01[016789][-\s.]?\d{3,4}[-\s.]?\d{4}"), "[전화 가림]"),
    (re.compile(r"0\d{1,2}-\d{3,4}-\d{4}"), "[전화 가림]"),
    (re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "[이메일 가림]"),
    (re.compile(r"(?<!\d)20\d{2}\d{6}(?!\d)"), "[학번 가림]"),                       # 10자리 학번 (2024123456)
    (re.compile(r"(?<![\d-])\d{2,6}-\d{2,6}-\d{2,7}(?:-\d{1,3})?(?![\d-])"), "[계좌 가림]"),
    (re.compile(r"((?:이름|성명|예금주|담당자)\s*[:：]\s*)[가-힣]{2,4}"), r"\1[이름 가림]"),
]


def mask(text: str) -> str:
    for pat, rep in _PATTERNS:
        text = pat.sub(rep, text)
    return text
