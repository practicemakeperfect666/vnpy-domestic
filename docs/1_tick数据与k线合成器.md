# tick 数据与 K 线合成器

> 本文讲两块：**CTP tick 数据本身的规律**，以及**自己写的 K 线合成器 `MyBarGenerator` 的完整流程**。



| 关注点 | 代码位置 |
|:--|:--|
| K 线合成器 | `vnpy_domestic/trader/newbargenerator.py`（174 行） |
| 时段 / 竞价 / 第一段判定 | `vnpy_domestic/domain/sessions.py` |
| 落库（market.db） | `vnpy_domestic/monitor/snapshot.py`、`vnpy_domestic/monitor/market.py` |
| 换月时收尾 | `vnpy_domestic/RolloverCtaEngine/RolloverCtaEngine.py` |
| 展示层聚合 | `web_backend/klines.py` |

---

## 1. 全局视图

```
CTP tick（每秒 2 笔，累计量）
   │
   ▼
MyBarGenerator.update_tick()        ← 竞价校正 / 时段过滤 / 成交量差分
   │
   ├── on_bar(bar)                   → 策略指标（每根 1 分钟收尾时调一次）
   └── kline_writer(bar)             → 引擎 → market.db 的 klines（1 分钟）
                                            └── 前端按 3/5/15/30/60 分钟再聚合
```

三个关键概念，后面反复用到：

| 概念 | 含义 |
|:--|:--|
| **bar** | 正在拼的这根 1 分钟 K 线。收尾时才截断秒、才回调、才落库 |
| **last_tick** | 上一笔 tick，**成交量差分的基准**。没有它就没法算这一笔的增量 |
| **收尾（finalize）** | 截整分 → `on_bar` → `kline_writer` → 把 `bar` 置空。发生在"换分钟"和"换合约"两个时机 |

---

## 2. 为什么自己写，不用原生 BarGenerator

vnpy 自带的 `BarGenerator` 只做"按分钟切分 + 累加成交量"，实盘上会踩三个坑：

| 坑 | 原生 BarGenerator | 自己写的 |
|:--|:--|:--|
| 集合竞价 tick 时间戳是 20:59 / 08:59 | 直接合成出一根错误的 20:59 bar | **原地改写成 21:00 / 09:00** 再合成 |
| 非交易时段的脏 tick（收盘后数据、串流） | 照单全收 | 按 `trading_times.csv` 过滤掉 |
| 跨段累计量回退（换交易日 / 进程重启） | `if tick.volume > last_tick.volume` 不成立就**静默不累加**，也不重置基准 | 检测到回退就丢掉基准，走"第一笔"分支 |

代价是：**重写之后 `update_tick` 不再调父类的窗口聚合**，只产出 1 分钟 bar。
窗口聚合要靠继承来的 `update_bar()`，并且由策略在 `on_bar` 里显式喂一次（见第 3.1 节）。

---

## 3. 类结构与三个状态

`MyBarGenerator` 继承 vnpy 的 `BarGenerator`，只重写 `update_tick`、新增 `reset` 和 `_first_tick_delta`：

```python
class MyBarGenerator(_BarGenerator):
    """增强版 BarGenerator：竞价处理 + 交易时段过滤 + 跨段 volume 正确计算。"""

    def __init__(self, on_bar, window=0, on_window_bar=None,
                 interval=Interval.MINUTE, daily_end=None,
                 enable_trading_filter=True, kline_writer=None):
        super().__init__(on_bar, window, on_window_bar, interval, daily_end)
        # update_tick 只合成 1 分钟 bar；window>0 时窗口聚合由继承的 update_bar() 完成，
        # 需要策略在 on_bar 里把 1 分钟 bar 再喂一次：
        #     self.bg = MyBarGenerator(self.on_bar, self.bg_window, self.on_bg_bar)
        #     def on_bar(self, bar): self.bg.update_bar(bar)
        self.enable_trading_filter = enable_trading_filter
        self.kline_writer = kline_writer      # 可选回调：bar 收尾时落库
```

