"""兼容层：真实的通知实现已搬到 `vnpy_domestic.notify.service`。"""

from vnpy_domestic.notify.service import NotificationManager

__all__ = ["NotificationManager"]
