"""monitor.db 的读写语句 —— 引擎里不再出现 SQL 和表名。

所有函数都接收 `monitor`（MonitorWriter，提供 `.engine` 与 `.write()`），
不依赖引擎对象；`cache`/`log` 由调用方传入，方便单测。
"""

from __future__ import annotations

from vnpy_domestic.monitor.models import Settlement


def settle_of(monitor, account: str, vt_symbol: str, before_day: str,
              cache: dict, log) -> float | None:
    """取 before_day 之前最近一个交易日的结算价（逐日盯市的成本基准）。"""
    key = (vt_symbol, before_day)
    if key in cache:
        return cache[key]

    value = None
    if monitor:
        try:
            with monitor.engine.connect() as conn:
                row = conn.exec_driver_sql(
                    "SELECT price FROM settlements "
                    "WHERE account = ? AND symbol = ? AND trading_day < ? "
                    "ORDER BY trading_day DESC LIMIT 1",
                    (account, vt_symbol, before_day),
                ).fetchone()
            if row and row[0]:
                value = float(row[0])
        except Exception as exc:
            log(f"读结算价失败（{vt_symbol}）：{exc}")
    cache[key] = value
    return value


def save_settlement(monitor, account: str, day: str, vt_symbol: str,
                    price: float, update_time: str, cache: dict, log) -> None:
    """幂等写一条结算价：先删同 (交易日, 合约)，再异步插入。"""
    if not monitor:
        return
    try:
        with monitor.engine.begin() as conn:
            conn.exec_driver_sql(
                "DELETE FROM settlements "
                "WHERE account = ? AND trading_day = ? AND symbol = ?",
                (account, day, vt_symbol),
            )
    except Exception as exc:
        log(f"清理旧结算价失败（{vt_symbol}）：{exc}")

    monitor.write(
        Settlement(account=account, symbol=vt_symbol, trading_day=day,
                   price=price, update_time=update_time)
    )
    cache[(vt_symbol, day)] = price


def settlement_symbols(monitor, account: str, day: str, log) -> set:
    """某交易日已经写过结算价的合约集合。"""
    if not monitor:
        return set()
    try:
        with monitor.engine.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT symbol FROM settlements WHERE account = ? AND trading_day = ?",
                (account, day),
            ).fetchall()
        return {str(row[0]) for row in rows}
    except Exception as exc:
        log(f"读结算价失败：{exc}")
        return set()


def restore_today_realized(monitor, account: str, day: str, log) -> float:
    """进程重启后把“当日已实现”从监控库续上（CTP 没有这个字段）。"""
    if not monitor:
        return 0.0
    try:
        with monitor.engine.connect() as conn:
            row = conn.exec_driver_sql(
                "SELECT COALESCE(SUM(realized_pl), 0) FROM daily_pnl "
                "WHERE account = ? AND trading_day = ?",
                (account, day),
            ).fetchone()
    except Exception as exc:
        log(f"恢复当日已实现盈亏失败（按 0 计）：{exc}")
        return 0.0
    return float(row[0] or 0.0) if row else 0.0


def add_daily_pnl(monitor, day: str, strategy: str, account: str,
                  realized: float, log) -> None:
    """daily_pnl 累加写：同一交易日同一策略只保留一行，值相加。

    一个交易日可能被调用多次（夜盘 23:05 退出 + 次日 15:01 退出），
    所以是 upsert-add，不是 insert。
    """
    try:
        with monitor.engine.begin() as conn:
            row = conn.exec_driver_sql(
                "SELECT id, realized_pl FROM daily_pnl "
                "WHERE trading_day = ? AND strategy = ? AND account = ? "
                "ORDER BY id DESC LIMIT 1",
                (day, strategy, account),
            ).fetchone()
            if row:
                total = round(float(row[1] or 0.0) + realized, 2)
                conn.exec_driver_sql(
                    "UPDATE daily_pnl SET realized_pl = ?, cumulative_pl = ? WHERE id = ?",
                    (total, total, row[0]),
                )
            else:
                conn.exec_driver_sql(
                    "INSERT INTO daily_pnl "
                    "(trading_day, strategy, account, realized_pl, cumulative_pl) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (day, strategy, account, round(realized, 2), round(realized, 2)),
                )
    except Exception as exc:
        log(f"写 daily_pnl 失败（{strategy} {day}）：{exc}")


def daily_pnl_amounts(monitor, day: str, account: str, log) -> dict[str, float]:
    """读取某交易日某账户已经落库的已实现盈亏：{strategy: amount}。

    一个交易日的夜盘段和日盘段可能分两次写入 daily_pnl，日报在 15:01 汇总时
    需要把“之前已落库的段”与“当前内存中尚未落库的段”相加，才是完整交易日。
    """
    if not monitor:
        return {}
    try:
        with monitor.engine.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT strategy, realized_pl FROM daily_pnl "
                "WHERE trading_day = ? AND account = ? ORDER BY id DESC",
                (day, account),
            ).fetchall()
    except Exception as exc:
        log(f"读 daily_pnl 失败（{day}）：{exc}")
        return {}

    amounts: dict[str, float] = {}
    for strategy, realized in rows:
        # ORDER BY id DESC：每个策略只取最新一行，避免历史重复行被重复相加
        amounts.setdefault(str(strategy), float(realized or 0.0))
    return amounts


