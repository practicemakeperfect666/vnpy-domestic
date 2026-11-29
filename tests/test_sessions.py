"""交易时段/夜盘窗口：进程启停与移仓窗口的纯函数判据。

重点覆盖三件容易错的事：
1. **普通周五有夜盘、节前周五没有**（2025-05-30 端午前夜 vs 普通周五）；
2. **凌晨段属于前一晚那场夜盘**（周六 00:30 是周五夜盘的延续，不能按"今天周六"否掉）；
3. 节前最后一个交易日：白天照常交易，晚上没有夜盘。

工作目录用测试目录下的临时子目录（跑完即删），不用 pytest 的 tmp_path，
与 test_kline_dedupe / test_calendar 同一个原因（受限环境拿不到系统临时目录）。
"""

from __future__ import annotations

import shutil
import sys
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest

from vnpy_domestic.domain import calendar as cal
from vnpy_domestic.domain import sessions

WORK_DIR = Path(__file__).with_name("_sessions_test_data")

# 2026 法定节假日里落在工作日的那些（按国务院 2026 年安排，只列工作日）
HOLIDAYS = {
    date(2025, 6, 2),                                        # 端午
    date(2026, 1, 1), date(2026, 1, 2),                      # 元旦
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18),
    date(2026, 2, 19), date(2026, 2, 20), date(2026, 2, 23),  # 春节
    date(2026, 4, 6),                                        # 清明
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),    # 劳动节
    date(2026, 6, 19),                                       # 端午
    date(2026, 9, 25),                                       # 中秋
    date(2026, 10, 1), date(2026, 10, 2),
    date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 7),  # 国庆
}

# run_cta 里的窗口常量
KW = dict(
    day_start=dtime(8, 45),
    day_end=dtime(15, 1),
    night_start=dtime(20, 45),
    night_end=dtime(23, 5),
    night_cross_midnight=True,
    midnight_end=dtime(2, 45),
)


@pytest.fixture()
def trading_calendar(monkeypatch):
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    account = WORK_DIR / ".vntrader"
    account.mkdir(parents=True)

    days, d = [], date(2015, 1, 1)
    while d <= date(2027, 12, 31):
        if d.weekday() < 5 and d not in HOLIDAYS:
            days.append(d)
        d += timedelta(days=1)
    (account / "trading_days.csv").write_text(
        "\n".join(x.isoformat() for x in days) + "\n", encoding="utf-8"
    )
    monkeypatch.chdir(WORK_DIR)
    assert cal.reload_calendar() is True
    try:
        yield
    finally:
        cal.reload_calendar()
        monkeypatch.undo()
        shutil.rmtree(WORK_DIR, ignore_errors=True)


def ts(*args) -> datetime:
    return datetime(*args)


# ── has_night_session ────────────────────────────────────────────────
def test_ordinary_days_have_night_session(trading_calendar):
    assert cal.has_night_session("2026-01-08") is True    # 周四
    assert cal.has_night_session("2026-01-09") is True    # 普通周五
    assert cal.has_night_session("2026-01-10") is False   # 周六本身不开市


@pytest.mark.parametrize(
    "eve, why",
    [
        ("2025-05-30", "端午前夜（周五）"),
        ("2025-12-31", "元旦前夜"),
        ("2026-02-13", "春节前夜（周五）"),
        ("2026-04-03", "清明前夜（周五，假期从周六起）"),
        ("2026-04-30", "劳动节前夜"),
        ("2026-06-18", "端午前夜"),
        ("2026-09-24", "中秋前夜"),
        ("2026-09-30", "国庆前夜"),
    ],
)
def test_holiday_eve_has_no_night_session(trading_calendar, eve, why):
    assert cal.has_night_session(eve) is False, why


# ── in_trading_session ───────────────────────────────────────────────
def test_ordinary_day_session_and_night(trading_calendar):
    assert sessions.in_trading_session(ts(2026, 1, 8, 8, 50), **KW) is True
    assert sessions.in_trading_session(ts(2026, 1, 8, 10, 0), **KW) is True
    assert sessions.in_trading_session(ts(2026, 1, 8, 15, 30), **KW) is False
    assert sessions.in_trading_session(ts(2026, 1, 8, 20, 50), **KW) is True


def test_friday_night_runs(trading_calendar):
    """普通周五 20:50 必须开（这是"按间隔天数"判据最容易杀错的地方）。"""
    assert sessions.in_trading_session(ts(2026, 1, 9, 20, 50), **KW) is True
    # 周六凌晨是周五夜盘的延续
    assert sessions.in_trading_session(ts(2026, 1, 10, 0, 30), **KW) is True


def test_sunday_and_monday_midnight_are_closed(trading_calendar):
    assert sessions.in_trading_session(ts(2026, 1, 11, 0, 30), **KW) is False  # 周日凌晨
    assert sessions.in_trading_session(ts(2026, 1, 12, 0, 30), **KW) is False  # 周一凌晨


def test_holiday_eve_day_ok_night_closed(trading_calendar):
    """节前最后一个交易日：白天照常，晚上没有夜盘。"""
    assert sessions.in_trading_session(ts(2026, 9, 30, 10, 0), **KW) is True
    assert sessions.in_trading_session(ts(2026, 9, 30, 20, 50), **KW) is False
    assert sessions.in_trading_session(ts(2025, 5, 30, 20, 50), **KW) is False


def test_holiday_itself_is_closed(trading_calendar):
    assert sessions.in_trading_session(ts(2026, 10, 1, 10, 0), **KW) is False
    assert sessions.in_trading_session(ts(2026, 10, 1, 0, 30), **KW) is False


def test_weekend_daytime_closed(trading_calendar):
    assert sessions.in_trading_session(ts(2026, 1, 10, 10, 0), **KW) is False


# ── in_rollover_window ───────────────────────────────────────────────
def test_rollover_window_midnight_belongs_to_previous_night(trading_calendar):
    """周六 00:30 属于周五夜盘，可以移仓；节前那晚之后的凌晨不行。"""
    assert sessions.in_rollover_window(ts(2026, 1, 10, 0, 30)) is True
    assert sessions.in_rollover_window(ts(2026, 2, 14, 0, 30)) is False  # 2/13 是春节前夜


def test_rollover_window_respects_holidays(trading_calendar):
    assert sessions.in_rollover_window(ts(2026, 1, 8, 10, 0)) is True
    assert sessions.in_rollover_window(ts(2026, 9, 30, 21, 30)) is False  # 节前无夜盘
    assert sessions.in_rollover_window(ts(2026, 10, 1, 10, 0)) is False   # 节假日
    assert sessions.in_rollover_window(ts(2026, 1, 10, 9, 10)) is False   # 周六白天
