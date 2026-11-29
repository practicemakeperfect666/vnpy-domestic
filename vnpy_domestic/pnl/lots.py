"""持仓批次队列 + 平仓匹配规则（覆盖全部 6 个交易所）。

平仓顺序规则：
- DCE/CZCE/GFEX：先开先平（FIFO）
- CFFEX：先平今仓，再平昨仓（2015 股灾后平今手续费高，默认先平今）
- SHFE/INE：平今(CLOSETODAY)/平昨(CLOSE/CLOSEYESTERDAY)指令可选；涨跌停强制先平昨仓
"""

from vnpy.trader.constant import Offset

from vnpy_domestic.domain.calendar import trading_day

__all__ = ["settle_close", "trading_day"]


def settle_close(
    lots: list,
    exchange,
    offset,
    qty: int,
    today: str,
    close_price: float,
    direction_mult: float,
    prev_settle: float | None = None,
    is_limit: bool = False,
    with_details: bool = False,
    vt_symbol: str | None = None,
):
    """按交易所规则从 lots 平掉 qty 手，原地修改 lots。

    with_details=False 返回已实现盈亏（点差，float）；
    with_details=True 返回 (pl, details)，
    details=[(volume, entry_price, open_day, pair_pl, open_dt), ...]

    lots: list of [volume, price, trading_day, open_datetime?, vt_symbol?]
        （可变批次，开仓时间序；第 4 项开仓时间、第 5 项所属合约都可选）
    direction_mult: 卖平多=1，买平空=-1
    vt_symbol: 本次平仓的合约。传了它就会**跳过其它合约的批次**——换月时同一策略
        的批次表里会同时存在新旧两个合约（先开新腿再平旧腿），CFFEX 的
        “先平今仓”排序会正好先撞上新腿那批，不跳过就会把新合约的价格当成
        旧合约的成本价，已实现盈亏和后续浮盈一起错。

    prev_settle: 隔日仓的逐日盯市成本基准（昨结算价）。None 时全部按开仓价算
    （累计盈亏口径）。传入时：返回的 pl 用逐日盯市口径（隔日仓=close-昨结算、
    当日仓=close-开仓价）；details 里的 pair_pl 始终是开仓价口径（供 trade_rounds
    交易绩效统计）。
    """
    ex = (exchange.value if hasattr(exchange, "value") else str(exchange)).upper()
    n = len(lots)

    if ex in ("DCE", "CZCE", "GFEX"):
        seq = list(range(n))  # 先开先平
    elif ex == "CFFEX":
        seq = sorted(range(n), key=lambda i: (lots[i][2] != today, i))  # 先今后昨
    elif ex in ("SHFE", "INE"):
        if is_limit:
            seq = sorted(
                range(n), key=lambda i: (lots[i][2] == today, i)
            )  # 涨停强制先昨
        elif offset == Offset.CLOSETODAY:
            seq = [i for i in range(n) if lots[i][2] == today]  # 只平今
        else:
            seq = [i for i in range(n) if lots[i][2] < today]  # 平昨（CLOSE 默认）
    else:
        seq = list(range(n))

    pl = 0.0
    details = []
    remaining = qty
    for i in seq:
        if remaining <= 0:
            break
        b = lots[i]
        vol, price, _day = b[0], b[1], b[2]
        # 只吃本合约的批次（老批次没有第 5 项 → 视为未知，照旧参与匹配）
        if vt_symbol and len(b) > 4 and b[4] and b[4] != vt_symbol:
            continue
        open_dt = b[3] if len(b) > 3 else None
        take = min(vol, remaining)
        # 逐日盯市：隔日仓成本=昨结算价(prev_settle)，当日仓=开仓价
        cost = prev_settle if (prev_settle and _day < today) else price
        pair_pl = (close_price - cost) * take * direction_mult
        pair_open_pl = (close_price - price) * take * direction_mult
        pl += pair_pl
        if with_details:
            details.append((take, price, _day, pair_open_pl, open_dt))
        remaining -= take
        lots[i][0] = vol - take
    lots[:] = [b for b in lots if b[0] > 0]
    return (pl, details) if with_details else pl
