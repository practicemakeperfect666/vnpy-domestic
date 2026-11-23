"""通知传输层：队列 + 钉钉/飞书 + 回环保护。

设计约束（都是踩过的坑）：
- **交易线程零阻塞**：`send_text` 只入队（有界 200），HTTP 全在 worker 线程；
  队列满时丢最旧的一条，绝不反压交易线程。
- **回环保护**：发送失败会走日志回调，而日志里的“失败”又会触发通知——
  worker 线程用 `threading.local` 标记，引擎据此不再二次入队。
- 消息文案统一在 `notify/templates.py`，这里只负责“怎么发出去”。
"""

import base64
import hashlib
import hmac
import platform
import queue
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import psutil
import requests
from vnpy.trader.constant import Direction, Status

from vnpy_domestic.config import load_secrets
from vnpy_domestic.monitor import repo
from vnpy_domestic.notify.templates import rollover_init_summary

# 账户类型 -> 通知前缀
ACCOUNT_LABELS = {"real": "实盘", "simnow": "模拟盘"}


class NotificationManager:
    """
    统一通知管理器
    支持钉钉和飞书，可自由切换
    """

    # ============================================================
    # 配置区域 - 请在此修改你的通知配置
    # 推荐：在 .vntrader/secrets.yaml 中填写，启动时自动加载
    # ============================================================

    # 通知类型: "dingtalk", "feishu", "both"
    NOTIFY_TYPE = "both"

    # 钉钉配置（默认占位值，会被 secrets.yaml 覆盖）
    DINGTALK_WEBHOOK = ""
    DINGTALK_SECRET = ""

    # 飞书配置（默认占位值，会被 secrets.yaml 覆盖）
    FEISHU_WEBHOOK = ""

    # ============================================================

    def __init__(
        self,
        notify_type: str | None = None,
        dingtalk_webhook: str | None = None,
        dingtalk_secret: str | None = None,
        feishu_webhook: str | None = None,
        config_path: Path | None = None,
        account: str | None = None,
    ):
        """
        初始化通知管理器

        Parameters
        ----------
        notify_type : 通知类型 ("dingtalk", "feishu", "both")，不指定则从 secrets.yaml 或类配置读取
        dingtalk_webhook : 钉钉 webhook 地址（显式传入 > secrets.yaml > 类配置）
        dingtalk_secret : 钉钉签名密钥
        feishu_webhook : 飞书 webhook 地址
        config_path : secrets.yaml 路径，不指定则自动查找
        account : 账户类型（"real"/"simnow"），所有通知会加【实盘】/【模拟盘】前缀
        """
        # 从 secrets.yaml 加载（查找顺序见 vnpy_domestic.config.candidate_paths）
        secrets = load_secrets(config_path)

        self.notify_type = (
            notify_type or secrets.get("notify_type", "") or self.NOTIFY_TYPE
        )
        self.dingtalk_webhook = (
            dingtalk_webhook
            or secrets.get("dingtalk_webhook", "")
            or self.DINGTALK_WEBHOOK
        )
        self.dingtalk_secret = (
            dingtalk_secret
            or secrets.get("dingtalk_secret", "")
            or self.DINGTALK_SECRET
        )
        self.feishu_webhook = (
            feishu_webhook or secrets.get("feishu_webhook", "") or self.FEISHU_WEBHOOK
        )

        # 账户前缀：两个账户共用一个群时，靠它区分【实盘】/【模拟盘】
        self.account = (account or "").strip().lower()
        self.account_label = ACCOUNT_LABELS.get(self.account, self.account)

        self.log_callback = None

        # ── 异步发送：交易事件线程只入队，HTTP 在后台线程做 ──
        # 队列有界：webhook 挂了/被限流时丢最旧的，绝不反压交易线程。
        self._queue: queue.Queue = queue.Queue(maxsize=200)
        # 关键告警（🚨 开头）单独一条小队列：普通消息刷屏时也挤不掉它，
        # 因为“移仓失败/需人工接管”这类消息丢了会直接造成误判。
        self._critical: queue.Queue = queue.Queue(maxsize=50)
        self._closed = threading.Event()
        self._worker_local = threading.local()
        self._thread = threading.Thread(
            target=self._worker, name="notify-worker", daemon=True
        )
        self._thread.start()

    def set_log_callback(self, callback):
        """设置日志回调函数"""
        self.log_callback = callback

    def _log(self, message: str):
        """输出日志"""
        if self.log_callback:
            self.log_callback(message)
        else:
            print(f"[NotificationManager] {message}")

    def _prefix(self, text: str) -> str:
        """给通知加账户前缀；已经带 `【` 的消息不重复加。"""
        if not self.account_label or text.startswith("【"):
            return text
        return f"【{self.account_label}】{text}"

    # ============================================================
    # 钉钉相关方法
    # ============================================================
    def _get_dingtalk_sign(self) -> tuple[str, str]:
        """获取钉钉签名"""
        timestamp = str(round(time.time() * 1000))
        secret_enc = self.dingtalk_secret.encode("utf-8")
        string_to_sign = f"{timestamp}\n{self.dingtalk_secret}"
        hmac_code = hmac.new(
            secret_enc, string_to_sign.encode("utf-8"), hashlib.sha256
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        return timestamp, sign

    def _send_dingtalk_text(self, text: str) -> bool:
        """发送钉钉文本消息"""
        if not self.dingtalk_webhook:
            self._log("钉钉 webhook 未配置")
            return False

        try:
            timestamp, sign = self._get_dingtalk_sign()
            url = f"{self.dingtalk_webhook}&timestamp={timestamp}&sign={sign}"
            data = {"msgtype": "text", "text": {"content": text}}
            resp = requests.post(url, json=data, timeout=5)
            if resp.status_code == 200 and resp.json().get("errcode") == 0:
                self._log("钉钉消息发送成功")
                return True
            else:
                self._log(f"钉钉发送失败：{resp.text}")
                return False
        except Exception as e:
            self._log(f"钉钉发送异常：{e}")
            return False

    # ============================================================
    # 飞书相关方法
    # ============================================================
    def _send_feishu_text(self, text: str) -> bool:
        """发送飞书文本消息"""
        if not self.feishu_webhook:
            self._log("飞书 webhook 未配置")
            return False

        try:
            data = {"msg_type": "text", "content": {"text": text}}

            resp = requests.post(self.feishu_webhook, json=data, timeout=5)
            result = resp.json()

            if result.get("code") == 0:
                self._log("飞书消息发送成功")
                return True
            else:
                self._log(f"飞书发送失败：{result}")
                return False
        except Exception as e:
            self._log(f"飞书发送异常：{e}")
            return False

    # ============================================================
    # 统一发送接口
    # ============================================================
    def send_text(self, text: str, force_type: str | None = None, *,
                  critical: bool = False) -> bool:
        """把消息放入发送队列（**不阻塞调用方**）。

        HTTP 在后台线程 `_worker` 里做，交易事件线程只做一次入队。返回值表示
        "是否成功入队"，不代表已送达；队列满（webhook 挂了/被限流）时丢弃最旧的
        一条并返回 False，绝不反压交易线程。

        `🚨` 开头的消息（或显式 `critical=True`）走独立小队列，普通消息刷屏时
        不会被挤掉 —— 移仓失败/需人工接管这类消息丢了会直接造成误判。
        """
        if self._closed.is_set():
            return False
        text = self._prefix(text)
        is_critical = critical or "🚨" in text[:40]
        target = self._critical if is_critical else self._queue
        label = "关键告警" if is_critical else "通知"
        try:
            target.put_nowait((text, force_type))
            return True
        except queue.Full:
            # 丢最旧一条，再尝试把**新消息**放进去；不能连新消息一起丢
            try:
                target.get_nowait()
            except queue.Empty:
                pass
            try:
                target.put_nowait((text, force_type))
                self._log(f"{label}队列已满，已丢弃最旧的一条")
                return True
            except queue.Full:
                self._log(f"{label}队列已满，新消息未入队：{text[:40]}")
                return False

    def _send_now(self, text: str, force_type: str | None = None) -> bool:
        """同步发送（原 send_text 实现；只在 worker 线程或测试里调用）。"""
        notify_type = force_type or self.notify_type

        if notify_type == "dingtalk":
            return self._send_dingtalk_text(text)
        elif notify_type == "feishu":
            return self._send_feishu_text(text)
        elif notify_type == "both":
            ok1 = self._send_dingtalk_text(text)
            ok2 = self._send_feishu_text(text)
            self._log(f"钉钉: {'✓' if ok1 else '✗'}, 飞书: {'✓' if ok2 else '✗'}")
            return ok1 or ok2
        else:
            self._log(f"未知的通知类型: {notify_type}")
            return False

    def _worker(self) -> None:
        """后台发送线程：串行取队列，单条异常不影响后续。"""
        self._worker_local.active = True
        while True:
            try:                       # 关键告警优先发
                item = self._critical.get_nowait()
            except queue.Empty:
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    if self._closed.is_set():
                        break
                    continue
            if item is None:
                break
            text, force_type = item
            try:
                self._send_now(text, force_type)
            except Exception as exc:  # 兜底：worker 线程绝不能死
                self._log(f"通知发送异常：{exc}")

    def is_worker_thread(self) -> bool:
        """当前线程是不是通知 worker（引擎 write_log 用它挡住"发送失败回环"）。"""
        return bool(getattr(self._worker_local, "active", False))

    def close(self, timeout: float = 5.0) -> None:
        """退出前把队列里的消息尽量发完（最多等 timeout 秒）。"""
        if self._closed.is_set():
            return
        deadline = time.time() + timeout
        while (not self._critical.empty() or not self._queue.empty()) \
                and time.time() < deadline:
            time.sleep(0.05)
        self._closed.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=1.0)

    # ============================================================
    # 辅助方法：格式化各类消息
    # ============================================================
    def send_test_message(self) -> bool:
        """发送测试消息，用于验证配置是否正确"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        text = f"""📢 测试消息

