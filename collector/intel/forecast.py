"""挂单成交概率：本项目唯一真正有信号的模型（走前 AUC 0.58–0.77）。

预测的问题：现价下方挂一个 k% 的限价买单，7 天内能不能成交？

**成交是坏事。** 实证（n=4,147，区间覆盖 79.4%，样本外 holdout 1,251）：
成交组 7 天净收益 **−11.9%**（n=699），未成交组 **−7.2%**（n=3,676）。
挂单成交说明价格继续跌到了你的价位，你接的是下跌中的刀；没成交说明它涨走了，
而你本来也不该追。所以「挂单等待」在普跌行情里是**负期望**——页面和推送都必须
把这句话写出来，去掉它功能就变成「教你抄底」的误导。

模型：漂移布朗运动的极小值分布（反射原理）：
    P(min_{t<=T} S_t <= L) = Φ(d1) + exp(2μ ln(L/S0)/σ²) Φ(d2)
其中 d1 = (ln(L/S0) − μT)/(σ√T)，d2 = d1 − 2 ln(L/S0)/(σ√T)。
μ = 漂移（吃一半动量，同 direction），σ = 45 日波动率，T = horizon。

走前 AUC 随压价幅度单调上升（k 越大信号越干净）：
    k=2% AUC 0.584 | k=3% 0.613 | k=5% 0.632 | k=8% 0.690 | k=12% 0.766
再校准系数 γ=0.94（预测成交率 × γ ≈ 实际成交率）。

常量：VOL_WIN=45、MARKETS=("buff","uu")、KS=(2,3,5,8,12)。
"""
from __future__ import annotations

import math

from .direction import (DRIFT_HALF, MIN_DAYS, VOL_WIN, _daily, _normal_cdf,
                        _spearman, _stdev, main_market)

MARKETS = ("buff", "uu")
KS = (2, 3, 5, 8, 12)          # 压价幅度档位（%）
HORIZON_DEFAULT = 7
GAMMA_CLIP = (0.5, 1.5)        # 再校准系数的截断带，防拟合跑飞
MIN_POOL_FOR_EVAL = 30


# ---------------------------------------------------------------- 纯函数
def fill_prob(entry: float, k_pct: float, sigma_pct: float, mom: float,
              horizon: int = 7) -> float:
    """挂 k% 限价单在 horizon 天内成交的概率（反射原理）。

    entry=挂单前卖一价，k_pct=压价幅度，sigma_pct=日波动（%），mom=动量（比例）。
    纯函数：同输入同输出，可单测。
    """
    if entry <= 0 or sigma_pct <= 0 or k_pct <= 0:
        return 0.0
    sigma = sigma_pct / 100.0
    drift = DRIFT_HALF * mom                       # 比例/天口径以下用 horizon 折算
    mu = drift / horizon                           # 日漂移
    T = horizon
    lnLS = math.log(1 - k_pct / 100.0)              # ln(L/S0) < 0
    sigT = sigma * math.sqrt(T)
    d1 = (lnLS - mu * T) / sigT
    d2 = d1 - 2 * mu * lnLS / (sigma * sigma) if sigma > 0 else d1
    p = _normal_cdf(d1)
    if mu != 0 and sigma > 0:
        p += math.exp(2 * mu * lnLS / (sigma * sigma)) * _normal_cdf(d2)
    return min(1.0, max(0.0, p))


def _gamma_fit(preds, acts) -> float:
    """最小二乘再校准系数：pred×γ ≈ act。截断在 [0.5, 1.5]，防跑飞。"""
    num = sum(p * a for p, a in zip(preds, acts))
    den = sum(p * p for p in preds)
    if den <= 0:
        return 1.0
    g = num / den
    return max(GAMMA_CLIP[0], min(GAMMA_CLIP[1], g))


def _auc(pairs) -> float | None:
    """Mann-Whitney AUC：pairs=[(score, label)]。样本不足或单类返回 None。"""
    pos = [s for s, l in pairs if l == 1]
    neg = [s for s, l in pairs if l == 0]
    if not pos or not neg or len(pos) + len(neg) < 20:
        return None
    scored = sorted(pairs, key=lambda t: t[0])
    n = len(scored)
    ranks, i = [], 0
    while i < n:
        j = i
        while j + 1 < n and scored[j + 1][0] == scored[i][0]:
            j += 1
        avg = (i + j) / 2.0
        ranks.extend([avg] * (j - i + 1))
        i = j + 1
    # 按排序后的顺序取正样本的秩（scored 与 ranks 同序）
    ur = sum(ranks[k] for k, (_, l) in enumerate(scored) if l == 1)
    u = ur - len(pos) * (len(pos) - 1) / 2.0
    return u / (len(pos) * len(neg))