| 属性 | 含义 | 谁维护 |
|:--|:--|:--|
| `self.bar` | 正在拼的 1 分钟 bar；`None` 表示还没开始 | `update_tick` 建/更新；`reset` 收尾 |
| `self.last_tick` | 上一笔 tick，成交量差分基准 | 每笔末尾赋值；量回退时置 `None` |
| `self.window_bar` | 父类的窗口 bar（`window>0` 时有值） | 由继承的 `update_bar` 维护；`reset` 时清空 |

| 方法 | 作用 |
|:--|:--|
| `update_tick(tick)` | 唯一入口，见第 4 节 |
| `reset()` | 收尾当前 bar 并清空全部状态（换月切合约时调用） |
| `_first_tick_delta(tick)` | 没有 `last_tick` 时，这一笔该记多少量 |
| `update_bar(bar)` | **继承自父类**，`window>0` 时把 1 分钟 bar 聚合成窗口 bar |

### 3.1 窗口聚合（`window > 0`）

`MyBarGenerator` 没有重写 `update_bar()`，窗口聚合用的是 vnpy 的
`update_bar_minute_window()`：按 `(minute + 1) % window == 0` 攒 `window_bar`，
窗口满了回调 `on_window_bar`。

区别只在**谁触发**：父类的 `update_tick` 合成 1 分钟 bar 后会自己调 `update_bar`；
本类为了做竞价校正 / 时段过滤 / 成交量差分重写了 `update_tick`，**不会自动调**，
所以策略要自己接一下：

```python
self.bg = MyBarGenerator(self.on_bar, self.bg_window, self.on_bg_bar)

def on_bar(self, bar: BarData) -> None:
    self.bg.update_bar(bar)     # 1 分钟 -> bg_window 分钟
```

> 只传 `window` 而不调 `update_bar`，窗口 bar 不会产出（不报错）。
> v0.2.3 曾用 `raise` 禁止 `window>0` 来防这种误用，结果把 DynamicDonchian
> （正是上面这种合法用法）在构造阶段挡死，已回退为「允许 + document」.

---

## 4. 完整流程（重点）

### 4.1 一次 `update_tick` 的八步

```
update_tick(tick)
 ├─① last_price == 0 ?                        → return                    [丢弃]
 ├─② bar 存在 且 bar.symbol != tick.symbol ?   → reset()                   [换合约收尾]
 ├─③ 在竞价窗口 ?                              → tick.datetime = 开盘时刻   [改写]
 │      否则 不在交易时段 ?                     → return                    [丢弃]
 ├─④ bar 为空 ? 或 时/分变了 ?                 → 收尾上一根 + new_minute   [收尾]
 ├─⑤ new_minute ? 建新 bar : 更新 OHLC/OI
 ├─⑥ last_tick 存在 且 量回退 ?                → last_tick = None          [换段]
 ├─⑦ 累加 volume / turnover（差值 或 首笔）
 └─⑧ last_tick = tick
```

**为什么是这个顺序**（每一步的位置都不是随便放的）：

- **② 在 ③ 之前**：换合约必须先收尾旧合约的 bar，否则竞价的改写会把新合约的价格塞进旧合约的 bar。
- **③ 在 ④ 之前**：竞价 tick 要先被改写成 21:00，才能落进 21:00 那一根；否则会先建出一根 20:59 的错 bar。
- **⑥ 在 ⑦ 之前**：量回退说明基准失效，必须先把基准丢掉，⑦ 才会走"第一笔"分支而不是算出负数。
- **⑧ 永远是最后**：本笔 tick 必须先被用掉（做差、更新 OHLC），才能成为下一笔的基准。

### 4.2 状态机

只有两个状态，切换条件很清晰：

| 当前状态 | 事件 | 下一状态 | 动作 |
|:--|:--|:--|:--|
| 无 bar | 第一笔有效 tick | 有 bar | 新建 bar，`volume` 按首笔规则 |
| 有 bar | 同一分钟内又来一笔 | 有 bar | 更新 high/low/close/OI，累加量 |
| 有 bar | 时/分变了 | 有 bar（新的） | **收尾旧 bar**（on_bar + 落库）→ 新建 |
| 有 bar | 合约变了 | 无 bar | **收尾旧 bar** → 清空 `bar` / `last_tick` |
| 有 bar | 累计量回退 | 有 bar | 只清 `last_tick`，bar 不动 |
| 有 bar | `reset()` | 无 bar | 收尾 + 全清 |

