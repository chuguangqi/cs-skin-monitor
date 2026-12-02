"""指标计算：只用标准库，避免 Actions 上装一堆依赖。"""
from datetime import datetime, timedelta, timezone

from . import store


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _pts(conn, item_id: int, src: str, days: int = 60, asof=None):
    """[(datetime, price, sell_cnt, buy_cnt, volume)]，价格优先取在售价，无则退回求购价。

    asof 为 as-of 截止点。传它才能做无前视计算——否则回测会把未来数据算进历史指标。
    """
    out = []
    for r in store.history(conn, item_id, src, days=days, before=asof):
        p = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
        if p:
            out.append((_parse(r["ts"]), float(p), r["sell_cnt"], r["buy_cnt"], r["volume"]))
    return out


def _at_or_before(pts, cutoff):
    hit = None
    for p in pts:
        if p[0] <= cutoff:
            hit = p
        else:
            break
    return hit


def _mean_std(xs):
    n = len(xs)
    if n < 2:
        return (xs[0] if xs else 0.0), 0.0
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return m, var ** 0.5


def compute(conn, item_id: int, src: str = "steam", asof=None) -> dict | None:
    """返回一个标的的核心指标；数据不足返回 None。

    asof 为 as-of 时点（datetime 或 ISO 字符串）。不传则用当前时刻，行为与旧版一致。
    所有「N 小时前」的参照点都相对 asof 计算，因此回测时不会看到未来数据。
    """
    pts = _pts(conn, item_id, src, days=60, asof=asof)
    if len(pts) < 2:
        return None

    if asof is None:
        now = datetime.now(timezone.utc)
    elif isinstance(asof, str):
        now = datetime.fromisoformat(asof)
    else:
        now = asof
    last_ts, last, sell_cnt, buy_cnt, volume = pts[-1]

    def chg(hours):
        ref = _at_or_before(pts, now - timedelta(hours=hours))
        if not ref or not ref[1]:
            return None
        return (last / ref[1] - 1) * 100

    window = [p[1] for p in pts if p[0] >= now - timedelta(days=30)]
    mean, std = _mean_std(window)
    z = (last - mean) / std if std > 0 else 0.0

    ref24 = _at_or_before(pts, now - timedelta(hours=24))
    cnt_chg = None
    if ref24 and ref24[2]:
        cnt_chg = (sell_cnt / ref24[2] - 1) * 100 if sell_cnt else None

    # 流动性评分：在售量 + 求购量 + 近期成交额的综合分（0~100）。
    # 「买入后出不了手」的核心风险就是流动性差——评分低 = 挂单少、买家少，
    # 卖出时可能砸不出价。阈值：sell_cnt < 50 或 buy_cnt < 10 标记为低流动性。
    sell_n = sell_cnt or 0
    buy_n = buy_cnt or 0
    vol_n = volume or 0
    liq_raw = min(sell_n / 500 * 50, 50) + min(buy_n / 100 * 30, 30) + min(vol_n / 1000 * 20, 20)
    liquidity_score = round(min(liq_raw, 100), 1)
    liquidity_flag = "充足" if sell_n >= 50 and buy_n >= 10 else "偏低"
    if sell_n < 10:
        liquidity_flag = "极低"

    return {
        "last": last,
        "ts": last_ts,
        "chg_24h": chg(24),
        # 24h 前价格：chg_24h 非 None 时它必然非 None（同一参照点）
        "base_24h": ref24[1] if ref24 else None,
        "chg_7d": chg(24 * 7),
        "zscore": z,
        "mean_30d": mean,
        "std_30d": std,
        "sell_cnt": sell_cnt,
        "buy_cnt": buy_cnt,
        "cnt_chg_24h": cnt_chg,
        "volume": volume,
        "spark": [p[1] for p in pts[-72:]],
        "points": len(pts),
        # 流动性评分（0~100）与标签（充足/偏低/极低）
        "liquidity_score": liquidity_score,
        "liquidity_flag": liquidity_flag,
    }


def breadth(conn, src: str = "steam") -> dict:
    """市场宽度：比指数更早给出转向信号。"""
    rows = conn.execute("SELECT id FROM items WHERE active = 1").fetchall()
    up = down = flat = 0
    for r in rows:
        st = compute(conn, r["id"], src)
        if not st or st["chg_24h"] is None:
            continue
        if st["chg_24h"] > 0.5:
            up += 1
        elif st["chg_24h"] < -0.5:
            down += 1
        else:
            flat += 1
    total = up + down + flat
    return {
        "up": up, "down": down, "flat": flat, "total": total,
        "down_ratio": (down / total * 100) if total else 0.0,
    }
