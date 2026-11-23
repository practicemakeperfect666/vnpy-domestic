"""飞书消息解析（纯函数，可单测）。

把「@机器人 停止/重启」这类文本翻译成一个动作，并做账户防呆：
- 没 @ 本机器人 -> 忽略（返回 None）；
- 认不出动作 -> 只回用法；
- 指令里同时写了「实盘」「模拟盘」-> 拒绝；
- 写的是另一个账户 -> 拒绝并提示 @ 对应机器人。

真实发送/入队由 `feishu/app.py` 负责，这一层不碰网络、不碰队列。
"""

from __future__ import annotations

from dataclasses import dataclass

ACCOUNT_LABEL = {"real": "实盘", "simnow": "模拟盘"}


@dataclass
class Command:
    """kind: ``do`` = 执行动作；``say`` = 只回一句话。"""

    kind: str
    action: str = ""
    reply: str = ""


def _label(account: str) -> str:
    return ACCOUNT_LABEL.get(account, account)


def parse_command(text: str, mention_open_ids: list[str], bot_open_id: str,
                  account: str) -> Command | None:
    """解析一条群消息；返回 None 表示“不是发给本机器人的，忽略”。"""
    if bot_open_id not in (mention_open_ids or []):
        return None

    my_label = _label(account)
    action = "stop" if "停止" in text else "restart" if "重启" in text else ""

    said: list[str] = []
    if "实盘" in text:
        said.append("real")
    if "模拟" in text:
        said.append("simnow")

    if not action:
        return Command(
            kind="say",
            reply=f"无法识别指令。用法：@机器人 停止 / 重启（本机器人是「{my_label}」）",
        )
    if len(said) > 1:
        return Command(kind="say", reply="⚠️ 指令里同时出现了「实盘」和「模拟盘」，请只写一个。")
    if said and said[0] != account:
        other = _label(said[0])
        return Command(
            kind="say",
            reply=(f"⚠️ 你 @ 的是「{my_label}」机器人，但指令写的是「{other}」。\n"
                   f"  {other}的操作请 @{other}机器人。"),
        )
    return Command(kind="do", action=action)
