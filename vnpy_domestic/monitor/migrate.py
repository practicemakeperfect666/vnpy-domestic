"""monitor.db 的表结构准备 —— 唯一执行 DDL 的地方。

两个进程启动时都会调用 prepare()：
  * 交易进程（MonitorWriter）—— 它是这个库的主人；
  * 只读的 web-backend —— 这样它也能在没有跑过交易进程的机器上独立启动。

prepare() 是幂等的：补建缺失的表、补加缺失的列、写 PRAGMA user_version。
如果库是**更新**版本的 vnpy-domestic 写的，它拒绝启动（本进程的模型不认识那些列）。
"""

from __future__ import annotations

import logging
import time

from sqlalchemy import Engine, event
from sqlalchemy.exc import OperationalError

from .models import Base

logger = logging.getLogger("monitor_schema")

# models.py 的形状一变就 +1。0 = 还没打过版本号的老库（prepare 会把它升上来）。
SCHEMA_VERSION = 2

# 老库里必须删掉的列：它们 NOT NULL 且无默认值，留着会让新代码的 INSERT 整条失败。
_LEGACY_DROPS: dict[str, tuple[str, ...]] = {
    "orders": ("delay_ms",),
    "trades": ("delay_ms",),
    "strategy_status": ("long_pos", "short_pos"),
}


class SchemaTooNew(RuntimeError):
    """monitor.db 由更新版本的 vnpy-domestic 写入，本进程的模型已经过时。"""


def _ensure_busy_timeout(engine: Engine) -> None:
    """让这个引擎的**每一条**连接都等锁（默认 5 秒，并发启动时不够）。

    MonitorWriter 只在自己那条连接上设过 PRAGMA，prepare() 用的是池里的
    其他连接，所以并发启动时会直接撞 `database is locked`。
    """
    if getattr(engine, "_monitor_busy_timeout", False):
        return

    @event.listens_for(engine, "connect")
    def _set_busy_timeout(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=10000")
        finally:
            cursor.close()

    engine._monitor_busy_timeout = True


def prepare(engine: Engine, *, attempts: int = 5) -> None:
    """建表 / 补列 / 回填 / 打版本。可并发调用（实盘 + 模拟盘同时启动）。"""
    _ensure_busy_timeout(engine)
    for attempt in range(1, attempts + 1):
        try:
            _prepare_once(engine)
            return
        except OperationalError as exc:
            busy = any(k in str(exc).lower() for k in ("locked", "busy"))
            if not busy or attempt == attempts:
                raise
            wait = 0.4 * attempt
            logger.warning(
                "schema: 数据库忙，%.1fs 后重试（%d/%d）", wait, attempt, attempts
            )
            time.sleep(wait)


def _prepare_once(engine: Engine) -> None:
    with engine.begin() as conn:
        current = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
    if current > SCHEMA_VERSION:
        raise SchemaTooNew(
            f"monitor.db 的 schema 版本是 {current}，本进程只支持到 {SCHEMA_VERSION}："
            "库是更新版本的 vnpy-domestic 写的，请升级后再启动。"
        )

    _create_all(engine)

    with engine.begin() as conn:
        _add_missing_columns(conn)
        _drop_legacy_columns(conn)
        _backfill_api_strategy_latest(conn)
        conn.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _create_all(engine: Engine) -> None:
    """建缺失的表（create_all 不会改已存在的表）。

    实盘和模拟盘是两个独立进程，可能在同一秒启动：create_all 是
    「先查再建」，并发时会撞成 `table X already exists`。对方建好了本来
    就是我们要的结果，忽略即可 —— 否则其中一个账户会直接起不来。
    """
    try:
        Base.metadata.create_all(engine)
    except OperationalError as exc:
        if "already exists" not in str(exc).lower():
            raise
        logger.warning("schema: 另一进程已同时建表，继续（%s）", str(exc).splitlines()[0])


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}


def _add_missing_columns(conn) -> None:
    for table in Base.metadata.tables.values():
        have = _columns(conn, table.name)
        for col in table.columns:
            if col.name in have:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type}"
            default = getattr(col.default, "arg", None) if col.default is not None else None
            if default is not None and not callable(default):
                ddl += f" DEFAULT {default!r}"
            logger.info("schema migrate: %s", ddl)
            try:
                conn.exec_driver_sql(ddl)
            except OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
                logger.warning("schema: 另一进程已加上该列，跳过（%s）", ddl)


def _backfill_api_strategy_latest(conn) -> None:
    """一次性：把 strategy_status 里每个策略的最新一行搬进物化表。

    老库升级后物化表是空的；不回填的话面板会瞬间没数据。只在新表为空时执行。
    """
    try:
        with conn.begin_nested():  # SAVEPOINT：回填失败只回滚这一段
            _do_backfill(conn)
    except Exception as exc:  # 回填只是让面板立刻有数据，失败不该阻塞交易进程
        logger.warning("schema: 回填 api_strategy_latest 失败，下次启动重试（%s）", exc)


def _do_backfill(conn) -> None:
    if conn.exec_driver_sql("SELECT COUNT(*) FROM api_strategy_latest").scalar():
        return
    result = conn.exec_driver_sql(
        "INSERT OR IGNORE INTO api_strategy_latest "
        "(account, strategy, symbol, status, pos, pnl, pnl_mtm, "
        "parameters, variables, update_time) "
        "SELECT s.account, s.strategy, s.symbol, s.status, s.pos, s.pnl, s.pnl_mtm, "
        "s.parameters, s.variables, s.update_time "
        "FROM strategy_status s "
        "JOIN (SELECT MAX(id) AS mid FROM strategy_status GROUP BY account, strategy) m "
        "ON s.id = m.mid"
    )
    logger.info("schema: backfilled api_strategy_latest (%s rows)", result.rowcount)


def _drop_legacy_columns(conn) -> None:
    for table, columns in _LEGACY_DROPS.items():
        have = _columns(conn, table)
        for col in columns:
            if col not in have:
                continue
            logger.info("schema migrate: drop %s.%s", table, col)
            try:
                conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {col}")
            except OperationalError as exc:
                if "no such column" not in str(exc).lower():
                    raise
                logger.warning("schema: 另一进程已删掉该列，跳过（%s.%s）", table, col)
