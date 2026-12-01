# Windows 运行

> **一句话**：一个账户一个**目录**（cwd）+ 一份 `.vntrader`，各自 `python run_cta.py`；实盘/模拟盘 = 两个窗口 + 两个 `CTP_MODE`，共用同一套监控库。

依赖统一写在 `pyproject.toml` 里，一条 `pip install -e .` 就能装齐；CTP 凭证由 `run_cta.py:88` 的 `load_ctp_setting()` 加载，常驻的父进程则从 `run_cta.py:645` 的 `run_parent()` 启动。交易进程之外，监控后端用 `scripts\start_backend.bat` 拉起（内部是 `python -m web_backend`），前端是**同级目录** `web-frontend` 里的独立工程、用 `scripts\start_frontend.bat` 跑 `npm run dev`。策略代码放在 `<账户目录>/strategies/`，vnpy 只从**当前工作目录**下的 `strategies` 加载，所以启动前必须先 `cd` 到账户目录。

---

## 1. 全景

### 1.1 从零到跑起来

```
① 装环境            ② 取代码 + 建目录        ③ 配账户              ④ 跑交易             ⑤ 起 Web
conda create ──► git clone ×2 ──► mkdir 账户目录 ──► 写 secrets.yaml ──► python run_cta.py ──► python -m web_backend
pip install -e .                  mkdir strategies   写 setting.json       （两个窗口）        npm run dev
```

