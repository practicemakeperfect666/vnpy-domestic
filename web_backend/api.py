"""Read-only REST API for the monitor database.

All endpoints only query monitor.db; the backend never touches the
trading process or CTP. account/strategy query params filter rows;
omit them to return all accounts.
"""

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session

from vnpy_domestic.domain import calendar
from vnpy_domestic.monitor.market_models import Kline
from vnpy_domestic.monitor.models import (
    AccountHistory,
    AccountPositionHistory,
    Contract,
    DailyPnl,
    Log,
    Order,
    StrategyHistory,
    Trade,
    TradeRound,
)
from vnpy_domestic.monitor.realtime_models import (
    RtAccount,
    RtAccountPosition,
    RtPosition,
    RtStrategy,
    RtSystem,
)

from .db import (
    DB_PATH,
    engine,
    get_db,
    get_market_db,
    get_realtime_db,
    realtime_schema_version,
    schema_version,
)
from .realtime_view import (
    account_position_row,
    account_row,
    merge_entry_pnl,
    position_row,
    strategy_row,
)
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
def account_latest(
    account: str | None = None, db: Session = Depends(get_realtime_db)
):
    stmt = select(RtAccount).order_by(RtAccount.account)
    if account:
        stmt = stmt.where(RtAccount.account == account)
    return [account_row(r) for r in db.scalars(stmt).all()]


@router.get("/positions")
def positions(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = (
        select(RtPosition)
        .where(RtPosition.volume > 0)
        .order_by(RtPosition.account, RtPosition.strategy, RtPosition.vt_symbol)
    )
    if account:
        stmt = stmt.where(RtPosition.account == account)
    if strategy:
        stmt = stmt.where(RtPosition.strategy == strategy)
    return [position_row(r) for r in db.scalars(stmt).all()]


@router.get("/account-positions")
def account_positions(
    account: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = (
        select(RtAccountPosition)
        .where(RtAccountPosition.volume > 0)
        .order_by(RtAccountPosition.account, RtAccountPosition.vt_symbol)
    )
    if account:
        stmt = stmt.where(RtAccountPosition.account == account)
    return [account_position_row(r) for r in db.scalars(stmt).all()]


@router.get("/account-intraday-pnl")
def account_intraday_pnl(
    account: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtAccount).order_by(RtAccount.account)
    if account:
        stmt = stmt.where(RtAccount.account == account)
    return [
        {
            "account": r.account,
            "trading_day": r.trading_day,
            "realized_pl": r.close_profit,
            "floating_pl": r.position_profit,
            "balance": r.balance,
            "snapshot_time": r.update_time,
        }
        for r in db.scalars(stmt).all()
    ]


@router.get("/account-history")
def account_history(
    account: str | None = None,
    days: int = 90,
    db: Session = Depends(get_db),
):
    """CTP 账户资金历史（15 分钟 + 进程退出时留档）。"""
    days = max(1, min(days, 3650))
    since = (
        datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=days)
    ).strftime("%Y-%m-%d %H:%M:%S")
    stmt = (
        select(AccountHistory)
        .where(AccountHistory.snapshot_time >= since)
        .order_by(AccountHistory.id)
    )
    if account:
        stmt = stmt.where(AccountHistory.account == account)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/account-position-history")
def account_position_history(
    account: str | None = None,
    symbol: str | None = None,
    days: int = 30,
    db: Session = Depends(get_db),
):
    """CTP 账户持仓历史（15 分钟 + 进程退出时留档，含今/昨仓）。"""
    days = max(1, min(days, 3650))
    since = (
        datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=days)
    ).strftime("%Y-%m-%d %H:%M:%S")
    stmt = (
        select(AccountPositionHistory)
        .where(AccountPositionHistory.snapshot_time >= since)
        .order_by(AccountPositionHistory.id)
    )
    if account:
        stmt = stmt.where(AccountPositionHistory.account == account)
    if symbol:
        stmt = stmt.where(AccountPositionHistory.vt_symbol == symbol)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/account/daily_pnl")
