"""跨平台比价：把「两个挂单价相减」升级为「买入成本 vs 卖出净收」。

一个标的的价差结论必须同时成立三件事，否则数字再大也是幻觉：

1. **扣费后还有多少**（net_pct）。名义价差 12%、扣完两家手续费只剩 3% 是常态。
2. **两边报价是不是同一时刻的**（max_age_h）。拿 6 小时前的 BUFF 价对比刚采的
   Steam 价，算出来的价差反映的是时间差，不是市场差。
3. **7 天交易冷却**（lock_days）。不管从哪个平台买入，饰品 7 天内不能在 Steam
   交易。所以任何"今天买今天卖"的价差都不可实现——这个字段必须跟着结论一起出去，
   不能只留在文档里。

本模块的分工：
- `cross_platform()` / `steam_swap()` 是纯函数，只吃数据，可直接单测；
- `quotes()` 负责从库里取各平台最新报价并标注新鲜度；
- `scan()` 把两者串起来，给看板与规则引擎用。
"""
from datetime import datetime, timedelta, timezone

from . import config, fees, store


def _parse(ts: str | None):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _age_hours(ts, now=None) -> float | None:
    d = _parse(ts)
    if not d:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - d).total_seconds() / 3600)


# ---------------------------------------------------------------- 取数
def quotes(conn, item_id: int, *, max_age_h: float | None = None) -> dict:
    """各平台最近一条有效在售价。

    返回 {src: {"price", "ts", "age_h"}}，按平台名索引。
    `stale` 由调用方按阈值判断，这里只如实给出 age_h。
    """
    rows = conn.execute(
        """SELECT src, ts, sell_min, buy_max FROM price_snapshots
           WHERE item_id = ?
             AND COALESCE(sell_min, buy_max) IS NOT NULL
           ORDER BY ts DESC""",
        (item_id,),
    ).fetchall()

    out: dict[str, dict] = {}
    for r in rows:
        src = r["src"]
        if src in out:
            continue                       # 已取到该平台最新一条
        price = r["sell_min"] if r["sell_min"] is not None else r["buy_max"]
        out[src] = {
            "price": float(price),
            "ts": r["ts"],
            "age_h": _age_hours(r["ts"]),
        }
    if max_age_h is not None:
        out = {k: v for k, v in out.items()
               if v["age_h"] is not None and v["age_h"] <= max_age_h}
    return out


# ---------------------------------------------------------------- 价差（纯函数）
def cross_platform(q: dict, *, lock_days: int = 7) -> dict | None:
    """给定各平台报价，找出「在哪买 → 在哪卖」的真实利润最大组合。

    只有 2 个及以上平台的报价才有意义；否则返回 None。
    """
    usable = {}
    for k, v in (q or {}).items():
        if not v or not v.get("price") or v["price"] <= 0:
            continue
        try:
            fees.rule(k)                  # 未接入费率的平台直接跳过，不让它污染比较
        except KeyError:
            continue
        usable[k] = v
    if len(usable) < 2:
        return None

    pairs = []
    for buy_src, bq in usable.items():
        cost = fees.cost_to_buy(buy_src, bq["price"])
        if cost <= 0:
            continue
        for sell_src, sq in usable.items():
            if sell_src == buy_src:
                continue
            revenue = fees.net_proceeds(sell_src, sq["price"])
            if revenue <= 0:
                continue
            net_pct = (revenue / cost - 1) * 100
            gross_pct = (sq["price"] / bq["price"] - 1) * 100
            pairs.append({
                "buy_src": buy_src,
                "sell_src": sell_src,
                "buy_price": round(bq["price"], 2),
                "sell_price": round(sq["price"], 2),
                "cost": round(cost, 2),
                "revenue_net": round(revenue, 2),
                "profit_cny": round(revenue - cost, 2),
                "gross_pct": round(gross_pct, 2),
                "net_pct": round(net_pct, 2),
                # 手续费吃掉了多少个百分点：这是"名义价差陷阱"的量化
                "fee_drag": round(gross_pct - net_pct, 2),
                "max_age_h": round(max(bq["age_h"] or 0, sq["age_h"] or 0), 2),
            })

    if not pairs:
        return None

    best = max(pairs, key=lambda p: p["net_pct"])
    fresh = best["max_age_h"] <= config.TH_QUOTE_MAX_AGE_H
    best = dict(best)
    best.update({
        "pairs": sorted(pairs, key=lambda p: -p["net_pct"]),
        # 结论可用性标记：报价过期或扣费后不够看，都不算机会
        "fresh": fresh,
        "lock_days": lock_days,
        "realizable": fresh and best["net_pct"] >= config.TH_ARB_NET,
        # 7 天冷却意味着这不是一个"现在就能做"的机会
        "earliest_exit": (datetime.now(timezone.utc) +
                          timedelta(days=lock_days)).strftime("%Y-%m-%d"),
    })
    return best


