<div align="center">
  <br>
  <img src="https://img.shields.io/badge/python-3.10+-blue?style=flat-square&logo=python" alt="Python">
  <img src="https://img.shields.io/badge/vnpy-4.3.0-blue?style=flat-square" alt="vnpy">
  <img src="https://img.shields.io/badge/vnpy__ctastrategy-1.4.1-blue?style=flat-square" alt="vnpy_ctastrategy">
  <img src="https://img.shields.io/badge/vnpy__ctp-6.7.11.4-blue?style=flat-square" alt="vnpy_ctp">
  <img src="https://img.shields.io/badge/vnpy__sqlite-1.1.3-blue?style=flat-square" alt="vnpy_sqlite">
  <img src="https://img.shields.io/badge/version-0.2.3-brightgreen?style=flat-square" alt="Version">
  <img src="https://img.shields.io/badge/license-MIT-lightgrey?style=flat-square" alt="License">
  <br><br>

  <h1 style="font-size:3.5rem; margin:0.5rem 0">vnpy-domestic</h1>
  <p style="font-size:1.15rem; margin:0.3rem 0">
    基于 <a href="https://github.com/vnpy/vnpy">vnpy</a> 框架的 <b>国内 CTP 全自动量化交易工具</b><br>
    <span style="font-weight:300; font-size:1rem">自动换月移仓 · 实盘/模拟盘双账户 · 无人值守 · 手机可控 · Web 监控</span>
  </p>
  <br>
</div>

---

## 📝 v0.2.3 更新（2026-11）

- **主力连续合约**：主力判定、`data/rollover.json`（随仓库分发，`data_through` 每个交易日 17:30 由父进程守护线程推进）、后复权口径与五个复权点的定位统一整理成 `docs/4_主力连续合约.md`
- **自动移仓换月**：有仓换月的完整链路（冻结 → 撤单复查 → 平旧 → 开新 → 切合约 → 重启策略）重写进 `docs/5_自动移仓换月.md`，配套下面几条实现改动
- **监控后端并入本仓库**：`web_backend` 不再是独立包、不用单独 clone / 装依赖——`pip install -e .` 一并装好（`packages.find` 同时包含 `vnpy_domestic*` 与 `web_backend*`，依赖已带 fastapi / uvicorn / sqlalchemy / websockets）
- **移仓改串行**：一次只起一个实例的移仓线程、其余排队等下一轮（不再是并发起线程），避免同品种一多一空自成交、报单集中撞柜台流控、保证金瞬时占用；新增**移仓看门狗**（`migration_watchdog_seconds`，默认 600 秒），卡死超时强制释放锁 + 停策略 + 报警，不会堵住整条队列
- **撤单重试改追单**：每腿最多 3 轮（`ROLLOVER_CHASE_ROUNDS`），每轮取**最新对手价 ± 3 跳**、只报剩余手数，撤干净才报下一轮；撤不掉立即停手，绝不补单防超量
- **只保留先平后开**：去掉 `ROLLOVER_CLOSE_FIRST` 开关，固定「撤单 → 平旧 → 开新」；失败只剩三种收场（补回旧仓 / 补满新腿 / 停策略人工接管）
- **委托被拒 / 超量成交必报**：`REJECTED` 每腿只报一次、失败文案带「其中 N 轮被拒」；`filled > remaining` 抛 `OverfillError` 直接停策略，不做自动回滚
- **订单延迟口径重做**：`orders.queue_delay_ms`（发单 → 首个非 `SUBMITTING` 回报）与 `cancel_delay_ms`（撤单 → `CANCELLED`），删掉语义混乱的 `trades.delay_ms`；两个缓存不随挂单清理，避免成交事件先清导致延迟丢失
- **CTP 发单锁**：`CtpTdApi.send_order()` 里 `order_ref += 1` 非原子，多线程并发会撞号；`run_cta._patch_ctp_push_handlers()` 加模块级锁（幂等安装）
- **双账户订单去重修正**：`/orders`、`/orders/stats`、`/orders/daily_freq` 的「取最新状态」改按 `(account, vt_orderid)` 分组，两账户 `vt_orderid` 撞号时不再互相吞单
- **平仓无匹配不计盈亏**：平仓成交找不到开仓批次（或批次不足）时只告警并跳过，绝不拿账户成本价硬凑；差额由收盘对账暴露
- **文档**：`docs/` 重写为 15 篇（0 交易所规则 → 14 策略加密），覆盖 K 线合成、交易日判断、主力连续、移仓、通知、飞书控制、监控库、盈亏统计、Windows 运行、Linux 部署

## 📝 v0.2.2 更新（2026-11）

