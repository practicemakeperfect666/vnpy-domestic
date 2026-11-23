"""盈亏纯计算：给定持仓批次、最新价、合约乘数，算出浮动盈亏。

三种口径必须分清楚（混用会让日报和策略卡对不上）：
- **开仓价口径**（`floating_entry`）：`Σ trade_rounds` + 这个 = 策略累计盈亏，给策略卡用；
- **逐日盯市**（`floating_mtm`）：隔夜批次按昨结算、当日批次按开仓价，给权益曲线用；
- 平仓时的已实现盈亏在 `pnl/lots.settle_close` 里，不在这里。
"""

from __future__ import annotations


def lots_avg(lots: list) -> float:
    """剩余批次加权均价；空批次返回 0。"""
    if not lots:
        return 0.0
    total = sum(batch[0] for batch in lots)
    if total == 0:
        return 0.0
    return sum(batch[0] * batch[1] for batch in lots) / total


def floating_entry(pos: float, last: float | None, avg_price: float, size: float) -> float:
    """浮动盈亏（开仓价口径）。(最新价 - 批次均价) × 持仓 × 乘数。"""
    if last is None or not pos or not avg_price or not size:
        return 0.0
    return (last - avg_price) * pos * size


def floating_mtm(
    lots: list,
    pos: float,
    last: float | None,
    size: float,
    settle: float | None,
    today: str,
) -> float:
    """浮动盈亏（逐日盯市）：隔夜批次成本 = 昨结算价，当日批次 = 开仓价。"""
    if last is None or not lots or not pos or not size:
        return 0.0
    total = 0.0
    for batch in lots:
        volume, price, day = batch[0], batch[1], batch[2]
        cost = settle if (settle and day < today) else price
        total += (last - cost) * volume * size
    return total if pos > 0 else -total


def holding_seconds(open_dt, close_dt) -> float | None:
    """持仓秒数；两个时间戳时区可能不同，统一成 naive 本地时间再相减。"""
    try:
        od, cd = open_dt, close_dt
        if getattr(od, "tzinfo", None) is not None:
            od = od.astimezone().replace(tzinfo=None)
        if getattr(cd, "tzinfo", None) is not None:
            cd = cd.astimezone().replace(tzinfo=None)
        return (cd - od).total_seconds()
    except Exception:
        return None


def fmt_holding(secs: float) -> str:
    """秒 -> 人话（给平仓通知用）。"""
    secs = max(0.0, float(secs))
    if secs < 60:
        return f"{secs:.0f} 秒"
    if secs < 3600:
        return f"{secs / 60:.0f} 分钟"
    if secs < 86400:
        return f"{secs / 3600:.1f} 小时"
    return f"{secs / 86400:.1f} 天"
