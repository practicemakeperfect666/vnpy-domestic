# Linux 部署（Ubuntu）

> **一句话**：一台服务器跑四类进程——**交易 ×2**（systemd）、**监控后端**（systemd，只听 `127.0.0.1:8000`）、**nginx**（80/443，对外唯一入口）；三个库放 `vnpy-data/` 由三方共用。
>
> 代码：交易 `run_cta.py`、后端 `web_backend/`、库路径 `vnpy_domestic/config.py:39` + `web_backend/db.py:22`。

---

## 1. 全景

```
浏览器 ──▶ nginx :80/:443
              ├── /            → 前端静态文件 dist/
              ├── /api/        → 反代 web-backend (127.0.0.1:8000)
              └── /ws          → 反代 WebSocket（带 Upgrade 头）
                                    │
                                    ▼
                          web-backend（只读库 + WS 每 3 秒）
                                    │
        ┌───────────────────────────┴───────────────────────────┐
        ▼ 写                                                     ▼ 读
 vnpy-trade-real（cwd=real/）                          vnpy-data/monitor.db
 vnpy-trade-sim （cwd=simnow/）                        vnpy-data/realtime.db
        └── python ../vnpy-domestic/run_cta.py  ──────►  vnpy-data/market.db
```

| 进程 | systemd unit | 用户 | 端口 |
|:--|:--|:--|:--|
| 实盘交易 | `vnpy-trade-real` | ubuntu | 无（只往外连 CTP；飞书控制 3000） |
| 模拟盘交易 | `vnpy-trade-sim` | ubuntu | 无（飞书控制 3001） |
| 监控后端 | `web-backend` | ubuntu | `127.0.0.1:8000` |
| nginx | `nginx` | www-data | `80` / `443` |

---

## 2. 目录规划

```
/home/ubuntu/
├── vnpy-domestic/        ← git clone 一次：交易核心 + 监控后端
├── real/                 ← 实盘账户目录（非 git）：.vntrader/ + strategies/
├── simnow/               ← 模拟盘账户目录（非 git）：同上
├── web-frontend/         ← 前端仓库（或只放 dist/）
└── vnpy-data/
    ├── monitor.db        ← 历史/审计
    ├── realtime.db       ← 实时快照（3 秒覆盖）
    └── market.db         ← 1 分钟 K 线
```

> ⚠️ **账户目录名必须纯 ASCII**：`real` / `simnow`，不能叫 `实盘` / `模拟盘simnow`。
> `vnpy_ctp` 会把 flow 路径按 **GBK** 编码后交给 C++ 库，Linux 文件系统是 UTF-8，中文目录名对不上 → `RuntimeError: can not open CFlow file`，表现为子进程崩溃重启循环、网页没数据。Windows 没这个问题。

---

## 3. 环境准备

### 3.1 先装 conda（没装才做）

交易和后端共用**同一个** conda 环境；§5.2 / §6.2 的 unit 里把解释器写死成 `/home/ubuntu/miniconda3/envs/vnpy/bin/python`，所以 **conda 就装到 `/home/ubuntu/miniconda3`**（装到别的前缀、或环境名不叫 `vnpy`，两处 `ExecStart` 要一起改）。

```bash
cd /home/ubuntu

# Miniconda 安装包（清华镜像；官方地址 https://repo.anaconda.com/miniconda/）
wget https://mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda/Miniconda3-latest-Linux-x86_64.sh

# -b 全自动（不问 license、不改 shell）；-p 指定安装前缀
bash Miniconda3-latest-Linux-x86_64.sh -b -p /home/ubuntu/miniconda3

# 让交互式 shell 能直接用 conda 命令
/home/ubuntu/miniconda3/bin/conda init bash
source ~/.bashrc            # 或直接重开一个终端

conda --version             # 有输出即装好
```

> `-b` 不会自动配置 shell，必须手动跑一次 `conda init bash`，否则只有绝对路径能用。
> systemd 不读 `~/.bashrc`、也没有 `conda activate` 这回事，所以 unit 里一律写 **python 的绝对路径**。
> 已经装过 Anaconda/Miniconda 的机器（`which conda` 有输出）跳过本节，只确认前缀是不是 `/home/ubuntu/miniconda3`，不一致就按 §11 改 unit。

### 3.2 建环境、取代码、装依赖

```bash
# conda 环境（Python 3.12 实测；交易与后端共用同一个环境）
conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main
conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r
conda create -n vnpy python=3.12 -y
conda activate vnpy

# 代码
cd /home/ubuntu
sudo git clone https://github.com/practicemakeperfect666/vnpy-domestic.git vnpy-domestic
sudo chown -R ubuntu:ubuntu vnpy-domestic
cd vnpy-domestic

# vnpy_ctp 在 Linux 没有预编译 wheel，pip 会拉源码现场编译 → 先装 C++ 工具链
sudo apt update && sudo apt install -y build-essential

# 依赖（一条装齐：vnpy / vnpy_ctp / vnpy_ctastrategy / vnpy_sqlite /
#       numpy / pandas / akshare / requests / psutil / pyyaml /
#       lark-oapi / fastapi / uvicorn / sqlalchemy / websockets）
# -i 是腾讯云内网镜像；不是腾讯云的机器换成 https://mirrors.aliyun.com/pypi/simple
pip install -e . -i https://mirrors.tencentyun.com/pypi/simple

# 库目录
mkdir -p /home/ubuntu/vnpy-data
```

