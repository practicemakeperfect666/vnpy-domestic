"""Read-only REST API for the monitor database.

All endpoints only query monitor.db; the backend never touches the
trading process or CTP. account/strategy query params filter rows;
omit them to return all accounts.
"""

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from vnpy_domestic.domain import calendar
from vnpy_domestic.monitor.models import (
    Account,
    AccountIntradayPnl,
    AccountPosition,
    ApiStrategyLatest,
    Contract,
    DailyPnl,
    Kline,
    Log,
    Order,
    Position,
    StrategyIntraday,
    SystemMetric,
    Trade,
    TradeRound,
)

from .db import DB_PATH, engine, get_db, schema_version
from .klines import INTERVAL_MINUTES, aggregate

router = APIRouter(prefix="/api")


def _to_dict(obj) -> dict:
    return {
        c.name: getattr(obj, c.name) for c in obj.__table__.columns if c.name != "id"
    }


# Variety code -> Chinese product name. CTP returns the Chinese name only on
# live broker frontends; the simnow test frontend returns the raw code
# (e.g. "v2701"), so we map the variety code extracted from the symbol.
PRODUCT_NAME = {
    # DCE (lowercase)
    "m": "豆粕", "y": "豆油", "a": "豆一", "b": "豆二", "c": "玉米",
    "cs": "玉米淀粉", "p": "棕榈油", "i": "铁矿石", "j": "焦炭", "jm": "焦煤",
    "v": "PVC", "l": "聚乙烯", "pp": "聚丙烯", "eg": "乙二醇", "eb": "苯乙烯",
    "pg": "液化石油气", "rr": "粳米", "jd": "鸡蛋", "lh": "生猪",
    # CZCE (uppercase)
    "SR": "白糖", "TA": "PTA", "MA": "甲醇", "CF": "棉花", "CY": "棉纱",
    "OI": "菜籽油", "RM": "菜粕", "FG": "玻璃", "SA": "纯碱", "UR": "尿素",
    "AP": "苹果", "CJ": "红枣", "PK": "花生", "SF": "硅铁", "SM": "锰硅",
    "PF": "短纤", "PX": "对二甲苯", "PR": "瓶片", "SH": "烧碱",
    # SHFE (lowercase)
    "rb": "螺纹钢", "hc": "热轧卷板", "cu": "铜", "al": "铝", "zn": "锌",
    "pb": "铅", "ni": "镍", "sn": "锡", "au": "黄金", "ag": "白银",
    "ru": "天然橡胶", "bu": "石油沥青", "fu": "燃料油", "sp": "纸浆",
    "ss": "不锈钢", "wr": "线材", "ao": "氧化铝", "br": "丁二烯橡胶",
    # INE (lowercase)
    "sc": "原油", "lu": "低硫燃料油", "nr": "20号胶", "ec": "集运指数", "bc": "国际铜",
    # GFEX (lowercase)
    "si": "工业硅", "lc": "碳酸锂",
    # CFFEX (uppercase)
    "IF": "沪深300", "IH": "上证50", "IC": "中证500", "IM": "中证1000",
    "T": "10年期国债", "TF": "5年期国债", "TS": "2年期国债", "TL": "30年期国债",
}


def _product_name(symbol: str) -> str:
    """Map a vt_symbol to a Chinese product name via the variety code."""
    variety = "".join(ch for ch in symbol.split(".")[0] if ch.isalpha())
    return PRODUCT_NAME.get(variety, variety)


def _trading_day(ts: str | None) -> str:
    """订单提交时间 -> 交易日。规则只有一处：domain/calendar.trading_day。"""
    if not ts or len(ts) < 13:
        return ""
    d = datetime.strptime(ts[:10], "%Y-%m-%d")
    return calendar.trading_day(d.replace(hour=int(ts[11:13])))


def _current_trading_day() -> str:
    """北京现在 -> 交易日（同样走唯一实现）。"""
    return calendar.trading_day(datetime.now(ZoneInfo("Asia/Shanghai")))


