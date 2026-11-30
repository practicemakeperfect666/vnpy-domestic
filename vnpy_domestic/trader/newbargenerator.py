"""K 线合成：MyBarGenerator（竞价校正 / 时段过滤 / 跨段 volume 增量）。

交易时段的查询（是否在盘中、是否集合竞价、竞价 tick 归属哪根 bar）全部来自
`domain/sessions.py`；这里只保留 bar 合成本身，避免时段规则出现第二份实现。

历史坑：集合竞价 tick 的时间戳会落在 20:59，直接合成会多出一根错误的 20:59 bar；
这里把竞价 tick 改写到开盘时刻（21:00）再合成。注意这是**原地修改** TickData 的
datetime（旧行为，OMS 里缓存的 tick 也会被改），改依赖前先确认没有别处依赖原值。

成交量坑：CTP tick 的 Volume 是**交易日累计值**（21:00 归零重算），不是“这一段”的量。
子进程每个交易时段都会重启（08:45 / 20:45），重启后第一笔 tick 的累计量可能包含
上一段（09:00 那笔含整夜夜盘，实测会放大 200~300 倍）。

不落盘、不做跨进程基准：内存里的量也活不过重启，而重启后能拿到的“旧累计量”往往是
几个小时前的——用它做差反而会把停机期间的成交量全倒进第一根 bar。所以只按位置判断：

- 交易日第一段开盘附近（有夜盘=21:00；无夜盘=09:00 / 09:30）→ 整份累计量就是本段量；
- 其它情况（09:00 日盘首笔、盘中重启）→ 从 0 起算，宁可少一个竞价量，也不放大。

实测 09:00 集合竞价只占该根 K 线成交量的 0.3%~13%（rb 0.3%、ag 1.7%、m 3.8%、
jm 5.0%、SR 13.3%），少这一截可以接受。
"""

from __future__ import annotations

from vnpy.trader.constant import Interval
from vnpy.trader.object import BarData, TickData
from vnpy.trader.utility import BarGenerator as _BarGenerator

from vnpy_domestic.domain.sessions import (
    extract_product_id,
    get_auction_session_start,
    is_auction_time,
    is_first_session_tick,
    is_trading_time,
    reload_trading_times,
)

__all__ = [
    "MyBarGenerator",
    "extract_product_id",
    "get_auction_session_start",
    "is_auction_time",
    "is_trading_time",
    "reload_trading_times",
]


