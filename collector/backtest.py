"""预测实证回测（walk-forward）：用历史数据检验「涨跌预测」到底准不准。

为什么需要它：predict.py 的三因子是明示权重的规则型预测，不是拟合模型。
「它准不准」不能用嘴说，只能拿历史数据回测：把每个时点当作「当下」，
只用当时可见的数据出预测，再看之后 horizon 天的真实涨跌。

口径与诚实声明：
- 预测复用 predict.predict 的同一套因子（动量 24h / 60 日位置 / 供给），
  两个模块不会各说各话。历史回补数据没有挂单量（sell_cnt），供给因子
  在回测段自动不生效——这会如实记进「活跃因子数」，不假装三因子全开。
- 回补日线粒度约 6 天/点，「24h 动量」实际用的是「上一个采样点」，
  在稀疏段是近似而非严格 24h——回测报告里写明这一条。
- 时点要求：t 之前 ≥10 个采样点、60 天窗口内 ≥5 个点（位置分位才有意义）。
- 未来无数据的时点跳过（不评估），不拿未来数据倒推。
- 命中率是「方向对了多少」，不含手续费与滑点；它是模块可信度的
  体检指标，不是交易收益承诺。
"""
from __future__ import annotations

from datetime import timedelta

from .forecast.predict import predict

MIN_PRIOR = 10          # t 之前至少 10 个采样点
MIN_IN_WINDOW = 5       # 60 天窗口内至少 5 个点（位置分位下限）
HORIZON_DAYS = 7        # 默认预测视野


def _at_or_after(pts, cutoff):
    """第一个时间戳 >= cutoff 的点；没有则 None。"""
    for p in pts:
        if p[0] >= cutoff:
            return p
    return None


def _eval_point(pts, i, horizon_days: int) -> dict | None:
    """对第 i 个时点做一次「当时可见 → 预测 → 看未来」的完整评估。

    pts 元素兼容两种形态：(ts, price) 与 (ts, price, sell_cnt, buy_cnt)——
    后者让供给因子在回测里用真实计数（小时级采样段有挂单量）。
    返回 None = 该时点不满足评估条件（历史不足/未来无数据），跳过。
    """
    t, price_t = pts[i][0], pts[i][1]
    prior = pts[:i]
    if len(prior) < MIN_PRIOR:
        return None
    in60 = [p for p in prior if p[0] >= t - timedelta(days=60)]
    if len(in60) < MIN_IN_WINDOW:
        return None

    pred = predict(list(prior) + [pts[i]], horizon_days=horizon_days)
    if pred is None:
        return None

    fut = _at_or_after(pts, t + timedelta(days=horizon_days))
    if fut is None:
        return None  # 未来还没发生，无法评估

    actual = ("up" if fut[1] > price_t
             else "down" if fut[1] < price_t else "flat")
    return {
        "t": t, "pred": pred["direction"], "actual": actual,
        "ret_pct": (fut[1] / price_t - 1) * 100 if price_t > 0 else None,
        "n_active": sum(1 for s in pred["factor_scores"].values() if s != 0),
    }


def evaluate(pts, horizon_days: int = HORIZON_DAYS) -> dict:
    """单标的 walk-forward 回测。pts 升序 [(ts, price)] 或
    [(ts, price, sell_cnt, buy_cnt)]（带计数时供给因子用真实数据）。

    返回统计 dict：n（可评估预测数）、方向命中、平均真实收益、
    flat 预测占比。样本不足时 n=0 且 note 说明原因。
    """
    evals = [e for e in (_eval_point(pts, i, horizon_days)
                         for i in range(len(pts)))
             if e is not None]
    n = len(evals)
    if n == 0:
        return {"n": 0, "note": "历史不足，无可评估预测点"}
    up_pred = [e for e in evals if e["pred"] == "up"]
    down_pred = [e for e in evals if e["pred"] == "down"]
    flat_pred = [e for e in evals if e["pred"] == "flat"]
    hit_up = sum(1 for e in up_pred if e["actual"] == "up")
    hit_down = sum(1 for e in down_pred if e["actual"] == "down")
    rets = [e["ret_pct"] for e in evals if e["ret_pct"] is not None]
    return {
        "n": n,
        "n_up": len(up_pred), "hit_up": hit_up,
        "hit_up_pct": round(hit_up / len(up_pred) * 100) if up_pred else None,
        "n_down": len(down_pred), "hit_down": hit_down,
        "hit_down_pct": round(hit_down / len(down_pred) * 100) if down_pred else None,
        "n_flat": len(flat_pred),
        "flat_pct": round(len(flat_pred) / n * 100),
        "avg_ret_pct": round(sum(rets) / len(rets), 2) if rets else None,
        "avg_active_factors": round(
            sum(e["n_active"] for e in evals) / n, 1),
    }


