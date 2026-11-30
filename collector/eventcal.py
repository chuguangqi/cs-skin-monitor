"""事件日历：把「这个箱子绝版了会不会涨」从感觉变成实证。

三种玩法的最后一块。事件本身不是预测——Valve 不预告内容（官方政策），
所以日历上几乎不会出现「未来的事件」；这里的真正价值是把**已发生的事件**
和价格数据对齐，回答两件事：

1. 同类事件历史上有过几次，事件后 14 天价格实际走了多少？
2. 下一次同类事件（比如又一次掉落池调整）出现时，把实证数字摆出来，
   而不是凭感觉喊「绝版必涨」。

**事件来源是人工维护的 events.json**，不是 API——Valve 没有事件接口，
第三方新闻站互相抄且经常编造（实测抓到过一篇「2026 大行动」的假新闻，
与多来源冲突，弃用）。每条事件必须带来源，冲突的日期宁可写歧义也不硬编。

**窗口口径（写下来防止以后偷偷换）**：

- 锚点价 = 事件日**之后**第一个采样点的价格，不是事件前最后一价。
  上线公告通常在盘中，事件前的最后一价可能已经提前消化了消息；
  用「事件后第一个价」保证锚点在事件生效之后。
- 出场价 = 事件日 + after_days 后第一个采样点；数据不够窗口的按右删失处理，
  返回 None 并从聚合中剔除——**不填充**，填了就是编数据。
- 聚合的 n 是事件数，不是标的数：同一事件跨多个标的不是独立证据
  （同涨同跌，见 ev.RHO），每类事件的 n 天然很小，输出必须带
  「样本过少，仅供参考」的标注，不给强结论。
"""
from __future__ import annotations

import json
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

# 事件类型 → 中文名 + 方向假设。假设只用于展示排序，实证说了算：
# 「供给停止 → 上行压力」是教科书直觉，实测里绝版箱横盘两年的也不少。
TYPES = {
    "case_release":      ("新箱发布",   "供给关注转移，对老箱中性"),
    "rare_pool_frozen":  ("掉落池冻结", "供给停止，上行压力（假设）"),
    "op_end":            ("行动结束",   "行动箱停发，上行压力（假设）"),
    "op_start":          ("行动开始",   "新供给进场，老箱稀释（假设）"),
    "armory_rotation":   ("军械库轮换", "兑换供给变化（假设）"),
}

DEFAULT_AFTER_DAYS = 14
MIN_EVENTS_FOR_CLAIM = 3      # 同类事件少于这个数，只描述不给方向


def load_events(path: Path | None = None) -> list[dict]:
    """读 events.json。文件缺失返回空列表（第一次部署是正常状态）；
    文件存在但条目格式坏，直接抛错——人工维护的输入坏了必须立刻看见，
    静默跳过等于让事件无声消失。"""
    path = Path(path or config.EVENTS_PATH)
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("events")
    if not isinstance(items, list):
        raise ValueError(f"{path} 里既不是事件数组，也没有 events 字段")
    out = []
    for ev in items:
        out.append(_check(ev, path))
    return out


def _check(ev: dict, path: Path) -> dict:
    if not isinstance(ev, dict):
        raise ValueError(f"{path} 里混进了非对象条目：{ev!r}")
    date = str(ev.get("date") or "")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError as e:
        raise ValueError(f"{path} 事件日期必须是 YYYY-MM-DD：{ev.get('date')!r}（{e}）")
    if ev.get("type") not in TYPES:
        raise ValueError(f"{path} 事件类型 {ev.get('type')!r} 不在已知类型里："
                         f"{sorted(TYPES)}。新类型先在 eventcal.TYPES 登记，"
                         f"带中文名和方向假设，不能只加数据不加语义")
    if ev.get("items") is not None and not isinstance(ev.get("items"), list):
        raise ValueError(f"{path} 事件 {date} 的 items 必须是标的名单（列表）")
    return ev


def days_until(event_date: str, asof: datetime | None = None) -> int:
    """事件日期 → 距今天数。负数 = 已过。"""
    ref = (asof or datetime.now(timezone.utc)).date()
    d = datetime.strptime(event_date, "%Y-%m-%d").date()
    return (d - ref).days


def _first_price_on_or_after(prices: list[tuple[str, float]], day: str,
                             strict_after_ts: str | None = None):
    """prices 升序 [(ISO 时间戳, 价格)]。返回 day 当天或之后第一个点的 (ts, price)。

    strict_after_ts 给出时，还要求时间戳严格晚于它：防止「锚点」和「出场点」
    落在同一个采样点上——事件远早于数据起点时两者重合，会算出 0% 收益，
    把「没有窗口数据」伪装成「价格没动」。
    做不到（day 之后没有满足条件的数据）返回 None——右删失，不填充。
    """
    for ts, px in prices:
        if strict_after_ts is not None and ts <= strict_after_ts:
            continue
        if ts[:10] >= day:
            return (ts, px)
    return None


