import json
import multiprocessing
import os
import queue
import subprocess
import sys
import threading
import time as time_mod
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from time import sleep

# Ensure datetime.now() returns Beijing time (server may run UTC).
# Windows C runtime can't parse IANA names like "Asia/Shanghai" and falls back
# to UTC (8h behind), breaking check_trading_period(); system tz is already CST.
if sys.platform != "win32":
    os.environ.setdefault("TZ", "Asia/Shanghai")
    if hasattr(time_mod, "tzset"):
        time_mod.tzset()

from vnpy.event import EventEngine
from vnpy.trader.engine import MainEngine
from vnpy.trader.logger import INFO, logger
from vnpy.trader.setting import SETTINGS
from vnpy.trader.utility import get_file_path
from vnpy_ctastrategy.base import EVENT_CTA_LOG
from vnpy_ctp import CtpGateway

from vnpy_domestic import register_akshare
from vnpy_domestic.config import find_secrets, load_secrets
from vnpy_domestic.feishu import (
    build_control_app,
    load_feishu_control,
    reply_text,
    start_control,
)
from vnpy_domestic.notify.service import NotificationManager
from vnpy_domestic.RolloverCtaEngine.RolloverCtaEngine import RolloverCtaEngine
from vnpy_domestic.trader.update_trading_times import run_and_save

# vnpy 按 datafeed.name 直接 import "vnpy_akshare"，必须先注册别名再 init_engine
if not register_akshare():
    logger.warning("akshare 数据源注册失败：历史 K 线可能加载不到（不影响 CTP 下单）")

SETTINGS["log.active"] = True
SETTINGS["log.level"] = INFO
SETTINGS["log.console"] = True


# ── Chinese futures market trading period (day/night) ──
DAY_START = dtime(8, 45)
DAY_END = dtime(15, 1)

NIGHT_START = dtime(20, 45)
NIGHT_END = dtime(23, 5)  # 夜盘当日收盘（豆粕/白糖/螺纹/PTA/PVC 等 23:00 收）

# 夜盘是否跨零点：跑到 01:00 收（有色）或 02:30 收（原油/贵金属）的品种时改 True
NIGHT_CROSS_MIDNIGHT = True
MIDNIGHT_END = dtime(2, 45)  # 跨零点夜盘延续截止（NIGHT_CROSS_MIDNIGHT=True 时生效）


def check_trading_period() -> bool:
    """检查当前是否在交易时段内（周六周日不交易；凌晨归前一交易日）

    具体规则在 `domain.sessions.in_trading_session`（纯函数、可单测）：
    周末/节假日不跑，节前最后一个交易日晚上没有夜盘，凌晨段按前一晚那场夜盘判断。
    没有交易日历时退回"只跳周末"的老行为。
    """
    from vnpy_domestic.domain import sessions

    return sessions.in_trading_session(
        datetime.now(),
        day_start=DAY_START,
        day_end=DAY_END,
        night_start=NIGHT_START,
        night_end=NIGHT_END,
        night_cross_midnight=NIGHT_CROSS_MIDNIGHT,
        midnight_end=MIDNIGHT_END,
    )


def _load_secrets() -> dict:
    """读 secrets.yaml（simnow 凭证 / 飞书 webhook）；查找顺序见 vnpy_domestic.config。"""
    return load_secrets()


def load_ctp_setting() -> dict:
    """加载 CTP 配置：simnow 凭证读 secrets.yaml，实盘全走环境变量（不落盘）"""
    mode = os.getenv("CTP_MODE", "real")

    if mode == "simnow":
        # simnow 凭证写在账户目录 .vntrader/secrets.yaml（虚拟资金，不敏感）
        secrets = _load_secrets()
        username = secrets.get("simnow_user", "")
        password = secrets.get("simnow_password", "")
        if not username or not password:
            return {}
        return {
            "用户名": username,
            "密码": password,
            "经纪商代码": "9999",
            "交易服务器": "182.254.243.31:30003",
            "行情服务器": "182.254.243.31:30013",
            "产品名称": "simnow_client_test",
            "授权编码": "0000000000000000",
            "产品信息": "",
        }

    # 实盘：凭证与服务器信息全走环境变量，代码里不留真实信息
    username = os.getenv("CTP_USER")
    password = os.getenv("CTP_PASSWORD")
    if not username or not password:
        return {}
    return {
        "用户名": username,
        "密码": password,
        "经纪商代码": os.getenv("CTP_BROKER", ""),
        "交易服务器": os.getenv("CTP_TD_SERVER", ""),
        "行情服务器": os.getenv("CTP_MD_SERVER", ""),
        "产品名称": os.getenv("CTP_APPID", ""),
        "授权编码": os.getenv("CTP_AUTHCODE", ""),
        "产品信息": "",
    }


