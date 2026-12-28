from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, scoped_session, sessionmaker

from shift_planner.config import AppConfig


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_session_factory: scoped_session[Session] | None = None


def initialize_database(config: AppConfig) -> None:
    global _engine, _session_factory
    from shift_planner.services.file_ops import require_local_path

    require_local_path(config.database_path)
    config.ensure_directories()
    _engine = create_engine(
        f"sqlite:///{config.database_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
        future=True,
    )

    @event.listens_for(_engine, "connect")
    def configure_sqlite(dbapi_connection: object, _: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    alembic_config = AlembicConfig()
    alembic_config.set_main_option(
        "script_location", str(Path(__file__).resolve().parent / "migrations")
    )
    alembic_config.set_main_option("sqlalchemy.url", f"sqlite:///{config.database_path.as_posix()}")
    with _engine.begin() as connection:
        alembic_config.attributes["connection"] = connection
        command.upgrade(alembic_config, "head")

    _session_factory = scoped_session(
        sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    )
    from shift_planner import models  # noqa: F401



def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("Database is not initialized")
    return _engine


def get_session() -> Session:
    if _session_factory is None:
        raise RuntimeError("Database is not initialized")
    return _session_factory()


@contextmanager
def session_scope() -> Iterator[Session]:
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def close_session(_: BaseException | None = None) -> None:
    if _session_factory is not None:
        _session_factory.remove()


def reset_database(config: AppConfig) -> None:
    dispose_database()
    initialize_database(config)


def dispose_database() -> None:
    global _engine, _session_factory
    if _session_factory is not None:
        _session_factory.remove()
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