def window_return(prices: list[tuple[str, float]], event_date: str,
                  after_days: int = DEFAULT_AFTER_DAYS) -> float | None:
    """事件后 after_days 天的价格变化（百分点）。

    锚点 = 事件日之后第一个采样点（见模块 docstring 为什么不用事件前最后一价）。
    出场点必须严格晚于锚点；任一侧没有数据就是右删失，返回 None。
    """
    if after_days <= 0:
        raise ValueError(f"窗口天数必须为正：{after_days}")
    start = _first_price_on_or_after(prices, event_date)
    if start is None:
        return None
    exit_day = (datetime.strptime(event_date, "%Y-%m-%d")
                + timedelta(days=after_days)).strftime("%Y-%m-%d")
    if start[0][:10] > exit_day:
        # 锚点已落在窗口出口之后：事件发生时没有采样、数据从窗口外才开始，
        # 剩下的价差与事件无关，算出来就是把普通波动冒充事件收益
        return None
    end = _first_price_on_or_after(prices, exit_day, strict_after_ts=start[0])
    if end is None:
        return None
    if start[1] <= 0:
        return None
    return (end[1] - start[1]) / start[1] * 100.0


def aggregate(returns: list[float | None]) -> dict:
    """把多次同类事件的收益聚合成一段实证描述。None（删失）不计入，
    一个都没有时 n=0——「没有数据」必须如实出现，不能被中位数函数吞掉。"""
    vals = [r for r in returns if r is not None]
    if not vals:
        return {"n": 0, "median_pct": None, "mean_pct": None,
                "min_pct": None, "max_pct": None,
                "censored": len(returns),
                "note": "还没有可用实证（窗口缺数据的事件按删失处理）"}
    med = statistics.median(vals)
    note = ""
    if len(vals) < MIN_EVENTS_FOR_CLAIM:
        note = f"样本 {len(vals)} 个，过少，仅供参考"
    return {
        "n": len(vals), "censored": len(returns) - len(vals),
        "median_pct": round(med, 2),
        "mean_pct": round(statistics.fmean(vals), 2),
        "min_pct": round(min(vals), 2), "max_pct": round(max(vals), 2),
        "note": note or "样本内分布",
    }


def build(conn, events: list[dict], after_days: int = DEFAULT_AFTER_DAYS,
          asof: datetime | None = None, src: str | None = None) -> dict:
    """事件日历 + 实证。库里有价格数据才出 evidence，没有就是空账——
    日历本身不依赖数据，实证依赖。

    事件关联的标的按 cn_name 匹配；匹配不上就只显示在日历里，不硬凑实证。
    """
    src = src or config.LABEL_SRC
    asof = asof or datetime.now(timezone.utc)
    name_to_id = {}
    from . import store as _store
    for it in _store.active_items(conn):
        nm = it["cn_name"] or it["market_hash_name"]
        name_to_id[nm] = it["id"]

    # 事件关联的标的逐个取价，一次取足历史：事件最早日期到今天
    earliest = min((e["date"] for e in events), default=None)
    prices_cache: dict[int, list[tuple[str, float]]] = {}
    if events:
        span_days = (asof.date()
                     - datetime.strptime(earliest, "%Y-%m-%d").date()).days \
            + after_days + 1
        for eid in {name_to_id[nm] for e in events
                    for nm in (e.get("items") or []) if nm in name_to_id}:
            hist = _store.history(conn, eid, src, days=span_days)
            prices_cache[eid] = [(r["ts"], r["sell_min"])
                                 for r in hist if r["sell_min"] is not None]

    rows = []
    for e in events:
        rets = []
        matched = []
        for nm in (e.get("items") or []):
            eid = name_to_id.get(nm)
            if eid is None:
                continue
            matched.append(nm)
            r = window_return(prices_cache.get(eid) or [], e["date"], after_days)
            if r is not None:
                rets.append(r)
        rows.append({
            "date": e["date"], "type": e["type"],
            "type_cn": TYPES[e["type"]][0],
            "assumption": TYPES[e["type"]][1],
            "name": e.get("name") or TYPES[e["type"]][0],
            "note": e.get("note") or "",
            "days": days_until(e["date"], asof),
            "matched_items": matched,
            "returns": [round(r, 2) for r in rets],
            "evidence": aggregate(rets),
        })
    # 未来事件在前按临近排，已过事件按最近排——读的人从「下一个要发生的」往下看
    rows.sort(key=lambda r: (r["days"] < 0, abs(r["days"])))
    return {"rows": rows, "after_days": after_days, "asof": asof.isoformat()}
