"""复权因子：预热 / 落盘 / 下单 三条路径必须用同一个因子。

`ROLLOVER_ADJUST_PRICES=1` 时的约定：
- 实时 tick / 委托 / 成交 → 乘因子（给策略看）；
- 预热的历史 bar → 也乘因子（引擎 `adjust_bar` / `load_bar`）；
- 策略下单 → 除回真实价并落到 pricetick 网格；
- 因子随 `sync_strategy_data` 落进 cta_strategy_data.json，便于事后核对。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vnpy.trader.constant import Direction, Exchange, Offset
from vnpy_ctastrategy import CtaEngine

from vnpy_domestic.RolloverCtaEngine import RolloverCtaEngine as engine_module
from vnpy_domestic.RolloverCtaEngine.RolloverCtaEngine import RolloverCtaEngine

FACTOR = 0.7970123821


class FakeTable:
    def __init__(self, contract="au2702", factor=FACTOR):
        self._contract = contract
        self._factor = factor

    def latest(self, variety):
        return SimpleNamespace(contract=self._contract, factor=self._factor)


class FakeContract:
    pricetick = 0.02
    size = 1000.0
    exchange = Exchange.SHFE


class FakeMainEngine:
    def get_contract(self, vt_symbol):
        return FakeContract()

    def get_tick(self, vt_symbol):
        # 没有盘口：_capture_order_ref 会跳过记录（滑点事后显示 "-"），不影响下单
        return None


class FakeStrategy:
    strategy_name = "S"
    vt_symbol = "au2702.SHFE"

    def get_variables(self):
        # 与 CtaTemplate.get_variables() 一致：包含 inited/trading，引擎会 pop 掉
        return {"inited": True, "trading": False, "up_band": 0.0}

    def write_log(self, msg):
        pass


def make_engine(*, adjust: bool = True) -> RolloverCtaEngine:
    e = object.__new__(RolloverCtaEngine)
    e.adjust_strategy_prices = adjust
    e._get_rollover_table = lambda: FakeTable()
    e.main_engine = FakeMainEngine()
    e._migrating = set()
    e.strategy_lots = {}
    e.order_send_times = {}
    e.strategy_data = {}
    e.strategy_cumulative_pl = {}
    e.data_filename = "cta_strategy_data.json"
    e._state_lock = threading.RLock()
    e.write_log = lambda *a, **k: None
    return e


def make_bar(vt_symbol="au2702.SHFE", close=773.0):
    return SimpleNamespace(
        vt_symbol=vt_symbol,
        open_price=772.0,
        high_price=774.0,
        low_price=770.0,
        close_price=close,
    )


# ────────────────────────── 因子查询 ──────────────────────────
def test_factor_is_one_when_switch_off():
    assert make_engine(adjust=False).adjust_factor("au2702.SHFE") == 1.0


def test_factor_comes_from_table_for_current_contract():
    assert make_engine().adjust_factor("au2702.SHFE") == pytest.approx(FACTOR)


def test_factor_is_one_for_non_main_contract():
    """表里最新段是 au2702；还挂在 au2612 上时不做复权（与实时 tick 一致）。"""
    assert make_engine().adjust_factor("au2612.SHFE") == 1.0


# ────────────────────────── 预热用 adjust_bar ──────────────────────────
def test_adjust_bar_multiplies_ohlc_on_a_copy():
    e = make_engine()
    bar = make_bar()
    out = e.adjust_bar(bar)

    assert out is not bar
    assert out.close_price == pytest.approx(773.0 * FACTOR)
    assert out.open_price == pytest.approx(772.0 * FACTOR)
    assert bar.close_price == 773.0          # 原对象不动


def test_adjust_bar_is_noop_when_switch_off():
    bar = make_bar()
    assert make_engine(adjust=False).adjust_bar(bar) is bar


# ────────────────────────── load_bar 预热 ──────────────────────────
def test_load_bar_adjusts_history(monkeypatch):
    e = make_engine()
    seen = []

    def fake_load(self, vt_symbol, days, interval, callback, use_database):
        callback(make_bar(vt_symbol, close=100.0))
        return []

    monkeypatch.setattr(CtaEngine, "load_bar", fake_load)
    e.load_bar("au2702.SHFE", 10, None, seen.append, False)

    assert len(seen) == 1
    assert seen[0].close_price == pytest.approx(100.0 * FACTOR)


def test_load_bar_untouched_when_switch_off(monkeypatch):
    e = make_engine(adjust=False)
    seen = []

    def fake_load(self, vt_symbol, days, interval, callback, use_database):
        callback(make_bar(vt_symbol, close=100.0))
        return []

    monkeypatch.setattr(CtaEngine, "load_bar", fake_load)
    e.load_bar("au2702.SHFE", 10, None, seen.append, False)

    assert seen[0].close_price == 100.0


# ────────────────────────── 下单除回真实价 ──────────────────────────
def test_send_order_divides_factor_and_rounds_to_tick(monkeypatch):
    e = make_engine()
    sent = []

    def fake_send(self, strategy, direction, offset, price, volume, stop, lock, net):
        sent.append(price)
        return ["CTP.1"]

    monkeypatch.setattr(CtaEngine, "send_order", fake_send)
    ids = e.send_order(FakeStrategy(), Direction.LONG, Offset.OPEN, 615.0, 1,
                       False, False, False)

    expected = round(615.0 / FACTOR / 0.02) * 0.02
    assert ids == ["CTP.1"]
    assert sent[0] == pytest.approx(expected)


# ────────────────────────── 落盘 ──────────────────────────
def test_sync_strategy_data_persists_factor(monkeypatch):
    e = make_engine()
    monkeypatch.setattr(engine_module, "get_file_path", lambda name: Path(name))
    monkeypatch.setattr(engine_module, "_atomic_write_json", lambda path, data: None)

    e.sync_strategy_data(FakeStrategy())

    saved = e.strategy_data["S"]
    assert saved["adjust_factor"] == pytest.approx(FACTOR)
    assert saved["up_band"] == 0.0


def test_sync_strategy_data_writes_one_when_switch_off(monkeypatch):
    e = make_engine(adjust=False)
    monkeypatch.setattr(engine_module, "get_file_path", lambda name: Path(name))
    monkeypatch.setattr(engine_module, "_atomic_write_json", lambda path, data: None)

    e.sync_strategy_data(FakeStrategy())

    assert e.strategy_data["S"]["adjust_factor"] == 1.0
