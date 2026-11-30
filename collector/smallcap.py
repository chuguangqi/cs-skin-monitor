"""小资金视角：一笔钱能买什么，买得到的东西翻不翻得过摩擦。

横截面模块回答的是「谁相对便宜」，它按百分比思考。可是资金少的时候，真正
卡住决策的不是百分比，是三件事：

1. **买不起**。¥300 看着 AWP 十分便宜，但那件东西要 ¥1,014——名次再高也与你无关。
   所以池子必须先按预算裁一遍。
2. **回本门槛是「涨幅」不是「摩擦」**。摩擦 6.43 个点是「现在卖掉会亏成本的
   6.43%」，而价格需要涨 **f/(1−f) = 6.87%** 才回到成本。两者差 0.44 个点，
   在 1.5 倍杠杆的短线里足够把「微赚」算成「微亏」。本模块按涨幅口径算。
3. **常规波动够不够翻过去**。摩擦 6.87% 摆在那里，如果这件东西 14 天里一天的
   波动只有 0.4%，那 14 天的常规波动只有 0.4×√14 ≈ 1.5 个点——等到解禁也没有
   行情能覆盖摩擦。这个比值（climb）才是「值不值得占资金」的第一道门。

三条都算完，结论往往不是「哪个更便宜」，而是「这么点钱在这条链路上根本不成立」。
本模块的作用是把这个结论算出来，而不是绕开它。

**没算进去的**：平台提现费（BUFF 1%）、资金时间成本、以及最重要的——14 天里
价格会往哪走。前两项是确定的小额损耗，最后一项没有 84 天真实数据就算不出来。
"""
from __future__ import annotations

import math

HORIZON_DAYS = 14          # 解禁 + 一个观察窗口
TRADE_LOCK_DAYS = 7        # 平台强制冷却，14 天里有一半是它
CLIMB_OK = 1.0             # 常规波动 / 回本涨幅 ≥ 1 才算「翻得过去」


def rise_needed_pct(friction_pct: float | None) -> float | None:
    """摩擦（相对成本的亏损比例）→ 价格需要上涨的百分比。

    现在卖掉到手 = 成本 × (1 − f)，要回到成本，价格得乘 1/(1−f)。
    所以涨幅 = f/(1−f)，不是 f。f = 6.43% 时，涨幅要 6.87%。
    """
    if friction_pct is None or friction_pct >= 100:
        return None
    f = friction_pct / 100.0
    return friction_pct / (1.0 - f)


def sigma_over(vol_daily_pct: float | None, horizon: int = HORIZON_DAYS):
    """日波动率（%）→ horizon 天累计波动的量级（%）。随机游走下按 √t 放大。

    这是「常规波动有多大」的粗估，不是预测：它只说「通常能走这么远」，
    不说「往哪边走」。
    """
    if vol_daily_pct is None or vol_daily_pct <= 0:
        return None
    return vol_daily_pct * math.sqrt(max(1, horizon))


def annotate(rows: list[dict], horizon: int = HORIZON_DAYS) -> list[dict]:
    """给每一行补上「回本要涨多少、常规波动够不够、一注的绝对金额」。原地修改。"""
    for r in rows:
        f = r.get("friction_pct")
        rise = rise_needed_pct(f)
        sig = sigma_over(r.get("vol_14d"), horizon)
        cost = r.get("cost")

        r["rise_needed_pct"] = rise
        r["sigma_h_pct"] = sig
        # climb：14 天常规波动能覆盖回本门槛的倍数。1.0 = 刚好够，2.0 = 宽裕。
        # 拿它当门槛而不是拿摩擦当门槛，是因为摩擦是固定的，波动是标的自己的属性。
        # 保留全精度：四舍五入到三位会把 0.9996 变成 1.0，正好跨过门槛线。
        r["climb"] = (sig / rise) if (sig is not None and rise) else None
        r["need_sigma"] = (rise / sig) if (sig and rise is not None) else None

        r["friction_cny"] = (round(cost * f / 100.0, 2)
                             if (cost is not None and f is not None) else None)
        # 一注在「涨满一个标准差」时的净赚（元）。这是小资金真正的收益尺度：
        # ¥4 的箱子涨 10% 是四毛，扣完摩擦剩负的。
        r["profit_1sigma"] = (
            round(cost * (sig - rise) / 100.0, 2)
            if (cost is not None and sig is not None and rise is not None) else None)
    return rows


