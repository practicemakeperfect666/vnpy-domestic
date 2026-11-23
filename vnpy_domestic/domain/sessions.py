"""交易时段 —— CSV 驱动的唯一入口。

数据源：`.vntrader/trading_times.csv`（当前目录存在 `.vntrader` 时只读它，
否则回退仓库/家目录；由 `trader/update_trading_times.py` 从 openctp 拉取后生成，
每个品种一行，日盘/夜盘各一段或多段）。

这里提供三类查询：
- `is_trading_time` / `is_auction_time` / `get_auction_session_start`：给 K 线合成过滤用；
- `in_rollover_window`：换月移仓只在这些连续交易窗口里做（要真实成交）；
- `reload_trading_times`：启动时/更新 CSV 后重新加载。

**时段表缺失或品种未知时一律返回 “在交易时段内/不是竞价”**，即不过滤——
宁可多收几个无效 tick，也不能因为读不到表就把真实行情丢掉。
"""

from __future__ import annotations

import csv
from datetime import datetime, time, timedelta
from pathlib import Path

_TRADING_SESSIONS: dict[str, list[tuple[time, time]]] = {}
_SORTED_PIDS: list[str] = []


def _parse_time_ranges(ranges_str: str) -> list[tuple[time, time]]:
    """'09:00-10:15 | 10:30-11:30' -> [(time(9,0), time(10,15)), ...]"""
    if not ranges_str or not ranges_str.strip():
        return []
    result: list[tuple[time, time]] = []
    for part in ranges_str.split("|"):
        part = part.strip()
        if not part:
            continue
        start_str, end_str = part.split("-")
        h1, m1 = (int(x) for x in start_str.strip().split(":"))
        h2, m2 = (int(x) for x in end_str.strip().split(":"))
        result.append((time(h1, m1), time(h2, m2)))
    return result


