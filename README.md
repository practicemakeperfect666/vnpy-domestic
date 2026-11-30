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

  <h1 style="font-size:3.2rem; margin:0.4rem 0">vnpy-domestic</h1>
  <p style="font-size:1.15rem; margin:0.2rem 0">
    <b>基于 <a href="https://github.com/vnpy/vnpy">vnpy</a> 框架的国内 CTP 全自动量化交易工具</b>
  </p>
  <p style="font-weight:300; font-size:1rem; margin:0.2rem 0">
    自动换月移仓 · 实盘/模拟盘双账户 · 无人值守 · 手机可控 · Web 监控
  </p>
  <br>
</div>

---

## 🎯 为什么用它

原生 vnpy 是一套很好的框架，但它不管你换月、不管你半夜挂没挂、也不管你两个账户怎么看盘。
**vnpy-domestic 把这些「实盘里迟早要自己写一遍」的东西补齐**——不修改 vnpy 源码，靠继承 `CtaEngine` 和 `BarGenerator` 叠加，升级 vnpy 不会冲突。

| 实盘里的痛点 | 这里的做法 |
|:--|:--|
| 主力换月要盯盘手动操作，容易错过行情 | 从**换月复权表**读主力，空仓直接切、有仓**先平后开**自动移仓 |
| 回测和实盘用两套算法判主力，对不上 | 两边读**同一份** `data/rollover.json` |
| 集合竞价 tick 时间戳错位（20:59 → 21:00） | `MyBarGenerator` 自动校正 |
| 午休 / 小节间歇的无效 tick 污染 K 线 | 按交易时段过滤，跨段 volume 增量累加 |
| 无人值守，半夜出事没人知道 | 钉钉 / 飞书推送；异常分级，关键告警不会被刷掉 |
| 想停一下策略，还得连远程桌面 | 飞书群里 `@机器人 停止` / `重启` |
| 实盘、模拟盘要开两个终端看盘 | 一块 Web 面板合并看，可分别启停 |

---

## 🚀 快速开始

上手只要三步。

**① 装**（Python ≥ 3.10，依赖全在 `pyproject.toml`，含监控后端）

```bash
cd vnpy-domestic && pip install -e .
```

**② 配**（每个账户目录一份 `.vntrader`，实盘 / 模拟盘结构相同）

```text
实盘\
├─ .vntrader\
│  ├─ secrets.yaml               ← simnow 账号 / 通知 / 飞书机器人
│  ├─ cta_strategy_setting.json  ← 策略清单与参数
│  └─ vt_setting.json            ← 数据源（akshare）
└─ strategies\                   ← 策略代码，一个策略一个 .py
```

```bat
mkdir 实盘\strategies      模拟盘simnow\strategies
mkdir 实盘\.vntrader       模拟盘simnow\.vntrader
```

**③ 跑**

```bat
:: 模拟盘
cd 模拟盘simnow
set CTP_MODE=simnow
python run_cta.py

:: 实盘（凭证见下）
cd 实盘
set CTP_MODE=real
python run_cta.py
```

> 实盘凭证全走环境变量、不落盘：
> `CTP_USER` / `CTP_PASSWORD` / `CTP_BROKER` / `CTP_TD_SERVER` / `CTP_MD_SERVER` / `CTP_APPID` / `CTP_AUTHCODE`。

完整步骤（建目录、策略写法、四窗口日常启动）见 [Windows 运行](docs/11_win运行.md)，服务器部署见 [Linux 部署](docs/12_linux部署.md)。

---

## 🧩 五块能力

每块都能单独用，组合起来才是一套能无人值守跑实盘的流程。

### 1️⃣ 双账户：实盘 + 模拟盘

一份代码、两个进程，靠 `CTP_MODE` 切配置，**互不影响**：

