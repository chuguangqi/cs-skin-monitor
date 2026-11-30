"""统一期望值排序：把「便宜」换算成「每天几个基点（bp）」。

横截面分回答「谁现在相对便宜」，但它按百分比说话，不回答两件更要紧的事：

1. 历史上一件东西便宜到这个分位之后，14 天**扣完手续费**到底净赚多少？
2. 这点收益摊到每天，够不够补偿 14 天资金被占用？

所以需要一把统一的尺子：**bps/天**。它跨标的、跨持有期、跨玩法都可比
（波段 14 天、租赁 30 天、事件 7 天共用同一个分母），门槛 4.1 bps/天
≈ 15% 年化（4.1 × 365 / 10000）。

**三条口径硬规定**（写下来是为了以后不偷偷放宽）：

- 用 `ret_net`（扣完手续费与价差的真金白银），不用毛涨幅。毛涨幅会把亏损
  算成盈利，而这道摩擦力（约 6.43 个点）比 14 天的常见涨幅还大。
- 样本门槛按**独立观测**算，不按标签条数。40 个标的同涨同跌（实测相关系数
  约 0.5），240 条标签并不等于 240 个独立证据。
- 样本不足时**不给结论**，只报「还差几个锚点」。拿波动率凑一个 EV 会把
  「不知道」伪装成「知道」，而且是往乐观方向伪装——这类错误在钱上的代价
  比「暂时没有答案」大得多。

**为什么锚点要 6 个起**：14 天标签之间必须不重叠，否则同一段行情被数了十几次。
6 个锚点 = 84 天，这是条件均值能站住的最低跨度，和条件概率的要求一致。
"""
from __future__ import annotations

import os

from . import cross_section

HORIZON_DAYS = 14
BUCKETS = 3                 # 便宜 / 中 / 贵
RHO = 0.5                   # 标的间相关系数，用于把标签条数折成独立观测
MIN_ANCHORS = 6             # 84 天 / 14 天
MIN_EFFECTIVE = 15          # 每桶至少多少个独立观测才出结论
SHRINK_K = 20               # 贝叶斯收缩强度
GATE_BPS = float(os.getenv("EV_GATE_BPS", "4.1"))   # 约 15% 年化


def bps_per_day(ret_pct: float | None, days: int = HORIZON_DAYS) -> float | None:
    """净收益率（百分数，0.9 表示 0.9%）→ 每天多少基点。

    1 bp = 万分之一。0.9% / 14 天 = 90 bp / 14 = 6.43 bp/天。
    """
    if ret_pct is None or days <= 0:
        return None
    return round(ret_pct * 100 / days, 2)


def bucket_of(rank_pct: float | None, buckets: int = BUCKETS) -> int | None:
    """**当日池内排名分位**（0–100）→ 桶序号。0 最贵，buckets-1 最便宜。

    这里刻意不吃原始 score，只吃排名分位。实测分数分布挤在 30–70：
    40 个标的里有 30 个落在中间，用 0–33 / 33–67 / 67–100 的固定阈值切，
    会得到 12 / 92 / 16 这种畸形分桶，两端各剩一撮噪声，条件均值全被它带跑。
    排名分位切出来才是「今天最便宜的 1/3」这个真实含义。
    """
    if rank_pct is None or buckets < 1:
        return None
    p = min(max(float(rank_pct), 0.0), 100.0)
    return min(buckets - 1, int(p * buckets / 100.0))


def shrink(mean: float | None, n: int, prior: float, k: int = SHRINK_K) -> float | None:
    """小样本均值向先验收缩：n=0 用先验，n≫k 用自己的均值。

    桶里只有 12 个样本时，直接拿均值当期望会被一两笔极端值带跑；
    收缩后既保留方向，又不至于排出一份看似精确的名次。
    """
    if mean is None:
        return prior
    if n <= 0:
        return prior
    w = n / (n + k)
    return w * mean + (1 - w) * prior


def effective_n(n: int, rho: float = RHO) -> int:
    """标签条数 → 独立观测数。同涨同跌的标的不算独立证据。"""
    return max(0, int(round(n * (1 - rho))))


