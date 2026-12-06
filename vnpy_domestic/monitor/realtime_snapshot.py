"""Project the trading process's in-memory state into realtime.db.

This is a *current-state* projection used by WS. It intentionally does not
append history: every row is UPSERTed. History stays in monitor.db.

P&L fields:
  * floating_entry / pnl_entry: from the strategy lots and last price
  * floating_mtm / pnl_mtm: today's move (overnight lot at previous settle)
  * realized_today_mtm: prior daily_pnl segments for today + current memory
  * pnl_today: realized_today_mtm + floating_mtm

Account-level P&L is not derived: CTP only exposes aggregate position data,
so rt_account stores the raw position_profit/close_profit/commission fields.
"""

from __future__ import annotations

import time

import psutil
from vnpy.trader.constant import Direction

from .realtime_models import (
    RtAccount,
    RtAccountPosition,
    RtPosition,
    RtStrategy,
    RtSystem,
)


def _size(host, vt_symbol: str) -> float:
    try:
        contract = host.main_engine.get_contract(vt_symbol)
    except Exception:
        contract = None
    return float(contract.size) if contract and contract.size else 0.0


def _last_price(host, vt_symbol: str) -> float:
    return float(getattr(host, "last_prices", {}).get(vt_symbol, 0.0) or 0.0)


def _settle(host, vt_symbol: str, today: str) -> float | None:
    getter = getattr(host, "_settle_of", None)
    if not callable(getter):
        return None
    try:
        return getter(vt_symbol, today)
    except Exception:
        return None


def _lot_stats(lots, today: str) -> dict[str, float]:
    """Return total/today/yesterday volume and average prices from lots."""
    total = 0.0
    today_vol = 0.0
    today_notional = 0.0
    yest_notional = 0.0
    all_notional = 0.0
    for batch in lots or []:
        vol = float(batch[0])
        price = float(batch[1])
        day = str(batch[2])
        total += vol
        all_notional += vol * price
        if day == today:
            today_vol += vol
            today_notional += vol * price
        else:
            yest_notional += vol * price
    yest_vol = total - today_vol
    return {
        "total": total,
        "today": today_vol,
        "yesterday": yest_vol,
        "avg": all_notional / total if total else 0.0,
        "avg_today": today_notional / today_vol if today_vol else 0.0,
        "avg_yesterday": yest_notional / yest_vol if yest_vol else 0.0,
    }


def _prior_daily_pl(host, today: str) -> dict[str, float]:
    """Cached daily_pnl amounts for today's already-persisted segments."""
    cache_day = getattr(host, "_rt_prior_day", "")
    if cache_day != today:
        host._rt_prior_day = today
        reader = getattr(host, "_daily_pl_amounts", None)
        host._rt_prior_pl = reader(today) if callable(reader) else {}
    return getattr(host, "_rt_prior_pl", {})