| 步骤 | 做什么 | 产出 |
|:--|:--|:--|
| ① 环境 | conda 建环境 + `pip install -e .` | 能 `import vnpy_ctp` |
| ② 取代码 + 建目录 | clone 两个仓库 + `mkdir 实盘\模拟盘simnow`（各带 `strategies\`） | 仓库 + 前端 + 两个账户目录 |
| ③ 配账户 | `.vntrader/secrets.yaml` + `cta_strategy_setting.json` + `strategies\*.py` | 能连柜台、能加载策略 |
| ④ 跑交易 | 实盘/模拟盘各开一个窗口 | 三个库开始写入 |
| ⑤ 起 Web | 后端 + 前端 | 浏览器看到面板 |

### 1.2 跑起来以后的数据流

```
实盘目录（cwd=实盘\）                     模拟盘目录（cwd=模拟盘simnow\）
  CTP_MODE=real                            CTP_MODE=simnow
  python run_cta.py                        python run_cta.py
        │                                        │
        └───────────────┬────────────────────────┘
                        ▼  写
        Desktop\vnpy\  monitor.db（历史）
                       realtime.db（3 秒快照）
                       market.db（1 分钟 K 线）
                        │  只读 + WebSocket
                        ▼
              web_backend（127.0.0.1:8000）
                        │  /api/* + /ws
                        ▼
        vite dev（127.0.0.1:5173）
                        ▼
                    浏览器面板
```

---

## 2. 环境（一次性）

```bat
:: 1) conda 建环境（本项目实测 Python 3.12）
conda create -n vnpy python=3.12 -y
conda activate vnpy

:: 2) 装依赖（pyproject 已声明；-e 改源码不用重装）
cd vnpy-domestic
pip install -e .

:: 3) TA-Lib
pip install TA_Lib-0.6.8-cp312-cp312-win_amd64.whl
```

| 包 | 版本要求 | 用途 |
|:--|:--|:--|
| `vnpy` | ≥ 4.3.0 | 框架 |
| `vnpy_ctastrategy` | ≥ 1.4.1 | CTA 引擎 |
| `vnpy_ctp` | ≥ 6.7.11.4 | CTP 柜台接口 |
| `vnpy_sqlite` | ≥ 1.1.3 | 默认数据存储 |
| `akshare` / `requests` / `pyyaml` | — | 行情源 / 通知 / 配置 |

本机实测（2026-11）：Python 3.12.12、`vnpy 4.3.0`、`vnpy_ctp 6.7.11.4`、`vnpy_ctastrategy 1.4.1`、`vnpy_sqlite 1.1.3`。

**验证**：

```bat
python -c "import vnpy, vnpy_ctp, vnpy_ctastrategy; print('ok')"
```

---

## 3. 取代码、建目录

### 3.1 取代码

```bat
cd C:\Users\你的用户名\Desktop\vnpy
git clone https://github.com/practicemakeperfect666/vnpy-domestic.git vnpy-domestic
git clone https://github.com/practicemakeperfect666/web-frontend.git web-frontend      :: 前端是独立项目
```

### 3.2 建账户目录（**要自己建**，不在仓库里）

```bat
cd C:\Users\你的用户名\Desktop\vnpy
mkdir 实盘\strategies
mkdir 模拟盘simnow\strategies

:: .vntrader 首次运行会自动生成；想先把 secrets.yaml 写进去，就先建
mkdir 实盘\.vntrader
mkdir 模拟盘simnow\.vntrader
```

```
Desktop\vnpy\
├─ vnpy-domestic\        ← 本仓库（代码 + docs + scripts）
├─ web-frontend\         ← 前端（独立仓库，npm 工程）
├─ 实盘\                 ← 账户目录（自己建）
│   ├─ .vntrader\        ← 配置与状态
│   └─ strategies\       ← 策略代码
├─ 模拟盘simnow\         ← 另一个账户目录（同上）
├─ monitor.db            ← 历史/审计（两个账户共用）
├─ realtime.db           ← 实时状态快照
├─ market.db             ← 1 分钟 K 线
└─ monitor.db-wal / -shm ← SQLite WAL 运行时文件（自动生成）
```

### 3.3 策略类放哪

**放在 `<账户目录>\strategies\` 下**，一个策略一个 `.py`：

```
实盘\
└─ strategies\
    └─ short_dual_ma.py     ← 文件名就是模块名
```

三条规则：

| 规则 | 说明 |
|:--|:--|
| 目录位置 | 必须是**当前工作目录**下的 `strategies\`；vnpy 扫的是 `Path.cwd()/"strategies"`，不是仓库里的 |
| 文件命名 | 文件名即模块名，用合法标识符（`short_dual_ma.py` → 模块 `strategies.short_dual_ma`） |
| 类名 | 必须继承 `CtaTemplate`，且与 `cta_strategy_setting.json` 里的 `class_name` **完全一致** |

启动时 vnpy 会把该目录下所有 `.py` 导入并 **reload**，所以改完策略重启进程即可生效，不用重装。

### 3.4 三个库各管一摊

（`realtime.db` / `market.db` 从 `MONITOR_DB_PATH` 的目录推导）

| 库 | 内容 | 谁写 | 能删吗 |
|:--|:--|:--|:--|
| `monitor.db` | 委托/成交/配对/账户历史/日盈亏/日志/合约/结算（10 张表） | 交易进程（批量入队） | ❌ 丢历史与绩效 |
| `realtime.db` | `rt_account` / `rt_position` / `rt_strategy` 等 5 张 | 交易进程（每 3 秒覆盖） | ✅ 可删，3 秒重建 |
| `market.db` | `klines`（1 分钟 K 线） | 交易进程（每根 bar） | ⚠️ 可删，图表历史会丢 |

> 两个账户**共用这三个库**，靠每行 `account` 字段（`real` / `simnow`）区分；详见 `8_数据库与web端监控.md`。

---

## 4. 账户配置（每个账户目录各一份）

```
实盘\
├─ .vntrader\
│   ├─ secrets.yaml                 ← 手写：simnow 凭证 / 通知 / 飞书控制
│   ├─ cta_strategy_setting.json    ← 手写：策略清单
│   ├─ cta_strategy_data.json       ← 自动生成：策略持久化（pos/lots/变量）
│   ├─ vt_setting.json              ← 数据源（如 akshare）
│   ├─ trading_times.csv            ← 自动生成：交易时段
│   └─ database.db                  ← vnpy_sqlite
└─ strategies\                      ← 策略代码
    └─ your_strategy.py
```

### 4.1 实盘凭证 → 环境变量（不落盘）

```bat
set CTP_MODE=real
set CTP_USER=你的资金账号
set CTP_PASSWORD=密码
set CTP_BROKER=经纪商代码
set CTP_TD_SERVER=tcp://交易前置:端口
set CTP_MD_SERVER=tcp://行情前置:端口
set CTP_APPID=产品名称
set CTP_AUTHCODE=授权码
```

`load_ctp_setting()`（`run_cta.py:88`）读这些；缺 `CTP_USER`/`CTP_PASSWORD` 会返回空配置 → 子进程报「CTP 配置加载失败」退出。

### 4.2 模拟盘凭证 → `secrets.yaml`

```yaml
simnow_user: "你的 simnow 账号"
simnow_password: "密码"
```

simnow 的服务器/broker/产品名在代码里写死（`182.254.243.31:30003/30013`、`9999`、`simnow_client_test`），**只需账号密码**。

同一份 `secrets.yaml` 还放通知与飞书控制（详见 `6_钉钉飞书通知.md`、`7_飞书启停机器人.md`）：

```yaml
notify_type: "both"
dingtalk_webhook: "..."
dingtalk_secret: "..."
feishu_webhook: "..."
feishu_app_id: "cli_xxx"          # 飞书控制（可选）
feishu_verification_token: "xxx"
feishu_bot_open_id: "ou_xxx"
```

### 4.3 策略清单 `cta_strategy_setting.json`

```json
{
    "rb_dual_ma": {
        "class_name": "ShortDualMaStrategy",
        "vt_symbol": "rb2701.SHFE",
        "setting": { "fast_period": 10, "slow_period": 30, "bar_window": 30 }
    }
}
```

- `class_name` 必须与 `strategies/` 里的类名一致；
- `vt_symbol` 写当前主力即可，换月会自动切（见 `5_自动移仓换月.md`）。

### 4.4 数据源 `vt_setting.json`

```json
{
    "datafeed.name": "akshare",
    "datafeed.username": "",
    "datafeed.password": ""
}
```

| 键 | 值 | 说明 |
|:--|:--|:--|
| `datafeed.name` | `akshare` | vnpy 按这个名字去 import `vnpy_akshare`；本项目启动时 `register_akshare()` 把它指向 `vnpy_domestic.datafeed.akshare` |
| `datafeed.username` / `password` | 空 | akshare 免鉴权，留空即可 |

三点要知道：

- **只支持 1 分钟 K 线**：请求别的周期会直接返回空数组，并打印「本数据服务仅支持1分钟K线」；
- **只影响历史数据加载**（策略预热 `load_bar`），不参与下单，注册失败也只打一行 warning；
- 数据源走的是新浪的分钟线，和 vnpy 自己合成的时间轴差一个周期——详见 `2_akshare与vnpy合成K线差异.md`。

---

## 5. 运行

### 5.1 模拟盘

```bat
cd C:\Users\你的用户名\Desktop\vnpy\模拟盘simnow
conda activate vnpy
set CTP_MODE=simnow
python run_cta.py
```

### 5.2 实盘

```bat
cd C:\Users\你的用户名\Desktop\vnpy\实盘
conda activate vnpy
set CTP_MODE=real
set CTP_USER=...        :: 其余见 4.1
python run_cta.py
```

> **必须 `cd` 到账户目录**：`.vntrader/`、`strategies/`、`.manual_stop` 全按 **cwd** 找，跑错目录会读到别的账户配置。

### 5.3 启动后发生什么

```
父进程（常驻）
├─ 更新交易时段（run_and_save）
├─ 按交易时段起停子进程（08:45 / 20:45）
│    └─ 子进程：连 CTP → 初始化引擎 → 加载策略 → 换月检查 → 启动策略
├─ 子进程崩溃自动重启（最多 5 次，180 秒后重置计数）
└─ 飞书控制：@机器人 停止 / 重启
```

### 5.4 怎么停

| 方式 | 行为 |
|:--|:--|
| `Ctrl+C` | 父进程带子进程正常退出：撤挂单 → 日报 → 盈亏归零 |
| 飞书 `@机器人 停止` | 同上，并写 `.manual_stop`：**之后不再自动启动**，需 `@机器人 重启` |

---

## 6. 起 Web 端

### 6.1 后端

**方式一：手动启动（推荐）**

```bat
conda activate vnpy
set MONITOR_DB_PATH=C:\Users\你\Desktop\vnpy\monitor.db
cd C:\Users\你\Desktop\vnpy\vnpy-domestic
python -m web_backend --host 127.0.0.1 --port 8000
```

- `MONITOR_DB_PATH` **必须设**，否则后端直接报「未设置 MONITOR_DB_PATH」退出（它不会自己猜路径）；
- `--host` / `--port` 省略时默认就是 `127.0.0.1:8000`（也可用环境变量 `MONITOR_HOST` / `MONITOR_PORT`）；
- `realtime.db`、`market.db` 从 `MONITOR_DB_PATH` 的**同一目录**推导，不用单独指定。

**方式二：用脚本**

```bat
scripts\start_backend.bat            :: 或直接双击；等价于上面的手动命令
```

脚本会自动找 conda 的 `python.exe`，并在没设 `MONITOR_DB_PATH` 时默认取「仓库同级\monitor.db」。

### 6.2 前端

前端**不用脚本**，直接进工程目录跑 npm：

```bat
cd C:\Users\你\Desktop\vnpy\web-frontend
npm install          :: 只有第一次、或依赖变化后需要
npm run dev
```

- 需要 Node.js（含 npm）在 PATH 里；
- 起 vite：`http://127.0.0.1:5173`；
- `vite.config.js` 已配代理：`/api` → `http://127.0.0.1:8000`、`/ws` → `ws://127.0.0.1:8000` —— **先起后端，否则页面能开但没数据**；
- 前端工程必须放**仓库同级**（`vnpy\web-frontend`），这是 `scripts\start_frontend.bat` 的假设；手动 npm 则不限制位置，只要代理地址对得上。

---

## 7. 日常启动（非第一次）

环境、代码、账户配置都就绪之后，每次开机只要四个窗口：

```bat
:: 窗口 1 —— 实盘
conda activate vnpy
cd C:\Users\你\Desktop\vnpy\实盘
set CTP_MODE=real  &  set CTP_USER=...  （其余环境变量见 4.1）
python run_cta.py

:: 窗口 2 —— 模拟盘
conda activate vnpy
cd C:\Users\你\Desktop\vnpy\模拟盘simnow
set CTP_MODE=simnow
python run_cta.py

:: 窗口 3 —— 后端
conda activate vnpy
set MONITOR_DB_PATH=C:\Users\你\Desktop\vnpy\monitor.db
cd C:\Users\你\Desktop\vnpy\vnpy-domestic
python -m web_backend --host 127.0.0.1 --port 8000

:: 窗口 4 —— 前端
cd C:\Users\你\Desktop\vnpy\web-frontend
npm run dev
```

| 窗口 | 起什么 | 看到什么算成功 |
|:--|:--|:--|
| 1 / 2 | 交易父进程 | 日志出现「等待交易时段」或「启动子进程」 |
| 3 | 监控后端 | `Uvicorn running on http://127.0.0.1:8000` |
| 4 | 前端 vite | `Local: http://127.0.0.1:5173/` |

**不用重装、不用重新 clone**；只有依赖变了（`git pull` 后 `pip install -e .`）或前端依赖变了（`npm install`）才需要额外一步。

---

## 8. 更新与维护

| 场景 | 命令 |
|:--|:--|
| 升级 vnpy 生态 | `pip install -U "vnpy>=4.3.0" vnpy_ctp vnpy_ctastrategy vnpy_sqlite` |
| 升级本项目 | `git pull` → 依赖有变时再 `pip install -e .` |
| 只改策略 | 不用重装，重启 `run_cta.py`（`-e` 模式） |

**升级注意**：

- **库比代码新会拒绝启动**：`monitor.db` schema v7、`realtime.db` v5、`market.db` v1。旧代码遇到新库会报「schema 版本是 X，本进程只支持到 Y」并退出——**这是保护**，升级代码即可；
- 监控库默认在仓库同级，不随代码回滚；
- 升级 `vnpy` 大版本后先跑一遍策略初始化，确认 `CtaTemplate` 接口没变。

**`-wal` / `-shm` 不是垃圾文件**：

| 操作 | 后果 |
|:--|:--|
| 运行中删 `-wal` / `-shm` | 可能报错、丢失最近事务 |
| 只拷 `monitor.db`、漏掉 `-wal` | 最近数据还在 `-wal` 里（未 checkpoint），备份缺尾巴 |
| 正确备份 | 三个库**连同各自 `-wal`/`-shm` 一起拷**；最稳妥是**先停交易进程**再拷 |

---

## 9. 排错

| 症状 | 原因 | 处理 |
|:--|:--|:--|
| `PermissionError: .vntrader\log\vt_xxx.log` | 目录不可写 / 被杀软锁住 | 换有写权限的目录，或管理员运行 |
| 「CTP 配置加载失败」 | 实盘环境变量没设全 / simnow 缺账号密码 | 按 4.1 / 4.2 补齐 |
| 面板全空 | `MONITOR_DB_PATH` 指向空库 | 确认指向本次要看的 `monitor.db` |
| 表格有数据、K 线图空 | 同目录缺 `market.db` | 三个库放在同一目录（或同一 `MONITOR_DB_PATH`） |
| 端口被占（`EADDRINUSE`） | 两处都用 3000 / 8000 | 实盘 3000、模拟盘 3001；后端换 `--port` |
| 找不到前端工程 | `web-frontend` 不在仓库同级 | 按第 3 节目录布局放置 |
| `npm` 找不到 | 没装 Node.js / 没进 PATH | 装 Node.js LTS 并重开终端 |
| 换月表过期提醒 | `data/rollover.json` 没更新 | 看 `rollover_daily.bat` 是否 17:30 在跑（见 `4_主力连续合约.md`） |
