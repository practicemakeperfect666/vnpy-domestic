"""带仓移仓（换月）状态机 —— 全项目风险最高的一段代码，独立成模块以便单测。

流程**固定为先平后开**：冻结 → 撤单 → 平旧合约 → 开新合约 → 交回事件线程切合约。
先平后开不会出现新旧合约双倍持仓的窗口，保证金占用低，也不会留下锁仓形态；
代价是旧仓平掉到新仓开出之间有几秒零仓，所以失败补救必须可靠。

失败收场按"老仓平到哪了"分三种，这是本模块的核心不变量：
- 新仓一手没开：把已平掉的旧仓买回来（`restore_old_leg`），本次放弃、下个窗口重试；
- 新仓开了一部分：**绝不回滚新仓**（否则两边敞口反向），只把新腿补满继续切
  （`open_new_remaining`）；
- 补不满：停策略、报出策略外账，等人工接管。

线程约束：本模块只在**移仓线程**里跑，不碰策略的 on_init/on_start（那是事件
线程的事）。策略对象只传进来读 `strategy_name`/`vt_symbol`/`pos`/`trading`。

`host` 接口（引擎实现）：`_migrating`、`strategy_lots`、`notify`、`main_engine`、
`cancel_all`、`_request_stop`、`_ctp_position`、`_strategy_position`、
`_aggressive_price`、`_send_manual`、`_finish_order`、`_order_trades`、`write_log`。
"""

from __future__ import annotations

import os

import time
from dataclasses import dataclass, field
from datetime import datetime

from vnpy.trader.constant import Direction, Offset, Status

from vnpy_domestic.domain import calendar
from vnpy_domestic.execution import positions
from vnpy_domestic.notify import templates


@dataclass
class MigrateState:
    """一次移仓的运行时状态（只在这条移仓线程里读写）。"""

    name: str
    old: str
    new: str
    qty: float
    yd: float
    is_long: bool
    was_trading: bool
    side: str
    opened: list[tuple[str, float]] = field(default_factory=list)
    close_fills: list[tuple[Offset, float, float]] = field(default_factory=list)
    closed_old: float = 0.0
    open_avg: float = 0.0


# 追单：一条腿最多追这么多轮（`ROLLOVER_CHASE_ROUNDS`）。
# 每轮都**重新取最新对手价**，跳数固定；只有手数随成交递减。
try:
    CHASE_ROUNDS = max(1, int(os.getenv("ROLLOVER_CHASE_ROUNDS", "3") or "3"))
except ValueError:
    CHASE_ROUNDS = 3


class OverfillError(RuntimeError):
    """成交手数超过预期：账本与柜台必然不一致，只能停策略人工处理。

    自动回滚/补平都会按"预期手数"算，遇到超量只会越搞越乱，所以单独抛这个类型，
    由引擎直接停策略，不进 `_recover_close_first`。
    """