> 注意"累计量回退"**不换 bar**：它只让下一笔按"第一笔"处理，正在拼的这根继续拼完。

### 4.3 时序追踪示例（夜盘开盘）

以 `m2701` 为例（DCE，夜盘 21:00–23:00），从竞价开始：

| # | tick 时间 | 累计量 | 价格 | 命中分支 | 结果 |
|--:|:--|--:|--:|:--|:--|
| 1 | 20:59:30 | 120 | 3000 | ③ 竞价 → 改写为 **21:00:00** | 新建 21:00 那根，volume = **120**（首段整份） |
| 2 | 21:00:00 | 153 | 3001 | ⑤ 更新 | close=3001，volume = 153（+33） |
| 3 | 21:00:59 | 210 | 2998 | ⑤ 更新 | low=2998，volume = 210（+57） |
| 4 | 21:01:00 | 231 | 3002 | ④ 换分钟 | **收尾 21:00（volume=210）**→ 新建 21:01，volume = 21 |
| … | 每笔走 ⑤，每分钟走一次 ④ | | | | 一直拼到 23:00 收盘 |
| 5 | 次日 20:59:00 | 3,271 | 3012 | ③ 竞价改写 → 21:00 → ④ 收尾上一根 → ⑥ 量回退（3,271 ≪ 525,851）→ ⑦ 首段整份 | 丢 `last_tick`，新建 21:00，volume = **3,271** |

三处值得注意：

- **第 1 笔记整份 120**：它被改写到 21:00，落在"交易日第一段开盘后 3 分钟内"，累计量刚从 0 起算，整份就是本段量（详见 5.3）。
- **第 5 笔的 ⑥ 和 ⑦ 是同一次调用里连续发生的**：量回退把基准清掉，于是紧接着的累加走"第一笔"分支，而这时时间已被改写成 21:00 → 判定为第一段 → 记整份。**顺序不能反**。
- **累计量回退点在次日 20:59，不在 23:00 夜盘收盘**：23:00 只是收盘，计数器不动；跨交易日才归零。若进程每天 08:45 重启，第 5 笔这种场景根本不会发生（内存里没有前一天的 `last_tick`）。

### 4.4 各分支速查

| 分支 | 触发条件 | 动作 | 会不会调 `on_bar` / 落库 |
|:--|:--|:--|:--|
| 丢弃 | `last_price == 0` | 直接返回 | 否 |
| 丢弃 | 不在交易时段（且非竞价） | 直接返回 | 否 |
| 竞价改写 | 落在开盘前 1 分钟 | 改 `tick.datetime` | 否 |
| 换合约 | `bar.symbol != tick.symbol` | `reset()` | **是**（收尾旧 bar） |
| 换分钟 | 时或分变了 | 收尾 + 新建 | **是**（收尾旧 bar） |
| 更新 | 同一分钟 | 更新 OHLC/OI | 否 |
| 换段 | 累计量回退 | `last_tick = None` | 否 |

---

## 5. 三个子过程

### 5.1 收尾（finalize）

```python
self.bar.datetime = self.bar.datetime.replace(second=0, microsecond=0)
self.on_bar(self.bar)              # 1) 交给策略
if self.kline_writer:
    self.kline_writer(self.bar)    # 2) 落库（1 分钟）
```

- **先截整分再回调**：拼接期间 `bar.datetime` 一直跟着最新 tick 走（带秒），落库/回调前必须截到整分，否则同一根 bar 在库里会有多个时间戳。
- 只截秒，不截毫秒以外的字段。
- 判断"换分钟"只看**时和分**（沿用 vnpy 原逻辑）：每个交易时段进程都会重启，不会出现"跨日同一分钟被合并"。

### 5.2 `reset()`：换合约收尾