@router.get("/account/latest")
def account_latest(account: str | None = None, db: Session = Depends(get_db)):
    maxid = (
        select(func.max(Account.id).label("mid"))
        .group_by(Account.account)
        .subquery()
    )
    stmt = select(Account).join(maxid, Account.id == maxid.c.mid)
    if account:
        stmt = stmt.where(Account.account == account)
    rows = db.scalars(stmt).all()

    # 当日已实现 = 引擎写的 account_intraday_pnl 最新一行（逐日盯市口径，
    # 与飞书日报一致；重启续算由引擎 _restore_today_realized 负责）
    intraday_maxid = (
        select(func.max(AccountIntradayPnl.id).label("mid"))
        .group_by(AccountIntradayPnl.account)
        .subquery()
    )
    realized_map = {
        row.account: (row.realized_pl or 0.0)
        for row in db.scalars(
            select(AccountIntradayPnl).join(
                intraday_maxid, AccountIntradayPnl.id == intraday_maxid.c.mid
            )
        ).all()
    }
    result = []
    for r in rows:
        d = _to_dict(r)
        d["realized_pl"] = round(realized_map.get(r.account, 0.0), 2)
        result.append(d)
    return result


@router.get("/positions")
def positions(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_db),
):
    maxid = (
        select(func.max(Position.id).label("mid"))
        .group_by(Position.account, Position.strategy, Position.vt_symbol)
        .subquery()
    )
    stmt = select(Position).join(maxid, Position.id == maxid.c.mid)
    if account:
        stmt = stmt.where(Position.account == account)
    if strategy:
        stmt = stmt.where(Position.strategy == strategy)
    # volume=0 是平仓/换月后补的“已平仓”快照：按 (账户, 策略, 合约) 取最新一行
    # 后再过滤，平仓后的 0 行才能盖掉之前的多头/空头行
    return [_to_dict(r) for r in db.scalars(stmt).all() if r.volume > 0]


@router.get("/account-positions")
def account_positions(
    account: str | None = None,
    db: Session = Depends(get_db),
):
    # 每账户最新一次快照的完整持仓（当前 CTP 持仓，非累积历史）
    latest_time = (
        select(
            AccountPosition.account,
            func.max(AccountPosition.snapshot_time).label("t"),
        )
        .group_by(AccountPosition.account)
        .subquery()
    )
    stmt = select(AccountPosition).join(
        latest_time,
        (AccountPosition.account == latest_time.c.account)
        & (AccountPosition.snapshot_time == latest_time.c.t),
    )
    if account:
        stmt = stmt.where(AccountPosition.account == account)
    return [_to_dict(r) for r in db.scalars(stmt).all() if r.volume > 0]


@router.get("/account-intraday-pnl")
def account_intraday_pnl(
    account: str | None = None,
    db: Session = Depends(get_db),
):
    maxid = (
        select(func.max(AccountIntradayPnl.id).label("mid"))
        .group_by(AccountIntradayPnl.account)
        .subquery()
    )
    stmt = select(AccountIntradayPnl).join(maxid, AccountIntradayPnl.id == maxid.c.mid)
    if account:
        stmt = stmt.where(AccountIntradayPnl.account == account)
    # realized_pl 直接用引擎写入的逐日盯市值（与飞书日报同口径）
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/strategies")
def strategies(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_db),
):
    # 直接读物化表：每个 (account, strategy) 一行，主键直查（不再扫 strategy_status）
    stmt = select(ApiStrategyLatest)
    if account:
        stmt = stmt.where(ApiStrategyLatest.account == account)
    if strategy:
        stmt = stmt.where(ApiStrategyLatest.strategy == strategy)
    rows = db.scalars(stmt).all()
    result = []
    for r in rows:
        d = _to_dict(r)
        d["name"] = _product_name(r.symbol)
        realized = (
            db.scalar(
                select(func.sum(TradeRound.pnl)).where(
                    TradeRound.account == r.account, TradeRound.strategy == r.strategy
                )
            )
            or 0.0
        )
        floating = d.get("pnl", 0.0) or 0.0
        pnl_mtm = d.get("pnl_mtm", 0.0) or 0.0
        d["pnl_entry"] = round(floating, 2)
        d["pnl_mtm"] = round(pnl_mtm, 2)
        d["realized_pnl"] = round(realized, 2)
        # 兼容旧前端：pnl 仍是“已平仓(逐笔) + 逐笔浮盈”
        d["pnl"] = round(realized + floating, 2)
        result.append(d)
    return result


