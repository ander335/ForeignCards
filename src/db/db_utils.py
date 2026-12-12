# Database engine creation and URL masking helpers.

import os
from typing import Optional
from urllib.parse import urlparse, urlunparse
from sqlalchemy import create_engine
from core.logger_config import logger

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


def create_db_engine(url: Optional[str] = None):
    # Create a SQLAlchemy engine with connection pooling configured for Neon PostgreSQL.
    db_url = url or get_database_url()
    logger.info(f"Creating database engine for: {mask_db_url(db_url)}")
    if db_url.startswith("sqlite"): return create_engine(db_url)
    return create_engine(db_url, pool_pre_ping=True, pool_recycle=300)
