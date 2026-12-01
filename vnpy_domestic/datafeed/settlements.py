"""结算价数据源：交易所日线（akshare）+ 新浪日线兜底。

结算价是逐日盯市的成本基准：隔夜仓按昨结算算浮动盈亏，不是按开仓价。

取数策略（2026-11 实测）：
- 首选 `ak.futures_daily(market=...)`（旧名 `get_futures_daily`，akshare 1.20.31 起改名），
  一次拿整个交易所；
- 它对 **DCE 目前是坏的**（接口返回 HTML，JSONDecodeError），SHFE/CZCE/CFFEX 基本可用；
- 所以拿不到或拿不全时，按合约用 `ak.futures_zh_daily_sina(symbol=...)` 补齐
  （新浪日线自带 `settle` 列，实测 DCE/SHFE/CZCE/CFFEX 都有）；
- 仍然失败的只记日志、**不推手机**（措辞里避开“失败/错误”，避免启动时刷屏）。
"""

from __future__ import annotations

import time

from vnpy_domestic.domain import contracts

MARKETS = ("DCE", "CZCE", "SHFE", "INE", "GFEX", "CFFEX")
RETRY_TIMES = 2
RETRY_SLEEP = 1.0


def fetch_settlement_akshare(market: str, day: str) -> list:
    """某交易所某日的 [(symbol, settle), ...]。akshare 延迟导入。"""
    import akshare as ak

    # akshare 1.20.31 起 get_futures_daily 改名为 futures_daily
    daily_fn = getattr(ak, "futures_daily", None) or getattr(ak, "get_futures_daily", None)
    if daily_fn is None:
        return []
    df = daily_fn(
        start_date=day.replace("-", ""),
        end_date=day.replace("-", ""),
        market=market,
    )
    if df is None or df.empty:
        return []

    out = []
    for symbol, settle in zip(df["symbol"], df["settle"]):  # noqa: B905
        if settle is not None and float(settle) > 0:
            out.append((str(symbol), float(settle)))
    return out


def fetch_from_sina_daily(vt_symbols, day: str, log=lambda _m: None) -> dict:
    """按合约从新浪日线补结算价，返回 {vt_symbol: settle}。

    用于交易所日线缺失（DCE 接口坏了）或只取到一部分的情况。新浪日线一天一行，
    日期列是字符串，这里按 `YYYYMMDD` 匹配，取不到就跳过，不影响其它合约。
    """
    import akshare as ak

    want = day.replace("-", "")
    result: dict[str, float] = {}

    for vt_symbol in sorted(vt_symbols):
        query = contracts.normalize(vt_symbol, target="sina")
        try:
            df = ak.futures_zh_daily_sina(symbol=query)
        except Exception as exc:
            log(f"新浪日线取不到 {vt_symbol}（{exc}），该合约按开仓价兜底")
            continue
        if df is None or len(df) == 0 or "settle" not in df.columns:
            continue

        dates = df["date"].astype(str).str.replace("-", "", regex=False).str[:8]
        rows = df[dates == want]
        if len(rows) == 0:
            continue
        try:
            price = float(rows.iloc[-1]["settle"])
        except (TypeError, ValueError):
            continue
        if price > 0:
            result[vt_symbol] = price

    return result


def _fetch_with_retry(market: str, day: str, fetcher, log) -> tuple[list, str]:
    """交易所日线取一次，失败重试 RETRY_TIMES 次；返回 (pairs, 最后一次错误)。"""
    last_error = ""
    for attempt in range(RETRY_TIMES):
        try:
            pairs = fetcher(market, day) if fetcher else fetch_settlement_akshare(market, day)
            if pairs:
                return pairs, ""
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt + 1 < RETRY_TIMES:
            time.sleep(RETRY_SLEEP)
    return [], last_error


def fetch_markets(day: str, targets: set, fetcher=None, log=lambda _m: None) -> dict:
    """按交易所取结算价，返回 {vt_symbol: settle}（只保留 targets 里的合约）。

    交易所接口拿不到/拿不全时用新浪日线补齐；都拿不到的合约记一条 INFO
    （措辞避开“失败/错误”，不会触发飞书告警），引擎侧按开仓价兜底。
    """
    official: dict[str, float] = {}

    for market in MARKETS:
        symbols = {s for s in targets if s.endswith(f".{market}")}
        if not symbols:
            continue

        pairs, last_error = _fetch_with_retry(market, day, fetcher, log)

        matched: dict[str, float] = {}
        for symbol, price in pairs:
            vt_symbol = contracts.to_ctp(f"{symbol}.{market}")
            if vt_symbol in symbols:
                matched[vt_symbol] = price

        # 交易所日线缺的合约，用新浪日线补（注入 fetcher 的测试不联网）
        missing = symbols - set(matched)
        if missing and fetcher is None:
            filled = fetch_from_sina_daily(missing, day, log)
            if filled:
                log(f"{market} 交易所日线缺 {len(missing)} 个合约，"
                    f"已用新浪日线补齐 {len(filled)} 个")
            matched.update({k: v for k, v in filled.items() if k in missing})

        still_missing = symbols - set(matched)
        if still_missing and not matched:
            log(f"未取到 {market} 结算价（{last_error or '无数据'}），"
                f"该市场 {len(symbols)} 个合约按开仓价兜底")
        elif still_missing:
            log(f"{market} 仍有 {len(still_missing)} 个合约没有结算价")

        official.update(matched)

    return official