def aggregate(rows: list[dict]) -> dict:
    """把多标的统计合成池级总体（n 加权，无标的被单独放大）。"""
    n = sum(r["n"] for r in rows)
    if n == 0:
        return {"n": 0, "note": "全部标的样本不足"}
    up_n = sum(r["n_up"] for r in rows)
    hit_up = sum(r["hit_up"] for r in rows)
    down_n = sum(r["n_down"] for r in rows)
    hit_down = sum(r["hit_down"] for r in rows)
    rets = [r["avg_ret_pct"] for r in rows if r["avg_ret_pct"] is not None]
    flat_n = sum(r["n_flat"] for r in rows)
    return {
        "n": n,
        "n_up": up_n, "hit_up": hit_up,
        "hit_up_pct": round(hit_up / up_n * 100) if up_n else None,
        "n_down": down_n, "hit_down": hit_down,
        "hit_down_pct": round(hit_down / down_n * 100) if down_n else None,
        "n_flat": flat_n,
        "flat_pct": round(flat_n / n * 100),
        "avg_ret_pct": round(sum(r["avg_ret_pct"] * r["n"]
                                 for r in rows if r["avg_ret_pct"] is not None)
                             / n, 2),
        "avg_active_factors": round(
            sum(r["avg_active_factors"] * r["n"]
                for r in rows if r.get("avg_active_factors") is not None) / n, 1),
    }


# ---------------------------------------------------------------- K 线判定回测
# buy_verdict 的「可买入 / 不建议买入」准不准，和方向预测一样只能回测检验。
# 同一套 walk-forward 机器：时点只用当时可见的 K 线特征出判定，看之后 7 天真实涨跌。
# 判定词 → 倾向 lean：偏多/可买入→up，偏空/不建议→down，观望→flat（不算命中分母）。

VERDICT_LEAN = {"可买入": "up", "偏多·观望": "up",
                "偏空·观望": "down", "不建议买入": "down",
                "观望": "flat", "样本不足": None}


def evaluate_verdict(pts, horizon_days: int = HORIZON_DAYS) -> dict:
    """单标的 K 线买入判定回测。pts 升序 4 元组（与 to_candles 同构）。

    每个可评估时点用当时可见的采样出判定词，记录之后 7 天的真实涨跌；
    按判定词分桶统计命中（lean 与实际方向一致）与平均收益。
    """
    from .kline import buy_verdict

    buckets: dict[str, dict] = {}
    n = 0
    for i in range(len(pts)):
        ev = _eval_point(pts, i, horizon_days)
        if ev is None:
            continue
        row = pts[i]
        # buy_verdict 只吃价格序列（计数传 None 保持纯 K 线特征口径）
        pure = [(p[0], p[1], None, None) for p in pts[:i]] + [(row[0], row[1], None, None)]
        v = buy_verdict(pure)
        if v is None:
            continue
        word = v["verdict"]
        lean = VERDICT_LEAN.get(word)
        if lean is None:
            continue          # 样本不足：不算判定，不进统计
        b = buckets.setdefault(word, {"n": 0, "hit": 0, "rets": []})
        b["n"] += 1
        n += 1
        if lean in ("up", "down") and lean == ev["actual"]:
            b["hit"] += 1
        if ev["ret_pct"] is not None:
            b["rets"].append(ev["ret_pct"])
    if n == 0:
        return {"n": 0, "note": "历史不足，无可回测的判定点"}
    out = {}
    for word, b in buckets.items():
        rets = b["rets"]
        out[word] = {
            "n": b["n"],
            "hit": b["hit"],
            # 方向型判定词（偏多/偏空）才算命中；观望词无方向，不进分母
            "hit_pct": round(b["hit"] / b["n"] * 100) if lean_active(word) else None,
            "avg_ret": round(sum(rets) / len(rets), 2) if rets else None,
        }
    return {"n": n, "by_verdict": out}


def lean_active(lean_word: str) -> bool:
    """该判定词有方向倾向（计入命中分母）；观望/样本不足不计。"""
    return lean_word in ("可买入", "偏多·观望", "偏空·观望", "不建议买入")
