> **位置说明**：本文件原为独立仓库 `web-backend` 的 README，代码已并入 `vnpy-domestic` 仓库（`web_backend/` 目录），启动用 `python -m web_backend`（仓库根目录）。

<div align="center">

# web-backend

**vnpy-domestic 的 Web 监控后端（只读）**

![Python](https://img.shields.io/badge/python-3.10+-blue?style=flat-square&logo=python)
![FastAPI](https://img.shields.io/badge/fastapi-0.100+-009688?style=flat-square&logo=fastapi)
![SQLAlchemy](https://img.shields.io/badge/sqlalchemy-2.0+-d71f00?style=flat-square&logo=sqlalchemy)
![License](https://img.shields.io/badge/license-MIT-lightgrey?style=flat-square)

</div>

---

## 📖 简介

`web-backend` 是一个 FastAPI + SQLAlchemy 2.0 服务，把交易进程写入的监控数据以只读 REST API + WebSocket 推流的方式暴露给前端。

交易进程（[vnpy-domestic](https://github.com/practicemakeperfect666/vnpy-domestic)）用 `MonitorWriter` 把数据写进 `monitor.db`；本服务只读这个 SQLite 文件，表结构直接 import 交易进程的 `vnpy_domestic.monitor.models`（不再另存副本），不接 CTP、不碰交易进程——交易挂了监控照样查历史。

## 🏗️ 架构

```
[交易进程 vnpy-domestic]              [本服务]
    │ MonitorWriter 写库                │
    ▼                                    ▼
 monitor.db ──────────────────> FastAPI（REST + WS）
   (SQLite, WAL)             只读        │
                                         ▼
                              web-frontend（Vue 3）
```

## ✨ 功能

- **19 个只读 REST 接口**：账户 / 持仓 / 订单 / 成交 / 盈亏 / 策略 / 净值 / 逐日盈亏 / K 线 / 日志 / 系统指标 / 合约
- WebSocket `/ws` 每 3 秒增量推送（id 游标，只推新行）
- 双账户感知（`real` / `simnow`），通过 `account` 查询参数过滤；净值 / 保证金曲线按账户分别聚合，不会互相覆盖
- SQLite WAL 模式 + `busy_timeout`，与写进程安全并发
- **CORS 白名单**：默认只放行本机 Vite，可用环境变量扩展
- **可选 API Key**：`MONITOR_API_KEY` 设置后 REST / WS 都要带 token（默认关闭，不影响本地使用）
- 内置 demo 数据生成器（`seed_demo.py`），无实盘账户也能本地联调
- 附带 `deploy/nginx.conf.example`（HTTPS + Basic Auth + WS + gzip）

## 📡 API 概览

所有接口支持可选 `account`（部分支持 `strategy`）查询参数过滤；不传则返回全部账户。

| Method | Path | 说明 |
| :----- | :---------------------- | :--------------------------------------------- |
| GET    | `/api/account/latest`   | 每个账户最新资金快照 |
| GET    | `/api/positions`        | 最新策略持仓（逐笔 `pnl` / 逐日 `pnl_mtm`） |
| GET    | `/api/account-positions`| 最新 CTP 账户级持仓 |
| GET    | `/api/account-intraday-pnl`| 账户当日已实现/浮动盈亏 |
| GET    | `/api/strategies`       | 最新策略状态 + 已实现/浮动盈亏 |
| GET    | `/api/orders`           | 最近订单（按订单号去重） |
| GET    | `/api/orders/stats`     | 今日订单状态汇总 |
| GET    | `/api/orders/daily_freq`| 按日 + 账户 + 策略的下单/撤单频次 |
| GET    | `/api/trades`           | 最近成交 |
| GET    | `/api/daily_pnl`        | 策略每日**平仓已实现**盈亏历史（引擎退出时落库） |
| GET    | `/api/daily_mtm`        | **逐日盈亏（盯市）**：每策略每天取 `strategy_intraday` 最后一条，算权益差 |
| GET    | `/api/logs`             | 最近策略/引擎日志 |
| GET    | `/api/system/latest`    | 最新 CPU/内存/磁盘/运行时长 |
| GET    | `/api/time`             | 服务器北京时间 |
| GET    | `/api/klines`           | K 线（1m 基准，聚合 3/5/15/30/60m） |
| GET    | `/api/stats/summary`    | 策略成交回合统计（胜率/盈亏比等） |
| GET    | `/api/equity`           | 净值曲线（日频/日内） |
| GET    | `/api/account/margin_series` | 账户资金/保证金序列 |
| GET    | `/api/contract`         | 合约信息（按 symbol，含 openctp 保证金率） |
| WS     | `/ws`                   | 每 3 秒增量推送（id 游标） |

### 数据口径（容易看混的地方）

| 字段 / 接口 | 口径 |
| :-- | :-- |
| `/api/equity` 的 `equity` | 直接用 CTP 的 `balance`（动态权益，已含浮动盈亏，**不要再加 `pnl`**） |
| `/api/account-intraday-pnl` | `realized_pl` = 当日已实现（逐日盯市，隔夜仓按昨结算）；`floating_pl` = CTP 持仓浮盈 |
| `/api/strategies` 的 `pnl` | Σ `trade_rounds`（开仓价）+ 当前浮动（开仓价），是"累计盈亏"，和当日盯市不是一回事 |
| `/api/strategies` 的 `update_time` | 引擎最后一次写状态的时间。正常每 3 秒更新；超过 2 分钟没变说明引擎已停写（前端据此显示「数据停滞」） |
| `/api/daily_mtm` 的 `pnl` | 当日 `equity` − 上一交易日 `equity`；`equity = realized_pl + floating_pl`，是该策略**当日盈亏**（每日归零，不是权益曲线） |
| `/api/daily_pnl` 的 `cumulative_pl` | 与当日 `realized_pl` 同值（同一交易日多次退出累加），**不是**跨日累计 |
| `/api/stats/summary` 的收益率 | 累计平仓盈亏 ÷ 当前权益，近似值 |
| 权益 / 保证金曲线 | 按 `(account, 时间桶)` 分组，双账户各一条线 |

> `settlements`（每账户每日结算价）也在 `monitor.db` 里，由交易进程写入、用于隔夜仓盯市；目前没有对外接口。

## ⚙️ 环境变量

| 变量 | 默认 | 说明 |
| :-- | :-- | :-- |
| `MONITOR_DB_PATH` | `monitor.db`（当前目录） | 只读的监控库路径，建议写绝对路径 |
| `MONITOR_ALLOWED_ORIGINS` | `http://127.0.0.1:5173,http://localhost:5173` | CORS 白名单，逗号分隔；同源部署（nginx）时不用配 |
| `MONITOR_API_KEY` | 空（不鉴权） | 设置后 REST 需请求头 `X-API-Key` 或 `?token=`；WebSocket 需 `?token=`。留空保持向后兼容 |

启用 API Key 时，浏览器直连会 401——前端需要在 axios 和 WS URL 上带 token。**只给浏览器用的话，更推荐 nginx Basic Auth**（前端零改动）。

## 🔒 安全说明

默认姿态是"只许本机"：

- 无鉴权、`allow_origins` 只放行本机 Vite
- **启动时请绑 `127.0.0.1`**：`--host 127.0.0.1`
- 数据包含账户资金、持仓、成交，**不要直接暴露公网端口**

需要公网/局域网多人访问时，按下面做（缺一不可）：

1. 后端只监听 `127.0.0.1:8000`
2. nginx 监听 80/443，反向代理 `/api` 与 `/ws`
3. 加 Basic Auth（或 nginx `allow/deny` 限定 IP 段）
4. 上 HTTPS——Basic Auth 走明文 HTTP 等于没设
5. 云安全组 / 防火墙只放行 80/443

可直接改的模板：[`deploy/nginx.conf.example`](./deploy/nginx.conf.example)（含 HTTPS 跳转、Basic Auth、history 路由回落、`/ws` Upgrade、gzip）。

## 🧪 测试

```bash
python -m pytest tests/test_klines.py -q
```

目前只有 `tests/test_klines.py`（K 线聚合纯函数，不碰数据库）。新增接口建议用临时 SQLite + `TestClient` 补集成测试。

## 📁 项目结构

```
web-backend/
├── pyproject.toml
├── deploy/
│   └── nginx.conf.example   # 公网部署模板（HTTPS / Basic Auth / WS / gzip）
├── tests/
│   └── test_klines.py       # K 线聚合单测
└── web_backend/
    ├── main.py        # FastAPI 入口 + lifespan + CORS / 可选 API Key
    ├── api.py         # REST 接口（含 /api/daily_mtm）
    ├── ws.py          # WebSocket 广播（可选 token 校验）
    ├── db.py          # 引擎 + session 工厂
    ├── （无 models.py：表结构 import 自 vnpy_domestic）
    └── seed_demo.py   # demo 造数
```

> 表结构只有一份，在 `vnpy-domestic/vnpy_domestic/monitor/models.py`；本服务 `import` 它，不再维护副本（因此部署环境里需要装 vnpy-domestic，或与交易进程共用同一个环境）。

## 🚀 安装与使用

安装依赖、指向 `monitor.db` 启动服务、demo 造数、生产部署等完整步骤见 vnpy-domestic 主仓库的 [docs/web监控与部署.md](https://github.com/practicemakeperfect666/vnpy-domestic/blob/main/docs/web%E7%9B%91%E6%8E%A7%E4%B8%8E%E9%83%A8%E7%BD%B2.md)。

独立启动（推荐，和交易进程完全分离）：

```bash
cd web-backend
python -m web_backend                      # 默认 127.0.0.1:8000
python -m web_backend --port 8123          # 换端口
MONITOR_DB_PATH=/path/monitor.db python -m web_backend
```

Windows 双击 `start_backend.bat`，Linux 用 `./start_backend.sh`；
systemd 用 `deploy/web-backend.service`。**关掉后端不影响交易，交易没开也能起后端**。

最小启动：

```bash
export MONITOR_DB_PATH=/path/to/monitor.db      # Windows: $env:MONITOR_DB_PATH='...'
python -m uvicorn web_backend.main:app --host 127.0.0.1 --port 8000
```

## 🔗 相关项目

- [vnpy-domestic](https://github.com/practicemakeperfect666/vnpy-domestic) —— 写 `monitor.db` 的交易核心
- [web-frontend](https://github.com/practicemakeperfect666/web-frontend) —— 消费本服务的 Vue 3 面板

## 📄 License

本项目采用 [MIT License](./LICENSE)。

```
MIT License

Copyright (c) 2026 web-backend contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