> 首次 `pip install` 会从源码编译 `vnpy_ctp`（Linux 无 wheel），2 核机器约 3–8 分钟，CPU 打满属正常；内存不足 2 GB 先加 swap，否则 g++ 被 OOM 杀掉，报 `Killed signal terminated program cc1plus`。
> 编出来的 wheel 只对当前 Python 版本有效，重建环境要重编；想省时间先存一份：`pip wheel vnpy_ctp -w ~/wheels --no-deps`，之后 `pip install -e . -f ~/wheels`。
> TA-Lib 不用单独装：`vnpy` 4.5.0 的依赖里就带 `ta-lib>=0.6.4`，`pip install -e .` 会顺带装上（Linux 有现成 wheel，不触发编译）。
> `akshare` 限了 `>=1.20.45,<1.21`：1.20 起它批量改接口名（`futures_zh_minute_sina`→`futures_zh_min_sina`、`get_futures_daily`→`futures_daily`、`tool_trade_date_hist_sina`→`calendar_trade_date_hist_sina`），代码已统一改用新名，**低于 1.20.45 会直接 AttributeError**。装完跑一次 `python scripts/check_akshare.py` 自检六个接口。

**验证**（`pip` 装进的是当前激活的那个环境，别在 base 里装）：

```bash
which python                                        # 应为 /home/ubuntu/miniconda3/envs/vnpy/bin/python
python -V                                           # Python 3.12.x
python -c "import vnpy, vnpy_ctp, vnpy_ctastrategy; print('ok')"
/home/ubuntu/miniconda3/envs/vnpy/bin/python -V     # unit 里用的就是这个解释器
```

> 新版 conda 首次用默认频道会要求接受服务条款；`conda create` 报 `Terms of Service have not been accepted` 时，按提示跑一次 `conda tos accept --override-channels --channel <提示里的频道地址>` 再重试（或改用 `-c conda-forge`）。

**Node.js** 只在“服务器上构建前端”时需要（方式 A）；用本地构建或提交 dist 就不用装。

---

## 4. 前端部署（三选一）

| 方式 | 服务器要 Node | 做法 |
|:--|:--|:--|
| **A. 服务器构建** | 要 | `npm install && npm run build` |
| **B. 本地构建 + scp** | 不要 | 本地 `npm run build`，把 `dist/` 传上去 |
| **C. dist 提交进 git** | 不要 | clone 下来就有 `dist/` |

**A：**

```bash
conda install -n base -c conda-forge nodejs=22      # 只需装一次
cd /home/ubuntu
sudo git clone https://github.com/practicemakeperfect666/web-frontend.git web-frontend
sudo chown -R ubuntu:ubuntu web-frontend
cd web-frontend
sudo apt install npm
npm config set registry https://registry.npmmirror.com
npm install
npm run build          # 产物在 web-frontend/dist
```

**B：**（在你自己电脑上构建，不是服务器；日常发布见 §8.4）

```bash
# 先在本机 web-frontend 仓库根目录构建。
# Windows PowerShell / Linux / macOS 都是 npm run build，只是仓库路径写法不同：
#   Windows: cd C:\path\to\web-frontend
#   Linux/macOS: cd ~/path/to/web-frontend
cd <本机 web-frontend 仓库路径>
npm run build

ssh ubuntu@你的IP 'mkdir -p /home/ubuntu/web-frontend/dist'
scp -r dist/* ubuntu@你的IP:/home/ubuntu/web-frontend/dist/
```

---

## 5. 交易进程

### 5.1 账户目录 + 配置

```bash
# 两个账户目录（跑哪个 cd 到哪个）
mkdir -p /home/ubuntu/real/.vntrader   /home/ubuntu/real/strategies
mkdir -p /home/ubuntu/simnow/.vntrader /home/ubuntu/simnow/strategies

# 配置模板（源码里的 .example）
for d in /home/ubuntu/real /home/ubuntu/simnow; do
    cp /home/ubuntu/vnpy-domestic/.vntrader/secrets.yaml.example              $d/.vntrader/secrets.yaml
    cp /home/ubuntu/vnpy-domestic/.vntrader/cta_strategy_setting.json.example $d/.vntrader/cta_strategy_setting.json
    cp /home/ubuntu/vnpy-domestic/.vntrader/vt_setting.json                   $d/.vntrader/vt_setting.json
done
```

然后逐个改：`secrets.yaml`（simnow 账号密码 / 飞书通知 / 飞书控制）、`cta_strategy_setting.json`（策略与参数）、`strategies/` 放策略代码。

> `trading_times.csv` 被 gitignore 了。进程启动时 `run_and_save()` 会从 openctp 抓一次并写进当前账户目录；**抓不到也不阻塞启动**（打一行警告，继续用已有 CSV），所以从本地 `scp` 一份上去最稳。
> 每个账户目录**必须有自己的 `secrets.yaml`**，否则会回退到源码里的占位符（webhook 填的“你的token”），飞书通知报 `access token invalid`。

### 5.2 systemd：实盘

```bash
sudo nano /etc/systemd/system/vnpy-trade-real.service
```

```ini
[Unit]
Description=vnpy-domestic real trading
After=network.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/real
Environment=CTP_MODE=real
Environment=MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db
# 监控写库默认开启；真要关（不写任何监控库）才加下面这行
# Environment=MONITOR_ENABLED=0
ExecStart=/home/ubuntu/miniconda3/envs/vnpy/bin/python ../vnpy-domestic/run_cta.py
Restart=always
# 停止时只给父进程发 SIGTERM，由它转给子进程走“撤挂单 → 落库”的优雅退出
KillMode=mixed
TimeoutStopSec=150
RestartSec=3

[Install]
WantedBy=multi-user.target
```

### 5.3 systemd：模拟盘

```bash
sudo nano /etc/systemd/system/vnpy-trade-sim.service
```

