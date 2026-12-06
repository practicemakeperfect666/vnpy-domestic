"""Map realtime.db ORM rows to the field names the frontend already consumes."""

from vnpy_domestic.monitor.realtime_models import (
    RtAccount,
    RtAccountPosition,
    RtPosition,
    RtStrategy,
)


def to_dict(obj) -> dict:
    return {
        c.name: getattr(obj, c.name) for c in obj.__table__.columns if c.name != "id"
    }


def account_row(r: RtAccount) -> dict:
    d = to_dict(r)
    d["pnl"] = d.get("position_profit", 0.0)
    d["realized_pl"] = d.get("close_profit", 0.0)
    d["snapshot_time"] = d.get("update_time", "")
    return d


def account_position_row(r: RtAccountPosition) -> dict:
    d = to_dict(r)
    d["price"] = d.get("avg_price", 0.0)
    d["snapshot_time"] = d.get("update_time", "")
    return d


def position_row(r: RtPosition) -> dict:
    d = to_dict(r)
    d["pnl"] = d.get("pnl_entry", 0.0)
    d["snapshot_time"] = d.get("update_time", "")
    return d


def merge_entry_pnl(account_rows: list[dict],
                    strategy_positions: list[dict]) -> list[dict]:
    """给账户持仓补上「逐笔」口径：开仓均价 / 逐笔浮盈 / 最新价。

    CTP 只给账户总量（`price`=持仓成本、`pnl`=逐日盯市），逐笔必须按策略批次算：
    把 rt_position 按 (account, vt_symbol, direction) 汇总。

    账本手数和 CTP 手数对不上时（人工仓 / 历史缺失 / 别的来源）把逐笔置 None，
    前端显示 "—" —— 绝不拿部分仓冒充整仓，否则数字看起来比实际更赚/更亏。
    """
    agg: dict[tuple, dict] = {}
    for r in strategy_positions:
        vol = float(r.get("volume") or 0.0)
        if vol <= 0:
            continue
        key = (r.get("account"), r.get("vt_symbol"), r.get("direction"))
        item = agg.setdefault(
            key, {"volume": 0.0, "notional": 0.0, "pnl": 0.0, "last": 0.0}
        )
        item["volume"] += vol
        item["notional"] += vol * float(r.get("avg_price") or 0.0)
        item["pnl"] += float(r.get("pnl_entry") or 0.0)
        last = float(r.get("last_price") or 0.0)
        if last:
            item["last"] = last

    for row in account_rows:
        key = (row.get("account"), row.get("vt_symbol"), row.get("direction"))
        item = agg.get(key)
        volume = float(row.get("volume") or 0.0)
        row["avg_entry"] = None
        row["pnl_entry"] = None
        row["entry_covered"] = round(item["volume"], 2) if item else 0.0
        if not item:
            continue
        row["last_price"] = round(item["last"], 3) if item["last"] else None
        if item["volume"] > 0 and abs(item["volume"] - volume) <= 1e-6:
            row["avg_entry"] = round(item["notional"] / item["volume"], 3)
            row["pnl_entry"] = round(item["pnl"], 2)
    return account_rows


def strategy_row(r: RtStrategy) -> dict:
    d = to_dict(r)
    d["symbol"] = d.get("vt_symbol", "")
    d["pnl_entry"] = d.get("floating_entry", 0.0)
    d["pnl_mtm"] = d.get("floating_mtm", 0.0)
    d["realized_pnl"] = d.get("realized_total_entry", 0.0)
    # 兼容旧前端：pnl = 已平仓(逐笔累计) + 逐笔浮盈
    d["pnl"] = round(float(d["realized_pnl"]) + float(d["pnl_entry"]), 2)
    return d