```python
def reset(self) -> None:
    if self.bar is not None:
        self.bar.datetime = self.bar.datetime.replace(second=0, microsecond=0)
        self.on_bar(self.bar)
        if self.kline_writer:
            self.kline_writer(self.bar)
    self.bar = None
    self.window_bar = None
    self.last_tick = None          # 新旧合约的累计 Volume 不能相减
```

**调用时机**（引擎里，早于 `on_init`）：

```python
# RolloverCtaEngine._switch_symbol_locked()
reset_bg = getattr(getattr(strategy, "bg", None), "reset", None)
if callable(reset_bg):
    reset_bg()                      # 必须早于 on_init
strategy.rollover_init = True
self.call_strategy_func(strategy, strategy.on_init)
```

为什么必须早于 `on_init`：`on_init` 会做历史预热，预热会往 `bg.window_bar` 里塞"没走完的窗口"，放在后面 `reset` 会把它清掉。

两个易错点：

1. **不能漏 `last_tick`**：新旧合约的累计量完全不可比（ag 与 au 的量级差几个数量级），不清就会算出巨大或负的增量。
2. **`bar` 为 `None` 时也要清**：否则 `last_tick` 残留会让下一根 bar 用错基准。

### 5.3 `_first_tick_delta()`：没有基准时怎么算

```python
def _first_tick_delta(self, tick) -> tuple[float, float]:
    if is_first_session_tick(tick.symbol, tick.datetime):
        return tick.volume, tick.turnover      # 整份累计量就是本段量
    return 0.0, 0.0                            # 否则首笔记 0
```

判据是"这笔 tick 是否落在**交易日第一段开盘后 3 分钟内**"：

- 有夜盘品种 → 第一段是 21:00，累计量刚从 0 起算，整份就是本段量；
- 无夜盘品种 → 第一段是 09:00（CFFEX 09:30），同理；
- **09:00 的有夜盘品种不是第一段**（第一段是前一晚 21:00）→ 首笔记 0，**丢掉 09:00 集合竞价**；
- 盘中重启同理，首笔记 0，只丢一笔。

取舍：少记一个竞价量（占该根 0.3%–13.7%）可以接受；反过来把整夜累计量塞进 09:00 那一根，**实测会放大 200–300 倍**。

---

## 6. 交易时段：从哪来、怎么判断

### 6.1 数据从哪来

```
openctp 合约字典  →  子进程启动时拉一次  →  .vntrader/trading_times.csv  →  读进内存
```

- **接口**：`http://dict.openctp.cn/times?types=futures&products=m,rb,ag...`（超时 10 秒）。
- **只查配置文件里出现过的品种**：遍历 `cta_strategy_setting.json` 里每个策略的 `vt_symbol`，用 `variety_of()` 去掉月份和交易所（`m2701.DCE` → `m`），去重后拼进 `products=`。
- **什么时候拉**：交易子进程启动时调一次；**失败不阻塞启动**——保留旧 CSV，读不到就退化成"不过滤"。
- **写到哪**：账户目录的 `.vntrader/trading_times.csv`（临时文件 + 原子替换，不会留半截）。

**CSV 结构**（每品种一行）：

| 列 | 示例 | 说明 |
|:--|:--|:--|
| `ProductID` | `m` | 品种代码 |
| `ExchangeID` | `DCE` | 交易所 |
| `has_night` | `是` | 有没有夜盘 |
| `day_trading_hours` | `09:00-10:15 \| 10:30-11:30 \| 13:30-15:00` | 日盘各段，`\|` 分隔、`-` 表示起止 |
| `night_trading_hours` | `21:00-23:00` | 夜盘各段 |
| `day_break_hours` / `night_break_hours` | `10:15-10:30` | 只用于展示，不参与判定 |

**日盘/夜盘怎么分**：接口返回的每个 segment 按 `TimeBegin` 的**小时数**分——`>= 18` 或 `< 6` 算夜盘，其余算日盘。

**读取时的查找顺序**（账户隔离）：

