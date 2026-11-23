"""兼容层：真实的持仓批次实现已搬到 `vnpy_domestic.pnl.lots`。

保留这个模块是为了不破坏既有 import：
    from vnpy_domestic.trader.position_lots import trading_day, settle_close
"""

from vnpy_domestic.pnl.lots import settle_close, trading_day

__all__ = ["settle_close", "trading_day"]
