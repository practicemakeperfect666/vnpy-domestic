"""监控库快照：账户、持仓、策略状态、合约、K 线。

所有函数只做“读引擎状态 -> 组装 Row -> 丢给 MonitorWriter 队列”，不做阻塞 IO、
不判断交易逻辑。`host` 是引擎，提供：monitor / account / strategies / strategy_lots /
last_prices / main_engine / _migrating / _lots_avg / _floating_entry / _floating_mtm /
_margin_rate_of / _accountid / _last_balance / _last_available / _last_frozen。
"""

from __future__ import annotations

from datetime import datetime

from vnpy.trader.constant import Direction

from vnpy_domestic.domain import calendar
from vnpy_domestic.monitor.market_models import Kline
from vnpy_domestic.monitor.models import (
    AccountHistory,
    AccountPositionHistory,
    Contract,
    StrategyHistory,
)


def snapshot_realtime(host, now: str, today: str, intraday: bool) -> None:
    """定时快照：策略状态 / 系统指标 / 账户持仓。

    `intraday=True` 时额外写 15 分钟一条的权益曲线（由引擎按 900 秒节流）。
    两套盈亏口径在这里分开写：策略卡用开仓价口径，权益曲线用逐日盯市口径。
    """
    monitor = host.monitor
    if not monitor:
        return

    if not intraday:
        return
    reader = getattr(host, "_daily_pl_amounts", None)
    prior = reader(today) if callable(reader) else {}
    for name, strategy in host.strategies.items():
        pnl_mtm = round(host._floating_mtm(strategy, today), 2)
        # 完整交易日已实现 = 已落库段 + 当前内存段（夜盘 + 日盘）
        realized = prior.get(name, 0.0) + host.strategy_cumulative_pl.get(name, 0.0)
        monitor.write(
            StrategyHistory(
                account=host.account,
                strategy=name,
                class_name=strategy.__class__.__name__,
                symbol=strategy.vt_symbol,
                realized_pl=round(realized, 2),
                floating_pl=pnl_mtm,
                equity=round(realized + pnl_mtm, 2),
                snapshot_time=now,
            )
        )


def write_ctp_history(host, now: str, default_margin_rate: float = 0.08) -> None:
    """写 CTP 账户/持仓历史；只写 account_history 两张表，不写旧快照。"""
    monitor = host.monitor
    if not monitor:
        return

    today = calendar.trading_day(datetime.now())
    total_margin = 0.0
    history_positions = []
    for pos in host.main_engine.get_all_positions():
        if not pos.volume:
            continue

        # 净持仓交易所（DCE/CZCE/GFEX）CTP 返回 NET、volume 可负，拆成多/空
        if pos.direction == Direction.NET:
            direction = "LONG" if pos.volume > 0 else "SHORT"
            volume = abs(pos.volume)
        else:
            direction = pos.direction.name
            volume = pos.volume

        contract = host.main_engine.get_contract(pos.vt_symbol)
        size = contract.size if contract else 0
        rate_direction = Direction.LONG if direction == "LONG" else Direction.SHORT
        margin_rate = host._margin_rate_of(pos.vt_symbol, rate_direction)
        if margin_rate is None:
            margin_rate = default_margin_rate
        total_margin += volume * pos.price * size * margin_rate

        yd_volume = min(abs(float(getattr(pos, "yd_volume", 0) or 0)), volume)
        history_positions.append(
            AccountPositionHistory(
                account=host.account,
                accountid=host._accountid,
                trading_day=today,
                vt_symbol=pos.vt_symbol,
                direction=direction,
                volume=volume,
                yd_volume=yd_volume,
                today_volume=max(volume - yd_volume, 0.0),
                price=round(pos.price, 2),
                pnl=round(pos.pnl, 2),
                snapshot_time=now,
            )
        )

    ctp_margin = float(getattr(host, "_last_margin", 0.0) or 0.0)
    monitor.write(
        AccountHistory(
            account=host.account,
            accountid=host._accountid,
            trading_day=today,
            balance=host._last_balance,
            available=host._last_available,
            frozen=host._last_frozen,
            margin=round(ctp_margin if ctp_margin else total_margin, 2),
            position_profit=round(float(getattr(host, "_last_position_profit", 0.0) or 0.0), 2),
            close_profit=round(float(getattr(host, "_last_close_profit", 0.0) or 0.0), 2),
            commission=round(float(getattr(host, "_last_commission", 0.0) or 0.0), 2),
            snapshot_time=now,
        )
    )
    for row in history_positions:
        monitor.write(row)


def write_contract(monitor, contract, vt_symbol: str, margin_rate: float | None,
                   update_time: str) -> None:
    """Upsert 合约规格（symbol 是主键，前端合约卡用）。"""
    if not monitor or contract is None:
        return
    variety = "".join(ch for ch in vt_symbol.split(".")[0] if ch.isalpha())
    monitor.write_upsert(
        Contract(
            symbol=vt_symbol,
            exchange=contract.exchange.value,
            name=contract.name or "",
            product=variety,
            size=contract.size or 0,
            pricetick=contract.pricetick or 0,
            # 小数存储（0.06）；没有 openctp 数据时写 0，前端显示“动态”
            margin_rate=round(margin_rate or 0.0, 6),
            update_time=update_time,
        )
    )


def write_kline(market, account: str, bar) -> None:
    """BarGenerator 合成 1min bar 时写 market.db（自然键 UPSERT）。"""
    if not market:
        return
    row = Kline(
        symbol=bar.vt_symbol,
        exchange=bar.exchange.value,
        account=account,
        interval="1m",
        datetime=str(bar.datetime),
        open=bar.open_price,
        high=bar.high_price,
        low=bar.low_price,
        close=bar.close_price,
        volume=bar.volume,
    )
    market.write_kline(row)


def attach_kline_writer(strategy, writer) -> None:
    """给策略的 BarGenerator 挂上 K 线写库回调（幂等）。"""
    bg = getattr(strategy, "bg", None)
    if bg is not None and hasattr(bg, "kline_writer") and bg.kline_writer is None:
        bg.kline_writer = writer
