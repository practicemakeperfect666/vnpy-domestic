"""MonitorWriter: non-blocking DB writer for the trading process.

Design: a queue + a dedicated writer thread. The trading thread only
enqueues a model instance and returns immediately; the writer thread
batches and commits. A write failure is logged and never raised back
into the trading loop.
"""

import logging
import os
import queue
import threading
import time
from dataclasses import dataclass

from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import sessionmaker

from .migrate import prepare
from .models import Position

logger = logging.getLogger("monitor_writer")


@dataclass
class PositionLive:
    """每 3 秒只更新最新一条持仓快照，不新增历史行。"""
    account: str
    strategy: str
    vt_symbol: str
    direction: str
    volume: float
    avg_price: float
    pnl: float
    pnl_mtm: float
    trading_day: str
    snapshot_time: str


class MonitorWriter:
    def __init__(self, db_path: str) -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
        with self.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.exec_driver_sql("PRAGMA busy_timeout=5000")
        prepare(self.engine)

        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def write(self, obj) -> None:
        """Enqueue a model instance; never blocks the caller."""
        self._queue.put((obj, False))

    def write_upsert(self, obj) -> None:
        """Enqueue a one-row-per-key model (e.g. Contract) as an upsert.

        The writer thread uses session.merge() keyed on the primary key, so a
        later write for the same key updates the existing row instead of
        inserting a duplicate.
        """
        self._queue.put((obj, True))

    def write_position_live(self, **kwargs) -> None:
        """3 秒更新最新持仓行的 pnl/pnl_mtm，不新增历史行。"""
        self._queue.put((PositionLive(**kwargs), False))

    def _loop(self) -> None:
        session_factory = sessionmaker(bind=self.engine)
        with session_factory() as session:
            while True:
                try:
                    first = self._queue.get(timeout=0.5)
                except queue.Empty:
                    if self._stop.is_set():
                        break
                    continue
                batch = [first]
                while True:
                    try:
                        batch.append(self._queue.get_nowait())
                    except queue.Empty:
                        break
                try:
                    for obj, upsert in batch:
                        if isinstance(obj, PositionLive):
                            latest_id = (
                                select(func.max(Position.id))
                                .where(
                                    Position.account == obj.account,
                                    Position.strategy == obj.strategy,
                                    Position.vt_symbol == obj.vt_symbol,
                                )
                                .scalar_subquery()
                            )
                            result = session.execute(
                                update(Position)
                                .where(Position.id == latest_id)
                                .values(
                                    direction=obj.direction,
                                    volume=obj.volume,
                                    avg_price=obj.avg_price,
                                    pnl=obj.pnl,
                                    pnl_mtm=obj.pnl_mtm,
                                    trading_day=obj.trading_day,
                                    snapshot_time=obj.snapshot_time,
                                )
                            )
                            if result.rowcount == 0:
                                session.add(
                                    Position(
                                        account=obj.account,
                                        strategy=obj.strategy,
                                        vt_symbol=obj.vt_symbol,
                                        direction=obj.direction,
                                        volume=obj.volume,
                                        avg_price=obj.avg_price,
                                        pnl=obj.pnl,
                                        pnl_mtm=obj.pnl_mtm,
                                        trading_day=obj.trading_day,
                                        snapshot_time=obj.snapshot_time,
                                    )
                                )
                        elif upsert:
                            session.merge(obj)
                        else:
                            session.add(obj)
                    session.commit()
                except Exception as exc:
                    session.rollback()
                    logger.error("monitor write failed: %s", exc)

    def close(self, timeout: float = 10.0) -> None:
        """退出前把队列里的行尽量写完，再关引擎（最多等 timeout 秒）。"""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        deadline = time.time() + timeout
        while not self._queue.empty() and time.time() < deadline:
            time.sleep(0.05)
        self._thread.join(timeout=max(1.0, deadline - time.time()))
        if not self._thread.is_alive():
            self.engine.dispose()
        else:
            logger.error("monitor writer 未在 %.0fs 内退出，跳过 dispose", timeout)
