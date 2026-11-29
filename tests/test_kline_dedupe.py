"""klines 自然键去重：同一根 1m bar 重复写只保留一条。

这个场景真实存在：
- 同一合约跑多个策略时，每个策略的 BarGenerator 各合成一份同一分钟的 bar；
- 盘中重启后，新进程重新合成的那一分钟也可能与旧进程写入的重叠。

重复行会让 /api/klines 返回重复时间戳（前端 lightweight-charts 直接报错），
n 分钟聚合的 volume 也会翻倍，所以写侧必须是 UPSERT。

数据库建在测试目录下的临时子目录里（跑完即删），不用 pytest 的 tmp_path：
某些受限环境（只读/沙箱）拿不到系统临时目录的写权限。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vnpy_domestic.monitor.market import MarketWriter
from vnpy_domestic.monitor.market_models import Kline

DT = "2026-11-24 14:01:00+08:00"
WORK_DIR = Path(__file__).with_name("_kline_test_data")


@pytest.fixture()
def db_path():
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir()
    try:
        yield WORK_DIR / "market.db"
    finally:
        shutil.rmtree(WORK_DIR, ignore_errors=True)


def make_kline(*, close: float = 3000.5, volume: float = 10.0) -> Kline:
    return Kline(
        symbol="m2701.DCE",
        exchange="DCE",
        account="simnow",
        interval="1m",
        datetime=DT,
        open=3000.0,
        high=3001.0,
        low=2999.0,
        close=close,
        volume=volume,
    )


def _rows(path: Path) -> list[tuple]:
    con = sqlite3.connect(path)
    try:
        return con.execute(
            "SELECT symbol, account, interval, datetime, close, volume FROM klines"
        ).fetchall()
    finally:
        con.close()


def test_duplicate_kline_is_upserted(db_path):
    writer = MarketWriter(str(db_path))
    try:
        writer.write_kline(make_kline(volume=10.0))
        # 同一分钟再写一次（第二个策略 / 重启后重合成），值以最新为准
        writer.write_kline(make_kline(close=3050.0, volume=99.0))
    finally:
        writer.close()

    assert _rows(db_path) == [("m2701.DCE", "simnow", "1m", DT, 3050.0, 99.0)]


def test_different_minutes_are_both_kept(db_path):
    writer = MarketWriter(str(db_path))
    try:
        writer.write_kline(make_kline())
        other = make_kline()
        other.datetime = "2026-11-24 14:02:00+08:00"
        writer.write_kline(other)
    finally:
        writer.close()

    assert len(_rows(db_path)) == 2


def test_unique_index_exists(db_path):
    MarketWriter(str(db_path)).close()

    con = sqlite3.connect(db_path)
    try:
        indexes = [row[1] for row in con.execute("PRAGMA index_list('klines')")]
    finally:
        con.close()
    assert "ux_klines_natural_key" in indexes
