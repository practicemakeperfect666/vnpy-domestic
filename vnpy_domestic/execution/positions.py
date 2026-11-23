"""持仓视图：把 CTP 的 PositionData 读成“账户某合约多/空/昨仓”，并给出平仓规划。

CTP 的坑都在这里：
- DCE/CZCE/GFEX 是**净持仓**，`direction=NET`、`volume` 可能为负；
- SHFE/INE 平仓要区分平今/平昨，涨跌停时还必须先平昨；
- 策略级归属不在这里（CTP 持仓没有策略标签），由引擎的 `strategy_lots` 负责。
"""

from __future__ import annotations

from vnpy.trader.constant import Direction, Offset

# 需要拆分平今/平昨的交易所
SPLIT_OFFSET_EXCHANGES = ("SHFE", "INE")


def ctp_position(oms, vt_symbol: str) -> tuple[float, float, float, float]:
    """(多头量, 空头量, 多头昨仓, 空头昨仓) —— 以 CTP 持仓为准，NET 按符号拆。"""
    long_vol = short_vol = long_yd = short_yd = 0.0
    for pos in oms.get_all_positions():
        if pos.vt_symbol != vt_symbol:
            continue
        volume = pos.volume or 0
        yd_volume = pos.yd_volume or 0
        if pos.direction == Direction.LONG:
            long_vol += volume
            long_yd += yd_volume
        elif pos.direction == Direction.SHORT:
            short_vol += volume
            short_yd += yd_volume
        elif pos.direction == Direction.NET:
            if volume >= 0:
                long_vol += volume
                long_yd += yd_volume
            else:
                short_vol += abs(volume)
                short_yd += abs(yd_volume)
    return long_vol, short_vol, long_yd, short_yd


def strategy_position(lots: list, today: str) -> tuple[float, float]:
    """本策略自己的 (总手数, 昨仓手数) —— 策略级持仓归属的唯一来源。"""
    if not lots:
        return 0.0, 0.0
    total = 0.0
    yesterday = 0.0
    for batch in lots:
        volume = float(batch[0])
        total += volume
        if len(batch) > 2 and str(batch[2]) < today:
            yesterday += volume
    return total, yesterday


def close_plan(exchange: str, qty: float, yd: float) -> list[tuple[Offset, float]]:
    """平仓 offset 规划：上期/能源中心拆平昨/平今，其余净持仓交易所用 CLOSE。"""
    if exchange.upper() not in SPLIT_OFFSET_EXCHANGES:
        return [(Offset.CLOSE, qty)]
    plan: list[tuple[Offset, float]] = []
    yesterday = min(yd, qty)
    if yesterday > 0:
        plan.append((Offset.CLOSEYESTERDAY, yesterday))
    if qty - yesterday > 0:
        plan.append((Offset.CLOSETODAY, qty - yesterday))
    return plan


def ctp_avg_price(oms, vt_symbol: str, direction: Direction) -> float:
    """CTP 某方向持仓的加权成本价；NET 持仓按符号拆多空。"""
    volume = 0.0
    cost = 0.0
    for pos in oms.get_all_positions():
        if pos.vt_symbol != vt_symbol:
            continue
        if pos.direction == Direction.NET:
            side = Direction.LONG if (pos.volume or 0) > 0 else Direction.SHORT
            vol = abs(pos.volume or 0)
        else:
            side = pos.direction
            vol = pos.volume or 0
        if side != direction or not vol:
            continue
        price = getattr(pos, "price", 0) or 0
        volume += vol
        cost += vol * price
    return cost / volume if volume else 0.0