def samples(conn, src: str = "buff", platform: str = "buff",
            horizon: int = HORIZON_DAYS, items=None) -> list[dict]:
    """把历史标签和「当时的横截面分」对齐。

    横截面分必须用**当时**的数据重算。拿今天的分去配历史的收益是前视偏差，
    也是这类工具最容易犯又最难发现的错——结果会好看得多，且完全不可复现。
    cross_section.rank 支持 asof 正是为此。
    """
    rows = conn.execute(
        """SELECT item_id, asof_ts, ret_net, ret_excess FROM labels
           WHERE horizon_days = ? AND ret_net IS NOT NULL
           ORDER BY asof_ts""",
        (horizon,),
    ).fetchall()

    by_asof: dict[str, dict[int, tuple]] = {}
    for r in rows:
        by_asof.setdefault(r["asof_ts"], {})[r["item_id"]] = (
            r["ret_net"], r["ret_excess"])

    out: list[dict] = []
    for asof, labs in by_asof.items():
        rk = cross_section.rank(conn, asof=asof, src=src, platform=platform, items=items)
        rows = rk.get("rows") or []
        # 同一天内按分数排名再分位：横截面分是相对量，绝对值不可跨日比较
        ranks = cross_section.pct_rank({r["item_id"]: r["score"] for r in rows})
        for row in rows:
            lab = labs.get(row["item_id"])
            if not lab:
                continue
            out.append({
                "asof": asof, "item_id": row["item_id"], "name": row.get("name"),
                "score": row.get("score"), "rank_pct": ranks.get(row["item_id"]),
                "ret_net": lab[0], "ret_excess": lab[1],
            })
    return out


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def build(conn, src: str = "buff", platform: str = "buff",
          horizon: int = HORIZON_DAYS, items=None, buckets: int = BUCKETS) -> dict:
    """跑一次 EV 排序。返回 buckets 统计、今日每行的 bps/天、以及是否够格下结论。"""
    s = samples(conn, src, platform, horizon, items)
    anchors = len({x["asof"] for x in s})
    res = {
        "ok": False, "reason": None, "anchors": anchors,
        "need_anchors": MIN_ANCHORS, "need_effective": MIN_EFFECTIVE,
        "horizon": horizon, "buckets": buckets, "gate_bps": GATE_BPS,
        "samples": len(s), "stats": [], "rows": [], "market": None,
    }

    if not s:
        res["reason"] = f"还没有任何 {horizon} 天标签，先让采集跑满两个窗口"
        # 早返回也要带齐字段：调用方（看板 / CLI）会直接读 signal，
        # 少一个键就是一个 AttributeError，而不是「数据不足」这句人话。
        res["signal"] = signal_health(None, None)
        res["verdict_counts"] = {"pass": 0, "fail": 0, "unknown": 0}
        return res

    # 先验 = 全池净收益均值。收缩的落点是「随便买一件的期望」，不是 0：
    # 用 0 当先验等于默认「市场不涨」，会让所有桶在小样本时都偏向负值。
    prior_net = _mean([x["ret_net"] for x in s]) or 0.0
    prior_exc = _mean([x["ret_excess"] for x in s]) or 0.0
    res["market"] = {"mean_net_pct": round(prior_net * 100, 3),
                     "mean_excess_pct": round(prior_exc * 100, 3)}

    for b in range(buckets):
        vals = [x for x in s if bucket_of(x["rank_pct"], buckets) == b]
        n = len(vals)
        raw_net = _mean([x["ret_net"] for x in vals])
        raw_exc = _mean([x["ret_excess"] for x in vals])
        eff = effective_n(n)
        enough = anchors >= MIN_ANCHORS and eff >= MIN_EFFECTIVE
        mean_net = shrink(raw_net, n, prior_net)
        mean_exc = shrink(raw_exc, n, prior_exc)
        res["stats"].append({
            "bucket": b,
            "label": "便宜" if b == buckets - 1 else ("贵" if b == 0 else "中间"),
            "n": n, "effective": eff, "enough": enough,
            "raw_net_pct": round(raw_net * 100, 3) if raw_net is not None else None,
            "mean_net_pct": round(mean_net * 100, 3) if mean_net is not None else None,
            "mean_excess_pct": round(mean_exc * 100, 3) if mean_exc is not None else None,
            "bps_day": bps_per_day(mean_net * 100, horizon) if mean_net is not None else None,
        })

    qualified = any(st["enough"] for st in res["stats"])
    res["ok"] = qualified
    if not qualified:
        need_a = max(0, MIN_ANCHORS - anchors)
        res["reason"] = (f"锚点 {anchors}/{MIN_ANCHORS}（还差 {need_a} 个 ≈ "
                         f"{need_a * horizon} 天），结论暂不可用")

    # 信号健康度：横截面分到底有没有正向作用，这件事必须用数据验，不能假设。
    # 便宜桶的期望低于贵桶时，说明「越便宜越该买」在这个样本里不成立
    # （合成数据是随机游走，没有均值回归，出现反向是正常的）。
    # 这时把 bps 当排序依据会得出「买最贵的」，所以必须降级为描述性信号。
    cheap = res["stats"][buckets - 1]
    rich = res["stats"][0]
    res["signal"] = signal_health(cheap["bps_day"], rich["bps_day"])

    # 今日：把当前横截面分映射到对应的桶，再读该桶的历史期望。
    cur = cross_section.rank(conn, src=src, platform=platform, items=items)
    cur_rows = cur.get("rows") or []
    cur_ranks = cross_section.pct_rank({r["item_id"]: r["score"] for r in cur_rows})
    rows = []
    for row in cur_rows:
        b = bucket_of(cur_ranks.get(row["item_id"]), buckets)
        if b is None:
            continue
        st = res["stats"][b]
        rows.append({
            "item_id": row["item_id"], "name": row.get("name"),
            "score": row.get("score"), "rank_pct": cur_ranks.get(row["item_id"]),
            "bucket": b, "bucket_label": st["label"],
            "cost": row.get("cost"), "friction_pct": row.get("friction_pct"),
            "bps_day": st["bps_day"], "enough": st["enough"],
            "mean_net_pct": st["mean_net_pct"],
        })
    # 排序依据取决于信号是否健康：
    #   健康 → 按期望（bps/天），这才是「值不值得占资金」的答案
    #   不健康 → 退回按分数（谁便宜），否则会把「最贵的那件」排到第一位
    if res["signal"]["ok"]:
        rows.sort(key=lambda r: (r["bps_day"] if r["bps_day"] is not None else -999),
                  reverse=True)
    else:
        rows.sort(key=lambda r: -(r["score"] or 0))
    res["rows"] = rows
    res["asof"] = cur.get("asof")
    res["verdict_counts"] = {
        "pass": sum(1 for r in rows if r["enough"] and (r["bps_day"] or 0) >= GATE_BPS),
        "fail": sum(1 for r in rows if r["enough"] and (r["bps_day"] or 0) < GATE_BPS),
        "unknown": sum(1 for r in rows if not r["enough"]),
    }
    return res


