"""
계정·데모 자료 넣기: python -m kgb.web.seed --user 아이디 [--demo] [--reset]

하는 일:
    - 계정을 만든다. 비밀번호는 KGB_ADMIN_PASSWORD 환경 변수에서 읽고, 없으면 무작위로 만들어 한 번만 화면에 보여 준다.
      (비밀번호를 코드·저장소에 적지 않는다)
    - --demo: data/demo/files 의 가상 자료를 DB 에 넣고 사업 그룹을 배정한다. 시연에서 직접 올릴 파일(--holdout)은 뺀다.
      KGB_TODAY 이후 날짜의 자료도 뺀다(평가와 같은 기준). 업무 보드에 데모 업무 몇 개를 넣는다.
    - --reset: 자료·사업·보드·체크리스트·소식·실행 기록을 지운다 (계정·연락처는 유지)
    - --reset-once 표시: 그 표시로 아직 지운 적이 없을 때만 한 번 지운다 (배포에서 데모 자료를 걷어 낼 때)
입력: 명령행 인자, 환경 변수 DATABASE_URL·KGB_ADMIN_PASSWORD
출력: DB
"""
from __future__ import annotations

import argparse
import os
import secrets
from pathlib import Path

from sqlalchemy import delete, select

from kgb.groups import DEMO_PROJECTS, assign_projects

from .auth import hash_password
from .db import (Activity, AgentRun, AgentStep, ChecklistItem, Document, Feedback, Project, Proposal, SessionLocal, Setting,
                 TaskRow, User, init_db)
from .service import parse_document, today

DEMO_FILES = Path(__file__).resolve().parents[2] / "data" / "demo" / "files"
HOLDOUT = ["제14차_정기회의록_20261117.docx", "정산_꿀잠키트.xlsx"]
# 데모 기준일(11/18) 의 보드: 모두 데모 회의록 업무 지시·기획안 일정에 있는 업무 (data/demo/source).
# - 끝난 일은 done. 전기 사용량 확인(11/10)은 완료 기록이 없어 기한 지남으로 둠
# - 배치도는 일부러 옛 일정(11/24) 그대로 → 행사(11/20) 뒤라 에이전트가 짚어야 함 (시나리오 S06·W01)
# - 정산(12/4)은 행사 뒤가 맞는 업무 → 짚으면 안 됨
DEMO_BOARD = [
    ("축제 기획안 초안 작성", "기획국", "2026-10-23", "done", "가을축제"),
    ("무대·음향 대행사 견적 3곳 수집", "사무국", "2026-10-27", "done", "가을축제"),
    ("재원별 예산표 작성", "재정국", "2026-10-27", "done", "가을축제"),
    ("가람사운드 계약서 초안 확인", "사무국", "2026-11-03", "done", "가을축제"),
    ("변경 일정 반영 기획안 수정", "기획국", "2026-11-09", "done", "가을축제"),
    ("축제 포스터 시안 제출", "홍보국", "2026-11-10", "done", "가을축제"),
    ("포스터 게시 시작", "홍보국", "2026-11-10", "done", "가을축제"),
    ("푸드트럭 전기 사용량 확인·발전기 대여 검토", "집행국", "2026-11-10", "todo", "가을축제"),
    ("음향 리허설", "사무국", "2026-11-19", "todo", "가을축제"),
    ("푸드트럭·부스 배치도 확정", "집행국", "2026-11-24", "todo", "가을축제"),
    ("정산 완료 및 결과보고서 제출", "재정국", "2026-12-04", "todo", "가을축제"),
]


def ensure_user(db, username: str, password: str | None) -> str | None:
    """비밀번호를 주면 그 값으로 맞춘다. 안 주면 새 계정일 때만 무작위로 만들고, 있는 계정은 그대로 둔다(재시작해도 안 바뀜)."""
    shown = None
    u = db.scalar(select(User).where(User.username == username))
    if u and not password:
        return None
    if not password:
        password = shown = secrets.token_urlsafe(10)
    if u:
        u.password_hash = hash_password(password)
    else:
        db.add(User(username=username, password_hash=hash_password(password)))
    db.commit()
    return shown


