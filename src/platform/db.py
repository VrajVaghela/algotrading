"""SQLAlchemy persistence for multi-user platform."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Generator, Optional

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import Session, declarative_base, sessionmaker

Base = declarative_base()

_DEFAULT_DB = Path(__file__).resolve().parents[2] / "data" / "algotrading.db"
DATABASE_URL = os.environ.get("DATABASE_URL", f"sqlite:///{_DEFAULT_DB}")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    if DATABASE_URL.startswith("sqlite"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    display_name = Column(String(120), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class StrategyRecord(Base):
    __tablename__ = "strategies"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, default="")
    source = Column(String(40), default="dsl")  # dsl | builtin | nl
    spec_json = Column(Text, nullable=False)
    natural_language = Column(Text, nullable=True)
    is_public = Column(Boolean, default=False)
    version = Column(Integer, default=1)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def spec(self) -> dict:
        return json.loads(self.spec_json)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    strategy_id = Column(Integer, nullable=True)
    strategy_name = Column(String(200), nullable=False)
    params_json = Column(Text, default="{}")
    metrics_json = Column(Text, default="{}")
    summary_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow)


class PaperSession(Base):
    __tablename__ = "paper_sessions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    strategy_id = Column(Integer, nullable=True)
    strategy_name = Column(String(200), nullable=False)
    spec_json = Column(Text, nullable=False)
    status = Column(String(40), default="active")  # active | stopped | completed
    initial_capital = Column(Float, default=100000.0)
    cash = Column(Float, default=100000.0)
    equity = Column(Float, default=100000.0)
    bar_index = Column(Integer, default=0)
    position_json = Column(Text, default="null")
    fills_json = Column(Text, default="[]")
    equity_json = Column(Text, default="[]")
    commission = Column(Float, default=0.001)
    slippage = Column(Float, default=0.0005)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def init_db() -> None:
    if DATABASE_URL.startswith("sqlite"):
        Path(_DEFAULT_DB).parent.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_session() -> Session:
    return SessionLocal()
