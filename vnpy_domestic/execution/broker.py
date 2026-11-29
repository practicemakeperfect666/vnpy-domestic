"""下单执行：超价、发单、等成交、撤单、订阅。

这一层不碰策略状态，只做“把钱变成成交”的动作。两个关键约束：

1. **移仓单不能走 `CtaEngine.send_order`**：那个方法会把价格按 `strategy.vt_symbol`
   换算、还会被冻结逻辑拦住。移仓要直发 `main_engine.send_order`，再手工登记到
   `orderid_strategy_map`，这样成交回报仍走正常记账（持仓/批次/盈亏/通知）。
2. **`_finish_order` 必须能按实际成交量推进**：超时只代表“没完全成交”，不代表
   “没成交”。部分成交要返回真实数量，交给调用方决定回滚还是补平。
"""

from __future__ import annotations

import time
from datetime import datetime

from vnpy.trader.constant import Direction, OrderType, Status
from vnpy.trader.object import OrderRequest, SubscribeRequest


def _noop(_msg: str) -> None:
    pass


def aggressive_price(oms, vt_symbol: str, direction: Direction, ticks: int = 3,
                     log=_noop) -> float | None:
    """超价委托价：买 = 卖一 + N×tick，卖 = 买一 − N×tick，并夹在涨跌停内。

    移仓要的是“一定成交”，不是“占便宜”；滑价会记进日志，事后能算移仓成本。
    """
    tick = oms.get_tick(vt_symbol)
    contract = oms.get_contract(vt_symbol)
    if tick is None or contract is None:
        return None

    pricetick = contract.pricetick or 0
    if direction == Direction.LONG:
        base = tick.ask_price_1 or tick.last_price
        if not base:
            return None
        price = base + ticks * pricetick
        if tick.limit_up:                       # 超涨停是废单
            price = min(price, tick.limit_up)
    else:
        base = tick.bid_price_1 or tick.last_price
        if not base:
            return None
        price = base - ticks * pricetick
        if tick.limit_down:
            price = max(price, tick.limit_down)

    log(f"移仓超价 {ticks} 跳：{vt_symbol} {direction.value} "
        f"对手价 {base:.3f} → 委托 {price:.3f}")
    return price


def send_manual(host, strategy, vt_symbol: str, direction: Direction,
                offset, price: float, volume: float) -> str | None:
    """绕过 `strategy.vt_symbol` 直发订单，但**登记到策略映射**。

    `host` 只需提供：main_engine、orderid_strategy_map、strategy_orderid_map、
    order_send_times、write_log。
    """
    contract = host.main_engine.get_contract(vt_symbol)
    if contract is None:
        host.write_log(f"移仓下单失败：CTP 找不到合约 {vt_symbol}")
        return None
    req = OrderRequest(
        symbol=contract.symbol,
        exchange=contract.exchange,
        direction=direction,
        type=OrderType.LIMIT,
        volume=volume,
        price=price,
        offset=offset,
        reference="rollover",
    )
    vt_orderid = host.main_engine.send_order(req, contract.gateway_name)
    if vt_orderid:
        host.orderid_strategy_map[vt_orderid] = strategy
        host.strategy_orderid_map[strategy.strategy_name].add(vt_orderid)
        host.order_send_times[vt_orderid] = datetime.now()
        # 移仓单绕过了 CtaEngine.send_order，这里补记盘口基准（滑点要用）
        capture = getattr(host, "_capture_order_ref", None)
        if capture is not None:
            capture(vt_orderid, vt_symbol, direction)
        # 标记为“移仓腿”：成交回报里不能拿它加减 strategy.pos
        # （pos 的语义是“当前绑定合约的净持仓”，由切换时统一设为 ±qty）
        rollover_ids = getattr(host, "_rollover_orderids", None)
        if rollover_ids is not None:
            rollover_ids.add(vt_orderid)
    return vt_orderid


