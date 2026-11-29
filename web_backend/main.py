"""FastAPI entry point for the web monitor backend.

Run with:
    python -m uvicorn web_backend.main:app --host 127.0.0.1 --port 8000
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api import router as api_router
from .db import init_db, init_market, init_realtime
from .ws import broadcast_loop
from .ws import router as ws_router

logger = logging.getLogger("web_backend.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    try:
        init_realtime()
    except Exception:
        logger.exception("realtime.db 初始化失败，当前状态接口将不可用")
    try:
        init_market()
    except Exception:
        logger.exception("market.db 初始化失败，K 线接口将不可用")
    task = asyncio.create_task(broadcast_loop())
    yield
    task.cancel()


app = FastAPI(title="vnpy-domestic web monitor", lifespan=lifespan)

# 允许的跨域来源：默认只放本机 Vite；部署时用 MONITOR_ALLOWED_ORIGINS 覆盖（逗号分隔）。
# 同源部署（nginx 同时提供 dist 和 /api）根本不会触发 CORS，这条只是给直连 8000 开发用。
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "MONITOR_ALLOWED_ORIGINS",
        "http://127.0.0.1:5173,http://localhost:5173",
    ).split(",")
    if o.strip()
]

# 可选 API Key：留空 = 不鉴权（默认）；设置后请求需带 X-API-Key 或 ?token=
API_KEY = os.getenv("MONITOR_API_KEY", "").strip()

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

if API_KEY:
    @app.middleware("http")
    async def api_key_guard(request: Request, call_next):
        # 预检请求和文档放行，否则浏览器跨域预检会被 401 挡住
        if request.method == "OPTIONS" or request.url.path in (
            "/api/time",
            "/docs",
            "/openapi.json",
        ):
            return await call_next(request)
        key = request.headers.get("x-api-key") or request.query_params.get("token")
        if key != API_KEY:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return await call_next(request)

app.include_router(api_router)
app.include_router(ws_router)
