"""交易日归口 —— 全项目唯一实现。

注意：**交易日 ≠ 交易时段**。
- 这里回答"这笔成交/这条快照算哪个交易日"，用于盈亏归属、日报、库里的 trading_day；
- "现在能不能下单"由 `domain/sessions.py` 回答，两者不要混用。

规则：夜盘 20:00 之后归下一交易日，周六周日顺延到周一。

**节假日**：周末规则是硬编码兜底；如果账户目录下有可选的
`.vntrader/trading_days.csv`（一行一个 ISO 日期），就改用真实交易日历。

数据来源是 **akshare 的 `tool_trade_date_hist_sina()` 交易日列表**（新浪财经口径，
覆盖 1990 到现在、并向前覆盖到本年年底），由 17:30 的换月任务
（`vnpy_domestic.rollover.daily`）抓取并原子写入。国内六个期货交易所的法定节假日
安排与这个列表一致，所以可以直接当"哪天开市"的判据；它们各自的合约/时段差异由
`domain/sessions.py` 负责，不在这里。

日历是**可选增强**：文件不存在、读坏、条数太少、或查询日期超出覆盖范围时，
一律退回周末规则。日历问题绝不允许挡住交易。
"""

from __future__ import annotations

import os
from bisect import bisect_left
from datetime import date, datetime, timedelta
from pathlib import Path

# 交易日历至少要这么多条才可信（一年约 240 个交易日；这里要求覆盖 8 年以上）
MIN_CALENDAR_DAYS = 2000

_REPO_ROOT = Path(__file__).resolve().parents[2]

_CAL_DAYS: list[date] | None = None
_CAL_KEY: tuple[str, float] | None = None


def _candidate_paths() -> list[Path]:
    """账户目录优先（与 config/sessions 一致）：当前目录有 .vntrader 就只认它。"""
    account_dir = Path.cwd() / ".vntrader"
    if account_dir.is_dir():
        return [account_dir / "trading_days.csv"]
    return [
        _REPO_ROOT / ".vntrader" / "trading_days.csv",
        Path.home() / ".vntrader" / "trading_days.csv",
    ]


def calendar_path() -> Path | None:
    """第一个存在的交易日历文件；没有就返回 None。"""
    for path in _candidate_paths():
        if path.exists():
            return path
    return None


def _load(path: Path) -> list[date] | None:
    """读日历；内容不可信就返回 None（= 没有日历，用周末规则）。"""
    try:
        days: set[date] = set()
        text = path.read_text(encoding="utf-8-sig")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                days.add(date.fromisoformat(line[:10]))
            except ValueError:
                continue
        if len(days) < MIN_CALENDAR_DAYS:
            return None
        return sorted(days)
    except (OSError, UnicodeDecodeError):
        return None


def _calendar() -> list[date] | None:
    """按 (路径, mtime) 热加载，换月任务写了新日历不用重启。"""
    global _CAL_DAYS, _CAL_KEY

    path = calendar_path()
    if path is None:
        _CAL_DAYS, _CAL_KEY = None, None
        return None
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        _CAL_DAYS, _CAL_KEY = None, None
        return None
    if key != _CAL_KEY:
        _CAL_DAYS = _load(path)
        _CAL_KEY = key
    return _CAL_DAYS


def reload_calendar() -> bool:
    """强制重新读一次；返回是否拿到了可信日历（测试/更新后调用）。"""
    global _CAL_KEY
    _CAL_KEY = None
    return _calendar() is not None


def has_calendar() -> bool:
    return bool(_calendar())


def _first_on_or_after(days: list[date], d: date) -> date | None:
    i = bisect_left(days, d)
    return days[i] if i < len(days) else None


def _last_before(days: list[date], d: date) -> date | None:
    """严格早于 d 的最后一个交易日（d 自己不算）。"""
    i = bisect_left(days, d) - 1
    return days[i] if i >= 0 else None


def is_trading_day(day: str | date) -> bool:
    """这一天是不是交易日。

    没有日历 / 日期超出日历覆盖范围时按"周一到周五算交易日"回答 —— 宁可多试一次，
    也不能因为日历缺失把真实交易日判成休市（那样进程就不启动，直接漏掉一整天）。
    """
    d = date.fromisoformat(day) if isinstance(day, str) else day
    days = _calendar()
    if not days or d < days[0] or d > days[-1]:
        return d.weekday() < 5
    i = bisect_left(days, d)
    return i < len(days) and days[i] == d


