"""
DB 모델 (SQLAlchemy). 웹과 휴대폰이 같은 서버·같은 DB 를 쓴다.

하는 일: 사용자, 올린 자료(원본 바이트 포함), 업무 보드, 에이전트 실행과 스텝(결정 기록), 보드 변경 제안, 피드백,
    인적사항·연락처(사용자가 직접 입력), 업무 체크리스트, 활동 기록(소식·업무 스레드)을 저장한다.
입력: DATABASE_URL (없으면 var/kgb.sqlite3)
출력: 세션 팩토리 SessionLocal, 모델 클래스
표 이름은 모두 kgb2_ 로 시작한다: Project 1 과 같은 PostgreSQL 을 써도 users·tasks 등 이름이 겹치지 않게.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, LargeBinary, String, Text, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

ROOT = Path(__file__).resolve().parents[2]


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        # Render 등은 postgres:// 로 준다 → psycopg(3) 드라이버를 명시
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix):]
        return url
    (ROOT / "var").mkdir(exist_ok=True)
    return f"sqlite:///{ROOT / 'var' / 'kgb.sqlite3'}"


class Base(DeclarativeBase):
    # SQLite 는 지운 행의 번호를 다시 쓴다 → 휴지통에서 같은 번호로 복구할 수 없게 됨. AUTOINCREMENT 로 막는다
    # (PostgreSQL 시퀀스는 원래 다시 쓰지 않음)
    __table_args__ = {"sqlite_autoincrement": True}


class User(Base):
    __tablename__ = "kgb2_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(256))


class Document(Base):
    __tablename__ = "kgb2_documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), unique=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    doc_type: Mapped[str] = mapped_column(String(32), default="other")
    doc_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    project: Mapped[str | None] = mapped_column(String(64), nullable=True)   # None = 아직 배정 전
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    uploaded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 지금 버전 번호 (새 버전을 처음 올릴 때 정함, 비면 1). 이전 버전을 지워도 지금 번호가 바뀌지 않게 따로 둔다
    version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class TaskRow(Base):
    __tablename__ = "kgb2_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    department: Mapped[str] = mapped_column(String(32))
    due: Mapped[str | None] = mapped_column(String(10), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="todo")
    project: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assignee: Mapped[str | None] = mapped_column(String(64), nullable=True)        # 담당자 (이름, 자유 입력)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=datetime.now)


class ChecklistItem(Base):
    """업무를 쪼갠 할 일. 진행률 = 체크한 것 / 전체. 에이전트 추천에서 옮겨 온 것은 근거(원문 인용)를 함께 가진다"""
    __tablename__ = "kgb2_checklist"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("kgb2_tasks.id", ondelete="CASCADE"))
    text: Mapped[str] = mapped_column(String(300))
    done: Mapped[bool] = mapped_column(default=False)
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # {file, location, quote, chunk_id}
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 어느 에이전트 실행에서 왔는지
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Activity(Base):
    """활동 기록 = 소식. 업무에 붙은 것은 그 업무의 스레드가 된다 (사람의 메모와 에이전트 답이 한 줄로)"""
    __tablename__ = "kgb2_activity"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    actor: Mapped[str] = mapped_column(String(64))                  # '이름(국서)' 또는 '에이전트'
    department: Mapped[str | None] = mapped_column(String(32), nullable=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(16))     # comment | status | create | edit | check | agent | decide | upload | ask
    text: Mapped[str] = mapped_column(Text, default="")
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AgentRun(Base):
    __tablename__ = "kgb2_agent_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    user: Mapped[str | None] = mapped_column(String(64), nullable=True)
    policy: Mapped[str] = mapped_column(String(16))
    today: Mapped[str] = mapped_column(String(10))
    trigger: Mapped[dict] = mapped_column(JSON)
    final: Mapped[dict] = mapped_column(JSON)
    steps: Mapped[list["AgentStep"]] = relationship(order_by="AgentStep.step", cascade="all, delete-orphan")


class AgentStep(Base):
    __tablename__ = "kgb2_agent_steps"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("kgb2_agent_runs.id"))
    step: Mapped[int] = mapped_column(Integer)
    observation: Mapped[str] = mapped_column(Text, default="")
    action: Mapped[str] = mapped_column(String(32))
    args: Mapped[dict] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16))
    ms: Mapped[float] = mapped_column(default=0.0)


class Proposal(Base):
    __tablename__ = "kgb2_proposals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("kgb2_agent_runs.id"))
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="pending")   # pending | approved | rejected
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Feedback(Base):
    __tablename__ = "kgb2_feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("kgb2_agent_runs.id"))
    item_index: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))     # up | down | done | irrelevant
    user: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Contact(Base):
    """인적사항·연락처. 사용자가 화면에서 직접 넣고 고친다 (시드·데모 자료 없음).
    개인정보라서 에이전트 작업 공간·검색 색인·외부 LLM 으로 절대 들어가지 않는다 (build_workspace 가 읽지 않음)"""
    __tablename__ = "kgb2_contacts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[str] = mapped_column(String(32))          # 학생회 내부 | 학교 | 외부·제휴업체
    name: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(128), default="")  # 소속·직책 (예: 재정국장, 학생지원팀, ○○음향 담당)
    phone: Mapped[str] = mapped_column(String(32), default="")
    email: Mapped[str] = mapped_column(String(128), default="")
    memo: Mapped[str] = mapped_column(Text, default="")
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, onupdate=datetime.now)


class Project(Base):
    """사업. 사용자가 만든다 (시작할 때 비어 있음, 데모 자료를 넣을 때만 데모 사업이 들어감).
    key = 짧은 이름(자료·업무에 붙는 값), name = 자료에서 찾을 이름들 (예: '가을 축제 온새미로')"""
    __tablename__ = "kgb2_projects"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    # 보관(아카이브): 끝난 사업을 목록에서 내린다. 자료·업무는 그대로 (풀면 원래대로)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class DocVersion(Base):
    """자료의 이전 버전 (같은 자료를 새로 올리면 지금 내용을 여기로 옮긴다). 자료 이름은 그대로라 업무 연결이 유지된다"""
    __tablename__ = "kgb2_doc_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doc_id: Mapped[int] = mapped_column(Integer, index=True)
    version: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # 그 버전을 올린 때
    uploaded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    replaced_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class TaskChange(Base):
    """업무의 기한·담당·국서 변경 이력 (전 값 → 새 값). 화면에서 '이 값으로 되돌리기'에 쓴다"""
    __tablename__ = "kgb2_task_changes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, index=True)
    field: Mapped[str] = mapped_column(String(16))                  # due | assignee | department
    old: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    via: Mapped[str] = mapped_column(String(16))                    # edit | agent | revert | delete | restore
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class Deliverable(Base):
    """작업물: 업무에 올린 결과물(카드뉴스·기획안·집행 매뉴얼·예결산안·증빙 정리표·결과보고서 등). 에이전트 초안에서 올리거나 직접 쓴다.
    국서가 고쳐 쓰고(수정 기록은 업무 스레드), 다른 업무로 복사해 참고하고, '완료 확인'하면 업무도 완료가 된다"""
    __tablename__ = "kgb2_deliverables"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer, index=True)
    title: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(32), default="기타")
    body: Mapped[str] = mapped_column(Text, default="")                         # 마크다운 (## 항목, | 표)
    cards: Mapped[list | None] = mapped_column(JSON, nullable=True)            # 카드뉴스 장: [{title, lines}]
    status: Mapped[str] = mapped_column(String(16), default="draft")           # draft 작성 중 | review 검토 요청 | approved 완료 확인
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)         # 어느 에이전트 초안에서 왔는지
    copied_from: Mapped[int | None] = mapped_column(Integer, nullable=True)    # 어느 작업물을 참고해 복사했는지
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Trash(Base):
    """휴지통: 지운 자료·업무를 '그 행들의 사본 + 바뀐 값 기록'으로 보관한다. 본 표에서는 지우므로 다른 화면·검색은 손대지 않아도 된다.
    purge_after 가 지나면 자동으로 영구 삭제. 복구하면 같은 id 로 다시 넣는다"""
    __tablename__ = "kgb2_trash"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))                 # doc | task
    label: Mapped[str] = mapped_column(String(255))              # 파일 이름 또는 업무 이름
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    deleted_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    purge_after: Mapped[datetime] = mapped_column(DateTime)
    summary: Mapped[dict] = mapped_column(JSON)                  # 화면용 건수
    payload: Mapped[dict] = mapped_column(JSON)                  # {"rows": [...], "patches": [...]}
    content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)   # 자료 원본


class Setting(Base):
    __tablename__ = "kgb2_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


_engine = None
SessionLocal = sessionmaker(expire_on_commit=False)


def _add_missing_columns(engine) -> None:
    """create_all 은 이미 있는 표에 새 칸을 넣지 않는다 → 빈 값 허용 칸만 골라 ALTER TABLE ADD COLUMN (작은 이주)"""
    insp = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have and col.nullable:
                with engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}'))


def init_db(url: str | None = None):
    global _engine
    _engine = create_engine(url or database_url(), future=True)
    SessionLocal.configure(bind=_engine)
    Base.metadata.create_all(_engine)
    _add_missing_columns(_engine)
    return _engine
