from collections.abc import Generator
import logging
import os
from pathlib import Path
import time

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def _normalize_postgres_url(url: str) -> str:
    """Normalize standard postgres:// or postgresql:// URLs to SQLAlchemy psycopg3 driver."""
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://") and "+psycopg" not in url:
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _sqlite_fallback_path() -> Path:
    if os.environ.get("VERCEL"):
        return Path("/tmp/india_market_entry.db")
    fallback_path = Path(__file__).resolve().parent.parent.parent / "data" / "india_market_entry.db"
    fallback_path.parent.mkdir(parents=True, exist_ok=True)
    return fallback_path


def _connect_postgres_with_retry(
    pg_url: str,
    max_attempts: int | None = None,
    base_delay_s: float | None = None,
) -> None:
    """Verify PostgreSQL availability with bounded backoff retries; fail clearly if unreachable."""
    attempts = max(1, max_attempts if max_attempts is not None else int(os.environ.get("DB_CONNECT_RETRIES", "5")))
    delay_base = max(0.0, base_delay_s if base_delay_s is not None else float(os.environ.get("DB_CONNECT_RETRY_DELAY", "1.5")))
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        test_engine = None
        try:
            test_engine = create_engine(
                pg_url,
                pool_pre_ping=True,
                connect_args={"connect_timeout": 5},
            )
            with test_engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info("Connected to PostgreSQL successfully on attempt %d/%d.", attempt, attempts)
            return
        except Exception as exc:
            last_error = exc
            logger.warning(
                "PostgreSQL connection attempt %d/%d failed: %s",
                attempt,
                attempts,
                exc,
            )
            if attempt < attempts and delay_base > 0:
                sleep_s = min(delay_base * attempt, 5.0)
                time.sleep(sleep_s)
        finally:
            if test_engine is not None:
                test_engine.dispose()

    raise RuntimeError(
        f"PostgreSQL database is explicitly configured but unavailable after {attempts} attempts. "
        f"Refusing to fall back to ephemeral SQLite. Last error: {last_error}"
    ) from last_error


def _resolve_database_url(raw_url_override: str | None = None) -> tuple[str, str]:
    """
    Resolve database connection string.
    - When POSTGRES_URL / DATABASE_URL specifies PostgreSQL, require PostgreSQL with retries
      and fail clearly if unavailable (never silently fall back to ephemeral SQLite).
    - Preserve local SQLite fallback when no PostgreSQL URL is configured (local dev / tests).
    """
    settings = get_settings()
    raw_url = (
        raw_url_override
        if raw_url_override is not None
        else (
            os.environ.get("POSTGRES_URL")
            or os.environ.get("DATABASE_URL")
            or settings.database_url
        )
    )

    if raw_url.startswith(("postgres://", "postgresql")):
        pg_url = _normalize_postgres_url(raw_url)
        _connect_postgres_with_retry(pg_url)
        return pg_url, "postgresql"

    if raw_url.startswith("sqlite:///"):
        if os.environ.get("VERCEL"):
            fb = _sqlite_fallback_path()
            return f"sqlite:///{fb.as_posix()}", "sqlite-tmp"
        rel = raw_url.replace("sqlite:///", "", 1)
        path = Path(rel)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent.parent.parent / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{path.as_posix()}", "sqlite"

    return raw_url, "custom"


RESOLVED_DB_URL, ACTIVE_DB_ENGINE = _resolve_database_url()

is_sqlite = RESOLVED_DB_URL.startswith("sqlite")
connect_args = {"check_same_thread": False} if is_sqlite else {"connect_timeout": 5}
engine_kwargs = {
    "connect_args": connect_args,
    "pool_pre_ping": True,
}
if not is_sqlite:
    engine_kwargs["pool_recycle"] = 300

engine = create_engine(RESOLVED_DB_URL, **engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, class_=Session)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
