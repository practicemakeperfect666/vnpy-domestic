"""通知文案 —— 引擎侧所有对外消息的唯一出处。

规则：**这些字符串是运维契约**（人靠手机上的文字判断仓位状态），改动要当成
行为变更对待，不要顺手调格式。每条消息只接收它需要的字段，不接收引擎/策略对象。
"""

from __future__ import annotations


# ────────────────────────── 移仓 ──────────────────────────
def migration_flat(name: str, old: str) -> str:
    return f"ℹ️ {name} 在 {old} 上没有 CTP 持仓，按空仓换月处理"


def migration_no_contract(name: str, old: str, new: str) -> str:
    return (f"⚠️ 换月移仓失败：CTP 找不到新合约 {new}\n"
            f"  策略: {name}  旧合约: {old}（保持不变）")


def migration_no_tick(name: str, old: str, new: str) -> str:
    return (f"⚠️ 换月移仓中止：{new} 订阅后 10 秒没有行情\n"
            f"  策略: {name}  旧合约: {old}（保持不变，未下任何单）")


def migration_started(name: str, old: str, side: str, qty: float, new: str) -> str:
    return (f"🔒 换月移仓开始（策略已冻结）\n"
            f"  策略: {name}\n"
            f"  旧: {old}  {side} {qty:g} 手\n"
            f"  新: {new}")


def migration_locked(name: str, old: str, long_vol: float, short_vol: float) -> str:
    return (f"⚠️ 换月移仓跳过：{name} 在 {old} 上多空双向持仓"
            f"（多 {long_vol:g} / 空 {short_vol:g}），请手工处理")


def migration_attribution_mismatch(name: str, old: str, account: float, qty: float) -> str:
    return (f"🚨 {name}：账户在 {old} 上只有 {account:g} 手，"
            f"但本策略账内 {qty:g} 手，归属不一致，**中止移仓**\n"
            f"  请人工核对后重启策略")


def migration_cancel_left(name: str, old: str, left: int) -> str:
    if left < 0:
        return (f"🚨 {name}：无法确认 {old} 的挂单是否撤干净（查询异常）\n"
                f"  已中止移仓（未开新仓、未平旧仓），策略保持冻结\n"
                f"  请人工检查挂单后再重启或手工移仓")
    return (f"🚨 {name}：{old} 撤单后仍有 {left} 笔本策略挂单未清掉\n"
            f"  已中止移仓（未开新仓、未平旧仓），策略保持冻结\n"
            f"  这些单可能继续成交，请人工核对后再重启或手工移仓")


def migration_cancel_done(name: str, old: str) -> str:
    return f"🧹 {name}：已撤销 {old} 上的全部挂单"


def migration_open_partial(name: str, new: str, filled: float, qty: float,
                           price: float, settled: bool) -> str:
    # 不要写死"回滚新仓"：先平后开下收场是补满新腿或停策略，
    # 具体由紧随其后的通知说明。
    text = (f"⚠️ {name}：新合约只成交 {filled:g}/{qty:g} 手（剩余已撤）\n"
            f"  合约: {new}  委托价: {price:.3f}\n"
            f"  已开 {filled:g}/{qty:g} 手，正在处理剩余腿")
    return text + ("" if settled else "\n  ⚠️ 委托未能撤销，请立即检查")


def migration_open_done(name: str, new: str, qty: float, avg: float) -> str:
    return f"🟢 {name}：新合约已开 {qty:g} 手 @ {avg:.3f}（{new}）"


def migration_close_partial(name: str, old: str, offset: str, filled: float,
                            volume: float, price: float, closed: float,
                            qty: float, settled: bool) -> str:
    # 不要写死后续动作：具体收场（把旧仓买回来 / 继续补）由紧随其后的通知说明。
    text = (f"⚠️ {name}：旧合约 {offset} 只成交 {filled:g}/{volume:g} 手（剩余已撤）\n"
            f"  合约: {old}  委托价: {price:.3f}\n"
            f"  已平 {closed:g}/{qty:g} 手，正在处理剩余仓位")
    return text + ("" if settled else "\n  ⚠️ 委托未能撤销，请立即检查")


def migration_close_done(name: str, filled: float, offset: str, price: float) -> str:
    return f"🔵 {name}：旧合约已平 {filled:g} 手（{offset}）@ {price:.3f}"


def migration_close_interrupted(name: str, exc: Exception, closed: float,
                                remaining: float) -> str:
    return (f"⚠️ {name}：平旧仓中断\n  {exc}\n"
            f"  老仓已平 {closed:g} 手，还剩 {remaining:g} 手，继续补平…")


def migration_cancel_failed(name: str, old: str, closed: float, qty: float) -> str:
    return (f"🚨 {name}：{old} 的委托无法撤销，停止补平\n"
            f"  已平 {closed:g}/{qty:g} 手，请人工核对挂单与持仓")


def migration_manual_needed(name: str, old: str, new: str, old_vol: float,
                            new_vol: float, pos: float, remaining: float) -> str:
    return (f"🚨 换月移仓失败，需要人工接管\n"
            f"  策略: {name}（已停止、已冻结）\n"
            f"  旧: {old}  CTP {old_vol:g} 手\n"
            f"  新: {new}  CTP {new_vol:g} 手\n"
            f"  ⚠️ 策略账内 {pos:+g} 手，与实际不一致\n"
            f"  老仓还剩 {remaining:g} 手没平掉，请手工处理后再恢复策略")


def migration_stop_failed(name: str, exc: Exception) -> str:
    return (f"🚨 {name} 停止失败，策略可能仍在运行！\n  {exc}\n"
            f"  请立即手工停止该策略，再核对两边持仓")


