"""SQLAlchemy models for monitor.db (history/audit only).

Current state lives in realtime.db (see realtime_models.py); K-lines live in
market.db (see market_models.py). This module keeps only the event/aggregate
tables the new path still uses.

All time fields store Beijing-time strings "YYYY-MM-DD HH:MM:SS".
"""

from sqlalchemy import Float, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    vt_orderid: Mapped[str] = mapped_column(String(64), index=True)
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    account: Mapped[str] = mapped_column(String(16), index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    exchange: Mapped[str] = mapped_column(String(16))
    direction: Mapped[str] = mapped_column(String(8))
    offset: Mapped[str] = mapped_column(String(8))
    price: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)
    traded: Mapped[float] = mapped_column(Float, default=0)
    status: Mapped[str] = mapped_column(String(16))
    submit_time: Mapped[str] = mapped_column(String(32))
    queue_delay_ms: Mapped[float] = mapped_column(Float, default=0)
    cancel_delay_ms: Mapped[float] = mapped_column(Float, default=0)
    # 发单瞬间的对手价（滑点基准，单位:元）；NULL=没抓到
    ref_price: Mapped[float | None] = mapped_column(Float, nullable=True)


class Trade(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    vt_tradeid: Mapped[str] = mapped_column(String(64), index=True)
    vt_orderid: Mapped[str] = mapped_column(String(64))
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    account: Mapped[str] = mapped_column(String(16), index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    exchange: Mapped[str] = mapped_column(String(16))
    price: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)
    slippage: Mapped[float] = mapped_column(Float, default=0)
    # 滑点（跳）：(成交价 − 发单瞬间对手价) / pricetick × 方向。
    # 正数=不利；NULL=当时没抓到盘口（集合竞价/涨跌停/历史数据）
    slip_ticks: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_time: Mapped[str] = mapped_column(String(32))


class AccountHistory(Base):
    """CTP 账户资金历史（15 分钟 + 进程退出时留档）。"""

    __tablename__ = "account_history"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(16), index=True)
    accountid: Mapped[str] = mapped_column(String(32), default="")
    trading_day: Mapped[str] = mapped_column(String(16), index=True)
    balance: Mapped[float] = mapped_column(Float)
    available: Mapped[float] = mapped_column(Float)
    frozen: Mapped[float] = mapped_column(Float)
    margin: Mapped[float] = mapped_column(Float)
    # CTP AccountData 原始字段：柜台给什么就存什么，不做账户级推导
    position_profit: Mapped[float] = mapped_column(Float, default=0)
    close_profit: Mapped[float] = mapped_column(Float, default=0)
    commission: Mapped[float] = mapped_column(Float, default=0)
    snapshot_time: Mapped[str] = mapped_column(String(32), index=True)


class AccountPositionHistory(Base):
    """CTP 账户持仓历史（15 分钟 + 进程退出时留档），含今/昨仓。"""

    __tablename__ = "account_position_history"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(16), index=True)
    accountid: Mapped[str] = mapped_column(String(32), default="")
    trading_day: Mapped[str] = mapped_column(String(16), index=True)
    vt_symbol: Mapped[str] = mapped_column(String(32), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    volume: Mapped[float] = mapped_column(Float)
    yd_volume: Mapped[float] = mapped_column(Float, default=0)
    today_volume: Mapped[float] = mapped_column(Float, default=0)
    price: Mapped[float] = mapped_column(Float)
    pnl: Mapped[float] = mapped_column(Float, default=0)
    snapshot_time: Mapped[str] = mapped_column(String(32), index=True)


class DailyPnl(Base):
    __tablename__ = "daily_pnl"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    trading_day: Mapped[str] = mapped_column(String(16), index=True)
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    account: Mapped[str] = mapped_column(String(16), index=True)
    realized_pl: Mapped[float] = mapped_column(Float)
    cumulative_pl: Mapped[float] = mapped_column(Float)


class StrategyHistory(Base):
    """策略日内权益历史，15 分钟一条（替代旧 strategy_intraday）。"""

    __tablename__ = "strategy_history"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(16), index=True)
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    class_name: Mapped[str] = mapped_column(String(128), default="")
    symbol: Mapped[str] = mapped_column(String(32))
    realized_pl: Mapped[float] = mapped_column(Float, default=0)
    floating_pl: Mapped[float] = mapped_column(Float, default=0)
    equity: Mapped[float] = mapped_column(Float, default=0)
    snapshot_time: Mapped[str] = mapped_column(String(32), index=True)


class Log(Base):
    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    ts: Mapped[str] = mapped_column(String(32), index=True)
    level: Mapped[str] = mapped_column(String(16))
    strategy: Mapped[str] = mapped_column(String(64), default="")
    account: Mapped[str] = mapped_column(String(16), index=True)
    message: Mapped[str] = mapped_column(String(512))


class TradeRound(Base):
    __tablename__ = "trade_rounds"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    strategy: Mapped[str] = mapped_column(String(64), index=True)
    symbol: Mapped[str] = mapped_column(String(32))
    exchange: Mapped[str] = mapped_column(String(16))
    account: Mapped[str] = mapped_column(String(16), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    entry_price: Mapped[float] = mapped_column(Float)
    exit_price: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)
    pnl: Mapped[float] = mapped_column(Float)
    holding_seconds: Mapped[float] = mapped_column(Float, default=0)
    open_time: Mapped[str] = mapped_column(String(32))
    close_time: Mapped[str] = mapped_column(String(32))
    trading_day: Mapped[str] = mapped_column(String(16))


class Contract(Base):
    """One row per contract; upserted by the trading process on every monitor cycle."""

    __tablename__ = "contracts"

    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(16), default="")
    name: Mapped[str] = mapped_column(String(64), default="")
    product: Mapped[str] = mapped_column(String(32), default="")
    size: Mapped[float] = mapped_column(Float, default=0)
    pricetick: Mapped[float] = mapped_column(Float, default=0)
    margin_rate: Mapped[float] = mapped_column(Float, default=0)
    update_time: Mapped[str] = mapped_column(String(32))


class Settlement(Base):
    """Daily settlement price per contract, used as MTM cost basis."""

    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(16), index=True, default="")
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    trading_day: Mapped[str] = mapped_column(String(16), index=True)
    price: Mapped[float] = mapped_column(Float)
    update_time: Mapped[str] = mapped_column(String(32))
