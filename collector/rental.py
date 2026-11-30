"""租赁底仓：持有期间的现金流，把「网传年化 40-60%」拆回真实数字。

三种玩法里最后一块拼图。波段赚的是价差（占资金、有摩擦门槛、赌方向），
租赁赚的是时间——饰品闲着也是闲着，挂到租赁市场按天收租。这一节回答三件事：

1. 真实年化多少？网传的 40-60% 错在哪？
2. 同一件饰品，出租和波段怎么选？
3. 哪些标的适合出租？

**网传 40-60% 的错法（能算出来）**：宣传拿「日租金率 × 365」直接年化，
0.15% × 365 ≈ 55%。这个算式隐含了两个 100%：

- 出租率 100%（一年 365 天每天都租得出去）——真实市场约三到五成，
  热门时段短租多，冷门长租闲置；
- 平台分成 0%——租赁平台对租金抽成约 10%。

真实年化 = 日租金率 × 出租率 × (1 − 分成) × 365。默认参数下约 13%：
比余额宝高一个数量级，但离 55% 也差得远。

**出租和波段争的是同一件饰品**：租出去的东西在求租人账号里，归还前
想卖卖不掉——租赁降低流动性。所以适合出租的是本来就打算长持、横盘的
标的；等信号出场的高波动标的，租出去反而锁住出场时机。

**不进模型的两件事**：押金占用与饰品丢失赔付（平台担保按市价赔，
那是小概率损失项，不是收入项）；租金是现金可提现，不像 Steam 余额
只是购买力——这是它对挂刀的另一个优势。

三个参数都是「会变的事实」，环境变量覆盖（见下方常量定义），改了不用
改代码。默认值是量级参考，不是实测行情。
"""
from __future__ import annotations

import os

HORIZON_DAYS = 14

DAILY_RATE_PCT = float(os.getenv("RENT_DAILY_RATE_PCT", "0.10"))  # 日租金率：日租 = 市价 × 0.10%
OCCUPANCY = float(os.getenv("RENT_OCCUPANCY", "0.40"))            # 出租率：一年里真正租出去的天数占比
PLATFORM_FEE = float(os.getenv("RENT_PLATFORM_FEE", "0.10"))      # 平台对租金的分成


def _check_params(rate_pct: float, occupancy: float, fee: float) -> None:
    """参数合法性集中在一处：非法参数要让每个入口都同样报错，而不是各自静默。"""
    if rate_pct is None or rate_pct < 0:
        raise ValueError(f"日租金率不能为负或缺失：{rate_pct}")
    if not 0 <= occupancy <= 1:
        raise ValueError(f"出租率是 0-1 的占比，超出范围：{occupancy}")
    if fee is None or not 0 <= fee < 1:
        raise ValueError(f"平台分成是 [0, 1) 的占比，超出范围：{fee}")


def naive_annualized_pct(rate_pct: float = DAILY_RATE_PCT) -> float:
    """网传算法：日租金率 × 365。保留它只有一个用途——展示错误来源。"""
    if rate_pct is None or rate_pct < 0:
        raise ValueError(f"日租金率不能为负或缺失：{rate_pct}")
    return rate_pct * 365


def annualized_pct(rate_pct: float = DAILY_RATE_PCT,
                   occupancy: float = OCCUPANCY,
                   fee: float = PLATFORM_FEE) -> float:
    """真实年化（百分点）：日租金率 × 出租率 × (1 − 分成) × 365。

    默认参数 0.10 × 0.40 × 0.90 × 365 ≈ 13.14%。
    """
    _check_params(rate_pct, occupancy, fee)
    return rate_pct * occupancy * (1 - fee) * 365


def daily_rent(price: float | None, rate_pct: float = DAILY_RATE_PCT) -> float | None:
    """单件一天的租金（元）。价格缺失或非正时无法计价，返回 None 而不是 0
    ——「不知道」和「租不出去钱」是两回事。"""
    if price is None or price <= 0:
        return None
    _check_params(rate_pct, OCCUPANCY, PLATFORM_FEE)
    return price * rate_pct / 100.0


def monthly_income(price: float | None, rate_pct: float = DAILY_RATE_PCT,
                   occupancy: float = OCCUPANCY, fee: float = PLATFORM_FEE) -> float | None:
    """单件 30 天实际到手的租金（元）：日租 × 30 × 出租率 × (1 − 分成)。"""
    rent = daily_rent(price, rate_pct)
    if rent is None:
        return None
    _check_params(rate_pct, occupancy, fee)
    return rent * 30 * occupancy * (1 - fee)


