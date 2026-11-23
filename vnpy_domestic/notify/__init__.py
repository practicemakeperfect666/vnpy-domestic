"""通知层：传输（notify.service）与文案（notify.templates）分离。

注意：包本身不再 re-export `NotificationManager`——请显式从
`vnpy_domestic.notify.service` 导入，避免 `from vnpy_domestic.notify import templates`
这种轻量引用被拖进整条 HTTP/队列实现。
"""
