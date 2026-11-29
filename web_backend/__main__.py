"""命令行入口：独立启动监控后端，与交易进程（run_cta.py）互不影响。

    python -m web_backend                     # 默认 127.0.0.1:8000
    python -m web_backend --port 8123         # 换端口
    MONITOR_DB_PATH=/path/monitor.db python -m web_backend

只读 realtime.db / monitor.db / market.db；交易进程没开也能启动（表结构会自动补齐）。
"""

from __future__ import annotations

import argparse
import os

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m web_backend",
        description="vnpy 监控后端（当前状态 realtime、历史 monitor、K线 market，独立进程）",
    )
    parser.add_argument("--host", default=os.getenv("MONITOR_HOST", "127.0.0.1"),
                        help="监听地址，默认 127.0.0.1（只许本机）")
    parser.add_argument("--port", type=int, default=int(os.getenv("MONITOR_PORT", "8000")),
                        help="监听端口，默认 8000")
    parser.add_argument("--log-level", default=os.getenv("MONITOR_LOG_LEVEL", "info"),
                        choices=["critical", "error", "warning", "info", "debug", "trace"])
    args = parser.parse_args()

    db = (os.getenv("MONITOR_DB_PATH") or "").strip()
    if not db:
        print("[web_backend] 错误：未设置 MONITOR_DB_PATH")
        print("  后端不猜库位置，请显式指定要读的 monitor.db：")
        print(r'  set "MONITOR_DB_PATH=C:\Users\你\Desktop\vnpy\monitor.db"')
        print("  python -m web_backend")
        print("  （realtime.db / market.db 从同一目录推导，放一起即可）")
        raise SystemExit(2)
    print(f"[web_backend] monitor.db = {db}")
    print(f"[web_backend] http://{args.host}:{args.port}  (Ctrl+C 退出)")

    uvicorn.run(
        "web_backend.main:app",
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        reload=False,
    )


if __name__ == "__main__":
    main()