def account_daily_pnl(
    account: str | None = None,
    days: int = 365,
    db: Session = Depends(get_db),
):
    """CTP 账户日频盈亏：只汇总 CTP 原始字段。

    `pnl_day = close_profit + position_profit - commission`；不再用
    equity 差/引擎已实现做二次推导。CTP 没给字段时返回 0，不造假。
    """
    days = max(1, min(days, 3650))
    since = (
        datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=days)
    ).strftime("%Y-%m-%d %H:%M:%S")
    stmt = (
        select(AccountHistory)
        .where(AccountHistory.snapshot_time >= since)
        .order_by(AccountHistory.account, AccountHistory.trading_day, AccountHistory.id)
    )
    if account:
        stmt = stmt.where(AccountHistory.account == account)
    rows = db.scalars(stmt).all()

    # 每个 (account, trading_day) 只取最后一条
    per_day: dict[tuple[str, str], AccountHistory] = {}
    for r in rows:
        per_day[(r.account, r.trading_day)] = r

    result = []
    for (acct, day), r in sorted(per_day.items()):
        position_profit = round(float(r.position_profit or 0.0), 2)
        close_profit = round(float(r.close_profit or 0.0), 2)
        commission = round(float(r.commission or 0.0), 2)
        result.append(
            {
                "account": acct,
                "trading_day": day,
                "position_profit": position_profit,
                "close_profit": close_profit,
                "commission": commission,
                "pnl_day": round(close_profit + position_profit - commission, 2),
                "pnl_basis": "ctp",
                "balance": round(r.balance, 2),
                "snapshot_time": r.snapshot_time,
            }
        )
    return result


@router.get("/realtime/snapshot")
def realtime_snapshot(db: Session = Depends(get_realtime_db)):
    """实时库快照（与 WS 同结构，给新旧库切换期做对比）。

    只读 realtime.db，不查 monitor.db，不 join 历史表。
    """
    accounts = db.scalars(select(RtAccount).order_by(RtAccount.account)).all()
    account_positions = db.scalars(
        select(RtAccountPosition).order_by(
            RtAccountPosition.account, RtAccountPosition.vt_symbol
        )
    ).all()
    positions = db.scalars(
        select(RtPosition).order_by(
            RtPosition.account, RtPosition.strategy, RtPosition.vt_symbol
        )
    ).all()
    strategies = db.scalars(
        select(RtStrategy).order_by(RtStrategy.account, RtStrategy.strategy)
    ).all()
    systems = db.scalars(select(RtSystem).order_by(RtSystem.account)).all()
    return {
        "schema_version": realtime_schema_version(),
        # 与 ws.build_snapshot 用同一套映射（pnl / snapshot_time / symbol 等别名），
        # 否则前端拿 REST 轮询和拿 WS 推送会看到两套字段名。
        "accounts": [account_row(r) for r in accounts],
        "positions": [
            account_position_row(r) for r in account_positions if r.volume > 0
        ],
        "strategy_positions": [position_row(r) for r in positions if r.volume > 0],
        "strategies": [strategy_row(r) for r in strategies],
        "intraday_pnl": [
            {
                "account": r.account,
                "trading_day": r.trading_day,
                "realized_pl": r.close_profit,
                "floating_pl": r.position_profit,
                "balance": r.balance,
                "snapshot_time": r.update_time,
            }
            for r in accounts
        ],
        "system": _to_dict(systems[0]) if systems else None,
        "systems": [_to_dict(r) for r in systems],
    }


@router.get("/realtime/accounts")
def realtime_accounts(
    account: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtAccount).order_by(RtAccount.account)
    if account:
        stmt = stmt.where(RtAccount.account == account)
    return [account_row(r) for r in db.scalars(stmt).all()]


@router.get("/realtime/account-positions")
def realtime_account_positions(
    account: str | None = None,
    include_flat: bool = False,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtAccountPosition).order_by(
        RtAccountPosition.account, RtAccountPosition.vt_symbol
    )
    if account:
        stmt = stmt.where(RtAccountPosition.account == account)
    rows = db.scalars(stmt).all()
    out = [account_position_row(r) for r in rows if include_flat or r.volume > 0]

    # 账户持仓补「逐笔」口径：CTP 只给账户总量，逐笔要按策略批次汇总
    pos_stmt = select(RtPosition)
    if account:
        pos_stmt = pos_stmt.where(RtPosition.account == account)
    strategy_rows = [
        position_row(r) for r in db.scalars(pos_stmt).all() if r.volume > 0
    ]
    return merge_entry_pnl(out, strategy_rows)


@router.get("/realtime/positions")
def realtime_positions(
    account: str | None = None,
    strategy: str | None = None,
    include_flat: bool = False,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtPosition).order_by(
        RtPosition.account, RtPosition.strategy, RtPosition.vt_symbol
    )
    if account:
        stmt = stmt.where(RtPosition.account == account)
    if strategy:
        stmt = stmt.where(RtPosition.strategy == strategy)
    rows = db.scalars(stmt).all()
    return [position_row(r) for r in rows if include_flat or r.volume > 0]