@router.get("/orders")
def orders(
    account: str | None = None,
    strategy: str | None = None,
    active: bool = False,
    limit: int = 200,
    db: Session = Depends(get_db),
):
    maxid = (
        select(func.max(Order.id).label("mid"))
        .group_by(Order.vt_orderid)
        .subquery()
    )
    stmt = (
        select(Order)
        .join(maxid, Order.id == maxid.c.mid)
        .order_by(Order.id.desc())
        .limit(limit)
    )
    if account:
        stmt = stmt.where(Order.account == account)
    if strategy:
        stmt = stmt.where(Order.strategy == strategy)
    if active:
        stmt = stmt.where(
            Order.status.in_(("SUBMITTING", "NOTTRADED", "PARTTRADED"))
        )
    # keep the latest status per order id (filled orders hide prior working state)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/orders/stats")
def order_stats(account: str | None = None, db: Session = Depends(get_db)):
    """今日订单状态统计：按 vt_orderid 取最新状态（去重）再按账户分组。

    active（活跃挂单）= 最新状态 ∈ {SUBMITTING, NOTTRADED, PARTTRADED} 的订单数，
    跨天统计（挂单可跨夜，昨日报单未终态仍算当前挂单）。
    total/cancelled/rejected 按今日交易日过滤（夜盘归下一交易日），按唯一订单去重。
    """
    today = _current_trading_day()

    latest_id = (
        select(func.max(Order.id).label("max_id")).group_by(Order.vt_orderid).subquery()
    )
    stmt = (
        select(Order.account, Order.status, Order.submit_time).join(
            latest_id, Order.id == latest_id.c.max_id
        )
    )
    if account:
        stmt = stmt.where(Order.account == account)
    rows = db.execute(stmt).all()

    agg: dict = defaultdict(
        lambda: {
            "active": 0,
            "total": 0,
            "cancelled": 0,
            "rejected": 0,
            "by_status": defaultdict(int),
        }
    )
    for acct, status, submit_time in rows:
        a = agg[acct]
        a["by_status"][status] += 1
        if status in ("SUBMITTING", "NOTTRADED", "PARTTRADED"):
            a["active"] += 1
        if _trading_day(submit_time) == today:
            a["total"] += 1
            if status == "CANCELLED":
                a["cancelled"] += 1
            elif status == "REJECTED":
                a["rejected"] += 1

    result = []
    for acct in sorted(agg):
        a = agg[acct]
        total = a["total"]
        cancelled = a["cancelled"]
        result.append(
            {
                "account": acct,
                "trading_day": today,
                "total": total,
                "active": a["active"],
                "cancelled": cancelled,
                "rejected": a["rejected"],
                "cancel_rate": round(cancelled / total, 4) if total else 0.0,
                "by_status": dict(a["by_status"]),
            }
        )
    return result


@router.get("/orders/daily_freq")
def orders_daily_freq(
    account: str | None = None,
    strategy: str | None = None,
    days: int = 30,
    db: Session = Depends(get_db),
):
    """按日 + 账户 + 策略聚合下单/撤单频次，按 vt_orderid 取最新状态（去重）。

    total = 当日该策略的下单数（唯一订单），cancelled/rejected 按最新终态统计。
    """
    since = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=days)).strftime(
        "%Y-%m-%d"
    )

    latest_id = (
        select(func.max(Order.id).label("max_id")).group_by(Order.vt_orderid).subquery()
    )
    stmt = (
        select(Order.submit_time, Order.account, Order.strategy, Order.status).join(
            latest_id, Order.id == latest_id.c.max_id
        )
    )
    if account:
        stmt = stmt.where(Order.account == account)
    if strategy:
        stmt = stmt.where(Order.strategy == strategy)
    rows = db.execute(stmt).all()

    agg: dict = defaultdict(lambda: {"total": 0, "cancelled": 0, "rejected": 0})
    for submit_time, acct, strat, status in rows:
        day = _trading_day(submit_time)
        if not day or day < since:
            continue
        key = (day, acct, strat)
        agg[key]["total"] += 1
        if status == "CANCELLED":
            agg[key]["cancelled"] += 1
        elif status == "REJECTED":
            agg[key]["rejected"] += 1

    result = []
    for (day, acct, strat), v in sorted(agg.items()):
        v["cancel_rate"] = round(v["cancelled"] / v["total"], 4) if v["total"] else 0.0
        result.append({"day": day, "account": acct, "strategy": strat, **v})
    return result