1. 当前目录有 `.vntrader` → **只读它**，不回退（避免实盘/模拟盘读错表）；
2. 当前目录没有 `.vntrader` → 仓库根 `.vntrader` → 家目录 `.vntrader`（脚本/测试场景）。

读进来后是内存里的 `{ProductID: [(start, end), ...]}`，同时把品种名**按长度倒序**排好，供前缀匹配用。

**容错**：任一段解析失败只跳过该段；整张表读不了 → 空表 → 所有 `is_trading_time` 返回 True（不过滤）。一张写坏的 CSV 绝不能让交易起不来。

### 6.2 判断"现在在不在交易时段"

```python
def is_trading_time(symbol, dt) -> bool:
    pid = extract_product_id(symbol)          # m2701 → "m"（最长前缀）
    ranges = _TRADING_SESSIONS.get(pid)
    if not ranges:
        return True                            # 品种不在表里 → 不过滤
    t = dt.time()
    for start, end in ranges:
        end_inc = time(end.hour, end.minute, 59, 999999)   # 含最后一秒
        if start <= end:
            if start <= t <= end_inc:
                return True
        elif t >= start or t <= end_inc:       # 跨零点夜盘（如 21:00-02:30）
            return True
    return False
```

三个容易踩的点：

1. **品种匹配用最长前缀**：品种名按长度倒序排列，所以 `TF2703` 先命中 `TF`，不会被 `T` 抢走。
2. **跨零点夜盘拆两段**：`start > end` 时用 `t >= start or t <= end_inc`，21:00–24:00 与 00:00–02:30 都算在时段内。
3. **结束时间补到 59.999999 秒**：否则 21:00:30 这种收盘前最后一笔会被判成"非交易时段"而丢掉。

> 别把两个函数搞混：
> - `is_trading_time()` 回答"**这个 tick 要不要收**"（按品种查 CSV，精确到秒）；
> - `in_trading_session()` 回答"**整个进程该不该活着**"（固定的启停窗口 08:45–15:01 / 20:45–02:45，外加节假日与"节前无夜盘"的判断）。

### 6.3 集合竞价

```python
is_auction_time(symbol, dt)            # 是否落在竞价窗口
get_auction_session_start(symbol, dt)  # 该 tick 应归属的开盘时刻
```

- **只对"每个会话的首段"生效**：`_is_session_start(idx)` 用"上一段结束到本段开始的间隔 > 3 小时"判定新会话。所以 10:15 小节、11:30 午休这些小间歇**没有竞价**，只有 09:00 / 21:00 / 09:30 这种真开盘才有。
- **竞价窗口 = 该段开盘前 1 分钟**（`_time_subtract_minute` 处理跨小时）。
- 返回的开盘时刻**秒与微秒清零**，把 20:59 的 tick 归到 21:00 那根。

### 6.4 交易日第一段（首笔成交量用）

```python
def first_session_start(symbol) -> time | None:
    night = [r for r in ranges if r[0].hour >= 18 or r[0].hour < 6]
    return night[0][0] if night else ranges[0][0]

def is_first_session_tick(symbol, dt, tolerance_minutes=3) -> bool:
    start = first_session_start(symbol)
    delta = (now_minutes - start_minutes) % (24 * 60)     # 处理跨零点
    return 0 <= delta <= tolerance_minutes
```

- 有夜盘 → 第一段是 21:00；无夜盘 → 日盘首段（09:00，CFFEX 09:30）。
- **容差 3 分钟**：竞价 tick 被改写到开盘时刻后仍落在这个窗口里。

### 6.5 函数速查

| 函数 | 行号 | 作用 |
|:--|--:|:--|
| `reload_trading_times()` | 90 | 读 CSV 进内存（启动时、更新 CSV 后） |
| `extract_product_id(symbol)` | 111 | `m2701` → `m`，最长前缀匹配 |
| `_is_session_start(idx)` | 125 | 该段是不是新会话首段（间隔 > 3 小时） |
| `is_trading_time()` | 139 | 是否在交易时段 |
| `is_auction_time()` | 156 | 是否在开盘前 1 分钟的竞价窗口 |
| `get_auction_session_start()` | 175 | 竞价 tick 归属的开盘时刻 |
| `first_session_start()` | 194 | 交易日第一段的开盘时刻 |
| `is_first_session_tick()` | 208 | 是否落在第一段开盘后 3 分钟内 |

