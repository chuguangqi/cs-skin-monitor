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

    # 1) 急跌：24h 跌幅超阈值。跌幅 ≥ 大跌关注线（BIGMOVE_PCT）时升级为
    #    「大跌提醒」——同一事件只响一次，不与 8% 那条重复打扰。
    if st["chg_24h"] is not None and st["chg_24h"] <= -config.TH_P24H_DROP:
        if st["chg_24h"] <= -config.BIGMOVE_PCT:
            out.append(Signal(
                "big_move_down", "strong",
                f"{name} 24 小时跌 {abs(st['chg_24h']):.1f}%（¥{st['base_24h']:.2f}"
                f" → ¥{st['last']:.2f}），超过 {config.BIGMOVE_PCT:.0f}% 关注线",
                {"chg_24h": round(st["chg_24h"], 2), "price": st["last"],
                 "base_24h": st["base_24h"]},
            ))
        else:
            out.append(Signal(
                "drop_24h", "strong",
                f"{name} 24 小时跌 {abs(st['chg_24h']):.1f}%，现价 ¥{st['last']:.2f}",
                {"chg_24h": round(st["chg_24h"], 2), "price": st["last"]},
            ))

    # 2) 大涨提醒：24h 涨幅超关注线（用户点名需求：科林斯遗产等涨 20% 提醒，
    #    全池生效）。与急跌对称；拉高监测（micro_signals）看小时级速率，
    #    这条看 24h 累计——慢涨 20% 不触发速率阈值时由这条兜底。
    if st["chg_24h"] is not None and st["chg_24h"] >= config.BIGMOVE_PCT:
        out.append(Signal(
            "big_move_up", "strong",
            f"{name} 24 小时涨 {st['chg_24h']:.1f}%（¥{st['base_24h']:.2f}"
            f" → ¥{st['last']:.2f}），超过 {config.BIGMOVE_PCT:.0f}% 关注线",
            {"chg_24h": round(st["chg_24h"], 2), "price": st["last"],
             "base_24h": st["base_24h"]},
        ))

    # 3) 扫货：7 天涨 + 在售量骤降（价格先行、供给收缩）
    if (st["chg_7d"] is not None and st["cnt_chg_24h"] is not None
            and st["chg_7d"] >= config.TH_P7D_UP
            and st["cnt_chg_24h"] <= -config.TH_SELL_CNT_DROP):
        out.append(Signal(
            "squeeze", "strong",
            f"{name} 7 天涨 {st['chg_7d']:.1f}% 且在售量降 {abs(st['cnt_chg_24h']):.0f}%，疑似扫货",
            {"chg_7d": round(st["chg_7d"], 2), "cnt_chg": round(st["cnt_chg_24h"], 1)},
        ))

    # 4) 在售数量异动：24h 在售量骤增/骤降超阈值。数量是价格的先行指标——
    #    骤降常先于涨价（扫货/囤积），骤增常先于砸盘（出货/砸盘）。消息带
    #    当日价格语境，纯数量异动不猜方向，只提示「值得看一眼」。
    if st["cnt_chg_24h"] is not None and abs(st["cnt_chg_24h"]) >= config.TH_SUPPLY_SHOCK:
        chg24 = st["chg_24h"]
        if st["cnt_chg_24h"] < 0:
            if chg24 is not None and chg24 > 0:
                ctx = f"价格 24h {_pct(chg24)}，量先于价收缩，疑似资金进场"
            else:
                ctx = f"价格 24h {_pct(chg24)}，量在价先异动"
            out.append(Signal(
                "supply_shrink", "watch",
                f"{name} 在售量 24h 骤降 {abs(st['cnt_chg_24h']):.0f}%（{ctx}）",
                {"cnt_chg_24h": round(st["cnt_chg_24h"], 1)},
            ))
        else:
            out.append(Signal(
                "supply_surge", "watch",
                f"{name} 在售量 24h 骤增 {st['cnt_chg_24h']:.0f}%，"
                f"价格 24h {_pct(chg24)}，抛压信号",
                {"cnt_chg_24h": round(st["cnt_chg_24h"], 1)},
            ))

    # 5) 偏离均值：z-score 超阈值，提示回归风险
    if abs(st["zscore"]) >= config.TH_ZSCORE:
        direction = "高于" if st["zscore"] > 0 else "低于"
        out.append(Signal(
            "zscore", "watch",
            f"{name} 价格{direction} 30 日均线 {abs(st['zscore']):.1f} 个标准差"
            f"（均线 ¥{st['mean_30d']:.2f}，现价 ¥{st['last']:.2f}）",
            {"zscore": round(st["zscore"], 2)},
        ))

    # 6) 持仓止损
    if pos and pos["buy_price"] and st["last"] <= pos["buy_price"] * (1 + config.TH_POS_STOP / 100):
        pnl = (st["last"] / pos["buy_price"] - 1) * 100
        out.append(Signal(
            "position_stop", "strong",
            f"{name} 持仓浮亏 {pnl:.1f}%（成本 ¥{pos['buy_price']:.2f}，现价 ¥{st['last']:.2f}）",
            {"pnl": round(pnl, 2), "cost": pos["buy_price"]},
        ))

    # 7) 可售提醒：7 天冷却快到期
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

    # 8) 持仓止盈：浮盈 ≥20% 时提醒「考虑卖出」。
    #    与 big_move_up（全池大涨提醒）不同——这条只在你实际持仓上触发，
    #    且带成本价→现价的盈亏数字，是「你的钱该落袋了」的提示。
    #    冷却期内（trade_lock_until 未过）不推——平台规则强制锁仓，推了也卖不了。
    if pos and pos["buy_price"] and st["last"] >= pos["buy_price"] * (1 + config.BIGMOVE_PCT / 100):
        # 冷却期检查
        locked = False
        try:
            lock_until = pos["trade_lock_until"]
            if lock_until:
                locked = datetime.now(timezone.utc) < datetime.fromisoformat(lock_until)
        except (ValueError, KeyError, TypeError):
            pass
        if not locked:
            pnl = (st["last"] / pos["buy_price"] - 1) * 100
            out.append(Signal(
                "position_profit_take", "strong",
                f"{name} 持仓浮盈 {pnl:.1f}%（成本 ¥{pos['buy_price']:.2f}，"
                f"现价 ¥{st['last']:.2f}），超过 {config.BIGMOVE_PCT:.0f}% 止盈线，"
                f"可考虑卖出落袋",
                {"pnl": round(pnl, 2), "cost": pos["buy_price"], "last": st["last"]},
            ))

    # 9) 低点买入：K 线显示底部 + 流动性达标时提醒「可考虑买入」。
    #    底部判定：现价接近 60 日最低（zscore < -1.5）+ 流动性充足（不在极低档）。
    #    这不是「全池推荐」——只对满足条件的标的出信号，避免推荐无人接盘的品种。
    liq_flag = st.get("liquidity_flag", "充足")
    if (st["zscore"] is not None and st["zscore"] < -1.5
            and liq_flag != "极低"
            and st["sell_cnt"] is not None and st["sell_cnt"] >= 50):
        out.append(Signal(
            "low_point_buy", "watch",
            f"{name} 接近 60 日低点（z={st['zscore']:.1f}），在售 {st['sell_cnt']} 件、"
            f"流动性{liq_flag}，可考虑逢低买入",
            {"zscore": round(st["zscore"], 2), "sell_cnt": st["sell_cnt"],
             "liquidity_score": st.get("liquidity_score")},
        ))

    return out