@router.get("/trades")
def trades(
    account: str | None = None,
    strategy: str | None = None,
    limit: int = 200,
    db: Session = Depends(get_db),
):
    stmt = select(Trade).order_by(Trade.id.desc()).limit(limit)
    if account:
        stmt = stmt.where(Trade.account == account)
    if strategy:
        stmt = stmt.where(Trade.strategy == strategy)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/daily_pnl")
def daily_pnl(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = select(DailyPnl).order_by(DailyPnl.trading_day)
    if account:
        stmt = stmt.where(DailyPnl.account == account)
    if strategy:
        stmt = stmt.where(DailyPnl.strategy == strategy)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/daily_mtm")
def daily_mtm(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_db),
):
    """逐日盯市盈亏：每个策略每个交易日取最后一个 intraday 快照。

    当日盈亏 = 当日权益 - 上一交易日权益。
    权益 = 累计已实现 + 浮动，浮动以昨结算价为基准（引擎 pnl_mtm 口径），
    所以这个差值就是逐日盯市盈亏，包含浮动部分。
    """
    day = func.substr(StrategyIntraday.snapshot_time, 1, 10).label("day")
    last = (
        select(
            StrategyIntraday.account.label("account"),
            StrategyIntraday.strategy.label("strategy"),
            day,
            func.max(StrategyIntraday.snapshot_time).label("ts"),
        )
        .group_by(StrategyIntraday.account, StrategyIntraday.strategy, day)
        .subquery()
    )
    stmt = select(StrategyIntraday).join(
        last,
        (StrategyIntraday.account == last.c.account)
        & (StrategyIntraday.strategy == last.c.strategy)
        & (StrategyIntraday.snapshot_time == last.c.ts),
    )
    if account:
        stmt = stmt.where(StrategyIntraday.account == account)
    if strategy:
        stmt = stmt.where(StrategyIntraday.strategy == strategy)

    grouped = defaultdict(list)
    for r in db.scalars(stmt).all():
        grouped[(r.account, r.strategy)].append(r)

    out = []
    for (acct, name), items in grouped.items():
        items.sort(key=lambda r: r.snapshot_time or "")
        prev = 0.0
        for r in items:
            equity = float(r.equity or 0.0)
            out.append(
                {
                    "trading_day": (r.snapshot_time or "")[:10],
                    "account": acct,
                    "strategy": name,
                    "symbol": r.symbol,
                    "realized_pl": round(float(r.realized_pl or 0.0), 2),
                    "floating_pl": round(float(r.floating_pl or 0.0), 2),
                    "equity": round(equity, 2),
                    "pnl": round(equity - prev, 2),
                }
            )
            prev = equity
    out.sort(key=lambda d: (d["trading_day"], d["account"], d["strategy"]))
    return out


@router.get("/logs")
def logs(
    account: str | None = None, limit: int = 200, db: Session = Depends(get_db)
):
    stmt = select(Log).order_by(Log.id.desc()).limit(limit)
    if account:
        stmt = stmt.where(Log.account == account)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/system/latest")
def system_latest(db: Session = Depends(get_db)):
    stmt = select(SystemMetric).order_by(SystemMetric.id.desc()).limit(1)
    r = db.scalars(stmt).first()
    return _to_dict(r) if r else {}


@router.get("/time")
def server_time():
    """服务器当前北京时间"""
    return {
        "datetime": datetime.now(ZoneInfo("Asia/Shanghai")).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    }


KLINES_MAX_LIMIT = 5000


def _recent_klines(db: Session, symbol: str | None, account: str | None, count: int) -> list:
    """取最近 count 根 1 分钟 K，升序返回。

    截断放在 SQL 层：以前是先 `order_by(datetime).all()` 把该合约全部历史读进内存
    再切片，1 分钟线一年约 30 万行/品种，白白拖慢每次请求。
    """
    stmt = select(Kline).where(Kline.interval == "1m")
    if symbol:
        stmt = stmt.where(Kline.symbol == symbol)
    if account:
        stmt = stmt.where(Kline.account == account)
    rows = db.scalars(stmt.order_by(Kline.datetime.desc()).limit(count)).all()
    return list(reversed(rows))


