"""WebSocket broadcaster: push snapshots to all connected clients every 3 seconds.

Reads monitor.db on a 3s cadence; skips querying when no client is
connected. Incremental pull: keeps the latest per-key state in memory and
each tick fetches only new rows (id > cursor) instead of a full table scan.
trade_rounds realized P&L is small, so it is still re-aggregated each tick.

Note: incremental pull cannot observe row deletions. If a retention/cleanup
job ever prunes old snapshot rows, this in-memory state must be reset.
"""

import asyncio
import logging
import os

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select

from vnpy_domestic.monitor.models import (
    Account,
    AccountIntradayPnl,
    AccountPosition,
    ApiStrategyLatest,
    Position,
    SystemMetric,
    TradeRound,
)

from .db import SessionLocal

logger = logging.getLogger("web_backend.ws")

router = APIRouter()

# 与 main.py 保持一致：留空 = 不鉴权；设置后 WS 需带 ?token=
API_KEY = os.getenv("MONITOR_API_KEY", "").strip()

active: set = set()

# ── in-memory latest state + per-table id cursors (None = not initialized) ──
_state = {
    "accounts": {},      # account -> dict
    "strategies": {},    # (account, strategy) -> dict
}
_cursor = {"accounts": None}


def _to_dict(obj) -> dict:
    return {
        c.name: getattr(obj, c.name) for c in obj.__table__.columns if c.name != "id"
    }


def _sync(model, key_cols, bucket, keyfn) -> None:
    """Pull new rows for one table and merge the latest per key into state."""
    cursor = _cursor[bucket]
    with SessionLocal() as db:
        if cursor is None:
            # first run: load only the latest row per key
            maxid = select(func.max(model.id)).group_by(
                *[getattr(model, c) for c in key_cols]
            )
            rows = db.scalars(select(model).where(model.id.in_(maxid))).all()
        else:
            rows = db.scalars(
                select(model).where(model.id > cursor).order_by(model.id.asc())
            ).all()
    if not rows:
        return
    _cursor[bucket] = max(r.id for r in rows)
    for r in rows:
        _state[bucket][keyfn(r)] = _to_dict(r)


def build_snapshot() -> dict:
    _sync(Account, ["account"], "accounts", lambda r: r.account)
    # 策略最新状态：物化表每个策略只有一行，直接全量读（总是最新，无需 id 游标）
    with SessionLocal() as db:
        _state["strategies"] = {
            (r.account, r.strategy): _to_dict(r)
            for r in db.scalars(select(ApiStrategyLatest)).all()
        }

    with SessionLocal() as db:
        # 账户持仓 = 每账户最新一次快照的完整集合（当前 CTP 持仓，非累积）
        latest_time = (
            select(
                AccountPosition.account,
                func.max(AccountPosition.snapshot_time).label("t"),
            )
            .group_by(AccountPosition.account)
            .subquery()
        )
        pos_rows = db.scalars(
            select(AccountPosition).join(
                latest_time,
                (AccountPosition.account == latest_time.c.account)
                & (AccountPosition.snapshot_time == latest_time.c.t),
            )
        ).all()
        positions = [_to_dict(r) for r in pos_rows if r.volume > 0]

        # 策略持仓：最新一条，3 秒随引擎更新（pnl/pnl_mtm 原地改，不新增行）
        sp_max = select(func.max(Position.id)).group_by(
            Position.account, Position.strategy, Position.vt_symbol
        )
        sp_rows = db.scalars(select(Position).where(Position.id.in_(sp_max))).all()
        strategy_positions = [_to_dict(r) for r in sp_rows if r.volume > 0]

        realized_rows = db.execute(
            select(
                TradeRound.account, TradeRound.strategy, func.sum(TradeRound.pnl)
            ).group_by(TradeRound.account, TradeRound.strategy)
        ).all()
        sys_row = db.scalar(
            select(SystemMetric).order_by(SystemMetric.id.desc()).limit(1)
        )
        # Account intraday P&L = latest snapshot per account
        intraday_maxid = (
            select(
                AccountIntradayPnl.account,
                func.max(AccountIntradayPnl.id).label("max_id"),
            )
            .group_by(AccountIntradayPnl.account)
            .subquery()
        )
        intraday_rows = db.scalars(
            select(AccountIntradayPnl).join(
                intraday_maxid,
                AccountIntradayPnl.id == intraday_maxid.c.max_id,
            )
        ).all()
    realized = {(a, s): (p or 0.0) for a, s, p in realized_rows}
    intraday_pnl = [_to_dict(r) for r in intraday_rows]
    # 账户当日已实现 = 引擎逐日盯市值（与飞书日报同口径）
    account_realized = {r.account: (r.realized_pl or 0.0) for r in intraday_rows}

    def with_pnl(d):
        floating = d.get("pnl", 0.0) or 0.0
        pnl_mtm = d.get("pnl_mtm", 0.0) or 0.0
        realized_pnl = realized.get((d["account"], d.get("strategy", "")), 0.0)
        d = dict(d)
        d["pnl_entry"] = round(floating, 2)
        d["pnl_mtm"] = round(pnl_mtm, 2)
        d["realized_pnl"] = round(realized_pnl, 2)
        d["pnl"] = round(realized_pnl + floating, 2)
        return d

    def with_account_realized(d):
        d = dict(d)
        d["realized_pl"] = round(account_realized.get(d["account"], 0.0), 2)
        return d

    return {
        "type": "snapshot",
        "data": {
            "accounts": [with_account_realized(d) for d in _state["accounts"].values()],
            "positions": positions,
            "strategy_positions": strategy_positions,
            "strategies": [with_pnl(d) for d in _state["strategies"].values()],
            "intraday_pnl": intraday_pnl,
            "system": _to_dict(sys_row) if sys_row else None,
        },
    }


async def broadcast_loop() -> None:
    while True:
        await asyncio.sleep(3)
        if not active:
            continue
        try:
            snapshot = build_snapshot()
        except Exception:
            # 一次查询失败不能杀死整个推送循环：否则页面连着、数据永远不动。
            logger.exception("build_snapshot failed; keeping the push loop alive")
            continue
        for ws in list(active):
            try:
                await ws.send_json(snapshot)
            except Exception:
                active.discard(ws)


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if API_KEY and ws.query_params.get("token") != API_KEY:
        await ws.close(code=1008)  # policy violation
        return
    await ws.accept()
    active.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        active.discard(ws)
