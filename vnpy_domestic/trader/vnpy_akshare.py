"""兼容层：AKShare 数据源已搬到 `vnpy_domestic.datafeed.akshare`。

vnpy 按 `vt_setting.json` 里的 `datafeed.name` 直接 import 模块名，
所以包 `__init__` 会用这个模块名注册 `sys.modules["vnpy_akshare"]`。
"""

from vnpy_domestic.datafeed.akshare import Datafeed

__all__ = ["Datafeed"]