```ini
[Unit]
Description=vnpy-domestic simnow trading
After=network.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/simnow
Environment=CTP_MODE=simnow
# 两个账户必须指向同一个库目录，面板才会同时显示 real / simnow
Environment=MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db
# 模拟盘凭证在 simnow/.vntrader/secrets.yaml，这里不要填 CTP_USER 之类
ExecStart=/home/ubuntu/miniconda3/envs/vnpy/bin/python ../vnpy-domestic/run_cta.py
Restart=always
KillMode=mixed
TimeoutStopSec=150
RestartSec=3

[Install]
WantedBy=multi-user.target
```

和 §5.2 的实盘 unit 逐行对一遍，实际只有这几处不同：

| 项 | 实盘 `vnpy-trade-real` | 模拟盘 `vnpy-trade-sim` |
|:--|:--|:--|
| 文件名 | `vnpy-trade-real.service` | `vnpy-trade-sim.service` |
| `Description` | `... real trading` | `... simnow trading` |
| `WorkingDirectory` | `/home/ubuntu/real` | `/home/ubuntu/simnow` |
| `CTP_MODE` | `real` | `simnow` |
| 凭证来源 | `systemctl set-environment` 注入（§5.4） | `.vntrader/secrets.yaml` 的 `simnow_user` / `simnow_password` |
| 飞书控制端口 | 3000 | 3001（`secrets.yaml` 的 `feishu_port` 可覆盖） |

`CTP_MODE` 不只是个名字，它决定两件事：

- **凭证从哪读**：`run_cta.py:88-108` 里 `mode == "simnow"` 时只认 `secrets.yaml`，经纪商/服务器/产品名/授权码全部写死（`9999`、`182.254.243.31:30003`、`182.254.243.31:30013`、`simnow_client_test`、`0000000000000000`）。所以在这个 unit 里加 `CTP_USER=` 之类的 `Environment=` **完全无效**，别白费劲；
- **库里的账户名**：`RolloverCtaEngine.py:122` 直接拿 `os.getenv("CTP_MODE")` 当 `account` 列的值，面板的「实盘 / 模拟」两个 Tab 就是按它过滤的。写成 `simulation`、`SimNow` 会让数据掉进「全部」、两个 Tab 都空。

启动与自启（和实盘一样，只换文件名）：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vnpy-trade-sim
sudo systemctl status vnpy-trade-sim          # active (running)
sudo journalctl -u vnpy-trade-sim -f
```

启动横幅里应该能看到 `监控写库：/home/ubuntu/vnpy-data/monitor.db  [realtime.db / market.db 同目录, ...]`；配了飞书控制的话还会有一行 `飞书控制已启动（模拟盘）... 监听 <host>:3001`。

> 模拟盘连的是 SimNow 7x24 环境，`Restart=always` 下随时起、随时看；实盘如果不在交易时段会一直打「等待交易时段」，那是父进程在等开盘，不是 unit 配错。
> 两个 unit 可以同时 `enable`，互不干扰：各自的 `WorkingDirectory` 决定读哪份 `.vntrader/` 和 `strategies/`，各自的 `CTP_MODE` 决定凭证来源和写库时的账户名。
> 只跑模拟盘一台机器**不需要**做 §5.4 的凭证注入，也不需要 `real/` 目录；见 §5.6。

### 5.4 实盘凭证注入（不落盘）

```bash
sudo systemctl set-environment \
  CTP_USER=<账号> CTP_PASSWORD=<密码> CTP_BROKER=<brokerID> \
  CTP_TD_SERVER=<td地址> CTP_MD_SERVER=<md地址> \
  CTP_APPID=<产品名> CTP_AUTHCODE=<授权码>