def migration_rollback_none(name: str, old: str, new: str, exc: Exception) -> str:
    return (f"⚠️ {name}：换月移仓中止，新合约一单未成交，老仓未动\n"
            f"  {old} → {new}\n  {exc}")


def migration_rollback_no_tick(new: str, volume: float) -> str:
    return f"⚠️ 回滚失败：{new} 没有行情，请手工平掉 {volume:g} 手（策略账外）"


def migration_rollback_partial(name: str, new: str, rolled: float, volume: float,
                               settled: bool) -> str:
    text = (f"🚨 回滚未完成，需人工接管\n"
            f"  策略: {name}\n"
            f"  {new} 已回滚 {rolled:g}/{volume:g} 手，仍剩 {volume - rolled:g} 手"
            f"（策略账外）\n  请立即检查账户持仓")
    return text + ("" if settled else "；委托未能撤销")


def migration_rollback_done(new: str, rolled: float) -> str:
    return f"↩️ 已回滚：{new} 平掉 {rolled:g} 手，老合约保持不动"


def migration_rollback_left(new: str, left: float) -> str:
    return f"🚨 换月回滚仍有 {left:g} 手未平（{new}，策略账外），请手工处理"


def migration_switched(name: str, detail: str) -> str:
    return (f"✅ 换月移仓完成\n  策略: {name}\n{detail}"
            f"  已解冻，策略恢复运行")


def migration_switch_failed(name: str, exc: Exception, new: str,
                            old: str = "") -> str:
    bound = old or "旧合约"
    return (f"🚨 移仓已成交，但切换合约失败\n"
            f"  策略: {name}\n"
            f"  异常: {exc}\n"
            f"  现状: 策略仍绑定 {bound}，而持仓已在 {new}\n"
            f"  请先核对配置里的 vt_symbol，再重启策略")


# ────────────────────────── 日报 / 状态 ──────────────────────────
def daily_pl_summary(lines: list[str], total: float, day: str = "",
                     complete: bool = True) -> str:
    """交易日已实现盈亏汇总。

    `day` 是交易日（夜盘归下一交易日）；`complete=False` 表示日盘尚未收盘，
    此时只汇总截至当前的夜盘/上午段，避免把半天的数字说成“当日”。
    """
    sep = "─" * 30
    title = f"📊 交易日盈亏汇总（{day}）" if day else "📊 当日盈亏汇总"
    if not lines:
        body = "  今日无交易"
    else:
        body = ("\n\n".join(lines)
                + f"\n{sep}\n  合计已实现: {total:+.2f} 元")
    hint = "" if complete else (
        "\n  注：日盘尚未收盘，以上为截至当前累计，"
        "最终以日盘收盘后的汇总为准"
    )
    return f"{title}\n{sep}\n{body}{hint}"


def daily_pl_line(name: str, vt_symbol: str, pl_amount: float, pos: float) -> str:
    return (f"  {name}  {vt_symbol}\n"
            f"    已实现: {pl_amount:+.2f} 元 | 持仓: {pos:+g}")


def position_check_line(symbol: str, ctp_long: float, ctp_short: float,
                        strat_long: float, strat_short: float) -> str:
    """收盘持仓对账的一行：CTP 与策略账本的多/空差异。"""
    return (f"  {symbol}\n"
            f"    多: CTP {ctp_long:g} / 策略 {strat_long:g} "
            f"/ 差 {ctp_long - strat_long:+g}\n"
            f"    空: CTP {ctp_short:g} / 策略 {strat_short:g} "
            f"/ 差 {ctp_short - strat_short:+g}")


def position_internal_line(name: str, vt_symbol: str, pos: float, lots: float) -> str:
    """策略内部 pos 与批次手数不一致。"""
    return f"  {name} {vt_symbol}: pos {pos:+g} / lots {lots:g} 手"


def position_check_summary(day: str, diff_lines: list[str], internal_lines: list[str],
                           checked: int) -> str:
    sep = "─" * 30
    head = f"📊 收盘持仓对账（{day}）"
    if not diff_lines and not internal_lines:
        scope = f"{checked} 个合约" if checked else "无持仓"
        return f"{head}\n{sep}\n  ✅ CTP 与策略账本一致（{scope}）"

    body: list[str] = [head, sep]
    if diff_lines:
        body.append("⚠️ CTP 与策略账本差异（CTP - 策略）：")
        body.extend(diff_lines)
    if internal_lines:
        body.append("⚠️ 策略内部 pos 与批次不一致：")
        body.extend(internal_lines)
    body.append(sep)
    body.append("  请人工核对；对账只告警，不自动修改批次")
    return "\n".join(body)


def position_check_error(day: str, exc: Exception) -> str:
    return (f"🚨 收盘持仓对账失败（{day}）\n"
            f"  {type(exc).__name__}: {exc}")


def rollover_init_summary(results: dict) -> str:
    rolled = [n for n, r in results.items() if r == "rolled"]
    pending = [n for n, r in results.items() if r in ("pending", "blocked")]
    no_change = [n for n, r in results.items() if r == "no_change"]
    failed = [n for n, r in results.items() if r == "failed"]

    lines = []
    if rolled:
        lines.append("🔄 已换月（空仓）：" + "、".join(rolled))
    if pending:
        lines.append("⏳ 待盘中移仓（有持仓）：" + "、".join(pending))
    if no_change:
        lines.append("✅ 无需换月：" + "、".join(no_change))
    if failed:
        lines.append("❌ 检查失败：" + "、".join(failed))
    return ("📋 启动换月检查\n" + "\n".join(lines)) if lines else ""