def rent_vs_ev(rent_apr_pct: float, ev_bps_day: float | None,
               days: int = HORIZON_DAYS) -> dict:
    """同一把尺子下的对照：出租 days 天的稳定收益 vs 波段 days 天的期望收益。

    两个数含义不同，必须写清，不能只给大小：
    - 出租是无条件现金流（不管涨跌都收租），但锁流动性；
    - 波段期望是**有条件的**：信号对、能过摩擦门槛、且历史样本足够
      （见 ev.MIN_ANCHORS）才成立。

    days <= 0 时比较没有意义，直接抛错——静默返回空 dict 会让调用方
    以为「比过了，结论是没有结论」。
    """
    if days <= 0:
        raise ValueError(f"比较周期必须为正：{days}")
    rent_pct = rent_apr_pct * days / 365.0
    ev_pct = (ev_bps_day * days / 100.0) if ev_bps_day is not None else None
    if ev_pct is None:
        note = "波段期望还没有可用样本（需采集满 6 个锚点），先只有出租这一侧的数"
    elif ev_pct < 0:
        note = (f"波段期望为负（{ev_pct:.2f}%，样本内信号方向未经验证或摩擦吃掉收益）："
                f"出租 {rent_pct:.2f}% 是唯一为正的现金流，但别把「波段更差」"
                f"当成「出租很好」——两个数都可能是噪声")
    elif rent_pct > ev_pct:
        note = (f"出租 {days} 天 {rent_pct:.2f}% 高于波段期望 {ev_pct:.2f}%："
                f"长持期间租金本身就有价值，且不承担方向风险")
    else:
        note = (f"出租 {days} 天 {rent_pct:.2f}% 低于波段门槛期望 {ev_pct:.2f}%："
                f"「为了收租而买」不成立；租金是对本来就打算长持的标的的额外收入")
    return {"rent_pct": round(rent_pct, 4), "ev_pct": ev_pct, "days": days,
            "note": note}


def grade(sigma_h_pct: float | None, rate_pct: float = DAILY_RATE_PCT,
          occupancy: float = OCCUPANCY, fee: float = PLATFORM_FEE,
          horizon: int = HORIZON_DAYS) -> str | None:
    """这个标的适合出租吗？拿「租金收益」和「常规波动」比大小。

    同一个周期里波动是租金的好几倍时，价格涨跌主导持仓盈亏，租金只是零钱，
    而且租出去会锁住出场时机——这种标的的价值在择时，不在出租。
    反过来，横盘标的的租金相对显著，出租是把闲置时间变现。
    波动未知时返回 None（显示「波动未知」），不猜。
    """
    if sigma_h_pct is None:
        return None
    _check_params(rate_pct, occupancy, fee)
    rental_h = annualized_pct(rate_pct, occupancy, fee) * horizon / 365.0
    if rental_h <= 0:
        return None
    if sigma_h_pct > 3 * rental_h:
        return (f"高波动：{horizon} 天常规波动 {sigma_h_pct:.1f}% 是同期租金 "
                f"{rental_h:.2f}% 的 {sigma_h_pct / rental_h:.0f} 倍，涨跌主导盈亏，出租只是零钱")
    if sigma_h_pct < rental_h:
        return (f"横盘：常规波动 {sigma_h_pct:.1f}% 不超过同期租金 {rental_h:.2f}%，"
                f"租金相对显著，适合出租")
    return (f"中性：常规波动 {sigma_h_pct:.1f}% 与同期租金 {rental_h:.2f}% 同量级，"
            f"出租不锁出多少机会，也不显著贡献收益")


def plan(rows: list[dict], horizon: int = HORIZON_DAYS,
         rate_pct: float = DAILY_RATE_PCT, occupancy: float = OCCUPANCY,
         fee: float = PLATFORM_FEE) -> dict:
    """对池内每个标的算出租账。rows 需含 price（或 cost，买入成本口径），
    可选 sigma_h_pct（14 天常规波动，与 smallcap 同口径）。

    年化是参数属性，与池子无关——池空时也照常返回，看板空库时
    照样能显示「这一节算的是什么」。
    """
    apr = annualized_pct(rate_pct, occupancy, fee)
    out = {
        "apr_pct": round(apr, 2),
        "naive_apr_pct": round(naive_annualized_pct(rate_pct), 2),
        "params": {"daily_rate_pct": rate_pct, "occupancy": occupancy,
                   "fee": fee, "horizon": horizon},
        "rows": [], "n": 0,
    }
    for r in rows:
        price = r.get("price")
        if price is None:
            price = r.get("cost")
        rent = daily_rent(price, rate_pct)
        grade_txt = grade(r.get("sigma_h_pct"), rate_pct, occupancy, fee, horizon)
        out["rows"].append({
            "name": r.get("name"), "category": r.get("category"),
            "price": price,
            "daily_rent": (round(rent, 3) if rent is not None else None),
            "monthly_income": (
                round(v, 2) if (v := monthly_income(price, rate_pct,
                                                    occupancy, fee)) is not None else None),
            "grade": grade_txt,
        })
        out["n"] += 1
    return out
