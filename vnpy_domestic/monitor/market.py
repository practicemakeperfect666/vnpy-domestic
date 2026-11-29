"""Non-blocking writer for market.db (1-minute K-lines)."""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading

from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import sessionmaker

from .market_models import Kline, MarketBase
from .writer import WRITE_QUEUE_MAX, enqueue_drop_oldest

logger = logging.getLogger("market_writer")

MARKET_SCHEMA_VERSION = 1


def prepare_market(engine) -> None:
    """建表 + 自愈自然键唯一索引；库版本比本进程新就拒绝，绝不静默降级。

    之前这里只 `create_all` 然后无条件写 `user_version`，两个后果：
    1. 老库若缺 `ux_klines_natural_key`，`create_all` 不会补索引，
       而 `_upsert` 的 ON CONFLICT 依赖它 —— 每条 K 线都会写失败（只留一条日志）；
    2. 新版本写出来的库被旧进程启动一次就把版本号改回去，升级信息丢失。
    """
    with engine.begin() as conn:
        current = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
    if current > MARKET_SCHEMA_VERSION:
        raise RuntimeError(
            f"market.db schema 版本是 {current}，本进程只支持到 "
            f"{MARKET_SCHEMA_VERSION}，请升级后再启动"
        )

    MarketBase.metadata.create_all(engine)
    # 老库补索引（表已存在时 create_all 不会动它）
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_klines_natural_key "
            "ON klines (symbol, account, interval, datetime)"
        )
    with engine.begin() as conn:
        conn.exec_driver_sql(f"PRAGMA user_version = {MARKET_SCHEMA_VERSION}")


class MarketWriter:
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
        prepare_market(self.engine)

        self._session_factory = sessionmaker(
            bind=self.engine, autoflush=False, autocommit=False
        )
        self._queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAX)
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def write_kline(self, obj: Kline) -> None:
        if self._closed:
            return
        enqueue_drop_oldest(self._queue, obj, "market")

    @staticmethod
    def _upsert(session, obj: Kline) -> None:
        values = {
            "symbol": obj.symbol,
            "exchange": obj.exchange,
            "account": obj.account,
            "interval": obj.interval,
            "datetime": obj.datetime,
            "open": obj.open,
            "high": obj.high,
            "low": obj.low,
            "close": obj.close,
            "volume": obj.volume,
        }
        stmt = (
            sqlite_insert(Kline)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["symbol", "account", "interval", "datetime"],
                set_={
                    "exchange": values["exchange"],
                    "open": values["open"],
                    "high": values["high"],
                    "low": values["low"],
                    "close": values["close"],
                    "volume": values["volume"],
                },
            )
        )
        session.execute(stmt)

    def _loop(self) -> None:
        while True:
            batch = []
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._closed:
                    break
                continue
            if item is None:
                break
            batch.append(item)
            while len(batch) < 200:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    self._closed = True
                    break
                batch.append(item)
            try:
                with self._session_factory() as session:
                    for obj in batch:
                        self._upsert(session, obj)
                    session.commit()
            except Exception as exc:
                logger.error(
                    "market.db 整批写入失败（%d 根）：%s，改为逐行重试",
                    len(batch), exc,
                )
                self._upsert_one_by_one(batch)

    def _upsert_one_by_one(self, batch) -> None:
        """整批失败后逐根重试：一根坏 K 线不该让整批 200 根都丢掉。"""
        for obj in batch:
            try:
                with self._session_factory() as session:
                    self._upsert(session, obj)
                    session.commit()
            except Exception:
                logger.exception(
                    "market.db 单根 K 线写入失败，已跳过：%s %s",
                    obj.symbol, obj.datetime,
                )

    def close(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        # 队列有界（可能已满），这里不能阻塞在 put 上
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        self._thread.join(timeout=timeout)
        self.engine.dispose()


__all__ = ["MarketWriter", "prepare_market", "MARKET_SCHEMA_VERSION"]
