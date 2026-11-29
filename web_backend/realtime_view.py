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


def strategy_row(r: RtStrategy) -> dict:
    d = to_dict(r)
    d["symbol"] = d.get("vt_symbol", "")
    d["pnl_entry"] = d.get("floating_entry", 0.0)
    d["pnl_mtm"] = d.get("floating_mtm", 0.0)
    d["realized_pnl"] = d.get("realized_total_entry", 0.0)
    # 兼容旧前端：pnl = 已平仓(逐笔累计) + 逐笔浮盈
    d["pnl"] = round(float(d["realized_pnl"]) + float(d["pnl_entry"]), 2)
    return d
