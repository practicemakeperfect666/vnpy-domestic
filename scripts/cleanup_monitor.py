"""按天清理监控库与行情库，默认保留 90 天。

清什么（monitor.db，历史/事件库）
  - account_history / account_position_history / strategy_history / settlements
        删 N 天前的行，但**每组保留最新一条**（每账户 / 每策略 / 每合约各留一条），
        避免清完之后面板上连一行历史都没有。
  - logs
        直接删 N 天前的行。纯审计日志，过了就没有查询价值。
  - orders / trades / trade_rounds / daily_pnl / contracts
        **永不删**。真实成交、交易回合、日盈亏是最核心的资产；
        orders 是事件流水，动它会让"按 vt_orderid 取最新状态"的历史断掉。

清什么（market.db，行情库）
  - klines
        删 N 天前的 1 分钟 K 线。行情可以随时重新下载，历史成交不能重造。

用法
    python cleanup_monitor.py                       # 两个库都清，保留 90 天
    python cleanup_monitor.py --dry-run             # 只统计要删多少，不碰数据（只读打开）
    python cleanup_monitor.py --days 180            # 保留 180 天
    python cleanup_monitor.py --vacuum              # 删完回收磁盘空间（需交易进程停止）
    python cleanup_monitor.py --no-market           # 只清 monitor.db
    python cleanup_monitor.py --market-db D:\\m.db   # 显式指定行情库
    python cleanup_monitor.py D:\\x\\monitor.db 30   # 兼容旧用法：位置参数

磁盘空间
    SQLite 的 DELETE **不会**把空间还给操作系统。文件变小需要 --vacuum，
    而 VACUUM 会重建整个库文件，必须拿到独占锁 —— 也就是交易进程必须停。
    建议放在周六早上（商品期货不开盘，交易进程必然没跑）。

安全
    - 只 DELETE 行，绝不 DROP TABLE
    - trades / trade_rounds / daily_pnl / contracts 不在任何清理路径里
    - 每组保底留一条（NOT IN MAX(id) GROUP BY ...）
    - 非 dry-run 会在 monitor.db 的 logs 表留一行操作记录
    - dry-run 用只读方式打开数据库，物理上不可能写
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vnpy_domestic.config import default_monitor_db_path

DEFAULT_DAYS = 90

# (表名, 时间列, 分组键, 说明) —— 删超期行，但每组保留最新一条
SNAPSHOT_TABLES = [
    ("account_history", "snapshot_time", ["account"],
     "每账户留最新 1 条"),
    ("account_position_history", "snapshot_time", ["account", "vt_symbol", "direction"],
     "每账户每合约每方向留最新 1 条"),
    ("strategy_history", "snapshot_time", ["account", "strategy"],
     "每账户每策略留最新 1 条"),
    ("settlements", "trading_day", ["account", "symbol"],
     "每账户每合约留最新 1 条"),
]

# (表名, 时间列, 说明) —— 超期就直接删，不留底
PLAIN_TABLES = [
    ("logs", "ts", "纯审计日志"),
]

# 明示不动的表（写在这里是为了让读代码的人一眼看到边界）
KEEP_FOREVER = ("orders", "trades", "trade_rounds", "daily_pnl", "contracts")


def _connect(path: Path, read_only: bool) -> sqlite3.Connection:
    if read_only:
        uri = f"file:{path.as_posix()}?mode=ro"
        return sqlite3.connect(uri, uri=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _size_mb(path: Path) -> float:
    try:
        total = path.stat().st_size
        for suffix in ("-wal", "-shm"):
            extra = Path(str(path) + suffix)
            if extra.exists():
                total += extra.stat().st_size
        return total / 1024 / 1024
    except OSError:
        return 0.0


def _prune_keep_latest(conn, table, time_col, keys, boundary, dry_run) -> int:
    """删超期行，但每组 MAX(id) 保留。返回影响的（或 dry-run 下会影响的）行数。"""
    if not _table_exists(conn, table):
        return -1
    group = ", ".join(keys)
    where = (
        f'FROM "{table}" '
        f'WHERE "{time_col}" < ? '
        f'AND id NOT IN (SELECT MAX(id) FROM "{table}" GROUP BY {group})'
    )
    if dry_run:
        return conn.execute(f"SELECT COUNT(*) {where}", (boundary,)).fetchone()[0]
    return conn.execute(f'DELETE {where}', (boundary,)).rowcount


def _prune_plain(conn, table, time_col, boundary, dry_run) -> int:
    if not _table_exists(conn, table):
        return -1
    stmt = f'FROM "{table}" WHERE "{time_col}" < ?'
    if dry_run:
        return conn.execute(f"SELECT COUNT(*) {stmt}", (boundary,)).fetchone()[0]
    return conn.execute(f'DELETE {stmt}', (boundary,)).rowcount


def clean_monitor(db_path: Path, days: int, dry_run: bool, vacuum: bool) -> dict:
    print(f"\n{'=' * 72}")
    print(f"monitor.db : {db_path}")
    print(f"保留天数   : {days} 天（早于 {_boundary(days)} 的数据）")
    print(f"模式       : {'DRY-RUN（只统计）' if dry_run else '真实删除'}")
    print(f"当前大小   : {_size_mb(db_path):.2f} MB")
    print("-" * 72)

    result = {"tables": {}, "deleted": 0, "vacuumed": False}
    before = _size_mb(db_path)
    conn = _connect(db_path, read_only=dry_run)
    try:
        for table, time_col, keys, note in SNAPSHOT_TABLES:
            n = _prune_keep_latest(conn, table, time_col, keys, _boundary(days), dry_run)
            if n < 0:
                print(f"  {table:<26} 表不存在，跳过")
                continue
            result["tables"][table] = n
            print(f"  {table:<26} {'将删' if dry_run else '已删'} {n:>7} 行   （{note}）")

        for table, time_col, note in PLAIN_TABLES:
            n = _prune_plain(conn, table, time_col, _boundary(days), dry_run)
            if n < 0:
                print(f"  {table:<26} 表不存在，跳过")
                continue
            result["tables"][table] = n
            print(f"  {table:<26} {'将删' if dry_run else '已删'} {n:>7} 行   （{note}）")

        print(f"  {'-' * 68}")
        print(f"  {'不动':<26} {', '.join(KEEP_FOREVER)}")

        if dry_run:
            total = sum(v for v in result["tables"].values() if v > 0)
            print(f"\n  DRY-RUN 合计会删 {total} 行（数据库未被修改）")
            result["deleted"] = total
            return result

        total = sum(v for v in result["tables"].values() if v > 0)
        result["deleted"] = total
        if _table_exists(conn, "logs"):
            conn.execute(
                "INSERT INTO logs (ts, level, strategy, account, message) "
                "VALUES (?, 'INFO', '', '', ?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 f"cleanup: pruned {total} rows older than {days} days"),
            )
        conn.commit()

        if vacuum:
            if total <= 0:
                print("\n  VACUUM 跳过（本次没有删除任何行）")
            else:
                try:
                    conn.execute("VACUUM")
                    result["vacuumed"] = True
                    print("\n  VACUUM 完成")
                except sqlite3.OperationalError as exc:
                    print(f"\n  VACUUM 跳过（{exc}）——交易进程还在写？")
    finally:
        conn.close()

    after = _size_mb(db_path)
    print(f"\n  大小: {before:.2f} MB -> {after:.2f} MB"
          f"{'（需 --vacuum 才会真正缩小）' if after >= before * 0.95 else ''}")
    return result


def clean_market(db_path: Path, days: int, dry_run: bool, vacuum: bool) -> dict:
    print(f"\n{'=' * 72}")
    print(f"market.db  : {db_path}")
    print(f"保留天数   : {days} 天")
    print(f"模式       : {'DRY-RUN（只统计）' if dry_run else '真实删除'}")
    print(f"当前大小   : {_size_mb(db_path):.2f} MB")
    print("-" * 72)

    result = {"tables": {}, "deleted": 0, "vacuumed": False}
    if not db_path.exists():
        print("  文件不存在，跳过")
        return result

    before = _size_mb(db_path)
    conn = _connect(db_path, read_only=dry_run)
    try:
        n = _prune_plain(conn, "klines", "datetime", _boundary(days), dry_run)
        if n < 0:
            print("  klines 表不存在，跳过")
            return result
        result["tables"]["klines"] = n
        result["deleted"] = max(n, 0)
        print(f"  {'klines':<26} {'将删' if dry_run else '已删'} {n:>7} 行   （1 分钟 K 线）")

        if dry_run:
            print("\n  DRY-RUN 结束（数据库未被修改）")
            return result

        if _table_exists(conn, "logs"):
            conn.execute(
                "INSERT INTO logs (ts, level, strategy, account, message) "
                "VALUES (?, 'INFO', '', '', ?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 f"cleanup(market): pruned {n} klines older than {days} days"),
            )
        conn.commit()

        if vacuum:
            if n <= 0:
                print("\n  VACUUM 跳过（本次没有删除任何行）")
            else:
                try:
                    conn.execute("VACUUM")
                    result["vacuumed"] = True
                    print("\n  VACUUM 完成")
                except sqlite3.OperationalError as exc:
                    print(f"\n  VACUUM 跳过（{exc}）——交易进程还在写？")
    finally:
        conn.close()

    after = _size_mb(db_path)
    print(f"\n  大小: {before:.2f} MB -> {after:.2f} MB"
          f"{'（需 --vacuum 才会真正缩小）' if after >= before * 0.95 else ''}")
    return result


_BOUNDARY_CACHE: dict[int, str] = {}


def _boundary(days: int) -> str:
    """N 天前的边界时刻（naive 北京时间字符串，与库里存的格式一致）。"""
    if days not in _BOUNDARY_CACHE:
        _BOUNDARY_CACHE[days] = (datetime.now() - timedelta(days=days)).strftime(
            "%Y-%m-%d %H:%M:%S")
    return _BOUNDARY_CACHE[days]


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="cleanup_monitor.py",
        description="按天清理 monitor.db（历史快照/日志）与 market.db（K 线），默认保留 90 天",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # 兼容旧用法：cleanup_monitor.py [db_path] [keep_days]
    ap.add_argument("legacy_db", nargs="?", help=argparse.SUPPRESS)
    ap.add_argument("legacy_days", nargs="?", type=int, help=argparse.SUPPRESS)

    ap.add_argument("--monitor-db", help="monitor.db 路径（默认取 MONITOR_DB_PATH 或项目同级目录）")
    ap.add_argument("--market-db", help="market.db 路径（默认与 monitor.db 同目录）")
    ap.add_argument("--days", type=int, help=f"保留天数（默认 {DEFAULT_DAYS}）")
    ap.add_argument("--dry-run", action="store_true", help="只统计会删多少行，不修改数据库")
    ap.add_argument("--vacuum", action="store_true", help="删完 VACUUM 回收磁盘（需交易进程停止）")
    ap.add_argument("--no-market", action="store_true", help="只清 monitor.db，不碰 market.db")
    args = ap.parse_args()

    days = args.days or args.legacy_days or DEFAULT_DAYS
    if days < 1:
        print("--days 必须 >= 1", file=sys.stderr)
        return 2

    monitor_db = Path(args.monitor_db or args.legacy_db
                      or os.getenv("MONITOR_DB_PATH") or default_monitor_db_path())
    if not monitor_db.exists():
        print(f"monitor.db 不存在：{monitor_db}", file=sys.stderr)
        print("用 --monitor-db 指定，或先设 MONITOR_DB_PATH", file=sys.stderr)
        return 2

    market_db = Path(args.market_db) if args.market_db else monitor_db.parent / "market.db"

    print("=" * 72)
    print(f"cleanup_monitor  {datetime.now():%Y-%m-%d %H:%M:%S}")
    print(f"边界：{_boundary(days)} 之前的数据")
    if args.dry_run:
        print("DRY-RUN：只读打开，不会修改任何文件")

    r1 = clean_monitor(monitor_db, days, args.dry_run, args.vacuum)
    r2 = {} if args.no_market else clean_market(market_db, days, args.dry_run, args.vacuum)

    print(f"\n{'=' * 72}")
    print("汇总")
    print(f"  monitor.db  删除 {r1.get('deleted', 0)} 行"
          f"{'，已 VACUUM' if r1.get('vacuumed') else ''}")
    if not args.no_market:
        print(f"  market.db   删除 {r2.get('deleted', 0)} 行"
              f"{'，已 VACUUM' if r2.get('vacuumed') else ''}")
    if args.dry_run:
        print("  （dry-run，以上数字均为预计值）")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
