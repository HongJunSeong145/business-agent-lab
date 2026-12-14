"""
DB 모델 (SQLAlchemy). 웹과 휴대폰이 같은 서버·같은 DB 를 쓴다.

하는 일: 사용자, 올린 자료(원본 바이트 포함), 업무 보드, 에이전트 실행과 스텝(결정 기록), 보드 변경 제안, 피드백,
    인적사항·연락처(사용자가 직접 입력)를 저장한다.
입력: DATABASE_URL (없으면 var/kgb.sqlite3)
출력: 세션 팩토리 SessionLocal, 모델 클래스
표 이름은 모두 kgb2_ 로 시작한다: Project 1 과 같은 PostgreSQL 을 써도 users·tasks 등 이름이 겹치지 않게.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, LargeBinary, String, Text, create_engine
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
    pass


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


class TaskRow(Base):
    __tablename__ = "kgb2_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    department: Mapped[str] = mapped_column(String(32))
    due: Mapped[str | None] = mapped_column(String(10), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="todo")
    project: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)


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


class Setting(Base):
    __tablename__ = "kgb2_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


_engine = None
SessionLocal = sessionmaker(expire_on_commit=False)


def init_db(url: str | None = None):
    global _engine
    _engine = create_engine(url or database_url(), future=True)
    SessionLocal.configure(bind=_engine)
    Base.metadata.create_all(_engine)
    return _engine