这是一条测试消息，用于验证通知配置是否正确。

⏰ 时间：{now}
📱 钉钉：{"✅ 已配置" if self.dingtalk_webhook else "❌ 未配置"}
📱 飞书：{"✅ 已配置" if self.feishu_webhook else "❌ 未配置"}
🔄 通知类型：{self.notify_type}

✅ 配置验证中，请确认能收到此消息。"""
        return self.send_text(text)

    def send_status_summary(
        self, messages: list, total: int, idx: int, seq: int = 0
    ) -> bool:
        """发送策略状态汇总"""
        suffix = f" [{idx}/{total}]" if total > 1 else ""
        seq_tag = f" {seq}" if seq else ""
        header = f"📊 策略状态 ({datetime.now().strftime('%H:%M')}){seq_tag}{suffix}"
        bar = "─" * 30
        body = "\n\n".join(messages)
        text = f"{header}\n{bar}\n{body}\n{bar}"
        return self.send_text(text)

    @staticmethod
    def format_position_text(positions, engine=None) -> str:
        """持仓表同时给逐笔和逐日两套口径。

        - 逐日：CTP 的 PositionProfit，昨仓按昨结算、今仓按开仓价；
        - 逐笔：monitor.db 的成交按 account + vt_symbol + 方向 FIFO 重建的
          剩余批次，按开仓价加权，旧仓+今仓一起合并，不按昨/今拆。
        """
        if not positions:
            return "  无持仓"

        real_positions = [p for p in positions if abs(p.volume) > 0]
        if not real_positions:
            return "  无持仓"

        lines = [
            "  合约           方向  手数  逐笔均价   逐笔浮动    逐日成本    逐日浮动"
        ]
        lines.append("  " + "-" * 72)

        for p in real_positions:
            if p.direction == Direction.NET:
                dir_str = "多" if p.volume > 0 else "空"
                volume = abs(p.volume)
                sign = 1 if p.volume > 0 else -1
            else:
                dir_str = "多" if p.direction == Direction.LONG else "空"
                volume = p.volume
                sign = 1 if p.direction == Direction.LONG else -1

            direction = "LONG" if sign > 0 else "SHORT"
            entry_avg = None
            entry_pnl = None
            coverage = 0.0
            if engine is not None:
                size = 0.0
                try:
                    contract = engine.main_engine.get_contract(p.vt_symbol)
                    size = float(getattr(contract, "size", 0) or 0)
                except Exception:
                    size = 0.0
                last = None
                try:
                    last = engine.last_prices.get(p.vt_symbol)
                except Exception:
                    last = None
                if not last and size and volume:
                    last = p.price + p.pnl / (volume * size * sign)
                if size and last:
                    # 逐笔批次只认 monitor.db：按 account + vt_symbol + 方向
                    # 从成交流水重建，不依赖策略名/JSON。策略改名、换类、
                    # 多策略同合约、策略被删除都不影响账户级批次。
                    try:
                        db_lots = repo.lots_from_trades(
                            getattr(engine, "monitor", None),
                            getattr(engine, "account", ""),
                            p.vt_symbol,
                            direction,
                            engine.write_log,
                        )
                    except Exception:
                        db_lots = []
                    lots_volume = sum(float(b[0]) for b in db_lots)
                    lots_cost = sum(float(b[0]) * float(b[1]) for b in db_lots)
                    if lots_volume > 0:
                        coverage = lots_volume
                        # 数据库成交和 CTP 总仓不一致（漏成交/漏平仓/手动仓）
                        # 时，不用残缺历史算逐笔，避免把“覆盖不全”当成真盈亏。
                        if abs(lots_volume - volume) <= 1e-6:
                            entry_avg = lots_cost / lots_volume
                            entry_pnl = (last - entry_avg) * lots_volume * size * sign

            entry_avg_s = f"{entry_avg:9.2f}" if entry_avg is not None else "       --"
            entry_pnl_s = f"{entry_pnl:12.2f}" if entry_pnl is not None else "          --"
            line = (
                f"  {p.vt_symbol:<14} {dir_str:<4} {volume:>4.0f}  "
                f"{entry_avg_s}  {entry_pnl_s}  {p.price:>9.2f}  {p.pnl:>12.2f}"
            )
            lines.append(line)
            if coverage and abs(coverage - volume) > 1e-6:
                lines.append(
                    f"    逐笔数据库成交不完整 {coverage:g}/{volume:g} 手，"
                    f"逐笔列不显示，以逐日为准"
                )
            elif engine is not None and not coverage:
                lines.append("    逐笔无数据库成交（未启用监控/手动仓/历史缺失），以逐日为准")

        lines.append("")
        lines.append(
            "  注：逐日=CTP逐日盯市（昨仓按昨结算、今仓按开仓）；"
            "逐笔=数据库成交按FIFO重建的剩余批次加权，旧仓+今仓合并，不含已平仓盈亏"
        )
        return "\n".join(lines)

    def send_account_report(self, main_engine, order_stats: dict | None = None,
                            engine=None) -> None:
        """发送账户资金 + 持仓 + 系统状态报告"""
        try:
            accounts = main_engine.get_all_accounts()
            if accounts:
                acc = accounts[0]
                balance = acc.balance
                available = acc.available
            else:
                balance = available = 0.0

            positions = main_engine.get_all_positions()
            pos_text = self.format_position_text(positions, engine=engine)

            # ── 订单状态统计 ──
            order_lines = ""
            if order_stats:
                STATUS_KEYS = [
                    "提交中",
                    "未成交",
                    "部分成交",
                    "全部成交",
                    "已撤销",
                    "拒单",
                ]
                parts = []
                for label in STATUS_KEYS:
                    cnt = order_stats.get(label, 0)
                    if cnt:
                        parts.append(f"{label}:{cnt}")
                if parts:
                    total = order_stats.get("总计", 0)
                    order_lines = f"  当日订单: {'  '.join(parts)}  |  共{total}笔\n"

            try:
                cpu = f"{psutil.cpu_percent(interval=1)}%"
                mem = f"{psutil.virtual_memory().percent}%"
                disk = f"{psutil.disk_usage('/').percent}%"
                boot = datetime.fromtimestamp(psutil.boot_time())
                uptime = str(datetime.now() - boot).split(".")[0]
            except Exception:
                cpu = mem = disk = uptime = "N/A"

            # ── 挂单信息 ──
            active_orders = main_engine.get_all_active_orders()
            pending_lines = ""
            if active_orders:
                DIR_MAP = {Direction.LONG: "多", Direction.SHORT: "空"}
                STATUS_MAP = {
                    Status.SUBMITTING: "提交中",
                    Status.NOTTRADED: "未成交",
                    Status.PARTTRADED: "部成",
                }
                lines = []
                for o in active_orders:
                    strat_name = (
                        o.reference.replace("CtaStrategy_", "") if o.reference else ""
                    )
                    dir_label = DIR_MAP.get(o.direction, "?")
                    status_label = STATUS_MAP.get(o.status, str(o.status))
                    status_code = o.status.name  # SUBMITTING / NOTTRADED / PARTTRADED
                    lines.append(
                        f"    {strat_name} {o.symbol} {dir_label} @{o.price} "
                        f"{o.traded}/{o.volume}手 {status_label}({status_code})"
                    )
                pending_lines = "  挂单:\n" + "\n".join(lines) + "\n\n"

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sep = "─" * 40
            text = (
                f"📊 账户报告 ({now_str})\n"
                f"{sep}\n"
                f"  动态权益: {balance:>12.2f}\n"
                f"  可用资金: {available:>12.2f}\n"
                f"{order_lines}"
                f"{pending_lines}"
                f"  持仓:\n{pos_text}\n"
                f"\n"
                f"  运行: {uptime}  |  CPU: {cpu}\n"
                f"  内存: {mem}  |  磁盘: {disk}"
            )
            self.send_text(text)
        except Exception as e:
            self._log(f"账户报告生成异常: {e}")

    def send_rollover_init_summary(self, results: dict) -> None:
        """发送初始化换月检查汇总通知（文案见 notify.templates）。"""
        text = rollover_init_summary(results)
        if text:
            self.send_text(text)

    # ============================================================
    # 系统信息与通知
    # ============================================================

    def send_startup_notification(self) -> bool:
        """发送启动通知"""
        message = f"""
🚀 **CTA策略系统启动**
⏰ 时间: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
📊 状态: 系统初始化完成，策略已加载

系统信息:
• 主机: {platform.node()}
• 系统: {platform.system()} {platform.release()}
• Python: {platform.python_version()}
        """
        return self.send_text(message)

    def send_shutdown_notification(self) -> bool:
        """发送关闭通知"""
        message = f"""
🛑 **CTA策略系统关闭**
⏰ 时间: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
📊 状态: 系统正常退出
        """
        return self.send_text(message)


# 测试入口
if __name__ == "__main__":
    print("=" * 50)
    print("通知管理器测试")
    print("=" * 50)

    nm = NotificationManager()

    print("\n发送测试消息...")
    success = nm.send_test_message()

    if success:
        print("\n✅ 测试消息发送成功！请检查钉钉/飞书是否收到消息。")
    else:
        print("\n❌ 测试消息发送失败，请检查配置。")

    print("\n当前配置:")
    print(f"  通知类型: {nm.notify_type}")
    print(f"  钉钉 Webhook: {nm.dingtalk_webhook[:50]}...")
    print(f"  飞书 Webhook: {nm.feishu_webhook[:50]}...")
