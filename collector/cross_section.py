"""横截面相对定价：同一个时点上，池子里谁相对最便宜。

**这不是收益预测。** 它回答的问题是「今天这几十个里，哪个的价格相对它自己的历史、
相对同板块、相对它的挂单与跨平台报价，处在更便宜的位置」。答案只有一个时点的
截面排序，不含任何时间维度的推断。要回答「买了会不会涨」需要 14 天条件概率，
那需要连续 84 天真实数据，现在还没有。

六个信号，全部先转成「越高越便宜」的方向，再在池内取百分位（0–100）：

| 信号 | 原始量 | 方向 | 为什么可信 |
|---|---|---|---|
| `value` 自身估值分位 | 当前卖一价在过去 60 天日收盘中的分位 | 越接近历史低位越高 | 均值回归的前提，且只用自身历史，不跨标的比较绝对价 |
| `peer` 板块内相对 | 现价 / 30 日均值 − 1，减去同板块中位数 | 比同板块跌得更多更高 | 剥掉板块 beta，避免「整个步枪板块都在跌」被当成便宜 |
| `demand` 买盘压力 | 求购数 / 在售数 | 越高越紧 | 买盘相对厚，向上阻力小 |
| `supply` 挂单收缩 | 在售量 7 天变化取负 | 挂单减少越多越高 | 供给收缩通常先于价格反应 |
| `basis` 跨平台折价 | BUFF 买 → Steam 卖的扣费后价差 | 越高越便宜 | 有外部锚：BUFF 报价显著低于 Steam 净额时，BUFF 侧确实偏便宜 |
| `friction` 往返摩擦 | 价差 + 双边费，取负 | 摩擦越低越高 | 6 个点的摩擦意味着涨 3 个点仍然亏，同分时优先选摩擦低的 |

**权重是等权的，不是拟合出来的。** 没有样本可以拟合——一个时点只有几十条观测，
拟合出来的权重连自己都解释不了。等权的好处是每一分的来源都能追到具体信号；
等日后真实数据够做条件概率，再用样本外表现反过来定权。

**分位数的处理**：同分取平均秩。某个信号在全池取值相同（例如合成数据里买卖价差
恒定），所有人的分位都是 50，对排序没有贡献——这时会把它标进 `degenerate`，
提醒「这一项今天没区分力」，而不是假装它算了一分。
"""
from __future__ import annotations

import os
from datetime import date, datetime, time, timedelta, timezone

from . import dataset, fees, store

# 等权。要改权重走环境变量 RANK_W_<SIGNAL>，便于对比不同先验的排序差异。
DEFAULT_WEIGHTS = {
    "value": 1.0,
    "peer": 1.0,
    "demand": 1.0,
    "supply": 1.0,
    "basis": 1.0,
    "friction": 1.0,
}

SIGNAL_CN = {
    "value": "自身估值分位",
    "peer": "板块内相对",
    "demand": "买盘压力",
    "supply": "挂单收缩",
    "basis": "跨平台折价",
    "friction": "低摩擦",
}

HIST_WINDOW_DAYS = 60      # 估值分位的回看窗口
RECENT_WINDOW_DAYS = 30    # 板块内相对用的均值窗口
MIN_HISTORY_DAYS = 15      # 少于这个天数，估值分位不可信
STALE_AGE_H = 48.0         # 报价超过这个小时数不进当日横截面
TREND_WARN_MOM = -10.0     # 14 天跌幅超过这个值，标注「还在跌」


