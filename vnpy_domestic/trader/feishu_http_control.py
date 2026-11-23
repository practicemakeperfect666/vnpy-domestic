"""兼容层：飞书控制已拆成 `feishu/parser.py`（指令解析）+ `feishu/app.py`（HTTP 组装）。"""

from vnpy_domestic.feishu.app import (
    build_control_app,
    load_feishu_control,
    reply_text,
    start_control,
)

__all__ = [
    "build_control_app",
    "load_feishu_control",
    "reply_text",
    "start_control",
]
