"""SQLAlchemy models for market.db (K-lines only)."""

from sqlalchemy import Float, Index, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class MarketBase(DeclarativeBase):
    pass


class Kline(MarketBase):
    """1 分钟 K 线，自然键 (symbol, account, interval, datetime)。"""

    __tablename__ = "klines"
    __table_args__ = (
        Index(
            "ux_klines_natural_key",
            "symbol",
            "account",
            "interval",
            "datetime",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    exchange: Mapped[str] = mapped_column(String(16))
    account: Mapped[str] = mapped_column(String(16), index=True)
    interval: Mapped[str] = mapped_column(String(8))
    datetime: Mapped[str] = mapped_column(String(32), index=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)