def _patch_ctp_push_handlers() -> None:
    """给 vnpy_ctp 打两处补丁：推送回调加 try/except、下单加全局锁。

    推送回调：`onRtnOrder` 用 `symbol_contract_map[symbol]`、`onRtnTrade` 用
    `sysid_orderid_map[OrderSysID]`，都是直接下标。如果合约还没缓存、或者
    先丢了 OnRtnOrder（sysid 没映射），回调里就会 KeyError —— 异常抛进 CTP
    的 C++ 回调线程，表现就是“没有回报”，严重时整个进程消失。包一层只记日志。

    下单：`CtpTdApi.send_order()` 里 `self.order_ref += 1` 是**非原子**的
    （先读、再加、再写）。多实例并发移仓时会有多条线程同时下单，可能拿到
    同一个 OrderRef —— CTP 会拒单，更糟的是 vnpy 用
    `frontid_sessionid_orderref` 做 orderid，重复就会串单。
    这里给它套一把模块级锁，把发单串行化（一次 ReqOrderInsert 是微秒级，
    对并发度影响可以忽略）。
    """
    try:
        from vnpy_ctp.gateway.ctp_gateway import CtpTdApi
    except Exception:
        return

    for name in ("onRtnOrder", "onRtnTrade"):
        original = getattr(CtpTdApi, name, None)
        if original is None or getattr(original, "_dsh_guarded", False):
            continue

        def make(fn, fname):
            def wrapper(self, data, *args, **kwargs):
                try:
                    return fn(self, data, *args, **kwargs)
                except Exception as exc:      # noqa: BLE001
                    try:
                        self.gateway.write_log(
                            f"CTP 推送处理异常（{fname}）：{exc}，已忽略"
                        )
                    except Exception:
                        pass

            wrapper._dsh_guarded = True
            return wrapper

        setattr(CtpTdApi, name, make(original, name))

    original_send = getattr(CtpTdApi, "send_order", None)
    if original_send is not None and not getattr(original_send, "_dsh_locked", False):
        _ctp_send_lock = threading.Lock()

        def locked_send_order(self, req, *args, **kwargs):
            with _ctp_send_lock:
                return original_send(self, req, *args, **kwargs)

        locked_send_order._dsh_locked = True
        CtpTdApi.send_order = locked_send_order


def _rollover_alert(text: str, notify=None) -> None:
    """换月表相关的失败提醒：优先走 notify，失败就只记日志，绝不影响交易。

    `notify` 必须由调用方传进来 —— 它是 `run_child()` 里的局部变量，
    模块级没有这个名字（之前直接引用会 NameError，被下面的 except 吞掉）。
    """
    logger.error(text.replace("\n", " "))
    if notify is None:
        logger.warning("换月表提醒未发送：没有可用的 notify 实例")
        return
    try:
        notify.send_text(text)
    except Exception as exc:
        logger.error(f"换月表提醒发送失败：{exc}")


def _notify_holiday_once(notify, sent_day: str) -> str:
    """节假日前的"接下来休市"通知；返回已通知的日期。

    判据：今天是交易日、且**今晚没有夜盘**（= 明天起休市，周末不算）。
    这条与进程启停共用 `calendar.has_night_session`，所以口径不会打架。
    没有交易日历时 has_night_session 一律返回 True，这里就永不误报。
    """
    now = datetime.now()
    today = now.date()
    if now.hour < 15 or sent_day == today.isoformat():
        return sent_day

    marker = Path.cwd() / ".vntrader" / ".holiday_notice"
    try:
        if marker.read_text(encoding="utf-8").strip() == today.isoformat():
            return today.isoformat()        # 今天已经发过（父进程重启也不重发）
    except OSError:
        pass

    try:
        from vnpy_domestic.domain import calendar as cal

        if not cal.is_trading_day(today) or cal.has_night_session(today):
            return sent_day                 # 今晚有夜盘 / 今天不开市 → 不是休市前夜
        nxt = cal.next_trading_day(today + timedelta(days=1))
    except Exception as exc:
        logger.warning(f"休市通知跳过（日历不可用）：{exc}")
        return sent_day

    days_off = (nxt - today).days - 1
    try:
        notify.send_text(
            f"🏖 接下来休市\n"
            f"  最后交易日: {today}\n"
            f"  休市: {today + timedelta(days=1)} ~ {nxt - timedelta(days=1)}"
            f"（{days_off} 个自然日）\n"
            f"  恢复交易: {nxt}\n"
            f"  今晚没有夜盘；持仓按当前状态保留，节后照常记账"
        )
    except Exception as exc:
        logger.error(f"休市通知发送失败：{exc}")
        return sent_day

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(today.isoformat(), encoding="utf-8")
    except OSError as exc:
        logger.warning(f"休市通知标记写入失败（通知已发出）：{exc}")
    return today.isoformat()