def trade_round_totals(
    monitor, account: str, day: str, log
) -> tuple[dict[str, float], dict[str, float]]:
    """返回 (累计逐笔已实现, 当日逐笔已实现)：{strategy: amount}。

    `trade_rounds.pnl` 是开仓价口径、单位元；`trading_day` 是平仓交易日。
    """
    if not monitor:
        return {}, {}
    try:
        with monitor.engine.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT strategy, "
                "COALESCE(SUM(pnl), 0) AS total, "
                "COALESCE(SUM(CASE WHEN trading_day = ? THEN pnl ELSE 0 END), 0) AS today "
                "FROM trade_rounds WHERE account = ? GROUP BY strategy",
                (day, account),
            ).fetchall()
    except Exception as exc:
        log(f"读 trade_rounds 累计失败：{exc}")
        return {}, {}
    total = {str(r[0]): float(r[1] or 0.0) for r in rows}
    today = {str(r[0]): float(r[2] or 0.0) for r in rows}
    return total, today


def mark_stale_orders(monitor, account: str, log) -> int:
    """进程退出前把本账户所有未成交挂单标记为已撤销。

    只改 SUBMITTING 不够：真正挂在交易所的单状态是 NOTTRADED / PARTTRADED，
    不一起改的话前端“活跃挂单”和订单统计会跨日累积、永久虚高。
    必须按 account 过滤：实盘/模拟盘共用同一个 monitor.db，不能互相改状态。
    """
    if not monitor:
        return 0
    try:
        with monitor.engine.begin() as conn:
            result = conn.exec_driver_sql(
                "UPDATE orders SET status='CANCELLED' "
                "WHERE account = ? AND status IN ('SUBMITTING','NOTTRADED','PARTTRADED')",
                (account,),
            )
            count = result.rowcount
        if count:
            log(f"{account}: {count} 个未成交挂单标记为已撤销")
        return count
    except Exception as exc:
        log(f"标记挂单失效失败: {exc}")
        return 0


def lots_from_trades(monitor, account: str, vt_symbol: str, direction: str,
                     log) -> list[list]:
    """用 monitor.trades 的成交流水重建当前未平批次（账户级、跨策略合并）。

    用于策略 JSON 批次丢失/不完整时的兜底：只按成交方向/开平做 FIFO，
    返回 [[volume, price], ...]。数据库里没有完整历史时，调用方应校验
    总手数与 CTP 持仓是否一致，不一致就不要用它算逐笔。
    """
    if not monitor:
        return []
    try:
        symbol, exchange = vt_symbol.split(".")
    except ValueError:
        return []

    try:
        with monitor.engine.connect() as conn:
            # trades 本身没有 direction/offset，必须回查 orders；
            # orders 每个状态一行，只取该 vt_orderid 的最新一行，避免成交重复。
            # vt_orderid 必须连 account 一起 JOIN：monitor.db 是实盘/模拟盘共享的，
            # 两个 CTP 会话的 frontid_sessionid_orderref 完全可能撞号，只按
            # vt_orderid 关联会取到另一个账户的方向/开平，FIFO 配对和盈亏就全错了。
            rows = conn.exec_driver_sql(
                "SELECT o.direction, o.offset, t.price, t.volume "
                "FROM trades t JOIN orders o "
                "  ON o.vt_orderid = t.vt_orderid AND o.account = t.account "
                "WHERE t.account = ? AND t.symbol = ? AND t.exchange = ? "
                "AND o.id = (SELECT MAX(o2.id) FROM orders o2 "
                "            WHERE o2.vt_orderid = o.vt_orderid "
                "              AND o2.account = o.account) "
                "ORDER BY t.id",
                (account, symbol, exchange),
            ).fetchall()
    except Exception as exc:
        log(f"读成交重建批次失败（{vt_symbol}）：{exc}")
        return []

    lots: list[list] = []
    for trade_direction, offset, price, volume in rows:
        try:
            volume = float(volume)
            price = float(price)
        except (TypeError, ValueError):
            continue
        if volume <= 0:
            continue

        if offset == "OPEN":
            if trade_direction == direction:
                lots.append([volume, price])
            continue

        # 平仓成交的方向与持仓方向相反：卖平多、买平空
        close_direction = "LONG" if trade_direction == "SHORT" else "SHORT"
        if close_direction != direction:
            continue

        remaining = volume
        # 平今优先消耗当天最新批次；平昨/普通平仓按先开先平
        indices = (
            range(len(lots) - 1, -1, -1)
            if offset == "CLOSETODAY"
            else range(len(lots))
        )
        for idx in list(indices):
            if remaining <= 0:
                break
            if idx >= len(lots):
                continue
            take = min(lots[idx][0], remaining)
            lots[idx][0] -= take
            remaining -= take
        lots = [batch for batch in lots if batch[0] > 1e-9]

    return lots
