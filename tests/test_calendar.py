"""交易日历：节假日归属、上一个交易日、是否交易日（可选的 .vntrader/trading_days.csv）。

没有日历文件时一切退回"只跳周末"的旧行为 —— 这个兜底也要测，否则日历一坏
就可能把真实交易日判成休市。

工作目录建在测试目录下的临时子目录里（跑完即删），不用 pytest 的 tmp_path：
某些受限环境（只读/沙箱）拿不到系统临时目录的写权限（同 test_kline_dedupe）。
"""

from __future__ import annotations

import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest

from vnpy_domestic.domain import calendar as cal

WORK_DIR = Path(__file__).with_name("_calendar_test_data")


@pytest.fixture()
def work_dir():
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir()
    try:
        yield WORK_DIR
    finally:
        cal.reload_calendar()          # 别把测试日历泄漏给其它用例
        shutil.rmtree(WORK_DIR, ignore_errors=True)


def _weekdays(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _install(path: Path, monkeypatch, days: list[date]) -> None:
    account = path / ".vntrader"
    account.mkdir(exist_ok=True)
    body = "\n".join(d.isoformat() for d in days) + "\n"
    (account / "trading_days.csv").write_text(body, encoding="utf-8")
    monkeypatch.chdir(path)
    cal.reload_calendar()


def test_holiday_gap_is_skipped(work_dir, monkeypatch):
    # 2018–2027 的全部工作日，扣掉 2026 国庆（10/1–10/7）
    days = _weekdays(date(2018, 1, 1), date(2027, 12, 31))
    days = [d for d in days if not (date(2026, 10, 1) <= d <= date(2026, 10, 7))]
    _install(work_dir, monkeypatch, days)

    assert cal.is_trading_day(date(2026, 10, 5)) is False       # 假期中的周一
    assert cal.is_trading_day(date(2026, 9, 30)) is True
    assert cal.next_trading_day(date(2026, 9, 30)) == date(2026, 9, 30)  # 当天就是交易日
    assert cal.next_trading_day(date(2026, 10, 1)) == date(2026, 10, 8)  # 假期内往后找
    assert cal.prev_trading_day("2026-10-08") == "2026-09-30"
    # 节前夜盘的成交归到节后第一个交易日
    assert cal.trading_day(datetime(2026, 9, 30, 20, 30)) == "2026-10-08"


def test_without_calendar_falls_back_to_weekend_rule(work_dir, monkeypatch):
    (work_dir / ".vntrader").mkdir()
    monkeypatch.chdir(work_dir)
    cal.reload_calendar()

    # 没有日历：周中就当交易日，节假日盲区保持原样（宁可多试一次也不误判休市）
    assert cal.is_trading_day("2026-10-01") is True
    assert cal.prev_trading_day("2026-10-08") == "2026-10-07"
    # 周五夜盘 → 下周一；周六白天不推
    assert cal.trading_day(datetime(2026, 10, 2, 21, 0)) == "2026-10-05"
    assert cal.trading_day(datetime(2026, 10, 3, 10, 0)) == "2026-10-05"


def test_write_calendar_rejects_untrustworthy_data(work_dir):
    # 条数太少（写坏一张日历会让真实交易日被判成休市，所以宁可拒绝）
    assert cal.write_calendar([date(2026, 1, 5)], work_dir / "x.csv") is False

    too_old = _weekdays(date(2010, 1, 1), date(2016, 12, 31))
    assert cal.write_calendar(too_old, work_dir / "y.csv") is False

    good = _weekdays(date(2018, 1, 1), date(2027, 12, 31))
    target = work_dir / "z.csv"
    assert cal.write_calendar(good, target) is True
    written = target.read_text(encoding="utf-8").split()
    assert len(written) == len(good)
