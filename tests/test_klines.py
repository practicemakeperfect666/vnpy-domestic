"""K 线聚合的单元测试（纯函数，不碰数据库）。

    python -m pytest tests/test_klines.py -q

约定：1 分钟 K 的 datetime 是分钟起点；聚合后的 datetime 是**桶的结束时刻**，
落在 00/15/30/45 网格上。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest

from web_backend.klines import INTERVAL_MINUTES, aggregate, bucket_start, parse_dt


@dataclass
class Bar:
    symbol: str
    exchange: str
    account: str
    datetime: str
    open: float
    high: float
    low: float
    close: float
    volume: float


def make_bars(start: str, minutes: int, *, symbol="m2701.DCE", account="simnow"):
    """从 start 起连续造 minutes 根 1 分钟 K（含 start 那一分钟）。"""
    t0 = datetime.fromisoformat(start)
    return [
        Bar(
            symbol=symbol,
            exchange="DCE",
            account=account,
            datetime=(t0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S+08:00"),
            open=3000 + i,
            high=3001 + i,
            low=2999 + i,
            close=3000.5 + i,
            volume=10.0,
        )
        for i in range(minutes)
    ]


def test_parse_and_bucket():
    assert parse_dt("2026-10-13 09:16:00+08:00") == datetime(2026, 10, 13, 9, 16)
    assert bucket_start(datetime(2026, 10, 13, 9, 16), 15) == datetime(2026, 10, 13, 9, 15)
    assert bucket_start(datetime(2026, 10, 13, 10, 0), 15) == datetime(2026, 10, 13, 10, 0)


def test_aligned_to_clock_not_to_count():
    """10:00–10:29 合成 15 分钟：正好 2 根，时间戳落在 10:15 / 10:30。"""
    bars = make_bars("2026-10-13 10:00:00", 30)
    out = aggregate(bars, "15m")

    assert len(out) == 2
    assert out[0]["datetime"] == "2026-10-13 10:15:00+08:00"
    assert out[1]["datetime"] == "2026-10-13 10:30:00+08:00"
    # OHLC 取对了
    assert out[0]["open"] == bars[0].open
    assert out[0]["close"] == bars[14].close
    assert out[0]["high"] == max(b.high for b in bars[:15])
    assert out[0]["low"] == min(b.low for b in bars[:15])
    assert out[0]["volume"] == sum(b.volume for b in bars[:15])


def test_bars_are_15_minutes_apart():
    """同一时段内，相邻两根 15 分钟 K 的时间差必须正好 15 分钟。"""
    bars = make_bars("2026-10-13 09:00:00", 120)   # 09:00–10:59，正好 8 个桶
    out = aggregate(bars, "15m")

    assert len(out) == 8
    ts = [parse_dt(b["datetime"]) for b in out]
    gaps = {(b - a).total_seconds() / 60 for a, b in zip(ts, ts[1:])}
    assert gaps == {15.0}, gaps


def test_starts_mid_bucket_still_aligns():
    """09:16 开始的数据要落在 09:15 桶里，时间戳仍是网格上的 09:30。"""
    bars = make_bars("2026-10-13 09:16:00", 29)   # 09:16–09:44
    out = aggregate(bars, "15m")

    assert len(out) == 2
    assert out[0]["datetime"] == "2026-10-13 09:30:00+08:00"
    assert out[1]["datetime"] == "2026-10-13 09:45:00+08:00"


def test_small_hole_does_not_split_bar():
    """盘内缺几分钟（实测有 8/9 分钟的漏 bar）不能把一根 15 分钟 K 切碎。"""
    bars = make_bars("2026-10-13 09:00:00", 5) + make_bars("2026-10-13 09:14:00", 1)
    out = aggregate(bars, "15m")

    assert len(out) == 1
    assert out[0]["datetime"] == "2026-10-13 09:15:00+08:00"
    assert out[0]["volume"] == 60.0


def test_closing_tick_merged_into_last_bar():
    """10:15 的收盘 tick（时段最后一根、正好落在桶边界）并进 10:00 那根。"""
    bars = make_bars("2026-10-13 10:00:00", 16)   # 10:00–10:15
    out = aggregate(bars, "15m")

    assert len(out) == 1
    assert out[0]["datetime"] == "2026-10-13 10:15:00+08:00"
    assert out[0]["volume"] == 160.0


def test_section_break_splits():
    """10:15–10:30 的小节休息必须切开。"""
    bars = make_bars("2026-10-13 10:00:00", 15) + make_bars("2026-10-13 10:30:00", 15)
    out = aggregate(bars, "15m")

    assert len(out) == 2
    assert out[0]["datetime"] == "2026-10-13 10:15:00+08:00"
    assert out[1]["datetime"] == "2026-10-13 10:45:00+08:00"


def test_lunch_break_does_not_merge():
    """上午 11:16–11:29 + 下午 13:31–13:44 必须拆成两根，不能拼成一根跨午休的。"""
    bars = make_bars("2026-10-13 11:16:00", 14) + make_bars("2026-10-13 13:31:00", 14)
    out = aggregate(bars, "15m")

    assert len(out) == 2
    assert out[0]["datetime"] == "2026-10-13 11:30:00+08:00"
    assert out[1]["datetime"] == "2026-10-13 13:45:00+08:00"


def test_overnight_does_not_merge():
    """夜盘 22:00–22:59 与次日 09:00–09:14 不能合成一根。"""
    bars = make_bars("2026-10-13 22:00:00", 14) + make_bars("2026-10-14 09:00:00", 15)
    out = aggregate(bars, "60m")

    assert len(out) == 2
    assert out[0]["datetime"] == "2026-10-13 23:00:00+08:00"
    assert out[1]["datetime"] == "2026-10-14 10:00:00+08:00"


def test_60m_session_relative_after_break():
    """60 分钟跨小节时以段首为原点：10:30–11:30 不能和 10:00–10:15 撞时间戳。"""
    bars = (
        make_bars("2026-10-13 09:00:00", 60)      # 09:00–09:59
        + make_bars("2026-10-13 10:00:00", 16)    # 10:00–10:15（含收盘 tick）
        + make_bars("2026-10-13 10:30:00", 61)    # 10:30–11:30（含收盘 tick）
    )
    out = aggregate(bars, "60m")

    labels = [b["datetime"] for b in out]
    assert labels == [
        "2026-10-13 10:00:00+08:00",
        "2026-10-13 11:00:00+08:00",
        "2026-10-13 11:30:00+08:00",
    ]
    assert len(set(labels)) == len(labels)        # 不能有重复时间戳


def test_60m_buckets():
    """09:00–10:59 的 120 根，合成 60 分钟应为 10:00 与 11:00 两个桶。"""
    bars = make_bars("2026-10-13 09:00:00", 120)
    out = aggregate(bars, "60m")

    assert len(out) == 2
    assert out[0]["datetime"] == "2026-10-13 10:00:00+08:00"
    assert out[1]["datetime"] == "2026-10-13 11:00:00+08:00"


def test_interval_table():
    assert INTERVAL_MINUTES["1m"] == 1
    assert aggregate(make_bars("2026-10-13 09:00:00", 10), "1m") == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