def chase_leg(host, strategy, vt_symbol: str, direction: Direction,
              offset: Offset, volume: float, label: str, rounds: int | None = None,
              ) -> tuple[list[tuple[str, float, float]], bool, float, bool, int]:
    """下单并追单：没成交不再干等，撤掉剩余后**用最新对手价再报一次**。

    每轮只报剩余手数，价格 = **最新**对手价 ± 固定跳数（`rollover_slippage_ticks`）。
    盘口变了价就跟着变，跳数不逐轮累加。
    返回 ``(orders, 是否成交满, 最后报价, 最后一轮是否撤干净, 被拒轮数)``；
    `orders` 里每项是 `(vt_orderid, 成交手数, 报价)` —— **没追满也要返回**，
    收场逻辑要靠它判断"新腿开没开、旧仓平了多少"。
    """
    base_ticks = int(getattr(host, "rollover_slippage_ticks", 3) or 3)
    total_rounds = rounds or CHASE_ROUNDS
    if volume <= 0:
        return [], True, 0.0, True, 0        # 没有要报的手数（正常流程不会走到）
    remaining = volume
    orders: list[tuple[str, float, float]] = []
    last_price = 0.0
    settled = True
    rejected = 0

    for round_no in range(1, total_rounds + 1):
        # 每轮重新读盘口：对手价是「当下」的，跳数固定
        price = host._aggressive_price(vt_symbol, direction, base_ticks)
        if not price:
            raise RuntimeError(f"{vt_symbol} 没有行情，无法{label}（第 {round_no} 轮）")
        last_price = price
        vt_orderid = host._send_manual(
            strategy, vt_symbol, direction, offset, price, remaining)
        if not vt_orderid:
            continue

        filled, settled = host._finish_order(vt_orderid, remaining)
        if _is_rejected(host, vt_orderid):
            rejected += 1
            if rejected == 1:       # 同一个原因刷屏没意义，每腿只报第一次
                host.notify.send_text(
                    f"⚠️ {label}委托被拒：{vt_symbol} {offset.value} "
                    f"{remaining:g} 手 @ {price:g}\n"
                    f"  查柜台/交易所回报确认原因，继续追剩余手数")
        if filled > remaining + 1e-6:
            # 超量成交：多出来的手数不在策略账本里，自动回滚只会越搞越乱
            host.notify.send_text(
                f"🚨 {label}超量成交：{vt_symbol} 预计 {remaining:g} 手，"
                f"实际成交 {filled:g} 手\n"
                f"  多出的手数不在策略账本里，已中止移仓，请立即人工核对两边持仓")
            raise OverfillError(
                f"{label}超量成交（{vt_symbol} 预计 {remaining:g} 手，实成 {filled:g} 手）")
        if filled > 0:
            orders.append((vt_orderid, filled, price))
        remaining -= filled
        if remaining <= 1e-6:
            return orders, True, last_price, True, rejected
        if not settled:
            # 撤不掉的活单还会继续成交，这时再报就是超量
            return orders, False, last_price, False, rejected

    return orders, False, last_price, settled, rejected


def _is_rejected(host, vt_orderid: str) -> bool:
    """这笔委托是不是被柜台/交易所拒了（只用于通知，不影响主流程）。"""
    try:
        order = host.main_engine.get_order(vt_orderid)
    except Exception:
        return False
    return getattr(order, "status", None) == Status.REJECTED


