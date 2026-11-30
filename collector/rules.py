"""预警规则。先做可解释的规则型，模型留给第二阶段。"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import config, store


@dataclass
class Signal:
    rule: str
    level: str          # strong / notice / watch
    message: str
    payload: dict = field(default_factory=dict)
    # 推送去重要用：同一标的同一规则 18 小时内只推一次。
    # 不带 item_id 的话，只能按消息文本去重，价格一变就去重失效。
    item_id: int | None = None


def _pct(x):
    return "—" if x is None else f"{x:+.1f}%"


def evaluate(conn, item, st, pos=None) -> list[Signal]:
    """对一个标的跑所有规则。st 为 indicators.compute 的结果。"""
    if not st:
        return []

    name = item["cn_name"] or item["market_hash_name"]
    out: list[Signal] = []

    # 1) 急跌：24h 跌幅超阈值
    if st["chg_24h"] is not None and st["chg_24h"] <= -config.TH_P24H_DROP:
        out.append(Signal(
            "drop_24h", "strong",
            f"{name} 24 小时跌 {abs(st['chg_24h']):.1f}%，现价 ¥{st['last']:.2f}",
            {"chg_24h": round(st["chg_24h"], 2), "price": st["last"]},
        ))

    # 2) 扫货：7 天涨 + 在售量骤降（价格先行、供给收缩）
    if (st["chg_7d"] is not None and st["cnt_chg_24h"] is not None
            and st["chg_7d"] >= config.TH_P7D_UP
            and st["cnt_chg_24h"] <= -config.TH_SELL_CNT_DROP):
        out.append(Signal(
            "squeeze", "strong",
            f"{name} 7 天涨 {st['chg_7d']:.1f}% 且在售量降 {abs(st['cnt_chg_24h']):.0f}%，疑似扫货",
            {"chg_7d": round(st["chg_7d"], 2), "cnt_chg": round(st["cnt_chg_24h"], 1)},
        ))

    # 3) 偏离均值：z-score 超阈值，提示回归风险
    if abs(st["zscore"]) >= config.TH_ZSCORE:
        direction = "高于" if st["zscore"] > 0 else "低于"
        out.append(Signal(
            "zscore", "watch",
            f"{name} 价格{direction} 30 日均线 {abs(st['zscore']):.1f} 个标准差"
            f"（均线 ¥{st['mean_30d']:.2f}，现价 ¥{st['last']:.2f}）",
            {"zscore": round(st["zscore"], 2)},
        ))

    # 4) 持仓止损
    if pos and pos["buy_price"] and st["last"] <= pos["buy_price"] * (1 + config.TH_POS_STOP / 100):
        pnl = (st["last"] / pos["buy_price"] - 1) * 100
        out.append(Signal(
            "position_stop", "strong",
            f"{name} 持仓浮亏 {pnl:.1f}%（成本 ¥{pos['buy_price']:.2f}，现价 ¥{st['last']:.2f}）",
            {"pnl": round(pnl, 2), "cost": pos["buy_price"]},
        ))

    # 5) 可售提醒：7 天冷却快到期
    if pos and pos["trade_lock_until"]:
        try:
            left = (datetime.fromisoformat(pos["trade_lock_until"]) -
                    datetime.now(timezone.utc)).total_seconds() / 86400
        except ValueError:
            left = None
        if left is not None and 0 <= left <= 1:
            out.append(Signal(
                "lock_expiring", "notice",
                f"{name} 交易冷却将在 {left * 24:.0f} 小时内解除，可考虑出手",
                {"days_left": round(left, 2)},
            ))

    return out


def apply(conn, item, st, pos=None) -> list[Signal]:
    """跑规则 + 冷却去重 + 落库，返回本次真正要推送的信号。"""
    fresh = []
    signals = evaluate(conn, item, st, pos) + cross_signals(conn, item)
    for sig in signals:
        sig.item_id = item["id"]
        last_ts = store.last_signal_ts(conn, item["id"], sig.rule)
        if last_ts:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(last_ts)).total_seconds() / 3600
            if age_h < config.COOLDOWN_HOURS:
                continue          # 冷却期内，不重复打扰
        store.save_signal(conn, item["id"], sig.rule, sig.level, sig.message, sig.payload)
        fresh.append(sig)
    return fresh


# ---------------------------------------------------------------- 跨平台
def cross_signals(conn, item) -> list[Signal]:
    """跨平台价差信号。

    只出「一条」信号，把挂刀折扣并进同一条消息里。
    原因：挂刀折扣 = 买入成本 / Steam 卖出余额，而净价差 = 余额/成本 − 1，
    所以折扣 ≤ 0.78 在数学上必然等价于净价差 ≥ 28%，两者描述的是同一次操作。
    分成两条推，同一件事会推两遍，用户第三天就会关通知。

    消息里必须带出两个不可绕过的约束：
    - 7 天交易冷却：任何「今天买今天卖」的价差都不可实现；
    - Steam 余额不可提现：折扣不等于套现收益。
    """
    from . import compare, fees

    q = compare.quotes(conn, item["id"])
    if len(q) < 2:
        return []

    name = item["cn_name"] or item["market_hash_name"]
    cp = compare.cross_platform(q, lock_days=config.LOCK_DAYS)
    if not cp or not cp["realizable"]:
        return []

    msg = (f"{name} 跨平台扣费后仍有 {cp['net_pct']:.1f}% 价差："
           f"{fees.label(cp['buy_src'])} ¥{cp['buy_price']:.2f} 买入 → "
           f"{fees.label(cp['sell_src'])} ¥{cp['sell_price']:.2f} 卖出，"
           f"净 ¥{cp['profit_cny']:+.2f}（名义 {cp['gross_pct']:.1f}%，"
           f"手续费吃掉 {cp['fee_drag']:.1f} 个点）")

    payload = {
        "buy_src": cp["buy_src"], "sell_src": cp["sell_src"],
        "buy_price": cp["buy_price"], "sell_price": cp["sell_price"],
        "net_pct": cp["net_pct"], "gross_pct": cp["gross_pct"],
        "fee_drag": cp["fee_drag"], "profit_cny": cp["profit_cny"],
        "lock_days": cp["lock_days"], "earliest_exit": cp["earliest_exit"],
    }

    # 卖出方是 Steam 时，这条同时就是一次挂刀，把折扣和余额限制一并说清
    if cp["sell_src"] == "steam":
        sw = compare.steam_swap(cp["buy_src"], cp["buy_price"], cp["sell_price"])
        if sw:
            msg += f"；折合 Steam 余额 {sw['discount'] * 100:.1f} 折（¥{sw['balance']:.2f}）"
            payload["swap_discount"] = sw["discount"]
            payload["swap_balance"] = sw["balance"]

    msg += f"；需持有 {cp['lock_days']} 天，最早 {cp['earliest_exit']} 可卖"
    if cp["sell_src"] == "steam":
        msg += "；Steam 余额不可提现，只能在 Steam 内消费"

    return [Signal("arb_spread", "notice", msg, payload)]
