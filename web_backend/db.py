"""Engine + session factory for the web backend (read-only side).

The trading process owns monitor.db: it creates the tables and runs the
migrations. This service imports the very same model classes and calls the
same migrate.prepare(), so it never declares a schema of its own — and it can
also start on a machine where the trading process has not run yet.
"""

import logging
import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vnpy_domestic.monitor.migrate import prepare

logger = logging.getLogger("web_backend.db")

DB_PATH = os.getenv(
    "MONITOR_DB_PATH", os.path.join(os.path.expanduser("~"), "vnpy-data", "monitor.db")
)
_db_parent = os.path.dirname(DB_PATH)
if _db_parent:
    os.makedirs(_db_parent, exist_ok=True)

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
)

with engine.connect() as conn:
    conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    conn.exec_driver_sql("PRAGMA busy_timeout=5000")

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def schema_version() -> int:
    with engine.connect() as conn:
        return conn.exec_driver_sql("PRAGMA user_version").scalar() or 0


def init_db() -> None:
    """幂等：补齐表/列（schema 来自交易进程那份 models），再报一下版本。"""
    prepare(engine)
    logger.info("monitor.db ready: %s (schema v%s)", DB_PATH, schema_version())


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
