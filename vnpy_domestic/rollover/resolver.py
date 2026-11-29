"""换月表 -> 主力合约的解析策略（缓存 / 过期拒绝 / 失败去重）。

三件事必须一起做，否则会出现“回测一条线、实盘另一条线”：
1. 读表按 **mtime 热加载**：`vnpy_domestic.rollover.daily` 覆盖文件后不用重启；
2. 缓存键带表版本：只按品种缓存会让运行期永远返回启动时的合约；
3. `data_through` 超过 10 天拒绝判主力（记 ERROR + 每天只提醒一次），
   表里没有的品种返回 None，**不静默退回新浪**。
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from vnpy_domestic.config import REPO_ROOT
from vnpy_domestic.rollover.table import RolloverTable

# 表超过这么多天没更新就拒绝拿它判主力（vnpy_domestic.rollover.daily 每天会覆盖）
MAX_TABLE_STALE_DAYS = 10


def table_path() -> Path:
    """表位置：`ROLLOVER_TABLE` > 仓库 `data/rollover.json` > 当前目录下的 data/ 与 .vntrader/。

    后面两个候选是给「非 editable 安装」准备的：`pip install .` 时 REPO_ROOT 变成
    site-packages，仓库里的 data/rollover.json 不会被打进包，只认第一个候选的话
    换月表永远读不到（引擎每天推一次"表不可读"告警，换月静默失效）。
    """
    env = (os.getenv("ROLLOVER_TABLE") or "").strip()
    if env:
        return Path(env)
    primary = REPO_ROOT / "data" / "rollover.json"
    for candidate in (
        primary,
        Path.cwd() / "data" / "rollover.json",
        Path.cwd() / ".vntrader" / "rollover.json",
    ):
        if candidate.exists():
            return candidate
    return primary      # 都不存在：报规范路径，错误信息才指得对地方


def get_table(host) -> RolloverTable:
    """按 mtime 热加载换月表；host 需提供 `_table`、`_table_mtime`、`write_log`。"""
    path = table_path()
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        raise RuntimeError(f"换月表不可读：{path}（{exc}）") from exc

    if getattr(host, "_table_mtime", None) != mtime:
        table = RolloverTable.load(path)
        host._table = table
        host._table_mtime = mtime
        host.write_log(
            f"换月表已加载：{path}（后复权，"
            f"data_through={table.data_through}，{len(table.products())} 个品种）"
        )
    return host._table


def cache_key(host, variety: str) -> tuple[str, float]:
    """缓存键 = 品种 + 表版本（mtime）。表每天被覆盖，不带版本就等于只在启动时判一次。"""
    return (variety.upper(), float(getattr(host, "_table_mtime", 0.0) or 0.0))


def fetch_main_contract(host, variety: str) -> str | None:
    """读表拿主力（表里最后一段），过期/缺品种返回 None。

    host 需提供：`_main_contract_cache`、`_rollover_fail_notified`、
    `notify`、`write_log`。
    """
    try:
        # 走 host 的方法而不是直接调 get_table：既保留 mtime 热加载，
        # 也让测试可以替换 `engine._get_rollover_table`（原有测试就是这么做的）。
        table = host._get_rollover_table()
    except Exception as exc:
        report_failure(host, variety, f"读取换月表异常（{variety}）：{exc}", urgent=True)
        return None

    key = cache_key(host, variety)
    cached = host._main_contract_cache.get(key)
    if cached:
        return cached

    try:
        segment = table.latest(variety.upper())
    except Exception as exc:
        report_failure(host, variety, f"读取换月表异常（{variety}）：{exc}", urgent=True)
        return None

    stale_days = (datetime.now().date() - table.data_through).days
    if stale_days > MAX_TABLE_STALE_DAYS:
        report_failure(
            host, variety,
            f"换月表已过期 {stale_days} 天（data_through={table.data_through}），"
            f"不用于判断 {variety} 主力；"
            f"请先跑 python -m vnpy_domestic.rollover.daily",
            urgent=True,
        )
        return None

    symbol = segment.contract.split(".")[0]
    host._main_contract_cache[key] = symbol
    host.write_log(
        f"{variety} 主力（读表）：{symbol}（该段起 {segment.day}，"
        f"因子 {segment.factor:.6f}，表更新到 {table.data_through}）"
    )
    return symbol


def report_failure(host, variety: str, message: str, urgent: bool = False) -> None:
    """按「品种 + 自然日」去重：每 60 秒一轮检查，不能每次都刷手机。"""
    key = variety.upper()
    today = datetime.now().date()
    if host._rollover_fail_notified.get(key) == today:
        return
    host._rollover_fail_notified[key] = today
    host.write_log(message)
    if urgent:
        host.notify.send_text(f"🚨 {message}")
