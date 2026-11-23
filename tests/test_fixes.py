"""P1 修复的回归测试。

覆盖：
- 进程重启后首根 bar 的成交量不能把“上一交易段累计量”整份算进去；
- 空仓也要写 volume=0 的策略持仓快照；
- 退出时把所有未成交挂单标记为已撤销，且只改本账户；
- 换月变量分类不会误删计数器/周期；
- 移仓线程异常必须解冻策略。
"""
from __future__ import annotations

import os
import queue
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from test_rollover_migrate import make_engine
from vnpy.trader.constant import Exchange, Offset
from vnpy.trader.object import TickData

from vnpy_domestic import config
from vnpy_domestic.monitor import repo
from vnpy_domestic.monitor.models import Base, Order
from vnpy_domestic.monitor.snapshot import write_position_snapshot
from vnpy_domestic.notify.service import ACCOUNT_LABELS, NotificationManager
from vnpy_domestic.pnl.lots import trading_day
from vnpy_domestic.RolloverCtaEngine.RolloverCtaEngine import (
    RolloverCtaEngine,
)
from vnpy_domestic.trader import newbargenerator as nbg


def _tick(dt: datetime, volume: float, price: float = 18800.0) -> TickData:
    return TickData(
        symbol="ag2702",
        exchange=Exchange.SHFE,
        datetime=dt,
        last_price=price,
        high_price=price,
        low_price=price,
        volume=volume,
        turnover=volume * 100.0,
        open_interest=1000.0,
        gateway_name="CTP",
    )


def test_first_session_tick_uses_full_volume(monkeypatch):
    """交易日第一段开盘（21:00 / 09:30）：首笔累计量就是本段量，照记。"""
    monkeypatch.setattr(nbg, "is_first_session_tick", lambda *a, **k: True)

    bars: list = []
    bg = nbg.MyBarGenerator(bars.append)
    bg.update_tick(_tick(datetime(2026, 4, 23, 21, 0, 0, 500000), 2.0))
    bg.update_tick(_tick(datetime(2026, 4, 23, 21, 0, 30), 5.0))
    bg.update_tick(_tick(datetime(2026, 4, 23, 21, 1, 0, 500000), 9.0))

    assert len(bars) == 1
    assert bars[0].volume == 5.0


def test_non_first_session_first_tick_is_not_cumulative(monkeypatch):
    """09:00 首笔累计量含整夜，只从这笔之后累加，不能整份记进首根 bar。"""
    monkeypatch.setattr(nbg, "is_first_session_tick", lambda *a, **k: False)

    bars: list = []
    bg = nbg.MyBarGenerator(bars.append)
    bg.update_tick(_tick(datetime(2026, 4, 24, 9, 0, 0, 500000), 613.0))
    bg.update_tick(_tick(datetime(2026, 4, 24, 9, 0, 30), 620.0))
    bg.update_tick(_tick(datetime(2026, 4, 24, 9, 1, 0, 500000), 629.0))

    assert bars[0].volume == 7.0


def test_flat_position_writes_zero_row():
    class FakeMonitor:
        def __init__(self) -> None:
            self.rows: list = []

        def write(self, row) -> None:
            self.rows.append(row)

    class FakeHost:
        account = "simnow"
        strategy_lots: dict = {}
        _migrating: set = set()

        def __init__(self) -> None:
            self.monitor = FakeMonitor()

        def _lots_avg(self, lots):
            return 0.0

        def _floating_entry(self, strategy, avg_price):
            return 0.0

    class FakeStrategy:
        strategy_name = "s1"
        vt_symbol = "m2701.DCE"
        pos = 0

    host = FakeHost()
    write_position_snapshot(host, FakeStrategy(), "s1")

    assert len(host.monitor.rows) == 1
    assert host.monitor.rows[0].volume == 0
    assert host.monitor.rows[0].vt_symbol == "m2701.DCE"


def _make_monitor():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return SimpleNamespace(engine=engine)


def _add_order(session, account: str, status: str, oid: str) -> None:
    session.add(
        Order(
            vt_orderid=oid,
            strategy="s1",
            account=account,
            symbol="m2701",
            exchange="DCE",
            direction="LONG",
            offset="OPEN",
            price=1.0,
            volume=1.0,
            traded=0.0,
            status=status,
            submit_time="2026-11-17 09:00:00",
        )
    )