def apply(conn, item, st, pos=None) -> list[Signal]:
    """跑规则 + 冷却去重 + 落库，返回本次真正要推送的信号。"""
    fresh = []
    signals = (evaluate(conn, item, st, pos) + micro_signals(conn, item)
               + cross_signals(conn, item))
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


# ---------------------------------------------------------------- 微观结构
def micro_signals(conn, item) -> list[Signal]:
    """拉高与囤积倾向：小时级信号，与 24h~7d 级的 evaluate 互补。

    数据来自 price_snapshots 的小时级采样（每小时一轮），窗口 3~48h。
    数据不足时 pump/hoard 返回 None，这里就不产信号——缺数据
    不是异常，不报警也不落任何占位记录。
    """
    from . import pump

    pts = []
    for r in store.history(conn, item["id"], config.LABEL_SRC, days=3):
        p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
        if p:
            pts.append((pump._parse(r["ts"]), float(p), r["sell_cnt"], r["buy_cnt"]))
    if len(pts) < 3:
        return []

    name = item["cn_name"] or item["market_hash_name"]
    out: list[Signal] = []

    pm = pump.detect_pump(pts)
    if pm and pm["stage"] == "过热":
        out.append(Signal(
            "pump_overheat", "strong",
            f"{name} 疑似拉高过热：3 小时速 {pm['velocity_3h']:.1f}%/h、"
            f"6 小时累计 {pm['chg_6h']:.1f}%，在售量同期降 "
            f"{abs(pm['sell_chg_6h']):.0f}%（挂单被快速吃掉）。"
            f"过热段追高风险大，等回调或放弃",
            {"stage": pm["stage"], "velocity_3h": round(pm["velocity_3h"], 2),
             "chg_6h": round(pm["chg_6h"], 2), "price": pm["last"]},
        ))
    elif pm and pm["stage"] == "加速":
        out.append(Signal(
            "pump_accel", "watch",
            f"{name} 价格加速上行：3 小时速 {pm['velocity_3h']:.1f}%/h"
            f"（现价 ¥{pm['last']:.2f}）。加速段观望，确认有量能配合再动",
            {"stage": pm["stage"], "velocity_3h": round(pm["velocity_3h"], 2)},
        ))
    elif pm and pm["stage"] == "初起":
        out.append(Signal(
            "pump_early", "notice",
            f"{name} 出现上行初起信号：3 小时速 {pm['velocity_3h']:.1f}%/h"
            f"（现价 ¥{pm['last']:.2f}）",
            {"stage": pm["stage"], "velocity_3h": round(pm["velocity_3h"], 2)},
        ))

    hd = pump.detect_hoard(pts)
    if hd and hd["stage"] == "囤积特征明显":
        out.append(Signal(
            "hoard_strong", "strong",
            f"{name} 囤积特征明显：24h 在售降 {abs(hd['sell_chg_24h']):.0f}%"
            + (f"、求购升 {hd['buy_chg_24h']:.0f}%" if hd["buy_rise"] else "")
            + f"，价格稳在 ¥{hd['last']:.2f}（未跌破地板）。"
            f"有人疑似持续收筹，注意这是倾向推断不是事实认定",
            {"stage": hd["stage"], "sell_chg_24h": round(hd["sell_chg_24h"], 1),
             "buy_chg_24h": round(hd["buy_chg_24h"], 1) if hd["buy_chg_24h"] is not None else None},
        ))
    elif hd and hd["stage"] == "疑似囤积":
        out.append(Signal(
            "hoard_suspect", "watch",
            f"{name} 疑似囤积：24h 在售降 {abs(hd['sell_chg_24h']):.0f}%，"
            f"价格稳（¥{hd['last']:.2f}）。观察是否延续",
            {"stage": hd["stage"], "sell_chg_24h": round(hd["sell_chg_24h"], 1)},
        ))

    # 供需组合前兆（2026-12-03 大数据回测：在售↓>10% + 求购↑>5% → 100% 涨，21/21）
    # 这是全回测中最强的预测因子——在价格还没动之前，供需已经发出信号
    if len(pts) >= 5:
        ref24 = None
        for p in pts:
            if p[0] <= now - timedelta(hours=24):
                ref24 = p
            else:
                break
        if ref24 and ref24[2] and pts[-1][2] and ref24[2] > 0:
            sell_chg = (pts[-1][2] / ref24[2] - 1) * 100
            buy_chg = None
            if ref24[3] and pts[-1][3] and ref24[3] > 0:
                buy_chg = (pts[-1][3] / ref24[3] - 1) * 100
            if sell_chg <= -10 and buy_chg is not None and buy_chg >= 5:
                out.append(Signal(
                    "supply_demand_combo", "strong",
                    f"{name} 供需组合前兆：在售 24h 降 {abs(sell_chg):.0f}%、"
                    f"求购 24h 升 {buy_chg:.0f}%（大数据回测 100% 涨价，21/21 样本）。"
                    f"价格 ¥{pts[-1][1]:.2f}，供需共振是趋势反转前最强信号",
                    {"sell_chg": round(sell_chg, 1), "buy_chg": round(buy_chg, 1),
                     "price": pts[-1][1]},
                ))

    return out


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