- **结算价入库（settlements）**：新增按账户区分的 `settlements` 表；启动时用交易所日线（akshare `get_futures_daily`）取上一交易日结算价，写库并推送手机，失败自动回退 CTP 持仓成本价
- **盈亏双口径**：策略累计盈亏 = Σ trade_rounds（开仓价）+ 浮动（开仓价）；日内权益曲线 = 当日已实现 + 浮动（都按昨结算逐日盯市）。两套数字各司其职，不再混用
- **飞书控制按账户（可分别启停）**：实盘/模拟盘各一个自建应用、各占一个端口（`feishu_port`，默认 3000/3001），@谁控谁；两个账户是两个独立父进程，**停实盘不影响模拟盘，反之亦然**；指令里写错账户只提示不执行
- **保证金率走 openctp**：启动时从 `dict.openctp.cn/instruments` 拉全市场合约保证金率（多/空分别取，合约缺失按品种中位数），账户卡不再写死 8%；拉取失败自动兜底并在日志里提示；镜像地址可用环境变量 `OPENCTP_INSTRUMENTS_URL` 覆盖
- **手动停止持久化**：`@机器人 停止` 写 `.vntrader/.manual_stop`，systemd 拉起后仍保持停止，需显式 `重启`
- **稳定性**：通知改异步队列（交易线程零阻塞）、事件线程看门狗（300 秒无 CTP 事件自动重启）、三个事件 handler 异常兜底
- **清理**：`scripts/cleanup_monitor.py` 增加 `settlements` 清理（保留每账户每合约最新一条）
- **换月表自更新闭环**：新增 `scripts/rollover_check.py`（约 20 秒确认主力有没有变）+ `vnpy_domestic/rollover/daily.py`（只取最近 12 天日线、只更新在交易的品种，约 3 秒）+ `rollover_daily.bat`；`run_cta.py` 内置守护线程每交易日 17:30 直接跑 daily（内部先查主力再增量写表），成功/失败都推飞书。每次 akshare 调用带超时（默认 45 秒，`--timeout` 可调）：网络卡死时跳过该交易所的品种、`data_through` 不前进，不会把守护线程拖住。不再依赖回测仓 `daily.py`，也不再依赖 git 分发（回测仓生成仍可作基线）
- **策略级持仓归属**：CTP 持仓没有策略标签，移仓手数改以本策略 `strategy_lots` 批次为准（`_strategy_position`），账户总量只做 `>=` 校验；同一合约跑多个**同向**策略不再互相吃仓。**锁仓（同合约同时持多空）不支持自动移仓**——会被判定为双向持仓跳过并告警，需手工处理；启动时检测到同合约多策略也会推告警
- **平仓通知带开仓批次**：平仓消息里逐条列出「手数 / 开仓价 / 开仓时间 / 持有时间 / 该批盈亏」
- **换月表提醒口径修正**：提醒时刻 15:10 → **18:00**（放到 17:30 自动更新之后），判据从「未覆盖当天」改成「落后超过 3 个自然日」——之前每个交易日、每个周一、每个节后首日都会误报
- **代码规范**：新增 `[tool.ruff]` 配置（line-length 100，select E/F/I/UP/B/SIM/RUF/PIE/ISC），`ruff check` 从 162 条收到 34 条；补 `tests/test_multi_strategy.py`（同合约多策略移仓）

---

## 🧭 介绍