def signal_health(cheap_bps: float | None, rich_bps: float | None) -> dict:
    """横截面分的方向是否成立：便宜桶的期望要不低于贵桶。

    这是整个 EV 模块最容易被忽略、也最容易骗人的一步。如果直接按期望排序，
    而便宜桶的期望更低，页面就会把「最贵的」推到第一位——看起来算法很专业，
    实际是在推荐买贵的。所以方向不成立时必须降级：分数退回描述性排序。
    """
    if cheap_bps is None or rich_bps is None:
        return {"spread_bps": None, "ok": False, "note": "样本不足，方向未定"}
    spread = round(cheap_bps - rich_bps, 2)
    if spread > 0:
        return {"spread_bps": spread, "ok": True,
                "note": "样本内「越便宜→后续净收益越高」成立"}
    return {"spread_bps": spread, "ok": False,
            "note": "样本内便宜桶反而更亏，横截面分只能当描述看，不能当买入依据"}


def verdict(bps: float | None, gate: float = GATE_BPS, enough: bool = True) -> str:
    """单行的结论文字。样本不足时明确写「样本不足」，不写成「不划算」。"""
    if bps is None:
        return "无数据"
    if not enough:
        return f"样本不足（{bps:+.1f} bp/天，仅供参考）"
    if bps >= gate:
        return f"够门槛（{bps:+.1f} ≥ {gate:.1f} bp/天）"
    return f"不值得占资金（{bps:+.1f} < {gate:.1f} bp/天）"