def wait_traded(oms, order_ids: list[str], expect: float, timeout: float = 3.0) -> bool:
    """等这些订单成交到 expect 手且全部到终态（超时返回 False）。"""
    if not order_ids:
        return False

    deadline = time.time() + timeout
    while time.time() < deadline:
        traded = 0.0
        finished = True
        for vt_orderid in order_ids:
            order = oms.get_order(vt_orderid)
            if order is None:
                finished = False
                continue
            traded += order.traded
            if order.status not in (Status.ALLTRADED, Status.CANCELLED, Status.REJECTED):
                finished = False
        if traded >= expect and finished:
            return True
        time.sleep(0.2)
    return False


def order_filled(oms, vt_orderid: str | None) -> float:
    """委托的实际成交量（OMS 里没有该单时按 0）。"""
    if not vt_orderid:
        return 0.0
    order = oms.get_order(vt_orderid)
    return float(order.traded or 0.0) if order else 0.0


def order_trades(oms, vt_orderid: str | None, fallback_price: float,
                 fallback_volume: float) -> list[tuple[float, float]]:
    """该委托的成交明细 [(price, volume)]；明细还没到就按委托价×成交量估算。"""
    if vt_orderid:
        getter = getattr(oms, "get_all_trades", None)
        if getter:
            fills = [(t.price, t.volume) for t in getter()
                     if t.vt_orderid == vt_orderid and t.volume]
            if fills:
                return fills
    if fallback_volume:
        return [(fallback_price, fallback_volume)]
    return []


def finish_order(oms, wait, vt_orderid: str | None, expect: float,
                 timeout: float = 10.0, log=_noop) -> tuple[float, bool]:
    """等成交；不足 expect 手就撤掉剩余并等终态。

    返回 ``(实际成交量, 委托是否已到终态)``。`wait` 由调用方注入（引擎传
    `self._wait_traded`），这样测试可以替换轮询实现而不必真等。

    超时默认 10 秒是**给挂单的成交窗口**，不是网络延迟：成交回报本身是秒级的，
    真正的风险是“挂单挂上去不一定成交”。所以超时后的撤单必须按实际成交量推进
    ——撤单回报到之前仍可能成交，把“没成交完”当成“没成交”会凭空制造单腿敞口。
    """
    if not vt_orderid:
        return 0.0, False
    if wait([vt_orderid], expect, timeout):
        return order_filled(oms, vt_orderid), True

    # 没等够：撤剩余，并给撤单回报留够时间（撤单前可能已成交，按实际量结算）
    for attempt in range(2):
        order = oms.get_order(vt_orderid)
        if order is None or not order.is_active():
            break
        try:
            # 必须用 order.orderid（不带 "CTP." 前缀）：CTP 网关撤单会
            # int(req.orderid.split("_")[0])，传 vt_orderid 直接 ValueError。
            req = order.create_cancel_request()
            oms.cancel_order(req, order.gateway_name)
            log(f"移仓委托超时，第 {attempt + 1} 次撤单：{vt_orderid}")
        except Exception as exc:
            log(f"移仓委托撤单异常：{vt_orderid} {exc}")
        if wait([vt_orderid], 0, 6.0):
            break

    order = oms.get_order(vt_orderid)
    filled = float(order.traded or 0.0) if order else 0.0
    settled = bool(order and order.status in
                   (Status.ALLTRADED, Status.CANCELLED, Status.REJECTED))
    return filled, settled


def subscribe_and_wait_tick(oms, vt_symbol: str, timeout: float = 10.0,
                            log=_noop) -> bool:
    """订阅合约并等首个 tick。

    新主力此前没有策略订阅，OMS 里没有行情 → 超价算不出来 → 移仓必失败。
    """
    if oms.get_tick(vt_symbol) is not None:
        return True
    contract = oms.get_contract(vt_symbol)
    if contract is None:
        return False
    try:
        req = SubscribeRequest(symbol=contract.symbol, exchange=contract.exchange)
        oms.subscribe(req, contract.gateway_name)
    except Exception as exc:
        log(f"移仓订阅 {vt_symbol} 异常：{exc}")
        return False

    deadline = time.time() + timeout
    while time.time() < deadline:
        if oms.get_tick(vt_symbol) is not None:
            log(f"移仓已订阅 {vt_symbol}，收到行情")
            return True
        time.sleep(0.2)
    return False
