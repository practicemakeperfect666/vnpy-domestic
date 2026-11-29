# 数据库与 Web 端监控

> **一句话**：交易进程把状态写进**三个 SQLite**（历史 / 实时 / K 线），Web 后端只读它们，用 REST + WebSocket 喂给前端页面。

| 关注点 | 代码位置 |
|:--|:--|
| 历史库（monitor.db）模型 | `vnpy_domestic/monitor/models.py`、`migrate.py`（`SCHEMA_VERSION = 7`） |
| 实时库（realtime.db）模型 | `monitor/realtime_models.py`、`realtime.py`（`REALTIME_SCHEMA_VERSION = 5`） |
| K 线库（market.db）模型 | `monitor/market_models.py`、`market.py`（`MARKET_SCHEMA_VERSION = 1`） |
| 写入线程（队列 + 批量） | `monitor/writer.py:53`（`MonitorWriter`）、`realtime.py`、`market.py` |
| 快照投影（每 3 秒） | `RolloverCtaEngine._snapshot_realtime()`、`monitor/snapshot.py`、`monitor/realtime_snapshot.py:93` |
| 库路径规则 | `vnpy_domestic/config.py:39`（`default_monitor_db_path`）、`web_backend/db.py:22` |
| REST 接口（30 个） | `web_backend/api.py` |
| WebSocket 推送 | `web_backend/ws.py:42`（`build_snapshot`）、`:85`（`broadcast_loop`） |
| 应用入口 / 鉴权 | `web_backend/main.py:54`（`MONITOR_API_KEY`）、`web_backend/__main__.py` |

---

## 1. 三个库各管什么

| 库 | 定位 | 写 | 读 | 规模（本机实测） |
|:--|:--|:--|:--|:--|
| **monitor.db** | 历史与审计 | 交易进程（批量入队） | Web 后端、运维排查 | 0.35 MB |
| **realtime.db** | 当前状态（每 3 秒全量刷新） | 交易进程（快照） | Web 后端（开屏秒开） | 0.05 MB |
| **market.db** | 1 分钟 K 线 | 交易进程（`kline_writer`） | Web 后端（图表） | 0.63 MB |

**路径规则**（`config.py:39`、`web_backend/db.py:22`）：

```
默认：<仓库根>/../monitor.db          → 桌面\vnpy\monitor.db
覆盖：MONITOR_DB_PATH（推荐，必须显式给）
       realtime.db / market.db 从同一目录推导
```

> Web 后端**不会自己推断路径**：没设 `MONITOR_DB_PATH` 会直接报错并打印各平台的设置写法。生产环境务必用绝对路径。

三个库都用 **WAL + `busy_timeout=5000`**（`writer.py:63-64`、`market.py:69`、`web_backend/db.py:41-42`）——交易进程写、Web 进程读，互不阻塞。

> **备份注意**：WAL 模式下每个库旁边都有 `-wal` / `-shm`（运行时必然存在，不是垃圾）。
> 只拷 `.db` 会缺最近未 checkpoint 的数据；运行中删 `-wal` 可能报错或丢事务。
> 正确做法：**连同 `-wal`/`-shm` 一起拷**，或**先停交易进程**（正常退出会自动 checkpoint 并清理）。
> 详见 `11_win运行.md` 第 7 节。

---

## 2. 写入侧：队列 + 单线程 + 批量

三个库同一套模式，交易线程只做一次入队，**从不直接碰磁盘**：

```
交易线程               后台写线程
────────               ──────────
writer.write(obj)  →   queue(maxsize=20000)  →  取一批 → session.commit()
                        │                          └─ 整批失败 → 逐行重试
                        └─ 队列满：丢最旧的一条 + 60 秒限频日志
```

| 设计 | 值 / 行为 | 原因 |
|:--|:--|:--|
| 队列上限 | **20000**（`WRITE_QUEUE_MAX`） | 有界，绝不反压交易线程 |
| 满了怎么办 | 丢最旧、保新 | 监控数据不能拖慢下单 |
| 整批失败 | 记日志 → **逐行重试** | 一行坏数据不该带走整批 |
| 关闭 | `close(timeout)` 尽量把队列发完 | 收盘退出不丢尾数据 |

---

## 3. 表清单

### monitor.db（历史，10 张）

| 表 | 内容 |
|:--|:--|
| `orders` / `trades` | 委托与成交（按账户） |
| `trade_rounds` | 平仓成交 FIFO 配对后的完整交易（胜率/盈亏比口径） |
| `account_history` | 账户快照（权益、可用、保证金…） |
| `account_position_history` | 账户持仓快照（增减仓留痕） |
| `daily_pnl` | 每个交易日的已实现盈亏 |
| `strategy_history` | 策略状态 / 净值点 |
| `logs` | 引擎与策略日志（`account` 区分实盘/模拟盘） |
| `contracts` | 合约规格（乘数、最小变动、保证金率） |
| `settlements` | 上一交易日结算价（逐日盯市用） |