def _load_trading_times(csv_path: Path) -> dict[str, list[tuple[time, time]]]:
    """读 CSV -> {ProductID: [(start, end), ...]}（日盘段 + 夜盘段按文件顺序拼接）。"""
    result: dict[str, list[tuple[time, time]]] = {}
    if not csv_path.exists():
        return result
    with open(csv_path, encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            pid: str = row["ProductID"].strip()
            ranges: list[tuple[time, time]] = []
            ranges.extend(_parse_time_ranges(row.get("day_trading_hours", "")))
            ranges.extend(_parse_time_ranges(row.get("night_trading_hours", "")))
            result[pid] = ranges
    return result


# 账户隔离：当前目录存在 .vntrader 时只读它；否则回退仓库/家目录（脚本/测试）
_PKG_ROOT = Path(__file__).resolve().parents[2]


def _default_csv_paths() -> list[Path]:
    account_dir = Path.cwd() / ".vntrader"
    if account_dir.is_dir():
        return [account_dir / "trading_times.csv"]
    return [
        _PKG_ROOT / ".vntrader" / "trading_times.csv",
        Path.home() / ".vntrader" / "trading_times.csv",
    ]


def reload_trading_times(csv_path: Path | None = None) -> bool:
    """重新加载时段表，返回是否加载成功；失败时清空缓存（= 不过滤）。"""
    global _TRADING_SESSIONS, _SORTED_PIDS

    paths = [csv_path] if csv_path else _default_csv_paths()
    for p in paths:
        data = _load_trading_times(p)
        if data:
            _TRADING_SESSIONS = data
            _SORTED_PIDS = sorted(_TRADING_SESSIONS.keys(), key=len, reverse=True)
            return True

    _TRADING_SESSIONS = {}
    _SORTED_PIDS = []
    return False


# 模块加载时自动尝试一次（与旧版 newbargenerator 的行为一致）
reload_trading_times()


def extract_product_id(symbol: str) -> str:
    """'AP510' -> 'AP'，'l_f2501' -> 'l_f'（按已加载品种名做最长前缀匹配）。"""
    upper = symbol.upper()
    for pid in _SORTED_PIDS:
        if upper.startswith(pid.upper()):
            return pid
    return ""


def _time_subtract_minute(t: time) -> time:
    """time - 1 分钟（处理跨小时）。"""
    return (datetime(2000, 1, 1, t.hour, t.minute) - timedelta(minutes=1)).time()


def _is_session_start(idx: int, ranges: list[tuple[time, time]]) -> bool:
    """第 idx 段是否是新会话的首段（开盘有集合竞价）。

    两段间隔 > 3 小时视为新会话（日盘/夜盘交界）；<= 3 小时是盘中间歇，没有竞价。
    """
    if idx == 0:
        return True
    prev_end, curr_start = ranges[idx - 1][1], ranges[idx][0]
    prev_m = prev_end.hour * 60 + prev_end.minute
    curr_m = curr_start.hour * 60 + curr_start.minute
    gap = (24 * 60 - prev_m) + curr_m if curr_m <= prev_m else curr_m - prev_m
    return gap > 180


def is_trading_time(symbol: str, dt: datetime) -> bool:
    """tick 时间是否在交易时段内；品种不在表里时返回 True（不过滤）。"""
    pid = extract_product_id(symbol)
    ranges = _TRADING_SESSIONS.get(pid) if pid else None
    if not ranges:
        return True
    t = dt.time()
    for start, end in ranges:
        end_inc = time(end.hour, end.minute, 59, 999999)
        if start <= end:
            if start <= t <= end_inc:
                return True
        elif t >= start or t <= end_inc:      # 跨零点夜盘
            return True
    return False


def is_auction_time(symbol: str, dt: datetime) -> bool:
    """tick 是否落在开盘前 1 分钟的集合竞价里（只对每个会话的首段生效）。"""
    pid = extract_product_id(symbol)
    ranges = _TRADING_SESSIONS.get(pid) if pid else None
    if not ranges:
        return False
    t = dt.time()
    for i, (start, _end) in enumerate(ranges):
        if not _is_session_start(i, ranges):
            continue
        auction_start = _time_subtract_minute(start)
        if auction_start <= start:
            if auction_start <= t < start:
                return True
        elif t >= auction_start or t < start:   # 跨零点
            return True
    return False


def get_auction_session_start(symbol: str, dt: datetime) -> datetime | None:
    """竞价 tick 应归属的开盘时刻（秒/微秒归零），用于把 20:59 的 tick 并到 21:00 那根。"""
    pid = extract_product_id(symbol)
    ranges = _TRADING_SESSIONS.get(pid) if pid else None
    if not ranges:
        return None
    t = dt.time()
    for i, (start, _end) in enumerate(ranges):
        if not _is_session_start(i, ranges):
            continue
        auction_start = _time_subtract_minute(start)
        if auction_start <= start:
            if auction_start <= t < start:
                return dt.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
        elif t >= auction_start or t < start:
            return dt.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    return None


def first_session_start(symbol: str) -> time | None:
    """该品种「一个交易日的第一段」的开盘时刻。

    有夜盘的品种是夜盘首段（21:00 等），没有夜盘的是日盘首段（09:00 / 09:30）。
    用于判断“累计成交量是否从本段开盘起算”。
    """
    pid = extract_product_id(symbol)
    ranges = _TRADING_SESSIONS.get(pid) if pid else None
    if not ranges:
        return None
    night = [r for r in ranges if r[0].hour >= 18 or r[0].hour < 6]
    return night[0][0] if night else ranges[0][0]


def is_first_session_tick(symbol: str, dt: datetime,
                          tolerance_minutes: int = 3) -> bool:
    """tick 是否落在交易日第一段开盘后的几分钟内（此时累计量≈本段成交量）。"""
    start = first_session_start(symbol)
    if start is None:
        return False
    start_minutes = start.hour * 60 + start.minute
    now_minutes = dt.hour * 60 + dt.minute
    delta = (now_minutes - start_minutes) % (24 * 60)
    return 0 <= delta <= tolerance_minutes


def in_rollover_window(now: datetime | None = None) -> bool:
    """换月移仓的时间窗口：只在有连续交易的时段做，避开开盘/收盘瞬间。

    09:05–14:45 / 21:05–22:55 / 00:05–02:20。窗口外移仓拿不到盘口，会直接失败。
    """
    t = (now or datetime.now()).time()
    hm = (t.hour, t.minute)
    return (
        (9, 5) <= hm <= (14, 45)
        or (21, 5) <= hm <= (22, 55)
        or (0, 5) <= hm <= (2, 20)
    )
