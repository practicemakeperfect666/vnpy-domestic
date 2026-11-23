"""持仓批次（lots）与盈亏计算（metrics）。

不在这里 re-export，保持 `pnl.metrics` 的纯计算可以单独导入而不拉起 vnpy：
- `from vnpy_domestic.pnl.lots import settle_close`（读 Offset，需要 vnpy）
- `from vnpy_domestic.pnl.metrics import floating_mtm`（零依赖）
"""