### realtime.db（当前状态，5 张，schema v5）

`rt_account` / `rt_account_position` / `rt_position` / `rt_strategy` / `rt_system`

每张表都带 `account`；一次快照 = 按账户 `delete` 旧行 + `merge` 新行（`realtime.py:122`、`:151`），所以永远只有「当前值」。

### market.db（1 张）

`klines`：`symbol + exchange + account + interval + datetime` 唯一，**Upsert**（重复写不产生重复行）。

---

### 3.4 更新频率 ↔ 后端接口（全表）

| 库 | 表 | 写入时机 / 频率 | 读它的接口 |
|:--|:--|:--|:--|
| monitor | `orders` | **事件驱动**：每笔委托回报 | `/orders`、`/orders/stats`、`/orders/daily_freq` |
| monitor | `trades` | **事件驱动**：每笔成交 | `/trades`、`/trades/slippage` |
| monitor | `trade_rounds` | 每笔**平仓成交**配对后 | `/stats/summary` |
| monitor | `account_history` | **15 分钟**（`ctp_history_interval=900`）+ 进程退出强制一条 | `/account-history`、`/account/daily_pnl`、`/account/margin_series`、`/stats/summary` |
| monitor | `account_position_history` | 同上（15 分钟） | `/account-position-history` |
| monitor | `daily_pnl` | 每笔平仓累加 + 交易日切换 | `/daily_pnl`、`/equity` |
| monitor | `strategy_history` | **15 分钟**（`intraday` 节流命中时） | `/equity` |
| monitor | `logs` | **事件驱动**：每条 `write_log` | `/logs` |
| monitor | `contracts` | 启动时 + 换月切合约后 | `/contract` |
| monitor | `settlements` | 启动后台补齐上一交易日 + 每日 | 无直接接口（引擎取结算价用） |
| realtime | `rt_account` | **3 秒**全量覆盖 | `/realtime/accounts`、`/realtime/snapshot`、`/account/latest`、`/account-intraday-pnl` |
| realtime | `rt_account_position` | **3 秒** | `/realtime/account-positions`、`/realtime/snapshot`、`/account-positions` |
| realtime | `rt_position` | **3 秒** | `/realtime/positions`、`/realtime/snapshot`、`/positions` |
| realtime | `rt_strategy` | **3 秒** | `/realtime/strategies`、`/realtime/strategy-classes`、`/strategies`、`/realtime/snapshot` |
| realtime | `rt_system` | **3 秒** | `/realtime/system`、`/system/latest`、`/realtime/snapshot` |
| market | `klines` | **每根 1 分钟 bar 收尾**（约 1 分钟一条/合约） | `/klines`、`/time` |

三点说明：

- **`/account/latest`、`/positions`、`/account-positions` 读的是 realtime.db**（当前状态），不是历史库——名字容易误解；
- **WS `/ws` 每 3 秒推的快照**= 把 5 张 `rt_*` 一次性打包（`ws.py:42 build_snapshot`），与 realtime.db 同频率；
- `/health` 不读任何表。

---

## 4. 快照：每 3 秒把内存状态投影下来

`RolloverCtaEngine._snapshot_realtime()`（定时器，`snapshot_interval = 3` 秒）：

| 目标 | 做什么 | 频率 |
|:--|:--|:--|
| monitor.db | 账户 / 持仓 / 策略历史 | 3 秒；其中持仓明细限 **15 分钟**一次（`_last_intraday_time >= 900`） |
| realtime.db | 五张 `rt_*` 全量覆盖 | 3 秒 |
| 状态汇总通知 | 飞书 / 钉钉 | 7 分钟（`monitor_interval = 420`） |

失败只写日志、不抛：`realtime.db 快照失败：…`。

---

## 5. Web 后端

### 5.0 位置：后端在本仓库，前端是另一个项目

| | 后端 | 前端 |
|:--|:--|:--|
| 代码位置 | **本仓库** `vnpy-domestic/web_backend/` | **同级目录** `vnpy/web-frontend/`（独立项目） |
| 技术栈 | Python：FastAPI + uvicorn + SQLAlchemy | Vue3 + Vite + Element Plus + ECharts + lightweight-charts |
| 启动 | `scripts\start_backend.bat` → `python -m web_backend`（默认 `127.0.0.1:8000`） | `scripts\start_frontend.bat` → `npm run dev`（vite，默认 `:5173`） |
| 对外提供 | 只有 `/api/*` 和 `/ws` | 页面（`index.html` + `dist/`） |
| 产物 | 无（Python 直接跑） | `npm run build` → `dist/`，生产由静态服务器托管 |