| | 实盘 | 模拟盘 |
|:--|:--|:--|
| 启动 | `CTP_MODE=real` + 7 个 `CTP_*` 环境变量 | `CTP_MODE=simnow` + `secrets.yaml` |
| 工作目录 | `实盘\` | `模拟盘simnow\` |
| 飞书控制端口 | 3000 | 3001 |
| 数据隔离 | `.vntrader` 按 cwd 隔离；三个监控库共享，靠 `account` 列区分 | 同左 |

`@实盘机器人 停止` 只停实盘，模拟盘继续跑——持仓、盈亏、通知都不串。

### 2️⃣ 主力连续合约与移仓换月

- **主力从表里读**：`data/rollover.json`，`data_through` 超 10 天拒绝判主力；表里没有的品种不回退新浪
- **空仓换月**：直接切 `vt_symbol` + 重新 `on_init`，丢掉旧合约的价格类变量
- **有仓移仓**：冻结 → 撤单复查 → **平旧 → 开新** → 切合约 → 重启策略
  - 每腿最多追 **3 轮**：最新对手价 ± 3 跳，只报剩余手数，撤干净才报下一轮
  - 失败只有三种收场：补回旧仓 / 补满新腿 / 停策略人工接管
- **一次只移一个实例**：串行队列 + 看门狗（10 分钟卡死强制释放，不堵后面）
- **指标不断层（可选）**：`ROLLOVER_ADJUST_PRICES=1` 时 tick / bar / 成交 / 委托走复权价，下单再除回真实价

### 3️⃣ 钉钉 / 飞书通知

交易线程**只入队**，HTTP 在后台线程发；`🚨` 开头走独立小队列，状态汇总刷屏也挤不掉它；发送失败写日志不会反过来再触发通知（回环保护）。

| 阶段 | 会推什么 |
|:--|:--|
| **盘前**（08:45 / 20:45） | 启动 + 硬件信息、账户报告、换月检查汇总、换月表过期 🚨、保证金率 / 结算价缺失 ⚠️、`.manual_stop` 提示 ⏸、待移仓等待 ⏳ |
| **盘中** | 成交（含开仓批次 / 持有时间）、拒单 ❌、撤单 🟡、移仓每一步、移仓异常 🚨、7 分钟状态汇总、7 分钟账户报告、断连 🔴 / 恢复 🟢、看门狗 🚨、飞书指令回复 |
| **盘后** | 日报（15:00–20:45 退出才标完整）、收盘持仓对账（一致也发 ✅）、17:30 换月表更新、18:00 过期提醒 📅、节前休市、日历覆盖不足、关机 |

### 4️⃣ 飞书启停机器人

群里 `@机器人 停止 / 重启`，跑在**父进程**（常驻，非交易时段也能用）：

- 一个账户一个自建应用 + 一个端口（3000 / 3001），**@谁控谁**
- 只认两个词：含「停止」→ stop、含「重启」→ restart（「重新启动」不认，stop 优先）
- 停止会落 `.vntrader/.manual_stop`，进程重启后仍保持停止，需显式「重启」恢复
- 回调只入队、由父进程执行；`message_id` 去重；`verification_token` 为空时出于安全不启用

### 5️⃣ Web 监控

```text
[实盘进程]      [模拟进程]
     │ 写 realtime.db（3 秒快照）/ monitor.db（历史）/ market.db（1 分钟 K 线）
     ▼
[web-backend :8000]  只读，30 个 REST + /ws 每 3 秒推送
     ▼
