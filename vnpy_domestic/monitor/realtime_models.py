"""SQLAlchemy models for realtime.db (WS-only current state).

Every table here is a materialized *current state*: one row per key, UPSERTed
by the trading process every 3 seconds. No history is kept here; history lives
in monitor.db (orders/trades/daily_pnl/account_history/...).

This module has its own DeclarativeBase so realtime.db can be created and
versioned independently from monitor.db.
"""

from sqlalchemy import JSON, Float, Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class RealtimeBase(DeclarativeBase):
    pass


class RtAccount(RealtimeBase):
    __tablename__ = "rt_account"

    account: Mapped[str] = mapped_column(String(16), primary_key=True)
    accountid: Mapped[str] = mapped_column(String(32), default="")
    trading_day: Mapped[str] = mapped_column(String(16), default="")
    balance: Mapped[float] = mapped_column(Float, default=0)
    available: Mapped[float] = mapped_column(Float, default=0)
    margin: Mapped[float] = mapped_column(Float, default=0)
    frozen: Mapped[float] = mapped_column(Float, default=0)
    # CTP AccountData 原样字段；CTP 不提供今仓成本，所以这里不做账户级
    # floating_mtm / pnl_today 的二次推导，避免把近似值当正式盈亏。
    position_profit: Mapped[float] = mapped_column(Float, default=0)
    close_profit: Mapped[float] = mapped_column(Float, default=0)
    commission: Mapped[float] = mapped_column(Float, default=0)
    update_time: Mapped[str] = mapped_column(String(32), default="")


class RtAccountPosition(RealtimeBase):
    __tablename__ = "rt_account_position"

    account: Mapped[str] = mapped_column(String(16), primary_key=True)
    vt_symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    direction: Mapped[str] = mapped_column(String(8), primary_key=True)
    volume: Mapped[float] = mapped_column(Float, default=0)
    yd_volume: Mapped[float] = mapped_column(Float, default=0)
    today_volume: Mapped[float] = mapped_column(Float, default=0)
    avg_price: Mapped[float] = mapped_column(Float, default=0)
    pnl: Mapped[float] = mapped_column(Float, default=0)
    update_time: Mapped[str] = mapped_column(String(32), default="")


class RtPosition(RealtimeBase):
    __tablename__ = "rt_position"

    account: Mapped[str] = mapped_column(String(16), primary_key=True)
    strategy: Mapped[str] = mapped_column(String(64), primary_key=True)
    vt_symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    direction: Mapped[str] = mapped_column(String(8), default="LONG")
    volume: Mapped[float] = mapped_column(Float, default=0)
    volume_today: Mapped[float] = mapped_column(Float, default=0)
    volume_yesterday: Mapped[float] = mapped_column(Float, default=0)
    avg_price: Mapped[float] = mapped_column(Float, default=0)
    avg_price_today: Mapped[float] = mapped_column(Float, default=0)
    avg_price_yesterday: Mapped[float] = mapped_column(Float, default=0)
    last_price: Mapped[float] = mapped_column(Float, default=0)
    size: Mapped[float] = mapped_column(Float, default=0)
    pnl_entry: Mapped[float] = mapped_column(Float, default=0)
    pnl_mtm: Mapped[float] = mapped_column(Float, default=0)
    mtm_ready: Mapped[int] = mapped_column(Integer, default=0)
    trading_day: Mapped[str] = mapped_column(String(16), default="")
    update_time: Mapped[str] = mapped_column(String(32), default="")


class RtStrategy(RealtimeBase):
    __tablename__ = "rt_strategy"

    account: Mapped[str] = mapped_column(String(16), primary_key=True)
    strategy: Mapped[str] = mapped_column(String(64), primary_key=True)
    class_name: Mapped[str] = mapped_column(String(128), default="")
    vt_symbol: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(16), default="stopped")
    pos: Mapped[float] = mapped_column(Float, default=0)
    pos_today: Mapped[float] = mapped_column(Float, default=0)
    pos_yesterday: Mapped[float] = mapped_column(Float, default=0)
    avg_entry: Mapped[float] = mapped_column(Float, default=0)
    last_price: Mapped[float] = mapped_column(Float, default=0)
    size: Mapped[float] = mapped_column(Float, default=0)
    floating_entry: Mapped[float] = mapped_column(Float, default=0)
    floating_mtm: Mapped[float] = mapped_column(Float, default=0)
    realized_today_entry: Mapped[float] = mapped_column(Float, default=0)
    realized_today_mtm: Mapped[float] = mapped_column(Float, default=0)
    pnl_today: Mapped[float] = mapped_column(Float, default=0)
    realized_total_entry: Mapped[float] = mapped_column(Float, default=0)
    pnl_total_entry: Mapped[float] = mapped_column(Float, default=0)
    mtm_ready: Mapped[int] = mapped_column(Integer, default=0)
    parameters: Mapped[dict] = mapped_column(JSON, default=dict)
    variables: Mapped[dict] = mapped_column(JSON, default=dict)
    update_time: Mapped[str] = mapped_column(String(32), default="")


class RtSystem(RealtimeBase):
    __tablename__ = "rt_system"

    # 按账户区分：实盘/模拟盘两个进程各自写自己的系统快照
    account: Mapped[str] = mapped_column(String(16), primary_key=True)
    host: Mapped[str] = mapped_column(String(128), default="")
    cpu: Mapped[float] = mapped_column(Float, default=0)
    mem: Mapped[float] = mapped_column(Float, default=0)
    disk: Mapped[float] = mapped_column(Float, default=0)
    uptime: Mapped[str] = mapped_column(String(32), default="")
    update_time: Mapped[str] = mapped_column(String(32), default="")
