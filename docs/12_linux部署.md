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

```bash
# conda 环境（Python 3.12 实测；交易与后端共用同一个环境）
conda create -n vnpy python=3.12 -y
conda activate vnpy

# 代码
cd /home/ubuntu
sudo git clone <本仓库地址> vnpy-domestic
sudo chown -R ubuntu:ubuntu vnpy-domestic
cd vnpy-domestic

# 依赖（一条装齐：vnpy / vnpy_ctp / vnpy_ctastrategy / vnpy_sqlite /
#       numpy / pandas / akshare / requests / psutil / pyyaml /
#       lark-oapi / fastapi / uvicorn / sqlalchemy / websockets）
pip install -e . -i https://mirrors.tencentyun.com/pypi/simple

# 库目录
mkdir -p /home/ubuntu/vnpy-data
```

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
sudo git clone <前端仓库地址> web-frontend
sudo chown -R ubuntu:ubuntu web-frontend
cd web-frontend
npm config set registry https://registry.npmmirror.com
npm install
npm run build          # 产物在 web-frontend/dist
```

**B：**

```bash
# 本地（Windows git-bash）
cd /c/Users/<你>/Desktop/vnpy/web-frontend && npm run build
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

同结构，改三处：`Description`、`WorkingDirectory=/home/ubuntu/simnow`、`Environment=CTP_MODE=simnow`，文件名 `vnpy-trade-sim.service`。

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

### 5.5 启动

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vnpy-trade-real      # 或 vnpy-trade-sim
sudo systemctl status vnpy-trade-real            # active (running)
sudo journalctl -u vnpy-trade-real -f            # 看日志
```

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

### 6.3 启动与验证

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now web-backend
sudo systemctl status web-backend
curl http://127.0.0.1:8000/api/time          # 返回服务器时间 JSON 即通
```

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

### 7.2 四个必做项（少一个就坏）

| 项 | 不做的后果 |
|:--|:--|
| `try_files ... /index.html` | 直接刷新 `/dashboard` 返回 404 |
| `location /api/` 反代 | 前端所有请求 404 / 打不到后端 |
| `/ws` 的 `Upgrade` + `Connection` + `http_version 1.1` | WebSocket 握手失败，页面数据永不刷新 |
| `sudo chmod 711 /home/ubuntu` | nginx（www-data）进不了家目录，首页 500，error.log 报 `Permission denied` |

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

---

## 8. 端口与安全组

| 端口 | 绑定 | 安全组 |
|:--|:--|:--|
| 80 / 443 | nginx | **放行** |
| 8000 | `127.0.0.1`（后端） | 不放行（外网本来就连不到） |
| 3000 / 3001 | `127.0.0.1`（飞书控制，若用） | 不放行；要接飞书回调得单独反向代理 |

后端是 CORS 全开、无内置鉴权的，靠**绑 127.0.0.1 + nginx 前置**隔离；**不要**改成 `--host 0.0.0.0` 裸暴露。

---

## 9. 验证清单

1. `sudo systemctl status vnpy-trade-real` → active (running)，`journalctl -f` 有「等待交易时段/启动子进程」；
2. `curl http://127.0.0.1:8000/api/time` → 返回 JSON；
3. 浏览器开 `http://你的IP/` → 看到策略卡片；
4. 刷新 `/dashboard` → 不 404（`try_files` 生效）；
5. F12 → Network → `/ws` 状态 **101**，数据每 3 秒刷新；
6. F12 → Console 无 `/api` 报错；
7. `ls -lh /home/ubuntu/vnpy-data/` → 三个 `.db` 都在长个。

---

## 10. 常见坑

| 症状 | 原因 | 处理 |
|:--|:--|:--|
| 子进程反复崩溃，日志 `can not open CFlow file` | 账户目录名含中文 | 改纯 ASCII（`real` / `simnow`），同步改 unit 的 `WorkingDirectory` |
| 网页 500，error.log `Permission denied` | `/home/ubuntu` 是 750 | `sudo chmod 711 /home/ubuntu` |
| 页面能开、数据不刷新 | `/ws` 缺 `Upgrade` 头 | 按 7.1 补全，`nginx -t` 后 reload |
| 刷新子页面 404 | 缺 `try_files` | 按 7.1 补 |
| 面板全空 | ① 后端与交易进程指向不同的库；② 交易进程设了 `MONITOR_ENABLED=0`；③ 库在别处 | 两边都用 `MONITOR_DB_PATH=/home/ubuntu/vnpy-data/monitor.db`；查 unit 里有没有 `MONITOR_ENABLED=0`；对比后端启动横幅打印的库路径 |
| 后端启动报「未设置 MONITOR_DB_PATH」 | 没设环境变量 | 写进 unit 的 `Environment=` |
| 实盘凭证消失 | `set-environment` 只在内存 | 服务器重启后重新注入（或改用带凭证的 drop-in 文件） |
| 通知报 `access token invalid` | 账户目录缺 `secrets.yaml`，回退到模板占位符 | 每个账户目录都配一份真的 |
| 所有接口 401 | 同时开了 Basic Auth 和 `MONITOR_API_KEY` | 只留一个 |
| `database is locked` | 非 WAL / 长事务 | 三个库都开 WAL（代码已开），`busy_timeout=5000` |
| 时区错乱 | 服务器是 UTC | 写库统一转 `Asia/Shanghai`（代码里已处理）；显示不要再转一遍 |
