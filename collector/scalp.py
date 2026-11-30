"""¥N 本金倒卖一个月：把问题拆成「能算的」和「算不了的」两半。

这个模块存在的理由：问「100 块一个月能赚多少」时，九个答案里有九个是猜的。
但其中一半是可以硬算的——平台费率、7 天冷却决定能周转几次、买卖价差、
以及「想赚到 X 元，每个周期必须涨多少」。剩下的那一半（涨不涨）才是预测问题。

所以本模块只做前一半，并且**零漂移下的期望不需要预测**：
随机游走里价格的期望涨幅是 0，剩下的就是费率，方向确定为负。

三个容易算错的地方，都在这里钉死：

1. **周转次数由冷却决定，不由你的意愿决定。** 买入到账后可再交易要 7 天，
   加上成交落地，30 天最多 4 个来回，按每轮留 1 天成交算是 3 个。
2. **提现费只在最后收一次**，不该按轮次计；而卖出费每轮都收。
3. **买卖价差不是费率，但比费率高一个数量级。** BUFF 卖出费 1.5%，
   而便宜标的的买一/卖一中位价差实测在 10%~50%（见 fixtures）。挂单等成交
   可以不吃价差，代价是排在你前面的卖家数量（实测 11~238 个）。
"""
from __future__ import annotations

from . import fees

DAYS = 30              # 一个自然月
LOCK_DAYS = 7          # 平台强制冷却：买入后 7 天才能再交易
SETTLE_DAYS = 1        # 一轮里等成交/发货的平均占用，经验值，可关


def rule(platform: str) -> tuple[float, float]:
    """平台 → (卖出费率, 提现费率)。两个都要，因为一个按轮收、一个只收一次。"""
    r = fees.rule(platform)
    return float(r.rate), float(r.withdraw_rate)


