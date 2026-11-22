from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from .models import Base


def _migrate_sqlite(engine) -> None:
    """SQLite 表结构迁移：添加新列（create_all 对已有表不做变更）。"""
    additions = [
        ("pk_battle_events", "left_id", "BIGINT"),
        ("pk_battle_events", "right_id", "BIGINT"),
        ("fansclub_events", "sec_uid", "VARCHAR(255)"),
        ("chat_events", "sec_uid", "VARCHAR(255)"),
        ("gift_events", "sec_uid", "VARCHAR(255)"),
        ("member_events", "sec_uid", "VARCHAR(255)"),
        ("social_events", "sec_uid", "VARCHAR(255)"),
        ("like_events", "sec_uid", "VARCHAR(255)"),
        ("chat_events", "emoji_id", "BIGINT"),
    ]
    with engine.connect() as conn:
        for table, column, coltype in additions:
            result = conn.execute(text(f"PRAGMA table_info({table})"))
            existing = {row[1] for row in result}
            if column not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}"))
        conn.commit()


@lru_cache(maxsize=16)
def make_engine(db_url: str):
    if db_url.startswith("sqlite:///") and db_url != "sqlite:///:memory:":
        db_path = Path(db_url.removeprefix("sqlite:///"))
        db_path.parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"timeout": 30} if db_url.startswith("sqlite:") else {}
    engine = create_engine(db_url, future=True, connect_args=connect_args)

    if db_url.startswith("sqlite:"):
        is_file_db = db_url != "sqlite:///:memory:"

        @event.listens_for(engine, "connect")
        def _configure_sqlite(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            if is_file_db:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

    Base.metadata.create_all(engine)
    if db_url.startswith("sqlite:"):
        _migrate_sqlite(engine)
    return engine


def make_session_factory(db_url: str) -> sessionmaker[Session]:
    engine = make_engine(db_url)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)