**兜底原则**：品种不在表里时，`is_trading_time` 返回 True（不过滤）、`is_first_session_tick` 返回 False（不放大）。宁可多收几个无效 tick，也不能因为读不到表就把真实行情丢掉。

---

## 7. 落库链路

```
tick → update_tick（合成 1 分钟）
    ├─ on_bar(bar)        → 策略指标（ArrayManager / 自定义）
    └─ kline_writer(bar)  → 引擎 _write_kline()
                              └─ snapshot.write_kline(market, account, bar)
                                    └─ Kline(symbol, exchange, account, interval="1m",
                                             datetime=str(bar.datetime), OHLC, volume)
                                          └─ MarketWriter 队列 → market.db（UPSERT）
```

要点：

1. **只落 1 分钟**。3/5/15/30/60 分钟由后端从 1 分钟再聚合，不重复落库。
2. **UPSERT 自然键** = `symbol + account + interval + datetime`。同一根被重复写入（多策略同合约、盘中重启）不会产生重复行，前端图表也不会因重复时间戳报错。
3. **写入是异步的**：队列 + 独立线程，交易主循环不碰磁盘；队列有上限，满了丢最旧并告警。
4. `kline_writer` 的挂载是**幂等**的：只有 `bg.kline_writer is None` 时才挂，重复调用无副作用。

---

## 8. 成交量规则汇总

| 情况 | 记多少 |
|:--|:--|
| 有 `last_tick` | `max(本次累计 − 上次累计, 0)` |
| 无 `last_tick`，且在交易日第一段开盘后 3 分钟内 | **整份累计量**（含该段集合竞价） |
| 无 `last_tick`，其它情况（09:00 首笔、盘中重启） | **0**，从下一笔开始累加 |

**不变量**

1. 同一交易日内所有 1 分钟 bar 的量之和 ≈ 当日最后累计量 − 进程第一次见到的基准。
2. 任何一根 bar 的量都不会超过"该时段真实量 + 首笔之前的累计量"，不会出现尖峰。
3. 完全无状态：不落盘、不跨进程、不依赖 `tick.TradingDay`。

**场景表**

| 场景 | 首笔怎么算 | 结果 |
|:--|:--|:--|
| 21:00 夜盘首笔 | 第一段 → 整份 | 含竞价，正确 |
| 09:00 有夜盘品种 | 不是第一段 → 归零 | 丢 09:00 竞价（0.3%–13.7%） |
| 09:00 无夜盘 / 09:30 CFFEX | 第一段 → 整份 | 含竞价，正确 |
| 盘中重启（11:00 / 午休后） | 不是第一段 → 归零 | 只丢一笔，正确 |
| 进程连续跑过夜到 09:00 | 有 `last_tick` → 差值 | 竞价保留（没有重启） |

---

## 9. tick 数据本身的规律

**① `Volume` / `Turnover` 是交易日累计值**，不是逐笔量，也不是分钟量：同日内单调递增，只在换交易日时归零（夜盘品种 20:00–20:59 归零），盘中小节 10:15、午休 11:30、13:30 恢复**都不归零**。

rb2610（2026-04-24）实例：

| 时刻 | 累计 Volume | 说明 |
|:--|--:|:--|
| 08:59 | 229,680 | 夜盘收盘累计 |
| 09:00 首笔 | 229,692 | +12，集合竞价 |
| 10:14 → 10:15 | 355,802 → 355,822 | 小节收盘，不复位 |
| 13:30 | 415,269 | 下午恢复，不复位 |
| 15:00 | 525,851 | 日盘收盘 |
| 20:59 | 3,271 | 已换交易日（归零后的夜盘竞价） |

**② 夜盘结构**