def cycles_in(days: int = DAYS, lock_days: int = LOCK_DAYS,
              settle_days: int = SETTLE_DAYS) -> int:
    """一个周期里最多能完成几个「买入→卖出」。资金全程锁在里面。"""
    if lock_days <= 0:
        return max(0, days)
    span = lock_days + max(0, settle_days)
    return max(0, days // span)


def round_trip_multiplier(fee_rate: float, cycles: int,
                          withdraw_rate: float = 0.0) -> float:
    """价格原地不动时，本金还剩多少倍。卖出费每轮收，提现费最后收一次。"""
    return (1.0 - fee_rate) ** max(0, cycles) * (1.0 - withdraw_rate)


def break_even_rise_pct(fee_rate: float, cycles: int,
                        withdraw_rate: float = 0.0) -> float:
    """要把本金原样拿回来，价格**全月累计**至少要涨多少（%）。不是每轮的量。

    不是费率之和：每轮卖出后本金变小，下一轮的涨幅要作用在更小的本金上，
    所以是 1/multiplier − 1，不是 n×fee + withdraw。
    """
    m = round_trip_multiplier(fee_rate, cycles, withdraw_rate)
    if m <= 0:
        return float("inf")
    return (1.0 / m - 1.0) * 100.0


def required_cycle_rise_pct(capital: float, target_pct: float, fee_rate: float,
                            cycles: int, withdraw_rate: float = 0.0) -> float | None:
    """想拿到 target_pct（相对本金）的净收益，**每轮**价格平均要涨多少（%）。

    与 break_even_rise_pct 不同量纲：那个是全月累计，这个是单轮。
    两者关系：(1+每轮)^轮数 − 1 = 累计。混用会把结论放大 n 倍。

    解 capital × (1+g)^n × (1−fee)^n × (1−wd) = capital × (1+target)
    """
    if cycles <= 0 or capital <= 0:
        return None
    want = (1.0 + target_pct / 100.0) / round_trip_multiplier(
        fee_rate, cycles, withdraw_rate)
    if want <= 0:
        return None
    return ((want ** (1.0 / cycles)) - 1.0) * 100.0


def spread_pct(ask: float | None, bid: float | None) -> float | None:
    """买一卖一价差（相对卖一）。等于你「立刻按买价砸出去」当场亏掉的比例。

    买一为 0 视为「根本没有买单」，返回 None 而不是 100%：
    没人接盘的标的没有价差可言，把 0 当 100% 会把中位数直接带偏，
    也会让「砸买价出场」算出 ¥0 这种假结果。
    """
    if not ask or ask <= 0 or bid is None or bid <= 0 or bid > ask:
        return None
    return (ask - bid) / ask * 100.0


def ask_over_mid_pct(ask: float | None, bid: float | None) -> float | None:
    """卖一比中间价贵多少（%）。这是「买入即已支付」的那半个价差。

    中间价 = (卖一+买一)/2。你只能按卖一买入，所以成交那一刻就在中间价之上，
    要回到中间价需要涨这么多。价差越宽，这一段越像入场费。
    """
    if not ask or ask <= 0 or bid is None or bid <= 0 or bid > ask:
        return None
    mid = (ask + bid) / 2.0
    if mid <= 0:
        return None
    return (ask / mid - 1.0) * 100.0


def exit_at_bid_multiplier(spread: float, fee_rate: float, cycles: int,
                           withdraw_rate: float = 0.0) -> float:
    """每轮都靠「砸到买一价」出场时的本金倍数。这是下限，不是悲观假设。"""
    per = (1.0 - spread / 100.0) * (1.0 - fee_rate)
    return max(0.0, per) ** max(0, cycles) * (1.0 - withdraw_rate)


def spread_stats(quotes: list[dict], capital: float | None = None) -> dict:
    """从一批报价里算价差分布。只统计「买得起」的那些，否则不叫选择权。"""
    vals, ahead, over = [], [], []
    for q in quotes or []:
        ask = q.get("sell_min")
        if ask is None:
            continue
        if capital is not None and ask > capital:
            continue
        s = spread_pct(ask, q.get("buy_max"))
        if s is None:
            continue
        vals.append(s)
        m = ask_over_mid_pct(ask, q.get("buy_max"))
        if m is not None:
            over.append(m)
        if q.get("sell_cnt") is not None:
            ahead.append(int(q["sell_cnt"]))
    if not vals:
        return {"n": 0, "median": None, "worst": None, "best": None,
                "queue_median": None, "queue_max": None, "over_mid": None}
    vals.sort()
    mid = (vals[len(vals) // 2] if len(vals) % 2
           else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2.0)
    ahead.sort()
    over.sort()
    over_mid = (over[len(over) // 2] if len(over) % 2
                else (over[len(over) // 2 - 1] + over[len(over) // 2]) / 2.0) if over else None
    return {
        "n": len(vals),
        "median": round(mid, 1),
        "worst": round(vals[-1], 1),
        "best": round(vals[0], 1),
        "queue_median": (ahead[len(ahead) // 2] if ahead else None),
        "queue_max": (max(ahead) if ahead else None),
        "over_mid": None if over_mid is None else round(over_mid, 1),
    }


def plan(capital: float, platform: str = "buff", days: int = DAYS,
         targets: tuple[float, ...] = (-5.0, 0.0, 5.0, 10.0, 20.0),
         quotes: list[dict] | None = None) -> dict:
    """把「这笔钱一个月能变成多少」算成一张表。不给涨跌预测。

    本金必须为正：0 算不出「每轮要涨多少」（除零），负数会把结果算成
    「¥-50.00 里赚 10%」这种无意义输出。宁可抛错也不打印。
    """
    if capital is None or float(capital) <= 0:
        raise ValueError(f"本金必须为正数，收到 {capital!r}")
    capital = float(capital)
    fee, wd = rule(platform)
    n_max = cycles_in(days, LOCK_DAYS, settle_days=0)
    n_real = cycles_in(days, LOCK_DAYS, SETTLE_DAYS)

    rows = []
    for t in targets:
        g = required_cycle_rise_pct(capital, t, fee, n_real, wd)
        rows.append({
            "target_pct": t,
            "target_value": round(capital * (1 + t / 100.0), 2),
            "cycle_rise_pct": None if g is None else round(g, 2),
        })

    sp = spread_stats(quotes or [], capital)
    worst = None
    if sp["median"] is not None:
        worst = round(capital * exit_at_bid_multiplier(sp["median"], fee, n_real, wd), 2)

    return {
        "capital": capital,
        "platform": platform,
        "fee_rate": fee,
        "withdraw_rate": wd,
        "days": days,
        "cycles_max": n_max,
        "cycles": n_real,
        "zero_move_value": round(capital * round_trip_multiplier(fee, n_real, wd), 2),
        "zero_move_pct": round((round_trip_multiplier(fee, n_real, wd) - 1) * 100, 2),
        "break_even_rise_pct": round(break_even_rise_pct(fee, n_real, wd), 2),
        "ideal_break_even_rise_pct": round(break_even_rise_pct(fee, n_max, wd), 2),
        "rows": rows,
        "spread": sp,
        "exit_at_bid_value": worst,
    }