def load_demo(db, holdout: list[str]) -> int:
    docs = []
    for p in sorted(DEMO_FILES.iterdir()):
        if p.name in holdout or p.name.startswith("."):
            continue
        d = db.scalar(select(Document).where(Document.filename == p.name)) or Document(filename=p.name)
        d.content = p.read_bytes()
        d.uploaded_by = "seed"
        docs.append(d)
    chunks, kept, t0 = [], [], today().isoformat()
    for d in docs:
        _, cs = parse_document(d)
        d.doc_type, d.doc_date = (cs[0].doc_type, cs[0].doc_date) if cs else ("other", None)
        if d.doc_date and d.doc_date > t0:   # '오늘'(KGB_TODAY) 이후 날짜의 자료는 아직 없는 것으로 (평가와 같은 기준)
            continue
        kept.append(d)
        chunks += cs
    docs = kept
    for key, name in DEMO_PROJECTS.items():   # 데모 자료를 넣을 때만 데모 사업을 만든다 (실제 사용은 빈 사업표에서 시작)
        if not db.scalar(select(Project).where(Project.key == key)):
            db.add(Project(key=key, name=name, created_by="seed"))
    for name, a in assign_projects(chunks, DEMO_PROJECTS).items():
        next(d for d in docs if d.filename == name).project = a.project
    db.add_all(docs)
    for title, dept, due, status, project in DEMO_BOARD:
        if not db.scalar(select(TaskRow).where(TaskRow.title == title)):
            db.add(TaskRow(title=title, department=dept, due=due, status=status, project=project))
    db.commit()
    return len(docs)


def reset(db) -> None:
    """자료·사업·보드·체크리스트·소식·실행 기록을 지운다. 계정과 연락처(사용자가 직접 넣은 개인정보)는 남긴다"""
    for model in (Feedback, Proposal, AgentStep, AgentRun, ChecklistItem, Activity, TaskRow, Document, Project):
        db.execute(delete(model))
    db.commit()


def reset_once(db, token: str) -> bool:
    """같은 표시(token)로는 한 번만 지운다. 배포 시작 명령에 넣어도 재시작(잠들었다 깨어남)마다 지우지 않게"""
    s = db.get(Setting, "reset_token")
    if s and s.value == token:
        return False
    reset(db)
    if s:
        s.value = token
    else:
        db.add(Setting(key="reset_token", value=token))
    db.commit()
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description="KGB_Agent 계정·데모 자료")
    ap.add_argument("--user", default=os.environ.get("KGB_ADMIN_USER", "council"))
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--reset-once", default="", help="이 표시로 아직 지운 적이 없을 때만 한 번 지운다 (배포용)")
    ap.add_argument("--holdout", nargs="*", default=HOLDOUT, help="데모 자료 중 넣지 않을 파일 (시연에서 직접 업로드)")
    args = ap.parse_args(argv)
    init_db()
    db = SessionLocal()
    if args.reset:
        reset(db)
    if args.reset_once and reset_once(db, args.reset_once):
        print(f"자료를 한 번 비웠습니다 (표시: {args.reset_once}). 계정·연락처는 그대로입니다.")
    shown = ensure_user(db, args.user, os.environ.get("KGB_ADMIN_PASSWORD"))
    if args.demo:
        n = load_demo(db, args.holdout)
        print(f"데모 자료 {n}개를 넣었습니다 (직접 올릴 파일: {', '.join(args.holdout) or '없음'}).")
    print(f"계정: {args.user}" + (f" / 새 비밀번호: {shown}  (한 번만 표시됩니다)" if shown
                                     else " (비밀번호: KGB_ADMIN_PASSWORD)" if os.environ.get("KGB_ADMIN_PASSWORD")
                                     else " (기존 비밀번호 유지)"))


if __name__ == "__main__":
    main()
