"""openctp 合约字典：保证金率 / 合约乘数 / 最小变动价位。

只影响账户卡的保证金估算和 `contracts.margin_rate`，**不参与交易与风控**；
拉取失败要能静默兜底（默认 8%），不能阻塞开盘。

空 ProxyHandler 是故意的：本机 Clash 之类的代理会劫持 dict.openctp.cn，
直连反而更稳（与回测仓 fetch_specs.py 的做法一致）。
"""

from __future__ import annotations

import json
import os
import statistics
import urllib.request

from vnpy.trader.constant import Direction

from vnpy_domestic.domain import contracts

OPENCTP_INSTRUMENTS_URL = os.getenv(
    "OPENCTP_INSTRUMENTS_URL",
    "http://dict.openctp.cn/instruments?types=futures",
)
# 保证金率拉不到时的兜底（只影响账户卡估算，不写进 contracts 表）
DEFAULT_MARGIN_RATE = 0.08


def fetch_instruments(timeout: float = 15.0) -> list:
    """拉全市场期货合约（含 Long/ShortMarginRatioByMoney）。"""
    req = urllib.request.Request(
        OPENCTP_INSTRUMENTS_URL,
        headers={"User-Agent": "vnpy-domestic/0.2.2"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if payload.get("rsp_code") not in (0, None):
        raise RuntimeError(
            f"openctp 返回错误 rsp_code={payload.get('rsp_code')} "
            f"{payload.get('rsp_message', '')}"
        )
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise RuntimeError("openctp 返回空合约列表")
    return data


def parse_rates(data: list) -> tuple[dict, dict]:
    """解析成 {(vt_symbol): (多头率, 空头率)} 与 {品种: [(多, 空), ...]}。

    只配了一边的合约用另一边兜底；两边都 <=0 的丢弃（视为未配置）。
    """
    rates: dict[str, tuple[float, float]] = {}
    products: dict[str, list[tuple[float, float]]] = {}

    for item in data:
        try:
            instrument = str(item.get("InstrumentID") or "").strip()
            exchange = str(item.get("ExchangeID") or "").strip().upper()
            product = str(item.get("ProductID") or "").strip().upper()
            long_rate = float(item.get("LongMarginRatioByMoney") or 0.0)
            short_rate = float(item.get("ShortMarginRatioByMoney") or 0.0)
        except (AttributeError, TypeError, ValueError):
            continue

        if not instrument or not exchange:
            continue
        if long_rate <= 0 and short_rate <= 0:
            continue
        if long_rate <= 0:
            long_rate = short_rate
        if short_rate <= 0:
            short_rate = long_rate

        vt_symbol = contracts.to_ctp(f"{instrument}.{exchange}")
        rates[vt_symbol] = (long_rate, short_rate)
        if product:
            products.setdefault(product, []).append((long_rate, short_rate))

    return rates, products


def margin_rate_of(rates: dict, products: dict, vt_symbol: str,
                   direction: Direction | None = None) -> float | None:
    """取某合约的保证金率（小数，0.06 = 6%）。

    优先精确到合约；缺失时按品种取中位数；都没有返回 None，由调用方兜底。
    """
    exact = rates.get(contracts.to_ctp(vt_symbol))
    if exact is None:
        variety = contracts.variety_of(vt_symbol).upper()
        values = products.get(variety) or []
        if values:
            idx = 1 if direction == Direction.SHORT else 0
            candidates = sorted(v[idx] for v in values if v[idx] > 0)
            if candidates:
                return float(statistics.median(candidates))
        return None

    long_rate, short_rate = exact
    if direction == Direction.SHORT:
        return short_rate or long_rate
    return long_rate or short_rate
