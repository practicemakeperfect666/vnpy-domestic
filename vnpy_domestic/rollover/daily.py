"""收盘后自动更新换月复权表 + 发通知 + 记日志（交易机计划任务入口）。

做的事
------
1. 把 stdout/stderr 逐行写进两处：
   - `monitor.db` 的 `logs` 表（总日志，网页面板 `/api/logs` 直接能看到）
   - 当前账户的 `.vntrader/log/vt_YYYYMMDD.log`（和引擎日志同一个文件，格式一致）
   两处都写不进去就只有控制台输出（不另开日志文件）
2. 调用同包的 `vnpy_domestic/rollover/update.py`（增量追加，不动历史段）
3. 对比更新前后的表，组装一条摘要
4. 通过 `NotificationManager`（读 `.vntrader/secrets.yaml` 的飞书/钉钉配置）发出去
5. 透传退出码给计划任务

用法
----
    python -m vnpy_domestic.rollover.daily                  # 默认带 --skip-fresh
    python -m vnpy_domestic.rollover.daily --dry-run        # 只看不动
    python -m vnpy_domestic.rollover.daily --products IC,SM
"""
from __future__ import annotations

import os
import sys
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]      # vnpy-domestic/

TABLE = REPO_ROOT / "data" / "rollover.json"

# 监控库 logs 表里用这个 account 值区分「换月任务」和引擎/策略日志
DB_LOG_ACCOUNT = "rollover"

_CREATE_LOGS = (
    "CREATE TABLE IF NOT EXISTS logs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, ts VARCHAR(32), level VARCHAR(16), "
    "strategy VARCHAR(64), account VARCHAR(32), message VARCHAR(512))"
)


def _monitor_db_path() -> Path:
    """监控库位置：MONITOR_DB_PATH 优先，否则和引擎用同一个默认（仓库同级目录）。"""
    env = (os.getenv("MONITOR_DB_PATH") or "").strip()
    if env:
        return Path(env)
    from vnpy_domestic.config import default_monitor_db_path

    return default_monitor_db_path()