@router.get("/klines")
def klines(
    symbol: str | None = None,
    account: str | None = None,
    interval: str = "1m",
    limit: int = 500,
    db: Session = Depends(get_db),
):
    limit = max(1, min(limit, KLINES_MAX_LIMIT))
    if interval not in INTERVAL_MINUTES:
        raise HTTPException(status_code=400, detail=f"不支持的周期: {interval}")
    minutes = INTERVAL_MINUTES[interval]
    # 合成 n 分钟需要 n 倍原始行，再多取一截补跨时段的断口
    rows = _recent_klines(db, symbol, account, limit * minutes + minutes)

    if minutes == 1:
        return [_to_dict(r) for r in rows[-limit:]]

    # 不传 account 时，同一合约可能混着实盘/模拟两个账户的数据，必须分组聚合
    groups: dict = defaultdict(list)
    for r in rows:
        groups[(r.symbol, r.account)].append(r)
    merged: list = []
    for group in groups.values():
        merged.extend(aggregate(group, interval))
    merged.sort(key=lambda b: b["datetime"])
    return merged[-limit:]


def _aggregate_account(rows, freq: str) -> list:
    """Bucket Account snapshots by (account, day/15min), keep the last of each.

    Keying by account matters: without it, two accounts' snapshots in the same
    bucket collapse into one row and the equity / margin charts silently drop
    whichever account was written first.
    """
    seen: dict = {}
    for r in rows:
        if freq == "daily":
            bucket = r.snapshot_time[:10]
        else:
            dt = datetime.strptime(r.snapshot_time, "%Y-%m-%d %H:%M:%S")
            bucket = dt.replace(minute=dt.minute // 15 * 15, second=0).strftime(
                "%Y-%m-%d %H:%M"
            )
        seen[(r.account, bucket)] = r
    return [(bucket, seen[(acct, bucket)]) for acct, bucket in sorted(seen)]


@router.get("/stats/summary")
def stats_summary(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_db),
):
    stmt = select(TradeRound)
    if account:
        stmt = stmt.where(TradeRound.account == account)
    if strategy:
        stmt = stmt.where(TradeRound.strategy == strategy)
    rounds = db.scalars(stmt).all()

    groups: dict = defaultdict(list)
    for r in rounds:
        groups[(r.account, r.strategy)].append(r)

    # 账户权益（收益率分母）：每账户最新一条
    maxid = (
        select(func.max(Account.id).label("mid"))
        .group_by(Account.account)
        .subquery()
    )
    balances: dict = {}
    for b in db.scalars(
        select(Account).join(maxid, Account.id == maxid.c.mid)
    ).all():
        balances[b.account] = b.balance

    def sub(rs, balance: float = 0.0):
        if not rs:
            return {
                "rounds": 0,
                "win_rate": 0,
                "pnl": 0,
                "profit_factor": 0,
                "payoff_ratio": 0,
                "avg_holding_seconds": 0,
                "return_rate": 0,
            }
        wins = [r for r in rs if r.pnl > 0]
        losses = [r for r in rs if r.pnl <= 0]
        gross_win = sum(r.pnl for r in wins)
        gross_loss = abs(sum(r.pnl for r in losses))
        avg_win = gross_win / len(wins) if wins else 0.0
        avg_loss = gross_loss / len(losses) if losses else 0.0
        total_pnl = round(sum(r.pnl for r in rs), 2)
        # profit_factor = 总盈利 / 总亏损；payoff_ratio = 平均盈利 / 平均亏损
        # （前端“盈亏比”展示的是后者，之前把两者混用了）
        profit_factor = gross_win / gross_loss if gross_loss else (gross_win or 0.0)
        payoff_ratio = avg_win / avg_loss if avg_loss else (avg_win or 0.0)
        return {
            "rounds": len(rs),
            "win_rate": round(len(wins) / len(rs), 4),
            "pnl": total_pnl,
            "profit_factor": round(profit_factor, 2),
            "payoff_ratio": round(payoff_ratio, 2),
            "avg_holding_seconds": round(
                sum(r.holding_seconds for r in rs) / len(rs), 2
            ),
            "return_rate": round(total_pnl / balance, 4) if balance else 0.0,
        }

    result = []
    for (acct, strat), rs in groups.items():
        balance = balances.get(acct, 0.0)
        overall = sub(rs, balance)
        trading_days = len({r.trading_day for r in rs})
        result.append(
            {
                "account": acct,
                "strategy": strat,
                "total_rounds": overall["rounds"],
                "avg_trades_per_day": round(
                    overall["rounds"] / trading_days, 2
                )
                if trading_days
                else 0,
                "win_rate": overall["win_rate"],
                "profit_factor": overall["profit_factor"],
                "payoff_ratio": overall["payoff_ratio"],
                "avg_holding_seconds": overall["avg_holding_seconds"],
                "pnl": overall["pnl"],
                "return_rate": overall["return_rate"],
                "long": sub([r for r in rs if r.direction == "LONG"], balance),
                "short": sub([r for r in rs if r.direction == "SHORT"], balance),
            }
        )
    return result