def test_mark_stale_orders_marks_all_active_states_for_one_account():
    monitor = _make_monitor()
    session = sessionmaker(bind=monitor.engine)()
    _add_order(session, "simnow", "SUBMITTING", "a1")
    _add_order(session, "simnow", "NOTTRADED", "a2")
    _add_order(session, "simnow", "PARTTRADED", "a3")
    _add_order(session, "simnow", "ALLTRADED", "a4")
    _add_order(session, "real", "NOTTRADED", "b1")
    session.commit()

    count = repo.mark_stale_orders(monitor, "simnow", lambda _m: None)

    assert count == 3
    rows = dict(session.execute(Order.__table__.select().with_only_columns(
        Order.vt_orderid, Order.status
    )).all())
    assert rows["a1"] == "CANCELLED"
    assert rows["a2"] == "CANCELLED"
    assert rows["a3"] == "CANCELLED"
    assert rows["a4"] == "ALLTRADED"
    # 另一个账户不能被误改
    assert rows["b1"] == "NOTTRADED"
    session.close()


def test_price_like_var_keeps_counters_and_periods():
    engine = object.__new__(RolloverCtaEngine)

    assert engine._is_price_like_var("bars_since_entry") is False
    assert engine._is_price_like_var("atr_period") is False
    assert engine._is_price_like_var("allow_long") is False
    assert engine._is_price_like_var("entry_price") is True
    assert engine._is_price_like_var("up_band") is True
    assert engine._is_price_like_var("stop_line") is True

    class Explicit:
        rollover_keep_vars = ("up_band",)
        rollover_drop_vars = ("bars_since_entry",)

    assert engine._is_price_like_var("up_band", Explicit()) is False
    assert engine._is_price_like_var("bars_since_entry", Explicit()) is True


def test_migration_exception_unfreezes_strategy():
    engine, strategy = make_engine(fills=[], positions=[])

    def boom(_vt_symbol):
        raise RuntimeError("ctp down")

    engine._ctp_position = boom
    engine._migrating.add(strategy.strategy_name)

    assert engine._migrate_position_worker(strategy, "m2701.DCE") is False
    assert engine._migrating == set()
    assert "异常" in engine.notify.joined()


def test_notification_account_prefix():
    nm = object.__new__(NotificationManager)
    nm.account_label = ACCOUNT_LABELS["simnow"]
    assert nm._prefix("x") == "【模拟盘】x"
    assert nm._prefix("【实盘】x") == "【实盘】x"

    nm.account_label = ""
    assert nm._prefix("x") == "x"


def test_secrets_read_from_account_dir_only():
    base = Path(__file__).resolve().parent / "_account_dir_test"
    vntrader = base / ".vntrader"
    vntrader.mkdir(parents=True, exist_ok=True)
    old = Path.cwd()
    try:
        os.chdir(base)
        assert config.candidate_paths() == [vntrader / "secrets.yaml"]
    finally:
        os.chdir(old)
        shutil.rmtree(base, ignore_errors=True)


def test_notification_queue_full_keeps_new_message():
    nm = object.__new__(NotificationManager)
    nm._closed = threading.Event()
    nm._queue = queue.Queue(maxsize=1)
    nm.account_label = ""
    nm._log = lambda message: None

    assert nm.send_text("old") is True
    assert nm.send_text("new") is True
    text, _ = nm._queue.get_nowait()
    assert text == "new"


def test_split_close_plan_shfe_only():
    engine = object.__new__(RolloverCtaEngine)
    engine.strategy_lots = {
        "s": [
            [2.0, 3000.0, "2020-01-01", None],
            [1.0, 3010.0, trading_day(datetime.now()), None],
        ]
    }
    strategy = SimpleNamespace(strategy_name="s", vt_symbol="rb2701.SHFE")
    engine.main_engine = SimpleNamespace(
        get_contract=lambda vt: SimpleNamespace(exchange=Exchange.SHFE)
    )
    assert engine._split_close_plan(strategy, Offset.CLOSE, 3, False, False) == [
        (Offset.CLOSEYESTERDAY, 2.0),
        (Offset.CLOSETODAY, 1.0),
    ]

    engine.main_engine = SimpleNamespace(
        get_contract=lambda vt: SimpleNamespace(exchange=Exchange.DCE)
    )
    assert engine._split_close_plan(strategy, Offset.CLOSE, 3, False, False) == [
        (Offset.CLOSE, 3)
    ]

    engine.main_engine = SimpleNamespace(
        get_contract=lambda vt: SimpleNamespace(exchange=Exchange.SHFE)
    )
    engine.strategy_lots = {"s": [[1.0, 3000.0, "2020-01-01", None]]}
    assert engine._split_close_plan(strategy, Offset.CLOSE, 3, False, False) == [
        (Offset.CLOSE, 3)
    ]