def snapshot_realtime(host, now: str, today: str) -> None:
    writer = getattr(host, "realtime", None)
    if writer is None:
        return

    ensure = getattr(host, "_ensure_rt_realized", None)
    if callable(ensure):
        ensure(today)

    account = getattr(host, "account", "real")
    accountid = getattr(host, "_accountid", "")
    positions = host.main_engine.get_all_positions()

    # ── CTP account current state ──
    total_margin = 0.0
    rt_positions = []
    current_keys: set[tuple[str, str]] = set()
    for pos in positions:
        volume = abs(float(pos.volume or 0))
        if not volume:
            continue
        direction = "LONG" if (pos.direction != Direction.SHORT and pos.volume > 0) else "SHORT"
        current_keys.add((pos.vt_symbol, direction))
        contract = host.main_engine.get_contract(pos.vt_symbol)
        size = float(contract.size) if contract and contract.size else 0.0
        rate_direction = Direction.LONG if direction == "LONG" else Direction.SHORT
        margin_rate = host._margin_rate_of(pos.vt_symbol, rate_direction)
        if margin_rate is None:
            margin_rate = 0.08
        total_margin += volume * float(pos.price) * size * margin_rate
        yd_volume = min(abs(float(getattr(pos, "yd_volume", 0) or 0)), volume)
        rt_positions.append(
            RtAccountPosition(
                account=account,
                vt_symbol=pos.vt_symbol,
                direction=direction,
                volume=volume,
                yd_volume=yd_volume,
                today_volume=max(volume - yd_volume, 0.0),
                # 3 位：CTP 的均价是 ΣPositionCost/(手数×乘数) 除出来的，
                # double 会有 118.20999999999998 这种尾巴；国债 tick 0.005 也要 3 位
                avg_price=round(float(pos.price), 3),
                pnl=round(float(pos.pnl or 0), 2),
                update_time=now,
            )
        )

    # 已平掉的账户持仓写 volume=0，避免 WS 继续显示旧仓
    previous_keys = getattr(host, "_rt_account_pos_keys", set())
    for vt_symbol, direction in previous_keys - current_keys:
        rt_positions.append(
            RtAccountPosition(
                account=account,
                vt_symbol=vt_symbol,
                direction=direction,
                volume=0.0,
                yd_volume=0.0,
                today_volume=0.0,
                avg_price=0.0,
                pnl=0.0,
                update_time=now,
            )
        )
    host._rt_account_pos_keys = current_keys

    # CTP 只给账户级汇总，不给今仓单独成本；这里只落 CTP 原始字段，
    # 不再推导 floating_mtm / pnl_today，避免近似值被当正式盈亏。
    ctp_position_profit = float(getattr(host, "_last_position_profit", 0.0) or 0.0)
    ctp_close_profit = float(getattr(host, "_last_close_profit", 0.0) or 0.0)
    ctp_commission = float(getattr(host, "_last_commission", 0.0) or 0.0)
    ctp_margin = float(getattr(host, "_last_margin", 0.0) or 0.0)
    rows = [
        RtAccount(
            account=account,
            accountid=accountid,
            trading_day=today,
            balance=float(getattr(host, "_last_balance", 0.0) or 0.0),
            available=float(getattr(host, "_last_available", 0.0) or 0.0),
            margin=round(ctp_margin if ctp_margin else total_margin, 2),
            frozen=float(getattr(host, "_last_frozen", 0.0) or 0.0),
            position_profit=round(ctp_position_profit, 2),
            close_profit=round(ctp_close_profit, 2),
            commission=round(ctp_commission, 2),
            update_time=now,
        )
    ]
    rows.extend(rt_positions)

    # ── Strategy current state ──
    prior = _prior_daily_pl(host, today)
    for name, strategy in host.strategies.items():
        lots = host.strategy_lots.get(name) or []
        stats = _lot_stats(lots, today)
        pos = float(strategy.pos or 0)
        volume = abs(pos)
        direction = "LONG" if pos > 0 else "SHORT"
        size = _size(host, strategy.vt_symbol)
        avg_price = host._lots_avg(lots)
        pnl_entry = round(host._floating_entry(strategy, avg_price), 2)
        pnl_mtm = round(host._floating_mtm(strategy, today), 2)
        settle = _settle(host, strategy.vt_symbol, today)
        mtm_ready = 1 if (stats["yesterday"] <= 0 or settle is not None) else 0
        realized_today_mtm = prior.get(name, 0.0) + host.strategy_cumulative_pl.get(name, 0.0)
        realized_today_entry = getattr(host, "_rt_realized_today", {}).get(name, 0.0)
        realized_total_entry = getattr(host, "_rt_realized_total", {}).get(name, 0.0)
        pos_today = stats["today"] if pos > 0 else -stats["today"]
        pos_yesterday = stats["yesterday"] if pos > 0 else -stats["yesterday"]
        last_price = _last_price(host, strategy.vt_symbol)
        parameters = {p: getattr(strategy, p) for p in strategy.parameters}
        variables = {
            v: getattr(strategy, v) for v in strategy.variables if hasattr(strategy, v)
        }
        rows.append(
            RtPosition(
                account=account,
                strategy=name,
                vt_symbol=strategy.vt_symbol,
                direction=direction,
                volume=volume,
                volume_today=stats["today"],
                volume_yesterday=stats["yesterday"],
                avg_price=round(avg_price, 3),
                avg_price_today=round(stats["avg_today"], 3),
                avg_price_yesterday=round(stats["avg_yesterday"], 3),
                last_price=last_price,
                size=size,
                pnl_entry=pnl_entry,
                pnl_mtm=pnl_mtm,
                mtm_ready=mtm_ready,
                trading_day=today,
                update_time=now,
            )
        )
        rows.append(
            RtStrategy(
                account=account,
                strategy=name,
                class_name=strategy.__class__.__name__,
                vt_symbol=strategy.vt_symbol,
                status="running" if strategy.trading else "stopped",
                pos=pos,
                pos_today=pos_today,
                pos_yesterday=pos_yesterday,
                avg_entry=round(avg_price, 2),
                last_price=last_price,
                size=size,
                floating_entry=pnl_entry,
                floating_mtm=pnl_mtm,
                realized_today_entry=round(realized_today_entry, 2),
                realized_today_mtm=round(realized_today_mtm, 2),
                pnl_today=round(realized_today_mtm + pnl_mtm, 2),
                realized_total_entry=round(realized_total_entry, 2),
                pnl_total_entry=round(realized_total_entry + pnl_entry, 2),
                mtm_ready=mtm_ready,
                parameters=parameters,
                variables=variables,
                update_time=now,
            )
        )

    # ── Server current state ──
    uptime_seconds = int(time.time() - psutil.boot_time())
    rows.append(
        RtSystem(
            account=account,
            host="",
            cpu=psutil.cpu_percent(interval=None),
            mem=psutil.virtual_memory().percent,
            disk=psutil.disk_usage("/").percent,
            uptime=f"{uptime_seconds // 3600}h {(uptime_seconds % 3600) // 60}m",
            update_time=now,
        )
    )
    writer.write_many(rows)
