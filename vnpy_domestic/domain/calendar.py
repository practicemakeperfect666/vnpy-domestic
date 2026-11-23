"""交易日归口 —— 全项目唯一实现。

注意：**交易日 ≠ 交易时段**。
- 这里回答“这笔成交/这条快照算哪个交易日”，用于盈亏归属、日报、库里的 trading_day；
- “现在能不能下单”由 `domain/sessions.py` 回答，两者不要混用。

规则：夜盘 20:00 之后归下一交易日，周六周日顺延到周一。
（20:00 是留了余量的闸口：夜盘 21:00 才开盘，18:00–21:00 之间不会有成交，
但手工单/盘前委托的时间戳也会被正确归口。）
"""

from __future__ import annotations

from datetime import date, datetime, timedelta


def trading_day(dt: datetime) -> str:
    """成交时间 -> 交易日字符串（ISO）。夜盘 21 点后算下一交易日，周末跳到周一。"""
    d = dt.date()
    if dt.hour >= 20:
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def prev_weekday(day: str) -> str:
    """前一个工作日（跳过周末；不含节假日日历，拉不到数据时调用方再往前退）。"""
    d = date.fromisoformat(day) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()