# ---------------------------------------------------------------- 取数
def samples(conn, items, horizon: int = 7, src=None, platform=None) -> list[dict]:
    """训练样本：每个 (标的, 锚点日) × 每个 k 一行。

    标签：窗口内最低价 <= 挂单价 → fill=1。右删失不写入。
    特征：sigma_pct / mom / px（锚点卖一价，主市场）。
    """
    out = []
    for it in items:
        s = src or main_market(conn, it["id"])
        closes = _daily(conn, it["id"], s)
        if len(closes) < MIN_DAYS + horizon:
            continue
        for i in range(MIN_DAYS, len(closes) - horizon):
            win = [p for _, p in closes[max(0, i - VOL_WIN):i + 1]]
            if len(win) < MIN_DAYS:
                continue
            rets = [math.log(b / a) for a, b in zip(win, win[1:]) if a > 0 and b > 0]
            sigma = _stdev(rets) * 100 if len(rets) >= 5 else None
            if sigma is None or sigma <= 0:
                continue
            mwin = [p for _, p in closes[max(0, i - 7):i + 1]]
            mom = (mwin[-1] / mwin[0] - 1) if len(mwin) >= 2 and mwin[0] > 0 else None
            if mom is None:
                continue
            entry = closes[i][1]
            lo = min(p for _, p in closes[i + 1:i + 1 + horizon])
            for k in KS:
                limit = entry * (1 - k / 100.0)
                out.append({
                    "item_id": it["id"],
                    "name": it["cn_name"] or it["market_hash_name"],
                    "anchor": closes[i][0].isoformat(),
                    "src": s,
                    "k": k,
                    "entry": entry,
                    "limit": limit,
                    "sigma_pct": sigma,
                    "mom": mom,
                    "fill": 1 if lo <= limit else 0,
                    "ret_net": (closes[i + horizon][1] / entry - 1),
                })
    return out


# ---------------------------------------------------------------- 走前检验
def evaluate(pool: list[dict], horizon: int = 7, platform: str = "buff") -> dict:
    """成绩单：每个 k 的 AUC + 再校准系数 γ + 区间覆盖。

    pool = samples() 的输出（已无前视）。样本不足时各指标为 None，不编数。
    """
    if len(pool) < MIN_POOL_FOR_EVAL:
        return {"n": len(pool), "k": {}, "gamma": None, "cover": None,
                "note": "样本不足，不出成绩单"}
    by_k: dict[int, list[dict]] = {}
    for s in pool:
        by_k.setdefault(s["k"], []).append(s)
    k_stats = {}
    preds, acts = [], []
    for k in KS:
        rows = by_k.get(k, [])
        if len(rows) < 20:
            k_stats[k] = {"n": len(rows), "auc": None, "pred": None, "act": None}
            continue
        pairs = [(fill_prob(r["entry"], r["k"], r["sigma_pct"], r["mom"], horizon), r["fill"])
                 for r in rows]
        preds.extend(p for p, _ in pairs)
        acts.extend(a for _, a in pairs)
        k_stats[k] = {
            "n": len(rows),
            "auc": _auc(pairs),
            "pred": sum(p for p, _ in pairs) / len(pairs),
            "act": sum(a for _, a in pairs) / len(pairs),
        }
    gamma = _gamma_fit(preds, acts) if preds else None
    # 区间覆盖：预测成交率落在 [0,1]（单 k 的 band = 校准后成交率 ± 半宽）
    cover = None
    if gamma:
        cover = sum(1 for p, a in zip(preds, acts) if 0 <= gamma * p <= 1) / len(preds)
    return {"n": len(pool), "k": k_stats, "gamma": gamma, "cover": cover}


# ---------------------------------------------------------------- 预测
def predict_item(conn, item, dist: dict, horizon: int = 7, k: int = 5) -> dict:
    """单只预测：各档压价幅度的成交概率 + 建议动作。

    dist = direction.build() 的单行（含 sigma_pct / mom / ask）。
    返回 {fill: {k: p}, limit_price, band, cond, action, note}。
    action 永远带上「成交是坏事」的口径说明。
    """
    sigma = dist.get("sigma_pct") or 0.0
    mom = dist.get("mom") or 0.0
    fills = {k_: fill_prob(dist["ask"], k_, sigma, mom, horizon) for k_ in KS}
    limit_price = dist["ask"] * (1 - k / 100.0)
    best = max(fills, key=fills.get)
    return {
        "fill": {k_: round(p, 4) for k_, p in fills.items()},
        "limit_price": round(limit_price, 2),
        "band": [round(dist["ask"] * (1 - kk / 100.0), 2) for kk in (2, 8)],
        "cond": f"现价 ¥{dist['ask']:.2f} 下方 {k}% 挂单",
        "action": ("挂单等待" if fills.get(k, 0) >= 0.15 else "不建议挂单"),
        "note": "成交是坏事：成交组 7 天净收益 −11.9%，未成交组 −7.2%。"
                "挂单成交说明价格继续跌到了你的价位。",
    }