def _rollover_watchdog(notify=None) -> None:
    """每个交易日 17:30：直接跑 vnpy_domestic.rollover.daily，把复权表推进到最新交易日。

    两个坑，这里都修掉了：
    1. **必须跑在父进程**：子进程 15:01 收盘就退出，17:30 时它早没了；
    2. **不能再"先 check，rc==10 才更新"**：check 只看主力变没变，返回 0 就跳过，
       而 `data_through`（表覆盖到哪天）只有真正跑 update 才会推进——没有换月的
       日子表会永远停在原地，超过 10 天引擎就拒绝拿它判主力。
       rollover_daily 自带 `--skip-fresh`，表已最新时 3 秒内退出，每天跑成本可接受。
    """
    repo = Path(__file__).resolve().parent
    py = sys.executable
    # 用 -m 形式调包内模块，不再依赖 scripts/ 下的壳文件。
    # 子进程的 cwd 是账户目录，所以要显式把仓库根塞进 PYTHONPATH。
    child_env = {**os.environ, "PYTHONPATH": str(repo)}

    run_at = (17, 30)
    # 完成标记：**同一天只跑一次，跨进程重启也生效**。
    # 否则为夜盘重开窗口时，只要时间过了 17:30，每次启动都会把 1~2 分钟的更新再跑一遍。
    # 只有 rc==0 才写标记；失败不写，下次启动会重试。
    marker = Path.cwd() / ".vntrader" / ".rollover_done"
    done_day = None
    try:
        if marker.read_text(encoding="utf-8").strip() == datetime.now().date().isoformat():
            done_day = datetime.now().date()
            logger.info(f"换月表：今天已更新过（{marker}），本次启动不重复跑")
    except OSError:
        pass

    while True:
        try:
            now = datetime.now()
            if (now.weekday() < 5
                    and (now.hour, now.minute) >= run_at
                    and done_day != now.date()):
                done_day = now.date()
                logger.info("换月表：开始收盘后更新（内部先查主力再增量写表）")
                started = time_mod.time()
                # cwd 用账户目录：脚本据此选 cta_strategy_setting.json 和 secrets.yaml
                rc = subprocess.call(
                    [py, "-m", "vnpy_domestic.rollover.daily"],
                    cwd=os.getcwd(), env=child_env,
                )
                logger.info(
                    f"换月表：更新结束 rc={rc}，"
                    f"用时 {time_mod.time() - started:.0f}s"
                )
                if rc == 0:
                    try:
                        marker.parent.mkdir(parents=True, exist_ok=True)
                        marker.write_text(now.date().isoformat(), encoding="utf-8")
                    except OSError as exc:
                        logger.warning(f"换月表：写完成标记失败（不影响本次更新）：{exc}")
                else:
                    # 兜底：万一 daily 自己没发出去（崩溃/没配 webhook）
                    _rollover_alert(notify=notify, text=
                        f"🚨 换月复权表更新失败（退出码 {rc}）\n"
                        f"  交易品种的复权因子可能已过期\n"
                        f"  日志：monitor.db 的 logs 表（account=rollover）"
                        f"、或账户目录 .vntrader/log/vt_YYYYMMDD.log"
                    )
        except Exception as exc:
            logger.error(f"换月表守护线程异常：{exc}")
        sleep(60)


def _wait_or_stop(seconds: float, child_conn) -> bool:
    """启动阶段的 sleep：每秒检查一次父进程有没有发 stop，能及时干净退出。"""
    deadline = time_mod.time() + seconds
    while time_mod.time() < deadline:
        sleep(min(1.0, max(0.0, deadline - time_mod.time())))
        if child_conn is not None and child_conn.poll():
            try:
                if child_conn.recv() == "stop":
                    return True
            except EOFError:
                return True
    return False


def _safe(label: str, fn):
    """执行退出收尾的一步，失败只记日志。

    退出路径上的每一步都可能抛异常（通知队列满了、库被锁、策略状态不一致）。
    不兜底的话，前一步失败会让后面的「撤挂单 / 标记挂单失效」全部跳过 ——
    进程死了、挂单还留在柜台上，这是实盘里最贵的一种失败。
    """
    try:
        return fn()
    except Exception as exc:
        logger.error(f"{label}失败：{exc}")
        return None


