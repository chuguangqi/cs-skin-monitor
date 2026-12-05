"""涨跌分布（描述性）：全池中位漂移 + 个体波动率 → 5/50/95 分位与尾部概率。

**这不是方向预测。** 交接文档 §3.1 已用数据验证过：13 个横截面特征做走前检验，
7 天方向准确率 64.5%，低于「永远猜跌」基线 68.7%，IC +0.03 在经济意义上等于零。
任何模型都改不了「这份数据没有方向信息」——缺的是事件数据，不是算法。

所以本模块只做三件事，且每一件都有验收过的边界：

1. **幅度分布可用**：波动率稳定，PCT=(0.05,0.50,0.95)，名义 5–95%，实测覆盖
   约 82.7%（7 天）。区间与中位可以展示。
2. **p_drop5 校准基本可用**：总体预测 18.5% vs 实际 20.3%，五分位单调。
3. **p_up5 只能排序不能报数**：前四档单调偏保守，但最高档崩了
   （预测 22.9%，实际 11.5%）——模型对「看起来要大涨」的标的是系统性乐观。
   `radar.scan()` 因此带 p_up5 上限约束，页面文案必须写明「这是波动描述，不是上涨概率」。

**30 天跌 5% 概率低估 11 个点**（预测 38.5% vs 实际 50.0%）：漂移项只吃到一半
动量。已决定 30 天只展示中位与区间，不展示尾部概率——这是已知缺陷，不假装它不存在。

两个口径不要混（§3.5）：
- 本模块的 `med_net`：中位预测价 ÷ 当前卖一价 − 1，**不扣费**（direction 口径）
- forecast 模块的 `net`：7 天后买入再卖出的净收益，扣 BUFF 手续费，含 mind 触发
两者相差约 4 个点，不是 bug，是定义不同。

关键常量（改之前先看交接文档 §4）：
- PCT = (0.05, 0.50, 0.95)：名义 5–95 分位
- DRIFT_HALF = 0.35：漂移只吃 momentum 的一半（吃满会高估）
- DRIFT_SIGMA = 0.6：漂移上限 = 0.6×σ√H（坑 #13：按 ±10% 百分比限幅会把低波标的
  折成 2–3σ，概率被推到 4%/73%）
- VOL_WIN = 45：波动率回看窗口（天）
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from .. import dataset, store

PCT = (0.05, 0.50, 0.95)
DRIFT_HALF = 0.35
DRIFT_SIGMA = 0.6
VOL_WIN = 45
MOM_WIN = 7          # 动量窗口（天），吃一半进漂移
MIN_DAYS = 20        # 历史少于此天数不出预测（波动率都估不出来）
HORIZONS = (7, 30)
SIGMA_FLOOR_PCT = 0.5  # 日波动低于 0.5% 视为数据退化，σ 按下限处理


# ---------------------------------------------------------------- 纯函数
def _normal_cdf(z: float) -> float:
    """标准正态 CDF。用 erf 实现，不引 scipy。"""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _normal_ppf(p: float) -> float:
    """标准正态分位数（Acklam 有理逼近，精度 ~1e-9，够用）。"""
    if p <= 0.0:
        return -math.inf
    if p >= 1.0:
        return math.inf
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
               (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
    q = math.sqrt(-2 * math.log(1 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
           ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)


def _stdev(xs) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return (sum((x - m) ** 2 for x in xs) / (n - 1)) ** 0.5


def _spearman(xs, ys) -> float | None:
    """秩相关。样本 < 3 或任一侧方差为 0 返回 None（IC 无定义，不编数）。"""
    n = len(xs)
    if n < 3:
        return None

    def ranks(v):
        order = sorted(range(n), key=lambda i: v[i])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2.0
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r

    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    if den == 0:
        return None
    return num / den


# ---------------------------------------------------------------- 取数
def main_market(conn, item_id: int) -> str:
    """选主市场：数据多的那个。**绝不拼接两市场**（坑 #20：同日价差被当跳空，
    σ 被抬高）。悠悠没数据时返回 buff。"""
    counts = {}
    for src in ("buff", "uu"):
        n = conn.execute(
            "SELECT COUNT(*) c FROM price_snapshots "
            "WHERE item_id = ? AND src = ? AND sell_min IS NOT NULL", (item_id, src)
        ).fetchone()["c"]
        counts[src] = n
    if counts.get("uu", 0) > counts.get("buff", 0):
        return "uu"
    return "buff"


def _daily(conn, item_id: int, src: str) -> list[tuple]:
    """[(date, price)] 日收盘升序（复用 dataset.daily_closes 的重采样口径）。"""
    rows = dataset.series(conn, item_id, src)
    return dataset.daily_closes(rows, datetime.now(timezone.utc))


def _sigma_and_mom(closes, asof_idx: int, horizon: int) -> tuple[float | None, float | None]:
    """asof 处点：日波动率（45 日窗口，百分比）与 7 日动量（比例）。

    只用 asof 及之前的数据——无前视。closes = [(date, price)]。
    返回 (sigma_pct, mom)。
    """
    if asof_idx < 1:
        return None, None
    prices = [p for _, p in closes[max(0, asof_idx - VOL_WIN):asof_idx + 1]]
    if len(prices) < MIN_DAYS:
        return None, None
    rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a > 0 and b > 0]
    sigma = _stdev(rets) * 100 if len(rets) >= 5 else None
    if sigma is not None and sigma < SIGMA_FLOOR_PCT:
        sigma = SIGMA_FLOOR_PCT   # 数据退化按下限处理，别让区间窄到没意义
    mprices = [p for _, p in closes[max(0, asof_idx - MOM_WIN):asof_idx + 1]]
    mom = (mprices[-1] / mprices[0] - 1) if len(mprices) >= 2 and mprices[0] > 0 else None
    return sigma, mom


def build_pool(conn, items, horizon: int, markets=("buff", "uu")) -> list[dict]:
    """训练样本：每个 (标的, 锚点日) 一行，只用锚点之前的数据算特征。

    右删失不写入：锚点 + horizon 超出数据末端的不进样本（不做任何填充）。
    特征：sigma_pct（45 日波动）、mom（7 日动量）、px（锚点卖一价）、
    ret（horizon 后实际收益，比例）。ret 由主市场收盘价计算。
    """
    out = []
    for it in items:
        src = main_market(conn, it["id"])
        closes = _daily(conn, it["id"], src)
        if len(closes) < MIN_DAYS + horizon:
            continue
        for i in range(MIN_DAYS, len(closes) - horizon):
            sigma, mom = _sigma_and_mom(closes, i, horizon)
            if sigma is None or mom is None:
                continue
            entry = closes[i][1]
            exit_ = closes[i + horizon][1]
            if entry <= 0 or exit_ <= 0:
                continue
            out.append({
                "item_id": it["id"],
                "name": it["cn_name"] or it["market_hash_name"],
                "anchor": closes[i][0].isoformat(),
                "src": src,
                "px": entry,
                "sigma_pct": sigma,
                "mom": mom,
                "ret": exit_ / entry - 1,
            })
    return out


# ---------------------------------------------------------------- 预测（纯函数核心）
def forecast_row(px: float, sigma_pct: float, mom: float, horizon: int) -> dict:
    """单只的预测分布。纯函数，同输入同输出，可直接单测。

    漂移 = DRIFT_HALF × mom，上限 ±DRIFT_SIGMA×σ√H（坑 #13）。
    band 名义 5–95%，p_up5/p_drop5 由正态尾部给出。
    """
    h_sigma = sigma_pct * math.sqrt(horizon)          # σ√H（百分比）
    drift = DRIFT_HALF * mom * 100.0                  # 百分比
    cap = DRIFT_SIGMA * h_sigma
    drift = max(-cap, min(cap, drift))
    z_lo = _normal_ppf(PCT[0])
    z_hi = _normal_ppf(PCT[2])
    band = [px * (1 + (drift + z * h_sigma) / 100.0) for z in (z_lo, 0.0, z_hi)]
    med = px * (1 + drift / 100.0)
    p_up = 1.0 - _normal_cdf(-drift / h_sigma)
    p_up5 = 1.0 - _normal_cdf((0.05 * 100.0 - drift) / h_sigma)
    p_drop5 = _normal_cdf((-0.05 * 100.0 - drift) / h_sigma)   # 坑 #14：阈值减漂移
    return {
        "band": [round(x, 2) for x in band],
        "med_net": drift / 100.0,
        "span_pct": (band[2] - band[0]) / px * 100.0 if px > 0 else None,
        "p_up": p_up,
        "p_up5": p_up5,
        "p_drop5": p_drop5,
        "sigma_pct": sigma_pct,
        "drift_pct": drift,
        "h_sigma": h_sigma,
    }


# ---------------------------------------------------------------- 走前检验
def evaluate(pool: list[dict], horizon: int) -> dict:
    """成绩单：区间覆盖、方向命中、IC、五分位校准（p_up5 / p_drop5 各一张）。

    每条样本用**它自己锚点之前**的数据算特征（build_pool 已保证无前视），
    预测分布用 forecast_row，回报实际 ret。
    """
    n = len(pool)
    if n < 30:
        return {"n": n, "cover": None, "hit": None, "hit_majority": None,
                "ic": None, "bins": [], "bins_up5": [], "bins_drop5": [],
                "note": "样本不足，不出成绩单"}
    cover = hit = 0
    xs, ys = [], []
    for s in pool:
        f = forecast_row(s["px"], s["sigma_pct"], s["mom"], horizon)
        lo, hi = f["band"][0], f["band"][2]
        if lo <= s["px"] * (1 + s["ret"]) <= hi:
            cover += 1
        if (s["ret"] > 0) == (f["med_net"] > 0):
            hit += 1
        xs.append(f["med_net"])
        ys.append(s["ret"])
    ic = _spearman(xs, ys)
    bins_drop5 = _bins(pool, horizon, "p_drop5")
    bins_up5 = _bins(pool, horizon, "p_up5", drop=True)
    return {
        "n": n,
        "cover": cover / n,
        "hit": hit / n,
        "hit_majority": (hit / n) > 0.5,
        "ic": ic,
        "bins": bins_drop5,
        "bins_up5": bins_up5,
        "bins_drop5": bins_drop5,
    }


def _bins(pool: list[dict], horizon: int, key: str, drop: bool = False) -> list[dict]:
    """五分位校准表：按预测概率分桶，看实际频率。单测钉「前四档单调」。

    drop=True 时按 p_up5 排（越高越乐观在前），否则按 p_drop5 排。
    """
    rows = list(pool)
    if not rows:
        return []
    f = {(s["item_id"], s["anchor"]): forecast_row(s["px"], s["sigma_pct"], s["mom"], horizon)
         for s in rows}
    scored = []
    for s in rows:
        pred = f[(s["item_id"], s["anchor"])]
        prob = pred["p_drop5"] if not drop else pred["p_up5"]
        # 实际事件：drop5 桶看「跌超 5%」，up5 桶看「涨超 5%」，其余为 0
        if drop:
            act = 1.0 if s["ret"] < -0.05 else 0.0
        else:
            act = 1.0 if s["ret"] > 0.05 else 0.0
        scored.append((prob, act))
    scored.sort(key=lambda t: -t[0] if drop else t[0])
    quint = max(1, len(scored) // 5)
    out = []
    for i in range(0, len(scored), quint):
        chunk = scored[i:i + quint]
        if not chunk:
            continue
        out.append({
            "lo": round(min(p for p, _ in chunk) * 100, 1),
            "hi": round(max(p for p, _ in chunk) * 100, 1),
            "pred": round(sum(p for p, _ in chunk) / len(chunk) * 100, 1),
            "act": round(sum(a for _, a in chunk) / len(chunk) * 100, 1),
            "n": len(chunk),
        })
    return out


# ---------------------------------------------------------------- 页面入口
def build(conn, items, horizons=HORIZONS) -> dict:
    """当前预测：全池每只的 band / med_net / 尾部概率 + 池级指标。

    返回 {ok, rows[], market{}, coverage{}, market_note, h_main, today, z_n}。
    rows[i] = {item_id, name, ask, med_net, band, span_pct, p_up5, p_drop5,
               p_up, long_med, trend, score, src, sigma_pct}
    """
    today = datetime.now(timezone.utc).date()
    rows = []
    market_counts = {"buff": 0, "uu": 0}
    for it in items:
        src = main_market(conn, it["id"])
        market_counts[src] += 1
        closes = _daily(conn, it["id"], src)
        if len(closes) < MIN_DAYS + 1:
            continue
        sigma, mom = _sigma_and_mom(closes, len(closes) - 1, horizons[0])
        if sigma is None or mom is None:
            continue
        ask = closes[-1][1]
        f7 = forecast_row(ask, sigma, mom, horizons[0])
        f30 = forecast_row(ask, sigma, mom, horizons[1]) if len(closes) >= MIN_DAYS + horizons[1] else None
        trend = "上行" if mom > 0.01 else ("下行" if mom < -0.01 else "横盘")
        rows.append({
            "item_id": it["id"],
            "name": it["cn_name"] or it["market_hash_name"],
            "ask": ask,
            "mom": mom,                      # forecast.predict_item 要用
            "med_net": f7["med_net"],
            "band": f7["band"],
            "span_pct": f7["span_pct"],
            "p_up5": f7["p_up5"],
            "p_drop5": f7["p_drop5"],
            "p_up": f7["p_up"],
            "long_med": f30["med_net"] if f30 else None,
            "long_band": f30["band"] if f30 else None,
            "trend": trend,
            "score": round((f7["p_up5"] - f7["p_drop5"]) * 100, 1),
            "src": src,
            "sigma_pct": sigma,
        })
    market_note = None
    if market_counts["uu"] == 0:
        market_note = "悠悠 未接入，预测只跑 BUFF 单市场"
    elif market_counts["buff"] == 0:
        market_note = "BUFF 缺数据，预测只跑悠悠单市场"

    # regime 披露：尾部概率按全历史校准，近期行情偏离时明示（普跌行情里
    # p_drop5 会系统性偏低——45 日 σ 滞后于 regime 切换，这是模型边界不是 bug）
    try:
        pool_all_rows = build_pool(conn, items, horizon=7)
        recent_cut = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
        recent = [r for r in pool_all_rows if r["anchor"] >= recent_cut]
        full_drop = (sum(1 for r in pool_all_rows if r["ret"] < -0.05) /
                     len(pool_all_rows)) if pool_all_rows else None
        rec_drop = (sum(1 for r in recent if r["ret"] < -0.05) /
                    len(recent)) if recent else None
        regime_note = None
        if (full_drop and rec_drop and rec_drop is not None
                and abs(rec_drop - full_drop) > 0.15):
            direction_cn = "普跌" if rec_drop > full_drop else "普涨"
            regime_note = (f"近期 30 天 {direction_cn}行情（跌超 5% 占比 "
                         f"{rec_drop * 100:.0f}% vs 全历史 {full_drop * 100:.0f}%）："
                         f"尾部概率按全历史校准，在当前行情里会系统性偏"
                         f"{'低' if direction_cn == '普跌' else '高'}，仅供参考。")
    except Exception:  # noqa: BLE001
        regime_note = None
    med_nets = [r["med_net"] for r in rows]
    pool_med = sorted(med_nets)[len(med_nets) // 2] if med_nets else None
    return {
        "ok": bool(rows),
        "rows": rows,
        "market": market_counts,
        "coverage": {"n": len(rows), "items": len(items)},
        "market_note": market_note,
        "regime_note": regime_note,
        "h_main": horizons[0],
        "today": today.isoformat(),
        "z_n": len(rows),
        "pool_med_net": pool_med,
    }