def _dt(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if isinstance(ts, date):                     # 日收盘序列给的是 date
        return datetime.combine(ts, time(0), tzinfo=timezone.utc)
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _weights() -> dict:
    out = dict(DEFAULT_WEIGHTS)
    for k in out:
        raw = os.getenv(f"RANK_W_{k.upper()}")
        if raw:
            try:
                out[k] = float(raw)
            except ValueError:
                pass
    return out


# ---------------------------------------------------------------- 分位（纯函数）
def pct_rank(values: dict) -> dict:
    """{key: 原始值} → {key: 0–100 分位}。值越大分越高，缺失项不出现。

    同分取平均秩：全池相同时每个都是 50 分，即「这项没有区分力」，
    不会凭空造出高低差。
    """
    items = [(k, v) for k, v in values.items() if v is not None]
    n = len(items)
    if not n:
        return {}
    out = {}
    for k, v in items:
        less = sum(1 for _, x in items if x < v)
        eq = sum(1 for _, x in items if x == v)
        out[k] = round(100.0 * (less + 0.5 * eq) / n, 4)
    return out


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _median(xs):
    s = sorted(xs)
    if not s:
        return None
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def _value_pct(pairs, asof, window=HIST_WINDOW_DAYS):
    """当前价在自身历史日收盘中的分位（0=历史最低，1=历史最高）。"""
    cutoff = _dt(asof).date() - timedelta(days=window)
    hist = [p for d, p in pairs if d >= cutoff]
    if len(hist) < MIN_HISTORY_DAYS:
        return None, len(hist)
    px = pairs[-1][1]
    share = sum(1 for p in hist if p <= px) / len(hist)
    return share, len(hist)


def _dev_recent(pairs, asof, window=RECENT_WINDOW_DAYS):
    """现价相对近 N 日均值的偏离（比例，不是百分点）。"""
    cutoff = _dt(asof).date() - timedelta(days=window)
    recent = [p for d, p in pairs if d >= cutoff]
    m = _mean(recent)
    if not recent or not m or m <= 0:
        return None
    return pairs[-1][1] / m - 1


# ---------------------------------------------------------------- 取数
def _asof_of(conn, src: str, items) -> str | None:
    hi = None
    for it in items:
        row = conn.execute(
            "SELECT MAX(ts) t FROM price_snapshots WHERE item_id = ? AND src = ? "
            "AND sell_min IS NOT NULL", (it["id"], src)).fetchone()
        if row and row["t"] and (hi is None or row["t"] > hi):
            hi = row["t"]
    return hi


def snapshot(conn, asof=None, src: str = "buff", platform: str = "buff",
             items=None) -> tuple[str | None, list[dict]]:
    """把全池对齐到**同一个** asof 时点算出原始信号。

    跨截面比较必须共用一个时点：拿 A 的今天和 B 的三天前比，比的是时间差。
    """
    items = items if items is not None else store.active_items(conn)
    asof = asof or _asof_of(conn, src, items)
    if not asof:
        return None, []

    out = []
    for it in items:
        rows = dataset.series(conn, it["id"], src)
        if not rows:
            continue
        srows = dataset.series(conn, it["id"], "steam") if src != "steam" else []
        f = dataset.features(rows, srows, asof, platform)
        if not f or f["age_h"] is None:
            continue
        pairs = dataset.daily_closes(rows, asof)
        share, hist_n = _value_pct(pairs, asof)
        out.append({
            "item_id": it["id"],
            "name": it["cn_name"] or it["market_hash_name"],
            "category": it["category"],
            "px": f["px"],
            "age_h": f["age_h"],
            "mom_14d": f["mom_14d"],
            "friction_pct": f["friction_pct"],
            "basis_pct": f["steam_basis_pct"],
            "cnt_chg_7d": f["cnt_chg_7d"],
            "hist_n": hist_n,
            # 波动率是判断「摩擦翻不翻得过去」的唯一依据，必须带出来：
            # 摩擦 6.4 个点，日波动 0.5 个点的标的和 2 个点的标的，
            # 是两件完全不同的事。
            "vol_14d": f["vol_14d"],
            "spread_pct": f["spread_pct"],
            # 原始信号：先存「越便宜越大」的方向，避免下游再翻一次方向搞反
            "raw": {
                "value": None if share is None else 1 - share,
                "peer": None,                       # 需要全池才能算，第二阶段填
                "demand": (f["cnt_buy"] / f["cnt_sell"]
                           if f["cnt_buy"] is not None and f["cnt_sell"] else None),
                "supply": None if f["cnt_chg_7d"] is None else -f["cnt_chg_7d"],
                "basis": f["steam_basis_pct"],
                "friction": None if f["friction_pct"] is None else -f["friction_pct"],
                # 流动性原始数据（report 侧据此算评分与标签）
                "sell_cnt": f.get("cnt_sell"),
                "buy_cnt": f.get("cnt_buy"),
            },
            "_dev": _dev_recent(pairs, asof),
        })
    return asof, out


def _fill_peer(rows: list[dict]) -> None:
    """板块内相对：dev − 同板块中位数，取负。

    板块成员少于 2 个时退回全池中位数——单个标的的「板块中位数」就是它自己，
    减完恒为 0，等于这个信号对孤票永远不表态，那还不如给它一个基准。
    """
    pool_med = _median([r["_dev"] for r in rows if r["_dev"] is not None])
    by_cat: dict = {}
    for r in rows:
        if r["_dev"] is not None:
            by_cat.setdefault(r["category"] or "", []).append(r["_dev"])
    for r in rows:
        if r["_dev"] is None:
            continue
        cat = r["category"] or ""
        same = by_cat.get(cat, [])
        # 同板块只有自己 → 用全池中位数做基准，并记下来，别假装有板块可比
        med = _median(same) if len(same) >= 2 else pool_med
        if med is None:
            continue
        r["raw"]["peer"] = -(r["_dev"] - med)
        r["peer_scope"] = "板块" if len(same) >= 2 else "全池"


def _degenerate(rows: list[dict], rel_tol: float = 0.01) -> list[str]:
    """今天没有区分力的信号：全池取值几乎相同（相对极差 < 1%）。

    用相对极差而不是严格相等，是因为手续费按分取整，100 元和 200 元标的的
    摩擦会差 0.01 个百分点——那是取整噪声，不是可用的定价信息。把它当有效信号
    排进名次，等于给随机数发奖。
    """
    out = []
    for k in DEFAULT_WEIGHTS:
        vals = [r["raw"][k] for r in rows if r["raw"].get(k) is not None]
        if len(vals) < 2:
            out.append(k)
            continue
        lo, hi = min(vals), max(vals)
        scale = abs(_median(vals)) or 1.0
        if (hi - lo) <= rel_tol * scale:
            out.append(k)
    return out


# ---------------------------------------------------------------- 排序
def rank(conn, asof=None, src: str = "buff", platform: str = "buff",
         items=None, weights: dict | None = None,
         stale_age_h: float = STALE_AGE_H, budget: float | None = None) -> dict:
    """当日横截面排序。返回 {asof, rows(按分数降序), degenerate, weights, pool}。

    `budget` 给定时只排「买得起」的那一部分。这是两个不同问题的分界：
    没有预算时问的是「市场里谁最便宜」，给了预算问的是「我手上这些钱能买的
    东西里谁最便宜」——后者的答案集合更小，名次也会变。
    """
    asof, rows = snapshot(conn, asof, src, platform, items)
    meta = {
        "asof": asof, "src": src, "platform": platform, "budget": budget,
        "pool": 0, "pool_all": 0, "excluded": [], "degenerate": [],
        "weights": weights or _weights(),
        "note": "同一时点的相对便宜程度排序，不是收益预测",
    }
    if not rows:
        return dict(meta, rows=[])

    fresh = []
    for r in rows:
        if r["age_h"] is not None and r["age_h"] > stale_age_h:
            meta["excluded"].append({"name": r["name"], "age_h": r["age_h"],
                                     "reason": "报价过期"})
            continue
        if r["px"] is None:
            meta["excluded"].append({"name": r["name"], "reason": "无有效报价"})
            continue
        fresh.append(r)
    meta["pool_all"] = len(fresh)

    # 板块基准必须在**全池**上算：板块中位数描述的是市场，不是你的钱包。
    # 先按预算裁完再算基准，会让「预算只够买箱子」变成「箱子是唯一的板块」，
    # 相对强弱全部失真。
    _fill_peer(fresh)

    for r in fresh:
        r["cost"] = fees.cost_to_buy(platform, r["px"])
        r["lots"] = int(budget // r["cost"]) if budget and r["cost"] > 0 else None

    if budget is not None:
        priced = [r for r in fresh
                  if r["cost"] is not None and 0 < r["cost"] <= budget]
        for r in fresh:
            if r not in priced:
                meta["excluded"].append({
                    "name": r["name"], "reason": "超出预算",
                    "cost": r["cost"], "budget": budget})
        # 买得起的一个都没有时，报的是「预算不够」而不是「市场没数据」——
        # 这两种情况的下一步完全不同。
        if not priced:
            meta["short_of_budget"] = True
            meta["cheapest"] = min(
                (r for r in fresh if r["cost"] is not None),
                key=lambda r: r["cost"], default=None)
            return dict(meta, rows=[])
        pool = priced
    else:
        pool = fresh

    w = meta["weights"]
    parts = {k: pct_rank({r["item_id"]: r["raw"].get(k) for r in pool})
             for k in DEFAULT_WEIGHTS}
    degenerate = _degenerate(pool)

    for r in pool:
        got = {k: parts[k][r["item_id"]] for k in DEFAULT_WEIGHTS
               if r["item_id"] in parts[k]}
        # 没有区分力的信号必须**退出加权**，不能只打个标记：
        # 全池摩擦都是 6.42 时，按分取整的 0.01 差别照样能排出 6 分和 94 分，
        # 那就是给取整噪声发奖，还会盖过真正有信息的信号。
        used = {k: w.get(k, 0.0) for k in got
                if w.get(k, 0.0) > 0 and k not in degenerate}
        total = sum(used.values())
        r["parts"] = got
        r["used"] = sorted(used, key=lambda k: -got[k])
        r["n_used"] = len(used)
        # 所有信号都退化（例如池里只剩 1 个标的）时给中位分并如实标注，
        # 而不是把这一行丢掉——丢掉会让「只剩一个」看起来像「一个都没有」。
        r["score"] = (round(sum(got[k] * used[k] for k in used) / total, 2)
                      if total else 50.0)
        r["flags"] = []
        if not total:
            r["flags"].append("无可比信号")
        if r["mom_14d"] is not None and r["mom_14d"] <= TREND_WARN_MOM:
            r["flags"].append("还在跌")
        if r["hist_n"] < MIN_HISTORY_DAYS:
            r["flags"].append("历史太短")

    ranked_rows = pool
    # 「摩擦重」按池内相对水平标，而不是固定 6 个点：固定阈值会在全池摩擦
    # 都相同时给每个人挂同一个标签，等于没说。全池相同时它已是退化信号，不标。
    fr = [r["friction_pct"] for r in ranked_rows if r["friction_pct"] is not None]
    if fr and "friction" not in degenerate:
        s = sorted(fr)
        q75 = s[int(0.75 * (len(s) - 1))]
        thr = max(6.0, q75)
        for r in ranked_rows:
            if r["friction_pct"] is not None and r["friction_pct"] >= thr:
                r["flags"].append("摩擦重")

    ranked = [r for r in ranked_rows if r["score"] is not None]
    ranked.sort(key=lambda r: (-r["score"], r["name"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i

    meta.update({
        "pool": len(ranked),
        "degenerate": degenerate,
        "excluded": meta["excluded"],
    })
    return dict(meta, rows=ranked)


def top(result: dict, n: int = 5) -> list[dict]:
    return result["rows"][:n]


def rank_any(conn, asof=None, src: str = "buff", platform: str = "buff",
             items=None, **kw) -> dict:
    """优先用标签源（默认 BUFF）排序；该源一条数据都没有时退回 Steam。

    退回时费率也跟着换成 Steam——摩擦必须按「你实际会在哪个平台成交」算，
    用 BUFF 的 1.5% 去套 Steam 的报价，摩擦会少算 13 个百分点。

    预算不够时不退回：那不是「这个源没数据」，而是「这些钱买不了这个源的报价」，
    退回 Steam 只会换一批更贵的报价，把「预算不够」伪装成「换个源就有了」。
    """
    res = rank(conn, asof, src, platform, items, **kw)
    if res["pool"] == 0 and src != "steam" and not res.get("short_of_budget"):
        alt = rank(conn, asof, "steam", "steam", items, **kw)
        if alt["pool"]:
            alt["fallback_from"] = src
            return alt
    return res
