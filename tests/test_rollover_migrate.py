"""换月移仓的状态机测试（不连 CTP，不需要 vnpy 的 MainEngine）。

用 `object.__new__` 造一个"裸"引擎对象，把 CTP 相关的东西全换成假对象，
只跑 `_migrate_position_worker` 的真实逻辑，覆盖这些收场：

    1. CTP 无持仓          → 走空仓换月
    2. 全成                → 切合约、解冻、strategy.pos 对齐、批次按新合约重建
    3. 开新仓未成交        → 回滚（其实没仓可回），冷却 5 分钟
    4. 开新仓只成一半      → 只回滚实际成交的那部分，发“部分成交”通知
    5. 平旧只成一半        → 把已平掉的旧仓买回来（回滚），本次放弃
    6. 开新只成一半        → 补满新腿后继续切；补不满就停策略
    7. 平旧补不平          → 停策略 + 报"策略外账"，冷却 1 小时
    8. 两个策略同时移仓    → 切换队列两个都执行，不能互相覆盖
    9. 换月表过期          → 按品种按天只通知一次

    cd vnpy-domestic && python -m pytest tests -v
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from collections import defaultdict, deque
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vnpy.trader.constant import Direction, Exchange, Offset, Status
from vnpy.trader.object import CancelRequest

from vnpy_domestic.rollover import Segment
from vnpy_domestic.RolloverCtaEngine.RolloverCtaEngine import RolloverCtaEngine


class FakeTick:
    def __init__(self, bid=3089, ask=3090, last=3089.5, up=0.0, down=0.0):
        self.bid_price_1 = bid
        self.ask_price_1 = ask
        self.last_price = last
        self.limit_up = up
        self.limit_down = down


class FakeContract:
    pricetick = 1.0
    size = 10.0
    gateway_name = "CTP"

    def __init__(self, symbol="m2609", exchange=Exchange.DCE):
        self.symbol = symbol
        self.exchange = exchange


class FakePosition:
    def __init__(self, vt_symbol, direction, volume, yd_volume=0.0, price=3000.0):
        self.vt_symbol = vt_symbol
        self.direction = direction
        self.volume = volume
        self.yd_volume = yd_volume
        self.price = price


class FakeOrder:
    def __init__(self, traded, status, price=0.0, symbol="", exchange=None,
                 gateway_name="CTP", orderid=""):
        self.traded = traded
        self.status = status
        self.price = price
        self.symbol = symbol
        self.exchange = exchange
        self.gateway_name = gateway_name
        self.datetime = None
        # 与 vnpy 的 OrderData 一致：orderid 是柜台格式（1_2_3），
        # vt_orderid 才带网关前缀（CTP.1_2_3）；撤单必须传 orderid。
        self.orderid = orderid
        self.vt_orderid = f"{gateway_name}.{orderid}" if orderid else ""

    def is_active(self):
        return self.status not in (Status.ALLTRADED, Status.CANCELLED, Status.REJECTED)

    def create_cancel_request(self):
        return CancelRequest(
            orderid=self.orderid, symbol=self.symbol, exchange=self.exchange
        )


class FakeTrade:
    def __init__(self, vt_orderid, price, volume):
        self.vt_orderid = vt_orderid
        self.price = price
        self.volume = volume


class FakeMainEngine:
    """按剧本回放：fills = 每次 send_order 的成交手数（0 表示不成交）。

    send_order 会同步更新假持仓，这样阶段 B 才能像真实环境一样按
    “当前 CTP 持仓”重算，而不是拿旧数量重复平仓。
    """

    def __init__(self, positions=None, fills=(), tick=None, reject=False):
        self.positions = list(positions or [])
        self.fills = list(fills)
        self.tick = tick or FakeTick()
        self.reject = reject            # True = 所有委托都被柜台拒绝
        self.orders: dict[str, FakeOrder] = {}
        self.orders_by_orderid: dict[str, FakeOrder] = {}
        self.trades: list[FakeTrade] = []
        self.sent: list[dict] = []
        self._seq = 0

    def get_all_positions(self):
        return self.positions

    def get_all_trades(self):
        return self.trades

    def get_tick(self, vt_symbol):
        return self.tick

    def get_contract(self, vt_symbol):
        if "." not in vt_symbol:
            return None
        symbol, exchange = vt_symbol.split(".")
        return FakeContract(symbol, Exchange(exchange))

    def send_order(self, req, gateway_name):
        self._seq += 1
        orderid = f"1_2_{self._seq}"
        vt_orderid = f"CTP.{orderid}"
        if self.reject:
            order = FakeOrder(0, Status.REJECTED, req.price, req.symbol,
                              req.exchange, orderid=orderid)
            self.orders[vt_orderid] = order
            self.orders_by_orderid[orderid] = order
            self.sent.append({"id": vt_orderid, "symbol": req.symbol,
                              "direction": req.direction, "offset": req.offset,
                              "volume": req.volume, "price": req.price})
            return vt_orderid
        filled = self.fills.pop(0) if self.fills else 0
        status = Status.ALLTRADED if filled else Status.NOTTRADED
        order = FakeOrder(
            filled, status, req.price, req.symbol, req.exchange, orderid=orderid
        )
        self.orders[vt_orderid] = order
        self.orders_by_orderid[orderid] = order
        if filled:
            self.trades.append(FakeTrade(vt_orderid, req.price, filled))
            self._apply_fill(req, filled)
        self.sent.append({"id": vt_orderid, "symbol": req.symbol,
                          "direction": req.direction, "offset": req.offset,
                          "volume": req.volume, "price": req.price})
        return vt_orderid

    def cancel_order(self, req, gateway_name):
        # CTP 网关按 orderid 撤单（int(frontid)）；传 vt_orderid 会抛 ValueError。
        # 这里同样按 orderid 索引，才能在单测里复现"撤单传错 id"的缺陷。
        order = self.orders_by_orderid.get(req.orderid)
        if order is not None and order.is_active():
            order.status = Status.CANCELLED

    def get_order(self, vt_orderid):
        return self.orders.get(vt_orderid)

    def _apply_fill(self, req, filled):
        vt_symbol = f"{req.symbol}.{req.exchange.value}"
        if req.offset == Offset.OPEN:
            self._add_position(vt_symbol, req.direction, filled, req.price)
        else:
            side = Direction.LONG if req.direction == Direction.SHORT else Direction.SHORT
            self._reduce_position(vt_symbol, side, filled)

    def _add_position(self, vt_symbol, direction, volume, price):
        for pos in self.positions:
            if pos.vt_symbol == vt_symbol and pos.direction == direction:
                total = pos.volume + volume
                pos.price = (
                    (pos.price * pos.volume + price * volume) / total if total else price
                )
                pos.volume = total
                return
        self.positions.append(FakePosition(vt_symbol, direction, volume, 0.0, price))

    def _reduce_position(self, vt_symbol, direction, volume):
        for pos in list(self.positions):
            if pos.vt_symbol != vt_symbol or pos.direction != direction:
                continue
            take = min(pos.volume, volume)
            pos.volume -= take
            pos.yd_volume = max(0.0, pos.yd_volume - take)
            if pos.volume <= 0:
                self.positions.remove(pos)
            return


class FakeNotify:
    def __init__(self):
        self.messages: list[str] = []

    def send_text(self, msg, *args, **kwargs):
        self.messages.append(msg)

    def joined(self) -> str:
        return "\n".join(self.messages)


class FakeStrategy:
    def __init__(self, name="dual_ma", vt_symbol="m2609.DCE", pos=3, trading=True):
        self.strategy_name = name
        self.vt_symbol = vt_symbol
        self.pos = pos
        self.trading = trading
        self.inited = True


def make_engine(fills, positions=None, pos=3, tick=None, reject=False) -> tuple:
    engine = object.__new__(RolloverCtaEngine)      # 跳过 __init__（不需要真引擎）
    engine.main_engine = FakeMainEngine(positions or [], fills, tick, reject)
    engine.notify = FakeNotify()
    engine._migrating = set()
    engine._pending_rollover = {}
    engine.orderid_strategy_map = {}
    engine.strategy_orderid_map = defaultdict(set)
    engine._main_contract_cache = {}
    engine.rollover_slippage_ticks = 3
    engine.order_send_times = {}
    # 发单瞬间的盘口基准：真实引擎在 __init__ 里初始化，裸对象必须自己补，
    # 否则 _capture_order_ref 抛 AttributeError，被移仓线程兜底吞掉 → 用例全红。
    engine.order_ref = {}
    engine.strategies = {}
    engine._pending_switches = deque()
    engine._rollover_fail_notified = {}
    engine.strategy_lots = {}
    engine.strategy_cumulative_pl = {}
    engine._today_realized_pl = 0.0
    engine.last_prices = {}
    engine.account = "real"
    engine.order_cancel_times = {}
    engine.logs: list[str] = []
    engine.actions: list[tuple] = []

    engine.write_log = lambda msg, strategy=None: engine.logs.append(msg)
    engine.cancel_all = lambda strategy: engine.actions.append(
        ("cancel_all", strategy.strategy_name)
    )
    engine.stop_strategy = lambda name: engine.actions.append(("stop", name))
    # 移仓线程只投递停策略请求，由事件线程执行
    engine._request_stop = lambda name: engine.actions.append(("stop", name))
    engine.start_strategy = lambda name: engine.actions.append(("start", name))
    engine.sync_strategy_data = lambda strategy: None

    def _switch_symbol(strategy, new_vt_symbol, was_trading):
        engine.actions.append(("switch", new_vt_symbol))
        strategy.vt_symbol = new_vt_symbol
    engine._switch_symbol = _switch_symbol

    # 真实 _wait_traded 会 sleep 轮询；测试里直接按假订单的成交量判定
    def _wait_traded(order_ids, expect, timeout=3.0):
        traded = 0.0
        finished = True
        for vid in order_ids:
            order = engine.main_engine.get_order(vid)
            if order is None:
                finished = False
                continue
            traded += order.traded
            if order.is_active():
                finished = False
        return traded >= expect and finished
    engine._wait_traded = _wait_traded

    # 真实 _wait_booked 等的是事件线程把成交回报入账；测试里没有事件线程，
    # 不 stub 的话每个用例都干等满 5 秒超时（整套从 3 秒变 43 秒）。
    engine._wait_booked = lambda order_ids, expect, timeout=5.0: True

    strategy = FakeStrategy(pos=pos)
    return engine, strategy


def long_positions(volume=3, yd=0.0, vt="m2609.DCE", price=3000.0):
    return [FakePosition(vt, Direction.LONG, volume, yd, price)]


def run(engine, strategy, new="m2701.DCE", qty=3):
    engine._migrating.add(strategy.strategy_name)
    engine.strategies[strategy.strategy_name] = strategy
    result = engine._migrate_position_worker(strategy, new)
    # 切换由事件线程执行（定时器里），测试里同步把队列消费完
    while engine._pending_switches:
        engine._apply_pending_switch()
    return result


class NoPositionTest(unittest.TestCase):
    def test_flat_goes_to_plain_rollover(self):
        engine, strategy = make_engine(fills=[], positions=[], pos=0)
        result = run(engine, strategy)
        self.assertTrue(result)
        self.assertIn(("switch", "m2701.DCE"), engine.actions)
        self.assertEqual(engine._migrating, set())
        self.assertIn("没有 CTP 持仓", engine.notify.joined())


class SuccessTest(unittest.TestCase):
    def test_full_migration(self):
        # 默认先平后开：1 次平旧（3 手）+ 1 次开新（3 手）
        engine, strategy = make_engine(fills=[3, 3], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertTrue(result)
        self.assertIn("✅ 换月移仓完成", engine.notify.joined())
        self.assertIn(("switch", "m2701.DCE"), engine.actions)
        self.assertEqual(strategy.vt_symbol, "m2701.DCE")
        self.assertEqual(strategy.pos, 3)
        self.assertEqual(engine._migrating, set())

        close_order, open_order = engine.main_engine.sent[0], engine.main_engine.sent[1]
        self.assertEqual(close_order["symbol"], "m2609")
        self.assertEqual(close_order["offset"], Offset.CLOSE)
        self.assertEqual(open_order["symbol"], "m2701")
        self.assertEqual(open_order["offset"], Offset.OPEN)
        # 超价 3 跳：卖 3089-3、买 3090+3
        self.assertEqual(close_order["price"], 3086)
        self.assertEqual(open_order["price"], 3093)


class OpenFailsTest(unittest.TestCase):
    def test_no_fill_no_rollback(self):
        # 平旧仓追 3 轮都没成交 → 追满轮数后放弃；老仓一手没动，无需回滚
        engine, strategy = make_engine(fills=[], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertFalse(result)
        self.assertEqual(engine._migrating, set())
        sent = engine.main_engine.sent
        self.assertEqual(len(sent), 3)                          # 追了 3 轮
        self.assertTrue(all(o["symbol"] == "m2609" for o in sent))
        # 每轮只报剩余手数（一直没成交，所以都是 3 手）
        self.assertEqual([o["volume"] for o in sent], [3, 3, 3])
        # 盘口没变，价格也就一样（真实环境每轮会取到新对手价）
        self.assertEqual([o["price"] for o in sent], [3086, 3086, 3086])
        self.assertEqual(strategy.vt_symbol, "m2609.DCE")       # 合约没动
        self.assertIn("换月移仓失败", "\n".join(engine.logs))


class PartialCloseRestoreTest(unittest.TestCase):
    def test_partial_close_restores_only_filled_volume(self):
        # 平旧仓追 3 轮只成 1 手（1/0/0，剩余都已撤）→ 只把这 1 手买回来
        engine, strategy = make_engine(fills=[1, 0, 0, 1], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertFalse(result)
        joined = engine.notify.joined()
        self.assertIn("只成交 1/3", joined)
        self.assertIn("已回滚", joined)
        restore = engine.main_engine.sent[3]                    # 前 3 笔是追单
        self.assertEqual(restore["symbol"], "m2609")
        self.assertEqual(restore["direction"], Direction.LONG)
        self.assertEqual(restore["offset"], Offset.OPEN)
        self.assertEqual(restore["volume"], 1)
        # 老仓补回后仍是 3 手，合约没动
        self.assertEqual(engine._ctp_position("m2609.DCE")[0], 3)
        self.assertEqual(strategy.vt_symbol, "m2609.DCE")


class OpenLegFailsRestoreTest(unittest.TestCase):
    def test_close_ok_open_fails_restores_old(self):
        # 平旧仓一次成交完；开新仓追 3 轮都没成交 → 把旧仓补回 3 手
        engine, strategy = make_engine(fills=[3, 0, 0, 0, 3], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertFalse(result)
        self.assertIn("已回滚", engine.notify.joined())
        self.assertEqual(strategy.vt_symbol, "m2609.DCE")
        self.assertEqual(engine._migrating, set())
        restore = engine.main_engine.sent[4]        # 前 3 轮开新都是 m2701
        self.assertEqual(restore["symbol"], "m2609")
        self.assertEqual(restore["direction"], Direction.LONG)
        self.assertEqual(restore["volume"], 3)
        self.assertEqual(engine._ctp_position("m2609.DCE")[0], 3)


class OpenPartialThenCompleteTest(unittest.TestCase):
    def test_partial_open_completed_then_switch(self):
        # 先平后开：平旧仓一次成交完 → 开新仓第 1 轮只成 1 手（剩余已撤）→ 第 2 轮加价补 2 手
        engine, strategy = make_engine(fills=[3, 1, 2], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertTrue(result)
        joined = engine.notify.joined()
        self.assertIn("✅ 换月移仓完成", joined)
        self.assertEqual(strategy.vt_symbol, "m2701.DCE")
        self.assertEqual(strategy.pos, 3)

        # 开新腿两笔：先 3 手只成 1 手（撤掉剩余），再追 2 手
        opens = [o for o in engine.main_engine.sent
                 if o["symbol"] == "m2701" and o["offset"] == Offset.OPEN]
        self.assertEqual([o["volume"] for o in opens], [3, 2])
        # 每轮都用最新对手价 ± 3 跳；测试盘口是静态的，所以两笔价格相同
        self.assertEqual([o["price"] for o in opens], [3093, 3093])
        # 旧仓一笔都不许再动（已经平完）
        old_orders = [o for o in engine.main_engine.sent if o["symbol"] == "m2609"]
        self.assertEqual(len(old_orders), 1)
        self.assertEqual(engine._ctp_position("m2609.DCE")[0], 0)


class ChaseUsesLatestBookTest(unittest.TestCase):
    def test_chase_reprices_with_latest_book(self):
        # 第 1 轮没成交 → 盘口上移 2 点 → 第 2 轮必须用新的买一重算（而不是照抄上一轮价）
        engine, strategy = make_engine(fills=[0, 3, 3], positions=long_positions(3))
        fake = engine.main_engine
        original_send = fake.send_order

        def send_order(req, gateway_name):
            vt_orderid = original_send(req, gateway_name)
            if len(fake.sent) == 1:                 # 第 1 笔发出后盘口才动
                fake.tick.bid_price_1 = 3091
                fake.tick.ask_price_1 = 3092
            return vt_orderid

        fake.send_order = send_order
        result = run(engine, strategy)

        self.assertTrue(result)
        closes = [o for o in fake.sent if o["symbol"] == "m2609"]
        self.assertEqual(len(closes), 2)
        # 卖 = 买一 − 3 跳：3089−3=3086，盘口变 3091 后 3091−3=3088
        self.assertEqual([o["price"] for o in closes], [3086, 3088])
        # 手数按剩余报：第 2 轮仍是 3 手（第 1 轮没成交）
        self.assertEqual([o["volume"] for o in closes], [3, 3])


class SerialMigrationTest(unittest.TestCase):
    def test_only_one_migration_at_a_time(self):
        # 两个实例都待移仓：一次只起一个，等它跑完下一轮才起第二个
        positions = [FakePosition("m2609.DCE", Direction.LONG, 3, price=3000)]
        engine, _ = make_engine(fills=[3, 3], positions=positions)
        s1 = FakeStrategy("s1", "m2609.DCE", pos=3)
        s2 = FakeStrategy("s2", "m2609.DCE", pos=3)
        engine.strategies = {"s1": s1, "s2": s2}
        engine._pending_rollover = {"s1": "m2701.DCE", "s2": "m2701.DCE"}
        engine._in_rollover_window = lambda: True

        started: list[str] = []

        def fake_migrate(strategy, new_vt_symbol):
            started.append(strategy.strategy_name)
            engine._migrating.add(strategy.strategy_name)   # 模拟"已上锁"

        engine._migrate_position = fake_migrate

        engine._run_pending_rollovers()
        self.assertEqual(started, ["s1"])                   # 只起了第一个
        self.assertIn("s2", engine._pending_rollover)       # 第二个还在排队

        engine._run_pending_rollovers()                     # s1 还在移：不许起 s2
        self.assertEqual(started, ["s1"])

        engine._migrating.clear()                           # s1 移完
        engine._run_pending_rollovers()
        self.assertEqual(started, ["s1", "s2"])             # 这才轮到 s2
        self.assertEqual(engine._pending_rollover, {})


class MigrationWatchdogTest(unittest.TestCase):
    def test_stuck_migration_is_released(self):
        # 串行模式下，一个卡死超过阈值的移仓必须被强制释放，否则后面的实例全不动
        engine, strategy = make_engine(fills=[], positions=long_positions(3))
        name = strategy.strategy_name
        engine.strategies[name] = strategy
        engine._migrating.add(name)
        engine._migrating_since = {name: time.time() - 3600}
        engine.migration_watchdog_seconds = 600

        engine._check_migration_watchdog()

        self.assertEqual(engine._migrating, set())              # 锁已释放
        self.assertEqual(engine._migrating_since, {})           # 时间戳也清掉
        self.assertIn(("stop", name), engine.actions)           # 卡住的策略被停
        self.assertIn("卡住", engine.notify.joined())

    def test_fresh_migration_not_touched(self):
        engine, strategy = make_engine(fills=[], positions=long_positions(3))
        name = strategy.strategy_name
        engine.strategies[name] = strategy
        engine._migrating.add(name)
        engine._migrating_since = {name: time.time()}           # 刚起，不该动
        engine.migration_watchdog_seconds = 600

        engine._check_migration_watchdog()

        self.assertEqual(engine._migrating, {name})
        self.assertEqual(engine.actions, [])


class OrderRejectedTest(unittest.TestCase):
    def test_rejected_orders_are_reported(self):
        # 柜台一直拒单：要有一条"委托被拒"的通知，且失败文案里带被拒轮数
        engine, strategy = make_engine(fills=[], positions=long_positions(3),
                                       reject=True)
        result = run(engine, strategy)

        self.assertFalse(result)
        joined = engine.notify.joined()
        self.assertIn("委托被拒", joined)
        self.assertIn("被拒", "\n".join(engine.logs))
        self.assertEqual(strategy.vt_symbol, "m2609.DCE")     # 没切合约
        self.assertEqual(engine._migrating, set())


class OverfillTest(unittest.TestCase):
    def test_overfill_stops_without_recovery(self):
        # 只要平 3 手，柜台却成交 5 手 → 立刻停策略，绝不做自动回滚
        engine, strategy = make_engine(fills=[5], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertFalse(result)
        joined = engine.notify.joined()
        self.assertIn("超量成交", joined)
        self.assertIn(("stop", "dual_ma"), engine.actions)
        self.assertEqual(strategy.vt_symbol, "m2609.DCE")     # 没切合约
        # 只下了那一笔，没有再补单/回滚
        self.assertEqual(len(engine.main_engine.sent), 1)


class OpenPartialCannotFinishTest(unittest.TestCase):
    def test_partial_open_cannot_finish_stops_strategy(self):
        # 平旧 3 手完整 → 开新只成 1 手 → 补开 3 次都失败 → 停策略、不切合约
        engine, strategy = make_engine(
            fills=[3, 1, 0, 0, 0], positions=long_positions(3))
        result = run(engine, strategy)

        self.assertFalse(result)
        joined = engine.notify.joined()
        self.assertIn("移仓补救失败", joined)
        self.assertIn(("stop", "dual_ma"), engine.actions)
        self.assertEqual(strategy.vt_symbol, "m2609.DCE")     # 没切合约
        self.assertEqual(engine._migrating, set())
        self.assertIn("换月移仓失败", "\n".join(engine.logs))
        # 关键：绝不反向平掉新腿（会制造反向敞口）
        new_side = [o for o in engine.main_engine.sent
                    if o["symbol"] == "m2701" and o["offset"] != Offset.OPEN]
        self.assertEqual(new_side, [])


class LockedPositionTest(unittest.TestCase):
    def test_both_sides_skipped(self):
        positions = [FakePosition("m2609.DCE", Direction.LONG, 1),
                     FakePosition("m2609.DCE", Direction.SHORT, 1)]
        engine, strategy = make_engine(fills=[], positions=positions)
        result = run(engine, strategy)

        self.assertFalse(result)
        self.assertIn("多空双向持仓", engine.notify.joined())
        self.assertEqual(engine.main_engine.sent, [])
        self.assertEqual(engine._migrating, set())


class ReconcileNoDoubleCountTest(unittest.TestCase):
    def test_reconcile_does_not_rebook_pnl(self):
        # 移仓成交已经走 process_trade_event 记过账；_reconcile 只能对账，
        # 再 settle_close 一次就是双重计账。
        engine, strategy = make_engine(
            fills=[3, 3], positions=long_positions(3, price=3000)
        )
        engine.strategy_lots["dual_ma"] = [[3, 3093.0, "2026-11-08"]]
        result = run(engine, strategy)

        self.assertTrue(result)
        self.assertEqual(engine.strategy_cumulative_pl, {})
        self.assertEqual(engine._today_realized_pl, 0.0)
        # 批次保持成交回报建的价格，不被 CTP 均价覆盖
        lots = engine.strategy_lots["dual_ma"]
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0][1], 3093.0)


class MultiPendingSwitchTest(unittest.TestCase):
    def test_two_migrations_both_switch(self):
        positions = [
            FakePosition("m2609.DCE", Direction.LONG, 3, price=3000),
            FakePosition("v2609.DCE", Direction.LONG, 2, price=5000),
        ]
        engine, _ = make_engine(fills=[3, 3, 2, 2], positions=positions)
        s1 = FakeStrategy("s1", "m2609.DCE", pos=3)
        s2 = FakeStrategy("s2", "v2609.DCE", pos=2)
        engine.strategies = {"s1": s1, "s2": s2}
        engine._migrating.update({"s1", "s2"})

        self.assertTrue(engine._migrate_position_worker(s1, "m2701.DCE"))
        self.assertTrue(engine._migrate_position_worker(s2, "v2701.DCE"))
        # 两个都在队列里，不能只留最后一个
        self.assertEqual(len(engine._pending_switches), 2)

        while engine._pending_switches:
            engine._apply_pending_switch()

        self.assertEqual(s1.vt_symbol, "m2701.DCE")
        self.assertEqual(s2.vt_symbol, "v2701.DCE")
        self.assertEqual(engine._migrating, set())


class NotifyReentrancyTest(unittest.TestCase):
    def test_failed_notification_does_not_recurse(self):
        engine = object.__new__(RolloverCtaEngine)
        engine.log_engine = None
        engine.event_engine = type(
            "FakeEventEngine", (), {"put": lambda self, event: None}
        )()
        engine.monitor = None
        engine.account = "real"
        engine._notify_local = threading.local()
        calls: list[str] = []

        class FailingNotify:
            def send_text(self, text, *args, **kwargs):
                calls.append(text)
                # 模拟 NotificationManager：发送失败时通过日志回调再写一条日志
                engine.write_log("飞书发送失败：too many request")

        engine.notify = FailingNotify()
        engine.write_log("订单失败")

        # 只发一次；失败日志不能再次触发通知
        self.assertEqual(len(calls), 1)


class NetPositionTest(unittest.TestCase):
    def test_net_long_is_not_mistaken_for_short(self):
        # DCE 净持仓：Direction.NET + 正数 volume 必须当多头
        positions = [FakePosition("m2609.DCE", Direction.NET, 3, price=3000)]
        engine, strategy = make_engine(fills=[3, 3], positions=positions)
        result = run(engine, strategy)

        self.assertTrue(result)
        # 先平后开：第一单是平多（卖出），第二单才是开多（买入）
        self.assertEqual(engine.main_engine.sent[0]["direction"], Direction.SHORT)
        self.assertEqual(engine.main_engine.sent[1]["direction"], Direction.LONG)
        self.assertIn("多 3 手", engine.notify.joined())
        self.assertEqual(strategy.pos, 3)


class StaleTableDedupeTest(unittest.TestCase):
    def test_stale_table_notifies_once_per_day(self):
        engine, _ = make_engine(fills=[], positions=[])

        class FakeTable:
            data_through = date(2020, 1, 1)

            def latest(self, product):
                return Segment(date(2020, 1, 1), "m2701", 1.0)

        engine._get_rollover_table = lambda: FakeTable()
        for _ in range(3):
            self.assertIsNone(engine._fetch_main_contract("M"))

        messages = [m for m in engine.notify.messages if "过期" in m]
        self.assertEqual(len(messages), 1)


class PendingRolloverTest(unittest.TestCase):
    def test_pending_executes_once_in_trading_window(self):
        engine, strategy = make_engine(fills=[], positions=[], pos=0)
        engine.strategies = {"dual_ma": strategy}
        engine._pending_rollover = {"dual_ma": "m2701.DCE"}
        engine._migrate_position = lambda s, n: engine.actions.append(("migrate", n))

        # 不在盘中窗口：不执行，继续挂着
        engine._in_rollover_window = lambda now=None: False
        engine._run_pending_rollovers()
        self.assertIn("dual_ma", engine._pending_rollover)
        self.assertNotIn(("migrate", "m2701.DCE"), engine.actions)

        # 盘中且新合约有行情：执行一次并出队
        engine._in_rollover_window = lambda now=None: True
        engine._run_pending_rollovers()
        self.assertEqual(engine._pending_rollover, {})
        self.assertIn(("migrate", "m2701.DCE"), engine.actions)

        # 不会重复执行
        engine._run_pending_rollovers()
        self.assertEqual(engine.actions.count(("migrate", "m2701.DCE")), 1)


if __name__ == "__main__":
    unittest.main()