def next_trading_day(d: date) -> date:
    """d 当天或之后最近的交易日（没有日历时按周末规则推）。"""
    days = _calendar()
    if days:
        found = _first_on_or_after(days, d)
        if found is not None:
            return found
    cur = d
    while cur.weekday() >= 5:
        cur += timedelta(days=1)
    return cur


def has_night_session(day: str | date) -> bool:
    """该交易日**晚上**有没有夜盘。

    国内期货：节假日前最后一个交易日当晚不开夜盘（交易所统一取消，不分品种）。
    判据不是"隔了几天"，也不是"明天是不是交易日"——
    普通周五隔 3 天仍有夜盘，而 2025-05-30（周五，端午前一天）就没有。

    正确判据：**今晚到下一个交易日之间，是否夹着"工作日但休市"的日子**。
    - 普通周五：中间只有周六周日 → 有夜盘
    - 2025-05-30：中间夹着周一（端午） → 无夜盘

    没有日历 / 日期超出覆盖范围时返回 True（放行）：宁可空跑一个晚上，
    也不能误杀一个真实夜盘。
    """
    d = date.fromisoformat(day) if isinstance(day, str) else day
    days = _calendar()
    if not days:
        return d.weekday() < 5             # 没有日历：只有周末肯定没夜盘
    if d < days[0] or d >= days[-1]:
        return True                        # 超出覆盖范围：算不出来就不拦
    i = bisect_left(days, d)
    if i >= len(days) or days[i] != d:
        return False                       # 非交易日晚上当然没有夜盘
    nxt = next_trading_day(d + timedelta(days=1))
    cur = d + timedelta(days=1)
    while cur < nxt:
        if cur.weekday() < 5:
            return False                   # 中间有工作日休市 = 节假日
        cur += timedelta(days=1)
    return True


def trading_day(dt: datetime) -> str:
    """成交时间 -> 交易日字符串（ISO）。夜盘 20 点后算下一交易日。"""
    d = dt.date()
    if dt.hour >= 20:
        d += timedelta(days=1)
    days = _calendar()
    if days and days[0] <= d <= days[-1]:
        found = _first_on_or_after(days, d)
        if found is not None:
            return found.isoformat()
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def prev_weekday(day: str) -> str:
    """前一个工作日（只跳周末；不含节假日日历，拉不到数据时调用方再往前退）。"""
    d = date.fromisoformat(day) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def prev_trading_day(day: str) -> str:
    """前一个交易日。有日历就按日历（会跳过节假日），否则退回 prev_weekday。

    结算价取的是"上一交易日"的结算价：长假后如果只按周末规则退，
    会退到假期中间那一天，取不到数据 → 退化成按开仓价兜底。
    """
    days = _calendar()
    if days:
        found = _last_before(days, date.fromisoformat(day))
        if found is not None:
            return found.isoformat()
    return prev_weekday(day)


def write_calendar(dates: list[date], path: Path | None = None) -> bool:
    """原子写一张交易日历（供 17:30 的换月任务调用）。

    写入前先校验：条数够多、日期连续可解析。校验不过就不写 —— 写坏一张日历
    比没有日历危险得多（`is_trading_day` 会误判成休市，进程就不启动了）。
    """
    global _CAL_KEY

    clean = sorted({d for d in dates if isinstance(d, date)})
    if len(clean) < MIN_CALENDAR_DAYS:
        return False
    today = date.today()
    if clean[-1] < today - timedelta(days=45):
        return False                     # 日历太旧，写进去只会误判
    if clean[0] > today - timedelta(days=300):
        return False                     # 历史太短，长假回溯不够用

    target = path or (Path.cwd() / ".vntrader" / "trading_days.csv")
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        tmp = parent / f".{target.name}.{os.getpid()}.tmp"
        tmp.write_text(
            "\n".join(d.isoformat() for d in clean) + "\n", encoding="utf-8"
        )
        os.replace(tmp, target)
    except OSError:
        return False
    _CAL_KEY = None                      # 下次查询重新加载
    return True
