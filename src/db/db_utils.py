# Database engine creation and URL masking helpers.

import os
import time
from typing import Optional
from urllib.parse import urlparse, urlunparse
from sqlalchemy import create_engine, event
from sqlalchemy.exc import DisconnectionError
from core.logger_config import logger

POOL_PING_IDLE_SECONDS = 30.0

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def mask_db_url(url: str) -> str:
    # Mask credentials in database connection string for secure logging.
    try:
        parsed = urlparse(url)
        if parsed.password:
            netloc = f"{parsed.username}:***@{parsed.hostname}"
            if parsed.port: netloc += f":{parsed.port}"
            return urlunparse(parsed._replace(netloc=netloc))
        return url
    except Exception:
        return "***"


def get_database_url(env_var: str = "FOREIGN_CARDS_DB_URL") -> str:
    # Resolve database connection string from environment variables or .env file.
    raw = os.environ.get(env_var)
    url = raw.strip() if raw else ""
    if not url:
        logger.error(f"Environment variable '{env_var}' is not set.")
        raise ValueError(f"Environment variable '{env_var}' is not set.")
    if url.startswith("postgres://"): url = url.replace("postgres://", "postgresql://", 1)
    logger.debug(f"Resolved database URL: {mask_db_url(url)}")
    return url


def attach_idle_ping(engine, idle_seconds: float = POOL_PING_IDLE_SECONDS) -> None:
    # Ping pooled DB connections only after sitting idle >= idle_seconds to avoid per-checkout SELECT 1 RTTs.
    @event.listens_for(engine, "checkin")
    def _on_checkin(dbapi_connection, connection_record) -> None:
        connection_record.info["last_used"] = time.monotonic()

    @event.listens_for(engine, "checkout")
    def _on_checkout(dbapi_connection, connection_record, connection_proxy) -> None:
        if "last_used" not in connection_record.info: return
        idle_for = time.monotonic() - connection_record.info["last_used"]
        if idle_for < idle_seconds: return
        try:
            if not engine.dialect.do_ping(dbapi_connection):
                raise DisconnectionError("Idle DB connection ping returned False")
        except Exception as e:
            logger.warning(f"Idle DB connection failed health ping after {idle_for:.1f}s; reconnecting: {e}")
            raise DisconnectionError("Idle DB connection failed health ping") from e


def create_db_engine(url: Optional[str] = None):
    # Create a SQLAlchemy engine with idle-gated connection health checks for Neon PostgreSQL.
    db_url = url or get_database_url()
    logger.info(f"Creating database engine for: {mask_db_url(db_url)}")
    if db_url.startswith("sqlite"): return create_engine(db_url)
    engine = create_engine(db_url, pool_recycle=300)
    attach_idle_ping(engine)
    return engine