- **开发联调**：前端 vite 已配好代理——`/api → http://127.0.0.1:8000`、`/ws → ws://127.0.0.1:8000`，所以两个都要起；
- **生产**：静态服务器提供 `dist/` 并反代 `/api`、`/ws` 到后端（同源，不触发 CORS）；
- 后端**不含任何前端文件**，也不托管 `dist`。

### 5.1 启动

```bash
export MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db
python -m web_backend --port 8000     # 默认 127.0.0.1:8000（MONITOR_HOST / MONITOR_PORT）
```

### 5.2 REST：30 个接口，四类

| 类别 | 接口 |
|:--|:--|
| **实时（读 realtime.db）** | `/realtime/snapshot`、`/realtime/accounts`、`/realtime/account-positions`、`/realtime/positions`、`/realtime/strategies`、`/realtime/system`、`/realtime/strategy-classes` |
| **历史（读 monitor.db）** | `/account/latest`、`/account-history`、`/account-position-history`、`/account/daily_pnl`、`/positions`、`/account-positions`、`/account-intraday-pnl`、`/daily_pnl`、`/strategies`、`/orders`、`/orders/stats`、`/orders/daily_freq`、`/trades`、`/trades/slippage`、`/logs`、`/system/latest`、`/equity`、`/stats/summary`、`/account/margin_series` |
| **行情 / 指标** | `/klines`（1m 起，按 3/5/15/30/60m 聚合）、`/contract`、`/time` |
| **运维** | `/health` |

### 5.3 WebSocket：3 秒一推

```python
# ws.py
snapshot = await asyncio.to_thread(build_snapshot)              # 同步查询不阻塞事件循环
await asyncio.wait_for(ws.send_json(snapshot), timeout=5.0)     # 慢客户端不拖垮整轮
...
await asyncio.sleep(3)
```

- 推送体 `{"type": "snapshot", ...}`：账户、持仓、策略、系统状态一次给全；
- 慢客户端 5 秒超时后**跳过**，不影响其他连接；
- 前端开屏先拉 `/realtime/*`（本地库毫秒级），再靠 WS 刷新。

### 5.4 鉴权与部署

| 项 | 行为 |
|:--|:--|
| `MONITOR_API_KEY` | 非空时校验 `X-API-Key`，不符返回 401；**预检与文档页放行** |
| CORS | 只给「直连 8000 开发」用；生产同源部署，不触发 |
| 前端 | 后端**不托管** dist：生产由静态服务器提供 `web-frontend/dist` + 反代 `/api`、`/ws` |
| 连接 | `web_backend/db.py` 每条连接都设 `busy_timeout=5000`，WAL 下写不挡读 |

---

## 6. 一张图

```
交易子进程（vnpy-domestic）
  ├─ MonitorWriter  ─┐
  ├─ RealtimeWriter ─┼─ 三个 SQLite（WAL）
  └─ MarketWriter   ─┘        │
                              ▼
              web_backend（本仓库，Python，只读为主）
                       ├─ REST /api/* ──┐
                       └─ WS /ws 每3秒 ─┤
                                        ▼
                     静态服务器同源（dist + 反代 /api、/ws）
                                        │
                                        ▼
                    web-frontend（另一个项目，Vue3/Vite 构建出 dist）
```

---

## 7. 排错

| 症状 | 原因 | 处理 |
|:--|:--|:--|
| 启动报「未设置 MONITOR_DB_PATH」 | 没设环境变量 | 按报错里的示例设绝对路径 |
| 页面能开但没数据 | 指向了另一个库（实盘/模拟盘混淆） | 确认 `MONITOR_DB_PATH` 指向要看的那个库 |
| 实时页不动 | WS 没连上 / 反向代理没转发 `/ws` | 查浏览器 Network、代理的 `Upgrade` 头 |
| 数据停在几分钟前 | 写队列满或交易进程已退出 | 看日志 `monitor 本批 N 行里有 M 行写失败` |
| 启动报 schema 版本过新 | 库被更新版本写过 | 升级代码（`SCHEMA_VERSION=7` / `REALTIME_SCHEMA_VERSION=5` / `MARKET_SCHEMA_VERSION=1`） |
| `database is locked` | 非 WAL 或长事务 | 确认三个库都是 WAL；`busy_timeout` 已设 5 秒 |
| 图表时间对不上 | 时区 / 交易日归口 | K 线按 bar 起点；交易日按「夜盘 20:00 后归下一交易日」 |
