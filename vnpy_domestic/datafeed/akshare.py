"""AKShare 数据服务（仅 1 分钟 K 线）。

在 vnpy 里通过 `vt_setting.json` 的 `"datafeed.name": "akshare"` 启用；
`vnpy_domestic.__init__` 会把这个模块注册成 `sys.modules["vnpy_akshare"]`。

akshare / pandas 都是**延迟导入**：`import vnpy_domestic` 时不拉起这两个重依赖，
否则只想用 `rollover.table` 的脚本也会被拖慢好几秒。
"""

from collections.abc import Callable
from datetime import datetime

from vnpy.trader.constant import Exchange
from vnpy.trader.datafeed import BaseDatafeed
from vnpy.trader.object import BarData, HistoryRequest, Interval

from vnpy_domestic.domain import contracts


class Datafeed(BaseDatafeed):
    """基于 Akshare 的 vnpy 数据服务（仅1分钟K线）"""

    def __init__(self):
        super().__init__()
        self.name = "akshare"

    def init(self, output: Callable = print) -> bool:
        """初始化连接（无需鉴权）"""
        output("Akshare 数据服务初始化成功（1分钟K线）")
        return True

    def query_bar_history(
        self, req: HistoryRequest, output: Callable = print
    ) -> list[BarData]:
        """查询历史K线数据，仅支持1分钟周期"""
        symbol: str = req.symbol
        start: datetime = req.start
        end: datetime = req.end

        # 去除时区信息（因为 akshare 返回的是本地时间，无时区）
        if start.tzinfo is not None:
            start = start.replace(tzinfo=None)
        if end.tzinfo is not None:
            end = end.replace(tzinfo=None)

        # 只处理1分钟K线，其他周期直接返回空
        if req.interval != Interval.MINUTE:
            output(f"本数据服务仅支持1分钟K线，当前请求周期: {req.interval}")
            return []

        # CZCE 的 3 位年份补成 4 位（MA610 -> MA2610），前缀/大小写统一由 domain.contracts 处理
        if req.exchange == Exchange.CZCE:
            symbol = contracts.expand_czce_year(symbol)
        query_symbol = contracts.normalize(
            symbol, exchange=req.exchange.value, target="sina")

        # 延迟导入：只在真正取数时才需要 akshare / pandas
        import akshare as ak
        import pandas as pd

        # 调用 akshare 获取1分钟数据（1.20.45 起旧名 futures_zh_minute_sina 改名为 futures_zh_min_sina）
        minute_fn = getattr(ak, "futures_zh_min_sina", None) or getattr(
            ak, "futures_zh_minute_sina", None)
        if minute_fn is None:
            output("当前 akshare 既无 futures_zh_min_sina 也无 futures_zh_minute_sina")
            return []
        try:
            df = minute_fn(symbol=query_symbol, period="1m")
            if df is None or df.empty:
                output(f"未获取到 {symbol} 的1分钟K线数据")
                return []
        except Exception as e:
            output(f"获取数据异常: {e}")
            return []

        # 转换 datetime 列
        df["datetime"] = pd.to_datetime(df["datetime"])

        # 生成 BarData 列表
        bars = []
        for _, row in df.iterrows():
            dt = row["datetime"].to_pydatetime()
            # 只保留在时间窗口内的数据
            if dt < start or dt > end:
                continue
            bar = BarData(
                symbol=symbol,
                exchange=req.exchange,
                datetime=dt,
                interval=Interval.MINUTE,
                open_price=float(row["open"]),
                high_price=float(row["high"]),
                low_price=float(row["low"]),
                close_price=float(row["close"]),
                volume=float(row.get("volume", 0)),
                open_interest=float(row.get("hold", 0)),
                gateway_name="AKSHARE",
            )
            bars.append(bar)

        return bars


# 测试入口
if __name__ == "__main__":
    import pandas as pd
    from vnpy.trader.constant import Exchange

    req = HistoryRequest(
        symbol="rb2610",
        exchange=Exchange.SHFE,
        interval=Interval.MINUTE,
        start=datetime.now() - pd.Timedelta(days=2),
        end=datetime.now(),
    )

    feed = Datafeed()
    bars = feed.query_bar_history(req)
    print(f"获取到 {len(bars)} 条1分钟K线")
    for bar in bars[:5]:
        print(bar.datetime, bar)
