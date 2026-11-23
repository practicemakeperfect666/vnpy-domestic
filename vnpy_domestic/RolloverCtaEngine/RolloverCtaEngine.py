"""RolloverCtaEngine —— vnpy CtaEngine 的实盘增强版（编排层）。

这里只做四件事：
1. 接事件（tick / order / trade / timer / account）并兜底异常；
2. 操作策略对象（init / start / stop / 切合约 / 恢复变量），只在 EventEngine 线程；
3. 维护引擎自身的映射与缓存（orderid、持仓批次、主力缓存、保证金率）；
4. 把具体动作委托给 execution / rollover / monitor / notify / datafeed。

不要在本文件里写 SQL、HTTP 请求、平仓状态机或消息模板 —— 它们各有归属模块。
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import tempfile
import threading
import time
import traceback
from collections import deque
from datetime import date, datetime
from pathlib import Path

import psutil
from vnpy.event import Event, EventEngine
from vnpy.trader.constant import Direction, Offset, Status
from vnpy.trader.engine import MainEngine
from vnpy.trader.event import EVENT_ACCOUNT, EVENT_TIMER
from vnpy.trader.object import OrderData, SubscribeRequest, TradeData
from vnpy.trader.utility import get_file_path
from vnpy_ctastrategy import CtaTemplate
from vnpy_ctastrategy.engine import CtaEngine

from vnpy_domestic.datafeed import openctp
from vnpy_domestic.datafeed import settlements as settlement_feed
from vnpy_domestic.datafeed.openctp import DEFAULT_MARGIN_RATE
from vnpy_domestic.domain import calendar, contracts, sessions
from vnpy_domestic.execution import broker, positions
from vnpy_domestic.monitor import (
    Log as MonitorLog,
)
from vnpy_domestic.monitor import (
    MonitorWriter,
    repo,
    snapshot,
)
from vnpy_domestic.monitor import (
    Order as MonitorOrder,
)
from vnpy_domestic.monitor import (
    Position as MonitorPosition,
)
from vnpy_domestic.monitor import (
    Trade as MonitorTrade,
)
from vnpy_domestic.monitor import (
    TradeRound as MonitorTradeRound,
)
from vnpy_domestic.notify import templates
from vnpy_domestic.notify.service import NotificationManager
from vnpy_domestic.pnl import metrics
from vnpy_domestic.pnl.lots import settle_close, trading_day
from vnpy_domestic.rollover import resolver
from vnpy_domestic.rollover.migration import PositionMigrator
from vnpy_domestic.rollover.resolver import MAX_TABLE_STALE_DAYS


def _atomic_write_json(path, data) -> None:
    """原子写 JSON：先写同目录临时文件再 os.replace，避免半截文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        os.replace(tmp, target)
    except Exception:
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        raise


def normalize_vt_symbol(vt_symbol: str) -> str:
    """历史入口，等价于 domain.contracts.to_ctp（其它模块仍可能 import 它）。"""
    return contracts.to_ctp(vt_symbol)


def _variety_of(vt_symbol: str) -> str:
    """历史入口，等价于 domain.contracts.variety_of。"""
    return contracts.variety_of(vt_symbol)