def run_child(child_conn=None) -> None:
    """子进程：运行 vnpy 全栈"""
    SETTINGS["log.file"] = True

    ctp_setting = load_ctp_setting()
    if not ctp_setting:
        mode = os.getenv("CTP_MODE", "real")
        if mode == "simnow":
            hint = (".vntrader/secrets.yaml 里的 simnow_user / "
                    "simnow_password 是否齐全")
        else:
            hint = ("检查环境变量 CTP_USER / CTP_PASSWORD / CTP_BROKER / "
                    "CTP_TD_SERVER / CTP_MD_SERVER；想连 simnow 请先 set "
                    "CTP_MODE=simnow")
        logger.error(f"CTP 配置加载失败（CTP_MODE={mode}），子进程退出。{hint}")
        sys.exit(1)

    notify = NotificationManager(
        feishu_webhook=os.getenv("FEISHU_WEBHOOK", ""),
        account=os.getenv("CTP_MODE", "real"),
    )
    notify.set_log_callback(lambda msg: logger.info(f"[Notify] {msg}"))

    event_engine: EventEngine = EventEngine()
    main_engine: MainEngine = MainEngine(event_engine)
    main_engine.add_gateway(CtpGateway)
    cta_engine = RolloverCtaEngine(main_engine, event_engine)
    main_engine.engines[cta_engine.engine_name] = cta_engine
    logger.info(f"主引擎创建成功（{type(cta_engine).__name__}）")

    log_engine = main_engine.get_engine("log")
    event_engine.register(EVENT_CTA_LOG, log_engine.process_log_event)
    logger.info("注册日志事件监听")

    _patch_ctp_push_handlers()
    main_engine.connect(ctp_setting, "CTP")
    logger.info("连接CTP接口")

    try:
        min_contracts = int(os.getenv("CTP_MIN_CONTRACTS", "1000"))
    except ValueError:
        min_contracts = 1000
    logger.info(
        f"等待CTP连接和数据加载（直到合约数 >= {min_contracts}，最多 120 秒）..."
    )
    ready = False
    last_count = 0
    deadline = time_mod.time() + 120
    while time_mod.time() < deadline:
        if _wait_or_stop(1.0, child_conn):
            logger.info("启动阶段收到停止（等待 CTP 时），退出")
            try:
                main_engine.close()
            except Exception as exc:
                logger.error(f"启动阶段关闭主引擎失败：{exc}")
            notify.close()
            sys.exit(0)
        try:
            contracts = main_engine.get_all_contracts()
        except Exception:
            contracts = []
        last_count = len(contracts)
        # 关键：合约查询完成前，vnpy_ctp 会把所有委托/成交回报缓存起来不处理
        # （onRtnOrder / onRtnTrade 开头都有 contract_inited 判断），
        # 这时下单就会“没有回报”。必须等 contract_inited 变 True。
        contract_inited = False
        try:
            gateway = main_engine.get_gateway("CTP")
            td_api = getattr(gateway, "td_api", None)
            contract_inited = bool(getattr(td_api, "contract_inited", False))
        except Exception:
            contract_inited = False
        if contract_inited and last_count >= min_contracts:
            ready = True
            logger.info(f"CTP 合约查询完成（{last_count} 个合约）")
            break
    if not ready and last_count:
        logger.warning(
            f"合约数未达阈值（{last_count}/{min_contracts}），继续启动；"
            f"合约缺失的策略会登记补订阅"
        )
    if not ready:
        # 结算确认慢的时候 simnow 会超过 1 分钟才推合约。这里不再直接往下走
        # 而让引擎的补订阅兜底：订阅失败记进 _pending_subs，合约到了自动补。
        logger.error(
            "等待 CTP 合约超时（120 秒）：策略此刻订阅会失败，"
            "引擎会在合约到达后自动补订阅"
        )

    # 修复 vnpy 空/损坏 JSON 文件导致崩溃的 bug（size==0 或 json 解析失败都重置）
    for filename in ("cta_strategy_setting.json", "cta_strategy_data.json"):
        p = get_file_path(filename)
        if not p.exists():
            continue
        try:
            with open(p, encoding="utf-8") as f:
                json.load(f)
        except Exception:
            p.write_text("{}")
            logger.info(f"已修复损坏的 JSON 文件: {filename}")

    cta_engine.init_engine()
    logger.info("CTA引擎初始化完成（策略已自动加载）")

    cta_engine.init_all_strategies()

    # 用交易所日线校验/补齐上一交易日结算价：后台线程，网络失败不影响开盘
    threading.Thread(
        target=cta_engine.sync_settlements_from_api, daemon=True
    ).start()

    # 保证金率：openctp 合约字典，后台线程；失败沿用 8% 兜底
    threading.Thread(
        target=cta_engine.sync_margin_rates, daemon=True
    ).start()

    if _wait_or_stop(60, child_conn):
        logger.info("启动阶段收到停止（初始化后），退出")
        try:
            cta_engine.stop_all_strategies()
        except Exception as exc:
            logger.error(f"启动阶段停止策略失败：{exc}")
        try:
            cta_engine._mark_stale_orders()
        except Exception as exc:
            logger.error(f"启动阶段标记挂单失败：{exc}")
        try:
            cta_engine.reset_daily_pl()
        except Exception as exc:
            logger.error(f"启动阶段归零盈亏失败：{exc}")
        try:
            main_engine.close()
        except Exception as exc:
            logger.error(f"启动阶段关闭主引擎失败：{exc}")
        notify.close()
        sys.exit(0)
    logger.info("CTA策略全部初始化")

    cta_engine.send_rollover_init_summary()
    cta_engine.start_all_strategies()
    logger.info("CTA策略全部启动")

    # 换月表守护线程**不在这里**：子进程 15:01 收盘就退出，17:30 的更新必须由
    # 常驻的父进程负责（见 run_parent 里的 start）。

    if _wait_or_stop(60, child_conn):
        logger.info("启动阶段收到停止（启动后），退出")
        try:
            cta_engine.send_daily_pl_summary()
        except Exception as exc:
            logger.error(f"启动阶段发送盈亏汇总失败：{exc}")
        try:
            cta_engine.stop_all_strategies()
        except Exception as exc:
            logger.error(f"启动阶段停止策略失败：{exc}")
        try:
            cta_engine._mark_stale_orders()
        except Exception as exc:
            logger.error(f"启动阶段标记挂单失败：{exc}")
        try:
            cta_engine.reset_daily_pl()
        except Exception as exc:
            logger.error(f"启动阶段归零盈亏失败：{exc}")
        try:
            main_engine.close()
        except Exception as exc:
            logger.error(f"启动阶段关闭主引擎失败：{exc}")
        notify.close()
        sys.exit(0)
    notify.send_startup_notification()

    try:
        # 启动后发一次账户报告（含系统状态）
        sleep(5)
        notify.send_account_report(
            main_engine, order_stats=cta_engine.get_daily_order_stats(),
            engine=cta_engine,
        )

        last_report_time = time_mod.time()
        REPORT_INTERVAL = 420  # 7分钟

        while True:
            sleep(1)

            # 检查父进程停止指令（正常退出：撤挂单 + 写持仓）
            if child_conn is not None and child_conn.poll():
                msg = child_conn.recv()
                if msg == "stop":
                    logger.info("收到父进程停止指令，正常退出")
                    break

            trading = check_trading_period()
            if not trading:
                logger.info("非交易时段，关闭子进程")
                break

            # 事件线程看门狗：CTP 账户事件每 ~4 秒刷新 last_activity_time。
            # vnpy 的 EventEngine._run 只 catch Empty，任何 handler 抛异常都会让
            # 事件线程静默退出；这里 300 秒不动就应急停策略（会撤单）并退出，
            # 由父进程重新拉起。
            if time_mod.time() - cta_engine.last_activity_time > 300:
                logger.error("300 秒无任何 CTP 事件（事件线程可能已停止），应急退出")
                notify.send_text("🚨 事件线程疑似停止，子进程应急退出等待重启")
                try:
                    cta_engine.send_daily_pl_summary()
                except Exception as exc:
                    logger.error(f"应急发送当日盈亏汇总失败：{exc}")
                try:
                    cta_engine.send_position_reconciliation()
                except Exception as exc:
                    logger.error(f"应急收盘持仓对账失败：{exc}")
                try:
                    cta_engine.write_ctp_history()
                except Exception as exc:
                    logger.error(f"应急写 CTP 历史快照失败：{exc}")
                try:
                    cta_engine.stop_all_strategies()
                except Exception as exc:
                    logger.error(f"应急停止策略失败：{exc}")
                try:
                    cta_engine._mark_stale_orders()
                except Exception as exc:
                    logger.error(f"应急标记挂单失败：{exc}")
                try:
                    cta_engine.reset_daily_pl()
                except Exception as exc:
                    logger.error(f"应急归零盈亏失败：{exc}")
                try:
                    if cta_engine.monitor:
                        cta_engine.monitor.close()
                except Exception as exc:
                    logger.error(f"应急关闭监控写库失败：{exc}")
                notify.close(3)
                os._exit(2)

            if time_mod.time() - last_report_time >= REPORT_INTERVAL:
                notify.send_account_report(
                    main_engine, order_stats=cta_engine.get_daily_order_stats(),
                    engine=cta_engine,
                )
                last_report_time = time_mod.time()

    except KeyboardInterrupt:
        logger.info("收到中断信号")

    # ── 退出收尾：每一步都必须独立兜底 ──────────────────────────────
    # 这里的顺序就是"最后能做的事"的优先级：先留痕（盈亏/对账/历史），
    # 再落库归零，然后**撤挂单**、标记挂单失效，最后关引擎。
    # 任何一步抛异常都不能跳过后面的步骤 —— 否则进程死了、挂单还在柜台上。
    _safe("发送当日盈亏汇总", cta_engine.send_daily_pl_summary)

    # 日盘收盘后对账：CTP 实际持仓 vs 策略账本；夜盘/盘中退出由方法内部时间门控跳过
    _safe("收盘持仓对账", cta_engine.send_position_reconciliation)

    # 退出前强制留一条 CTP 账户/持仓历史（不依赖 15 分钟节流）
    _safe("写 CTP 历史快照", cta_engine.write_ctp_history)

    # 每次退出都落库并归零累计盈亏：同一交易日的多段（夜盘 23:05 + 次日日盘
    # 15:01）会累加到 daily_pnl 的同一行，不会拆成两行；盘中手动停止也会写当天
    # 那一行并归零，不会串到下一个交易日。
    _safe("落库并归零累计盈亏", cta_engine.reset_daily_pl)

    _safe("停止所有策略（撤挂单）", cta_engine.stop_all_strategies)

    # 进程即将退出：本账户所有非终态委托都不可能再由本进程管理。
    # 先给撤单回报 1 秒落库，再把 SUBMITTING/NOTTRADED/PARTTRADED 统一标记为已撤销
    # （只改本账户，避免实盘/模拟盘互相覆盖）。
    logger.info("标记未成交挂单失效...")
    sleep(1)                       # 给撤单回报 1 秒落库
    _safe("标记挂单失效", cta_engine._mark_stale_orders)

    # 通知已改为异步队列：退出前先把引擎那条（日报/成交）和子进程这条都发完
    _safe("关闭引擎通知队列", cta_engine.notify.close)
    _safe("发送关机通知", notify.send_shutdown_notification)
    _safe("关闭子进程通知队列", notify.close)

    logger.info("关闭主引擎...")
    _safe("关闭主引擎", main_engine.close)
    logger.info("子进程正常退出")
    sys.exit(0)


