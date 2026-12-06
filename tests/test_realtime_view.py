"""账户持仓的「逐笔」口径合并（web_backend.realtime_view.merge_entry_pnl）。

CTP 只给账户总量和逐日盯市盈亏，逐笔（开仓价口径）只能从策略批次汇总。
这里锁定三条约束：
1. 账本手数与 CTP 手数一致才给逐笔；
2. 对不上（人工仓 / 历史缺失）返回 None，绝不拿部分仓充整仓；
3. 多空分开汇总（同合约锁仓时不能把空头的批次算到多头头上）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from web_backend.realtime_view import merge_entry_pnl


def _acct(vt_symbol="TL2703.CFFEX", direction="LONG", volume=36.0, price=118.21, pnl=-36000.0):
    return {
        "account": "simnow",
        "vt_symbol": vt_symbol,
        "direction": direction,
        "volume": volume,
        "price": price,
        "pnl": pnl,
    }


def _pos(strategy="DynamicDonchian_tl", vt_symbol="TL2703.CFFEX", direction="LONG",
         volume=36.0, avg_price=118.07, pnl_entry=14400.0, last_price=118.11):
    return {
        "account": "simnow",
        "strategy": strategy,
        "vt_symbol": vt_symbol,
        "direction": direction,
        "volume": volume,
        "avg_price": avg_price,
        "pnl_entry": pnl_entry,
        "last_price": last_price,
    }


def test_full_coverage_fills_entry_columns():
    rows = merge_entry_pnl([_acct()], [_pos()])

    row = rows[0]
    assert row["avg_entry"] == 118.07
    assert row["pnl_entry"] == 14400.0
    assert row["last_price"] == 118.11
    assert row["entry_covered"] == 36.0
    # 账户自己的 逐日 字段不动
    assert row["pnl"] == -36000.0
    assert row["price"] == 118.21


def test_two_strategies_on_same_symbol_are_weighted():
    rows = merge_entry_pnl(
        [_acct(volume=10.0)],
        [
            _pos(strategy="a", volume=6.0, avg_price=100.0, pnl_entry=60.0),
            _pos(strategy="b", volume=4.0, avg_price=110.0, pnl_entry=40.0),
        ],
    )
    row = rows[0]
    assert row["avg_entry"] == round((6 * 100.0 + 4 * 110.0) / 10.0, 3)
    assert row["pnl_entry"] == 100.0


def test_coverage_mismatch_returns_none():
    # 账户 36 手，账本只有 10 手（其余是人工仓）→ 逐笔不可信
    rows = merge_entry_pnl([_acct(volume=36.0)], [_pos(volume=10.0)])
    row = rows[0]
    assert row["avg_entry"] is None
    assert row["pnl_entry"] is None
    assert row["entry_covered"] == 10.0


def test_no_strategy_position_returns_none():
    rows = merge_entry_pnl([_acct()], [])
    row = rows[0]
    assert row["avg_entry"] is None
    assert row["pnl_entry"] is None
    assert row["entry_covered"] == 0.0


def test_long_and_short_are_aggregated_separately():
    rows = merge_entry_pnl(
        [_acct(direction="LONG", volume=5.0), _acct(direction="SHORT", volume=5.0)],
        [
            _pos(direction="LONG", volume=5.0, avg_price=100.0, pnl_entry=50.0),
            _pos(direction="SHORT", volume=5.0, avg_price=200.0, pnl_entry=-70.0),
        ],
    )
    long_row, short_row = rows
    assert long_row["avg_entry"] == 100.0 and long_row["pnl_entry"] == 50.0
    assert short_row["avg_entry"] == 200.0 and short_row["pnl_entry"] == -70.0
