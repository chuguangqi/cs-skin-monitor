"""K 线聚合与买入判定。

这一层回答一个具体问题：「现在能不能买」。做法是把价格采样聚合成
K 线（开盘/最高/最低/收盘，来自同一段在售最低价序列），再对 K 线做
一组显式规则的计分判定。所有规则、阈值、权重都写死在下面并逐条
给出理由——判定的价值不在「准」，而在「可解释、可复核、可回测」。

设计约束：
1. 纯函数，不碰网络不碰库——判定逻辑可以在测试里离线钉死。
2. 样本不足必须显式返回「样本不足」，不假装给出方向。
3. 涨跌配色遵循 A 股惯例：涨 = 红，跌 = 绿。
4. 判定是「时机参考」，不是收益承诺——买入还取决于摩擦成本
   （compare 模块管）和期望值（ev 模块管），本模块只看 K 线形态。

K 线口径说明：单件饰品的「成交量」没有公开数据，这里不用量价，
只用价格本身 + 挂单量（在售/求购计数）做旁证。这和股票 K 线的
信息密度不同，结论强度相应打折——所以判定词全是「倾向」而非「信号」。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

# K 线降档序列：数据历史越长用越大颗粒。判定「样本不足」的下限是 5 根。
BUCKETS = [(24, "日K"), (6, "6小时K"), (2, "2小时K")]
MIN_CANDLES = 5
CHART_CANDLES = 8          # 画图最少根数（少于这个数画出来没有形态可言）

# 位置分档（K 线窗口内的 0-100 分位）
POS_BOTTOM = 20            # ≤20 视为区间底部
POS_TOP = 80               # ≥80 视为区间顶部
# 短期均线窗口
MA_FAST, MA_SLOW = 3, 7


def _bucket_start(ts: datetime, bucket_h: int) -> datetime:
    """把时间戳落到桶的起点。桶按 UTC 整小时对齐。"""
    epoch = int(ts.timestamp())
    step = bucket_h * 3600
    return datetime.fromtimestamp(epoch - epoch % step, tz=timezone.utc)


def to_candles(pts: list[tuple], bucket_h: int) -> list[dict]:
    """把 (时间, 价格, 在售量, 求购量) 采样聚合成 K 线。

    O=桶内首价、C=桶内末价、H/L=最高/最低，sell/buy 取桶内均值。
    无效价格点（None / ≤0）直接丢弃，不进桶。
    """
    pts = [p for p in pts if p[1] and p[1] > 0]
    if not pts:
        return []
    buckets: dict[datetime, list] = {}
    for ts, price, sell, buy in pts:
        key = _bucket_start(ts, bucket_h)
        buckets.setdefault(key, []).append((price, sell, buy))
    out = []
    for key in sorted(buckets):
        rows = buckets[key]
        prices = [r[0] for r in rows]
        sells = [r[1] for r in rows if r[1] is not None]
        buys = [r[2] for r in rows if r[2] is not None]
        out.append({
            "start": key, "open": prices[0], "close": prices[-1],
            "high": max(prices), "low": min(prices),
            "sell": sum(sells) / len(sells) if sells else None,
            "buy": sum(buys) / len(buys) if buys else None,
            "points": len(rows),
        })
    return out


def choose_bucket(pts: list[tuple]) -> tuple[int, str] | None:
    """按数据历史长度选 K 线颗粒：能出 ≥8 根的最大颗粒优先。

    返回 (bucket_h, 中文标签)；连 5 根都凑不出来则返回 None。
    """
    best = None
    for h, label in BUCKETS:
        n = len(to_candles(pts, h))
        if n >= CHART_CANDLES:
            return (h, label)
        if n >= MIN_CANDLES and best is None:
            best = (h, label)
    return best


def _stdev(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def features(candles: list[dict]) -> dict:
    """从 K 线序列提取判定特征。全是显式算术，无隐藏状态。"""
    closes = [c["close"] for c in candles]
    last = candles[-1]

    ma_fast = sum(closes[-MA_FAST:]) / min(MA_FAST, len(closes))
    ma_slow = (sum(closes[-MA_SLOW:]) / min(MA_SLOW, len(closes))
               if len(closes) >= MA_SLOW else ma_fast)

    hi = max(c["high"] for c in candles)
    lo = min(c["low"] for c in candles)
    span = hi - lo
    pos_pct = (last["close"] - lo) / span * 100 if span > 0 else 50.0

    # 支撑 = 除最新一根外近 5 根的最低价；收盘跌破它算破位
    prev = candles[:-1][-5:]
    support = min(c["low"] for c in prev) if prev else None
    broken = support is not None and last["close"] < support

    streak, kind = 0, None
    for c in reversed(candles):
        d = "up" if c["close"] >= c["open"] else "down"
        if kind is None:
            kind, streak = d, 1
        elif d == kind:
            streak += 1
        else:
            break

    rets = [(candles[i]["close"] / candles[i - 1]["close"] - 1) * 100
            for i in range(1, len(candles)) if candles[i - 1]["close"] > 0]

    return {
        "ma_fast": ma_fast, "ma_slow": ma_slow,
        "ma_up": ma_fast > ma_slow,
        "pos_pct": pos_pct, "hi": hi, "lo": lo,
        "support": support, "broken": broken,
        "streak": streak, "streak_kind": kind,
        "vol_pct": _stdev(rets),
    }


def buy_verdict(pts: list[tuple], *, pump_stage: str | None = None,
                predict_dir: str | None = None) -> dict | None:
    """买入判定入口。返回 dict 或 None（pts 为空时）。

    判定词与分值映射（阈值全部显式）：
      score ≥ 3      → 可买入
      1 ≤ score < 3  → 偏多·观望
      -2 < score < 1 → 观望
      -4 < score ≤ -2→ 偏空·观望
      score ≤ -4     → 不建议买入
    """
    if not pts:
        return None
    bucket = choose_bucket(pts)
    if bucket is None:
        return {"verdict": "样本不足", "score": None, "reasons": [],
                "bucket": None, "candles": [],
                "points": len([p for p in pts if p[1] and p[1] > 0])}
    bucket_h, bucket_label = bucket
    candles = to_candles(pts, bucket_h)
    f = features(candles)

    score = 0.0
    reasons: list[str] = []

    if f["pos_pct"] <= POS_BOTTOM:
        score += 2
        reasons.append(f"+2 处于窗口底部（位置 {f['pos_pct']:.0f}%）")
    elif f["pos_pct"] >= POS_TOP:
        score -= 2
        reasons.append(f"-2 处于窗口顶部（位置 {f['pos_pct']:.0f}%），追高风险")

    if len(candles) >= MA_SLOW:
        if f["ma_up"]:
            score += 1
            reasons.append("+1 短期均线上移（趋势向上）")
        else:
            score -= 1
            reasons.append("-1 短期均线下移（趋势走弱）")

    if f["broken"]:
        score -= 2
        reasons.append(f"-2 跌破近期支撑（支撑 ≈¥{f['support']:.2f}）")

    if f["streak"] >= 3:
        if f["streak_kind"] == "up":
            score += 1
            reasons.append(f"+1 连续 {f['streak']} 根阳线")
        else:
            score -= 1
            reasons.append(f"-1 连续 {f['streak']} 根阴线")

    if pump_stage == "过热":
        score -= 3
        reasons.append("-3 拉高过热（挂单被快速吃掉），接盘风险")
    elif pump_stage == "加速":
        score -= 1
        reasons.append("-1 拉高加速段，先看回落再谈买入")

    if predict_dir == "up":
        score += 1
        reasons.append("+1 三因子预测偏涨")
    elif predict_dir == "down":
        score -= 1
        reasons.append("-1 三因子预测偏跌")

    if f["vol_pct"] > 8:
        score -= 1
        reasons.append(f"-1 波动剧烈（单根收盘变化标准差 {f['vol_pct']:.1f}%）")

    if score >= 3:
        verdict = "可买入"
    elif score >= 1:
        verdict = "偏多·观望"
    elif score > -2:
        verdict = "观望"
    elif score > -4:
        verdict = "偏空·观望"
    else:
        verdict = "不建议买入"

    return {"verdict": verdict, "score": round(score, 1),
            "reasons": reasons, "bucket": bucket_label,
            "candles": candles, "points": sum(c["points"] for c in candles),
            "pos_pct": f["pos_pct"], "trend": "向上" if f["ma_up"] else "向下",
            "hi": f["hi"], "lo": f["lo"]}


# ---------------------------------------------------------------- SVG
# 涨红跌绿（A股惯例）；画布尺寸与看板其它内嵌 SVG 一致
SVG_W, SVG_H = 680, 190
_UP = "#d94343"
_DN = "#2e9e5b"


def candle_svg(candles: list[dict], *, title: str) -> str:
    """K 线图（内嵌 SVG，纯静态，无 JS 依赖）。最多画最近 30 根。"""
    cs = candles[-30:]
    if len(cs) < 2:
        return ""
    pad_l, pad_r, pad_t, pad_b = 8, 56, 14, 22
    plot_w = SVG_W - pad_l - pad_r
    plot_h = SVG_H - pad_t - pad_b
    hi = max(c["high"] for c in cs)
    lo = min(c["low"] for c in cs)
    span = (hi - lo) or max(hi * 0.02, 0.01)
    hi_p, lo_p = hi + span * 0.08, lo - span * 0.08

    def y(p):
        return pad_t + (hi_p - p) / (hi_p - lo_p) * plot_h

    n = len(cs)
    slot = plot_w / n
    body_w = max(2.0, slot * 0.55)

    parts = [f'<svg viewBox="0 0 {SVG_W} {SVG_H}" role="img" '
             f'aria-label="{title} K线图" xmlns='
             f'"http://www.w3.org/2000/svg">']
    # 价格网格：3 条水平线 + 右侧刻度
    for i in range(3):
        p = lo_p + (hi_p - lo_p) * i / 2
        yy = y(p)
        parts.append(f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{SVG_W - pad_r}" '
                     f'y2="{yy:.1f}" stroke="var(--line,#d8d8d8)" '
                     f'stroke-width="0.5"/>')
        parts.append(f'<text x="{SVG_W - pad_r + 4}" y="{yy + 3:.1f}" '
                     f'font-size="10" fill="var(--muted,#888)">¥{p:,.2f}</text>')

    for i, c in enumerate(cs):
        cx = pad_l + slot * i + slot / 2
        up = c["close"] >= c["open"]
        color = _UP if up else _DN
        # 影线
        parts.append(f'<line x1="{cx:.1f}" y1="{y(c["high"]):.1f}" '
                     f'x2="{cx:.1f}" y2="{y(c["low"]):.1f}" '
                     f'stroke="{color}" stroke-width="1"/>')
        # 实体：涨用空心红（A股习惯阳线空心也有，但静态图统一实心更易读）
        y_top = y(max(c["open"], c["close"]))
        y_bot = y(min(c["open"], c["close"]))
        h = max(1.5, y_bot - y_top)
        parts.append(f'<rect x="{cx - body_w / 2:.1f}" y="{y_top:.1f}" '
                     f'width="{body_w:.1f}" height="{h:.1f}" '
                     f'fill="{color}"/>')
    # 标注首尾时间（YYYY-MM-DD 或 MM-DD HH:00）
    def _lab(t):
        return (t.strftime("%m-%d") if len(cs) and cs[-1]["start"] -
                cs[0]["start"] >= timedelta(days=3)
                else t.strftime("%m-%d %H:%M"))
    parts.append(f'<text x="{pad_l}" y="{SVG_H - 6}" font-size="10" '
                 f'fill="var(--muted,#888)">{_lab(cs[0]["start"])}</text>')
    parts.append(f'<text x="{pad_l + plot_w}" y="{SVG_H - 6}" font-size="10" '
                 f'text-anchor="end" fill="var(--muted,#888)">'
                 f'{_lab(cs[-1]["start"])}</text>')
    parts.append("</svg>")
    return "".join(parts)
