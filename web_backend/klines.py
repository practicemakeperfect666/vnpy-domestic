"""K 线聚合：把监控库里的 1 分钟 K 合成 3/5/15/30/60 分钟 K。

独立成模块（不 import vnpy、不碰数据库），所以能直接单测：

    python -m pytest tests/test_klines.py

三条规则：

1. **按钟点对齐**：n 分钟桶从整点/整刻开始（09:00、09:15、09:30…），
   而不是"每凑够 n 根切一刀"。后者会让 15 分钟线出现 22/29 分钟的间隔。
2. **跨交易时段断开**：午休（11:30–13:30）、小节休息（10:15–10:30）、
   日盘→夜盘、夜盘→次日之间必须断开，否则会拼出横跨休市的假 K 线。
   判据是相邻两根 1 分钟 K 的间隔 >= SESSION_GAP_MINUTES。
3. **时间戳落在网格上**：聚合后的 datetime 取桶的结束时刻（09:15、09:30…），
   而不是"桶里最后一根 1 分钟 K"——后者遇到数据缺失或收盘 tick 会差出 1 分钟，
   在图上表现为 16/29 分钟这种奇怪间隔。
"""

from __future__ import annotations

from datetime import datetime, timedelta

# 前端 K 线周期选择器里支持的周期
INTERVAL_MINUTES: dict[str, int] = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
}

# 相邻两根 1 分钟 K 间隔 >= 这个值，就认为换了一个交易时段。
# 必须**大于**盘内正常的数据空洞（实测有 8/9 分钟的漏 bar），又要能切开
# 10:15–10:30 的小节休息（正好 15 分钟）、午休 120、日夜 360+。
# 已知近似：盘内正好 15 分钟的空洞也会被当成休息（当前数据不会出现）。
SESSION_GAP_MINUTES = 15


def parse_dt(value: str) -> datetime:
    """解析库里的时间字符串，统一转成 naive（全库都是北京时间，同一偏移）。"""
    dt = datetime.fromisoformat(str(value))
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def bucket_start(dt: datetime, minutes: int) -> datetime:
    """把时间对齐到 minutes 分钟的桶起点。"""
    return dt.replace(minute=dt.minute // minutes * minutes, second=0, microsecond=0)


def session_origin(dt: datetime, minutes: int) -> datetime:
    """时间段的桶原点。

    段首一般就是开盘时刻（09:00、10:30、13:30、21:00）：离网格不到半个桶就
    对齐回网格（数据晚几分钟开始时仍能落在 09:15/09:30 上）；否则以段首为原点
    ——10:30/13:30 不是 60 分钟的整数倍，硬按整点切会和 10:00–10:15 撞桶。
    """
    floor = bucket_start(dt, minutes)
    return floor if (dt - floor) < timedelta(minutes=minutes / 2) else dt


def _tz_suffix(value: str) -> str:
    """从 "2026-10-13 09:16:00+08:00" 里取出 "+08:00"，保持返回格式不变。"""
    text = str(value)
    return text[19:] if len(text) > 19 else ""


def _merge(bars: list, interval: str, start: datetime, minutes: int, suffix: str) -> dict:
    """把同一个桶里的 1 分钟 K 合成一根，字段与 1 分钟查询保持一致。"""
    first, last = bars[0], bars[-1]
    end = start + timedelta(minutes=minutes)
    return {
        "symbol": first.symbol,
        "exchange": first.exchange,
        "account": first.account,
        "interval": interval,
        "datetime": end.strftime("%Y-%m-%d %H:%M:00") + suffix,
        "open": first.open,
        "high": max(b.high for b in bars),
        "low": min(b.low for b in bars),
        "close": last.close,
        "volume": sum(b.volume for b in bars),
    }


def aggregate(bars: list, interval: str, minutes: int | None = None) -> list[dict]:
    """把**同一合约+同一账户**、按时间升序的 1 分钟 K 合成 interval 周期。

    返回的 datetime 是该桶的结束时刻（对齐到网格）。数据不足的桶（开盘第一根、
    收盘前最后一根、中间缺数据）会短一些，但仍然落在网格上。
    """
    n = minutes or INTERVAL_MINUTES.get(interval, 1)
    if n <= 1 or not bars:
        # 1 分钟不需要聚合，调用方直接走原始行
        return []

    suffix = _tz_suffix(bars[0].datetime)
    out: list[dict] = []
    bucket: list = []
    start: datetime | None = None
    prev: datetime | None = None

    # 第一段的桶原点向下对齐到网格（数据可能从 11:29 这种半路开始，不能当成
    # 新时段起点，否则整段都会偏）；之后的每段以段首为原点——10:30/13:30 不是
    # 60 分钟的整数倍，硬按整点切会和 10:00–10:15 撞到同一个桶上（时间戳重复）。
    origin = bucket_start(parse_dt(bars[0].datetime), n)

    for i, bar in enumerate(bars):
        dt = parse_dt(bar.datetime)
        nxt = parse_dt(bars[i + 1].datetime) if i + 1 < len(bars) else None
        session_end = nxt is None or (nxt - dt).total_seconds() >= SESSION_GAP_MINUTES * 60

        # 跨交易时段：先把上一个桶收掉，再从新时段的段首重新对齐
        if prev is not None and (dt - prev).total_seconds() >= SESSION_GAP_MINUTES * 60:
            if bucket:
                out.append(_merge(bucket, interval, start, n, suffix))
            bucket, start, origin = [], None, session_origin(dt, n)

        offset = int((dt - origin).total_seconds() // (n * 60))
        cur = origin + timedelta(minutes=offset * n)

        if bucket and cur != start:
            # 收盘 tick：正好落在桶边界（10:15/11:30/15:00/23:00）且是本段最后一根，
            # 并进上一根，否则每天会多出几根只有 1 分钟的碎 K 线
            if session_end and cur == dt:
                bucket.append(bar)
                prev = dt
                continue
            out.append(_merge(bucket, interval, start, n, suffix))
            bucket = []

        start = cur
        bucket.append(bar)
        prev = dt

    if bucket:
        out.append(_merge(bucket, interval, start, n, suffix))
    return out