class MyBarGenerator(_BarGenerator):
    """增强版 BarGenerator：竞价处理 + 交易时段过滤 + 跨段 volume 正确计算。"""

    def __init__(
        self,
        on_bar,
        window: int = 0,
        on_window_bar=None,
        interval: Interval = Interval.MINUTE,
        daily_end=None,
        enable_trading_filter: bool = True,
        kline_writer=None,
    ):
        super().__init__(on_bar, window, on_window_bar, interval, daily_end)
        # window>0 时窗口聚合仍走父类的 update_bar()（update_bar_minute_window），
        # 本类没有重写它，能力是完整的；update_tick 只负责合成 1 分钟 bar。
        #
        # 正确用法（实盘与回测同一份策略代码，靠的都是 update_bar 这一条路径）：
        #     self.bg = MyBarGenerator(self.on_bar, self.bg_window, self.on_bg_bar)
        #     def on_bar(self, bar):
        #         self.bg.update_bar(bar)      # 1 分钟 bar -> bg_window 分钟 bar
        #
        # 只传 window 而不自己调 update_bar 的写法，窗口 bar 不会产出。v0.2.3
        # 曾用 raise 禁止 window>0 来防这种误用，但 DynamicDonchian 正是上面这种
        # "传 window + 自己调 update_bar" 的合法用法，禁止它会导致实盘策略在
        # 构造阶段直接抛异常、整个 CTA 引擎起不来（2026-11-29 回归）。
        self.enable_trading_filter: bool = enable_trading_filter
        self.kline_writer = kline_writer      # optional callback(BarData) for Kline 落库

    def update_tick(self, tick: TickData) -> None:
        """重写 update_tick：先做时段过滤/竞价校正，再合成 1 分钟 bar。"""
        new_minute: bool = False

        if not tick.last_price:
            return

        # 换月：合约变了，旧 bar 必须立刻收尾。
        # 否则新合约的第一笔 tick 会并进旧合约的 bar（symbol 还是旧的、价格是新的），
        # 指标和落库 K 线会一起被污染。
        if self.bar is not None and self.bar.symbol != tick.symbol:
            self.reset()

        if self.enable_trading_filter and is_auction_time(tick.symbol, tick.datetime):
            new_dt = get_auction_session_start(tick.symbol, tick.datetime)
            if new_dt:
                tick.datetime = new_dt
        elif self.enable_trading_filter and not is_trading_time(tick.symbol, tick.datetime):
            return

        if not self.bar:
            new_minute = True
        elif (
            self.bar.datetime.minute != tick.datetime.minute
            or self.bar.datetime.hour != tick.datetime.hour
        ):
            self.bar.datetime = self.bar.datetime.replace(second=0, microsecond=0)
            self.on_bar(self.bar)
            if self.kline_writer:
                self.kline_writer(self.bar)
            new_minute = True

        if new_minute:
            self.bar = BarData(
                symbol=tick.symbol,
                exchange=tick.exchange,
                interval=Interval.MINUTE,
                datetime=tick.datetime,
                gateway_name=tick.gateway_name,
                open_price=tick.last_price,
                high_price=tick.last_price,
                low_price=tick.last_price,
                close_price=tick.last_price,
                open_interest=tick.open_interest,
            )
        elif self.bar:
            self.bar.high_price = max(self.bar.high_price, tick.last_price)
            if self.last_tick and tick.high_price > self.last_tick.high_price:
                self.bar.high_price = max(self.bar.high_price, tick.high_price)
            self.bar.low_price = min(self.bar.low_price, tick.last_price)
            if self.last_tick and tick.low_price < self.last_tick.low_price:
                self.bar.low_price = min(self.bar.low_price, tick.low_price)
            self.bar.close_price = tick.last_price
            self.bar.open_interest = tick.open_interest
            self.bar.datetime = tick.datetime

        # 跨交易段 volume 会重置：检测到回退就把 last_tick 丢掉，下一根按“首 tick”算
        if self.last_tick and self.bar:
            if tick.volume < self.last_tick.volume:
                self.last_tick = None

        if self.bar:
            if self.last_tick:
                self.bar.volume += max(tick.volume - self.last_tick.volume, 0)
                self.bar.turnover += max(tick.turnover - self.last_tick.turnover, 0)
            else:
                delta_volume, delta_turnover = self._first_tick_delta(tick)
                self.bar.volume += delta_volume
                self.bar.turnover += delta_turnover

        self.last_tick = tick

    def reset(self) -> None:
        """收尾当前 bar 并清空状态（换月切合约时调用）。

        成交量基准 `last_tick` 必须一起丢掉：新旧合约的累计 Volume 不能相减。
        """
        if self.bar is not None:
            self.bar.datetime = self.bar.datetime.replace(second=0, microsecond=0)
            self.on_bar(self.bar)
            if self.kline_writer:
                self.kline_writer(self.bar)
        self.bar = None
        self.window_bar = None
        self.last_tick = None

    def _first_tick_delta(self, tick: TickData) -> tuple[float, float]:
        """进程重启后第一笔 tick 的成交量增量（不是整份累计量）。

        09:00 第一笔 tick 的 Volume 是「夜盘 + 日盘」的累计值（tick_data 实测：
        ag2702 夜盘收在 611，09:00 首笔 613）。直接记到 09:00 那根 K 线上会把
        整夜成交量算进去（实盘库实测放大 200~300 倍）。

        只有“交易日第一段开盘”附近才认整份累计量（21:00 / 无夜盘品种的 09:00、
        09:30）：此时累计量从 0 起算，就是本段量。其余（09:00 日盘首笔、盘中重启）
        从 0 起算——少一个竞价量，好过把几小时的量倒进一根 bar。
        """
        if is_first_session_tick(tick.symbol, tick.datetime):
            return tick.volume, tick.turnover
        return 0.0, 0.0