def plan(res: dict, budget: float, horizon: int = HORIZON_DAYS) -> dict:
    """把一次横截面结果翻译成「这些钱能干点什么」。

    `res` 必须来自 cross_section.rank(..., budget=budget)，即池子已经裁过。
    """
    rows = annotate(list(res.get("rows") or []), horizon)
    out = {
        "budget": budget, "horizon": horizon, "lock_days": TRADE_LOCK_DAYS,
        "affordable": len(rows),
        "pool_all": res.get("pool_all"),
        "cheapest": res.get("cheapest"),
        "min_cost": None, "max_lots": None, "lots_total": None,
        "feasible": [], "verdict": "",
    }
    if not rows:
        cheap = res.get("cheapest")
        if cheap:
            out["min_cost"] = cheap["cost"]
            out["verdict"] = (
                f"预算 ¥{budget:,.0f} 买不起池子里任何一件：最便宜的 "
                f"{cheap['name']} 要 ¥{cheap['cost']:,.2f}。"
                f"要么加预算，要么把小件加进 watchlist.json。")
        else:
            out["verdict"] = "池子里没有可用报价，预算筛不出东西。"
        return out

    costs = [r["cost"] for r in rows if r.get("cost")]
    out["min_cost"] = min(costs) if costs else None
    out["max_lots"] = max((r.get("lots") or 0) for r in rows) if rows else None
    out["lots_total"] = sum((r.get("lots") or 0) for r in rows)

    out["feasible"] = [r for r in rows
                       if r.get("climb") is not None and r["climb"] >= CLIMB_OK]
    out["rank_by_climb"] = sorted(
        [r for r in rows if r.get("climb") is not None],
        key=lambda r: -r["climb"])

    n = len(rows)
    if out["feasible"]:
        best = out["feasible"][0]
        out["verdict"] = (
            f"买得起的 {n} 个里，{len(out['feasible'])} 个的 {horizon} 天常规波动"
            f"能覆盖回本门槛；最高是 {best['name']}（{best['climb']:.2f} 倍："
            f"要涨 {best['rise_needed_pct']:.2f}%，常规波动 "
            f"{best['sigma_h_pct']:.2f}%）。")
    else:
        top = max(rows, key=lambda r: (r.get("climb") is not None, r.get("climb") or 0))
        out["verdict"] = (
            f"买得起的 {n} 个里，没有一个的 {horizon} 天常规波动能覆盖回本门槛"
            f"（最高 {top['name']}，只有 {top['climb'] or 0:.2f} 倍：要涨 "
            f"{top['rise_needed_pct'] or 0:.2f}%，常规波动 "
            f"{top['sigma_h_pct'] or 0:.2f}%）。这不是挑得不够好——"
            f"是门槛本身高于这批标的的常规波动。")
    return out


def capital_note(budget: float, best: dict | None) -> str:
    """一注能赚多少（元）。小资金最容易忽略的就是这个数比想象中低一个量级。"""
    if not best or best.get("profit_1sigma") is None:
        return ""
    lots = best.get("lots") or 1
    one = best["profit_1sigma"]
    total = round(one * lots, 2)
    stake = f"按 {lots} 注（¥{best['cost']:,.2f} × {lots}）算，"
    # 负值不能写成「净赚 ¥-1.35」：那句话读者会先看到「净赚」两个字。
    if total >= 0:
        head = (f"{stake}涨满一个标准差净赚 ¥{total:,.2f}，"
                f"占用 {TRADE_LOCK_DAYS} 天冷却 + 一个观察窗口")
    else:
        head = (f"{stake}涨满一个标准差仍然净亏 ¥{abs(total):,.2f}"
                f"——常规波动盖不住摩擦，这一注的期望是负的，"
                f"占用 {TRADE_LOCK_DAYS} 天冷却 + 一个观察窗口")
    return (f"{head}。同期余额宝按 1.5% 年化、¥{budget:,.0f} 放 {HORIZON_DAYS} 天约 "
            f"¥{budget * 0.015 * HORIZON_DAYS / 365:,.2f}")