sudo systemctl restart vnpy-trade-real
```

> 凭证放在 systemd manager 环境里（内存），**重启服务器后清空，需要重新注入**。
> 模拟盘不用这一步——`simnow_user` / `simnow_password` 在 `secrets.yaml` 里。

### 5.5 启动、重启、看日志

首次启用：

```bash
sudo systemctl daemon-reload                      # 改过 unit 文件必须先执行这一步
sudo systemctl enable --now vnpy-trade-real       # 开机自启 + 立即启动；模拟盘换 vnpy-trade-sim
sudo systemctl status vnpy-trade-real             # active (running) 即正常
```

日常操作（`vnpy-trade-real` 换成 `vnpy-trade-sim` 就是模拟盘那套）：

| 目的 | 命令 |
|:--|:--|
| 启动 / 停止 / 重启 | `sudo systemctl start vnpy-trade-real`、`stop`、`restart` |
| 状态摘要 | `sudo systemctl status vnpy-trade-real` |
| 状态 + 完整错误（不截断行） | `sudo systemctl status vnpy-trade-real -l --no-pager` |
| 取消开机自启 | `sudo systemctl disable vnpy-trade-real` |
| 在不在自启列表 / 活着没 | `systemctl is-enabled vnpy-trade-real`、`systemctl is-active vnpy-trade-real` |

看日志（`journalctl` 读的是 systemd 日志库，不是 `/var/log` 下的文件，别去那儿找）：

```bash
sudo journalctl -u vnpy-trade-real -f             # 跟随最新，最常用
sudo journalctl -u vnpy-trade-real -n 200         # 最近 200 行
sudo journalctl -u vnpy-trade-real --since "10 min ago"
sudo journalctl -u vnpy-trade-real --since today
sudo journalctl -u vnpy-trade-real -b             # 本次开机以来
sudo journalctl -u vnpy-trade-real -p err         # 只看 error 及以上
sudo journalctl -u vnpy-trade-real -o cat -f      # 去掉时间戳/主机名，读起来干净
```

重启后确认没崩，三步：

```bash
sudo systemctl restart vnpy-trade-real
sudo systemctl status vnpy-trade-real -l --no-pager
sudo journalctl -u vnpy-trade-real -f
```

> `journalctl -f` 里按 `Ctrl+C` **只是退出日志跟随，不会停服务**。
> 日志里反复出现 `Scheduled restart job` 说明子进程在崩循环，`-n 200` 往上翻第一条 `Traceback` 才是根因；只看最新几行往往只剩"进程已退出"。
> 改了 `.vntrader/` 下的 `cta_strategy_setting.json` 或换了 `strategies/*.py`，**必须 `restart` 才生效**——进程只在启动时读一次；改 unit 文件则要先 `daemon-reload` 再 `restart`。
> 日志长期不清会吃磁盘：`sudo journalctl --disk-usage` 看占用，`sudo journalctl --vacuum-time=7d` 清到只剩 7 天。

### 5.6 只跑一个账户

| 只跑实盘 | 只跑模拟盘 |
|:--|:--|
| 只建 `real/` | 只建 `simnow/` |
| 只建 `vnpy-trade-real.service` | 只建 `vnpy-trade-sim.service` |
| 需要 `set-environment` 注入凭证 | 不需要（走 secrets.yaml） |
| 飞书控制可用（3000） | 飞书控制可选（3001） |

面板会自动只显示有数据的那个账户，另一个 Tab 为空属正常。

---

## 6. 监控后端

### 6.1 `MONITOR_DB_PATH` 必须显式给

后端**不会自己推断**路径（`web_backend/db.py:22`），不设就直接报错退出：

```bash
export MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db
```

`realtime.db` / `market.db` 从**同一目录**推导，也可单独覆盖：

| 变量 | 默认 |
|:--|:--|
| `MONITOR_DB_PATH` | 无默认，**必填** |
| `REALTIME_DB_PATH` | `dirname(MONITOR_DB_PATH)/realtime.db` |
| `MARKET_DB_PATH` | `dirname(MONITOR_DB_PATH)/market.db` |

交易进程那边默认是 `<仓库的上一级>/monitor.db`（`config.py:39`），unit 里同样用 `Environment=MONITOR_DB_PATH=` 固定成 `vnpy-data/monitor.db`，**两边必须指向同一个绝对路径**。

### 6.2 systemd

```bash
sudo nano /etc/systemd/system/web-backend.service
```

```ini
[Unit]
Description=vnpy monitor web backend (read-only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/vnpy-domestic
Environment=MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db
ExecStart=/home/ubuntu/miniconda3/envs/vnpy/bin/python -m web_backend --host 127.0.0.1 --port 8000
Restart=always
RestartSec=10
KillSignal=SIGINT
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
```

> “只读”指业务上不写交易数据，但启动时 lifespan 会依次跑 `init_db()` / `init_realtime()` / `init_market()`（各自 try/except）——**三个库都会被建表/补列**，所以别把 `MONITOR_DB_PATH` 指向不想被动到的库；某个库初始化失败只影响对应接口，进程照常起。

### 6.3 启动、重启与验证

首次启用：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now web-backend
sudo systemctl status web-backend -l --no-pager
curl http://127.0.0.1:8000/api/time          # 返回服务器时间 JSON 即通
```

日常（改代码 / 改 `MONITOR_DB_PATH` / 改 unit 之后）：

```bash
sudo systemctl restart web-backend
sudo systemctl status web-backend -l --no-pager
sudo journalctl -u web-backend -f            # 跟随日志
sudo journalctl -u web-backend -n 100 --since today
```

重启后先看启动横幅里那三行：`monitor.db ready` / `realtime.db ready ... schema v5` / `market.db ready`。缺哪一行就是那个库没初始化成功——lifespan 里三者各自 `try/except`，进程照常活着，但对应接口会空。最后用 `curl` 确认端口真的在听。

交易进程停着也能查历史——后端独立于交易。

---

## 7. nginx

### 7.1 基础配置（HTTP）

```bash
sudo apt install -y nginx
sudo nano /etc/nginx/sites-available/web-monitor
```

```nginx
server {
    listen 80;
    server_name 你的域名或IP;

    root /home/ubuntu/web-frontend/dist;
    index index.html;

    # 前端是 history 路由，刷新子页面要回落到 index.html
    location / {
        try_files $uri $uri/ /index.html;
    }

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    location /ws {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 3600s;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/web-monitor /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

```bash
# nginx 用 www-data 身份读 /home/ubuntu 下的 dist，家目录默认 750 → 首页 500
sudo chmod 711 /home/ubuntu

# 验证：换成 www-data 身份去 stat，能读出权限行就说明穿得过去
sudo -u www-data stat -c '%A %U %n' /home/ubuntu/web-frontend/dist/index.html
```

> 家目录默认是 `drwxr-x---`，www-data 连“穿过”都做不到——`index.html` 自己 `664` 可读也没用。`711` 只给 others `--x`（能穿过、不能 `ls`），是最小放行，**改完立即生效，不用 reload nginx**。
> 仍然 500 就用 `namei -l /home/ubuntu/web-frontend/dist/index.html` 逐层看哪一级缺 `x`/`r`：目录补 `chmod 755`，文件补 `chmod a+rX`。

**请求进来怎么分流**（nginx 按 location 前缀做最长匹配，`/api/`、`/ws` 优先于 `/`）：

| 请求 | 命中 | 去向 |
|:--|:--|:--|
| `/`、`/dashboard`、`/assets/index-xxx.js` | `location /` | `root` 目录里的文件；文件不存在就回 `index.html` |
| `/api/time`、`/api/strategies` | `location /api/` | 反代到 `127.0.0.1:8000`，**URI 原样保留** |
| `/ws` | `location /ws` | 反代并把 HTTP 升级成 WebSocket |

**逐条解释**：

| 指令 | 作用 | 写错的后果 |
|:--|:--|:--|
| `listen 80` | 监听端口 | 安全组没放行 80 时外网打不开 |
| `server_name 你的域名或IP` | 按请求的 `Host` 头选 server 块，都没匹配上就用第一个兜底 | 多站点共存时请求串站 |
| `root /home/ubuntu/web-frontend/dist` | 静态文件根目录，`$uri` 拼在它后面 | 路径错 → 404；权限不对 → 500（见上面的 `chmod 711`） |
| `index index.html` | 请求目录时补的文件名 | 访问 `/` 变 403（不允许列目录） |
| `try_files $uri $uri/ /index.html` | 依次试：同名文件 → 同名目录 → 兜底 `index.html` | 少了第三项，刷新 `/dashboard` 直接 404（服务器上没这个文件，路由在前端） |
| `location /api/` + `proxy_pass` | 前缀 `/api/` 的请求转给后端 | 见下面“末尾斜杠”那条 |
| `proxy_set_header Host $host` | 把用户访问的域名/IP 传给后端，而不是 `127.0.0.1:8000` | 后端生成的绝对链接（如 `/docs` 里的地址）指向错误 |
| `proxy_set_header X-Real-IP` / `X-Forwarded-For` | 把真实客户端 IP 传过去 | 后端/nginx 日志里全是 `127.0.0.1`，排查来源抓瞎 |
| `proxy_http_version 1.1` | WebSocket 需要 HTTP/1.1，默认 1.0 不支持 Upgrade | 握手失败，`/ws` 一直 400/426 |
| `proxy_set_header Upgrade $http_upgrade` | 把客户端的升级意图转给后端 | 后端当普通 GET 处理，直接关连接 |
| `proxy_set_header Connection "upgrade"` | 配合上一条声明 `Connection: upgrade` | 同上，握手不成功 |
| `proxy_read_timeout 3600s` | 后端 60 分钟没数据才断 | 默认 60 秒，行情清淡时 `/ws` 每分钟被掐一次，表现为“数据不刷新” |

**`proxy_pass` 末尾有没有 `/`，是 nginx 最经典的坑**：

| 写法 | 请求 `/api/time` 到后端实际是 | 结果 |
|:--|:--|:--|
| `proxy_pass http://127.0.0.1:8000;` | `/api/time` | ✅ 本项目要这个 |
| `proxy_pass http://127.0.0.1:8000/;` | `/time` | ❌ `/api/` 被替换成 `/`，后端全部 404 |

**改完什么时候要动 nginx**：

| 改了什么 | 要做什么 |
|:--|:--|
| `sites-available/web-monitor` 里的配置 | `sudo nginx -t && sudo systemctl reload nginx` |
| 前端 `dist/` 里的文件 | 什么都不用做，刷新浏览器即可 |
| 文件/目录权限 | 什么都不用做，权限即时生效 |
| `nginx.conf`、新增站点 | 先 `sudo nginx -t`，通过再 `reload` |

> `reload` 是热加载：新连接用新配置，旧连接处理完才退，不会瞬断；`restart` 会直接掐断所有连接，线上别用。

### 7.2 四个必做项（少一个就坏）

| 项 | 不做的后果 |
|:--|:--|
| `try_files ... /index.html` | 直接刷新 `/dashboard` 返回 404 |
| `location /api/` 反代 | 前端所有请求 404 / 打不到后端 |
| `/ws` 的 `Upgrade` + `Connection` + `http_version 1.1` | WebSocket 握手失败，页面数据永不刷新 |
| `sudo chmod 711 /home/ubuntu` | nginx（www-data）进不了家目录，首页 **500**；error.log 是 `stat() .../dist/index.html failed (13: Permission denied)`，紧跟一行 `rewrite or internal redirection cycle ... "/index.html"`（`try_files` 兜底也读不到） |

> `proxy_pass` 末尾**不要加 `/`**，否则 `/api` 前缀会被剥掉。

### 7.3 HTTPS + Basic Auth（公网建议）

```nginx
# HTTP 强制跳 HTTPS（Basic Auth 走明文 HTTP 等于没设）
server {
    listen 80;
    server_name monitor.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name monitor.example.com;

    ssl_certificate     /etc/letsencrypt/live/monitor.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/monitor.example.com/privkey.pem;

    auth_basic           "monitor";
    auth_basic_user_file /etc/nginx/.htpasswd;

    root  /home/ubuntu/web-frontend/dist;
    index index.html;

    location / { try_files $uri $uri/ /index.html; }

    location /assets/ {
        expires 30d;
        add_header Cache-Control "public, immutable";
    }

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    location /ws {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 3600s;
    }

    gzip on;
    gzip_min_length 1k;
    gzip_comp_level 5;
    gzip_types text/plain text/css application/javascript application/json image/svg+xml;
}
```

```bash
sudo apt install -y apache2-utils
sudo htpasswd -c /etc/nginx/.htpasswd monitor      # 生成登录密码
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d monitor.example.com        # 自动改配置 + 续期
```

> ⚠️ **不要同时开 nginx Basic Auth 和 `MONITOR_API_KEY`**：前端不会发 `X-API-Key`，开了之后只有 `/api/time`、`/docs`、`/openapi.json` 和 OPTIONS 预检能过，其余接口全 401，WS 也会以 1008 关闭。二者选一。

### 7.4 状态码对照：先判断是谁的问题

| 状态码 | 大概率是谁 | 怎么确认 |
|:--|:--|:--|
| **500** | nginx 自己：读不到文件或没权限 | `sudo tail -n 20 /var/log/nginx/error.log`，常见 `(13: Permission denied)` + `rewrite or internal redirection cycle` → 按 §7.1 的 `chmod 711` 修 |
| **502** | 后端没起 / 端口不通 | `systemctl status web-backend`；`ss -lntp \| grep 8000`；`curl 127.0.0.1:8000/api/time` |
| **504** | 后端在但卡住（库锁、慢查询） | `journalctl -u web-backend -n 50`，看是不是 `database is locked` |
| **403** | 目录没有 `index.html`，又不允许列目录 | `ls /home/ubuntu/web-frontend/dist/index.html` |
| **404**（刷新子页面） | 缺 `try_files` | 按 §7.1 补 |
| **404**（接口全挂） | `proxy_pass` 末尾多了 `/`，或 `location` 没带尾斜杠 | 对照 §7.1 的坑表 |
| **401** | Basic Auth 与 `MONITOR_API_KEY` 同时开，或密码错 | 见 §7.3 末尾 |

一句话记法：**5xx 是服务端内部问题——500 找 nginx，502/504 找后端；4xx 是路径/鉴权没配对——404 找 `location`/`try_files`，401 找鉴权。**

### 7.5 调试命令

```bash
sudo nginx -t                                  # 语法检查，改完配置先跑这个
sudo nginx -T | sed -n '/web-monitor/,/^}/p'   # 打印“实际生效”的配置（include 已展开）
sudo tail -f /var/log/nginx/error.log          # 运行时报错都在这
sudo tail -f /var/log/nginx/access.log         # 每个请求的状态码/耗时
curl -I http://127.0.0.1/                      # 本机走 80，验证静态文件
curl -s http://127.0.0.1/api/time              # 验证 /api 反代（返回 JSON 即通）
ss -lntp | grep -E ':80|:443|:8000'            # 谁在监听
```

验证 WebSocket 是否真能升级（看到 `101 Switching Protocols` 就 `Ctrl+C`，连接不会自己断）：

```bash
curl -i -N -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
     -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
     http://127.0.0.1/ws
```

> 排查顺序固定：`nginx -t`（语法）→ `curl 127.0.0.1`（本机 80）→ `curl 127.0.0.1:8000`（后端直连）→ 外网 IP。哪一步失败就停在哪一步，别一上来就怀疑安全组。

---

## 8. 更新代码与前端发布（日常）

> **一句话**：交易/后端是 Python，`git pull` + `restart` 就生效；前端是构建产物，**`dist/` 不在 git 里**，必须重新 `npm run build` 再传上去；交易进程只在**非交易时段**重启，夜盘直接 `systemctl restart` 不会优雅退出。

一次更新可能涉及六样东西，先分清改的是哪一个，别把“前端更新”当成“拉个代码”：

| 改了什么 | 位置 | 更新动作 | 要重启吗 |
|:--|:--|:--|:--|
| 交易核心 / 后端 Python | `~/vnpy-domestic` | `git pull` | `web-backend` + `vnpy-trade-sim`（择时） |
| 前端 | `~/web-frontend/dist` | 本地 build + scp | 不用，刷新浏览器 |
| 策略代码 | `~/simnow/strategies/` | scp（**不在 git 里**） | `vnpy-trade-sim` |
| 账户配置 | `~/simnow/.vntrader/` | 本机改完传上去 | `vnpy-trade-sim` |
| 依赖 | `pyproject.toml` | `pip install -e .` | 两个都重启 |
| systemd unit / nginx | `/etc/systemd/system`、`/etc/nginx` | `daemon-reload` / `nginx -t && reload` | 对应服务 |

> 只改 `web_backend/` 就只重启后端；只改 `vnpy_domestic/` 才需要动交易进程（且要择时）。不确定就把 `git show --stat HEAD` 的改动路径对一遍。

### 8.1 发布前

1. **对齐版本**：本地 `git log --oneline -1`，服务器 `git -C ~/vnpy-domestic log --oneline -1`，确认是同一个 commit。
2. **服务器不能有本地改动**：`cd ~/vnpy-domestic && git status --short` 应无输出；有就先 `git stash`，或确认无用后 `git reset --hard origin/main`。
3. **选时间**：只动后端/前端随时可以；要重启交易进程就按 §8.5 的时段来。
4. **备份前端**（回滚用）：

```bash
cd ~/web-frontend
[ -d dist ] && mv dist "dist.bak-$(date +%F-%H%M)"
mkdir -p dist
```

> **后端和前端必须同版本一起发**：新 UI 会读新接口字段，旧后端 + 新前端会显示空列/`undefined`。顺序固定为**先后端、后前端**；交易进程可以晚一点按 §8.5 重启。

### 8.2 拉代码

```bash
cd ~/vnpy-domestic

git status --short          # 应无输出
git pull --ff-only          # 分叉说明服务器被改过，先查清楚再 reset
git log --oneline -3
```

装的是 `pip install -e .`，纯 Python 改动**不用重装**，新文件/改过的文件重启就生效。

只有 `pyproject.toml` 的依赖变了才需要：

```bash
/home/ubuntu/miniconda3/envs/vnpy/bin/python -m pip install -e . \
  -i https://mirrors.tencentyun.com/pypi/simple
```

> 不要用 root 拉代码：文件属主会变成 root，后面 scp、构建、`git pull` 都会踩权限。已经踩了就 `sudo chown -R ubuntu:ubuntu ~/vnpy-domestic`。

### 8.3 重启后端

> unit 的首次创建见 §6.2，日常启停与日志命令见 §6.3。

```bash
sudo systemctl restart web-backend
sleep 2

systemctl status web-backend -l --no-pager
sudo journalctl -u web-backend -n 30 --no-pager

curl -s http://127.0.0.1:8000/api/time; echo
```

启动横幅里要有 `monitor.db ready` / `realtime.db ready` / `market.db ready` 三行；缺哪一行就是那个库初始化失败（lifespan 里各自 `try/except`，进程照样活着，但对应接口会空）。

> 后端启动时会 `init_db` / `init_realtime` / `init_market`，可能顺带补表结构。**交易进程和后端尽量用同一个 commit**：库结构比代码新时，旧代码可能拒绝启动或写库失败。

### 8.4 发布前端

`dist/` 在 `.gitignore` 里，**`git pull` 不会更新页面**——这是最常见的一次“发了但没生效”。首次部署（Node、nginx、权限）见 §4 与 §7。

#### A. 服务器上 build（Linux，服务器装了 Node）

```bash
# 以下在服务器上执行
cd ~/web-frontend
git pull --ff-only
npm install          # package.json 没变可跳过
npm run build
```

#### B. 本机 build + 上传（服务器不装 Node）

在**你自己的电脑**上执行，不是服务器。

Linux / macOS / WSL：

```bash
cd ~/path/to/web-frontend        # 换成本机仓库路径
npm run build

# 先按 §8.1 第 4 条在服务器备份，再上传
rsync -avz --delete dist/ ubuntu@<服务器IP>:/home/ubuntu/web-frontend/dist/
```

Windows PowerShell：

```powershell
cd C:\path\to\web-frontend       # 换成本机仓库路径
npm run build

# 先按 §8.1 第 4 条在服务器备份，再上传
scp -r .\dist\* ubuntu@<服务器IP>:/home/ubuntu/web-frontend/dist/
```

> `rsync --delete` 会顺手删掉旧的 hash 文件；`scp` 不会，旧文件留着不影响访问，想清理再上服务器 `find dist/assets -type f -mtime +30 -delete`。

#### 上传后检查

```bash
ls -l /home/ubuntu/web-frontend/dist/index.html
curl -s http://127.0.0.1/ | grep -o 'assets/index-[^"]*\.js'
```

把输出和本地 `dist/index.html` 里的 `assets/index-xxx.js` 对一下，**hash 变了**才算真的换了。

- nginx **不用 reload**：`dist/` 是静态文件，每次请求现读（见 §7.1 的表）；
- 权限：`sudo chmod -R a+rX /home/ubuntu/web-frontend/dist`；首页 500 再按 §7.4 查 `namei -l`；
- 浏览器 `Ctrl+Shift+R` 强刷一次：`index.html` 可能被缓存，带 hash 的 `assets/*` 不受影响。

### 8.5 重启交易进程（择时）

`vnpy-trade-sim` 是父进程，真正跑策略的是它拉起的子进程。**子进程只在启动时读一次代码和 `.vntrader` 配置**，所以必须重启才生效。实盘把 `vnpy-trade-sim` 换成 `vnpy-trade-real`、`simnow/` 换成 `real/`，流程完全一样。unit 见 §5.2 / §5.3，首次启动与日志命令见 §5.5。

| 时段 | 子进程 | 怎么重启 |
|:--|:--|:--|
| 15:01–20:45、02:45–08:45 | 已自行退出 | `systemctl restart` 直接换父进程，最稳 |
| 周末 / 节假日 | 已退出 | 同上 |
| 08:45–15:01、20:45–次日 02:45 | 运行中 | **先飞书 `@机器人 停止`**，再 restart，最后 `@机器人 重启` |

```bash
# 空窗期
sudo systemctl restart vnpy-trade-sim
sleep 5
systemctl status vnpy-trade-sim -l --no-pager
sudo journalctl -u vnpy-trade-sim -n 100 --no-pager
```

> ⚠️ **日盘/夜盘不要直接 `systemctl restart vnpy-trade-sim`**。unit 是 `KillMode=mixed`，停止时只给**父进程**发 SIGTERM；而 `run_cta.py` 目前只捕获 `KeyboardInterrupt`、没有 SIGTERM handler。父进程会直接退出，**子进程收不到 `stop` 消息，不会执行「撤挂单 → 日报 → 落库」那段**；残留子进程最终由 systemd 在 `TimeoutStopSec=150` 后 SIGKILL。要盘中换代码，先飞书 stop。
>
> 彻底解决：在 `run_parent()` 里注册 SIGTERM handler，收到后给子进程发 `stop` 并 `join`；或改 unit 的 `KillMode` 并让子进程自己处理 SIGTERM。当前先按上面的流程绕开。

飞书 stop 之后：

```bash
cd ~/vnpy-domestic && git pull --ff-only
sudo systemctl restart vnpy-trade-sim
```

新父进程读到账户目录的 `.vntrader/.manual_stop`，**不会自动起子进程**，必须再发一次：

```text
@机器人 重启
```

> 策略文件 `strategies/*.py` 不在仓库里，如果这次也改了策略，先 scp 到 `~/simnow/strategies/`（实盘换 `real/`），再重启交易进程，否则跑的还是旧策略。

重启后别只看 `active (running)`，日志里确认：

```bash
sudo journalctl -u vnpy-trade-sim --since "5 min ago" --no-pager \
  | grep -E '监控写库|初始化结束|Traceback|CTP'
```

### 8.6 发布后验证

```bash
systemctl is-active vnpy-trade-sim web-backend nginx

curl -s http://127.0.0.1:8000/api/time; echo
curl -s http://127.0.0.1:8000/api/realtime/accounts | head -c 400; echo

# 实时库是否还在更新（用 conda 的 python）
/home/ubuntu/miniconda3/envs/vnpy/bin/python - <<'PY'
import sqlite3
c = sqlite3.connect('/home/ubuntu/vnpy-data/realtime.db')
print(c.execute("select max(update_time) from rt_account").fetchone())
PY
```

浏览器侧按 §10 的清单走：首页、`/dashboard` 刷新不 404、`/ws` 101、Console 无报错。

### 8.7 回滚

```bash
# 代码
cd ~/vnpy-domestic
git log --oneline -5
git checkout <上一个commit>
sudo systemctl restart web-backend
# 交易进程按 §8.5 的时机重启

# 前端
ssh ubuntu@<服务器IP> \
  "rm -rf /home/ubuntu/web-frontend/dist && mv /home/ubuntu/web-frontend/dist.bak-<时间戳> /home/ubuntu/web-frontend/dist"
```

> 回滚只动代码和 `dist`，**不用动 `~/vnpy-data/` 三个库**。但反过来：如果新版本改过表结构，旧代码可能读不了新库——回滚时前端/后端/交易要回到**同一个 commit**。

### 8.8 常见发布问题

| 现象 | 原因 | 处理 |
|:--|:--|:--|
| 页面还是旧的 | 只 `git pull` 没 build/传 `dist`，或浏览器缓存 | 重新 build + scp，对比 `assets/index-*.js` hash，`Ctrl+Shift+R` |
| 页面新了但列空/`undefined` | 后端没重启，旧接口没有新字段 | 先重启 `web-backend`，再刷前端 |
| `/api` 全 404 | 后端没起，或 `proxy_pass` 末尾多了 `/` | §7.4 状态码表 |
| 首页 500 | `dist` 权限/属主不对（root 上传过） | `chmod -R a+rX dist`，`namei -l` 查哪一级缺 `x` |
| 交易进程还是旧逻辑 | 重启发生在空窗期，但子进程还没到下一次启动；或 restart 时子进程还在跑 | `systemctl show -p ActiveEnterTimestamp vnpy-trade-sim` 应晚于 `git log -1 --format=%cd`；按 §8.5 重来 |
| 策略没更新 | `strategies/*.py` 不在 git | scp 到 `~/simnow/strategies/` 后重启 |
| `ModuleNotFoundError` | 新依赖没装 | `pip install -e .` |
| `can not open CFlow file` | 账户目录名含中文（改了 unit 的 cwd） | §11 第一条 |

---

## 9. 端口与安全组

| 端口 | 绑定 | 安全组 |
|:--|:--|:--|
| 80 / 443 | nginx | **放行** |
| 8000 | `127.0.0.1`（后端） | 不放行（外网本来就连不到） |
| 3000 / 3001 | `127.0.0.1`（飞书控制，若用） | 不放行；要接飞书回调得单独反向代理 |

后端是 CORS 全开、无内置鉴权的，靠**绑 127.0.0.1 + nginx 前置**隔离；**不要**改成 `--host 0.0.0.0` 裸暴露。

---

## 10. 验证清单

1. `sudo systemctl status vnpy-trade-real` → active (running)，`journalctl -f` 有「等待交易时段/启动子进程」；
2. `curl http://127.0.0.1:8000/api/time` → 返回 JSON；
3. 浏览器开 `http://你的IP/` → 看到策略卡片；
4. 刷新 `/dashboard` → 不 404（`try_files` 生效）；
5. F12 → Network → `/ws` 状态 **101**，数据每 3 秒刷新；
6. F12 → Console 无 `/api` 报错；
7. `ls -lh /home/ubuntu/vnpy-data/` → 三个 `.db` 都在长个。

---

## 11. 常见坑

| 症状 | 原因 | 处理 |
|:--|:--|:--|
| 子进程反复崩溃，日志 `can not open CFlow file` | 账户目录名含中文 | 改纯 ASCII（`real` / `simnow`），同步改 unit 的 `WorkingDirectory` |
| 网页 500，error.log `...(13: Permission denied)` + `rewrite or internal redirection cycle` | `/home/ubuntu` 是 750（`drwxr-x---`），www-data 穿不过去，`index.html` 自己可读也没用 | `namei -l /home/ubuntu/web-frontend/dist/index.html` 看哪一级缺 `x`；`sudo chmod 711 /home/ubuntu`（子目录 `chmod 755`、文件 `chmod a+rX`）。权限即时生效，不用 reload |
| 页面能开、数据不刷新 | `/ws` 缺 `Upgrade` 头 | 按 7.1 补全，`nginx -t` 后 reload |
| 刷新子页面 404 | 缺 `try_files` | 按 7.1 补 |
| 面板全空 | ① 后端与交易进程指向不同的库；② 交易进程设了 `MONITOR_ENABLED=0`；③ 库在别处 | 两边都用 `MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db`；查 unit 里有没有 `MONITOR_ENABLED=0`；对比后端启动横幅打印的库路径 |
| 后端启动报「未设置 MONITOR_DB_PATH」 | 没设环境变量 | 写进 unit 的 `Environment=` |
| 实盘凭证消失 | `set-environment` 只在内存 | 服务器重启后重新注入（或改用带凭证的 drop-in 文件） |
| 通知报 `access token invalid` | 账户目录缺 `secrets.yaml`，回退到模板占位符 | 每个账户目录都配一份真的 |
| 所有接口 401 | 同时开了 Basic Auth 和 `MONITOR_API_KEY` | 只留一个 |
| `database is locked` | 非 WAL / 长事务 | 三个库都开 WAL（代码已开），`busy_timeout=5000` |
| 时区错乱 | 服务器是 UTC | 写库统一转 `Asia/Shanghai`（代码里已处理）；显示不要再转一遍 |
