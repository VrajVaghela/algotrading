"""SQLAlchemy persistence for multi-user platform."""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Generator

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from .paths import resolve_database_url, writable_data_dir

Base = declarative_base()

DATABASE_URL = resolve_database_url()
_IS_SQLITE = DATABASE_URL.startswith("sqlite")

# create_engine does not open a connection until first use / create_all.
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if _IS_SQLITE else {},
    pool_pre_ping=not _IS_SQLITE,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class StorageUnavailable(RuntimeError):
    """The operation needs a durable, shared ledger."""


def require_session_storage(db: Session, *, live: bool = False) -> None:
    serverless = any(os.getenv(key) for key in ("VERCEL", "VERCEL_ENV", "AWS_LAMBDA_FUNCTION_NAME"))
    if (live or serverless) and db.get_bind().dialect.name != "postgresql":
        raise StorageUnavailable("Live and serverless persistence require durable PostgreSQL storage.")


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    if _IS_SQLITE:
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
    tags_json = Column(Text, default="[]")
    likes_count = Column(Integer, default=0)
    forked_from = Column(String(120), nullable=True)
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


class ResearchRun(Base):
    __tablename__ = "research_runs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    kind = Column(String(40), nullable=False)
    spec_hash = Column(String(64), nullable=False)
    params_json = Column(Text, nullable=False)
    result_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ResearchTrial(Base):
    __tablename__ = "research_trials"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    spec_hash = Column(String(64), nullable=False, index=True)
    dataset_id = Column(String(64), nullable=False)
    kind = Column(String(32), nullable=False)
    params_json = Column(Text, nullable=False)
    objective = Column(String(40), nullable=False)
    value = Column(Float)
    error = Column(Text)
    oos_used = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ResearchHoldout(Base):
    __tablename__ = "research_holdouts"
    __table_args__ = (UniqueConstraint("user_id", "family_hash", "dataset_id"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    family_hash = Column(String(64), nullable=False)
    dataset_id = Column(String(64), nullable=False)
    cutoff = Column(Integer, nullable=False)
    state = Column(String(20), nullable=False, default="locked")
    snapshot_json = Column(Text, nullable=False)
    chosen_spec_hash = Column(String(64))
    frozen_json = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    used_at = Column(DateTime)


class Portfolio(Base):
    __tablename__ = "portfolios"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    spec_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    deleted_at = Column(DateTime, nullable=True)


class PortfolioRun(Base):
    __tablename__ = "portfolio_runs"

    id = Column(Integer, primary_key=True)
    portfolio_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    kind = Column(String(32), nullable=False)
    inputs_json = Column(Text, nullable=False)
    result_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class RiskLimit(Base):
    __tablename__ = "risk_limits"
    __table_args__ = (UniqueConstraint("user_id", "scope", "scope_id"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    scope = Column(String(20), nullable=False)
    scope_id = Column(Integer, nullable=False)
    version = Column(Integer, nullable=False)
    limits_json = Column(Text, nullable=False)


class RiskEvent(Base):
    __tablename__ = "risk_events"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    scope = Column(String(20), nullable=False)
    scope_id = Column(Integer, nullable=False)
    kind = Column(String(32), nullable=False)
    detail_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class OrderAudit(Base):
    __tablename__ = "order_audit"
    __table_args__ = (UniqueConstraint("user_id", "account", "intent_id", "transition"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    session_id = Column(Integer, nullable=False, index=True)
    portfolio_id = Column(Integer)
    mode = Column(String(8), nullable=False)
    account = Column(String(80), nullable=False)
    broker = Column(String(16))
    symbol = Column(String(128), nullable=False)
    side = Column(String(16), nullable=False)
    qty = Column(Float, nullable=False)
    intended_price = Column(Float)
    fill_price = Column(Float)
    filled_delta = Column(Float, nullable=False, default=0)
    order_id = Column(String(128))
    intent_id = Column(String(128), nullable=False)
    transition = Column(String(96), nullable=False)
    status = Column(String(40), nullable=False)
    message = Column(Text)
    detail_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class OpsTarget(Base):
    __tablename__ = "ops_targets"
    __table_args__ = (UniqueConstraint("user_id", "session_id"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    session_id = Column(Integer, nullable=False)
    mode = Column(String(16), nullable=False)
    scheduled = Column(Boolean, nullable=False, default=False)
    armed_until = Column(DateTime, nullable=True)


class OpsRun(Base):
    __tablename__ = "ops_runs"
    __table_args__ = (UniqueConstraint("user_id", "target_id", "session_date", "phase"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    target_id = Column(Integer, nullable=False)
    session_date = Column(String(10), nullable=False)
    phase = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False)
    lease = Column(String(64))
    expires_at = Column(DateTime)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    finished_at = Column(DateTime)
    steps_json = Column(Text, nullable=False, default="[]")
    detail_json = Column(Text, nullable=False, default="{}")


class OpsTicket(Base):
    __tablename__ = "ops_tickets"

    run_id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    intent_json = Column(Text, nullable=False)
    status = Column(String(16), nullable=False)
    decided_at = Column(DateTime)


class OpsAlert(Base):
    __tablename__ = "ops_alerts"
    __table_args__ = (UniqueConstraint("user_id", "event_key"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    event_key = Column(String(96), nullable=False)
    severity = Column(String(16), nullable=False)
    message = Column(Text, nullable=False)
    acknowledged = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class PaperSession(Base):
    __tablename__ = "paper_sessions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    strategy_id = Column(Integer, nullable=True)
    strategy_name = Column(String(200), nullable=False)
    portfolio_id = Column(Integer, nullable=True)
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
    # Market-data binding for the session (csv replay vs live India feed)
    meta_json = Column(Text, default="{}")
    step_lease = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def meta(self) -> dict:
        try:
            return json.loads(self.meta_json or "{}")
        except json.JSONDecodeError:
            return {}


class Watchlist(Base):
    __tablename__ = "watchlists"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    symbols_json = Column(Text, nullable=False, default="[]")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def symbols(self):
        return json.loads(self.symbols_json or "[]")


class StrategyLike(Base):
    __tablename__ = "strategy_likes"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    target_key = Column(String(120), nullable=False, index=True)  # builtin_id or user_<id>
    created_at = Column(DateTime, default=datetime.utcnow)


def _migrate_sqlite_columns() -> None:
    """Add columns introduced after Phase 1 without wiping existing DBs."""
    if not DATABASE_URL.startswith("sqlite"):
        return
    with engine.begin() as conn:
        paper_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(paper_sessions)")).fetchall()}
        if "meta_json" not in paper_cols:
            conn.execute(text("ALTER TABLE paper_sessions ADD COLUMN meta_json TEXT DEFAULT '{}'"))
        if "step_lease" not in paper_cols:
            conn.execute(text("ALTER TABLE paper_sessions ADD COLUMN step_lease VARCHAR(64)"))
        if "portfolio_id" not in paper_cols:
            conn.execute(text("ALTER TABLE paper_sessions ADD COLUMN portfolio_id INTEGER"))

        target_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(ops_targets)")).fetchall()}
        if target_cols and "armed_until" not in target_cols:
            conn.execute(text("ALTER TABLE ops_targets ADD COLUMN armed_until DATETIME"))

        strategy_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(strategies)")).fetchall()}
        if "tags_json" not in strategy_cols:
            conn.execute(text("ALTER TABLE strategies ADD COLUMN tags_json TEXT DEFAULT '[]'"))
        if "likes_count" not in strategy_cols:
            conn.execute(text("ALTER TABLE strategies ADD COLUMN likes_count INTEGER DEFAULT 0"))
        if "forked_from" not in strategy_cols:
            conn.execute(text("ALTER TABLE strategies ADD COLUMN forked_from VARCHAR(120)"))


def _migrate_step_lease() -> None:
    """Postgres: tolerate concurrent initialization, not permission/DDL errors."""
    if _IS_SQLITE:
        return
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE paper_sessions ADD COLUMN IF NOT EXISTS portfolio_id INTEGER"))
        conn.execute(text("ALTER TABLE ops_targets ADD COLUMN IF NOT EXISTS armed_until TIMESTAMP"))
        conn.execute(text("ALTER TABLE paper_sessions ADD COLUMN IF NOT EXISTS step_lease VARCHAR(64)"))


def init_db() -> None:
    if _IS_SQLITE:
        writable_data_dir()  # ensure parent exists
    Base.metadata.create_all(bind=engine)
    _migrate_sqlite_columns()
    _migrate_step_lease()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_session() -> Session:
    return SessionLocal()


class JournalEntry(Base):
    __tablename__ = "journal_entries"
    __table_args__ = (UniqueConstraint("user_id", "source_key"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    kind = Column(String(16), nullable=False)
    source_key = Column(String(160))
    ref_kind = Column(String(32), nullable=False)
    ref_id = Column(Integer)
    title = Column(String(160), nullable=False)
    body = Column(Text, nullable=False)
    tags_json = Column(Text, nullable=False, default="[]")
    detail_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