@router.get("/realtime/strategies")
def realtime_strategies(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtStrategy).order_by(RtStrategy.account, RtStrategy.strategy)
    if account:
        stmt = stmt.where(RtStrategy.account == account)
    if strategy:
        stmt = stmt.where(RtStrategy.strategy == strategy)
    return [strategy_row(r) for r in db.scalars(stmt).all()]


@router.get("/realtime/system")
def realtime_system(
    account: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtSystem).order_by(RtSystem.account)
    if account:
        stmt = stmt.where(RtSystem.account == account)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/realtime/strategy-classes")
def realtime_strategy_classes(
    account: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    """按 class_name 聚合实例实时盈亏（不合并实盘/模拟盘）。"""
    stmt = select(
        RtStrategy.account,
        RtStrategy.class_name,
        func.count(RtStrategy.strategy).label("instances"),
        func.sum(RtStrategy.floating_entry).label("floating_entry"),
        func.sum(RtStrategy.floating_mtm).label("floating_mtm"),
        func.sum(RtStrategy.realized_today_mtm).label("realized_today"),
        func.sum(RtStrategy.pnl_today).label("pnl_today"),
        func.sum(RtStrategy.realized_total_entry).label("realized_total"),
        func.sum(RtStrategy.pnl_total_entry).label("pnl_total"),
    ).group_by(RtStrategy.account, RtStrategy.class_name)
    if account:
        stmt = stmt.where(RtStrategy.account == account)
    return [
        {
            "account": r.account,
            "class_name": r.class_name,
            "instances": r.instances,
            "floating_entry": round(float(r.floating_entry or 0.0), 2),
            "floating_mtm": round(float(r.floating_mtm or 0.0), 2),
            "realized_today": round(float(r.realized_today or 0.0), 2),
            "pnl_today": round(float(r.pnl_today or 0.0), 2),
            "realized_total": round(float(r.realized_total or 0.0), 2),
            "pnl_total": round(float(r.pnl_total or 0.0), 2),
        }
        for r in db.execute(stmt).all()
    ]


@router.get("/strategies")
def strategies(
    account: str | None = None,
    strategy: str | None = None,
    db: Session = Depends(get_realtime_db),
):
    stmt = select(RtStrategy).order_by(RtStrategy.account, RtStrategy.strategy)
    if account:
        stmt = stmt.where(RtStrategy.account == account)
    if strategy:
        stmt = stmt.where(RtStrategy.strategy == strategy)
    result = []
    for r in db.scalars(stmt).all():
        d = strategy_row(r)
        d["name"] = _product_name(r.vt_symbol)
        # 旧前端仍看“已平仓(逐笔) + 逐笔浮盈”的累计
        d["pnl"] = round(
            float(d.get("realized_total_entry") or 0.0)
            + float(d.get("floating_entry") or 0.0),
            2,
        )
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
        .group_by(Order.account, Order.vt_orderid)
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
        select(func.max(Order.id).label("max_id"))
        .group_by(Order.account, Order.vt_orderid)
        .subquery()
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
        select(func.max(Order.id).label("max_id"))
        .group_by(Order.account, Order.vt_orderid)
        .subquery()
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


@router.get("/trades/slippage")
def trades_slippage(
    account: str | None = None, days: int = 30, db: Session = Depends(get_db)
):
    """按策略聚合滑点（单位：**跳**，按手数加权）。

    slip_ticks = (成交价 − 发单瞬间对手价) / pricetick × 方向，正数=不利。
    NULL 表示当时没抓到盘口（集合竞价/涨跌停/历史数据），不计入均值。
    """
    since = (
        datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=days)
    ).strftime("%Y-%m-%d")
    sql = (
        "SELECT strategy, COUNT(1) AS fills,"
        " SUM(CASE WHEN slip_ticks IS NULL THEN 1 ELSE 0 END) AS no_ref,"
        " SUM(CASE WHEN slip_ticks IS NOT NULL THEN volume ELSE 0 END) AS vol_ok,"
        " SUM(slip_ticks * volume) AS ticks_vol"
        " FROM trades WHERE substr(trade_time, 1, 10) >= :since"
    )
    params: dict = {"since": since}
    if account:
        sql += " AND account = :account"
        params["account"] = account
    sql += " GROUP BY strategy ORDER BY strategy"

    out = []
    for row in db.execute(text(sql), params).all():
        vol = row[3] or 0.0
        ticks = row[4] or 0.0
        out.append(
            {
                "strategy": row[0],
                "fills": row[1],
                "no_ref": row[2],
                "avg_ticks": round(ticks / vol, 2) if vol else None,
                "tick_lots": round(ticks, 2),
            }
        )
    return out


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
    """按交易日返回每日已实现盈亏。

    一个交易日 = 前一晚夜盘 + 当日日盘；`pnl` 是 `realized_pl` 的别名，
    供前端逐日柱状图统一取数。
    """
    stmt = select(DailyPnl).order_by(DailyPnl.trading_day)
    if account:
        stmt = stmt.where(DailyPnl.account == account)
    if strategy:
        stmt = stmt.where(DailyPnl.strategy == strategy)

    result = []
    for r in db.scalars(stmt).all():
        d = _to_dict(r)
        # 前端 PnlChart 统一用 pnl 字段；daily_pnl 的 realized_pl 就是该交易日
        # 已实现盈亏（夜盘 + 日盘），保留原字段并额外给一个别名。
        d["pnl"] = round(float(r.realized_pl or 0.0), 2)
        result.append(d)
    return result