class _DbLog:
    """把每一行写进 monitor.db 的 `logs` 表（总日志）。

    换月任务是独立进程，17:30 时交易进程可能正在写同一个库：靠 WAL + busy_timeout
    错开。库不可用（还没建库 / 被锁死 / 路径不对）时**只往控制台提一句就放弃写库**，
    不另开日志文件 —— 表该更新还是要更新，日志少一路不影响结果。
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = None
        self.warned = False
        try:
            import sqlite3

            conn = sqlite3.connect(str(db_path), timeout=5.0)
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_CREATE_LOGS)
            conn.commit()
            self.conn = conn
        except Exception as exc:
            self.conn = None
            self._warn(exc)

    def _warn(self, exc: object = "") -> None:
        """库不可用时提示一次，之后静默（控制台和 .vntrader/log 还在）。"""
        if self.warned:
            return
        self.warned = True
        try:
            print(f"[log] ⚠ 监控库不可用（{self.db_path}）：{exc}；"
                  f"本次不写日志表", file=sys.stderr, flush=True)
        except Exception:
            pass

    def write(self, s: str) -> None:
        if self.conn is None:
            return

        line = s.strip()
        if not line:
            return
        try:
            level = _level_of(line)
            self.conn.execute(
                "INSERT INTO logs (ts, level, strategy, account, message) "
                "VALUES (?, ?, ?, ?, ?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 level, "", DB_LOG_ACCOUNT, line[:512]),
            )
            self.conn.commit()
        except Exception as exc:
            self.conn = None
            self._warn(exc)

    def flush(self) -> None:
        return

    def close(self) -> None:
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn = None


def _level_of(line: str) -> str:
    """粗判级别：换月任务的输出里只有"失败/错误/🚨"算 ERROR，其余都是 INFO。"""
    return "ERROR" if any(k in line for k in ("失败", "错误", "🚨")) else "INFO"


class _VnpyFileLog:
    """把每一行也写进 vnpy 自己的每日日志 `.vntrader/log/vt_YYYYMMDD.log`。

    格式和 vnpy 完全一致（vnpy/trader/logger.py 里的 loguru format）：

        2026-11-27 08:45:03.352 | INFO | MainEngine | 连接登录 -> CTP

    组件名用 `Rollover`，这样换月那几行和引擎/策略日志混在同一个文件里按时间
    排着，翻日志时不用去另一个文件里对时间。

    放在当前工作目录下的 `.vntrader`（父进程调用时 cwd 就是账户目录）；
    找不到/写不了就退到仓库根，都失败就静默跳过 —— 监控库那一路还会写。
    """

    NAME = "Rollover"

    def __init__(self):
        self.fh = None
        self.day = ""
        self.path: Path | None = None
        self._open()

    def _open(self) -> None:
        today = datetime.now().strftime("%Y%m%d")
        for base in (Path.cwd() / ".vntrader", REPO_ROOT / ".vntrader"):
            try:
                log_dir = base / "log"
                log_dir.mkdir(parents=True, exist_ok=True)
                target = log_dir / f"vt_{today}.log"
                self.fh = open(target, "a", encoding="utf-8")
                self.day, self.path = today, target
                return
            except Exception:
                continue
        self.fh = None

    def write(self, s: str) -> None:
        line = s.strip()
        if not line or self.fh is None:
            return
        now = datetime.now()
        if now.strftime("%Y%m%d") != self.day:      # 跨零点换文件（一般几秒就跑完）
            self.close()
            self._open()
            if self.fh is None:
                return
        try:
            stamp = f"{now:%Y-%m-%d %H:%M:%S}.{now.microsecond // 1000:03d}"
            self.fh.write(f"{stamp} | {_level_of(line)} | {self.NAME} | {line}\n")
            self.fh.flush()
        except Exception:
            pass

    def flush(self) -> None:
        try:
            if self.fh is not None:
                self.fh.flush()
        except Exception:
            pass

    def close(self) -> None:
        try:
            if self.fh is not None:
                self.fh.close()
        except Exception:
            pass
        self.fh = None


class _Tee:
    """把输出同时写到：控制台 + 监控库 logs 表 + .vntrader/log 每日日志。"""

    def __init__(self, stream, db_log: _DbLog, file_log: _VnpyFileLog):
        self.stream = stream
        self.db_log = db_log
        self.file_log = file_log

    def write(self, s):
        self.stream.write(s)
        self.db_log.write(s)
        self.file_log.write(s)
        return len(s)

    def flush(self):
        self.stream.flush()
        self.db_log.flush()
        self.file_log.flush()


def _table_path() -> Path:
    """本次真正读写的表：与 `update.default_table()` 同源（认 ROLLOVER_TABLE）。

    原来这里写死仓库默认路径：一旦用 ROLLOVER_TABLE / --out 指到别处，
    before/after 对比和"落后 7 天"判断看的都是另一张表，会报 nochange 或假落后。
    """
    try:
        from vnpy_domestic.rollover import update as upd

        return upd.default_table()
    except Exception:
        return TABLE


def _snapshot() -> dict:
    """取表的关键状态：data_through + 每品种段数（用于对比新增了几段）。"""
    import json

    path = _table_path()
    if not path.exists():
        return {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {
        "through": d.get("data_through"),
        "segs": {p: len(i.get("segments", [])) for p, i in d.get("products", {}).items()},
        "items": {p: i.get("segments", []) for p, i in d.get("products", {}).items()},
    }


def _diff(before: dict, after: dict) -> tuple[str, list[str]]:
    """返回 (状态, 新增换月点的可读列表)。"""
    if not before or not after:
        return "unknown", []
    if before.get("through") == after.get("through") and before["segs"] == after["segs"]:
        return "nochange", []

    added: list[str] = []
    for product, segs in after["items"].items():
        old_n = before["segs"].get(product, 0)
        for seg in segs[old_n:]:
            if len(seg) >= 3:
                added.append(f"{product} {seg[0]} {seg[1]}  factor {seg[2]:.4f}")
    return "updated", added


def _notify(text: str) -> bool:
    """尽力发一条通知；没配 webhook 就只写日志，绝不影响更新结果。

    不指定 config_path：NotificationManager 读当前账户目录的 `.vntrader/secrets.yaml`
    （存在 `.vntrader` 时不再回退仓库/家目录），
    从哪个账户目录触发就用哪个账户的机器人（实盘/模拟盘各自一个 webhook）。
    """
    try:
        from vnpy_domestic.trader.notification_manager import NotificationManager

        nm = NotificationManager()
        ok = nm.send_text(text)
        nm.close(timeout=6.0)          # 把队列里的消息发完再退出
        if not ok:
            print("[notify] ⚠ 消息未能入队（队列满或已关闭）—— 通知可能没送达", flush=True)
        return ok
    except Exception as exc:
        print(f"[notify] ⚠ 发送失败（不影响表更新）：{type(exc).__name__}: {exc}", flush=True)
        return False


RC_REASON = {
    1: "脚本异常（看日志 traceback）",
    2: "表自校验失败（RolloverTable 拒绝）",
    3: "两份表 md5 不一致",
    5: "全量保护触发（品种丢失 / 段数变少 / 历史段被改写）",
}


def _log_hint() -> str:
    """排错提示：告诉用户去两处找日志。"""
    return (f"monitor.db 的 logs 表（account={DB_LOG_ACCOUNT}）"
            f" + 账户目录 .vntrader/log/vt_YYYYMMDD.log")


def _refresh_trading_days() -> None:
    """刷新真实交易日历（`.vntrader/trading_days.csv`），供 domain.calendar 使用。

    只有**校验通过**才落盘（见 `calendar.write_calendar`）：条数不足、日期解析
    不了、或日历太旧都直接跳过。写坏一张日历比没有日历危险 —— 会把真实交易日
    判成休市，子进程就不启动了。
    """
    try:
        import akshare as ak

        # akshare 1.20.45 起 tool_trade_date_hist_sina 改名为 calendar_trade_date_hist_sina
        cal_fn = getattr(ak, "calendar_trade_date_hist_sina", None) or getattr(
            ak, "tool_trade_date_hist_sina", None)
        if cal_fn is None:
            raise RuntimeError("当前 akshare 无日历接口（新旧名都不存在）")
        df = cal_fn()
        col = "trade_date" if "trade_date" in df.columns else df.columns[0]
        dates = []
        for value in df[col]:
            try:
                dates.append(date.fromisoformat(str(value)[:10]))
            except ValueError:
                continue

        from vnpy_domestic.domain import calendar as cal

        ok = cal.write_calendar(dates)
        note = f"已更新（{len(dates)} 天）" if ok else "跳过（数据不可信/条数不足）"
        print(f"交易日历：{note}", flush=True)
        if ok and dates[-1] < date.today() + timedelta(days=30):
            # 日历只覆盖到过去/近期时，之后的日子会退化成"周一到周五都算交易日"，
            # 节假日判断形同虚设。新浪一般在本年 12 月才发布下一年的日历。
            _notify(
                f"⚠️ 交易日历只覆盖到 {dates[-1]}\n"
                f"  之后的日子按周末规则兜底，节假日判断会失效；"
                f"等交易所/新浪发布新一年日历后重跑本任务即可"
            )
    except Exception as exc:      # 网络/接口变了都不影响表更新
        print(f"交易日历：未更新（{type(exc).__name__}: {exc}）", flush=True)


def main() -> int:
    # 默认**不再带 --skip-fresh**：data_through 是全表共享的一个日期，而不同账户
    # 交易的品种不同（实盘 5 个、模拟盘 10 个）。只要有一个账户先把表推到最新，
    # --skip-fresh 就会短路掉其它账户品种的更新。17:30 收盘后多花 30~60 秒做一次
    # 12 天增量，比"表看着新、实际有品种落后"安全得多。
    # 仍然可以显式传 --skip-fresh（手动/计划任务重复触发时用）。
    args = sys.argv[1:]

    before = _snapshot()
    print(f"\n{'=' * 70}")
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 换月复权表自动更新开始")
    print(f"表: {_table_path()}")

    rc = 0
    try:
        from vnpy_domestic.rollover import update as upd

        sys.argv = ["vnpy_domestic.rollover.update", *args]
        rc = upd.main()
    except SystemExit as exc:
        rc = int(exc.code or 0)
    except Exception:
        rc = 1
        print("更新脚本异常：")
        traceback.print_exc()

    # 顺带刷新交易日历（节假日判断用）。失败/校验不过就什么都不写，
    # 绝不因为日历问题影响表更新本身。
    if rc == 0 and "--dry-run" not in args:
        _refresh_trading_days()

    after = _snapshot()
    state, added = _diff(before, after)
    if "--dry-run" in args:                     # dry-run 不落盘，不算一次更新
        state = "dryrun"
    old_t, new_t = before.get("through"), after.get("through")
    n_products = len(after.get("segs", {}))

    print(f"结果: rc={rc} state={state} data_through {old_t} -> {new_t} "
          f"品种={n_products} 新增={len(added)}")
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 结束\n")

    if rc == 0 and state == "updated" and added:
        body = "\n".join(f"  · {a}" for a in added[:12])
        more = f"\n  · …共 {len(added)} 个" if len(added) > 12 else ""
        _notify(f"📅 换月复权表已更新\n"
                f"  {old_t} → {new_t}｜品种 {n_products}\n"
                f"  新增 {len(added)} 个换月点：\n{body}{more}")
    elif rc == 0 and state == "updated":
        _notify(f"📅 换月复权表已推进\n"
                f"  {old_t} → {new_t}｜品种 {n_products}\n"
                f"  本次无新增换月点（仅数据日期前移）")
    elif rc == 0 and state == "nochange":
        _notify(f"✅ 换月复权表已是最新（{new_t}），本次无变化｜品种 {n_products}")
    elif rc == 0 and state == "unknown":
        pass                                    # skip-fresh 短路或表不存在，不打扰
    elif rc == 0:
        pass
    else:
        # 失败一定要通知：带退出码原因 + 日志路径，方便直接定位
        reason = RC_REASON.get(rc, "未知原因")
        _notify(f"🚨 换月复权表更新失败\n"
                f"  退出码 {rc}：{reason}\n"
                f"  data_through 仍为 {new_t}｜品种 {n_products}\n"
                f"  日志：{_log_hint()}")

    # 成功但表仍然落后（akshare 没数据 / 全部被跳过）：也要提醒
    if rc == 0 and new_t:
        try:
            lag = (datetime.now().date() - datetime.fromisoformat(new_t).date()).days
        except ValueError:
            lag = 0
        if lag > 7:
            _notify(f"⚠️ 换月复权表更新成功，但仍落后 {lag} 天\n"
                    f"  data_through={new_t}（今天 {datetime.now():%Y-%m-%d}）\n"
                    f"  可能 akshare 取数异常，请人工检查｜日志：{_log_hint()}")

    return rc


def cli() -> int:
    """CLI 入口：输出进控制台 + 监控库 logs 表 + .vntrader/log，退出码透传给调用方。"""
    db_log = _DbLog(_monitor_db_path())
    file_log = _VnpyFileLog()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout = _Tee(old_out, db_log, file_log)
    sys.stderr = _Tee(old_err, db_log, file_log)
    try:
        return main()
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        file_log.close()
        db_log.close()


if __name__ == "__main__":
    raise SystemExit(cli())