# ---------------------------------------------------------------- 挂刀（纯函数）
def steam_swap(buy_src: str, buy_price: float, steam_price: float) -> dict | None:
    """挂刀：在 buy_src 买入 → 挂 Steam 卖出 → 得到 Steam 余额，算余额成本折扣。

    折扣 = 买入成本 / Steam 余额实得。
    折扣 0.75 表示「花 75 元人民币，换到 100 元 Steam 余额」，低于 1 才划算。

    重要限制（会随结果一起返回，不允许省略）：
    Steam 钱包余额**不可提现、不可转给他人**，只能用于买游戏/游戏内购。
    所以折扣 < 1 只有在你本来就要在 Steam 花钱时才是收益；
    它不是套现通道，也不能当成投资收益。
    """
    if not buy_price or buy_price <= 0 or not steam_price or steam_price <= 0:
        return None
    balance = fees.steam_net_from_buyer(steam_price)
    if balance <= 0:
        return None
    cost = fees.cost_to_buy(buy_src, buy_price)
    discount = cost / balance
    return {
        "buy_src": buy_src,
        "cost": round(cost, 2),
        "steam_price": round(steam_price, 2),
        "balance": round(balance, 2),
        "discount": round(discount, 4),
        "gain_balance": round(balance - cost, 2),
        "is_deal": discount <= config.TH_SWAP_MAX,
        "note": "Steam 余额不可提现，只能在 Steam 内消费",
    }


# ---------------------------------------------------------------- 全池扫描
def scan(conn, items, *, lock_days: int = 7) -> list[dict]:
    """遍历标的池，返回所有算得出跨平台价差的标的，按净价差降序。"""
    out = []
    for it in items:
        q = quotes(conn, it["id"])
        cp = cross_platform(q, lock_days=lock_days)
        if not cp:
            continue
        name = it["cn_name"] or it["market_hash_name"]
        cp["item_id"] = it["id"]
        cp["name"] = name
        cp["category"] = it["category"]
        cp["platforms"] = sorted(q)
        # 挂刀只在「卖出方是 Steam」时成立，且必须用本行实际的买入平台与价格，
        # 否则会出现「行里写着 Steam 买、BUFF 卖，挂刀列却按 BUFF 买算」的自相矛盾
        cp["swap"] = (steam_swap(cp["buy_src"], cp["buy_price"], cp["sell_price"])
                      if cp["sell_src"] == "steam" else None)
        out.append(cp)
    out.sort(key=lambda x: -x["net_pct"])
    return out


def stats(rows) -> dict:
    """看板顶部卡片用：有几个标的真的存在扣费后价差。"""
    total = len(rows)
    real = [r for r in rows if r["realizable"]]
    fresh = [r for r in rows if r["fresh"]]
    best = rows[0]["net_pct"] if rows else None
    deals = [r["swap"] for r in rows if r.get("swap") and r["swap"]["is_deal"]]
    return {
        "total": total,
        "fresh": len(fresh),
        "realizable": len(real),
        "best_net_pct": best,
        "swap_deals": len(deals),
        "best_swap": min((s["discount"] for s in deals), default=None),
    }
