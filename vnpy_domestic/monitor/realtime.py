"""Non-blocking writer for realtime.db (WS current state).

The trading thread enqueues model instances; a dedicated thread UPSERTs them
with ``session.merge()`` keyed on the table primary key. A failure only logs:
the trading loop must never be blocked or broken by the monitor DB.
"""

from __future__ import annotations

import logging
import os
import queue
import threading

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from .realtime_models import (
    RealtimeBase,
    RtAccountPosition,
    RtPosition,
    RtStrategy,
)
from .writer import WRITE_QUEUE_MAX, enqueue_drop_oldest

logger = logging.getLogger("realtime_writer")

REALTIME_SCHEMA_VERSION = 5


def prepare_realtime(engine) -> None:
    """建表 + 给已存在的 realtime.db 补新字段（幂等、可双账户并发）。"""
    with engine.begin() as conn:
        current = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
    if current > REALTIME_SCHEMA_VERSION:
        raise RuntimeError(
            f"realtime.db schema 版本是 {current}，本进程只支持到 "
            f"{REALTIME_SCHEMA_VERSION}，请升级后再启动"
        )

    try:
        RealtimeBase.metadata.create_all(engine)
    except OperationalError as exc:
        if "already exists" not in str(exc).lower():
            raise

    with engine.begin() as conn:
        for table in RealtimeBase.metadata.tables.values():
            have = {
                row[1]
                for row in conn.exec_driver_sql(f"PRAGMA table_info({table.name})")
            }
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type}"
                default = (
                    getattr(col.default, "arg", None)
                    if col.default is not None
                    else None
                )
                if default is not None and not callable(default):
                    ddl += f" DEFAULT {default!r}"
                try:
                    conn.exec_driver_sql(ddl)
                except OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
        conn.exec_driver_sql(f"PRAGMA user_version = {REALTIME_SCHEMA_VERSION}")


class RealtimeWriter:
    def __init__(self, db_path: str) -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        self.engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(self.engine, "connect")
        def _set_busy_timeout(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

        with self.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        prepare_realtime(self.engine)

        self._session_factory = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )
        self._queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAX)
        self._stop = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def write(self, obj) -> None:
        """Enqueue one current-state row; never blocks the caller."""
        if self._closed:
            return
        enqueue_drop_oldest(self._queue, obj, "realtime")

    def write_many(self, objs) -> None:
        for obj in objs:
            self.write(obj)

    def clear_account(self, account: str) -> None:
        """进程启动时清掉本账户的旧持仓/策略行，避免重启后幽灵仓。

        只清当前账户，不碰另一个实盘/模拟盘进程。第一轮 3 秒快照会重新填充。
        """
        with self._session_factory() as session:
            for model in (RtAccountPosition, RtPosition, RtStrategy):
                session.query(model).filter(model.account == account).delete()
            session.commit()

    def _loop(self) -> None:
        while not self._stop.is_set():
            batch = []
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            batch.append(item)
            # 同一轮快照通常 5~30 行，最多一起提交，减少 SQLite 事务次数
            while len(batch) < 200:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    self._stop.set()
                    break
                batch.append(item)

            if not batch:
                continue
            try:
                with self._session_factory() as session:
                    for obj in batch:
                        session.merge(obj)
                    session.commit()
            except Exception as exc:
                logger.error(
                    "realtime.db 整批写入失败（%d 行）：%s，改为逐行重试",
                    len(batch), exc,
                )
                self._write_one_by_one(batch)

    def _write_one_by_one(self, batch) -> None:
        """整批失败后逐行 merge：一行坏数据不该让整轮快照都丢掉。"""
        for obj in batch:
            try:
                with self._session_factory() as session:
                    session.merge(obj)
                    session.commit()
            except Exception:
                logger.exception(
                    "realtime.db 单行写入失败，已跳过：%s", type(obj).__name__
                )

    def close(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        # 队列有界（可能已满），这里不能阻塞在 put 上
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            self._stop.set()
        self._thread.join(timeout=timeout)
        self.engine.dispose()


__all__ = ["RealtimeWriter", "REALTIME_SCHEMA_VERSION"]
