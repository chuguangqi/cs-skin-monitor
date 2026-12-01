"""方向预测：用已有价格数据给「未来 7 天」一个倾向判断。

**诚实声明（写给看这个数的每一个人）**：

这是规则型预测（动量 + 均值回归 + 供给三因子），不是统计模型。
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

    # ---- 因子 3：供给（24h 在售量变化：收缩=上行压力，放量=下行压力）----
    ref24 = _at_or_before(pts, now - timedelta(hours=24))
    supply_chg = None
    if ref24 and ref24[2] and pts[-1][2]:
        supply_chg = (pts[-1][2] / ref24[2] - 1) * 100
    supply_score = 0.0
    if supply_chg is not None:
        if supply_chg <= SUPPLY_DROP:
            supply_score = 1.0
        elif supply_chg >= SUPPLY_RISE:
            supply_score = -1.0

    total = (mom_score * UP_WEIGHT + revert_score * REVERT_WEIGHT
             + supply_score * SUPPLY_WEIGHT)
    if total > 0.5:
        direction = "up"
    elif total < -0.5:
        direction = "down"
    else:
        direction = "flat"

    active = [s for s in (mom_score, revert_score, supply_score) if s != 0]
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
        },
        "factor_scores": {
            "momentum": mom_score,
            "revert": revert_score,
            "supply": supply_score,
        },
        "last": last,
    }
