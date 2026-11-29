"""vnpy-domestic：面向国内期货实盘的 vnpy 增强包。

**懒加载**：`import vnpy_domestic` 不再拉起 vnpy / akshare。
- `MyBarGenerator`、`Datafeed` 通过 `__getattr__` 按需导入；
- akshare 数据源需要注册成 `sys.modules["vnpy_akshare"]` 才能被 vnpy 发现，
  由显式调用 `register_akshare()` 完成（入口 run_cta.py 已调用）。
"""

from __future__ import annotations

import sys
from importlib import import_module

__version__ = "0.2.3"


def register_akshare() -> bool:
    """把 Datafeed 注册为 `vnpy_akshare`，供 `vt_setting.json` 的 datafeed.name 查找。

    返回 False 表示环境里没有 akshare（只影响历史数据加载，不影响交易主流程）。
    """
    try:
        module = import_module("vnpy_domestic.datafeed.akshare")
    except Exception:
        return False
    sys.modules["vnpy_akshare"] = module
    return True


def __getattr__(name: str):
    if name == "MyBarGenerator":
        return import_module("vnpy_domestic.trader.newbargenerator").MyBarGenerator
    if name == "Datafeed":
        return import_module("vnpy_domestic.datafeed.akshare").Datafeed
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["Datafeed", "MyBarGenerator", "__version__", "register_akshare"]
