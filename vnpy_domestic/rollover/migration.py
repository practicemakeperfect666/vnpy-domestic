"""带仓移仓（换月）状态机 —— 全项目风险最高的一段代码，独立成模块以便单测。

流程：冻结 → 撤单 → 新合约开仓 → 旧合约平仓 → 交回事件线程切合约。

失败分两阶段收尾，这是本模块的核心不变量：
- **阶段 A（老仓一手没动）**：把新仓按实际成交量平掉，老合约保持不动；
- **阶段 B（老仓已经平了一部分）**：绝不回滚新仓（否则两边敞口反向），
  只继续把老仓平完；补不平就停策略、报出策略外账，等人工接管。

线程约束：本模块只在**移仓线程**里跑，不碰策略的 on_init/on_start（那是事件
线程的事）。策略对象只传进来读 `strategy_name`/`vt_symbol`/`pos`/`trading`。

`host` 接口（引擎实现）：`_migrating`、`strategy_lots`、`notify`、`main_engine`、
`cancel_all`、`_request_stop`、`_ctp_position`、`_strategy_position`、
`_aggressive_price`、`_send_manual`、`_finish_order`、`_order_trades`、`write_log`。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from vnpy.trader.constant import Direction, Offset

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

        # 账户总量必须 >= 本策略手数，否则说明归属已错乱，不能动
        account_total = long_vol + short_vol
        if use_lots and account_total + 1e-6 < qty:
            host.notify.send_text(
                templates.migration_attribution_mismatch(name, old, account_total, qty))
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
        """新合约对手价开仓，成交价与成交量记进 state。"""
        host = self.host
        open_dir = Direction.LONG if state.is_long else Direction.SHORT
        price = host._aggressive_price(state.new, open_dir)
        if not price:
            raise RuntimeError(f"{state.new} 没有行情，无法移仓")

        vt_orderid = host._send_manual(
            strategy, state.new, open_dir, Offset.OPEN, price, state.qty)
        if not vt_orderid:
            raise RuntimeError(
                f"新合约开仓委托失败（{state.new} {state.qty:g} 手 @ {price}）")

        filled, settled = host._finish_order(vt_orderid, state.qty)
        if filled > 0:
            state.opened.append((vt_orderid, filled))
            fills = host._order_trades(vt_orderid, price, filled)
            state.open_avg = (
                sum(p * v for p, v in fills) / sum(v for _, v in fills)
                if fills else price
            )
        if filled < state.qty:
            if filled > 0:
                host.notify.send_text(templates.migration_open_partial(
                    state.name, state.new, filled, state.qty, price, settled))
            raise RuntimeError(
                f"新合约开仓未完全成交（{filled:g}/{state.qty:g} 手）"
                + ("" if settled else "，委托未能撤销"))
        host.notify.send_text(templates.migration_open_done(
            state.name, state.new, state.qty, state.open_avg))

    # ------------------------------------------------------------ 3) 平旧仓
    def close_old_leg(self, strategy, state: MigrateState) -> None:
        """平掉老合约，按交易所规则拆平昨/平今。"""
        host = self.host
        close_dir = Direction.SHORT if state.is_long else Direction.LONG
        exchange = state.old.rsplit(".", 1)[-1]

        for offset, volume in positions.close_plan(exchange, state.qty, state.yd):
            old_price = host._aggressive_price(state.old, close_dir)
            if not old_price:
                raise RuntimeError(f"{state.old} 没有行情，无法平旧仓")

            vt_orderid = host._send_manual(
                strategy, state.old, close_dir, offset, old_price, volume)
            if not vt_orderid:
                raise RuntimeError(
                    f"平旧仓委托失败（{state.old} {offset.value} {volume:g} 手）")

            filled, settled = host._finish_order(vt_orderid, volume)
            for price, vol in host._order_trades(vt_orderid, old_price, filled):
                state.close_fills.append((offset, price, vol))
            state.closed_old += filled

            if filled < volume:
                host.notify.send_text(templates.migration_close_partial(
                    state.name, state.old, offset.value, filled, volume,
                    old_price, state.closed_old, state.qty, settled))
                raise RuntimeError(
                    f"平旧仓未完全成交（{offset.value} {filled:g}/{volume:g} 手）"
                    + ("" if settled else "，委托未能撤销"))
            host.notify.send_text(templates.migration_close_done(
                state.name, filled, offset.value, old_price))

    # ------------------------------------------------- 阶段 B：只往前补平
    def close_remaining_old(self, strategy, state: MigrateState, exc: Exception) -> bool:
        """老仓已平掉一部分：只继续平，不回滚新仓。返回 True = 补平完成。"""
        host = self.host
        close_dir = Direction.SHORT if state.is_long else Direction.LONG
        exchange = state.old.rsplit(".", 1)[-1]
        remaining = state.qty - state.closed_old
        host.notify.send_text(templates.migration_close_interrupted(
            state.name, exc, state.closed_old, remaining))

        cancel_failed = False
        for attempt in range(1, 4):
            # 每轮按**本策略剩余批次**重算（别的策略的仓不能平）
            lot_now, lot_yd_now = host._strategy_position(state.name)
            if lot_now > 0:
                yd_now = lot_yd_now
                live = min(lot_now, remaining)
            else:
                ln, sn, lyd, syd = host._ctp_position(state.old)
                live = min(ln if state.is_long else sn, remaining)
                yd_now = lyd if state.is_long else syd

            if live <= 0:
                state.closed_old = state.qty
                remaining = 0.0
                break

            for offset, volume in positions.close_plan(exchange, live, yd_now):
                old_price = host._aggressive_price(state.old, close_dir)
                if not old_price:
                    break
                vt_orderid = host._send_manual(
                    strategy, state.old, close_dir, offset, old_price, volume)
                if not vt_orderid:
                    continue

                filled, settled_now = host._finish_order(vt_orderid, volume)
                for price, vol in host._order_trades(vt_orderid, old_price, filled):
                    state.close_fills.append((offset, price, vol))
                state.closed_old += filled

                if not settled_now:
                    # 撤不掉 = 还有活单会继续成交，再补平就会超平
                    host.notify.send_text(templates.migration_cancel_failed(
                        state.name, state.old, state.closed_old, state.qty))
                    cancel_failed = True
                    break

            if cancel_failed:
                break
            remaining = state.qty - state.closed_old
            if remaining <= 0:
                break
            host.write_log(f"第 {attempt} 次补平未完成，剩 {remaining:g} 手", strategy)

        if remaining > 0:
            old_vol, _, _, _ = host._ctp_position(state.old)
            new_vol, _, _, _ = host._ctp_position(state.new)
            host.notify.send_text(templates.migration_manual_needed(
                state.name, state.old, state.new, old_vol, new_vol,
                strategy.pos, remaining))
            # 策略对象只能在事件线程操作：这里只投递，由引擎在 timer 里 stop
            host._request_stop(state.name)
            host._migrating.discard(state.name)
            return False
        return True

    # ------------------------------------------------- 阶段 A：回滚新仓
    def rollback_new_leg(self, strategy, state: MigrateState, exc: Exception) -> None:
        """老仓一手没动：按实际成交量把新仓平掉，老仓保持不动。"""
        host = self.host
        close_dir = Direction.SHORT if state.is_long else Direction.LONG

        if not state.opened:
            host.notify.send_text(
                templates.migration_rollback_none(state.name, state.old, state.new, exc))

        rollback_left = 0.0
        for _vt_orderid, volume in state.opened:
            tick_price = host._aggressive_price(state.new, close_dir)
            if not tick_price:
                rollback_left += volume
                host.notify.send_text(templates.migration_rollback_no_tick(state.new, volume))
                continue

            # 刚开的仓是“今仓”：SHFE/INE 必须平今，净持仓交易所用平仓
            new_exchange = state.new.rsplit(".", 1)[-1]
            rb_offset = positions.close_plan(new_exchange, volume, 0.0)[0][0]
            rollback_id = host._send_manual(
                strategy, state.new, close_dir, rb_offset, tick_price, volume)
            rolled, settled = host._finish_order(rollback_id, volume)

            if rolled < volume:
                rollback_left += volume - rolled
                host.notify.send_text(templates.migration_rollback_partial(
                    state.name, state.new, rolled, volume, settled))
            elif settled:
                host.notify.send_text(templates.migration_rollback_done(state.new, rolled))

        if rollback_left > 0:
            host.notify.send_text(templates.migration_rollback_left(state.new, rollback_left))
        host._migrating.discard(state.name)