def _manual_stop_path() -> Path:
    return get_file_path(".manual_stop")


def _read_manual_stop() -> bool:
    """父进程重启后是否仍保持"手动停止"。"""
    return _manual_stop_path().exists()


def _write_manual_stop(value: bool) -> None:
    try:
        path = _manual_stop_path()
        if value:
            path.write_text(datetime.now().isoformat(), encoding="utf-8")
        elif path.exists():
            path.unlink()
    except Exception as exc:
        print(f"⚠️ 写手动停止标记失败：{exc}", flush=True)


def run_parent() -> None:
    """父进程：按交易时段启停子进程，崩溃自动重启"""
    # Linux 默认 fork：子进程会继承父进程的线程（飞书控制/换月守护）和 loguru 文件句柄，
    # 两个进程写同一个 vt_*.log 会串行化甚至混杂。Windows 本来就是 spawn，这里显式对齐，
    # 保证"开发机怎么跑，服务器就怎么跑"。（run_child 在模块级、有 __main__ 守卫，spawn 可用）
    if sys.platform != "win32":
        try:
            multiprocessing.set_start_method("spawn", force=True)
        except RuntimeError:
            pass    # 已经被设置过（例如被别的入口先设了），不覆盖
    print("=" * 60)
    print("启动CTA策略守护父进程")
    print("策略配置将由CTA引擎自动加载")
    print("=" * 60, flush=True)

    # 账户隔离：配置/策略都按 cwd 下的 .vntrader 读；不在账户目录时给出提示
    if not (Path.cwd() / ".vntrader").is_dir():
        print(
            "⚠️ 当前目录没有 .vntrader：配置会回退到仓库/家目录，"
            "建议 cd 到账户目录再启动",
            flush=True,
        )
    if Path.cwd().resolve() == Path(__file__).resolve().parent:
        print(
            "⚠️ 当前在仓库根目录运行：会读仓库级 .vntrader；"
            "请 cd 到账户目录再启动",
            flush=True,
        )

    # 账户目录有 .vntrader 但 secrets 缺失时，通知/控制会静默不可用，明确提示
    if find_secrets() is None:
        print("⚠️ 未找到 .vntrader/secrets.yaml：通知/飞书控制不可用", flush=True)

    # 启动时确认 CTP 凭证存在（simnow 读 secrets.yaml，实盘读环境变量）
    mode = os.getenv("CTP_MODE", "real")
    if mode == "simnow":
        secrets = _load_secrets()
        username = secrets.get("simnow_user", "")
        password = secrets.get("simnow_password", "")
        if not username or not password:
            print("❌ 请在 .vntrader/secrets.yaml 填写 simnow_user / simnow_password")
            sys.exit(1)
        print(f"CTP 凭证已就绪 (simnow 用户名: {username})", flush=True)
    else:
        ctp_user = os.getenv("CTP_USER", "")
        ctp_pass = os.getenv("CTP_PASSWORD", "")
        if not ctp_user or not ctp_pass:
            print("❌ 请设置环境变量 CTP_USER 和 CTP_PASSWORD")
            print("   export CTP_USER=your_account")
            print("   export CTP_PASSWORD=your_password", flush=True)
            sys.exit(1)
        print(f"CTP 凭证已就绪 (用户名: {ctp_user})", flush=True)

    # 更新交易时段数据
    print("\n📅 正在更新交易时段数据...")
    run_and_save()
    print("=" * 60)

    # ── 飞书控制（父进程常驻；每个账户一个飞书应用/机器人，各监听自己的端口）──
    # 端口：secrets 里的 feishu_port > 按账户默认（实盘 3000 / 模拟盘 3001）
    ctrl_queue = queue.Queue()
    feishu = load_feishu_control()
    account_label = "模拟盘" if mode == "simnow" else "实盘"
    if feishu.get("app_id"):
        if not feishu.get("verification_token"):
            print(
                "⚠️ 未配置 feishu_verification_token，出于安全不启动飞书控制"
                "（通知不受影响）",
                flush=True,
            )
        else:
            ctrl_port = feishu.get("port") or (3001 if mode == "simnow" else 3000)
            app = build_control_app(
                ctrl_queue,
                feishu["app_id"],
                feishu["app_secret"],
                feishu["encrypt_key"],
                feishu["verification_token"],
                feishu["bot_open_id"],
                account="simnow" if mode == "simnow" else "real",
            )
            threading.Thread(
                target=start_control,
                args=(app, feishu["host"], ctrl_port),
                daemon=True,
            ).start()
            print(
                f"飞书控制已启动（{account_label}）"
                f"app_id={feishu['app_id'][:12]}… "
                f"监听 {feishu['host']}:{ctrl_port}",
                flush=True,
            )
            if feishu.get("public_url"):
                print(
                    f"飞书后台「请求地址」填: {feishu['public_url']}/webhook/feishu",
                    flush=True,
                )

    # ── 换月表守护：必须由常驻的父进程负责 ──
    # 子进程 15:01 收盘就退出，17:30 时线程已经不存在；父进程跨日盘/夜盘常驻。
    # 通知用父进程自己的 NotificationManager（子进程那个在收盘时就 close 了）。
    notify = NotificationManager(feishu_webhook=os.getenv("FEISHU_WEBHOOK", ""))
    threading.Thread(
        target=_rollover_watchdog, args=(notify,), daemon=True,
        name="rollover-watchdog",
    ).start()
    print("🕒 换月表守护已启动（每交易日 17:30 更新 data/rollover.json）", flush=True)

    child_process = None
    parent_conn = None
    restart_count = 0
    max_restart = 5
    # 手动停止落盘：父进程被 systemd 重启后仍保持"已停止"，需 @机器人 重启恢复
    manual_stop = _read_manual_stop()
    if manual_stop:
        print(
            "⏸ 检测到『手动停止』标记：本终端不会自动启动子进程；"
            "@机器人 发『重启』恢复",
            flush=True,
        )
    child_start_time = 0.0  # 子进程启动时间戳（稳定运行过则重置崩溃计数）

    def apply_command(action: str) -> str:
        """执行本账户的 stop / restart，返回给飞书的回复文案。"""
        nonlocal child_process, parent_conn, manual_stop, child_start_time
        if action == "stop":
            manual_stop = True
            _write_manual_stop(True)
            if child_process is not None and child_process.is_alive():
                print(
                    "🛑 飞书指令：停止子进程（正常退出，撤挂单+写持仓）",
                    flush=True,
                )
                if parent_conn is not None:
                    parent_conn.send("stop")
                child_process.join(timeout=120)
                if child_process.is_alive():
                    print("⚠️ 子进程未在120秒内退出，强制终止", flush=True)
                    child_process.terminate()
                    child_process.join(timeout=5)
                    if child_process.is_alive():
                        child_process.kill()
                child_process = None
                return "停止已完成（后续时段不再自动启动，发「重启」恢复）"
            return "当前无运行中的子进程，已置停止状态（发「重启」恢复）"

        manual_stop = False
        _write_manual_stop(False)
        if child_process is not None and child_process.is_alive():
            print("🔄 飞书指令：重启子进程（正常退出旧子进程）", flush=True)
            if parent_conn is not None:
                parent_conn.send("stop")
            child_process.join(timeout=120)
            if child_process.is_alive():
                child_process.terminate()
                child_process.join(timeout=5)
                if child_process.is_alive():
                    child_process.kill()
            child_process = None
        if check_trading_period():
            parent_conn, child_conn = multiprocessing.Pipe()
            child_process = multiprocessing.Process(
                target=run_child, args=(child_conn,)
            )
            child_process.start()
            child_start_time = time_mod.time()
            return f"重启已完成 (PID {child_process.pid})"
        return "重启已完成（非交易时段，子进程未启动）"

    # 休市通知的状态：当天已发过的日期、上次检查的分钟
    holiday_sent_day = ""
    last_holiday_check = ""

    while True:
        try:
            trading = check_trading_period()

            # ── 节假日前推一条"接下来休市"（每分钟最多检查一次）──
            stamp = datetime.now().strftime("%Y%m%d%H%M")
            if stamp != last_holiday_check:
                last_holiday_check = stamp
                holiday_sent_day = _notify_holiday_once(notify, holiday_sent_day)

            # ── 处理飞书控制指令（do=执行 / say=只回复提示）──
            if feishu.get("app_id"):
                try:
                    cmd = ctrl_queue.get_nowait()
                except queue.Empty:
                    cmd = None
                if cmd is not None:
                    kind, payload, msg_id = cmd
                    reply = payload if kind == "say" else apply_command(payload)
                    reply_text(
                        feishu.get("app_id"),
                        feishu.get("app_secret"),
                        msg_id,
                        reply,
                    )

            if trading and child_process is None and not manual_stop:
                print(f"\n📅 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
                print("🔄 交易时段开始，启动子进程...")
                parent_conn, child_conn = multiprocessing.Pipe()
                child_process = multiprocessing.Process(
                    target=run_child, args=(child_conn,)
                )
                child_process.start()
                print(f"✅ 子进程启动成功 (PID: {child_process.pid})")
                child_start_time = time_mod.time()

            if not trading and child_process is not None:
                if not child_process.is_alive():
                    child_process = None
                    print("✅ 子进程已关闭")
                else:
                    print("⏹ 非交易时段，等待子进程自动关闭...")
                    # 启动阶段也能被 stop 打断，避免只等 30 秒就强杀
                    if parent_conn is not None:
                        try:
                            parent_conn.send("stop")
                        except Exception as exc:
                            print(f"⚠️ 发送停止指令失败：{exc}", flush=True)
                    sleep(30)
                    if child_process and child_process.is_alive():
                        print("⚠️ 子进程未自动退出，强制终止...")
                        child_process.terminate()
                        child_process.join(timeout=5)
                        if child_process.is_alive():
                            # terminate 无效（卡在 CTP 回调/磁盘 IO）→ kill，
                            # 绝不能让卡死的子进程变成孤儿：下个时段会再起一个，
                            # 两个进程会同时连 CTP、同时写同一个 monitor.db。
                            print("⚠️ terminate 无效，强制 kill...", flush=True)
                            child_process.kill()
                            child_process.join(timeout=5)
                    if child_process and child_process.is_alive():
                        # 仍然没死：保留句柄，下一轮继续处理，不能再起第二个进程
                        print(
                            "❌ 子进程仍未退出，保留句柄等待下一轮重试", flush=True
                        )
                    else:
                        child_process = None

            if child_process is not None and not child_process.is_alive():
                print("⚠️ 子进程意外退出")
                child_process = None

                if manual_stop:
                    pass  # 手动停止，不自动重启
                elif trading:
                    # 稳定运行过一段时间才重置崩溃计数，否则连续崩溃累加触发熔断
                    if time_mod.time() - child_start_time > 180:
                        restart_count = 0
                    restart_count += 1
                    if restart_count < max_restart:
                        print(f"🔄 尝试重启子进程 ({restart_count}/{max_restart})...")
                        sleep(3)
                    else:
                        print(f"❌ 重启次数过多 ({max_restart})，暂停重启")
                        sleep(60)
                        restart_count = 0

            sleep(1)

        except KeyboardInterrupt:
            print("\n⚠️ 收到中断信号，正在退出...")
            break
        except Exception as e:
            print(f"❌ 父进程异常: {e}")
            sleep(5)

    if child_process is not None and child_process.is_alive():
        print("🔄 正在终止子进程...")
        child_process.terminate()
        child_process.join(timeout=30)
        if child_process.is_alive():
            child_process.kill()
        print("✅ 子进程已终止")

    try:
        notify.close()
    except Exception:
        pass

    print("=" * 60)
    print("✅ 程序正常退出")
    print("=" * 60)


if __name__ == "__main__":
    run_parent()
