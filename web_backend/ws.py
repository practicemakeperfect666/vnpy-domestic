"""WebSocket broadcaster for the new realtime path.

Reads only realtime.db's five current-state tables. No monitor.db history
joins, no incremental id cursors: every 3 seconds the small tables are read
in full and mapped back to the field names the frontend already uses.
"""

import asyncio
import logging
import os

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from vnpy_domestic.monitor.realtime_models import (
    RtAccount,
    RtAccountPosition,
    RtPosition,
    RtStrategy,
    RtSystem,
)

from .db import RealtimeSessionLocal
from .realtime_view import (
    account_position_row,
    account_row,
    merge_entry_pnl,
    position_row,
    strategy_row,
    to_dict,
)

logger = logging.getLogger("web_backend.ws")

router = APIRouter()

# 与 main.py 保持一致：留空 = 不鉴权；设置后 WS 需带 ?token=
API_KEY = os.getenv("MONITOR_API_KEY", "").strip()

active: set = set()


def build_snapshot() -> dict:
    with RealtimeSessionLocal() as db:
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

    strategy_positions = [position_row(r) for r in positions if r.volume > 0]
    # 账户持仓补逐笔口径（策略批次汇总），与 REST 同一套逻辑，避免两端口径打架
    account_rows = merge_entry_pnl(
        [account_position_row(r) for r in account_positions if r.volume > 0],
        strategy_positions,
    )

    return {
        "type": "snapshot",
        "data": {
            "accounts": [account_row(r) for r in accounts],
            "positions": account_rows,
            "strategy_positions": strategy_positions,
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
            "system": to_dict(systems[0]) if systems else None,
        },
    }


async def broadcast_loop() -> None:
    while True:
        await asyncio.sleep(3)
        if not active:
            continue
        try:
            # 同步 SQLAlchemy 查询不能直接跑在事件循环里：realtime.db 一旦被写进程
            # 锁住，这里的 select 会把整个 asyncio loop（含所有 HTTP 请求）一起卡住。
            snapshot = await asyncio.to_thread(build_snapshot)
        except Exception:
            # 一次查询失败不能杀死整个推送循环（日志必须单独一行，别并进注释）
            logger.exception("build_snapshot failed; keeping the push loop alive")
            continue
        for ws in list(active):
            try:
                # 单个慢客户端不能拖住整轮广播：TCP 发送缓冲写满时 send_json
                # 会一直等，后面所有客户端都收不到。超时就踢掉它。
                await asyncio.wait_for(ws.send_json(snapshot), timeout=5.0)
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
