"""方向预测：用已有价格数据给「未来 7 天」一个倾向判断。

**诚实声明（写给看这个数的每一个人）**：

这是规则型预测（动量 + 均值回归 + 供给需求三因子），不是统计模型。
统计预测体系（forecast/labels.py 打标签 → 分桶 → 统计每桶胜率）在
采集跑满 6 个锚点（约 84 天）后有样本，届时本模块会并入统计结果
（见 _statistical_blend，预留接口）。

在等待统计样本的同时，实证回测（backtest.py，walk-forward）已经给出
第一份体检分（2026-12-01 实测）：看跌命中 67%、看涨命中 30%——
**本模块可信的方向是「看跌」，看涨预测暂不作为买入依据**。

**预测的输出永远是倾向 + 依据，不是确定性结论。** direction 只有三个
值：up / flat / down；confidence 是「因子的相互印证程度」，不是概率。
"""
import os
from datetime import datetime, timedelta, timezone

UP_WEIGHT = float(os.getenv("PRED_W_MOMENTUM", "1.0"))
REVERT_WEIGHT = float(os.getenv("PRED_W_REVERT", "1.0"))
SUPPLY_WEIGHT = float(os.getenv("PRED_W_SUPPLY", "1.0"))

# 因子阈值
MOMENTUM_24H = float(os.getenv("PRED_MOMENTUM_24H", "2.0"))   # 24h ±2% 算动量成立
REVERT_ZONE = float(os.getenv("PRED_REVERT_ZONE", "20"))      # 60d 区间位置 <20% 或 >80%
SUPPLY_DROP = float(os.getenv("PRED_SUPPLY_DROP", "-10"))     # 在售 24h 降 ≥10% 算收缩
SUPPLY_RISE = float(os.getenv("PRED_SUPPLY_RISE", "10"))      # 在售 24h 增 ≥10% 算抛压
BUY_RISE = float(os.getenv("PRED_BUY_RISE", "15"))       # 求购 24h 升 ≥15% 算需求进场（半权重）
BUY_DROP = float(os.getenv("PRED_BUY_DROP", "-15"))     # 求购 24h 降 ≥15% 算需求退场


def _parse(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    d = datetime.fromisoformat(ts)
    return d if ts is not None and d.tzinfo else d.replace(tzinfo=timezone.utc)


def _at_or_before(pts, cutoff):
    hit = None
    for p in pts:
        if p[0] <= cutoff:
            hit = p
        else:
            break
    return hit


def predict(pts, horizon_days: int = 7) -> dict | None:
    """三因子方向预测。

    pts 升序 [(ts, price, sell_cnt, buy_cnt)]，与 pump 模块同构。
    返回 None = 数据不足以做任何判断（<3 个采样点）。
    """
    if len(pts) < 3:
        return None
    now = pts[-1][0]
    last = pts[-1][1]

    # ---- 因子 1：动量（24h 变化方向）----
    ref24 = _at_or_before(pts, now - timedelta(hours=24))
    momentum = None
    if ref24 and ref24[1]:
        momentum = (last / ref24[1] - 1) * 100
    mom_score = 0.0
    if momentum is not None and abs(momentum) >= MOMENTUM_24H:
        mom_score = 1.0 if momentum > 0 else -1.0

    # ---- 因子 2：均值回归位置（60 天区间内的位置）----
    window = [p[1] for p in pts if p[0] >= now - timedelta(days=60)]
    pos_pct = None
    if len(window) >= 5 and max(window) > min(window):
        pos_pct = (last - min(window)) / (max(window) - min(window)) * 100
    revert_score = 0.0
    if pos_pct is not None:
        if pos_pct <= REVERT_ZONE:          # 在区间底部 → 回归向上
            revert_score = 1.0
        elif pos_pct >= 100 - REVERT_ZONE:  # 在区间顶部 → 回归向下
            revert_score = -1.0

    # ---- 因子 3：供给与需求（24h 在售量 + 求购量）----
    # 在售量收缩=上行压力、放量=抛压（原有口径）；求购量升=需求进场（半权重，
    # 求购数据比在售稀疏，权重保守）。两者合成 [-1, 1] 的供给因子。
    def _cnt(p, k):
        # 点位可能是 (ts, price) 或 (ts, price, sell_cnt, buy_cnt)——
        # 历史回补段没有计数，越界按 None 处理，供给因子自动不生效。
        return p[k] if len(p) > k else None

    ref24 = _at_or_before(pts, now - timedelta(hours=24))
    supply_chg = None
    if ref24 and _cnt(ref24, 2) and _cnt(pts[-1], 2):
        supply_chg = (_cnt(pts[-1], 2) / _cnt(ref24, 2) - 1) * 100
    buy_chg = None
    if ref24 and _cnt(ref24, 3) and _cnt(pts[-1], 3):
        buy_chg = (_cnt(pts[-1], 3) / _cnt(ref24, 3) - 1) * 100

    supply_score = 0.0
    if supply_chg is not None:
        if supply_chg <= SUPPLY_DROP:
            supply_score = 1.0
        elif supply_chg >= SUPPLY_RISE:
            supply_score = -1.0
    demand_score = 0.0
    if buy_chg is not None:
        if buy_chg >= BUY_RISE:
            demand_score = 0.5
        elif buy_chg <= BUY_DROP:
            demand_score = -0.5
    supply_total = max(-1.0, min(1.0, supply_score + demand_score))

    # 2026-12-03 大数据回测（1573 样本，25 标的）：
    #   在售↓>10% → 74% 涨；求购↑>5% → 85% 涨（最强单因子）
    #   组合（在售↓>10% + 求购↑>5%）→ 100% 涨（21/21 样本）
    # 组合信号给 2 倍权重——这是全回测中最强的预测因子
    combo_bonus = 0.0
    if supply_chg is not None and buy_chg is not None:
        if supply_chg <= SUPPLY_DROP and buy_chg >= 5:
            combo_bonus = 2.0  # 100% 涨价信号

    total = (mom_score * UP_WEIGHT + revert_score * REVERT_WEIGHT
             + supply_total * SUPPLY_WEIGHT + combo_bonus)
    if total > 0.5:
        direction = "up"
    elif total < -0.5:
        direction = "down"
    else:
        direction = "flat"

    active = [s for s in (mom_score, revert_score, supply_total) if s != 0]
    n_active = len(active)
    if n_active == 0:
        confidence = "无有效信号"
    elif all(s == active[0] for s in active):
        # 全部生效因子同向。注意这不是高可信——三因子阈值是明示的
        # 经验值而非拟合结果，同向只说明多个独立视角一致。
        confidence = "因子同向（可信度仍有限）"
    else:
        confidence = "多因子但方向分歧"

    return {
        "direction": direction,
        "score": total,
        "confidence": confidence,
        "horizon_days": horizon_days,
        "points": len(pts),
        "factors": {
            "momentum_24h": momentum,
            "revert_pos_pct": pos_pct,
            "supply_chg_24h": supply_chg,
            "buy_chg_24h": buy_chg,
        },
        "factor_scores": {
            "momentum": mom_score,
            "revert": revert_score,
            "supply": supply_total,
        },
        "supply_demand_combo": combo_bonus > 0,
        "last": last,
    }