class PositionMigrator:
    """一次移仓的四个步骤，每步都可以单独调用/单独测试。"""

    def __init__(self, host) -> None:
        self.host = host

    # ---------------------------------------------------------------- 前置
    def plan(self, strategy, new_vt_symbol: str) -> MigrateState | None:
        """定手数、定方向、查双向持仓与账户总量；返回 None = 已判定不能移仓。"""
        host = self.host
        name = strategy.strategy_name
        old = strategy.vt_symbol

        long_vol, short_vol, long_yd, short_yd = host._ctp_position(old)
        if long_vol and short_vol:
            host.notify.send_text(templates.migration_locked(name, old, long_vol, short_vol))
            host._migrating.discard(name)
            return None

        # 手数以**本策略批次**为准（CTP 持仓没有策略标签，同合约多策略会吃错仓）
        today = calendar.trading_day(datetime.now())
        lot_qty, lot_yd = positions.strategy_position(
            host.strategy_lots.get(name) or [], today)
        use_lots = lot_qty > 0 and strategy.pos != 0
        if use_lots:
            qty, yesterday = lot_qty, lot_yd
            is_long = strategy.pos > 0
        else:
            qty = long_vol or short_vol
            yesterday = long_yd if long_vol else short_yd
            is_long = bool(long_vol)
            if qty and lot_qty == 0:
                host.write_log(
                    f"{name}：移仓时没有批次记录（strategy_lots 空），"
                    f"退回按账户口径 {qty:g} 手移仓", strategy)
                # 这是“可能吃掉同合约其他策略仓位”的路径，
                # 必须让人在手机上看到，不能只写日志。
                host.notify.send_text(
                    f"⚠️ {name}：{old} 没有策略批次记录，改按账户总量 {qty:g} 手移仓\n"
                    "  若该合约还有别的策略在跑，可能把它的仓一起移走，请核对持仓"
                )

        # 账户总量 < 本策略手数：默认只告警、仍按账本手数移仓。
        # 原因：CTP 持仓没有策略标签（含人工仓/其它策略），而且 simnow 的持仓
        # 回报可能晚到几分钟；拿它当中止条件会让移仓在启动初期必然失败。
        # 真要严格拦截时设 ROLLOVER_STRICT_ATTRIBUTION=1。
        account_total = long_vol + short_vol
        if use_lots and account_total + 1e-6 < qty:
            host.write_log(
                f"{name}：账户 {old} 仅 {account_total:g} 手，本策略账内 {qty:g} 手"
                f"（可能持仓回包还没到或含人工仓），仍按账本移仓", strategy)
            if os.getenv("ROLLOVER_STRICT_ATTRIBUTION", "0").strip() == "1":
                host.notify.send_text(
                    templates.migration_attribution_mismatch(
                        name, old, account_total, qty))
                host._migrating.discard(name)
                return None

        return MigrateState(
            name=name, old=old, new=new_vt_symbol, qty=qty, yd=yesterday,
            is_long=is_long, was_trading=strategy.trading,
            side="多" if is_long else "空",
        )

    # ---------------------------------------------------------------- 1) 撤单
    def cancel_before_migrate(self, strategy, state: MigrateState) -> None:
        """撤掉全部挂单，并复查是否真的撤干净（撤不掉的单会继续成交）。"""
        host = self.host
        host.cancel_all(strategy)

        # 只认**本策略**的活单：同合约可能还有别的策略在跑，把别人的挂单
        # 算进来会误判“没撤干净”，也会掩盖真正属于本策略的残留单。
        own = set(
            (getattr(host, "strategy_orderid_map", {}) or {}).get(
                strategy.strategy_name, ()
            ) or ()
        )

        def _own_active() -> int:
            getter = getattr(host.main_engine, "get_all_active_orders", None)
            if not callable(getter):
                return 0
            count = 0
            for order in getter():
                if getattr(order, "vt_symbol", "") != state.old:
                    continue
                if getattr(order, "vt_orderid", "") not in own:
                    continue
                is_active = getattr(order, "is_active", None)
                if callable(is_active) and not is_active():
                    continue
                count += 1
            return count

        # 撤单回报可能比预期慢：等 5 秒。查询异常**不能**当成“已撤干净”，
        # 否则会在残留挂单仍可能成交的情况下继续开新/平旧。
        left_n = 0
        unknown = ""
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                left_n = _own_active()
            except Exception as exc:
                unknown = str(exc)
                left_n = -1
                break
            if not left_n:
                break
            time.sleep(0.1)

        if left_n:
            reason = f"查询异常：{unknown}" if unknown else f"仍有 {left_n} 笔本策略挂单"
            host.notify.send_text(
                templates.migration_cancel_left(state.name, state.old, left_n)
            )
            host.write_log(f"撤单未清空（{reason}），中止移仓", strategy)
            raise RuntimeError(f"撤单未清空（{reason}），已中止移仓")
        host.notify.send_text(templates.migration_cancel_done(state.name, state.old))

    # ------------------------------------------------------------ 2) 开新仓
    def open_new_leg(self, strategy, state: MigrateState) -> None:
        """新合约开仓：对手价起步，没成交就重取盘口追，直到成交满或追满轮数。"""
        host = self.host
        open_dir = Direction.LONG if state.is_long else Direction.SHORT
        orders, complete, price, settled, rejected = chase_leg(
            host, strategy, state.new, open_dir, Offset.OPEN, state.qty, "新合约开仓")

        # 没追满也要把成交记进 state：收场逻辑靠它判断"新腿开没开"
        state.opened.extend((vt_orderid, filled) for vt_orderid, filled, _ in orders)
        fills: list[tuple[float, float]] = []
        for vt_orderid, filled, order_price in orders:
            got = host._order_trades(vt_orderid, order_price, filled)
            fills.extend(got or [(order_price, filled)])
        total = sum(vol for _, vol in fills)
        if total:
            state.open_avg = sum(p * v for p, v in fills) / total

        if not complete:
            filled = sum(v for _, v, _ in orders)
            if filled > 0:
                host.notify.send_text(templates.migration_open_partial(
                    state.name, state.new, filled, state.qty, price, settled))
            raise RuntimeError(
                f"新合约开仓未完全成交（{filled:g}/{state.qty:g} 手，"
                f"已追 {CHASE_ROUNDS} 轮"
                + (f"，其中 {rejected} 轮被拒" if rejected else "")
                + ("" if settled else "，有委托未能撤销")
                + "）")
        host.notify.send_text(templates.migration_open_done(
            state.name, state.new, state.qty, state.open_avg))

    # ------------------------------------------------------------ 3) 平旧仓
    def close_old_leg(self, strategy, state: MigrateState) -> None:
        """平掉老合约，按交易所规则拆平昨/平今；每一腿都追单。"""
        host = self.host
        close_dir = Direction.SHORT if state.is_long else Direction.LONG
        exchange = state.old.rsplit(".", 1)[-1]

        for offset, volume in positions.close_plan(exchange, state.qty, state.yd):
            orders, complete, price, settled, rejected = chase_leg(
                host, strategy, state.old, close_dir, offset, volume,
                f"平旧仓 {offset.value}")

            for vt_orderid, filled, order_price in orders:
                for fill_price, fill_vol in host._order_trades(
                        vt_orderid, order_price, filled):
                    state.close_fills.append((offset, fill_price, fill_vol))
            filled = sum(v for _, v, _ in orders)
            state.closed_old += filled

            if not complete:
                host.notify.send_text(templates.migration_close_partial(
                    state.name, state.old, offset.value, filled, volume,
                    price, state.closed_old, state.qty, settled))
                raise RuntimeError(
                    f"平旧仓未完全成交（{offset.value} {filled:g}/{volume:g} 手，"
                    f"已追 {CHASE_ROUNDS} 轮"
                    + (f"，其中 {rejected} 轮被拒" if rejected else "")
                    + ("" if settled else "，有委托未能撤销")
                    + "）")
            host.notify.send_text(templates.migration_close_done(
                state.name, filled, offset.value, price))

    # ------------------------------------- 先平后开：回滚 = 把旧仓补回来
    def restore_old_leg(self, strategy, state: MigrateState, volume: float) -> bool:
        """close-first 的回滚：把已经平掉的旧仓按原方向买/卖回来。

        先平后开时没有"新仓可回滚"，唯一的回滚就是把旧仓恢复，
        让系统回到移仓前的状态（下一轮窗口再重试）。
        """
        host = self.host
        if volume <= 0:
            return True
        open_dir = Direction.LONG if state.is_long else Direction.SHORT
        left = volume
        for _attempt in range(1, 3):
            price = host._aggressive_price(state.old, open_dir)
            if not price:
                host.notify.send_text(
                    f"🚨 {state.name} 回滚失败：{state.old} 没有行情，旧仓少 {left:g} 手，立即人工处理"
                )
                return False
            vt_orderid = host._send_manual(
                strategy, state.old, open_dir, Offset.OPEN, price, left)
            if not vt_orderid:
                continue
            filled, settled = host._finish_order(vt_orderid, left)
            left -= filled
            if left <= 1e-6:
                host.notify.send_text(
                    f"↩️ {state.name} 移仓已回滚：{state.old} 补回 {volume:g} 手"
                )
                return True
            if not settled:
                break
        host.notify.send_text(
            f"🚨 {state.name} 回滚未完成：{state.old} 仍少 {left:g} 手，立即人工处理"
        )
        return False

    def open_new_remaining(self, strategy, state: MigrateState) -> bool:
        """close-first：新腿只成交了一部分时继续补开（最多 3 轮）。"""
        host = self.host
        open_dir = Direction.LONG if state.is_long else Direction.SHORT
        opened = sum(v for _, v in state.opened)
        for _attempt in range(3):
            remaining = state.qty - opened
            if remaining <= 1e-6:
                return True
            price = host._aggressive_price(state.new, open_dir)
            if not price:
                return False
            vt_orderid = host._send_manual(
                strategy, state.new, open_dir, Offset.OPEN, price, remaining)
            if not vt_orderid:
                continue
            filled, _settled = host._finish_order(vt_orderid, remaining)
            if filled > 0:
                state.opened.append((vt_orderid, filled))
                opened += filled
        return opened >= state.qty - 1e-6

