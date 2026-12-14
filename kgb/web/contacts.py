"""
인적사항·연락처 (학생회 내부 / 학교 / 외부·제휴업체)

하는 일: 사용자가 직접 넣은 연락처를 검사·저장·수정·삭제하고, 화면용으로 구분별로 묶는다.
입력: SQLAlchemy 세션, 폼 값
출력: Contact, 구분별 목록
개인정보 원칙:
    - 미리 넣는 데이터가 없다. 시드(--reset 포함)도 이 표를 건드리지 않는다
    - 에이전트(검색 색인·관찰·외부 LLM)는 이 표를 읽지 않는다 — kgb/agent 와 service.build_workspace 에서 쓰지 않음
    - 전화번호는 화면에서 가운데를 가려 보여 주고, 누르면 전체 번호가 보인다 (옆 사람 눈 가림 수준. 로그인한 사람은 볼 수 있다)
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Contact

CATEGORIES = ["학생회 내부", "학교", "외부·제휴업체"]
LIMITS = {"name": 64, "role": 128, "phone": 32, "email": 128, "memo": 1000}
_PHONE = re.compile(r"^[0-9+()\-\s.]{0,32}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


MESSAGES = {"category": "구분을 골라 주세요.", "name": "이름(또는 업체·기관명)을 적어 주세요.",
            "long": "글자 수가 너무 깁니다 (이름 64자, 소속·직책 128자, 메모 1000자까지).",
            "phone": "전화번호는 숫자와 - 만 적어 주세요.", "email": "이메일 형식이 아닙니다.", "missing": "없는 연락처입니다."}


class ContactError(ValueError):
    """code 만 주소로 돌려보낸다 — 주소에 임의 문장을 넣어 화면에 띄우는 일을 막기 위해"""
    def __init__(self, code: str):
        super().__init__(MESSAGES[code])
        self.code = code


def clean(form: dict) -> dict:
    v = {k: (form.get(k) or "").strip() for k in ("category", *LIMITS)}
    if v["category"] not in CATEGORIES:
        raise ContactError("category")
    if not v["name"]:
        raise ContactError("name")
    if any(len(v[k]) > n for k, n in LIMITS.items()):
        raise ContactError("long")
    if v["phone"] and not _PHONE.match(v["phone"]):
        raise ContactError("phone")
    if v["email"] and not _EMAIL.match(v["email"]):
        raise ContactError("email")
    return v


def save(db: Session, form: dict, user: str | None, cid: int | None = None) -> Contact:
    v = clean(form)
    c = db.get(Contact, cid) if cid else Contact()
    if c is None:
        raise ContactError("missing")
    for k, x in v.items():
        setattr(c, k, x)
    c.updated_by = user
    db.add(c)
    db.commit()
    return c


def delete(db: Session, cid: int) -> None:
    c = db.get(Contact, cid)
    if c:
        db.delete(c)
        db.commit()


def masked(phone: str) -> str:
    """010-1234-5678 → 010-****-5678 (숫자가 7개 미만이면 끝 2자리만 남김)"""
    digits = [i for i, ch in enumerate(phone) if ch.isdigit()]
    if len(digits) < 7:
        hide = digits[:-2]
    else:
        hide = digits[3:-4]
    return "".join("*" if i in set(hide) else ch for i, ch in enumerate(phone))


def grouped(db: Session) -> dict[str, list[Contact]]:
    rows = db.scalars(select(Contact).order_by(Contact.name)).all()
    return {cat: [c for c in rows if c.category == cat] for cat in CATEGORIES}
