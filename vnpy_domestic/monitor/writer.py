"""MonitorWriter: non-blocking DB writer for the trading process.

Design: a queue + a dedicated writer thread. The trading thread only
enqueues a model instance and returns immediately; the writer thread
batches and commits. A write failure is logged and never raised back
into the trading loop.
"""

import contextlib
import logging
import os
import queue
import threading
import time

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from .migrate import prepare

logger = logging.getLogger("monitor_writer")

# 队列上限：写线程卡住时（后端长时间持锁、磁盘慢、库被占）宁可丢最旧的监控行，
# 也不能让交易进程内存一路涨到 OOM —— 交易进程的可用性优先于监控完整性。
WRITE_QUEUE_MAX = 20000

_last_full_log: dict[str, float] = {}


def _log_queue_full(label: str) -> None:
    """队列满的告警限频到 60 秒一次，避免刷爆日志。"""
    now = time.time()
    if now - _last_full_log.get(label, 0.0) < 60.0:
        return
    _last_full_log[label] = now
    logger.error("%s 写库队列已满：已丢弃最旧的行（写线程可能被 DB 锁住）", label)


def enqueue_drop_oldest(q: queue.Queue, item, label: str) -> None:
    """非阻塞入队；满了就丢最旧的一条再放新的（绝不反压交易线程）。"""
    try:
        q.put_nowait(item)
        return
    except queue.Full:
        pass
    with contextlib.suppress(queue.Empty):
        q.get_nowait()
    with contextlib.suppress(queue.Full):
        q.put_nowait(item)
    _log_queue_full(label)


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

        self._queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAX)
        self._stop = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def write(self, obj) -> None:
        """Enqueue a model instance; never blocks the caller."""
        enqueue_drop_oldest(self._queue, (obj, False), "monitor")

    def write_upsert(self, obj) -> None:
        """Enqueue a one-row-per-key model (e.g. Contract) as an upsert.

        The writer thread uses session.merge() keyed on the primary key, so a
        later write for the same key updates the existing row instead of
        inserting a duplicate.
        """
        enqueue_drop_oldest(self._queue, (obj, True), "monitor")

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
                self._commit(session, batch)

    @staticmethod
    def _commit(session, batch) -> None:
        """整批提交；失败就逐行重试（一条坏行不能带走其余审计流水）。"""
        try:
            for obj, mode in batch:
                if mode:
                    session.merge(obj)
                else:
                    session.add(obj)
            session.commit()
            return
        except Exception as exc:
            session.rollback()
            logger.error(
                "monitor 整批写入失败（%d 行）：%s，改为逐行重试", len(batch), exc
            )

        lost = 0
        for obj, mode in batch:
            try:
                if mode:
                    session.merge(obj)
                else:
                    session.add(obj)
                session.commit()
            except Exception as exc:
                session.rollback()
                lost += 1
                logger.error(
                    "monitor 单行写入失败，已跳过（%s）：%s", type(obj).__name__, exc
                )
        if lost:
            logger.error("monitor 本批 %d 行里有 %d 行写失败", len(batch), lost)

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