@router.get("/logs")
def logs(
    account: str | None = None, limit: int = 200, db: Session = Depends(get_db)
):
    stmt = select(Log).order_by(Log.id.desc()).limit(limit)
    if account:
        stmt = stmt.where(Log.account == account)
    return [_to_dict(r) for r in db.scalars(stmt).all()]


@router.get("/system/latest")
def system_latest(
    account: str | None = None, db: Session = Depends(get_realtime_db)
):
    stmt = select(RtSystem).order_by(RtSystem.account)
    if account:
        stmt = stmt.where(RtSystem.account == account)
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
    db: Session = Depends(get_market_db),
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
    """Bucket AccountHistory snapshots by (account, day/15min), keep the last of each.

    Keying by account matters: without it, two accounts' snapshots in the same
    bucket collapse into one row and the equity / margin charts silently drop
    whichever account was written first.
    """
    seen: dict = {}
    for r in rows:
        if freq == "daily":
            # AccountHistory 已带交易日（夜盘归下一交易日）
            bucket = getattr(r, "trading_day", "") or r.snapshot_time[:10]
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

    # 账户权益（收益率分母）：CTP 历史最新一条
    maxid = (
        select(func.max(AccountHistory.id).label("mid"))
        .group_by(AccountHistory.account)
        .subquery()
    )
    balances: dict = {}
    for b in db.scalars(
        select(AccountHistory).join(maxid, AccountHistory.id == maxid.c.mid)
    ).all():
        balances[b.account] = b.balance

    def sub(rs, balance: float = 0.0):
        if not rs:
            return {
                "rounds": 0,
                "win_rate": 0,
                "pnl": 0,
                "profit_factor": None,
                "payoff_ratio": None,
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
        # 分母为 0（一笔亏损单都没有）时比率是无穷大，绝不能退回成金额：
        # 之前返回 gross_win（元），前端会把 12345 当成“盈亏比 12345”。给 None。
        profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else None
        payoff_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else None
        return {
            "rounds": len(rs),
            "win_rate": round(len(wins) / len(rs), 4),
            "pnl": total_pnl,
            "profit_factor": profit_factor,
            "payoff_ratio": payoff_ratio,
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
            stmt = select(StrategyHistory).order_by(StrategyHistory.id)
            if account:
                stmt = stmt.where(StrategyHistory.account == account)
            stmt = stmt.where(StrategyHistory.strategy == strategy)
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
        # 累计必须**按账户分开**：实盘和模拟盘可能跑同一个策略名，共用一个 cum
        # 会把两个账户的盈亏加在一起，而每行又只标一个 account。
        result, cum_by_account = [], {}
        for r in rows:
            cum = cum_by_account.get(r.account, 0.0) + r.realized_pl
            cum_by_account[r.account] = cum
            result.append(
                {
                    "trading_day": r.trading_day,
                    "account": r.account,
                    "strategy": r.strategy,
                    "equity": round(cum, 2),
                }
            )
        return result

    # 账户净值 = CTP 历史快照 balance（不再用 3 秒 accounts）
    stmt = select(AccountHistory).order_by(AccountHistory.id)
    if account:
        stmt = stmt.where(AccountHistory.account == account)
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
    stmt = select(AccountHistory).order_by(AccountHistory.id)
    if account:
        stmt = stmt.where(AccountHistory.account == account)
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