| 交易所 | 无夜盘 | 23:00 收 | 01:00 收 | 02:30 收 |
|:--|:--|:--|:--|:--|
| SHFE | wr | rb/hc/sp/bu/ru/fu… | cu/al/zn/pb/ni/sn/ss/ao | au/ag |
| INE | — | lu/nr/ec | bc | sc |
| DCE | jd/lh/rr | m/a/b/y/p/c/cs/i/j/jm/v/l/pp/eg/eb/pg | — | — |
| CZCE | AP/CJ/PK/WH/PM/RI/JR/RS | SR/TA/MA/CF/CY/OI/RM/FG/SA/UR/SF/SM/PF/PX/PR/SH | — | — |
| CFFEX | 全部（09:30 开盘） | — | — | — |
| GFEX | si/lc/ps/pt（录制时无夜盘） | — | — | — |

**③ `TradingDay` / `ActionDay`（21:00 时）**

| 交易所 | `TradingDay` | `ActionDay` |
|:--|:--|:--|
| SHFE / INE | 下个交易日（周五→周一） | 自然日 |
| DCE | 下个交易日 | **下个交易日** |
| CZCE | **自然日**（周五→周五） | 自然日 |
| CFFEX / GFEX（无夜盘） | 日盘当天 | 日盘当天 |

**合成逻辑不使用 `tick.TradingDay`**：成交量只看本地时间 + 时段表；结算日归属用交易日历（20:00 后算下一交易日）。CZCE 是唯一"夜盘 TradingDay 为自然日"的交易所，改成用它反而会差一天。

**④ 盘前快照**：SHFE/INE/DCE 08:59、CFFEX 09:29、GFEX 08:59；**CZCE 在 08:55–08:58 之间不固定**，做 tick 分析时不能假设 08:59 一定有数据（对合成无影响）。

**⑤ 集合竞价占 09:00 首根的比例**：SHFE 0.3%–5.8%、INE 1.6%–2.9%、DCE 1.8%–5.0%、**CZCE 0.7%–13.7%（TA 13.7%、SR 13.3%）**；无夜盘品种与 CFFEX 的竞价本来就计入首根，占比 0。

---

## 10. 展示层再聚合

前端只查 1 分钟，选 3/5/15/30/60 分钟时由后端聚合：

```python
INTERVAL_MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
SESSION_GAP_MINUTES = 15      # 相邻 1 分钟间隔 ≥15 分钟 = 换了交易时段
```

三个必须处理的点：

1. **切段重新对齐**：10:30、13:30 不是 60 分钟的整数倍，硬按整点切会和 10:00–10:15 撞到同一个桶；所以每段以**段首**为原点重新算 `bucket_start`。
2. **收盘碎 K 合并**：正好落在桶边界（10:15 / 11:30 / 15:00 / 23:00）且是本段最后一根时，并进上一根，否则每天会多出几根只有 1 分钟的碎 K 线。
3. **`session_end` 判定**：`SESSION_GAP_MINUTES = 15` 必须大于盘内正常的数据空洞（实测有 8/9 分钟漏 bar），又要能切开 10:15 那 15 分钟小节。

---

## 11. 边界与运维

1. **只影响第一根 bar 的 volume/turnover**，OHLC 不受影响（第一笔价格仍是该分钟开盘价）。
2. **09:00 丢竞价是"子进程每天 08:45 重启"的代价**：内存里没有夜盘最后一个 tick。若改成连续跑过夜，竞价自然保留。
3. **`trading_times.csv` 是硬依赖**：新增品种必须让启动流程先更新它，否则 21:00 首根会丢竞价（但不会放大）。
4. **竞价 tick 的 `datetime` 是原地改写的**，行情缓存里的 tick 也会跟着变。
5. **`update_tick` 只做 1 分钟**：`window > 0` 时窗口聚合走继承的 `update_bar()`，策略必须在 `on_bar` 里自己喂一次（`self.bg.update_bar(bar)`）；只传 `window` 而不调 `update_bar` 的话窗口 bar 不会产出。
6. **历史数据不自动修复**：部署前写进去的异常首根需要单独清理。
7. 自查：09:00 首根的量级应与 21:00 首根、以及平时 1 分钟相当；若出现几十万手，说明进程没加载到新代码或 CSV 缺品种。