@router.get("/equity")
def equity(
    account: str | None = None,
    strategy: str | None = None,
    freq: str = "daily",
    db: Session = Depends(get_db),
):
    if strategy:
        if freq == "intraday":
            stmt = select(StrategyIntraday).order_by(StrategyIntraday.id)
            if account:
                stmt = stmt.where(StrategyIntraday.account == account)
            stmt = stmt.where(StrategyIntraday.strategy == strategy)
            rows = db.scalars(stmt).all()
            return [
                {
                    "trading_day": r.snapshot_time[:16],
                    "account": r.account,
                    "strategy": r.strategy,
                    "equity": r.equity,
                }
                for r in rows
            ]
        stmt = select(DailyPnl).order_by(DailyPnl.trading_day, DailyPnl.id)
        if account:
            stmt = stmt.where(DailyPnl.account == account)
        stmt = stmt.where(DailyPnl.strategy == strategy)
        rows = db.scalars(stmt).all()
        result, cum = [], 0.0
        for r in rows:
            cum += r.realized_pl
            result.append(
                {
                    "trading_day": r.trading_day,
                    "account": r.account,
                    "strategy": r.strategy,
                    "equity": round(cum, 2),
                }
            )
        return result

    # 账户净值 = CTP 动态权益 balance（本身已含持仓盈亏，不能再加 pnl）
    stmt = select(Account).order_by(Account.id)
    if account:
        stmt = stmt.where(Account.account == account)
    rows = db.scalars(stmt).all()
    return [
        {"trading_day": key, "account": r.account, "equity": r.balance}
        for key, r in _aggregate_account(rows, freq)
    ]


@router.get("/account/margin_series")
def margin_series(
    account: str | None = None,
    freq: str = "daily",
    db: Session = Depends(get_db),
):
    stmt = select(Account).order_by(Account.id)
    if account:
        stmt = stmt.where(Account.account == account)
    rows = db.scalars(stmt).all()
    return [
        {
            "trading_day": key,
            "account": r.account,
            "balance": r.balance,
            "margin": r.margin,
            "margin_pct": round(r.margin / r.balance * 100, 2) if r.balance else 0.0,
        }
        for key, r in _aggregate_account(rows, freq)
    ]


@router.get("/contract")
def contract(symbol: str, db: Session = Depends(get_db)):
    row = db.get(Contract, symbol)
    if row is None:
        return {
            "symbol": symbol,
            "product": _product_name(symbol),
            "exchange": "",
            "name": "",
            "size": 0,
            "pricetick": 0,
            "margin_rate": 0,
        }
    return {
        "symbol": row.symbol,
        "product": _product_name(row.symbol),
        "exchange": row.exchange,
        "name": row.name,
        "size": row.size,
        "pricetick": row.pricetick,
        # 库内是小数（0.06），前端按百分数展示
        "margin_rate": round((row.margin_rate or 0.0) * 100, 2),
    }


@router.get("/health")
def health():
    """自检：库路径、schema 版本、表数量（部署排查用）。"""
    return {
        "db_path": DB_PATH,
        "schema_version": schema_version(),
        "tables": len(inspect(engine).get_table_names()),
    }
