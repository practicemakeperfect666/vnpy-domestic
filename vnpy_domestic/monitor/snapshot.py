"""监控库快照：账户、持仓、策略状态、合约、K 线。

所有函数只做“读引擎状态 -> 组装 Row -> 丢给 MonitorWriter 队列”，不做阻塞 IO、
不判断交易逻辑。`host` 是引擎，提供：monitor / account / strategies / strategy_lots /
last_prices / main_engine / _migrating / _lots_avg / _floating_entry / _floating_mtm /
_margin_rate_of / _accountid / _last_balance / _last_available / _last_frozen。
"""

from __future__ import annotations

import time
from datetime import datetime

import psutil
from vnpy.trader.constant import Direction

from vnpy_domestic.domain import calendar
from vnpy_domestic.monitor.models import (
    Account,
    AccountIntradayPnl,
    AccountPosition,
    ApiStrategyLatest,
    Contract,
    Kline,
    Position,
    StrategyIntraday,
    StrategyStatus,
    SystemMetric,
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write_position_snapshot(host, strategy, strategy_name: str, force: bool = False) -> None:
    """每次成交后写一条策略持仓快照（均价取引擎批次）。

    移仓期间不写：两腿都走正常记账，pos 会瞬时翻倍（旧 3 手 + 新 3 手），
    写进去就是脏行；切完合约由引擎用 force=True 补。
    """
    if not force and strategy_name in host._migrating:
        return

    monitor = getattr(host, "monitor", None)
    if not monitor:
        return

    # 空仓也必须写一条 volume=0：positions 表按 (account, strategy, vt_symbol)
    # 取最新一行，不写 0 行的话最后一笔平仓前的旧行会永远被当成“当前持仓”，
    # 前端/接口会一直显示已经不存在的仓位（方向翻转时还会多出一条幽灵持仓）。
    avg_cost = host._lots_avg(host.strategy_lots.get(strategy_name))
    today = calendar.trading_day(datetime.now())
    pnl_entry = (
        round(host._floating_entry(strategy, avg_cost), 2)
        if strategy.pos
        else 0.0
    )
    pnl_mtm = 0.0
    if strategy.pos:
        fn = getattr(host, "_floating_mtm", None)
        if fn:
            try:
                pnl_mtm = round(fn(strategy, today), 2)
            except Exception:
                pnl_mtm = 0.0
    monitor.write(
        Position(
            strategy=strategy_name,
            account=host.account,
            vt_symbol=strategy.vt_symbol,
            direction=("long" if strategy.pos >= 0 else "short").upper(),
            volume=abs(strategy.pos),
            avg_price=round(avg_cost, 2),
            pnl=pnl_entry,
            pnl_mtm=pnl_mtm,
            trading_day=today,
            snapshot_time=_now(),
        )
    )


def write_position_live(host, strategy, strategy_name: str) -> None:
    """3 秒更新最新持仓行的 pnl/pnl_mtm，不新增历史行（历史行由成交/15min 写）。"""
    if strategy_name in host._migrating:
        return
    monitor = getattr(host, "monitor", None)
    if not monitor:
        return
    fn = getattr(monitor, "write_position_live", None)
    if not fn:
        return
    avg_cost = host._lots_avg(host.strategy_lots.get(strategy_name))
    today = calendar.trading_day(datetime.now())
    pnl_entry = (
        round(host._floating_entry(strategy, avg_cost), 2)
        if strategy.pos
        else 0.0
    )
    pnl_mtm = 0.0
    if strategy.pos:
        mtm = getattr(host, "_floating_mtm", None)
        if mtm:
            try:
                pnl_mtm = round(mtm(strategy, today), 2)
            except Exception:
                pnl_mtm = 0.0
    fn(
        account=host.account,
        strategy=strategy_name,
        vt_symbol=strategy.vt_symbol,
        direction=("long" if strategy.pos >= 0 else "short").upper(),
        volume=abs(strategy.pos),
        avg_price=round(avg_cost, 2),
        pnl=pnl_entry,
        pnl_mtm=pnl_mtm,
        trading_day=today,
        snapshot_time=_now(),
    )


def snapshot_realtime(host, now: str, today: str, intraday: bool) -> None:
    """定时快照：策略状态 / 系统指标 / 账户持仓。

    `intraday=True` 时额外写 15 分钟一条的权益曲线（由引擎按 900 秒节流）。
    两套盈亏口径在这里分开写：策略卡用开仓价口径，权益曲线用逐日盯市口径。
    """
    monitor = host.monitor
    if not monitor:
        return

    for name, strategy in host.strategies.items():
        avg_price = host._lots_avg(host.strategy_lots.get(name))
        pnl_entry = round(host._floating_entry(strategy, avg_price), 2)
        pnl_mtm = round(host._floating_mtm(strategy, today), 2)

        status = "running" if strategy.trading else "stopped"
        parameters = {p: getattr(strategy, p) for p in strategy.parameters}
        variables = {
            v: getattr(strategy, v) for v in strategy.variables if hasattr(strategy, v)
        }
        monitor.write(
            StrategyStatus(
                strategy=name,
                account=host.account,
                symbol=strategy.vt_symbol,
                status=status,
                pos=strategy.pos,
                pnl=pnl_entry,
                pnl_mtm=pnl_mtm,
                parameters=parameters,
                variables=variables,
                update_time=now,
            )
        )
        # 物化一份给后端：同一个 key 原地覆盖，不新增行（后端只读这张小表）
        monitor.write_upsert(
            ApiStrategyLatest(
                account=host.account,
                strategy=name,
                symbol=strategy.vt_symbol,
                status=status,
                pos=strategy.pos,
                pnl=pnl_entry,
                pnl_mtm=pnl_mtm,
                parameters=parameters,
                variables=variables,
                update_time=now,
            )
        )
        write_position_live(host, strategy, name)
        if intraday:
            realized = host.strategy_cumulative_pl.get(name, 0.0)
            monitor.write(
                StrategyIntraday(
                    strategy=name,
                    account=host.account,
                    symbol=strategy.vt_symbol,
                    realized_pl=round(realized, 2),
                    floating_pl=pnl_mtm,
                    equity=round(realized + pnl_mtm, 2),
                    snapshot_time=now,
                )
            )
            # 持仓表也每 15 分钟更新一次；否则 positions.pnl_mtm 要等下一笔成交
            write_position_snapshot(host, strategy, name)

    uptime_seconds = int(time.time() - psutil.boot_time())
    monitor.write(
        SystemMetric(
            ts=now,
            cpu=psutil.cpu_percent(interval=None),
            mem=psutil.virtual_memory().percent,
            disk=psutil.disk_usage("/").percent,
            uptime=f"{uptime_seconds // 3600}h {(uptime_seconds % 3600) // 60}m",
        )
    )


def write_account_positions(host, now: str, realized_pl: float,
                            default_margin_rate: float = 0.08) -> None:
    """写 CTP 账户级真实持仓 + 当日权益快照（与策略持仓分开）。"""
    monitor = host.monitor
    if not monitor:
        return

    floating_pl = 0.0
    total_margin = 0.0
    for pos in host.main_engine.get_all_positions():
        floating_pl += pos.pnl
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

        monitor.write(
            AccountPosition(
                account=host.account,
                accountid=host._accountid,
                vt_symbol=pos.vt_symbol,
                direction=direction,
                volume=volume,
                price=round(pos.price, 2),
                pnl=round(pos.pnl, 2),
                snapshot_time=now,
            )
        )

    today = calendar.trading_day(datetime.now())
    monitor.write(
        AccountIntradayPnl(
            account=host.account,
            accountid=host._accountid,
            trading_day=today,
            realized_pl=round(realized_pl, 2),
            floating_pl=round(floating_pl, 2),
            balance=host._last_balance,
            snapshot_time=now,
        )
    )
    monitor.write(
        Account(
            account=host.account,
            accountid=host._accountid,
            balance=host._last_balance,
            available=host._last_available,
            frozen=host._last_frozen,
            margin=round(total_margin, 2),
            pnl=round(floating_pl, 2),
            snapshot_time=now,
        )
    )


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


def write_kline(monitor, account: str, bar) -> None:
    """BarGenerator 合成 1min bar 时写 K 线。"""
    if not monitor:
        return
    monitor.write(
        Kline(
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
    )


def attach_kline_writer(strategy, writer) -> None:
    """给策略的 BarGenerator 挂上 K 线写库回调（幂等）。"""
    bg = getattr(strategy, "bg", None)
    if bg is not None and hasattr(bg, "kline_writer") and bg.kline_writer is None:
        bg.kline_writer = writer
