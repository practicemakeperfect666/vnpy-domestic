"""校验本项目依赖的 akshare 接口在当前环境是否可用。

用法：
    python scripts/check_akshare.py

按代码里的真实调用方式逐个试，全部 PASS 才说明接口层没问题。
低于 akshare 1.20.45 时会全部 FAIL（旧接口名已被上游移除）。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta


def _recent_day() -> str:
    """最近一个工作日（避开周末），用于 futures_daily。"""
    d = datetime.now() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def main() -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:                             # noqa: BLE001
        pass

    try:
        import akshare as ak
    except Exception as exc:                      # noqa: BLE001
        print(f"FAIL  导入 akshare：{exc}")
        return 1

    print(f"akshare {getattr(ak, '__version__', '?')}\n")
    day = _recent_day()
    start = (datetime.now() - timedelta(days=10)).strftime("%Y%m%d")
    results = []

    def check(name, fn, min_rows, need_cols=()):
        try:
            df = fn()
        except Exception as exc:                  # noqa: BLE001
            results.append((name, False, f"{type(exc).__name__}: {str(exc)[:70]}"))
            return
        rows = 0 if df is None else len(df)
        if rows < min_rows:
            results.append((name, False, f"只有 {rows} 行，列={list(df.columns)[:6] if rows else []}"))
            return
        missing = [c for c in need_cols if c not in df.columns]
        if missing:
            results.append((name, False, f"缺列 {missing}，实际列={list(df.columns)[:8]}"))
            return
        results.append((name, True, f"{rows} 行，列={list(df.columns)[:6]}"))

    check("futures_zh_min_sina(60)", lambda: ak.futures_zh_min_sina(symbol="au2702", period="60"),
          30, ("datetime", "close"))
    check("futures_zh_min_sina(1m)", lambda: ak.futures_zh_min_sina(symbol="au2702", period="1m"),
          30, ("datetime", "close"))
    check("futures_zh_min_sina(1)", lambda: ak.futures_zh_min_sina(symbol="au2702", period="1"),
          30, ("datetime", "close"))
    check("futures_daily(SHFE)",
          lambda: ak.futures_daily(start_date=start, end_date=day, market="SHFE"), 10)
    check("calendar_trade_date_hist_sina", lambda: ak.calendar_trade_date_hist_sina(), 100)
    check("futures_zh_daily_sina(au2702)",
          lambda: ak.futures_zh_daily_sina(symbol="au2702"), 10)

    width = max(len(n) for n, _, _ in results)
    ok = True
    for name, passed, detail in results:
        ok = ok and passed
        print(f"{'PASS' if passed else 'FAIL'}  {name.ljust(width)}  {detail}")
    print()
    print("全部通过 [OK]" if ok else "有失败项 [FAIL]（akshare < 1.20.45 时属预期）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