class RolloverCtaEngine(CtaEngine):
    """
    支持自动换月的 CTA 引擎，并集成：
    - 订单/成交实时通知（钉钉/飞书）+ 监控写库（monitor.db）
    - 每5分钟策略运行状态监控
    - 主力合约变化自动换月（持仓为0时）
    """

    def __init__(self, main_engine: MainEngine, event_engine: EventEngine) -> None:
        super().__init__(main_engine, event_engine)

        # 账户类型（real / simnow）：先确定，通知前缀和 monitor 都用它
        self.account = os.getenv("CTP_MODE", "real")
        # 初始化通知管理器；所有推送会带【实盘】/【模拟盘】前缀
        self.notify = NotificationManager(account=self.account)
        # 设置日志回调
        self.notify.set_log_callback(self.write_log)
        # 通知重入保护：发送失败会写日志，日志又触发通知，递归下去一次失败会
        # 打出几十上百个 HTTP 请求（实测 250 次后才被 RecursionError 打断）。
        self._notify_local = threading.local()

        # 发单/撤单指令时刻 + 延迟缓存（用于延迟监控）
        self.order_send_times: dict[str, datetime] = {}   # 发单指令时刻
        self.order_cancel_times: dict[str, datetime] = {}  # 撤单指令时刻
        self.order_queue_delay: dict[str, float] = {}      # 报单→入队延迟(ms)
        self.order_cancel_delay: dict[str, float] = {}     # 撤单→撤单终态延迟(ms)

        # 定时监控相关
        self.last_monitor_time: float = 0.0
        self.monitor_interval: int = 420  # 7分钟 = 420秒

        # P&L 追踪（用于平仓推送盈亏）
        self.strategy_lots: dict[
            str, list
        ] = {}  # strategy_name -> [[vol, price, day], ...]
        self.strategy_cumulative_pl: dict[str, float] = {}

        # 订单缓存（用于滑点计算）
        self.orders: dict = {}

        # 每日订单状态统计（挂撤单/未成交等；按唯一订单号记最新状态）
        self._daily_order_status: dict = {}  # vt_orderid -> 最新 status value
        self._order_stat_date: str = ""

        # NOTTRADED 通知去重（避免 CTP 重复推送刷屏）
        self._notified_nottraded: set = set()

        # CTP 连接监控（账户事件作为心跳）
        self.last_activity_time: float = time.time()
        self.disconnect_alerted: bool = False
        # 真实市场活动（收到 tick）：用于换月表“节假日不误报”，不能用启动时间
        self._last_market_activity: float = 0.0

        # 主力合约缓存 {(品种, 换月表版本): 合约代码}，进程级，子进程退出自动清空
        self._main_contract_cache: dict[tuple[str, float], str] = {}

        # 换月移仓：冻结中的策略（冻结期间 send_order 直接丢弃）
        self._migrating: set[str] = set()
        # 移仓成交后待执行的"切合约"动作队列（只由事件线程消费）。
        # 多个策略可能在同一轮换月检查里各自起线程，必须排队——单槽位会互相
        # 覆盖，导致除最后一个以外的策略永久冻结（send_order 一直被丢弃）。
        self._pending_switches: deque = deque()
        # 策略状态锁：vnpy 4.x 的 init_all_strategies 把每个 _init_strategy 提交到
        # 线程池并发执行，换月切合约会同时改 strategy_setting / symbol_strategy_map
        # 并写 JSON，必须串行化（RLock：_switch_symbol 与 sync_strategy_data 可重入）
        self._state_lock = threading.RLock()
        # 移仓线程只能“投递”停策略请求，由事件线程执行（策略对象不能跨线程操作）
        self._pending_stops: deque[str] = deque()
        # 双尺子：策略指标用复权价（tick 乘因子），下单价格再除回真实价
        self.adjust_strategy_prices: bool = \
            os.getenv("ROLLOVER_ADJUST_PRICES", "0") == "1"
        # 每日换月表更新提醒（收盘后，仅交易日；每天只提醒一次）
        self.rollover_table_remind_at: tuple[int, int] = (18, 0)
        self._table_reminded_day: date | None = None
        # 换月检查失败/换月表过期的通知去重：{品种: 已提醒日期}
        self._rollover_fail_notified: dict[str, date] = {}
        # 移仓委托超价跳数（2~3 跳基本能吃透盘口）
        self.rollover_slippage_ticks: int = int(os.getenv("ROLLOVER_SLIPPAGE_TICKS", "3"))
        # 初始化判定出的"待移仓"：{策略名: 新合约}。判定只在启动做一次，
        # 真正下单要等盘中（有行情）；执行完即出队，失败不重试。
        self._pending_rollover: dict[str, str] = {}
        # 待移仓的等待起始时间（用于“等太久”提醒）
        self._pending_waits: dict[str, float] = {}

        # 初始化时换月检查结果（用于启动汇总通知）
        self._rollover_init_results: dict[str, str] = {}

        # 策略状态发送计数（防重复追踪）
        self._status_seq: int = 0

        # 注册定时器事件（每秒触发）
        self.event_engine.register(EVENT_TIMER, self.process_timer_event)

        # 注册账户事件（用于 CTP 连接心跳检测）
        self.event_engine.register(EVENT_ACCOUNT, self._on_account_event)

        # ── 监控写库（可选：设置 MONITOR_DB_PATH 才启用，非阻塞不干扰交易） ──
        self.monitor = None
        db_path = os.getenv("MONITOR_DB_PATH")
        if db_path:
            self.monitor = MonitorWriter(db_path)

        # ── 快照缓存（浮动盈亏/保证金计算用） ──
        self.last_prices: dict = {}  # vt_symbol -> last_price
        # 结算价缓存 {(vt_symbol, 查询日): price}
        self._settle_cache: dict[tuple[str, str], float | None] = {}
        # 保证金率缓存（openctp 合约字典）：vt_symbol -> (多头率, 空头率)
        self._margin_rates: dict[str, tuple[float, float]] = {}
        # 品种兜底：品种代码 -> [(多头率, 空头率), ...]（合约不在字典时取中位数）
        self._margin_product_rates: dict[str, list[tuple[float, float]]] = {}
        self._margin_loaded_at: float = 0.0
        self._last_snapshot_time: float = 0.0
        self.snapshot_interval: int = 3  # 快照间隔（秒）
        self._accountid: str = ""
        self._last_balance: float = 0.0
        self._last_available: float = 0.0
        self._last_frozen: float = 0.0
        self._today_realized_pl: float = 0.0
        self._today_trading_day: str = ""
        self._last_intraday_time: float = 0.0
        psutil.cpu_percent(interval=None)  # 建立 CPU 采样基线，快照用非阻塞采样

    # ----------------------------------------------------------------------
    # write_log 重写：日志写文件 + 错误级日志推手机
    # ----------------------------------------------------------------------
    def write_log(self, msg: str, strategy: CtaTemplate = None) -> None:
        """重写：写日志 + 推送失败/错误级日志到手机"""
        super().write_log(msg, strategy)
        monitor = getattr(self, "monitor", None)
        if monitor:
            level = "ERROR" if ("失败" in msg or "错误" in msg) else "INFO"
            monitor.write(
                MonitorLog(
                    ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    level=level,
                    strategy=strategy.strategy_name if strategy else "",
                    account=getattr(self, "account", "real"),
                    message=msg,
                )
            )
        notify = getattr(self, "notify", None)
        in_notify_worker = bool(
            notify is not None
            and getattr(notify, "is_worker_thread", None)
            and notify.is_worker_thread()
        )
        if (
            ("失败" in msg or "错误" in msg)
            and not getattr(self._notify_local, "active", False)
            and not in_notify_worker
        ):
            # 同线程里“发送中”产生的失败日志只落库，不再触发下一轮通知；
            # 异步之后真正发送在 worker 线程，那里也要挡（否则“飞书发送失败”
            # 会被自己的日志回调再次入队，形成回环）。
            self._notify_local.active = True
            try:
                self.notify.send_text(f"⚠️ CTA 异常\n  {msg.strip()}")
            finally:
                self._notify_local.active = False


    @staticmethod
    def _holding_seconds(open_dt, close_dt) -> float | None:
        """持仓秒数（实现见 pnl.metrics）。"""
        return metrics.holding_seconds(open_dt, close_dt)


    @staticmethod
    def _fmt_holding(secs: float) -> str:
        """秒 -> 人话（实现见 pnl.metrics）。"""
        return metrics.fmt_holding(secs)


    @staticmethod
    def _lots_avg(lots) -> float:
        """剩余批次加权均价（实现见 pnl.metrics）。"""
        return metrics.lots_avg(lots)


    def _floating_entry(self, strategy: CtaTemplate, avg_price: float) -> float:
        """浮动盈亏（开仓价口径）：持仓展示、策略累计盈亏用。"""
        contract = self.main_engine.get_contract(strategy.vt_symbol)
        return metrics.floating_entry(
            strategy.pos,
            self.last_prices.get(strategy.vt_symbol),
            avg_price,
            contract.size if contract else 0,
        )


    def _floating_mtm(self, strategy: CtaTemplate, today: str) -> float:
        """浮动盈亏（逐日盯市）：权益曲线用，隔夜仓按昨结算。"""
        contract = self.main_engine.get_contract(strategy.vt_symbol)
        return metrics.floating_mtm(
            self.strategy_lots.get(strategy.strategy_name) or [],
            strategy.pos,
            self.last_prices.get(strategy.vt_symbol),
            contract.size if contract else 0,
            self._settle_of(strategy.vt_symbol, today),
            today,
        )


    def _write_position_snapshot(
        self, strategy: CtaTemplate, strategy_name: str, force: bool = False
    ) -> None:
        """成交后写策略持仓快照（细节见 monitor.snapshot）。"""
        snapshot.write_position_snapshot(self, strategy, strategy_name, force)

    def _get_rollover_table(self):
        """加载/热更新换月表（细节见 rollover.resolver）。"""
        return resolver.get_table(self)


    def _main_contract_key(self, variety: str) -> tuple[str, float]:
        """主力缓存键 = 品种 + 换月表版本（mtime）。"""
        return resolver.cache_key(self, variety)


    def _fetch_main_contract(self, variety: str) -> str | None:
        """从换月表读主力；过期/缺品种返回 None（细节见 rollover.resolver）。"""
        return resolver.fetch_main_contract(self, variety)


    def _report_rollover_failure(self, variety: str, msg: str,
                                 urgent: bool = False) -> None:
        """换月检查失败按「品种 + 自然日」去重（细节见 rollover.resolver）。"""
        resolver.report_failure(self, variety, msg, urgent)
    def _execute_rollover(self, strategy: CtaTemplate, new_vt_symbol: str) -> bool:
        """空仓换月：只切合约 + 重建策略状态（持仓换月走 _migrate_position）"""
        strategy_name = strategy.strategy_name
        old_vt_symbol = strategy.vt_symbol
        was_trading = strategy.trading

        # 先验证新合约在 CTP 中存在，不存在则跳过（不碰任何状态）
        contract = self.main_engine.get_contract(new_vt_symbol)
        if not contract:
            self.notify.send_text(
                f"⚠️ 换月失败：找不到新合约 {new_vt_symbol}\n"
                f"  策略: {strategy_name}\n"
                f"  旧合约: {old_vt_symbol}（保持不变）"
            )
            self.write_log(
                f"换月失败：找不到新合约 {new_vt_symbol}，跳过换月", strategy
            )
            return False

        self.stop_strategy(strategy_name)
        # 空仓换月：旧合约的批次已经作废（没有持仓就不该有批次）
        self.strategy_lots.pop(strategy_name, None)
        self._switch_symbol(strategy, new_vt_symbol, was_trading)
        self.write_log(
            f"策略 [{strategy_name}] 已自动换月（空仓）：{old_vt_symbol} -> {new_vt_symbol}",
            strategy,
        )
        return True

    # 换月后不应带过去的"价格类"变量（旧合约的点位挂到新合约上会立刻触发/永不触发止损）
    _PRICE_VAR_HINTS = ("price", "entry", "stop", "trail", "peak", "trough",
                        "high", "low", "atr", "boll", "kk_", "band")
    # 先把“明显不是价格”的计数器/周期/开关排除掉：老实现按子串匹配，
    # bars_since_entry（含 entry）、allow_long（含 low）、atr_period（含 atr）
    # 都会被误判成价格变量丢掉。策略也可以用类属性显式声明：
    #   rollover_keep_vars = ("...",)   # 永不丢
    #   rollover_drop_vars = ("...",)   # 换月必丢
    _NON_PRICE_HINTS = ("count", "since", "period", "window", "size", "num",
                        "index", "bars", "days", "flag", "enable", "allow_",
                        "ratio", "pct", "score")

    def _is_price_like_var(self, name: str, strategy: CtaTemplate | None = None) -> bool:
        lower = name.lower()
        keep = set(getattr(strategy, "rollover_keep_vars", ()) or ())
        drop = set(getattr(strategy, "rollover_drop_vars", ()) or ())
        if name in keep:
            return False
        if name in drop:
            return True
        if lower in ("cumulative_pl", "lots", "pos"):
            return False
        if any(hint in lower for hint in self._NON_PRICE_HINTS):
            return False
        if lower.startswith("ma") and lower[2:].isdigit():   # ma20 / ma60
            return True
        return any(hint in lower for hint in self._PRICE_VAR_HINTS)

    def _switch_symbol(self, strategy: CtaTemplate, new_vt_symbol: str,
                       was_trading: bool) -> None:
        """切 vt_symbol + 重新 on_init + 恢复变量（价格类丢弃）。"""
        with self._state_lock:
            self._switch_symbol_locked(strategy, new_vt_symbol, was_trading)

    def _switch_symbol_locked(self, strategy: CtaTemplate, new_vt_symbol: str,
                              was_trading: bool) -> None:
        strategy_name = strategy.strategy_name
        old_vt_symbol = strategy.vt_symbol

        self.strategy_setting[strategy_name]["vt_symbol"] = new_vt_symbol
        _atomic_write_json(get_file_path(self.setting_filename), self.strategy_setting)
        strategy.vt_symbol = new_vt_symbol

        contract = self.main_engine.get_contract(new_vt_symbol)
        if contract:
            req = SubscribeRequest(symbol=contract.symbol, exchange=contract.exchange)
            self.main_engine.subscribe(req, contract.gateway_name)

        if old_vt_symbol in self.symbol_strategy_map:
            strategies = self.symbol_strategy_map[old_vt_symbol]
            if strategy in strategies:
                strategies.remove(strategy)
                if not strategies:
                    del self.symbol_strategy_map[old_vt_symbol]
        self.symbol_strategy_map.setdefault(new_vt_symbol, []).append(strategy)

        strategy.inited = False
        strategy.trading = False
        self.call_strategy_func(strategy, strategy.on_init)

        data = self.strategy_data.get(strategy_name, {})
        dropped = 0
        for name in strategy.variables:
            value = data.get(name, None)
            if value is None:
                continue
            if self._is_price_like_var(name, strategy):
                dropped += 1           # 旧合约的价格类状态不带过去
                continue
            setattr(strategy, name, value)
        cum_pl = data.get("cumulative_pl")
        if cum_pl:
            self.strategy_cumulative_pl[strategy_name] = cum_pl
        strategy.inited = True

        if was_trading:
            self.start_strategy(strategy_name)
        if dropped:
            self.write_log(
                f"换月恢复变量：丢弃 {dropped} 个价格类变量（旧合约点位不适用于新合约）",
                strategy,
            )

    # ----------------------------------------------------------------------
    # 持仓换月移仓
    # ----------------------------------------------------------------------

    def _ctp_position(self, vt_symbol: str) -> tuple[float, float, float, float]:
        """(多头量, 空头量, 多头昨仓, 空头昨仓)，NET 按符号拆（见 execution.positions）。"""
        return positions.ctp_position(self.main_engine, vt_symbol)


    def _strategy_position(self, name: str) -> tuple[float, float]:
        """本策略的 (总手数, 昨仓手数)，来自 strategy_lots。"""
        return positions.strategy_position(
            self.strategy_lots.get(name) or [], calendar.trading_day(datetime.now())
        )


    def _aggressive_price(self, vt_symbol: str, direction: Direction,
                          ticks: int | None = None) -> float | None:
        """超价委托价：买=卖一+N跳、卖=买一−N跳，夹在涨跌停内。"""
        ticks = self.rollover_slippage_ticks if ticks is None else ticks
        return broker.aggressive_price(
            self.main_engine, vt_symbol, direction, ticks, self.write_log
        )


    def _send_manual(self, strategy: CtaTemplate, vt_symbol: str, direction: Direction,
                     offset: Offset, price: float, volume: float) -> str | None:
        """绕过 strategy.vt_symbol 直发订单并登记到策略映射（见 execution.broker）。"""
        return broker.send_manual(
            self, strategy, vt_symbol, direction, offset, price, volume
        )


    def _wait_traded(self, order_ids: list[str], expect: float,
                     timeout: float = 3.0) -> bool:
        """等这些订单成交到 expect 手（实现见 execution.broker）。"""
        return broker.wait_traded(self.main_engine, order_ids, expect, timeout)


    def _order_trades(self, vt_orderid: str | None, fallback_price: float,
                      fallback_volume: float) -> list[tuple[float, float]]:
        """该委托的成交明细（实现见 execution.broker）。"""
        return broker.order_trades(
            self.main_engine, vt_orderid, fallback_price, fallback_volume
        )


    def _finish_order(self, vt_orderid: str | None, expect: float,
                      timeout: float = 3.0) -> tuple[float, bool]:
        """等成交，不足则撤单并等终态（实现见 execution.broker）。

        `self._wait_traded` 显式传进去，测试可以替换轮询实现而不必真等 3 秒。
        """
        return broker.finish_order(
            self.main_engine, self._wait_traded, vt_orderid, expect, timeout,
            self.write_log,
        )


    def _ctp_avg_price(self, vt_symbol: str, direction: Direction) -> float:
        """CTP 某方向持仓的加权成本价（实现见 execution.positions）。"""
        return positions.ctp_avg_price(self.main_engine, vt_symbol, direction)


    def _subscribe_and_wait_tick(self, vt_symbol: str, timeout: float = 10.0) -> bool:
        """订阅合约并等首个 tick（实现见 execution.broker）。"""
        return broker.subscribe_and_wait_tick(
            self.main_engine, vt_symbol, timeout, self.write_log
        )

    def _migrate_position(self, strategy: CtaTemplate, new_vt_symbol: str) -> None:
        """启动移仓：在工作线程里做，事件线程必须保持空闲。

        vnpy 的 EventEngine 是单线程跑回调的，`process_order_event` 和
        `process_timer_event` 排在同一队列。如果在回调里 while+sleep 等成交，
        成交回报永远进不来，`get_order()` 不会更新 → 每腿必然超时。
        所以这里只负责起线程 + 上锁，具体流程在 `_migrate_position_worker`。
        """
        name = strategy.strategy_name
        if name in self._migrating:
            return
        self._migrating.add(name)          # 先上锁，避免下一次 timer 再起一个线程
        thread = threading.Thread(
            target=self._migrate_position_worker,
            args=(strategy, new_vt_symbol),
            name=f"rollover-{name}",
            daemon=True,
        )
        thread.start()


    def _migrate_position_worker(self, strategy: CtaTemplate, new_vt_symbol: str) -> bool:
        """持仓换月：冻结 → 撤单 → 开新 → 平旧 → 切状态，每一步都通知。

        四个步骤在 `rollover/migration.PositionMigrator` 里，这里只做编排与收尾：
        失败按“老仓动没动”分两种（阶段 A 回滚新仓 / 阶段 B 只往前补平）。

        整段包 try/finally：`plan()` 等任何未预料的异常都必须解冻策略，
        否则 `_migrating` 永久保留 → 该策略之后所有下单被丢弃，且没有告警。
        """
        name = strategy.strategy_name
        queued = False
        try:
            migrator = PositionMigrator(self)
            state = migrator.plan(strategy, new_vt_symbol)
            if state is None:
                return False

            if not state.qty:
                self.notify.send_text(templates.migration_flat(state.name, state.old))
                # 本方法跑在移仓线程里，stop/on_init/start 必须交给事件线程执行
                self._pending_switches.append({
                    "name": state.name, "new": state.new, "old": state.old,
                    "qty": 0.0, "side": "", "was_trading": state.was_trading,
                    "open_avg": 0.0, "close_fills": [],
                    "flat": True,
                })
                queued = True
                return True

            if self.main_engine.get_contract(state.new) is None:
                self.notify.send_text(
                    templates.migration_no_contract(state.name, state.old, state.new)
                )
                return False

            # 先订阅新合约并等到行情，否则拿不到盘口，一开仓就失败
            if not self._subscribe_and_wait_tick(state.new):
                self.notify.send_text(
                    templates.migration_no_tick(state.name, state.old, state.new)
                )
                self.write_log(f"移仓中止：{state.new} 无行情，未下任何单", strategy)
                return False

            self.notify.send_text(templates.migration_started(
                state.name, state.old, state.side, state.qty, state.new
            ))
            self.write_log(
                f"换月移仓开始：{state.old} -> {state.new}"
                f"（{state.side} {state.qty:g} 手）",
                strategy,
            )

            try:
                migrator.cancel_before_migrate(strategy, state)
                migrator.open_new_leg(strategy, state)
                migrator.close_old_leg(strategy, state)
            except Exception as exc:
                self.write_log(f"换月移仓失败：{exc}", strategy)

                if state.closed_old > 0:
                    # 阶段 B：老仓已经平掉一部分。回滚新仓会制造反向敞口，
                    # 所以只往前走——继续把老仓平完，平完即视为移仓成功。
                    if not migrator.close_remaining_old(strategy, state, exc):
                        return False
                else:
                    # 阶段 A：老仓一手没动，可以安全回滚新仓（按实际成交量）
                    migrator.rollback_new_leg(strategy, state, exc)
                    return False

            # 成功：只投递切换请求，由事件线程执行 stop/switch/start
            self._pending_switches.append({
                "name": state.name, "new": state.new, "old": state.old,
                "qty": state.qty, "side": state.side, "was_trading": state.was_trading,
                "open_avg": state.open_avg, "close_fills": state.close_fills,
            })
            queued = True
            self.write_log(
                f"移仓成交完成，等待切换合约：{state.old} -> {state.new}"
                f"（{state.side} {state.qty:g} 手）",
                strategy,
            )
            return True
        except Exception:
            self.write_log(
                f"换月移仓线程异常（策略已解冻）：{traceback.format_exc()}", strategy
            )
            self.notify.send_text(
                f"⚠️ 换月移仓异常（{name}），已解冻，未完成的移仓请人工核对"
            )
            return False
        finally:
            if not queued:
                self._migrating.discard(name)







    @staticmethod
    def _in_rollover_window(now: datetime | None = None) -> bool:
        """移仓只在这些连续交易窗口里做（实现见 domain.sessions）。"""
        return sessions.in_rollover_window(now)

    def _apply_pending_switch(self) -> None:
        """在**事件线程**里执行移仓后的切合约 + 解冻（由定时器调用）。

        移仓线程只负责下单和投递，绝不直接碰策略对象——vnpy 的
        `stop/on_init/start` 和 `on_bar` 必须在同一条线程上串行。
        一次只处理一个：`_switch_symbol` 里的 on_init/load_bar 可能耗时，
        多个一起做会把事件线程卡住；队列保证每个策略最终都会轮到。
        """
        if not self._pending_switches:
            return
        pending = self._pending_switches.popleft()

        name = pending["name"]
        new_vt_symbol = pending["new"]
        old_vt_symbol = pending["old"]
        strategy = self.strategies.get(name)

        try:
            if strategy is None:
                raise RuntimeError(f"策略 {name} 已不存在")
            self.stop_strategy(name)
            self._switch_symbol(strategy, new_vt_symbol, pending["was_trading"])

            # 空仓换月：新合约上本来就没有仓，旧批次作废
            if pending.get("flat"):
                self.strategy_lots.pop(name, None)
            else:
                # **按本策略移仓手数**设 pos，不能用账户总量（同合约可能还有别的策略）
                move_qty = float(pending.get("qty") or 0)
                if move_qty:
                    strategy.pos = move_qty if pending.get("side") == "多" else -move_qty

                # 移仓单不经过 orderid_strategy_map，on_trade 不会触发：
                # 必须在这里把旧腿盈亏入账，并用新合约成本重建批次。
                self._reconcile_after_rollover(strategy, pending)

                # 旧腿已按“平仓”记已实现盈亏、新腿按“新开仓”建批次；策略自己的
                # 价格类变量（entry_price / 移动止损极值）要按新腿成本重置，
                # 否则会拿旧合约的点位去算新仓位的止损。
                hook = getattr(strategy, "on_rollover_migrated", None)
                if hook and move_qty:
                    try:
                        hook(move_qty, float(pending.get("open_avg") or 0.0))
                    except Exception as exc:
                        self.write_log(
                            f"策略 {name} on_rollover_migrated 异常：{exc}", strategy
                        )

            variety = _variety_of(new_vt_symbol)
            if variety:
                self._main_contract_cache[self._main_contract_key(variety)] = (
                    new_vt_symbol.rsplit(".", 1)[0]
                )

            if pending.get("flat"):
                detail = f"  {old_vt_symbol} → {new_vt_symbol}（空仓换月）\n"
                self.write_log(
                    f"空仓换月完成：{old_vt_symbol} -> {new_vt_symbol}", strategy
                )
            else:
                detail = (
                    f"  {old_vt_symbol} {pending['side']} {pending['qty']:g} 手 → "
                    f"{new_vt_symbol} {pending['side']} {pending['qty']:g} 手\n"
                )
                self.write_log(
                    f"换月移仓完成：{old_vt_symbol} -> {new_vt_symbol}"
                    f"（{pending['side']} {pending['qty']:g} 手）",
                    strategy,
                )
            self.notify.send_text(templates.migration_switched(name, detail))
        except Exception as exc:
            self.write_log(f"移仓后切换合约失败：{exc}", strategy)
            self.notify.send_text(
                templates.migration_switch_failed(
                    name, exc, new_vt_symbol, old_vt_symbol)
            )
        finally:
            self._migrating.discard(name)

    def _request_stop(self, name: str) -> None:
        """移仓线程投递停策略请求（策略对象只能在事件线程操作）。"""
        self._pending_stops.append(name)

    def _apply_pending_stops(self) -> None:
        """在事件线程执行移仓线程投递的 stop_strategy。"""
        while self._pending_stops:
            name = self._pending_stops.popleft()
            try:
                self.stop_strategy(name)
                self.write_log(f"移仓补平未完成：已停止策略 {name}")
            except Exception as exc:
                self.write_log(f"停止策略失败（{name}）：{exc}")
                self.notify.send_text(templates.migration_stop_failed(name, exc))

    def _reconcile_after_rollover(self, strategy: CtaTemplate, pending: dict) -> None:
        """移仓后的对账（**不重复结算盈亏**）。

        移仓单现在登记在 `orderid_strategy_map` 里，旧腿平仓 / 新腿开仓都是
        成交回报时按普通开平仓记的：`strategy.pos`、`strategy_lots`、
        `strategy_cumulative_pl`、`_today_realized_pl`、`trade_rounds`、通知。
        所以这里只做三件事：
          ① 用 CTP 持仓校验手数（CTP 约 4 秒刷一次，没刷到就以成交回报为准）；
          ② 批次缺账时按 CTP 成本兜底重建；
          ③ 补写旧合约 0 手快照 + 新合约真实持仓快照，并落盘策略数据。
        """
        name = strategy.strategy_name
        old_vt_symbol = pending["old"]
        new_vt_symbol = pending["new"]
        is_long = pending["side"] == "多"
        today = trading_day(datetime.now())
        expected = float(pending.get("qty") or 0)

        long_vol, short_vol, _, _ = self._ctp_position(new_vt_symbol)
        ctp_volume = long_vol or short_vol
        lot_qty, _ = self._strategy_position(name)

        # ① 手数校验：账户总量恰好等于本策略手数时才用 CTP 对齐；
        #    否则说明同合约还有别的策略，账户总量不能拿来覆盖本策略的 pos。
        if ctp_volume and abs(ctp_volume - expected) < 1e-6:
            strategy.pos = ctp_volume if long_vol >= short_vol else -ctp_volume
        elif expected and abs(lot_qty - expected) > 1e-6:
            self.write_log(
                f"{name}：账户 {new_vt_symbol} 共 {ctp_volume:g} 手、本策略账内 "
                f"{lot_qty:g} 手（应为 {expected:g}），按策略手数记账", strategy)
            strategy.pos = expected if is_long else -expected
        elif expected and not ctp_volume:
            self.write_log(
                f"{name}：移仓后 CTP 暂未显示 {new_vt_symbol} 持仓，"
                f"以成交回报为准（策略账内 {strategy.pos:+g} 手）",
                strategy,
            )

        # ② 批次缺账兜底（正常情况不该触发：成交回报会逐笔建批次）
        #    只能拿“本策略移仓手数”对比：账户总量里可能还有同合约其它策略的仓，
        #    用账户总量覆盖会把别人的批次并进本策略（多策略同合约是支持场景）。
        lots = self.strategy_lots.get(name) or []
        lots_volume = sum(b[0] for b in lots)
        if expected and abs(lots_volume - expected) > 1e-6:
            if ctp_volume and abs(ctp_volume - expected) < 1e-6:
                avg = (
                    self._ctp_avg_price(new_vt_symbol, Direction.LONG)
                    if long_vol
                    else self._ctp_avg_price(new_vt_symbol, Direction.SHORT)
                ) or float(pending.get("open_avg") or 0.0)
                self.strategy_lots[name] = [[ctp_volume, avg, today, datetime.now()]]
                self.notify.send_text(
                    f"⚠️ {name}：移仓后批次 {lots_volume:g} 手 ≠ 预期 {expected:g} 手，"
                    f"已按 CTP 成本 {avg:.3f} 重建；请核对盈亏"
                )
            else:
                self.write_log(
                    f"{name}：移仓后批次 {lots_volume:g} 手 ≠ 预期 {expected:g} 手，"
                    f"账户 {new_vt_symbol} 共 {ctp_volume:g} 手（含其它策略），"
                    f"不用账户成本覆盖本策略批次，请核对",
                    strategy,
                )
        elif not ctp_volume and not lots_volume:
            self.strategy_lots.pop(name, None)

        filled_old = sum(v for _, _, v in (pending.get("close_fills") or []))
        if filled_old and abs(filled_old - expected) > 1e-6:
            self.write_log(
                f"{name}：移仓平旧实际成交 {filled_old:g}/{expected:g} 手，请核对",
                strategy,
            )

        # ③ 旧合约补 0 手快照：positions 表按 (strategy, vt_symbol) 取最新，
        #    不写 0 行的话换月后前端会一直显示旧合约的持仓。
        monitor = getattr(self, "monitor", None)
        if monitor:
            monitor.write(
                MonitorPosition(
                    strategy=name,
                    account=getattr(self, "account", "real"),
                    vt_symbol=old_vt_symbol,
                    direction="LONG" if is_long else "SHORT",
                    volume=0,
                    avg_price=0.0,
                    pnl=0.0,
                    trading_day=today,
                    snapshot_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )
            )
        # 新合约立刻写一条真实持仓，否则前端持仓卡要等到下一笔成交
        self._write_position_snapshot(strategy, name, force=True)

        self.sync_strategy_data(strategy)

    def _notify_pending_wait(self, name: str, new_vt_symbol: str, reason: str) -> None:
        """待移仓长期等不到条件时提醒（每 10 分钟一次），避免静默等一整晚。"""
        waits = getattr(self, "_pending_waits", None)
        if waits is None:                      # 测试里可能不走 __init__
            waits = self._pending_waits = {}
        now = time.time()
        since = waits.setdefault(name, now)
        waited = now - since
        if waited < 600:
            return
        waits[name] = now
        self.notify.send_text(
            f"⏳ {name} 还在等待移仓：{reason}（目标 {new_vt_symbol}）\n"
            f"  已等 {int(waited // 60)} 分钟；若一直等不到，考虑人工处理"
        )

    def _run_pending_rollovers(self) -> None:
        """执行初始化时判定出的待移仓（**不再重新判定主力**）。

        08:45 / 20:45 启动时市场还没开，拿不到盘口价，所以启动只判定不下单；
        等进入盘中窗口、且新合约已经有行情，才真正执行，每个策略只做一次。
        失败不重试（避免坏行情里反复下单），直接告警交人工。
        """
        if not self._pending_rollover or not self._in_rollover_window():
            return
        for name, new_vt_symbol in list(self._pending_rollover.items()):
            strategy = self.strategies.get(name)
            if strategy is None:
                self._pending_rollover.pop(name, None)
                continue
            if name in self._migrating:
                continue
            if not strategy.inited or not strategy.trading:
                continue
            if self.main_engine.get_tick(new_vt_symbol) is None:
                self._notify_pending_wait(name, new_vt_symbol, "新合约还没有行情")
                continue                       # 还没行情，下一秒再看
            self._pending_rollover.pop(name, None)
            getattr(self, "_pending_waits", {}).pop(name, None)
            self.write_log(
                f"盘中执行换月移仓：{strategy.vt_symbol} -> {new_vt_symbol}", strategy
            )
            try:
                self._migrate_position(strategy, new_vt_symbol)
            except Exception as exc:
                self.write_log(f"换月移仓启动异常（{name}）：{exc}", strategy)
                self.notify.send_text(f"⚠️ 换月移仓启动异常\n  {name}\n  {exc}")

    def _check_table_freshness(self) -> None:
        """收盘后检查换月表是否已更新到当天，没更新就提醒一次（每天一条）。

        节假日不会误报：要求"今天确实有过市场活动"（CTP 有 tick/account 事件），
        周末直接跳过。
        """
        now = datetime.now()
        if now.weekday() >= 5:                       # 周末不提醒
            return
        if (now.hour, now.minute) < self.rollover_table_remind_at:
            return
        if getattr(self, "_table_reminded_day", None) == now.date():   # 今天已经提醒过
            return
        # 今天没有真实市场活动（节假日 / 未登录）→ 不提醒
        if not self._last_market_activity:
            return
        if datetime.fromtimestamp(self._last_market_activity).date() != now.date():
            return

        try:
            table = self._get_rollover_table()
        except Exception as exc:
            self.write_log(f"换月表检查失败：{exc}")
            self.notify.send_text(f"⚠️ 换月表检查失败：{exc}")
            self._table_reminded_day = now.date()
            return

        # 只有落后超过 3 个自然日才提醒：data_through 永远是"上一个交易日"，
        # 用 `>= today` 判断会让每个交易日 15:10、每个周一、每个节后首日都误报。
        if (now.date() - table.data_through).days <= 3:
            return

        self._table_reminded_day = now.date()
        lag = (now.date() - table.data_through).days
        self.write_log(
            f"换月表未更新：data_through={table.data_through}，落后 {lag} 天",
            None,
        )
        self.notify.send_text(
            f"📅 换月表待更新\n"
            f"  当前 data_through: {table.data_through}（落后 {lag} 天）\n"
            f"  今天: {now.date()}\n"
            f"  请检查 scripts\\rollover_daily.py 是否正常运行（计划任务/守护线程）\n"
            f"  超过 {MAX_TABLE_STALE_DAYS} 天将拒绝换月（策略继续跑在老合约上）"
        )

    # ----------------------------------------------------------------------
    # CTP 连接心跳
    # ----------------------------------------------------------------------
    def _on_account_event(self, event: Event) -> None:
        """账户事件 → 连接心跳（收到 account 说明 CTP 还在线）"""
        self.last_activity_time = time.time()
        data = event.data
        self._accountid = data.accountid
        self._last_balance = data.balance
        self._last_available = getattr(data, "available", data.balance - data.frozen)
        self._last_frozen = data.frozen
        if self.disconnect_alerted:
            self.disconnect_alerted = False
            self.notify.send_text(
                f"🟢 CTP 连接已恢复 ({datetime.now().strftime('%H:%M:%S')})"
            )
            self.write_log("CTP 连接已恢复")

    def _factor_of(self, vt_symbol: str) -> float:
        """当前合约在换月表里的因子；不在主力段（或不调整）时返回 1.0。"""
        if not getattr(self, "adjust_strategy_prices", False):
            return 1.0
        variety = _variety_of(vt_symbol)
        contract = vt_symbol.rsplit(".", 1)[0].upper()
        if not variety:
            return 1.0
        try:
            segment = self._get_rollover_table().latest(variety)
        except Exception:
            return 1.0
        if segment.contract.split(".")[0].upper() != contract:
            return 1.0
        return segment.factor or 1.0

    def _adjust_tick(self, tick):
        """返回一个价格字段已乘上因子的 tick 副本（指标用复权价）。"""
        factor = self._factor_of(tick.vt_symbol)
        if factor == 1.0:
            return tick
        adjusted = copy.copy(tick)
        for name in ("last_price", "open_price", "high_price", "low_price",
                     "pre_close", "limit_up", "limit_down",
                     "bid_price_1", "bid_price_2", "bid_price_3", "bid_price_4", "bid_price_5",
                     "ask_price_1", "ask_price_2", "ask_price_3", "ask_price_4", "ask_price_5"):
            value = getattr(adjusted, name, None)
            if value:
                setattr(adjusted, name, value * factor)
        return adjusted

    def _adjust_trade(self, trade):
        """成交回报换成复权价（给策略用）。engine 自己的统计仍用原对象。"""
        factor = self._factor_of(trade.vt_symbol)
        if factor == 1.0:
            return trade
        adjusted = copy.copy(trade)
        adjusted.price = trade.price * factor
        return adjusted

    def _adjust_order(self, order):
        """委托回报换成复权价（给策略用）。"""
        factor = self._factor_of(order.vt_symbol)
        if factor == 1.0:
            return order
        adjusted = copy.copy(order)
        if order.price:
            adjusted.price = order.price * factor
        return adjusted

    def process_tick_event(self, event: Event) -> None:
        """重写：①指标用复权价（可选）②缓存最新价（快照用）。

        给策略的 tick 是复权价，策略算出来的指标/信号就不会在换月时断层；
        下单时 `send_order` 再把价格除回真实价（双尺子）。
        """
        tick = event.data
        self._last_market_activity = time.time()
        if getattr(self, "adjust_strategy_prices", False):
            adjusted = self._adjust_tick(tick)
            if adjusted is not tick:
                event = Event(event.type, adjusted)
        super().process_tick_event(event)
        if tick.last_price:
            self.last_prices[normalize_vt_symbol(tick.vt_symbol)] = tick.last_price


    def _snapshot_realtime(self) -> None:
        """定时快照：策略状态 + 系统指标 + 账户持仓（细节见 monitor.snapshot）。"""
        monitor = getattr(self, "monitor", None)
        if not monitor:
            return
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        intraday = time.time() - self._last_intraday_time >= 900
        if intraday:
            self._last_intraday_time = time.time()
        snapshot.snapshot_realtime(
            self, now, calendar.trading_day(datetime.now()), intraday
        )
        self._write_account_positions()


    def _restore_today_realized(self, day: str) -> float:
        """进程重启后把当日已实现从监控库续上（见 monitor.repo）。"""
        return repo.restore_today_realized(
            self.monitor, self.account, day, self.write_log
        )

    def _settle_of(self, vt_symbol: str, before_day: str) -> float | None:
        """取 before_day 之前最近一个交易日的结算价（见 monitor.repo）。"""
        return repo.settle_of(
            self.monitor, self.account, vt_symbol, before_day,
            self._settle_cache, self.write_log,
        )


    def _save_settlement(self, day: str, vt_symbol: str, price: float,
                         update_time: str) -> None:
        """幂等写一条结算价（见 monitor.repo）。"""
        repo.save_settlement(
            self.monitor, self.account, day, vt_symbol, price, update_time,
            self._settle_cache, self.write_log,
        )



    def _settlement_symbols(self, day: str) -> set:
        """某交易日已经写过结算价的合约集合（见 monitor.repo）。"""
        return repo.settlement_symbols(self.monitor, self.account, day, self.write_log)


    def _previous_weekday(self, day: str) -> str:
        """前一个工作日（实现见 domain.calendar）。"""
        return calendar.prev_weekday(day)


    def _fetch_markets(self, day: str, targets: set, fetcher=None) -> dict:
        """按交易所取结算价（实现见 datafeed.settlements）。"""
        return settlement_feed.fetch_markets(day, targets, fetcher, self.write_log)

    def sync_settlements_from_api(self, fetcher=None) -> dict:
        """启动时取上一交易日的结算价（交易所日线），写库并推送手机。

        已有数据就跳过（一天只拉一次、只推一次）。fetcher 仅供测试注入。
        """
        result = {"day": "", "saved": [], "skipped": False}
        monitor = getattr(self, "monitor", None)
        if not monitor:
            return result

        today = trading_day(datetime.now())
        targets = {s.vt_symbol for s in self.strategies.values()}
        if not targets:
            return result

        day = self._previous_weekday(today)
        for _ in range(3):
            missing = targets - self._settlement_symbols(day)
            if not missing:
                result["day"] = day
                result["skipped"] = True
                self.write_log(f"结算价已就绪（{day}），无需拉取")
                return result

            official = self._fetch_markets(day, missing, fetcher)
            if not official:
                day = self._previous_weekday(day)
                continue

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for vt, price in official.items():
                self._save_settlement(day, vt, price, now)
                # 启动瞬间可能已经缓存过 None，这里覆盖掉
                self._settle_cache[(vt, today)] = price
                result["saved"].append((vt, price))
            result["day"] = day

            self.write_log(
                f"结算价已更新（{day}）："
                + "、".join(f"{vt} {price:.2f}" for vt, price in result["saved"])
            )
            # 一个合约可能对应多个策略（一对多），打印时带上
            owners: dict[str, list] = {}
            for name, strategy in self.strategies.items():
                owners.setdefault(strategy.vt_symbol, []).append(name)

            lines = [f"📐 结算价（交易日 {day}）", f"⏱ 拉取于 {now}"]
            for vt, price in result["saved"]:
                names = owners.get(vt) or []
                tag = "、".join(names) if names else "无策略（历史/残仓）"
                lines.append(f"  {vt}  {price:.2f}  [{tag}]")
            self.notify.send_text("\n".join(lines))
            return result

        # 措辞避开“失败/错误”：write_log 会把这两类字样推到手机，
        # 而“结算价没取到”是已知的降级路径（按开仓价兜底），不该半夜刷屏。
        self.write_log(f"未取到结算价（{today} 之前 3 个工作日都没有数据），按开仓价兜底")
        return result

    # ----------------------------------------------------------------------
    # 保证金率（openctp 合约字典）
    # ----------------------------------------------------------------------


    def sync_margin_rates(self, fetcher=None) -> dict:
        """启动时加载 openctp 保证金率（按合约，缺失时用品种中位数）。

        只影响账户卡的保证金估算和 contracts.margin_rate，不参与交易/风控。
        失败不阻塞启动：保留已有缓存；从未加载成功时按 DEFAULT_MARGIN_RATE 估算。
        fetcher 仅供测试注入，返回 openctp 的 data 列表。
        """
        try:
            data = fetcher() if fetcher else openctp.fetch_instruments()
        except Exception as exc:
            self.write_log(
                f"openctp 保证金率加载失败（账户保证金按 "
                f"{DEFAULT_MARGIN_RATE:.0%} 兜底）：{exc}"
            )
            return {"contracts": 0, "products": 0, "error": str(exc)}

        rates, products = openctp.parse_rates(data)
        if not rates:
            self.write_log("openctp 保证金率解析为空，沿用兜底费率")
            return {"contracts": 0, "products": 0, "error": "empty"}

        self._margin_rates = rates
        self._margin_product_rates = products
        self._margin_loaded_at = time.time()
        self.write_log(
            f"openctp 保证金率已加载：{len(rates)} 个合约 / {len(products)} 个品种"
        )

        # 让前端合约卡立刻有值，不用等下一轮 5 分钟监控
        monitor = getattr(self, "monitor", None)
        if monitor:
            for strategy in list(getattr(self, "strategies", {}).values()):
                self._write_contract(strategy.vt_symbol)
        return {"contracts": len(rates), "products": len(products)}


    def _margin_rate_of(self, vt_symbol: str, direction=None) -> float | None:
        """取合约保证金率，缺失按品种中位数（实现见 datafeed.openctp）。"""
        return openctp.margin_rate_of(
            self._margin_rates, self._margin_product_rates, vt_symbol, direction
        )


    def _write_account_positions(self) -> None:
        """写账户级持仓/资金快照（细节见 monitor.snapshot）。"""
        monitor = getattr(self, "monitor", None)
        if not monitor:
            return
        today = calendar.trading_day(datetime.now())
        if self._today_trading_day != today:
            self._today_trading_day = today
            self._today_realized_pl = self._restore_today_realized(today)
        snapshot.write_account_positions(
            self,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            self._today_realized_pl,
            DEFAULT_MARGIN_RATE,
        )
    def send_order(
        self, strategy, direction, offset, price, volume, stop, lock, net
    ) -> list:
        # 正在换月移仓：策略自己的下单全部丢弃（迁移单走 _send_manual 旁路）
        if getattr(strategy, "strategy_name", "") in self._migrating:
            self.write_log(
                f"策略 [{strategy.strategy_name}] 正在换月移仓，忽略下单 "
                f"{direction.value} {offset.value} {volume}@{price}",
                strategy,
            )
            return []
        # 双尺子：策略在复权价空间算指标/挂价，下单前换回真实价并落到 tick 网格
        factor = self._factor_of(strategy.vt_symbol)
        if factor != 1.0 and price:
            contract = self.main_engine.get_contract(strategy.vt_symbol)
            tick_size = getattr(contract, "pricetick", 0) or 0
            if tick_size:
                price = round(price / factor / tick_size) * tick_size
        send_time = datetime.now()
        plan = self._split_close_plan(strategy, offset, volume, stop, net)
        vt_orderids: list = []
        for order_offset, order_volume in plan:
            vt_orderids.extend(
                super().send_order(
                    strategy, direction, order_offset, price, order_volume,
                    stop, lock, net,
                ) or []
            )
        for vid in vt_orderids:
            self.order_send_times[vid] = send_time
        return vt_orderids

    def _split_close_plan(self, strategy, offset, volume, stop, net
                          ) -> list[tuple[Offset, float]]:
        """SHFE/INE 的 Offset.CLOSE 拆成平昨/平今，其它交易所原样返回。

        CTP 的 Offset.CLOSE 在上期/能源中心只表示“平昨”，当日开的仓用它会被拒；
        按本策略批次把 volume 拆成 CLOSEYESTERDAY + CLOSETODAY。批次不足时保持
        CLOSE（交给柜台/人工），不猜账户总量，避免平掉别的策略的仓。
        """
        if offset != Offset.CLOSE or stop or net:
            return [(offset, volume)]
        contract = self.main_engine.get_contract(strategy.vt_symbol)
        if not contract:
            return [(offset, volume)]
        exchange = getattr(contract.exchange, "value", str(contract.exchange))
        if exchange.upper() not in positions.SPLIT_OFFSET_EXCHANGES:
            return [(offset, volume)]
        lots = self.strategy_lots.get(strategy.strategy_name) or []
        total, yesterday = positions.strategy_position(
            lots, trading_day(datetime.now())
        )
        if total + 1e-6 < volume:
            return [(offset, volume)]
        yesterday = min(yesterday, volume)
        today = volume - yesterday
        plan: list[tuple[Offset, float]] = []
        if yesterday > 0:
            plan.append((Offset.CLOSEYESTERDAY, yesterday))
        if today > 0:
            plan.append((Offset.CLOSETODAY, today))
        return plan or [(offset, volume)]

    def cancel_order(self, strategy, vt_orderid: str) -> None:
        self.order_cancel_times[vt_orderid] = datetime.now()
        super().cancel_order(strategy, vt_orderid)

    # 订单 / 成交事件（通知 + 监控写库）
    # ----------------------------------------------------------------------
    def process_order_event(self, event: Event) -> None:
        """兜底：单个事件处理出错也不能让事件线程死掉。"""
        try:
            self._handle_order_event(event)
        except Exception:
            self.write_log(
                f"委托事件处理错误（已捕获，事件线程继续）：{traceback.format_exc()}"
            )

    def _handle_order_event(self, event: Event) -> None:
        # 双尺子：交给基类（会转给策略 on_order）的是复权价副本，
        # 下面 engine 自己的滑点/通知统计仍用原始真实价对象
        real_order: OrderData = event.data
        if getattr(self, "adjust_strategy_prices", False):
            adjusted = self._adjust_order(real_order)
            if adjusted is not real_order:
                event = Event(event.type, adjusted)
        super().process_order_event(event)
        self.last_activity_time = time.time()

        order: OrderData = real_order
        # 缓存订单用于滑点计算
        self.orders[order.vt_orderid] = order

        strategy = self.orderid_strategy_map.get(order.vt_orderid, None)
        if not strategy:
            return

        strategy_name = strategy.strategy_name

        # ── 每日订单状态统计（每单只记最新状态，见 get_daily_order_stats）──
        self._daily_order_status[order.vt_orderid] = order.status.value

        # ── 延迟：报单→入队 / 撤单→撤单终态（首次到达对应状态时计算并缓存） ──
        # 入队延迟 = 发单 → 网关首次回报。立即成交的单直接 ALLTRADED、不经过
        # NOTTRADED，故以"非 SUBMITTING"作为入队标志，而非 NOTTRADED。
        if order.vt_orderid not in self.order_queue_delay and order.status != Status.SUBMITTING:
            send_time = self.order_send_times.get(order.vt_orderid)
            self.order_queue_delay[order.vt_orderid] = (
                round((datetime.now() - send_time).total_seconds() * 1000, 0)
                if send_time
                else 0.0
            )
        if order.status == Status.CANCELLED and order.vt_orderid not in self.order_cancel_delay:
            cancel_time = self.order_cancel_times.get(order.vt_orderid)
            self.order_cancel_delay[order.vt_orderid] = (
                round((datetime.now() - cancel_time).total_seconds() * 1000, 0)
                if cancel_time
                else 0.0
            )

        # ── 监控写库：订单 ──
        monitor = getattr(self, "monitor", None)
        if monitor:
            monitor.write(
                MonitorOrder(
                    vt_orderid=order.vt_orderid,
                    strategy=strategy_name,
                    account=getattr(self, "account", "real"),
                    symbol=order.symbol,
                    exchange=order.exchange.value,
                    direction=order.direction.name,
                    offset=order.offset.name,
                    price=order.price,
                    volume=order.volume,
                    traded=order.traded,
                    status=order.status.name,
                    submit_time=str(order.datetime),
                    queue_delay_ms=self.order_queue_delay.get(order.vt_orderid, 0.0),
                    cancel_delay_ms=self.order_cancel_delay.get(order.vt_orderid, 0.0),
                )
            )

        # ── 通知：rejected + 平仓未成交推手机 ──
        if order.status == Status.REJECTED:
            self.notify.send_text(
                f"❌ 订单被拒\n"
                f"  策略: {strategy_name}\n"
                f"  合约: {order.symbol}\n"
                f"  方向: {order.direction.value} {order.offset.value}\n"
                f"  价格: {order.price:.2f}  数量: {order.volume}\n"
                f"  时间: {order.datetime}"
            )
            self.write_log(
                f"订单被拒 {strategy_name} {order.vt_symbol} price={order.price}"
            )
        elif order.status == Status.NOTTRADED:
            if order.vt_orderid not in self._notified_nottraded:
                self._notified_nottraded.add(order.vt_orderid)
                label = (
                    "平仓单"
                    if order.offset
                    in (Offset.CLOSE, Offset.CLOSETODAY, Offset.CLOSEYESTERDAY)
                    else "开仓单"
                )
                notify_text = (
                    f"⚠️ {label}未成交\n"
                    f"  策略: {strategy_name}\n"
                    f"  合约: {order.symbol}\n"
                    f"  方向: {order.direction.value} {order.offset.value}\n"
                    f"  价格: {order.price:.2f}  数量: {order.volume}"
                )
                # 平仓单：加预估盈亏（挂单价 vs 开仓成本价）
                if label == "平仓单":
                    lots = self.strategy_lots.get(strategy_name)
                    if lots:
                        avg_price = lots[0][1]  # FIFO 队头成本
                        direction_mult = -1 if order.direction == Direction.LONG else 1
                        est_pl = (
                            (order.price - avg_price) * order.volume * direction_mult
                        )
                        contract = self.main_engine.get_contract(order.vt_symbol)
                        size = contract.size if contract else 0
                        notify_text += f"\n  预估盈亏: {est_pl * size:+.2f} 元"
                self.notify.send_text(notify_text)
        elif order.status == Status.CANCELLED:
            self.notify.send_text(
                f"🟡 订单已撤销\n"
                f"  策略: {strategy_name}\n"
                f"  合约: {order.symbol}\n"
                f"  方向: {order.direction.value} {order.offset.value}\n"
                f"  价格: {order.price:.2f}  数量: {order.volume}"
            )
            self.write_log(
                f"订单撤销 {strategy_name} {order.vt_symbol} price={order.price}"
            )
        else:
            self.write_log(
                f"订单更新 {strategy_name} {order.symbol} "
                f"{order.direction.value} {order.offset.value} "
                f"price={order.price} vol={order.volume} "
                f"traded={order.traded} status={order.status.value}"
            )

        # 终态订单（撤单/拒单）无成交，清理缓存防内存泄漏
        if order.status in (Status.REJECTED, Status.CANCELLED):
            self._cleanup_order_cache(order.vt_orderid)

    def process_trade_event(self, event: Event) -> None:
        """兜底：单个事件处理出错也不能让事件线程死掉。"""
        try:
            self._handle_trade_event(event)
        except Exception:
            self.write_log(
                f"成交事件处理错误（已捕获，事件线程继续）：{traceback.format_exc()}"
            )

    def _handle_trade_event(self, event: Event) -> None:
        trade: TradeData = event.data
        if trade.vt_tradeid in self.vt_tradeids:
            return
        self.vt_tradeids.add(trade.vt_tradeid)
        self.last_activity_time = time.time()

        strategy = self.orderid_strategy_map.get(trade.vt_orderid, None)
        if not strategy:
            return

        strategy_name = strategy.strategy_name

        # 清理 NOTTRADED 通知记录
        self._notified_nottraded.discard(trade.vt_orderid)

        # 更新持仓
        if trade.direction == Direction.LONG:
            strategy.pos += trade.volume
        else:
            strategy.pos -= trade.volume

        self.put_strategy_event(strategy)

        # ── 滑点计算 ──
        slippage = 0.0
        order = self.orders.get(trade.vt_orderid)
        if order and order.price > 0:
            if trade.direction == Direction.LONG:
                slippage = trade.price - order.price
            else:
                slippage = order.price - trade.price

        # ── P&L 追踪（批次队列按交易所规则匹配）──
        pl = 0.0
        pl_amount = 0.0
        size = 0.0
        batch_details: list = []      # 平仓时 settle_close 返回的逐批配对明细
        if trade.offset == Offset.OPEN:
            lots = self.strategy_lots.setdefault(strategy_name, [])
            lots.append(
                [
                    trade.volume,
                    trade.price,
                    trading_day(trade.datetime),
                    trade.datetime,
                ]
            )
        else:
            lots = self.strategy_lots.get(strategy_name)
            if not lots:
                self.write_log(
                    f"平仓无批次记录：{trade.vt_symbol} 成交 {trade.volume:g} 手，"
                    f"盈亏按 0 计（检查 strategy_lots 是否丢失）",
                    strategy,
                )
            if lots:
                lots_before = sum(float(b[0]) for b in lots)
                direction_mult = 1 if trade.direction == Direction.SHORT else -1
                today = trading_day(trade.datetime)
                # 逐日盯市：隔日仓成本基准 = 前一交易日结算价（settlements 表）
                prev_settle = self._settle_of(trade.vt_symbol, today)
                if prev_settle is None:
                    # 还没写过结算价（首次上线/漏写）：整仓都是昨仓时退用 CTP 成本价
                    hold_direction = (
                        Direction.LONG if direction_mult == 1 else Direction.SHORT
                    )
                    for pos in self.main_engine.get_all_positions():
                        if pos.vt_symbol != trade.vt_symbol:
                            continue
                        if (
                            pos.direction in (Direction.NET, hold_direction)
                            and pos.yd_volume > 0
                            and pos.yd_volume == pos.volume
                        ):
                            prev_settle = pos.price
                            break
                pl, details = settle_close(
                    lots,
                    trade.exchange,
                    trade.offset,
                    trade.volume,
                    today,
                    trade.price,
                    direction_mult,
                    prev_settle=prev_settle,
                    with_details=True,
                )
                batch_details = details or []
                consumed = lots_before - sum(float(b[0]) for b in lots)
                if consumed + 1e-6 < trade.volume:
                    self.write_log(
                        f"平仓批次不足：{trade.vt_symbol} 成交 {trade.volume:g} 手，"
                        f"批次只扣了 {consumed:g} 手"
                        f"（检查交易所平今/平昨或批次丢失）",
                        strategy,
                    )
                # 点·手 → 元（乘合约乘数 size），与浮动盈亏/账户权益口径对齐
                contract = self.main_engine.get_contract(trade.vt_symbol)
                size = contract.size if contract else 0
                if not size:
                    self.write_log(
                        f"找不到合约 {trade.vt_symbol}，平仓盈亏按 0 计", strategy
                    )
                pl_amount = pl * size
                self.strategy_cumulative_pl[strategy_name] = (
                    self.strategy_cumulative_pl.get(strategy_name, 0) + pl_amount
                )
                self._today_realized_pl += pl_amount

                # ── 监控写库：平仓配对 trade_rounds ──
                monitor = getattr(self, "monitor", None)
                if monitor and details:
                    direction_str = "LONG" if direction_mult == 1 else "SHORT"
                    close_dt = trade.datetime
                    if close_dt is not None and close_dt.tzinfo is not None:
                        close_dt = close_dt.astimezone().replace(tzinfo=None)
                    account = getattr(self, "account", "real")
                    for vol, entry_price, _day, pair_pl, open_dt in details:
                        holding = 0.0
                        if open_dt is not None and close_dt is not None:
                            od = open_dt
                            if od.tzinfo is not None:
                                od = od.astimezone().replace(tzinfo=None)
                            holding = round((close_dt - od).total_seconds(), 0)
                        monitor.write(
                            MonitorTradeRound(
                                strategy=strategy_name,
                                symbol=trade.symbol,
                                exchange=trade.exchange.value,
                                account=account,
                                direction=direction_str,
                                entry_price=round(entry_price, 2),
                                exit_price=round(trade.price, 2),
                                volume=vol,
                                pnl=round(pair_pl * size, 2),
                                holding_seconds=holding,
                                open_time=str(_day),
                                close_time=str(close_dt) if close_dt else "",
                                trading_day=today,
                            )
                        )

        # ── 本地日志 ──
        if slippage != 0:
            self.write_log(
                f"成交 {strategy_name} {trade.symbol} "
                f"{trade.direction.value} vol={trade.volume} "
                f"price={trade.price:.2f} "
                f"slippage={slippage:+.2f}"
            )

        # 双尺子：策略的 on_bar 是复权价，on_trade 也必须同尺子，否则会算出假盈利
        self.call_strategy_func(strategy, strategy.on_trade, self._adjust_trade(trade))

        # ── 开平仓通知（on_trade 之后，pos 已更新） ──
        # 移仓单（reference="rollover"）走同一套记账，只是文案上区分一下
        is_rollover = order is not None and order.reference == "rollover"
        if trade.offset == Offset.OPEN:
            pos_str = f"{strategy.pos:+g}"
            self.notify.send_text(
                f"{'🔁 移仓开仓' if is_rollover else '🟢 开仓'}\n"
                f"  策略: {strategy_name}\n"
                f"  合约: {trade.symbol}\n"
                f"  方向: {trade.direction.value}\n"
                f"  价格: {trade.price:.2f}  数量: {trade.volume}\n"
                f"  持仓: {pos_str}"
            )
        elif trade.offset in (Offset.CLOSE, Offset.CLOSETODAY, Offset.CLOSEYESTERDAY):
            notify_text = (
                f"{'🔁 移仓平仓' if is_rollover else '🔴 平仓'}\n"
                f"  策略: {strategy_name}\n"
                f"  合约: {trade.symbol}\n"
                f"  平仓价: {trade.price:.2f}  数量: {trade.volume}"
            )
            # 把配对的**开仓批次**一起贴出来：手数 / 开仓价 / 开仓时间 / 持有时间 / 该批盈亏
            if batch_details:
                notify_text += "\n  对应开仓:"
                for vol, entry_price, _day, pair_pl, open_dt in batch_details:
                    seg = f"\n    · {vol:g} 手 @ {entry_price:.2f}"
                    if open_dt is not None:
                        try:
                            seg += f"  开于 {open_dt:%m-%d %H:%M}"
                        except (TypeError, ValueError):
                            pass
                        secs = self._holding_seconds(open_dt, trade.datetime)
                        if secs is not None:
                            seg += f"  持有 {self._fmt_holding(secs)}"
                    if size:
                        seg += f"  盈亏 {pair_pl * size:+.2f}"
                    notify_text += seg
            if pl_amount != 0:
                notify_text += f"\n  本次盈亏: {pl_amount:+.2f} 元"
            cum_pl = self.strategy_cumulative_pl.get(strategy_name)
            if cum_pl:
                notify_text += f"\n  累计盈亏: {cum_pl:+.2f} 元"
            self.notify.send_text(notify_text)

        self.sync_strategy_data(strategy)

        # ── 监控写库：成交 ──
        monitor = getattr(self, "monitor", None)
        if monitor:
            monitor.write(
                MonitorTrade(
                    vt_tradeid=trade.vt_tradeid,
                    vt_orderid=trade.vt_orderid,
                    strategy=strategy_name,
                    account=getattr(self, "account", "real"),
                    symbol=trade.symbol,
                    exchange=trade.exchange.value,
                    price=trade.price,
                    volume=trade.volume,
                    slippage=round(slippage, 2),
                    trade_time=str(trade.datetime),
                )
            )

        # ── 持仓快照（每次成交后写库）──
        self._write_position_snapshot(strategy, strategy_name)

        # 订单全部成交后清理缓存，防内存泄漏（撤单/拒单在 process_order_event 清理）
        if order is not None and order.status == Status.ALLTRADED:
            self._cleanup_order_cache(trade.vt_orderid)

    # ----------------------------------------------------------------------
    # 定时监控（每5分钟，自动提取策略状态，合并分批发送）
    # ----------------------------------------------------------------------
    def process_timer_event(self, event: Event) -> None:
        """兜底：单个事件处理出错也不能让事件线程死掉。"""
        try:
            self._handle_timer_event(event)
        except Exception:
            self.write_log(
                f"定时器处理错误（已捕获，事件线程继续）：{traceback.format_exc()}"
            )

    def _handle_timer_event(self, event: Event) -> None:
        """定时器事件：断连检测（每秒）+ 状态监控（每5分钟）"""
        current_time = time.time()

        # ── CTP 断连检测（每秒检查；恢复由 _on_account_event 处理） ──
        if not self.disconnect_alerted and current_time - self.last_activity_time > 120:
            self.disconnect_alerted = True
            self.notify.send_text(
                f"🔴 CTP 连接异常！已 {int(current_time - self.last_activity_time)} 秒无数据"
            )
            self.write_log(
                f"CTP 连接异常告警：{int(current_time - self.last_activity_time)}s 无活动"
            )

        # ── 快照：账户 + 持仓浮动盈亏 ──
        if current_time - self._last_snapshot_time >= self.snapshot_interval:
            self._last_snapshot_time = current_time
            self._snapshot_realtime()

        # ── 盘中执行启动时判定出的待移仓（每策略只执行一次）──
        self._run_pending_rollovers()

        # ── 换月表更新提醒（收盘后每天一次）──
        self._check_table_freshness()

        # ── 消费移仓线程投递的切换请求（必须在事件线程执行）──
        self._apply_pending_switch()
        # ── 执行移仓线程投递的“停策略”请求（补平失败时人工接管）──
        self._apply_pending_stops()

        # ── 策略监控 ──
        if current_time - self.last_monitor_time < self.monitor_interval:
            return
        self.last_monitor_time = current_time

        # ── 监控写库：K线/合约（策略状态 + 系统指标已移至快照）──
        monitor = getattr(self, "monitor", None)
        if monitor:
            for name, s in self.strategies.items():
                self._attach_kline_writer(s)
                self._write_contract(s.vt_symbol)

        messages = []
        for strategy_name, strategy in self.strategies.items():
            if not strategy.inited or not strategy.trading:
                continue

            # 优先使用策略自定义的监控消息
            if hasattr(strategy, "get_monitor_message") and callable(
                strategy.get_monitor_message
            ):
                try:
                    custom_msg = strategy.get_monitor_message()
                    if custom_msg:
                        messages.append(custom_msg)
                        continue
                except Exception as e:
                    self.write_log(f"获取策略 {strategy_name} 自定义消息失败: {e}")

            # 自动生成消息
            lines = [
                f"▸ {strategy.__class__.__name__}  ({strategy_name})",
                f"  合约: {strategy.vt_symbol}  |  持仓: {strategy.pos:+g}",
            ]

            # BarGenerator 状态
            if hasattr(strategy, "bg") and strategy.bg is not None:
                bg = strategy.bg
                clz = bg.__class__.__name__
                win = getattr(bg, "window", 0)
                if hasattr(bg, "enable_trading_filter"):
                    lines.append(f"  K线: {clz}  |  window={win}  |  时段过滤=开启")
                else:
                    lines.append(f"  K线: {clz}  |  window={win}")

            # ArrayManager 状态
            if hasattr(strategy, "am") and strategy.am is not None:
                am = strategy.am
                lines.append(f"  缓存: {am.count}/{am.size}  |  ready={am.inited}")

            # SaveStrategy 无 ArrayManager，显示 bar_count
            if hasattr(strategy, "bar_count") and not (
                hasattr(strategy, "am") and strategy.am is not None
            ):
                lines.append(f"  已保存: {strategy.bar_count} 条Bar")

            # 策略关键变量（过滤引擎状态字段）
            _engine_vars = {"inited", "trading", "pos"}
            values = []
            for name in strategy.parameters + strategy.variables:
                if name in _engine_vars:
                    continue
                value = getattr(strategy, name, None)
                if value is not None:
                    if isinstance(value, float):
                        values.append(f"{name}={value:.2f}")
                    else:
                        values.append(f"{name}={value}")
            if values:
                lines.append(f"  {'  '.join(values)}")

            messages.append("\n".join(lines))

        if not messages:
            return

        # 分批发送
        MAX_LEN = 5000
        separator = "\n\n"
        timestamp = datetime.now().strftime("%H:%M:%S")
        header = f"📊 策略状态 ({timestamp})"

        batches: list[list[str]] = []
        current_batch: list[str] = []
        current_len = len(header)

        for msg in messages:
            add_len = len(separator) + len(msg) if current_batch else len(msg)
            if current_len + add_len <= MAX_LEN:
                current_batch.append(msg)
                current_len += add_len
            else:
                batches.append(current_batch)
                current_batch = [msg]
                current_len = len(header) + len(msg)
        if current_batch:
            batches.append(current_batch)

        total = len(batches)
        self._status_seq += 1
        for idx, batch in enumerate(batches, start=1):
            self.notify.send_status_summary(batch, total, idx, seq=self._status_seq)


    def send_daily_pl_summary(self) -> None:
        """收盘退出前发送当日盈亏汇总（已实现盈亏，元）。"""
        lines = []
        total = 0.0
        for name, strategy in self.strategies.items():
            # strategy_cumulative_pl 在平仓累加时已乘 size，直接是元
            pl_amount = self.strategy_cumulative_pl.get(name, 0) or 0
            if pl_amount == 0 and strategy.pos == 0:
                continue
            total += pl_amount
            lines.append(
                templates.daily_pl_line(name, strategy.vt_symbol, pl_amount, strategy.pos)
            )
        self.notify.send_text(templates.daily_pl_summary(lines, total))


    def _mark_stale_orders(self) -> None:
        """把本账户所有未成交挂单标记为已撤销（见 monitor.repo）。"""
        repo.mark_stale_orders(self.monitor, self.account, self.write_log)

    def reset_daily_pl(self) -> None:
        """把当日累计盈亏落库并归零（每次退出都会调用，不保证只调一次）。

        同一个交易日可能被调多次：夜盘 23:05 退出（交易日=次日）与次日 15:01
        退出（同一交易日）。所以写入按 (trading_day, strategy, account) 做
        **累加 upsert**，否则同一交易日会被拆成两行。

        盘中手动停止（14:00 之类）也会走到这里：写当天那一行并归零，累计盈亏
        不会串到下一个交易日。
        """
        monitor = getattr(self, "monitor", None)
        day = trading_day(datetime.now())
        if monitor:
            account = getattr(self, "account", "real")
            for name in self.strategies:
                realized = self.strategy_cumulative_pl.get(name, 0) or 0
                self._add_daily_pnl(monitor, day, name, account, realized)
        for name in self.strategies:
            self.strategy_cumulative_pl[name] = 0.0


    def close(self) -> None:
        """引擎关闭：停策略 + 刷完监控写库队列（否则最后一批行会丢）。"""
        try:
            super().close()
        finally:
            monitor = getattr(self, "monitor", None)
            if monitor:
                try:
                    monitor.close()
                finally:
                    self.monitor = None

    def _add_daily_pnl(self, monitor, day: str, name: str, account: str,
                       realized: float) -> None:
        """daily_pnl 累加写（见 monitor.repo）。"""
        repo.add_daily_pnl(monitor, day, name, account, realized, self.write_log)


    def _write_contract(self, vt_symbol: str) -> None:
        """Upsert 合约规格（细节见 monitor.snapshot）。"""
        monitor = getattr(self, "monitor", None)
        if not monitor:
            return
        contract = self.main_engine.get_contract(vt_symbol)
        if not contract:
            return
        snapshot.write_contract(
            monitor,
            contract,
            vt_symbol,
            self._margin_rate_of(vt_symbol, Direction.LONG),
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )


    def _write_kline(self, bar) -> None:
        """BarGenerator 合成 1min bar 时写 K 线（细节见 monitor.snapshot）。"""
        snapshot.write_kline(getattr(self, "monitor", None), self.account, bar)


    def _attach_kline_writer(self, strategy: CtaTemplate) -> None:
        """给策略的 BarGenerator 挂 K 线写库回调（幂等）。"""
        snapshot.attach_kline_writer(strategy, self._write_kline)
    def sync_strategy_data(self, strategy: CtaTemplate) -> None:
        """重写：持久化策略变量 + 引擎持仓批次 + 累计盈亏（重启恢复，避免平仓盈亏丢失）"""
        data: dict = strategy.get_variables()
        data.pop("inited")
        data.pop("trading")
        lots = self.strategy_lots.get(strategy.strategy_name)
        if lots:
            data["lots"] = [
                [b[0], b[1], b[2], b[3].isoformat() if isinstance(b[3], datetime) else b[3]]
                if len(b) > 3
                else list(b)
                for b in lots
            ]
        else:
            data.pop("lots", None)
        cum_pl = self.strategy_cumulative_pl.get(strategy.strategy_name)
        if cum_pl:
            data["cumulative_pl"] = cum_pl
        else:
            data.pop("cumulative_pl", None)
        with self._state_lock:
            self.strategy_data[strategy.strategy_name] = data
            _atomic_write_json(get_file_path(self.data_filename), self.strategy_data)

    def add_strategy(
        self, class_name: str, strategy_name: str, vt_symbol: str, setting: dict
    ) -> None:
        """添加策略前统一合约代码大小写与年份位数（配置写错也能订阅成功）"""
        fixed = normalize_vt_symbol(vt_symbol)
        if fixed != vt_symbol:
            self.write_log(
                f"策略 [{strategy_name}] 合约代码已规范化：{vt_symbol} -> {fixed}"
            )
        super().add_strategy(class_name, strategy_name, fixed, setting)

    def _check_duplicate_products(self) -> None:
        """同一合约跑多个策略 → 换月移仓会互相吃仓（CTP 持仓没有策略标签）。

        启动时检查一次，命中就写日志 + 发飞书；不阻止启动（有时是临时对比，
        手工移仓也能用），但必须让人知道。
        """
        if getattr(self, "_dup_checked", False):
            return
        self._dup_checked = True
        seen: dict[str, str] = {}
        dups: list[str] = []
        for name, setting in list(self.strategy_setting.items()):
            vs = normalize_vt_symbol(setting.get("vt_symbol", "") or "")
            if not vs:
                continue
            if vs in seen:
                dups.append(f"{seen[vs]} + {name} → {vs}")
            else:
                seen[vs] = name
        if dups:
            msg = ("🚨 检测到同一合约跑多个策略，换月移仓会互相吃仓：\n  "
                   + "\n  ".join(dups)
                   + "\n  移仓已改为按策略批次手数执行；仍建议改成不同品种，"
                   "或交易前手工移仓")
            self.write_log(msg)
            self.notify.send_text(msg)

    def _init_strategy(self, strategy_name: str) -> None:
        """翻写：初始化前检查是否需要换月，仅记录结果不发通知"""
        self._check_duplicate_products()
        strategy = self.strategies.get(strategy_name)
        if strategy:
            self._check_rollover_for_init(strategy)
            # 换月成功时 _execute_rollover 已完成全套 on_init + inited=True + start
            # 跳过父类 _init_strategy 避免重复操作。
            # 空仓换月：旧合约批次已作废（_execute_rollover 已清），
            # cumulative_pl 由 _switch_symbol 从持久化里恢复。
            if strategy.inited:
                self.strategy_lots.pop(strategy_name, None)
                return
        try:
            super()._init_strategy(strategy_name)
        except Exception as e:
            self.write_log(f"策略 {strategy_name} 初始化异常: {e}")
            # 兜底：线程池吞异常时手动补 set inited
            s = self.strategies.get(strategy_name)
            if s and not s.inited:
                s.inited = True
                self.put_strategy_event(s)
                self.write_log(f"策略 {strategy_name} 初始化完成（兜底）")

        # 恢复引擎持仓批次 + 累计盈亏（持久化字段，重启后平仓盈亏仍可算）
        data = self.strategy_data.get(strategy_name, {})
        lots = data.get("lots")
        if lots:
            restored = []
            for b in lots:
                b = list(b)
                if len(b) > 3 and isinstance(b[3], str):
                    b[3] = datetime.fromisoformat(b[3])
                restored.append(b)
            self.strategy_lots[strategy_name] = restored
        cum_pl = data.get("cumulative_pl")
        if cum_pl:
            self.strategy_cumulative_pl[strategy_name] = cum_pl

    def _saved_position(self, strategy_name: str) -> float:
        """持久化里的净持仓。

        `_init_strategy` 跑在 vnpy 恢复 strategy_data 之前，此时 strategy.pos
        一定是构造时的 0；判"有没有仓"只能读持久化 + CTP，不能读 strategy.pos。
        """
        data = self.strategy_data.get(strategy_name) or {}
        return float(data.get("pos", 0) or 0)

    def _check_rollover_for_init(self, strategy: CtaTemplate) -> None:
        """初始化时的换月检查：只记录结果，不发送通知"""
        self.write_log(f"策略 [{strategy.strategy_name}] 开始换月检查（初始化）")
        name = strategy.strategy_name

        try:
            symbol, exchange = strategy.vt_symbol.split(".")
            variety = "".join(c for c in symbol if not c.isdigit())
            if not variety:
                self._rollover_init_results[name] = "no_change"
                return
        except Exception:
            self._rollover_init_results[name] = "no_change"
            return

        main_contract = self._fetch_main_contract(variety.upper())
        if not main_contract:
            self._report_rollover_failure(
                variety, f"换月检查未通过：无法获取 {variety} 主力合约信息"
            )
            self._rollover_init_results[name] = "failed"
            return

        new_vt_symbol = normalize_vt_symbol(f"{main_contract}.{exchange}")
        if new_vt_symbol == normalize_vt_symbol(strategy.vt_symbol):
            self._rollover_init_results[name] = "no_change"
            return

        self.write_log(
            f"策略 [{name}] 检测到主力合约变化：{strategy.vt_symbol} -> {new_vt_symbol}"
        )

        # vnpy 的 _init_strategy 是 on_init 之后才把 strategy_data 里的 pos
        # 写回策略对象（vnpy_ctastrategy/engine.py:684-692），本方法跑在那之前，
        # strategy.pos 必然是 0。用 0 判"空仓"会把真实持仓当成空仓直接切合约，
        # 老仓留在旧合约上无人接管。
        saved_pos = self._saved_position(name)
        ctp_long, ctp_short, _, _ = self._ctp_position(strategy.vt_symbol)
        if not (saved_pos or ctp_long or ctp_short):
            # 空仓：直接切合约，不用等行情
            old_vt_symbol = strategy.vt_symbol
            if self._execute_rollover(strategy, new_vt_symbol):
                self.write_log(
                    f"策略 [{name}] 初始化时已自动换月：{old_vt_symbol} -> {new_vt_symbol}"
                )
                self._rollover_init_results[name] = "rolled"
            else:
                self._rollover_init_results[name] = "failed"
        else:
            # 有持仓：启动时市场没开，只登记，盘中再移仓
            self._pending_rollover[name] = new_vt_symbol
            self.write_log(
                f"策略 [{name}] 有持仓（持久化 pos={saved_pos:g}，"
                f"CTP 多 {ctp_long:g}/空 {ctp_short:g}），"
                f"换月移仓推迟到盘中执行：{strategy.vt_symbol} -> {new_vt_symbol}",
                strategy,
            )
            self._rollover_init_results[name] = "pending"

    def send_rollover_init_summary(self) -> None:
        """发送初始化换月检查汇总通知"""
        self.notify.send_rollover_init_summary(self._rollover_init_results)
        self._rollover_init_results.clear()

    def _cleanup_order_cache(self, vt_orderid: str) -> None:
        """订单终结后清理缓存，防内存泄漏（全部成交/撤单/拒单时调用）。

        order_queue_delay / order_cancel_delay 保留不清理：ALLTRADED 订单的
        状态行写库可能晚于成交事件清理，入队延迟需跨状态读取（每单仅两个
        float，长期累积内存可忽略）。
        """
        self.order_send_times.pop(vt_orderid, None)
        self.order_cancel_times.pop(vt_orderid, None)
        self.orders.pop(vt_orderid, None)
        self._notified_nottraded.discard(vt_orderid)

    def get_daily_order_stats(self) -> dict:
        """返回每日订单状态统计，跨自然日自动清零（"总计"=唯一订单数）"""
        today = datetime.now().strftime("%Y%m%d")
        if self._order_stat_date != today:
            self._daily_order_status.clear()
            self._order_stat_date = today
        result: dict = {}
        for status in self._daily_order_status.values():
            result[status] = result.get(status, 0) + 1
        result["总计"] = len(self._daily_order_status)
        return result