[web-frontend]  策略卡片 → 详情（净值 / 回撤 / K 线 / 合约 / 持仓），顶部切「全部 / 实盘 / 模拟」
```

后端与交易核心同仓库（`web_backend/`），**停掉交易进程照样查历史**。

---

## 🕐 一个交易日怎么跑

| 时间 | 系统做什么 | 你会收到 |
|:--|:--|:--|
| **08:45** | 父进程拉起子进程 → 连 CTP → 加载策略 → 判定是否换月 | 启动通知、账户报告、换月汇总 |
| **09:00–15:00** | 按策略开平仓、移仓换月、每 7 分钟汇总 | 成交、拒单、移仓每一步、状态汇总 |
| **15:00** | 发日报、CTP 与账本对账、落库 | 日报、对账结果（差异逐合约列出） |
| **17:30** | 守护线程增量更新换月表 | 更新结果（失败 🚨） |
| **20:45** | 夜盘再来一轮 | 同早上 |
| **02:30** | 夜盘退出 | 关机通知 |

---

## ⚠️ 适用边界

**不适合锁仓策略。** 同一合约同时持多空（趋势 + 反向对冲、网格双边成交这类）不会被自动处理：

- CTP 持仓**没有策略标签**，引擎只能拿到账户在该合约上的多空总量
- DCE / CZCE / GFEX 是**净持仓交易所**，CTP 只回一条 `Direction.NET`，多空已合并，**无从归因**
- 所以移仓一旦检测到多空双开，会**跳过并告警**「多空双向持仓，请手工处理」

锁仓类策略请手工移仓，或拆到两个 CTP 账户 / 同品种不同月份。

---

## 🗂️ 工程结构

```text
vnpy-domestic/
├── run_cta.py          实盘入口（父进程守护 + 子进程交易）
├── vnpy_domestic/      交易核心：domain / execution / pnl / rollover /
│                       monitor / notify / feishu / datafeed / RolloverCtaEngine
├── web_backend/        监控后端（FastAPI，随 pip 一起装）
├── data/rollover.json  换月复权表（回测仓生成，84 品种）
├── scripts/            4 个运维脚本
├── tests/              10 个 pytest 文件
└── docs/               16 篇文档
```

**运维脚本**（都不是常驻进程，手动跑或挂计划任务）：

| 脚本 | 干什么 |
|:--|:--|
| `cleanup_monitor.py` | 按天清理快照与 K 线（默认留 90 天）；成交、配对、日盈亏**永不删** |
| `rollover_check.py` | 约 20 秒确认主力有没有变，只读；有变化退出码 `10` |
| `rollover_daily.bat` | 17:30 更新入口（父进程也会自动跑，脚本只是手动入口） |
| `start_backend.bat` | 一键起监控后端（自动找 conda python、默认库路径、8000 端口） |

**换月表 `data/rollover.json`** 由回测仓按固定规则、用历史日线生成，回测与实盘读同一份：

- 选主力：上一交易日**持仓量（OI）最大**且当天有 bar
- 防抖：新合约**连续 4 天领先**才切，切后**冷却 4 天**
- 交割过滤：距交割月不足 **5 天**不参选（`IF/IH/IC/IM/EC` 现金交割豁免）
- 后复权：切月点算因子，首段恒 `1.0`，形如 `["2010-01-04", "a1009", 1.0]`

日常由交易机增量更新（只取最近 12 天、只更在跑的品种，原子替换后推进 `data_through`）；超 10 天未更新则拒绝判主力并告警。

> 目录树、两个包的文件级说明、tests 覆盖范围见 [项目结构](docs/15_项目结构.md)。

---

## 📚 文档

16 篇，按「先看懂规则 → 再看懂实现 → 最后部署」排列，每篇都能独立读：

| 文档 | 内容 |
|:--|:--|
| [0 交易所的规则](docs/0_交易所的规则.md) | 六大交易所的交易 / 交割 / 强平规则 |
| [1 tick数据与k线合成器](docs/1_tick数据与k线合成器.md) | tick 过滤、`MyBarGenerator`、成交时段 |
| [2 akshare与vnpy合成K线差异](docs/2_akshare与vnpy合成K线差异.md) | 时间轴与根数的差异 |
| [3 父进程交易区间判断](docs/3_父进程交易区间判断.md) | 交易日判断、子进程启停、日历 |
| [4 主力连续合约](docs/4_主力连续合约.md) | 主力判定、换月表、后复权 |
| [5 自动移仓换月](docs/5_自动移仓换月.md) | 移仓全流程、追单、失败收场、看门狗 |
| [6 钉钉飞书通知](docs/6_钉钉飞书通知.md) | 通道、队列、回环保护、事件清单 |
| [7 飞书启停机器人](docs/7_飞书启停机器人.md) | 自建应用、双账户、指令、排错 |
| [8 数据库与web端监控](docs/8_数据库与web端监控.md) | 三个库、写入模型、REST / WS |
| [9 订单与盈亏统计](docs/9_订单与盈亏统计.md) | `vt_orderid`、状态流转、延迟口径、两套盈亏、对账 |
| [10 人工开关仓的影响](docs/10_人工开关仓的影响.md) | 手工开平仓后账本会怎么偏、怎么查 |
| [11 win运行](docs/11_win运行.md) | Windows：环境、目录、配置、运行、Web |
| [12 linux部署](docs/12_linux部署.md) | Ubuntu：systemd、nginx、凭证、验证 |
| [13 策略书写指南](docs/13_策略书写指南.md) | 高周期策略写法与初始化要求 |
| [14 策略加密](docs/14_策略加密.md) | Cython 编译成 `.pyd` / `.so` |
| [15 项目结构](docs/15_项目结构.md) | 分层、目录树、文件级说明、脚本、tests |

---

## 📝 更新日志

### v0.2.3（2026-11）

- **主力连续合约 / 自动移仓**：判定、换月表、后复权统一整理成文档；移仓固定**先平后开**（去掉 `ROLLOVER_CLOSE_FIRST` 开关），失败只剩三种收场
- **移仓串行 + 看门狗**：一次只移一个实例，其余排队；卡死 10 分钟强制释放锁、停策略、报警
- **撤单重试改追单**：每腿 3 轮，最新对手价 ± 3 跳，只报剩余，撤不掉立即停手
- **被拒 / 超量必报**：`REJECTED` 每腿一次；`filled > remaining` 抛 `OverfillError` 直接停策略，不自动回滚
- **订单延迟口径重做**：`queue_delay_ms`（发单 → 首个非 `SUBMITTING` 回报）与 `cancel_delay_ms`（撤单 → `CANCELLED`），删掉 `trades.delay_ms`
- **CTP 发单锁**：`order_ref += 1` 非原子，多线程会撞号，`run_cta` 里加模块级锁
- **双账户订单去重**：`/orders` 等接口按 `(account, vt_orderid)` 取最新，两账户撞号不再互相吞单
- **平仓无匹配不计盈亏**：找不到开仓批次只告警跳过，绝不拿账户成本价硬凑
- **监控后端并入本仓库**：`web_backend` 随 `pip install -e .` 一起装好
- **文档**：`docs/` 重写为 16 篇

<details>
<summary>v0.2.2（2026-11）</summary>

- **结算价入库**：`settlements` 表按账户存上一交易日结算价，逐日盯市用它，拿不到回退 CTP 成本价
- **盈亏双口径**：策略卡用开仓价口径，权益曲线用逐日盯市，两套数字各司其职
- **保证金率走 openctp**：多 / 空分别取，合约缺失按品种中位数，再兜底 8%
- **稳定性**：通知改异步队列、事件线程看门狗（300 秒无事件自动重启）
- **飞书控制按账户**：各一个自建应用、各占一个端口，@谁控谁
- **策略级持仓归属**：移仓手数以本策略批次为准；锁仓不支持自动移仓
- **换月表自更新闭环**：`rollover_check.py` + `rollover/daily.py` + 父进程 17:30 守护线程
- **代码规范**：`[tool.ruff]` 配置，`ruff check` 从 162 条收到 34 条

</details>

---

## 💬 交流

有问题、想交流技术细节，欢迎加微信（备注一下 `github` 就行）：

<p align="center">
  <img src="docs/images/wechat.png" alt="微信" width="260">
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