**vnpy-domestic 是基于 [vnpy](https://github.com/vnpy/vnpy) 框架、面向国内 CTP 期货的全自动量化交易工具。**

策略还是熟悉的 `CtaTemplate` 写法；项目不修改 vnpy 源码，而是通过继承 `CtaEngine` 和 `BarGenerator` 叠加能力——升级 vnpy 版本不会冲突，也不会把你锁在某个旧版本上。

跑起来之后，一个交易日基本可以无人值守：

> 08:45 父进程拉起子进程 → 连接 CTP → 加载策略 → **初始化时自动判定主力是否换月** → 盘中按策略开平仓 → 15:00 收盘发日报、做持仓对账、落库 → **17:30 自动更新换月复权表** → 20:45 夜盘再来一轮。
> 全程异常推手机；需要人工介入时，直接在飞书群里 `@机器人 停止` / `重启`。

它把实盘里最磨人的几件事都做了：

| 痛点 | 方案 |
|:----|:-----|
| 主力换月要盯盘手动操作，容易错过行情 | 从**换月复权表**读主力，空仓直接切、有仓**先平后开**自动移仓，失败自动补救或停策略告警 |
| 回测和实盘用不同算法判主力，两条线对不上 | 两边读**同一份** `data/rollover.json`，回测仓生成、交易机增量更新 |
| 集合竞价 tick 时间戳错位（20:59 → 21:00） | `MyBarGenerator` 自动校正 |
| 午休 / 小节间歇的无效 tick 干扰 K 线 | 按交易时段自动过滤 |
| 跨交易段的 volume 重复累加 | 段首全量 + 后续增量的模式 |
| 无人值守，出了问题不知道 | 钉钉 / 飞书推送：日报、持仓对账、移仓每一步、断连、换月表过期 |
| 非交易时段空跑浪费资源 | 守护进程按交易时段自动启停子进程 |
| 实盘、模拟盘要开两个终端看盘 | Web 面板双账户合并展示，可分别启停 |

**它不擅长什么：锁仓策略。** 同一合约同时持多空（趋势 + 反向对冲、网格双边成交这类）在本项目里**不会被自动处理**：

- CTP 持仓**没有策略标签**，引擎只能拿到账户在该合约上的多空总量；
- DCE / CZCE / GFEX 是**净持仓交易所**，CTP 只回一条 `Direction.NET`，多空已经合并，**无从归因**；
- 所以换月移仓一旦检测到该合约多空双开，会**跳过并告警**「多空双向持仓，请手工处理」，不会自动搬仓。

锁仓类策略请**手工移仓**，或拆到两个 CTP 账户 / 同品种不同月份。细节见 [docs/5_自动移仓换月.md](docs/5_自动移仓换月.md) 与 [docs/10_人工开关仓的影响.md](docs/10_人工开关仓的影响.md)。

各模块的职责与文件清单见下面「功能模块」与「项目结构」。

---

## 📚 文档

15 篇，按「先看懂规则 → 再看懂实现 → 最后部署」排列，每篇都能独立读。README 只讲结论，细节都在这些文档里：

| 文档 | 内容 |
|:--|:--|
| [docs/0_交易所的规则.md](docs/0_交易所的规则.md) | 六大交易所的交易/交割/强平规则 |
| [docs/1_tick数据与k线合成器.md](docs/1_tick数据与k线合成器.md) | tick 过滤、`MyBarGenerator`、各交易所成交时段 |
| [docs/2_akshare与vnpy合成K线差异.md](docs/2_akshare与vnpy合成K线差异.md) | akshare 的时间轴/根数与 vnpy 的差异 |
| [docs/3_父进程交易区间判断.md](docs/3_父进程交易区间判断.md) | 交易日判断、子进程启停、交易日历 |
| [docs/4_主力连续合约.md](docs/4_主力连续合约.md) | 主力判定、换月表 `rollover.json`、后复权 |
| [docs/5_自动移仓换月.md](docs/5_自动移仓换月.md) | 移仓全流程、追单、失败收场、串行与看门狗 |
| [docs/6_钉钉飞书通知.md](docs/6_钉钉飞书通知.md) | 通知通道、队列、回环保护、事件清单 |
| [docs/7_飞书启停机器人.md](docs/7_飞书启停机器人.md) | 自建应用机器人：创建、双账户、指令、排错 |
| [docs/8_数据库与web端监控.md](docs/8_数据库与web端监控.md) | 三个 SQLite、写入模型、REST/WS、更新频率对照 |
| [docs/9_订单与盈亏统计.md](docs/9_订单与盈亏统计.md) | `vt_orderid`、状态流转、延迟口径、两套盈亏、收盘对账 |
| [docs/10_人工开关仓的影响.md](docs/10_人工开关仓的影响.md) | 手工开平仓后账本/今昨仓/盈亏会怎么偏、怎么查 |
| [docs/11_win运行.md](docs/11_win运行.md) | Windows：环境、目录、配置、实盘/模拟盘运行、Web 端 |
| [docs/12_linux部署.md](docs/12_linux部署.md) | Ubuntu：systemd、nginx、凭证、端口、验证与坑 |
| [docs/13_策略书写指南.md](docs/13_策略书写指南.md) | 高周期（15/30/60m）策略写法与初始化要求 |
| [docs/14_策略加密.md](docs/14_策略加密.md) | Cython 把策略编译成 `.pyd` / `.so` |

---

## 🚀 安装

```bash
cd vnpy-domestic
pip install -e .
```

Python ≥ 3.10（推荐 3.11 / 3.12），依赖（含 `web_backend` 用的 fastapi / uvicorn）全由 `pyproject.toml` 声明，一条装齐；`-e` 改源码不用重装。

**分平台完整步骤见文档**：

- Windows → [docs/11_win运行.md](docs/11_win运行.md)：环境、建账户目录、账户配置、实盘/模拟盘运行、Web 端
- Linux → [docs/12_linux部署.md](docs/12_linux部署.md)：conda、systemd、nginx、凭证注入、验证与坑

---

## ⚙️ 配置

每个账户目录一份，四个地方：

| 配什么 | 放哪 | 详见 |
|:--|:--|:--|
| 实盘凭证 | 环境变量 `CTP_USER` / `CTP_PASSWORD` / `CTP_BROKER` / `CTP_TD_SERVER` / `CTP_MD_SERVER` / `CTP_APPID` / `CTP_AUTHCODE`（不落盘） | `11_win运行.md` §4.1、`12_linux部署.md` §5.4 |
| simnow 凭证、通知、飞书控制 | `.vntrader/secrets.yaml` | `6_钉钉飞书通知.md`、`7_飞书启停机器人.md`、`11_win运行.md` §4.2 |
| 策略清单与参数 | `.vntrader/cta_strategy_setting.json` | `11_win运行.md` §4.3、`13_策略书写指南.md` |
| 数据源 | `.vntrader/vt_setting.json`（`datafeed.name: akshare`） | `11_win运行.md` §4.4 |

两条注意：

- **启动前先 `cd` 到账户目录**：`.vntrader`、`strategies`、`.manual_stop` 全按 **cwd** 找，跑错目录会读到别的账户配置；
- **合约代码格式**：SHFE/INE/DCE/GFEX 小写 2 位（`rb2610.SHFE`）、CZCE 大写 **1 位**年份（`MA610.CZCE`）、CFFEX 大写 2 位（`IF2609.CFFEX`）。写错会订阅失败，但 `add_strategy` 会调 `normalize_vt_symbol` 自动纠正并写回配置。

---

## ▶️ 运行

```bash
python run_cta.py
```

启动后自动执行：

```
父进程 run_parent()
├─ 📅 更新交易时段（run_and_save）
├─ 等待交易时段到来
│
├─ 🟢 交易时段 → 启动子进程 run_child()
│   ├─ 📡 连接 CTP
│   ├─ 🏗️  初始化 MainEngine + RolloverCtaEngine
│   ├─ ⏳ 等待合约数据（sleep 40，CTP 连接）
│   ├─ 📂 加载策略配置（init_engine 内部调用 load_strategy_data）
│   ├─ 🔄 初始化策略 + 换月检查（init_all_strategies → rollover summary）
│   ├─ ▶️  启动策略（start_all_strategies）
│   ├─ 📱 推送启动通知 + 账户报告（含系统硬件信息）
│   └─ 🔄 交易循环（每 10s 检查，账户报告由 REPORT_INTERVAL 控制）
│
├─ 🔴 非交易时段 → 等待子进程自退出
│   └─ 超时 → terminate
│
└─ ⚠️ 子进程崩溃 → 自动重启（最多 5 次）
```

`run_parent()` 先确认环境变量存在，然后 `run_and_save()` 更新交易时段，最后按 `check_trading_period()` 的时段判断启停子进程。子进程内 `load_ctp_setting()` 在函数内读取环境变量，避免 Windows spawn 的模块级重入问题。

> **服务器上跑**：systemd 守护 + 凭证注入的做法见 [docs/12_linux部署.md](docs/12_linux部署.md)；本机四窗口的日常启动见 [docs/11_win运行.md](docs/11_win运行.md) 第 7 节。

---

## 🧩 功能模块

下面五块是相对原生 vnpy 的增量——每块都能单独用，组合起来才是一套能无人值守跑实盘的流程。

### 1. 双账户：实盘 + 模拟盘

一份代码、两个进程，靠 `CTP_MODE` 切配置，互不影响：

| | 实盘 | 模拟盘 |
|:--|:--|:--|
| 启动 | `set CTP_MODE=real` + 7 个 `CTP_*` 环境变量 | `set CTP_MODE=simnow` + `secrets.yaml` 的 simnow 账号 |
| 工作目录 | `实盘\` | `模拟盘simnow\` |
| 隔离 | `.vntrader` 按 cwd 隔离；三个监控库共享，靠每行 `account` 列区分 | 同左 |
| 飞书控制端口 | 3000 | 3001 |

两个进程可**分别启停**（`@实盘机器人 停止` 只停实盘），持仓、盈亏、通知互不干扰。
详见 [docs/11_win运行.md](docs/11_win运行.md)、[docs/12_linux部署.md](docs/12_linux部署.md)。

### 2. 主力连续合约与移仓换月

- **主力从表里读**：`data/rollover.json`（回测与实盘同一份），`data_through` 超 10 天拒绝判主力，品种缺失不回退新浪；
- **空仓换月**：直接切 `vt_symbol` + 重新 `on_init`，丢掉旧合约的价格类变量；
- **有仓移仓**：冻结 → 撤单复查 → **平旧 → 开新**（固定先平后开）→ 切合约 → 重启策略；每腿最多追 3 轮（最新对手价 ± 3 跳、只报剩余），失败只剩三种收场（补回旧仓 / 补满新腿 / 停策略人工接管）；
- **一次只移一个实例**：串行执行 + 看门狗（10 分钟卡死强制释放，不堵队列）；
- **指标不断层（可选）**：`ROLLOVER_ADJUST_PRICES=1` 时 tick / bar / 成交 / 委托走复权价，下单再除回真实价。

详见 [docs/4_主力连续合约.md](docs/4_主力连续合约.md)、[docs/5_自动移仓换月.md](docs/5_自动移仓换月.md)。

### 3. 钉钉 / 飞书通知

统一入口 `NotificationManager`，**交易线程只入队**，HTTP 在后台线程发：

- **通道**：钉钉（HMAC-SHA256 加签）/ 飞书（群机器人 webhook）/ 两者同时（`notify_type`）；
- **关键告警不丢**：`🚨` 开头走独立小队列（普通 200 / 关键 50），状态汇总刷屏也挤不掉它；
- **回环保护**：发送失败写日志不会反过来再触发一轮通知；
- **账户前缀**：实盘/模拟盘共用群时，靠【实盘】/【模拟盘】区分。

按时间分成**盘前 / 盘中 / 盘后**三类：

**盘前**（08:45、20:45 子进程启动时）

| 通知 | 内容 | 级别 |
|:--|:--|:--|
| 启动 | 子进程就绪 + 系统硬件信息 | 普通 |
| 账户报告 | 权益 / 可用 / 持仓 / 活跃挂单 | 普通 |
| 换月检查汇总 | 每策略：主力未变 / 空仓已切 / 有仓待移仓 | 普通 |
| 换月表过期 | `data_through` 超 10 天 → 拒绝判主力，策略留在老合约 | 🚨 |
| 换月表读取失败 | 表缺失/格式坏 | ⚠️ |
| 保证金率拉取失败 | 退回品种中位数 / 8% | ⚠️ |
| 昨结算价缺失 | 逐日盯市回退 CTP 成本价 | ⚠️ |
| 手动停止标记 | 检测到 `.manual_stop`：不会自动起，需 `@机器人 重启` | ⏸ |
| 待移仓等待 | 已订阅新合约、还没行情（每 10 分钟提醒，30 分钟后升级） | ⏳ → 🚨 |

**盘中**（09:00–15:00、21:00–次日 02:30）

| 通知 | 内容 | 级别 |
|:--|:--|:--|
| 成交 | 🟢 开仓 / 🔴 平仓（含开仓批次、持有时间、该批盈亏） | 普通 |
| 订单被拒 | ❌ 拒单原因（保证金/涨跌停/合约不可交易） | 普通 |
| 订单撤销 | 🟡 已撤销 | 普通 |
| 移仓每一步 | 开始 → 撤单完成 → 平旧完成 → 开新完成 → 切换完成 | 普通 |
| 移仓异常 | 超量成交、补救失败、卡住 10 分钟、切换校验未通过 | 🚨 |
| 策略状态汇总 | 每 **7 分钟**（`monitor_interval=420`），长文本分批 | 普通 |
| 账户报告 | 每 **7 分钟**（`REPORT_INTERVAL=420`） | 普通 |
| CTP 断连 / 恢复 | 🔴 **120 秒**无数据 / 🟢 已恢复 | 🔴 / 普通 |
| 事件线程看门狗 | **300 秒**无任何 CTP 事件 → 应急停策略并退出 | 🚨 |
| 飞书指令回复 | 停止 / 重启的执行结果（引用回复原消息） | — |

**盘后**（15:00–20:45 退出时，以及夜盘收盘）

| 通知 | 内容 | 级别 |
|:--|:--|:--|
| 日报 | 当日已实现盈亏（按策略）；15:00–20:45 退出才标 `complete` | 普通 |
| 收盘持仓对账 | CTP 实际持仓 vs 策略账本，差异逐合约列出；一致也会发 ✅ | 普通 |
| 换月表更新 | 17:30 增量更新结果（成功 / 失败 / 已在跑跳过） | 失败 🚨 |
| 换月表过期 | 18:00 起，`data_through` 落后超 3 个自然日，每天一次 | 📅 |
| 节前休市 | 15:00 后提醒「接下来休市」，当天一次 | 普通 |
| 交易日历覆盖不足 | 更新后可用日期 < 30 天 | ⚠️ |
| 关机 | 子进程正常退出（撤挂单 → 日报 → 归零之后） | 普通 |

详见 [docs/6_钉钉飞书通知.md](docs/6_钉钉飞书通知.md)。

### 4. 飞书启停机器人

群里 `@机器人 停止 / 重启`，跑在**父进程**（常驻，非交易时段也能用）：

- 一个账户一个自建应用 + 一个端口（实盘 3000 / 模拟盘 3001），**@谁控谁**；
- 指令只有两个：含「停止」→ stop、含「重启」→ restart（「重新启动」不认，stop 优先）；
- 停止会落 `.vntrader/.manual_stop`，进程重启后仍保持停止，需显式「重启」恢复；
- 回调只入队、由父进程执行；`message_id` 去重；`verification_token` 为空时出于安全不启用。

详见 [docs/7_飞书启停机器人.md](docs/7_飞书启停机器人.md)。

### 5. Web 监控

- **三个 SQLite**：`monitor.db`（历史/审计）、`realtime.db`（每 3 秒覆盖的当前状态）、`market.db`（1 分钟 K 线），靠 `account` 列区分双账户；
- **后端** `web_backend`（FastAPI，与交易核心同仓库）：30 个只读 REST + `/ws` 每 3 秒推送；交易进程停了照样查历史；
- **前端** `web-frontend`（Vue3 + Vite）：策略卡片 → 详情页（净值 / 回撤 / K 线 / 合约 / 持仓），顶部切「全部 / 实盘 / 模拟」。

详见 [docs/8_数据库与web端监控.md](docs/8_数据库与web端监控.md)，以及下面「Web 监控（架构与运维）」一节。

### 其他基础模块

| 模块 | 职责 | 文档 |
|:--|:--|:--|
| `MyBarGenerator` | 竞价时间戳校正（20:59→21:00）、非交易时段过滤、跨段 volume 增量 | `1_tick数据与k线合成器.md` |
| `PositionLots` | 持仓批次 FIFO / 平今平昨（六个交易所规则） | `0_交易所的规则.md`、`9_订单与盈亏统计.md` |
| `AKShare Datafeed` | 免费 1 分钟 K 线，仅 `Interval.MINUTE` | `2_akshare与vnpy合成K线差异.md` |
| 交易时段更新 | 启动时从 openctp 拉时段写 `trading_times.csv`，失败不阻塞 | `3_父进程交易区间判断.md` |

---

## 🛡️ 守护进程

`run_cta.py` 采用父子双进程。父进程按交易时段启停子进程，子进程崩溃自动重启（最多 5 次）。交易时段判断：周一~周五 8:45–15:01 或 20:45–次日 2:45，周六凌晨延续夜盘，周日晚 20:45 后准备开盘。

实盘、模拟盘各跑一份 `run_cta.py`（不同 cwd / `CTP_MODE` / 端口），是两个互不影响的守护进程，可以分别启停。

```
run_child()
  ├─ EventEngine + MainEngine
  ├─ 连接 CTP（sleep 40 等待合约数据）
  ├─ 初始化 RolloverCtaEngine + 加载策略（init_engine → load_strategy_data）
  ├─ 换月检查（init_all_strategies → check rollover → summary）
  ├─ 启动策略（start_all_strategies）
  ├─ 推送启动通知 + 账户报告
  └─ 主循环（10s）：检查交易时段，账户报告间隔由 REPORT_INTERVAL 控制
     非交易时段 → 停止策略 → 关闭通知 → 退出
```

---

## 📊 Web 监控（架构与运维）

实盘 + simnow 双账户同时跑，Web 面板合并看。链路：交易进程 3 秒写 realtime.db 当前状态、事件/日频写 monitor.db → web-backend 当前状态读 realtime、历史读 monitor → web-frontend 展示。飞书通知分群、每个账户各一个机器人（各占一个端口）。

### 架构

```
[实盘进程 run_cta.py (CTP_MODE=real)]     [模拟进程 run_cta.py (CTP_MODE=simnow)]
    │ RealtimeWriter + MonitorWriter + MarketWriter
    ▼
  realtime.db（当前状态，5 张 rt_*）
  monitor.db（历史/事件/日频）
  market.db（1 分钟 K 线）
                        │
                        ▼
        [web-backend uvicorn :8000]  当前状态读 realtime，历史读 monitor，REST + WebSocket
                        │
                        ▼
        [web-frontend Vue3]  按 account 分组展示（实盘 / 模拟 / 全部切换）
```

### 数据流

- **写**：交易进程 RolloverCtaEngine 各事件回调末尾埋点，`MonitorWriter` 用 queue + 独立线程异步落库（不阻塞交易主循环）
- **读**：web-backend 当前状态读 `realtime.db`、历史读 `monitor.db`，30 个 REST 接口 + WebSocket `/ws` 每 3 秒全量快照广播；后端不接 CTP、不碰交易进程，交易挂了照样查历史
- **展示**：web-frontend 策略维度首页 → 策略详情页；REST 填历史全量、WS 推增量
- **保证金**：启动时拉 `dict.openctp.cn/instruments` 的 `Long/ShortMarginRatioByMoney`，按合约取率（缺失按品种中位数，再兜底 8%）；账户卡按「手数 × 成本价 × 乘数 × 保证金率」估算，`contracts.margin_rate` 同步给前端合约卡

### 本地跑法

```bash
# 后端（窗口 A，在 vnpy-domestic 仓库根目录）
export MONITOR_DB_PATH="/path/to/monitor.db"
python -m web_backend

# 前端（窗口 B）
cd web-frontend
npm run dev        # http://localhost:5173，/api /ws 已代理到 8000
```

前端已装好 node_modules；`npm run build` 出 dist 交 nginx（服务器不装 node，本机 build 后 scp 上去）。

### 数据清理

`cleanup_monitor.py` **同时管两个库**，默认保留 **90 天**：

| 库 | 表 | 规则 |
|:--|:--|:--|
| `monitor.db` | `account_history` / `account_position_history` / `strategy_history` / `settlements` | 删超期行，但**每组保留最新一条**（每账户/策略/合约各一条），清完不会出现"面板一行都没有" |
| `monitor.db` | `logs` | 超期直接删（纯审计） |
| `monitor.db` | `orders` / `trades` / `trade_rounds` / `daily_pnl` / `contracts` | **永不删**（成交与日盈亏是核心资产） |
| `market.db` | `klines` | 删超期 1 分钟 K 线（行情可以重下） |
| `realtime.db` | 5 张 `rt_*` | **不需要清理**（UPSERT，行数恒定） |

```bash
python scripts/cleanup_monitor.py --dry-run      # 只统计要删多少，只读打开，绝对不改库
python scripts/cleanup_monitor.py                # 真删（默认 90 天）
python scripts/cleanup_monitor.py --days 180     # 保留 180 天
python scripts/cleanup_monitor.py --no-market    # 只清 monitor.db
python scripts/cleanup_monitor.py --vacuum       # 删完回收磁盘（需交易进程停止）
```

> `--vacuum` 必须停交易进程：VACUUM 要重建整个库文件、拿独占锁。建议放**周六早上**（商品期货不开盘，交易进程必然没跑）。

完整方案 / 前端开发 / 运行部署说明见 [docs/8_数据库与web端监控.md](docs/8_数据库与web端监控.md)。

---

## 🗂️ 项目结构

整个仓库分三层：**交易核心**（`vnpy_domestic/`）、**监控后端**（`web_backend/`）、**运维与测试**（`scripts/`、`tests/`）。
交易进程只管往下写库，后端只管往上读库——两边不 import 对方的运行时代码，后端只借 `monitor/` 的 ORM 模型定义，所以**停掉交易进程，面板照样能查历史**。

依赖方向是单向的：`domain/` 最底层（纯规则，不依赖任何子包），`pnl/`、`datafeed/` 依赖它，`monitor/` 再往上，`notify/` 依赖 `config` + `monitor`，`rollover/` 依赖 `domain`/`execution`/`notify`，最顶上的 `RolloverCtaEngine/` 负责把这一切编排起来。

### 顶层

```
vnpy-domestic/
├── run_cta.py                ← 实盘入口：父进程（守护/启停/飞书控制）+ 子进程（CTP/引擎/策略）
├── pyproject.toml            ← 依赖与打包，packages 同时含 vnpy_domestic* / web_backend*
├── README.md
├── .vntrader/                ← 配置模板（*.example 入库，真实文件 gitignore）
├── data/
│   └── rollover.json         ← 换月复权表（回测仓生成，84 个品种 / 447 KB）
├── docs/                     ← 15 篇文档（索引见上面「文档」）
├── scripts/                  ← 4 个运维脚本（见下）
├── strategies/               ← 示例策略：dual_ma.py、short_dual_ma.py
├── tests/                    ← 10 个 pytest 文件（见下）
├── web_backend/              ← 监控后端（FastAPI，与交易核心同仓库）
└── vnpy_domestic/            ← 主包，按职责分包
    ├── config.py             ← secrets.yaml 查找、监控库路径
    ├── domain/               ← 纯规则：交易日历、交易时段、合约代码
    ├── execution/            ← 下单与持仓：broker 发单、positions 拆分/归属
    ├── pnl/                  ← 盈亏计算：批次平仓、浮动盈亏两套口径
    ├── rollover/             ← 换月：读表、打包更新、移仓状态机
    ├── monitor/              ← 监控库：三库模型、写入线程、快照投影
    ├── notify/               ← 通知：发送通道 + 文案模板
    ├── feishu/               ← 飞书控制：HTTP 回调 + 指令解析
    ├── datafeed/             ← 数据源：akshare、openctp 保证金、结算价
    ├── trader/               ← 兼容壳：旧 import 路径 re-export 新实现
    └── RolloverCtaEngine/    ← 引擎实现（换月 + 通知 + 盈亏 + 断连监控）
```

### `vnpy_domestic/`：每个文件干什么

`config.py` 是全项目找配置的唯一入口：`secrets.yaml` 按「当前账户目录 → 仓库 → 家目录」的顺序查找，监控库默认落在「仓库的上一级」。

| 目录 | 文件 | 作用 |
|:--|:--|:--|
| `domain/` | `calendar.py` | 交易日历：是否交易日、上一交易日、节假日归属（夜盘 20:00 后算下一交易日） |
| | `sessions.py` | 交易时段表：是否盘中、是否集合竞价、移仓窗口判断（纯函数，可单测） |
| | `contracts.py` | 合约代码规范化：CZCE 补年份（`MA610`→`MA2610`）、大小写、品种提取 |
| `execution/` | `broker.py` | 统一发单/撤单入口：超价、夹涨跌停、发单时刻记录（算延迟用） |
| | `positions.py` | 持仓拆分与归属：平今/平昨拆分、`strategy_position` 按批次算本策略手数、CTP 净持仓拆分 |
| `pnl/` | `lots.py` | `settle_close`：按六交易所规则从批次队列里平仓，返回点差与逐笔明细 |
| | `metrics.py` | `floating_entry`（开仓价口径）、`floating_mtm`（逐日盯市）、持仓时长格式化 |
| `rollover/` | `table.py` | 读 `rollover.json`：热加载、`data_through` 过期检查、取某品种当前主力与复权因子 |
| | `resolver.py` | 引擎侧的"当前主力"解析（缓存 + 失效重读） |
| | `core.py` | 主力判定纯函数：OI 选主、防抖、交割过滤、复权因子计算（与回测仓同算法） |
| | `update.py` | 整份重建换月表（拉 2~4 个月日线，按交易所全合约） |
| | `daily.py` | 每日增量更新：只取最近 12 天、只更新在跑的品种，原子替换并推进 `data_through` |
| | `migration.py` | 移仓状态机：`plan` → 撤单复查 → 平旧 → 开新（追单）→ 失败收场 |
| `monitor/` | `models.py` | `monitor.db` 10 张历史表（委托/成交/配对/账户/日盈亏/日志/合约/结算） |
| | `realtime_models.py` | `realtime.db` 5 张当前状态表（`rt_account` …） |
| | `market_models.py` | `market.db` 的 `klines`（1 分钟 K 线，自然键去重） |
| | `writer.py` | `MonitorWriter`：有界队列 + 独立线程批量写，整批失败逐行重试 |
| | `realtime.py` / `market.py` | 实时库与行情库的写线程，模式同上（UPSERT） |
| | `repo.py` | 查询与补救封装：日盈亏累加、`trade_rounds` 汇总、启动把遗留挂单标废 |
| | `snapshot.py` / `realtime_snapshot.py` | 定时把内存状态投影成行（账户、持仓、策略、系统），3 秒一轮 |
| | `migrate.py` | 建表与 `user_version` 版本校验（库比代码新就拒绝启动） |
| `notify/` | `service.py` | 钉钉/飞书发送：双队列、回环保护、`close()` 尽量发完 |
| | `templates.py` | 全部消息文案（移仓 23 个、对账、日报、换月表……） |
| `feishu/` | `app.py` | FastAPI 回调：验签解密、`message_id` 去重、只入队；`reply_text` 回复 |
| | `parser.py` | `parse_command`：把「@机器人 停止/重启」翻成动作，纯函数 |
| `datafeed/` | `akshare.py` | 1 分钟 K 线数据源（`Interval.MINUTE` 以外返回空） |
| | `openctp.py` | 从 `dict.openctp.cn` 拉全市场保证金率（多/空分开，缺失按品种中位数） |
| | `settlements.py` | 上一交易日结算价（逐日盯市用），失败回退 CTP 成本价 |
| `trader/` | `newbargenerator.py` | `MyBarGenerator` 本体：竞价时间戳校正、非交易时段过滤、跨段 volume 增量 |
| | 其余文件 | **兼容壳**：`notification_manager.py`、`position_lots.py`、`feishu_http_control.py`、`vnpy_akshare.py` 只 re-export 新位置，保留旧 import 路径 |
| `RolloverCtaEngine/` | `RolloverCtaEngine.py` | 引擎主体：初始化换月判定、移仓编排、通知埋点、监控写库、看门狗、飞书指令执行 |

### `web_backend/`：每个文件干什么

后端只做两件事：把库读成 JSON、把当前状态每 3 秒推给前端。

| 文件 | 作用 |
|:--|:--|
| `main.py` | FastAPI 应用：`lifespan` 里依次 `init_db` / `init_realtime` / `init_market`（各自 try/except）并启动广播任务；CORS、`MONITOR_API_KEY` 中间件、挂 `api` 与 `ws` 两个 router |
| `api.py` | 30 个只读 REST 接口：实时读 `rt_*`、历史读 `monitor.db`、K 线读 `market.db`；订单类接口按 `(account, vt_orderid)` 取最新状态 |
| `ws.py` | `build_snapshot()` 打包 5 张 `rt_*`，`broadcast_loop()` 每 3 秒广播；单客户端 5 秒超时就跳过，慢连接不拖垮整轮 |
| `db.py` | 三个库的 engine/session：`MONITOR_DB_PATH` **必填**，`realtime.db`/`market.db` 从同目录推导，逐个 `PRAGMA WAL + busy_timeout=5000` |
| `klines.py` | 大周期聚合：`INTERVAL_MINUTES`、`SESSION_GAP_MINUTES`（休市 gap 切段）、`bucket_start` / `session_origin` |
| `realtime_view.py` | 把 `rt_*` ORM 行转成前端已用的字段名（与 `api._to_dict` 同一套约定） |
| `__main__.py` | 命令行入口：`--host/--port`（默认 `127.0.0.1:8000`，也可用 `MONITOR_HOST`/`MONITOR_PORT`），起 uvicorn |
| `__init__.py` | 导出 `monitor` 的 ORM 模型，方便外部脚本复用 |

### `scripts/`（4 个运维脚本）

都不是常驻进程，按需手动跑或挂计划任务：

| 文件 | 干什么 | 常用参数 |
|:--|:--|:--|
| `cleanup_monitor.py` | 按天清理监控库与行情库，默认保留 90 天；快照类"每组留最新一条"，`orders`/`trades`/`trade_rounds`/`daily_pnl` **永不删** | `--days 180`、`--dry-run`、`--vacuum`（需停交易进程）、`--no-market` |
| `rollover_check.py` | 收盘后快速确认「主力有没有变」，约 20 秒、只读不写表；有品种满足换月就退出码 `10`，提示去跑全量 | `--products IC,SM`、`--days 8` |
| `rollover_daily.bat` | 每日 17:30 的更新入口（计划任务或手动），内部调 `python -m vnpy_domestic.rollover.daily --skip-fresh` | — |
| `start_backend.bat` | 一键起监控后端：自动找 conda 的 python、默认 `MONITOR_DB_PATH=仓库同级\monitor.db`、监听 8000 | `--port 8123` |

> 换月表的自动更新不靠这些脚本——父进程里有个守护线程每交易日 17:30 直接跑 `daily`，脚本只是手动入口。

### `data/rollover.json`

**这张表由回测仓（`vnpy_backtester`）按固定规则、用历史日线生成**，回测与实盘读同一份，所以两边的"主力"永远一致。

生成规则（对应 `rollover/core.py` 里的常量）：

- **选主力**：上一个交易日**持仓量（OI）最大**的合约，且当天必须有 bar；
- **防抖**：新合约要**连续 4 天领先**才切换（`lead_days=4`），切换后**冷却 4 天**（`cooldown_days=4`）；
- **交割过滤**：距交割月不足 **5 天**的合约不参选（`DELIVERY_GUARD_DAYS=5`），现金交割品种（`IF/IH/IC/IM/EC`）豁免；
- **后复权**：切月点算复权因子，首段恒为 `1.0`。

结构（84 个品种、447 KB）：

```json
{
  "data_through": "2026-11-27",
  "generated_at": "2026-11-27T17:34:27+08:00",
  "products": {
    "A": { "exchange": "DCE", "segments": [["2010-01-04", "a1009", 1.0], ["2010-01-11", "a1003", 0.9686]] }
  }
}
```

日常由交易机**增量更新**：`rollover.daily` 只取最近 12 天日线、只更新在跑的品种，原子替换后推进 `data_through`；超过 **10 天**没更新时，引擎拒绝拿它判主力并推告警（策略继续跑在老合约上，不会换错）。

### `tests/`（10 个文件，`pytest tests -q`）

测试全部是**纯逻辑测试**：不连 CTP、不写真实库，用假引擎和临时 SQLite 跑，几秒钟出一轮结果。

| 文件 | 覆盖 |
|:--|:--|
| `test_rollover_migrate.py` | 移仓状态机（最大的一份）：先平后开、追单换价、委托被拒、超量成交、串行、看门狗 |
| `test_adjust_factor.py` | 复权因子：预热 / 落盘 / 下单三条路径必须用同一个因子 |
| `test_pnl.py` | 盈亏口径：结算价逐日盯市、浮动盈亏、VWAP 落库 |
| `test_margin.py` | openctp 保证金率解析、合约/品种回退、账户保证金估算 |
| `test_multi_strategy.py` | 同合约多策略的移仓归属（只搬自己的手数） |
| `test_calendar.py` | 交易日历：节假日归属、上一交易日、`trading_days.csv` |
| `test_sessions.py` | 交易时段 / 夜盘窗口：启停与移仓窗口判据 |
| `test_klines.py` | K 线聚合纯函数 |
| `test_kline_dedupe.py` | `klines` 自然键去重（同一根 1m bar 只留一条） |
| `test_fixes.py` | P1 修复的回归用例 |

---

## 💬 交流

有问题、想交流技术细节，欢迎加微信（备注一下 `github` 就行）：

<p align="center">
  <img src="docs/images/wechat.png" alt="微信" width="280">
</p>

---

## 🙏 致谢

本项目基于 [vnpy](https://github.com/vnpy/vnpy)（MIT License）构建。

```
The MIT License (MIT)
Copyright (c) 2015-present, Xiaoyou Chen

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
```

