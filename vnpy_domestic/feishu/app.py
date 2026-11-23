"""飞书 HTTP 回调：验签/解密 + 指令入队 + 回复。

- 一个账户一个自建应用、一个端口（实盘 3000 / 模拟盘 3001），@谁控谁；
- 回调必须在 3 秒内返回，所以解析后只入队，真正的启停由父进程主循环执行；
- `message_id` 去重，防飞书重试导致同一指令执行两次；
- `feishu_verification_token` 为空时**不启动控制**（防伪造回调）。

指令解析在 `feishu/parser.py`，这里只做 HTTP 与线程相关的胶水。
"""

from __future__ import annotations

import json
import logging
import os
import warnings
from collections import deque

from vnpy_domestic.config import load_secrets
from vnpy_domestic.feishu.parser import parse_command

# 压制 lark_oapi 的 pkg_resources 弃用告警（setuptools>=81 触发，不影响功能）
warnings.filterwarnings("ignore", message=".*pkg_resources.*deprecated.*")

# 飞书 API 必须直连，不能走 Clash 代理（否则 reply 被 RemoteDisconnected 打断）
os.environ["NO_PROXY"] = (
    os.environ.get("NO_PROXY", "") + ",open.feishu.cn,*.feishu.cn,127.0.0.1,localhost"
)
os.environ["no_proxy"] = (
    os.environ.get("no_proxy", "") + ",open.feishu.cn,*.feishu.cn,127.0.0.1,localhost"
)

logger = logging.getLogger("feishu_control")


def load_feishu_control() -> dict:
    """从 secrets.yaml 读飞书控制凭证；缺 app_id 返回空 dict（= 不启用控制）。"""
    secrets = load_secrets()
    try:
        port = int(secrets.get("feishu_port") or 0)
    except (TypeError, ValueError):
        port = 0

    return {
        "app_id": secrets.get("feishu_app_id", ""),
        "app_secret": secrets.get("feishu_app_secret", ""),
        "encrypt_key": secrets.get("feishu_encrypt_key", ""),
        "verification_token": secrets.get("feishu_verification_token", ""),
        "bot_open_id": secrets.get("feishu_bot_open_id", ""),
        "host": secrets.get("feishu_host", "127.0.0.1"),
        "public_url": secrets.get("feishu_public_url", ""),
        # 控制服务端口；0 表示按账户默认（实盘 3000 / 模拟盘 3001）
        "port": port,
    }


def reply_text(app_id, app_secret, msg_id, text):
    """执行完成后回复飞书消息（run_cta 主循环调用）。"""
    if not app_id or not msg_id:
        return
    try:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        client = lark.Client.builder().app_id(app_id).app_secret(app_secret).build()
        req = (
            ReplyMessageRequest.builder()
            .message_id(msg_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": text}))
                .build()
            )
            .build()
        )
        client.im.v1.message.reply(req)
    except Exception as e:
        logger.error(f"飞书回复失败: {e}")


def _extract_text(msg) -> str:
    """去掉 @机器人 留下的占位 key，得到纯指令文本。"""
    content = json.loads(msg.content)
    text = content.get("text", "").strip()
    for mention in getattr(msg, "mentions", None) or []:
        text = text.replace(mention.key, "").strip()
    return text


def build_control_app(ctrl_queue, app_id, app_secret, encrypt_key,
                      verification_token, bot_open_id, account: str = "real"):
    """构建 FastAPI app：回调验签解密 -> 解析 -> 入队。

    `ctrl_queue` 里放 `(kind, payload, message_id)`：
    - kind="do"  -> payload 是 "stop"/"restart"，由父进程执行；
    - kind="say" -> payload 是回复文本，只回不执行。
    """
    account = "simnow" if str(account).lower() == "simnow" else "real"
    my_label = "模拟盘" if account == "simnow" else "实盘"

    import lark_oapi as lark
    from fastapi import FastAPI, Request
    from fastapi.responses import Response
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
    from lark_oapi.core.model import RawRequest

    seen_message_ids: deque = deque(maxlen=200)      # 飞书重试/重复推送只处理一次

    def on_message(data: P2ImMessageReceiveV1):
        msg = data.event.message
        if msg.message_id in seen_message_ids:
            logger.info(f"[飞书控制] 重复消息，跳过: {msg.message_id}")
            return
        seen_message_ids.append(msg.message_id)

        mentions = getattr(msg, "mentions", None) or []
        mention_ids = [m.id.open_id for m in mentions] if mentions else []
        logger.info(
            f"[飞书控制] 收到消息 type={msg.message_type} "
            f"mentions={mention_ids} bot_open_id={bot_open_id}"
        )

        if msg.message_type != "text":
            return
        text = _extract_text(msg)
        logger.info(f"[飞书控制] 识别文本: {text!r}（本机器人={my_label}）")

        command = parse_command(text, mention_ids, bot_open_id, account)
        if command is None:
            logger.info("[飞书控制] 忽略：没有 @ 本机器人")
            return
        if command.kind == "say":
            ctrl_queue.put(("say", command.reply, msg.message_id))
        else:
            ctrl_queue.put(("do", command.action, msg.message_id))

    # 注意：on_message 必须先定义再 register（否则 NameError）
    event_handler = (
        lark.EventDispatcherHandler.builder(encrypt_key, verification_token)
        .register_p2_im_message_receive_v1(on_message)
        .build()
    )

    app = FastAPI()

    @app.post("/webhook/feishu")
    async def feishu_webhook(request: Request):
        # 这个版本的 lark-oapi 没有 fastapi adapter，手动构造 RawRequest
        body = await request.body()
        logger.info(f"[飞书控制] 收到HTTP请求 body={body[:300]!r}")
        raw_req = RawRequest()
        raw_req.uri = request.url.path
        raw_req.body = body
        raw_req.headers = dict(request.headers)
        raw_resp = event_handler.do(raw_req)      # 内部完成解密 + 验签 + URL 验证
        return Response(
            content=raw_resp.content,
            status_code=raw_resp.status_code,
            headers=dict(raw_resp.headers),
        )

    return app


def start_control(app, host="127.0.0.1", port=3000):
    """阻塞运行 uvicorn（放独立线程；非主线程安全）。"""
    import uvicorn

    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    uvicorn.Server(config).run()
