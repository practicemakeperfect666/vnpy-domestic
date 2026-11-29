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

from vnpy_domestic.monitor.market import prepare_market
from vnpy_domestic.monitor.migrate import prepare
from vnpy_domestic.monitor.realtime import prepare_realtime

logger = logging.getLogger("web_backend.db")

# 后端不猜库位置：必须由人工显式指定要读的 monitor.db，避免"读到空库还以为没数据"
DB_PATH = (os.getenv("MONITOR_DB_PATH") or "").strip()
if not DB_PATH:
    raise RuntimeError(
        "未设置 MONITOR_DB_PATH：web_backend 不自动推断监控库路径。\n"
        "  请显式指定要读的 monitor.db（realtime.db / market.db 会从同一目录推导）：\n"
        "    Windows : set \"MONITOR_DB_PATH=C:\\Users\\你\\Desktop\\vnpy\\monitor.db\"\n"
        "    Linux   : export MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db\n"
        "    PowerShell: $env:MONITOR_DB_PATH='C:\\Users\\你\\Desktop\\vnpy\\monitor.db'"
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


# ── realtime.db（WS 当前状态，可选） ──────────────────────────────
REALTIME_DB_PATH = os.getenv(
    "REALTIME_DB_PATH",
    os.path.join(os.path.dirname(DB_PATH), "realtime.db"),
)
_rt_parent = os.path.dirname(REALTIME_DB_PATH)
if _rt_parent:
    os.makedirs(_rt_parent, exist_ok=True)

realtime_engine = create_engine(
    f"sqlite:///{REALTIME_DB_PATH}",
    connect_args={"check_same_thread": False},
)
with realtime_engine.connect() as conn:
    conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    conn.exec_driver_sql("PRAGMA busy_timeout=5000")

RealtimeSessionLocal = sessionmaker(
    bind=realtime_engine, autoflush=False, autocommit=False
)


def realtime_schema_version() -> int:
    with realtime_engine.connect() as conn:
        return conn.exec_driver_sql("PRAGMA user_version").scalar() or 0


def init_realtime() -> None:
    """幂等建 realtime.db 的 5 张当前状态表，并补缺失字段。"""
    prepare_realtime(realtime_engine)
    logger.info(
        "realtime.db ready: %s (schema v%s)",
        REALTIME_DB_PATH,
        realtime_schema_version(),
    )


def get_realtime_db():
    db = RealtimeSessionLocal()
    try:
        yield db
    finally:
        db.close()


# ── market.db（K 线，可选） ─────────────────────────────────────
MARKET_DB_PATH = os.getenv(
    "MARKET_DB_PATH",
    os.path.join(os.path.dirname(DB_PATH), "market.db"),
)
_mk_parent = os.path.dirname(MARKET_DB_PATH)
if _mk_parent:
    os.makedirs(_mk_parent, exist_ok=True)

market_engine = create_engine(
    f"sqlite:///{MARKET_DB_PATH}",
    connect_args={"check_same_thread": False},
)
with market_engine.connect() as conn:
    conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    conn.exec_driver_sql("PRAGMA busy_timeout=5000")

MarketSessionLocal = sessionmaker(
    bind=market_engine, autoflush=False, autocommit=False
)


def init_market() -> None:
    prepare_market(market_engine)
    logger.info("market.db ready: %s", MARKET_DB_PATH)


def get_market_db():
    db = MarketSessionLocal()
    try:
        yield db
    finally:
        db.close()
